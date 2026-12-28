"""Offline setup checks with a real Git cache, bubblewrap and private Python."""

import os
import signal
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from benchmark.config import RunConfig, load_config
from benchmark.errors import BenchmarkError
from benchmark.execution.cancellation import check_cancelled
from benchmark.execution.process import run_process
from benchmark.execution.python_runtime import PythonRuntime
from benchmark.execution.setup_cache import archive_digest, verified_archive, verified_wheels, wheel_digest
from benchmark.models.basket import BasketRecord, BasketV3
from benchmark.models.sources import task_identity
from benchmark.persistence.storage import read_json, sha256, write_json
from benchmark.presentation.report import read_report
from benchmark.runtime import coordinator, preflight
from benchmark.runtime.runner import run
from benchmark.vcs.git import GitCache
from python_fixtures import python_receipt
from test_artifact_workflow import _inputs


def _setup(root: Path, script: str, *, cache: str | None = None, wheels: bool = False) -> RunConfig:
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
        data['agent']['env']['PRSIM_SETUP_CACHE'] = cache
    if wheels:
        data['agent']['env']['PRSIM_SETUP_WHEELS'] = '1'
    path.write_text(yaml.safe_dump(data))
    return load_config(path)


def _workspaces(root: Path, *extra: str, dataset: Path | None = None) -> Path:
    """Keep the original root workspace and append requests for the same revision."""
    dataset = dataset or _inputs(root).dataset
    data = BasketV3.model_validate(read_json(dataset))
    selection = data.meta.selection
    for number, workspace in enumerate(extra, 2):
        row = data.tasks[0].model_copy(deep=True)
        row.id = task_identity(data.meta.repository, 'pull_request', number)
        row.change_request.number = number
        row.change_request.url = f'https://github.com/owner/repo/pull/{number}'
        row.workspace = workspace
        data.tasks.append(row)
        selection.selected_ids.append(row.id)
        selection.generation_keys[row.id] = selection.generation_keys[data.tasks[0].id]
    for number, row in enumerate(data.tasks, 1):
        row.source.fetch_refs = ['refs/heads/main', f'refs/pull/{number}/head']
        row.provenance.retrieval.source_sha256 = sha256(row.source.to_wire())
    selection.fingerprint = sha256({'tasks': [[key, selection.generation_keys[key]] for key in selection.selected_ids]})
    coverage = data.meta.coverage
    coverage.discovery.matched = coverage.discovery.selected = coverage.selected = len(data.tasks)
    for counts in (data.meta.counts, coverage.collect, coverage.filter, coverage.generate):
        counts.input = counts.succeeded = len(data.tasks)
    write_json(dataset, data)
    return dataset


def test_preflight_once_per_before_and_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Three requests share a revision, two also share a working directory."""
    dataset = _workspaces(tmp_path, '.', 'src')
    frozen = dataset.read_bytes()
    monkeypatch.setenv('HOST_KEY', 'private')
    config = _setup(
        tmp_path,
        """set -eu
test "$PROBE" = visible
test ! -e /benchmark-bin/opencode
test -z "${HOST_KEY+x}${OPENAI_API_KEY+x}${OPENCODE_AUTH_CONTENT+x}"
test "$(cat /repo/src/value.py)" = "value = 1"
test ! -e /repo/src/human-only.py
test ! -e "$HOME/marker"
python -c 'from pathlib import Path; (Path.home() / "marker").touch()'
""",
    )
    with (
        patch.object(GitCache, 'fetch', side_effect=AssertionError('unexpected network fetch')),
        patch.object(GitCache, 'ensure', autospec=True, side_effect=GitCache.ensure) as ensure,
        patch.object(preflight, 'prepare_workspace', wraps=preflight.prepare_workspace) as prepare,
        patch.object(preflight, 'run_process', wraps=preflight.run_process) as run,
    ):
        preflight.preflight(config, dataset)
    before = preflight.load_basket(dataset).rows[0].revisions.before
    assert [(call.args[1], call.args[3]) for call in prepare.call_args_list] == [(before, '.'), (before, 'src')]
    assert [call.kwargs['fetch_refs'] for call in ensure.call_args_list] == [
        ['refs/heads/main', 'refs/pull/1/head', 'refs/pull/2/head'],
        ['refs/heads/main', 'refs/pull/3/head'],
    ]
    assert run.call_count == 2
    assert dataset.read_bytes() == frozen


@pytest.mark.parametrize('interrupt', [False, True])
def test_parallel_preflight_cancels_active_and_pending_checks(tmp_path: Path, interrupt: bool) -> None:
    """Two active child processes stop before private state is removed. A third check never starts."""
    dataset = _workspaces(tmp_path, 'src', 'pending')
    config = load_config(tmp_path / 'config.yaml', workers=2)
    previous = signal.getsignal(signal.SIGINT)
    active = threading.Barrier(2, timeout=10)
    roots: dict[str, Path] = {}
    cancelled: list[str] = []

    def check(
        config: RunConfig, row: BasketRecord, git: GitCache, python: PythonRuntime, bwrap: Path, root: Path
    ) -> None:
        """Replace only the sandbox check with a local, cancellable child."""
        roots[row.workspace] = root
        assert git.stop is not None and row.workspace != 'pending'

        def started() -> None:
            active.wait()
            if row.workspace == 'src':
                if interrupt:
                    assert signal.getsignal(signal.SIGINT) != previous
                    os.kill(os.getpid(), signal.SIGINT)
                else:
                    raise BenchmarkError('setup_failed', 'Setup failed.', exit_code=1)

        result = run_process(
            [sys.executable, '-c', 'import time; time.sleep(30)'],
            env={},
            cwd=root,
            timeout=15,
            grace=0.1,
            cancel=git.stop,
            log=root / 'setup.log',
            on_start=started,
        )
        assert result.status == 'cancelled'
        cancelled.append(row.workspace)
        check_cancelled(git.stop)

    with (
        patch.object(preflight, 'prepare_python', return_value=PythonRuntime(tmp_path, python_receipt())) as prepare,
        patch.object(preflight, 'resolve_bubblewrap', return_value=tmp_path / 'unused'),
        patch.object(preflight, '_check', check),
        pytest.raises(BenchmarkError) as caught,
    ):
        preflight.preflight(config, dataset)
    assert prepare.call_count == 1
    assert set(roots) == {'.', 'src'}
    assert not any(root.exists() for root in roots.values())
    assert set(cancelled) == ({'.', 'src'} if interrupt else {'.'})
    assert signal.getsignal(signal.SIGINT) == previous
    assert caught.value.code == ('operation_cancelled' if interrupt else 'setup_failed')
    assert caught.value.exit_code == (130 if interrupt else 1)
    if not interrupt:
        assert "'src'" in caught.value.message


def test_changed_setup_is_rejected_before_launch(tmp_path: Path) -> None:
    """Preflight and frozen agent input must agree on the script bytes."""
    inputs = _inputs(tmp_path)
    config = _setup(tmp_path, 'true\n')
    (tmp_path / 'setup.sh').write_text('false\n')
    with pytest.raises(BenchmarkError) as caught:
        preflight.preflight(config, inputs.dataset)
    assert caught.value.code == 'resource_changed'


def test_cache_typo_cannot_silently_disable_source_checks(tmp_path: Path) -> None:
    """Reject misspelled cache modes while loading the configuration."""
    _inputs(tmp_path)
    with pytest.raises(BenchmarkError, match='PRSIM_SETUP_CACHE'):
        _setup(tmp_path, 'true\n', cache='ztsd')


def test_parallel_wheels_are_source_free_and_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Download once and reuse across two preflight workspaces and a cold run."""
    inputs = _inputs(tmp_path)
    dataset = tmp_path / 'parallel.json'
    dataset.write_bytes(inputs.dataset.read_bytes())
    _workspaces(tmp_path, 'src', dataset=dataset)
    _setup(
        tmp_path,
        """set -eu
if [[ ${1:-} == --download-wheels ]]; then
    test "$PWD" = /repo
    test -z "$(ls -A /repo)"
    test -z "${OPENAI_API_KEY+x}${OPENCODE_AUTH_CONTENT+x}"
    test ! -e /benchmark-bin/opencode
    touch "$HOME/download-marker" "$VIRTUAL_ENV/download-marker"
    echo binary > /repo/demo.whl
elif [[ -f /benchmark-setup.tar.gz ]]; then
    test ! -e /benchmark-wheels
else
    test ! -e "$HOME/download-marker"
    test ! -e "$VIRTUAL_ENV/download-marker"
    test "$(cat /benchmark-wheels/demo.whl)" = binary
    test ! -w /benchmark-wheels/demo.whl
    test ! -e /benchmark-wheels/sha256
    if [[ -f /benchmark-runtime/save-setup ]]; then
        echo build > "$HOME/setup.tar.gz"
    fi
    echo wheels
fi
""",
        cache='1',
        wheels=True,
    )
    config = load_config(tmp_path / 'config.yaml', workers=2)
    monkeypatch.setenv('HOST_KEY', 'dummy-key')
    with patch.object(preflight, 'run_process', wraps=preflight.run_process) as process:
        preflight.preflight(config, dataset)
    assert sum('--download-wheels' in call.args[0] for call in process.call_args_list) == 1
    (entry,) = (tmp_path / 'cache/wheels').glob('*/files')
    assert verified_wheels(entry.parent) == entry
    (tmp_path / 'cache/setup').rename(tmp_path / 'saved-builds')
    monkeypatch.setattr(coordinator, 'provision_opencode', lambda *args, **kwargs: inputs.runtime)
    code, directory = run(config, inputs.dataset, output=tmp_path / 'output', progress='off')
    assert code == 0
    assert next(directory.rglob('setup.log')).read_text().strip() == 'wheels'
    assert verified_wheels(entry.parent) == entry
    (entry / 'demo.whl').write_bytes(b'changed')
    with pytest.raises(BenchmarkError, match='Invalid setup cache'):
        verified_wheels(entry.parent)


def test_bad_wheel_download_is_not_published(tmp_path: Path) -> None:
    """A missing file or a link must never be mounted as a wheel."""
    dataset = _inputs(tmp_path).dataset
    config = _setup(tmp_path, 'ln -s /etc/passwd /repo/demo.whl\n', cache='1', wheels=True)
    with pytest.raises(BenchmarkError, match='regular'):
        preflight.preflight(config, dataset)
    assert not list((tmp_path / 'cache/wheels').glob('*/files'))
    with pytest.raises(BenchmarkError, match='only .whl'):
        wheel_digest(tmp_path)


def test_preflight_keeps_diagnostics_for_broken_python(tmp_path: Path) -> None:
    """Setup can exit successfully after damaging the private Python environment."""
    dataset = _inputs(tmp_path).dataset
    config = _setup(tmp_path, 'echo prepared\nrm "$HOME/.venv/pyvenv.cfg"\n')
    with pytest.raises(BenchmarkError) as caught:
        preflight.preflight(config, dataset)
    assert caught.value.code == 'python_preflight_failed'
    logs = next((tmp_path / 'cache').glob('preflight-*'))
    assert str(logs) in caught.value.message
    assert (logs / 'setup.log').read_text() == 'prepared\n'
    assert 'Attempt prefix changed' in (logs / 'python-check.log').read_text()


def test_preflight_rejects_setup_changes_even_if_excluded(tmp_path: Path) -> None:
    """A scoring exclusion must not mask a setup that edits the tracked source."""
    dataset = _inputs(tmp_path).dataset
    config = _setup(tmp_path, 'echo changed > /repo/src/value.py\n')
    with pytest.raises(BenchmarkError) as caught:
        preflight.preflight(config, dataset)
    assert caught.value.code == 'setup_changed_source'


@pytest.mark.parametrize(('cache', 'suffix'), [('1', 'gz'), ('zstd', 'zst')])
def test_cache_round_trip_and_agent_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache: str, suffix: str
) -> None:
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
""".replace('tar.gz', f'tar.{suffix}'),
        cache=cache,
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
    archive = next((tmp_path / 'cache/setup').glob(f'*/setup.tar.{suffix}'))
    other = archive.with_suffix('.gz' if suffix == 'zst' else '.zst')
    other.touch()
    with pytest.raises(BenchmarkError, match='Invalid setup cache'):
        verified_archive(archive.parent, config)
    other.unlink()
    archive.rename(other)
    with pytest.raises(BenchmarkError, match='Invalid setup cache'):
        verified_archive(archive.parent, config)
    other.rename(archive)
    moved = archive.parent.rename(archive.parent.with_name('a' * 64))
    with pytest.raises(BenchmarkError, match='Invalid setup cache'):
        verified_archive(moved, config)
    moved.rename(archive.parent)
    archive.write_bytes(b'changed')
    with pytest.raises(BenchmarkError, match='Invalid setup cache'):
        verified_archive(archive.parent, config)


def test_failed_restore_is_never_published(tmp_path: Path) -> None:
    """Even a successful cold build is unusable until restore has passed."""
    dataset = _inputs(tmp_path).dataset
    config = _setup(tmp_path, 'test -f /benchmark-runtime/save-setup && echo test > "$HOME/setup.tar.gz"', cache='1')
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
