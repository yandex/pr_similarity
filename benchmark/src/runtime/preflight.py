"""Check before-only source and setup without provisioning an agent or opening credentials."""

import shutil
import threading
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from benchmark.config import RunConfig
from benchmark.errors import BenchmarkError
from benchmark.execution.bubblewrap import resolve_bubblewrap
from benchmark.execution.process import run_process
from benchmark.execution.python_runtime import PythonRuntime, prepare_python
from benchmark.execution.sandbox import Sandbox
from benchmark.execution.setup_cache import archive_digest, cache_entry, verified_archive
from benchmark.local_resources import read_local_resource
from benchmark.models.basket import BasketRecord
from benchmark.persistence.storage import bytes_sha256, file_lock
from benchmark.validation.basket import load_basket
from benchmark.vcs.git import GitCache
from benchmark.vcs.workspace import capture_changes, prepare_workspace


def _check(
    config: RunConfig,
    row: BasketRecord,
    git: GitCache,
    python: PythonRuntime,
    bwrap: Path,
    root: Path,
    archive: Path | None = None,
) -> None:
    """Make one private checkout and run only the declared setup in it."""
    workspace = prepare_workspace(git, row.revisions.before, root / 'source', row.workspace)
    sandbox = Sandbox(
        str(bwrap), workspace.root, workspace.cwd, root / 'home', root / 'runtime', Path('/usr/bin/true'), python
    )
    sandbox.preflight()
    agent = config.data.agent
    sandbox.prepare_python(bindings=agent.env)
    if agent.setup is None:
        return
    script = read_local_resource(Path(agent.setup.script))
    setup = config.identity().setup
    if setup is None or bytes_sha256(script) != setup.sha256:
        raise BenchmarkError('resource_changed', 'Setup changed after configuration was loaded.')
    (sandbox.runtime_files / 'setup.sh').write_bytes(script)
    if agent.env.get('PRSIM_SETUP_CACHE') == '1' and archive is None:
        (sandbox.runtime_files / 'save-setup').touch()
    result = run_process(
        sandbox.command(['/bin/bash', '/benchmark-runtime/setup.sh'], setup_archive=archive),
        env=sandbox.environment(agent.env),
        cwd=workspace.root,
        timeout=agent.setup.timeout_seconds,
        grace=config.data.shutdown.grace_seconds,
        cancel=threading.Event(),
        log=root / 'setup.log',
    )
    if result.status != 'completed':
        logs = Path(mkdtemp(prefix='preflight-', dir=config.data.provisioning.cache_dir))
        shutil.copyfile(root / 'setup.log', logs / 'setup.log')
        raise BenchmarkError('setup_failed', f'Setup {result.status}. See {logs / "setup.log"}.', exit_code=1)
    print(f'  Setup completed in {result.duration_seconds:.2f} s.', flush=True)
    sandbox.check_python(bindings=agent.env)
    if capture_changes(workspace, []).diff:
        raise BenchmarkError('setup_changed_source', 'Setup left changes in the source diff.', exit_code=1)


def _prepare(config: RunConfig, row: BasketRecord, git: GitCache, python: PythonRuntime, bwrap: Path) -> None:
    """Publish only after a second, independent checkout passes the same probes."""
    entry = cache_entry(config, row, python)
    with TemporaryDirectory(prefix='benchmark-preflight-') as temporary:
        root = Path(temporary)
        if entry is None:
            _check(config, row, git, python, bwrap, root)
            return
        entry.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with file_lock(entry.with_suffix('.lock'), wait_forever=True):
            existing = verified_archive(entry)
            if existing is not None:
                _check(config, row, git, python, bwrap, root, existing)
                print('  Verified cached setup.')
                return
            _check(config, row, git, python, bwrap, root)
            archive = root / 'home/setup.tar.gz'
            digest = archive_digest(archive)
            with TemporaryDirectory(prefix='benchmark-restore-') as other:
                _check(config, row, git, python, bwrap, Path(other), archive)
            with TemporaryDirectory(dir=entry.parent) as stage:
                saved = Path(stage) / 'setup.tar.gz'
                shutil.copyfile(archive, saved)
                if archive_digest(saved) != digest:
                    raise BenchmarkError('setup_cache_corrupt', 'Setup archive changed during publication.')
                (Path(stage) / 'sha256').write_text(f'{entry.name} {digest}')
                Path(stage).rename(entry)
            print('  Built and verified setup in a second workspace.')


def preflight(config: RunConfig, dataset: Path) -> None:
    """Check each distinct before revision and working directory once."""
    rows = load_basket(dataset).rows
    unique = {
        (row.source.fetch_url, row.revisions.before, row.revisions.before_tree, row.workspace): row for row in rows
    }
    cache = Path(config.data.provisioning.cache_dir)
    settings = config.data
    bwrap = resolve_bubblewrap(
        settings.sandbox.executable,
        cache,
        auto_install=settings.sandbox.auto_install,
        timeout=settings.provisioning.download_timeout_seconds,
    )
    python = prepare_python(cache)
    with python.bins:
        for index, row in enumerate(unique.values(), 1):
            print(f'[{index}/{len(unique)}] Checking {row.revisions.before[:12]}', flush=True)
            git = GitCache(
                cache / 'git',
                row.source.fetch_url,
                timeout=settings.git.timeout_seconds,
                initial_depth=settings.git.initial_depth,
                max_depth=settings.git.max_depth,
                max_transfer_bytes=settings.git.max_transfer_bytes,
            )
            git.ensure([row.revisions.before], fetch_refs=row.source.fetch_refs)
            if git.run('rev-parse', row.revisions.before + '^{tree}').decode().strip() != row.revisions.before_tree:
                raise BenchmarkError('reference_mismatch', 'Before tree differs from the frozen basket.')
            _prepare(config, row, git, python, bwrap)
    print(f'Preflight passed. Workspaces checked: {len(unique)}. No model calls.')
