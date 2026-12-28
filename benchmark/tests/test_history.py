"""Local history reads saved selections without touching active runs."""

from pathlib import Path

import pytest
from benchmark.errors import BenchmarkError
from benchmark.persistence.storage import run_lock
from benchmark.presentation.history import _values, show_history
from benchmark.presentation.report import read_report
from test_basket_v3 import add_omission, payload
from test_operation_workflows import stopped_run
from test_run_store import fresh_store


def test_history_groups_runs_without_rewriting_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A writer can keep its lease and a stale cache cannot replace the selected attempt."""
    completed, _, _ = stopped_run(tmp_path, monkeypatch)
    completed = completed.rename(tmp_path / 'finished')
    report = read_report(completed)
    score = report.tasks[0].scoring.LCf_mlp
    assert score is not None
    (completed / 'report.json').write_text('{}')
    active = fresh_store(tmp_path).directory
    (active / 'report.json').unlink()
    (tmp_path / 'alias').symlink_to(active)
    with run_lock(active):
        show_history(tmp_path)
    text = capsys.readouterr().out
    assert text.count('Basket ') == 1 and report.basket.sha256 in text
    assert 'alias' not in text
    lines = [' '.join(row.split()) for row in text.splitlines()]
    assert f'completed 1/1 1/1 {score:.6f} 64 {score * 1e9 / 64:.2f} finished' in lines
    assert 'running 0/1 0/0 - - - run' in lines
    assert (completed / 'report.json').read_text() == '{}'
    assert not (active / 'report.json').exists()


def test_history_rejects_missing_output_and_isolates_bad_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A malformed neighbour cannot inject terminal commands or hide a running task."""
    with pytest.raises(BenchmarkError, match='OUTPUT'):
        show_history(tmp_path / 'missing')
    fresh_store(tmp_path)
    broken = tmp_path / 'bad\x1b[2J\n'
    broken.mkdir()
    (broken / 'run.json').write_text('private data')
    state = tmp_path / 'incomplete' / '_meta'
    state.mkdir(parents=True)
    (state / 'state.json').write_text('{}')
    locked = tmp_path / 'locked'
    locked.mkdir()
    is_file = Path.is_file

    def check_file(path: Path) -> bool:
        if path.parent == locked:
            raise PermissionError('private data')
        return is_file(path)

    monkeypatch.setattr(Path, 'is_file', check_file)
    show_history(tmp_path)
    out, err = capsys.readouterr()
    assert 'running' in out and 'bad' in err
    assert 'locked' in err and 'incomplete' in err
    assert '\x1b' not in err and 'private data' not in err and str(tmp_path) not in err


def test_history_distinguishes_rejected_omissions_from_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Rejections alone can make a basket partial."""
    data = payload()
    add_omission(data, 'generate', 'rejected')
    monkeypatch.setattr('test_runner.payload', lambda: data)
    fresh_store(tmp_path)
    show_history(tmp_path)
    assert '(partial, 0 failed, 1 rejected)' in capsys.readouterr().out


def test_partial_usage_is_a_bound_and_zero_has_no_efficiency() -> None:
    """Match the report's partial-token convention and round the upper bound up."""
    total = {'status': 'partial', 'amount': None, 'known_subtotal': 3, 'partial_tasks': 1}
    metrics = {'score': 1, 'tokens': {'total': total}}
    assert _values(metrics) == ('1.000000', '≥3', '≤333333333.34')
    total.update(status='complete', amount=0)
    assert _values(metrics) == ('1.000000', '0', '-')
