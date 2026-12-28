"""Check before-only source and setup without provisioning an agent or opening credentials."""

import shutil
import signal
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from benchmark.config import RunConfig
from benchmark.errors import BenchmarkError
from benchmark.execution.bin_projection import BinProjection
from benchmark.execution.bubblewrap import resolve_bubblewrap
from benchmark.execution.cancellation import check_cancelled
from benchmark.execution.process import run_process
from benchmark.execution.python_runtime import PythonRuntime, prepare_python
from benchmark.execution.sandbox import Sandbox
from benchmark.execution.setup_cache import (
    archive_digest,
    archive_name,
    cache_entry,
    verified_archive,
    verified_wheels,
    wheel_digest,
    wheel_entry,
)
from benchmark.models.basket import BasketRecord
from benchmark.persistence.storage import file_lock
from benchmark.runtime.lifecycle import Stop
from benchmark.validation.basket import load_basket
from benchmark.vcs.git import GitCache
from benchmark.vcs.workspace import check_setup_source, prepare_workspace


def _label(row: BasketRecord) -> str:
    """Keep concurrent messages identifiable and escape control characters in paths."""
    return f'{row.revisions.before[:12]} {row.workspace!a}'


def _run_setup(
    config: RunConfig,
    sandbox: Sandbox,
    cancel: threading.Event,
    log: Path,
    *arguments: str,
    archive: Path | None = None,
    wheels: Path | None = None,
) -> float:
    """Run the verified script with the same timeout and cancellation for each phase."""
    agent = config.data.agent
    assert agent.setup is not None
    command = ['/bin/bash', '/benchmark-runtime/setup.sh', *arguments]
    result = run_process(
        sandbox.command(command, setup_archive=archive, wheels=wheels),
        env=sandbox.environment(agent.env),
        cwd=sandbox.source,
        timeout=agent.setup.timeout_seconds,
        grace=config.data.shutdown.grace_seconds,
        cancel=cancel,
        log=log,
    )
    check_cancelled(cancel)
    if result.status != 'completed':
        raise BenchmarkError('setup_failed', f'Setup {result.status}.', exit_code=1)
    return result.duration_seconds


def _wheels(config: RunConfig, sandbox: Sandbox, cancel: threading.Event, log: Path) -> Path | None:
    """Let one worker fill the cache without mounting any task source."""
    entry = wheel_entry(config, sandbox.python)
    if entry is None:
        return None
    entry.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock(entry.with_suffix('.lock'), wait_forever=True, cancel=cancel):
        existing = verified_wheels(entry)
        if existing is not None:
            print('  Reusing verified wheels.', flush=True)
            return existing
        with TemporaryDirectory(dir=entry.parent) as stage:
            files = Path(stage) / 'files'
            files.mkdir()
            # The worker that downloads must start its build as clean as all other workers.
            root = log.parent / 'download'
            empty = replace(sandbox, source=files, cwd=files, home=root / 'home', runtime_files=root / 'runtime')
            (empty.runtime_files / 'setup.sh').write_bytes(config.read_setup())
            empty.prepare_python(bindings=config.data.agent.env, cancel=cancel)
            elapsed = _run_setup(config, empty, cancel, log, '--download-wheels')
            (Path(stage) / 'sha256').write_text(f'{entry.name} {wheel_digest(files)}')
            check_cancelled(cancel)
            Path(stage).rename(entry)
        print(f'  Downloaded shared wheels in {elapsed:.2f} s.', flush=True)
        return entry / 'files'


def _check(
    config: RunConfig,
    row: BasketRecord,
    git: GitCache,
    python: PythonRuntime,
    bwrap: Path,
    root: Path,
    archive: Path | None = None,
    *,
    save: bool = False,
) -> None:
    """Make one private checkout and run only the declared setup in it."""
    cancel = git.stop or threading.Event()
    workspace = prepare_workspace(git, row.revisions.before, root / 'source', row.workspace)
    sandbox = Sandbox(str(bwrap), workspace.root, workspace.cwd, root / 'home', root / 'runtime', None, python)
    sandbox.preflight(cancel=cancel)
    agent = config.data.agent
    log = root / 'setup.log'
    downloads = root / 'wheels.log'
    try:
        sandbox.prepare_python(bindings=agent.env, cancel=cancel)
        if agent.setup is None:
            return
        (sandbox.runtime_files / 'setup.sh').write_bytes(config.read_setup())
        wheels = None
        if save:
            wheels = _wheels(config, sandbox, cancel, downloads)
            (sandbox.runtime_files / 'save-setup').touch()
        elapsed = _run_setup(config, sandbox, cancel, log, archive=archive, wheels=wheels)
        sandbox.check_python(bindings=agent.env, cancel=cancel)
    except (BenchmarkError, ValueError) as error:
        if isinstance(error, BenchmarkError) and error.code not in ('setup_failed', 'python_preflight_failed'):
            raise
        logs = Path(mkdtemp(prefix='preflight-', dir=config.data.provisioning.cache_dir))
        sandbox.save_python_logs(logs)
        for path in (root / 'download/runtime').glob('python-*.log'):
            shutil.copyfile(path, logs / f'download-{path.name}')
        for path in (log, downloads):
            if path.is_file():
                shutil.copyfile(path, logs / path.name)
        if isinstance(error, BenchmarkError):
            raise BenchmarkError(error.code, f'{error.message} See {logs}.', exit_code=error.exit_code) from error
        raise BenchmarkError(
            'python_preflight_failed', f'Invalid Python probe output. See {logs}.', exit_code=1
        ) from error
    check_setup_source(workspace)
    print(f'  {_label(row)} Setup completed in {elapsed:.2f} s.', flush=True)


def _prepare(config: RunConfig, row: BasketRecord, git: GitCache, python: PythonRuntime, bwrap: Path) -> None:
    """Publish only after a second, independent checkout passes the same probes."""
    entry = cache_entry(config, row, python)
    with TemporaryDirectory(prefix='benchmark-preflight-') as temporary:
        root = Path(temporary)
        if entry is None:
            _check(config, row, git, python, bwrap, root)
            return
        entry.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock(entry.with_suffix('.lock'), wait_forever=True, cancel=git.stop):
            existing = verified_archive(entry, config)
            if existing is not None:
                _check(config, row, git, python, bwrap, root, existing)
                print(f'  {_label(row)} Verified cached setup.', flush=True)
                return
            _check(config, row, git, python, bwrap, root, save=True)
            archive = root / 'home' / archive_name(config)
            digest = archive_digest(archive)
            with TemporaryDirectory(prefix='benchmark-restore-') as other:
                _check(config, row, git, python, bwrap, Path(other), archive)
            check_cancelled(git.stop)
            with TemporaryDirectory(dir=entry.parent) as stage:
                saved = Path(stage) / archive.name
                shutil.copyfile(archive, saved)
                if archive_digest(saved) != digest:
                    raise BenchmarkError('setup_cache_corrupt', 'Setup archive changed during publication.')
                (Path(stage) / 'sha256').write_text(f'{entry.name} {digest}')
                check_cancelled(git.stop)
                Path(stage).rename(entry)
            print(f'  {_label(row)} Built and verified setup in a second workspace.', flush=True)


def _run(config: RunConfig, dataset: Path, stop: Stop) -> int:
    """Share one Python projection and stop all pending checks on the first failure."""
    groups: dict[tuple[str, str, str, str], list[BasketRecord]] = {}
    for row in load_basket(dataset).rows:
        key = (row.source.fetch_url, row.revisions.before, row.revisions.before_tree, row.workspace)
        groups.setdefault(key, []).append(row)
    settings = config.data
    cache = Path(settings.provisioning.cache_dir)
    bwrap = resolve_bubblewrap(
        settings.sandbox.executable,
        cache,
        auto_install=settings.sandbox.auto_install,
        timeout=settings.provisioning.download_timeout_seconds,
        cancel=stop,
    )
    python = replace(prepare_python(cache, cancel=stop), bins=BinProjection(cancel=stop))

    def check(item: tuple[int, list[BasketRecord]]) -> None:
        """Combine delivery hints without modifying the frozen task records."""
        if stop.is_set():
            return
        index, rows = item
        row = rows[0]
        before = row.revisions.before
        try:
            print(f'[{index}/{len(groups)}] Checking {_label(row)}', flush=True)
            git = GitCache(
                cache / 'git',
                row.source.fetch_url,
                timeout=settings.git.timeout_seconds,
                initial_depth=settings.git.initial_depth,
                max_depth=settings.git.max_depth,
                max_transfer_bytes=settings.git.max_transfer_bytes,
                stop=stop,
            )
            refs = list(dict.fromkeys(ref for task in rows for ref in task.source.fetch_refs))
            git.ensure([before], fetch_refs=refs)
            if git.run('rev-parse', before + '^{tree}').decode().strip() != row.revisions.before_tree:
                raise BenchmarkError('reference_mismatch', 'Before tree differs from the frozen basket.')
            _prepare(config, row, git, python, bwrap)
        except BenchmarkError as error:
            # Do not let a sibling's cancellation hide the failure that triggered it.
            if error.code == 'operation_cancelled' and stop.is_set():
                return
            stop.set()
            raise BenchmarkError(error.code, f'{_label(row)} {error.message}', exit_code=error.exit_code) from error
        except BaseException:
            stop.set()
            raise

    with python.bins, ThreadPoolExecutor(max_workers=settings.workers) as pool:
        list(pool.map(check, enumerate(groups.values(), 1)))
    return len(groups)


def preflight(config: RunConfig, dataset: Path) -> None:
    """Check each distinct before revision and working directory once."""
    stop = Stop()
    with ExitStack() as cleanup:
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGINT, signal.SIGTERM):
                previous = signal.signal(number, stop.signal)
                cleanup.callback(signal.signal, number, previous)
        try:
            count = _run(config, dataset, stop)
        except BenchmarkError as error:
            if error.code != 'operation_cancelled' or stop.signal_number is None:
                raise
    if stop.signal_number is not None:
        raise BenchmarkError('operation_cancelled', 'Preflight interrupted.', exit_code=128 + stop.signal_number)
    print(f'Preflight passed. Workspaces checked: {count}. No model calls.')
