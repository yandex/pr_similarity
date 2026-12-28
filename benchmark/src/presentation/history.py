"""Compare saved runs using the offline report's default selection."""

import math
import sys
from pathlib import Path

from benchmark.errors import OPERATION_ERRORS, BenchmarkError
from benchmark.persistence.layout import artifact_path
from benchmark.persistence.run_store import RunStore
from benchmark.presentation.result import validate_report
from benchmark.presentation.run_metrics import aggregate, displayed_amount
from benchmark.presentation.task_measurements import build_task_measurements
from benchmark.pricing.summary import CostEvidenceError
from benchmark.validation.basket import load_basket


def _values(metrics: dict) -> tuple[str, str, str]:
    """Keep unknown totals distinct from zero and partial estimates directional."""
    score = metrics['score']
    total = metrics['tokens']['total']
    tokens = displayed_amount(total)
    partial = total['status'] == 'partial'
    eta = '-'
    if score is not None and tokens:
        value = score * 1_000_000_000 / tokens
        eta = f'≤{math.ceil(value * 100) / 100:.2f}' if partial else f'{value:.2f}'
    amount = '-' if tokens is None else ('≥' if partial else '') + str(tokens)
    return '-' if score is None else f'{score:.6f}', amount, eta


def show_history(output: Path) -> None:
    """Inspect one output directory without taking writer locks or refreshing caches."""
    output = output.expanduser()
    if not output.is_dir():
        raise BenchmarkError('invalid_output', 'History requires an existing OUTPUT directory.')
    groups: dict[str, list[tuple[str, ...]]] = {}
    markers = ('run.json', 'report.json', '_meta/state.json')
    for path in sorted(output.iterdir(), reverse=True):
        name = path.name if path.name.isprintable() else ascii(path.name)
        try:
            if path.is_symlink() or not path.is_dir():
                continue
            if not any(artifact_path(path, marker).is_file() for marker in markers):
                continue
            store = RunStore.open(path)
            report = validate_report(store.snapshot())
            basket = report.basket.sha256
            if report.basket.partial:
                frozen = load_basket(artifact_path(path, 'basket.json', must_exist=True))
                if frozen.sha256 != basket:
                    raise BenchmarkError('run_input_mismatch', 'Frozen basket changed while reading history.')
                basket += f' (partial, {frozen.failed_count} failed, {frozen.rejected_count} rejected)'
            metrics = aggregate(report.tasks, measurements=build_task_measurements(store, report))
            values = _values(metrics)
        except (*OPERATION_ERRORS, CostEvidenceError):
            print(f'Cannot read saved run {name}.', file=sys.stderr)
            continue
        status = report.run.status
        if report.run.error and report.run.error.code == 'provider_quota_exhausted':
            status += ' (quota)'
        done = f'{report.summary.completed_tasks}/{report.summary.total_tasks}'
        scored = f"{metrics['scored_tasks']}/{metrics['selected_tasks']}"
        groups.setdefault(basket, []).append((status, done, scored, *values, name))
    if not groups:
        print('No readable runs found in OUTPUT.')
        return
    print('LCpr/LCf over OK, no-op and timeout tasks. Scored/sel counts scored and selected tasks.')
    for basket, runs in groups.items():
        print(f'\nBasket {basket}')
        rows = [('Status', 'Done', 'Scored/sel', 'Score', 'Tokens', 'η', 'Run'), *runs]
        widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
        for row in rows:
            cells = [cell.rjust(width) for cell, width in zip(row, widths, strict=True)]
            print('  '.join([row[0].ljust(widths[0]), *cells[1:-1], row[-1]]))
