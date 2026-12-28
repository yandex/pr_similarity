"""Private, opt-in setup archives produced only by a credential-free preflight."""

import hashlib
import platform
from collections.abc import Callable
from pathlib import Path

from benchmark.config import RunConfig
from benchmark.errors import BenchmarkError
from benchmark.execution.python_runtime import PythonRuntime
from benchmark.models.basket import BasketRecord
from benchmark.persistence.storage import sha256

_ARCHIVES = {'1': 'setup.tar.gz', 'zstd': 'setup.tar.zst'}


def archive_name(config: RunConfig) -> str:
    """Keep the original gzip contract for setups that opt in with '1'."""
    return _ARCHIVES[config.data.agent.env['PRSIM_SETUP_CACHE']]


def _setup_inputs(config: RunConfig, python: PythonRuntime | None) -> dict[str, object] | None:
    """Bind reusable files to the declared setup, environment and measured interpreter."""
    agent = config.data.agent
    if not agent.setup or agent.env.get('PRSIM_SETUP_CACHE') not in _ARCHIVES:
        return None
    if python is None:
        raise BenchmarkError('python_runtime_missing', 'Setup caching requires a measured Python runtime.')
    return {
        'format': 1,
        'python': python.receipt.content_sha256,
        'machine': platform.machine(),
        'libc': platform.libc_ver(),
        'setup': config.identity().setup,
        'env': agent.env,
    }


def cache_entry(config: RunConfig, row: BasketRecord, python: PythonRuntime | None) -> Path | None:
    """Keep the original archive identity for each exact before snapshot."""
    inputs = _setup_inputs(config, python)
    if inputs is None:
        return None
    inputs.update(
        source=row.source.fetch_url,
        before=row.revisions.before,
        tree=row.revisions.before_tree,
        workspace=row.workspace,
    )
    return Path(config.data.provisioning.cache_dir) / 'setup' / sha256(inputs)


def wheel_entry(config: RunConfig, python: PythonRuntime | None) -> Path | None:
    """Only downloads made in an empty checkout can be shared across revisions."""
    if config.data.agent.env.get('PRSIM_SETUP_WHEELS') != '1':
        return None
    inputs = _setup_inputs(config, python)
    if inputs is None:
        return None
    return Path(config.data.provisioning.cache_dir) / 'wheels' / sha256(inputs)


def archive_digest(path: Path) -> str:
    """Never follow setup-produced links from outside the sandbox."""
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise BenchmarkError('invalid_setup_archive', 'Setup must produce a regular, private archive.')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def wheel_digest(directory: Path) -> str:
    """Reject links, nested directories and unexpected files before a read-only mount."""
    if directory.is_symlink() or not directory.is_dir():
        raise BenchmarkError('invalid_setup_wheels', 'Expected a private wheel directory.')
    files = list(directory.iterdir())
    if not files or any(path.suffix != '.whl' for path in files):
        raise BenchmarkError('invalid_setup_wheels', 'Wheel download must provide only .whl files.')
    return sha256({path.name: archive_digest(path) for path in files})


def _verify(entry: Path, payload: Path, digest: Callable[[Path], str]) -> Path:
    """Bind each receipt to both the cache key and all mounted bytes."""
    receipt = entry / 'sha256'
    failed = BenchmarkError(
        'setup_cache_corrupt',
        f'Invalid setup cache. Remove {entry.parent.name}/{entry.name} under provisioning.cache_dir and rerun preflight.',
    )
    if entry.is_symlink() or not entry.is_dir() or receipt.is_symlink() or not receipt.is_file():
        raise failed
    try:
        if {path.name for path in entry.iterdir()} != {'sha256', payload.name}:
            raise ValueError('Unexpected cache contents.')
        expected = f'{entry.name} {digest(payload)}'.encode()
        with receipt.open('rb') as stream:
            valid = stream.read(len(expected) + 1) == expected
    except (OSError, ValueError, BenchmarkError) as error:
        raise failed from error
    if not valid:
        raise failed
    return payload


def verified_archive(entry: Path | None, config: RunConfig) -> Path | None:
    """A missing entry allows a cold setup. Damaged entries require explicit removal."""
    if entry is None or not (entry.exists() or entry.is_symlink()):
        return None
    return _verify(entry, entry / archive_name(config), archive_digest)


def verified_wheels(entry: Path | None) -> Path | None:
    """Mount only the wheel files, leaving cache metadata on the host."""
    if entry is None or not (entry.exists() or entry.is_symlink()):
        return None
    return _verify(entry, entry / 'files', wheel_digest)
