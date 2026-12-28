"""Private, opt-in setup archives produced only by a credential-free preflight."""

import hashlib
import platform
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


def cache_entry(config: RunConfig, row: BasketRecord, python: PythonRuntime | None) -> Path | None:
    """Bind reusable files to the exact source, setup and base interpreter."""
    agent = config.data.agent
    if not agent.setup or agent.env.get('PRSIM_SETUP_CACHE') not in _ARCHIVES:
        return None
    if python is None:
        raise BenchmarkError('python_runtime_missing', 'Setup caching requires a measured Python runtime.')
    key = sha256(
        {
            'format': 1,
            'source': row.source.fetch_url,
            'before': row.revisions.before,
            'tree': row.revisions.before_tree,
            'workspace': row.workspace,
            'python': python.receipt.content_sha256,
            'machine': platform.machine(),
            'libc': platform.libc_ver(),
            'setup': config.identity().setup,
            'env': agent.env,
        }
    )
    return Path(config.data.provisioning.cache_dir) / 'setup' / key


def archive_digest(path: Path) -> str:
    """Never follow setup-produced links from outside the sandbox."""
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise BenchmarkError('invalid_setup_archive', 'Setup must produce a regular, private archive.')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def verified_archive(entry: Path | None, config: RunConfig) -> Path | None:
    """A missing entry allows a cold setup. Damaged entries require explicit removal."""
    if entry is None or not (entry.exists() or entry.is_symlink()):
        return None
    receipt = entry / 'sha256'
    failed = BenchmarkError(
        'setup_cache_corrupt',
        f'Invalid setup cache. Remove setup/{entry.name} under provisioning.cache_dir and rerun preflight.',
    )
    if entry.is_symlink() or not entry.is_dir() or receipt.is_symlink() or not receipt.is_file():
        raise failed
    try:
        (archive,) = (path for path in entry.iterdir() if path.name in _ARCHIVES.values())
        if archive.name != archive_name(config):
            raise ValueError('Setup archive format mismatch.')
        expected = f'{entry.name} {archive_digest(archive)}'.encode()
        with receipt.open('rb') as stream:
            valid = stream.read(len(expected) + 1) == expected
    except (OSError, ValueError, BenchmarkError) as error:
        raise failed from error
    if not valid:
        raise failed
    return archive
