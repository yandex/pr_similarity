"""Offline setup checks with a real Git cache, bubblewrap and private Python."""

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from benchmark.config import RunConfig, load_config
from benchmark.errors import BenchmarkError
from benchmark.execution.setup_cache import archive_digest, verified_archive
from benchmark.models.basket import BasketV3
from benchmark.models.sources import task_identity
from benchmark.persistence.storage import read_json, sha256, write_json
from benchmark.presentation.report import read_report
from benchmark.runtime import coordinator, preflight
from benchmark.runtime.runner import run
from benchmark.vcs.git import GitCache
from test_artifact_workflow import _inputs


def _setup(root: Path, script: str, *, cache: bool = False) -> RunConfig:
    """Keep the upstream fixture's local cache and explicitly disabled downloads."""
    path = root / 'config.yaml'
    data = yaml.safe_load(path.read_text())
    (root / 'setup.sh').write_text(script)
    data['agent'].update(
        setup={'script': './setup.sh', 'timeout_seconds': 30},
        env={'PROBE': 'visible'},
        credentials={'OPENAI_API_KEY': 'HOST_KEY'},
        diff_excludes=['src/value.py'],
    )
    if cache:
        data['agent']['env']['PRSIM_SETUP_CACHE'] = '1'
    path.write_text(yaml.safe_dump(data))
    return load_config(path)


def test_preflight_once_per_before_and_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Three requests share a revision, two also share a working directory."""
    dataset = _inputs(tmp_path).dataset
    data = BasketV3.model_validate(read_json(dataset))
    selection = data.meta.selection
    for number, workspace in [(2, '.'), (3, 'src')]:
        row = data.tasks[0].model_copy(deep=True)
        row.id = task_identity(data.meta.repository, 'pull_request', number)
        row.change_request.number = number
        row.change_request.url = f'https://github.com/owner/repo/pull/{number}'
        row.workspace = workspace
        data.tasks.append(row)
        selection.selected_ids.append(row.id)
        selection.generation_keys[row.id] = selection.generation_keys[data.tasks[0].id]
    selection.fingerprint = sha256({'tasks': [[key, selection.generation_keys[key]] for key in selection.selected_ids]})
    coverage = data.meta.coverage
    coverage.discovery.matched = coverage.discovery.selected = coverage.selected = 3
    for counts in (data.meta.counts, coverage.collect, coverage.filter, coverage.generate):
        counts.input = counts.succeeded = 3
    write_json(dataset, data)
    frozen = dataset.read_bytes()
    monkeypatch.setenv('HOST_KEY', 'private')
    config = _setup(
        tmp_path,
        """set -eu
test "$PROBE" = visible
test -z "${HOST_KEY+x}${OPENAI_API_KEY+x}${OPENCODE_AUTH_CONTENT+x}"
test "$(cat /repo/src/value.py)" = "value = 1"
test ! -e /repo/src/human-only.py
test ! -e "$HOME/marker"
python -c 'from pathlib import Path; (Path.home() / "marker").touch()'
""",
    )
    with (
        patch.object(GitCache, 'fetch', side_effect=AssertionError('unexpected network fetch')),
        patch.object(preflight, 'prepare_workspace', wraps=preflight.prepare_workspace) as prepare,
        patch.object(preflight, 'run_process', wraps=preflight.run_process) as run,
    ):
        preflight.preflight(config, dataset)
    before = data.tasks[0].revisions.before
    assert sorted((call.args[1], call.args[3]) for call in prepare.call_args_list) == [(before, '.'), (before, 'src')]
    assert run.call_count == 2
    assert dataset.read_bytes() == frozen


def test_preflight_rejects_setup_changes_even_if_excluded(tmp_path: Path) -> None:
    """A scoring exclusion must not mask a setup that edits the tracked source."""
    dataset = _inputs(tmp_path).dataset
    config = _setup(tmp_path, 'echo changed > /repo/src/value.py\n')
    with pytest.raises(BenchmarkError) as caught:
        preflight.preflight(config, dataset)
    assert caught.value.code == 'setup_changed_source'


def test_cache_round_trip_and_agent_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A normal offline run consumes the verified archive only during setup."""
    inputs = _inputs(tmp_path)
    config = _setup(
        tmp_path,
        """set -eu
if test -f /benchmark-runtime/save-setup; then
    test -z "${OPENAI_API_KEY+x}"
    echo private-build > "$HOME/setup.tar.gz"
else
    test "$(cat /benchmark-setup.tar.gz)" = private-build
    test ! -w /benchmark-setup.tar.gz
    test ! -e "$HOME/setup.tar.gz"
    echo restored
fi
""",
        cache=True,
    )
    monkeypatch.setenv('HOST_KEY', 'dummy-key')
    preflight.preflight(config, inputs.dataset)
    with patch.object(preflight, 'run_process', wraps=preflight.run_process) as process:
        preflight.preflight(config, inputs.dataset)
        assert process.call_count == 1
    monkeypatch.setattr(coordinator, 'provision_opencode', lambda *args, **kwargs: inputs.runtime)
    code, directory = run(config, inputs.dataset, output=tmp_path / 'output', progress='off')
    assert code == 0
    assert 'setup cache hit' in (directory / 'run.log').read_text()
    assert next(directory.rglob('setup.log')).read_text().strip() == 'restored'
    assert read_report(directory).tasks[0].execution.status == 'completed'
    archive = next((tmp_path / 'cache/setup').glob('*/setup.tar.gz'))
    moved = archive.parent.rename(archive.parent.with_name('a' * 64))
    with pytest.raises(BenchmarkError, match='Invalid setup cache'):
        verified_archive(moved)
    moved.rename(archive.parent)
    archive.write_bytes(b'changed')
    with pytest.raises(BenchmarkError, match='Invalid setup cache'):
        verified_archive(archive.parent)


def test_failed_restore_is_never_published(tmp_path: Path) -> None:
    """Even a successful cold build is unusable until restore has passed."""
    dataset = _inputs(tmp_path).dataset
    config = _setup(tmp_path, 'test -f /benchmark-runtime/save-setup && echo test > "$HOME/setup.tar.gz"', cache=True)
    with pytest.raises(BenchmarkError) as caught:
        preflight.preflight(config, dataset)
    assert caught.value.code == 'setup_failed'
    assert not list((tmp_path / 'cache/setup').glob('*/setup.tar.gz'))


def test_setup_cannot_publish_symlinks(tmp_path: Path) -> None:
    """Host-side verification must not follow symlinks created by setup."""
    link = tmp_path / 'setup.tar.gz'
    link.symlink_to(tmp_path / 'missing')
    with pytest.raises(BenchmarkError, match='regular'):
        archive_digest(link)
