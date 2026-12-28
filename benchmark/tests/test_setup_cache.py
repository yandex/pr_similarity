"""Cache-enabled setup failures retain evidence without scoring setup edits."""

from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest
import yaml
from benchmark.config import load_config
from benchmark.execution.opencode import Invocation
from benchmark.execution.process import ProcessResult
from benchmark.execution.setup_cache import archive_digest
from benchmark.metrics import rescore
from benchmark.models.evidence import ScoreItem
from benchmark.persistence.run_store import RunStore
from benchmark.persistence.storage import read_json
from benchmark.presentation.report import read_report
from benchmark.runtime import attempt, coordinator
from benchmark.runtime.runner import run
from test_artifact_workflow import _inputs
from test_runner import provision_fixture


@pytest.mark.parametrize('case', ['miss', 'hit', 'binary', 'corrupt'])
def test_setup_failure_retries_without_scoring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """Keep setup changes and failed cache reads separate from agent work."""
    inputs = _inputs(tmp_path)
    path = tmp_path / 'config.yaml'
    data = yaml.safe_load(path.read_text())
    (tmp_path / 'setup.sh').write_text('exit 0\n')
    data['agent'].update(
        setup={'script': './setup.sh'},
        env={'PRSIM_SETUP_CACHE': '1'},
        retries={'max_retries': 1, 'categories': []},
    )
    path.write_text(yaml.safe_dump(data))
    provision_fixture(monkeypatch)
    monkeypatch.setattr(coordinator.Coordinator, 'prepare_sandbox', lambda self: setattr(self, 'bwrap', Path('stub')))
    entry = tmp_path / 'cache/setup/fixture'
    if case != 'miss':
        entry.mkdir(parents=True)
        monkeypatch.setattr(attempt, 'cache_entry', lambda *_: entry)
        if case != 'corrupt':
            archive = entry / 'setup.tar.gz'
            archive.write_bytes(b'fixture')
            (entry / 'sha256').write_text(f'{entry.name} {archive_digest(archive)}')

    def setup(self: Invocation, cancel: Event, *, archive: Path | None) -> ProcessResult:
        assert (archive is None) == (case == 'miss')
        (self.sandbox.source / 'src/value.py').write_bytes(b'\x00' if case == 'binary' else b'value = 2\n')
        (self.logs / 'setup.log').touch()
        return ProcessResult('completed', 0, 0)

    monkeypatch.setattr(Invocation, 'setup', setup)
    monkeypatch.setattr(Invocation, 'dump_effective_config', lambda *_: pytest.fail('Setup edits reached OpenCode'))
    code, directory = run(load_config(path), inputs.dataset, output=tmp_path / 'runs', progress='off')
    report = read_report(directory)
    assert code == 1 and report.run.status == 'completed_with_errors'
    task = report.tasks[0]
    assert task.final_attempt is not None and task.final_attempt.sequence == 2
    expected = 'setup_cache_corrupt' if case == 'corrupt' else 'setup_changed_source'
    assert task.infrastructure_error is not None and task.infrastructure_error.code == expected
    assert task.execution.status == 'not_started'
    assert (task.artifacts.triplets_manifest is None) == (case == 'binary')
    seals = {seal: seal.read_bytes() for seal in directory.glob('tasks/*/attempts/*/seal.json')}
    assert len(seals) == 2
    for seal in seals:
        assert read_json(seal)['archive_complete']
        assert (seal.parent / 'capture-error.json').exists() == (case == 'binary')
    if case == 'miss':
        # Reproduce an older rescore that ignored the missing agent execution.
        score_current = rescore._score_current

        def legacy(store: RunStore) -> list[ScoreItem]:
            snapshot = store.snapshot()
            snapshot.tasks[0].execution.status = 'completed'
            with patch.object(store, 'snapshot', return_value=snapshot):
                return score_current(store)

        with patch.object(rescore, '_score_current', legacy):
            assert rescore.rescore(directory) == 0
        assert read_report(directory).tasks[0].scoring.status == 'available'
    assert rescore.rescore(directory) == 0
    assert read_report(directory).tasks[0].scoring.status == 'unavailable'
    assert all(seal.read_bytes() == frozen for seal, frozen in seals.items())
