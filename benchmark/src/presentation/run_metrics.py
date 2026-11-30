"""Pure public aggregates over final task attempts; unknown is never zero."""

from collections import Counter
from collections.abc import Sequence
from decimal import Decimal
from statistics import median
from types import MappingProxyType

from benchmark.errors import BenchmarkError as ViewerError
from benchmark.models.report import ReportInference, ReportTask, ReportTaskScoring
from benchmark.presentation.inference import generated_groups
from benchmark.presentation.measurements import (
    Measurement,
    combine_measurements,
    measurement_dict,
)
from benchmark.presentation.task_measurements import TaskMeasurements

STATUSES = ('OK', 'no-op', 'timeout', 'fail')
DEFAULT_STATUSES = STATUSES[:-1]
PR_WEIGHT_FIELDS = MappingProxyType({'Mpr': None, 'FCpr': 'human_files', 'LCpr': 'loc_weight'})
TOKEN_CATEGORIES = ('cache_read', 'input', 'output', 'cache_write', 'reasoning')
TOKEN_ADJUSTED_VERSION = 'tas-v1'
# The adjustment halves at this reference spend. It is frozen per metric version
# so independently produced values stay comparable.
TOKEN_ADJUSTED_REFERENCE_TOKENS_PER_TASK = 2_000_000


def task_status(task: ReportTask) -> str:
    """Classify the final task outcome from execution and capture state."""
    if task.infrastructure_error or task.processing_status != 'completed':
        return 'fail'
    execution = task.execution.status
    if execution == 'timeout':
        return 'timeout'
    if execution == 'completed':
        return {'empty': 'no-op', 'nonempty': 'OK'}.get(task.changes.status, 'fail')
    return 'fail'


def parse_tags(tags: list[str]) -> dict[str, list[str]]:
    """Keep all editable labels in Setup, including prefix-shaped strings."""
    return {'model': [], 'setup': list(tags)}


def tag_groups(tags: list[str], inference: ReportInference) -> dict[str, list[str]]:
    """Use configured facts for generated groups and raw user labels for Setup."""
    return {**generated_groups(inference), 'setup': list(tags)}


def task_cost(task: ReportTask) -> tuple[float | None, str]:
    """Select the task cost and record whether it came from repricing."""
    telemetry = task.telemetry
    reprice = telemetry.api_equivalent
    if reprice is not None:
        return (reprice.amount if reprice.status == 'complete' else None), 'reprice'
    return telemetry.cost.amount, 'opencode'


def covered_sum(values: Sequence[float | None]) -> dict:
    """Report known totals separately from incomplete aggregate amounts."""
    known = [v for v in values if v is not None]
    return {
        'amount': sum(known) if values and len(known) == len(values) else None,
        'known_subtotal': sum(known),
        'known_tasks': len(known),
        'total_tasks': len(values),
    }


def displayed_amount(value: dict) -> float | None:
    """Sort by the same measured value the UI shows, never by an unknown zero."""
    if value['amount'] is not None:
        return value['amount']
    return value.get('known_subtotal') if value.get('known_tasks', 0) or value.get('partial_tasks', 0) else None


def token_total(task: ReportTask, measurements: dict[str, TaskMeasurements] | None) -> tuple[float | None, bool]:
    """Read a task's known token subtotal and whether its coverage is complete."""
    measured = None if measurements is None else measurements.get(task.id)
    if measured is not None:
        value = measured.tokens.get('total')
        if value is None or not value.known:
            return None, False
        return float(value.subtotal), value.complete
    total = task.telemetry.tokens.total
    return (None, False) if total is None else (float(total), True)


def token_adjusted(
    quality: float | None,
    scored: Sequence[ReportTaskScoring],
    selected: Sequence[ReportTask],
    total_tasks: int,
    measurements: dict[str, TaskMeasurements] | None = None,
) -> dict:
    """Discount delivered quality by measured spend; coverage blocks cheap partial runs.

    ``score = quality * coverage * B / (B + tokens_per_task)`` where ``coverage``
    is the share of the run's basket that produced a score under the current
    selection, ``B`` is the frozen reference spend per task and
    ``tokens_per_task`` is the mean known spend over selected tasks. A run that
    leaves tasks unscored loses coverage, so cheap partial work cannot beat a
    complete run, and a run that spends more keeps less of its quality. Only
    measured subtotals are used: unknown is not zero and partial usage stays
    partial.
    """
    totals = [row for row in (token_total(t, measurements) for t in selected) if row[0] is not None]
    known = [value for value, _ in totals]
    coverage = len(scored) / total_tasks if total_tasks else None
    tokens_per_task = sum(known) / len(known) if known else None
    result = {
        'version': TOKEN_ADJUSTED_VERSION,
        'status': 'unavailable',
        'score': None,
        'quality': quality,
        'coverage': coverage,
        'tokens_per_task': tokens_per_task,
        'reference_tokens_per_task': TOKEN_ADJUSTED_REFERENCE_TOKENS_PER_TASK,
        'complete_token_tasks': sum(complete for _, complete in totals),
        'partial_token_tasks': sum(not complete for _, complete in totals),
    }
    if quality is None or coverage is None or tokens_per_task is None:
        return result
    reference = TOKEN_ADJUSTED_REFERENCE_TOKENS_PER_TASK
    result['score'] = quality * coverage * reference / (reference + tokens_per_task)
    result['status'] = (
        'complete' if totals and len(totals) == len(selected) and all(complete for _, complete in totals) else 'partial'
    )
    return result


def score_value(scoring: ReportTaskScoring, aggregation: str) -> float:
    """Read the selected available score after contract validation."""
    value = scoring.Mf_mlp if aggregation == 'Mf' else scoring.LCf_mlp
    assert value is not None
    return value


def score_weight(scoring: ReportTaskScoring, field: str | None) -> float:
    """Read the validated count used by one aggregate."""
    if field is None:
        return 1
    counts = scoring.counts
    assert counts is not None
    if field == 'human_files':
        return counts.human_files
    if field == 'agent_files':
        return counts.agent_files
    if field == 'matched_files':
        return counts.matched_files
    return counts.loc_weight


def task_score_weights(scoring: ReportTaskScoring) -> dict[str, float] | None:
    """Expose the raw weights used by each PR aggregation for a scored task."""
    if scoring.status != 'available':
        return None
    return {mode: score_weight(scoring, field) for mode, field in PR_WEIGHT_FIELDS.items()}


def aggregate(
    tasks: list[ReportTask],
    statuses: Sequence[str] | None = None,
    pr_aggregation: str = 'LCpr',
    file_aggregation: str = 'LCf',
    measurements: dict[str, TaskMeasurements] | None = None,
) -> dict:
    """Compute selected task metrics without treating unknown values as zero."""
    statuses = list(DEFAULT_STATUSES if statuses is None else statuses)
    if set(statuses) - set(STATUSES) or pr_aggregation not in PR_WEIGHT_FIELDS or file_aggregation not in ('Mf', 'LCf'):
        raise ViewerError('invalid_selection', 'Invalid aggregation selection.')
    selected = [t for t in tasks if task_status(t) in statuses]
    scored = [t.scoring for t in selected if t.scoring.status == 'available']
    weight_field = PR_WEIGHT_FIELDS[pr_aggregation]
    pairs = [(score_value(t, file_aggregation), score_weight(t, weight_field)) for t in scored]
    weight = sum(w for _, w in pairs)
    denominator = sum(score_weight(t, 'human_files') + score_weight(t, 'agent_files') for t in scored)
    f1 = (
        None
        if not scored
        else (2 * sum(score_weight(t, 'matched_files') for t in scored) / denominator if denominator else 1)
    )
    costs = [task_cost(t) for t in selected]
    if measurements is None:
        cost_values = [
            Measurement(subtotal=Decimal(str(v)) if v is not None else 0, known=v is not None, complete=v is not None)
            for v, _ in costs
        ]
        sources = [source for _, source in costs]
    else:
        cost_values = [measurements[t.id].cost for t in selected]
        sources = [measurements[t.id].cost_source for t in selected]
    durations = [t.execution.duration_seconds for t in selected if t.execution.duration_seconds is not None]
    score = sum(v * w for v, w in pairs) / weight if weight else None
    return {
        'selection': {
            'statuses': [s for s in STATUSES if s in statuses],
            'pr_aggregation': pr_aggregation,
            'file_aggregation': file_aggregation,
        },
        'score': score,
        'token_adjusted': token_adjusted(score, scored, selected, len(tasks), measurements),
        'f1_files': f1,
        'total_tasks': len(tasks),
        'selected_tasks': len(selected),
        'scored_tasks': len(scored),
        'status_counts': {s: sum(task_status(t) == s for t in tasks) for s in STATUSES},
        'cost': {
            **measurement_dict(combine_measurements(cost_values)),
            'currency': 'USD',
            'sources': dict(Counter(sources)),
            'native_zero_tasks': sum(
                v.known and v.subtotal == 0 and source == 'opencode' for v, source in zip(cost_values, sources)
            ),
        },
        'tokens': {
            category: measurement_dict(
                combine_measurements(
                    [
                        (
                            measurements[t.id].tokens[category]
                            if measurements is not None
                            else Measurement(
                                subtotal=getattr(t.telemetry.tokens, category) or 0,
                                known=getattr(t.telemetry.tokens, category) is not None,
                                complete=getattr(t.telemetry.tokens, category) is not None,
                            )
                        )
                        for t in selected
                    ]
                )
            )
            for category in (*TOKEN_CATEGORIES, 'total')
        },
        'time': {
            'median_seconds': median(durations) if durations else None,
            'total_seconds': sum(durations) if selected and len(durations) == len(selected) else None,
            'known_subtotal_seconds': sum(durations),
            'known_tasks': len(durations),
            'total_tasks': len(selected),
        },
    }


def aggregate_snapshot(
    tasks: list[ReportTask], measurements: dict[str, TaskMeasurements] | None = None
) -> dict[int, dict]:
    """Retain bounded aggregate views, not every run's full report, in the catalogue."""
    result = {}
    for mask in range(1 << len(STATUSES)):
        statuses = [s for i, s in enumerate(STATUSES) if mask & (1 << i)]
        common = aggregate(tasks, statuses, 'Mpr', 'Mf', measurements)
        selected = [t for t in tasks if task_status(t) in statuses]
        scored = [t.scoring for t in selected if t.scoring.status == 'available']
        scores, adjusted = {}, {}
        for pr, field in PR_WEIGHT_FIELDS.items():
            weights = [score_weight(s, field) for s in scored]
            denominator = sum(weights)
            for file in ('Mf', 'LCf'):
                key = pr + '/' + file
                scores[key] = (
                    sum(score_value(s, file) * w for s, w in zip(scored, weights)) / denominator
                    if denominator
                    else None
                )
                adjusted[key] = token_adjusted(scores[key], scored, selected, len(tasks), measurements)
        common['scores'] = scores
        common['token_adjusted'] = adjusted
        result[mask] = common
    return result
