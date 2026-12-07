"""Local resource matching and regular-file input checks."""

import glob
import stat
from pathlib import Path

from benchmark.errors import BenchmarkError


def require_regular_file(path: Path) -> None:
    """Reject special files before IO; preserve the caller's handling of stat errors."""
    if not stat.S_ISREG(path.stat().st_mode):
        raise BenchmarkError(
            'resource_type',
            f'Local resource must be a regular file: {str(path)!r}.',
            paths=[str(path)],
        )


def read_local_resource(path: Path) -> bytes:
    """Read a declared resource only after confirming that it is a regular file."""
    require_regular_file(path)
    return path.read_bytes()


def _reject_symlink(path: Path) -> None:
    """Reject a selected link before reading its contents or descending into it."""
    if path.is_symlink():
        raise BenchmarkError('resource_symlink', 'Local resource paths must not traverse symlinks.')


def expand_local_resources(value: str, directory: Path) -> list[Path]:
    """Return sorted, unique glob matches, rejecting symlinks during expansion.

    Keep the config directory literal and check path components before traversal;
    resolving the complete pattern first would hide symlinks in its prefix.
    Ordinary components retain glob's wildcard and hidden-file semantics.
    """
    pattern = Path(value).expanduser()
    root = Path(pattern.anchor) if pattern.is_absolute() else directory.absolute()
    parts = pattern.parts[1:] if pattern.is_absolute() else pattern.parts
    for ancestor in reversed((root, *root.parents)):
        _reject_symlink(ancestor)
    pending = [(root, 0)]
    visited: set[tuple[Path, int]] = set()
    matches: set[Path] = set()
    while pending:
        path, index = pending.pop()
        if (path, index) in visited:
            continue
        visited.add((path, index))
        _reject_symlink(path)
        if index == len(parts):
            if path.exists():
                matches.add(path)
            continue
        if not path.is_dir():
            continue
        component = parts[index]
        if component != '**':
            for name in glob.glob(component, root_dir=path):
                child = path / name
                if index + 1 == len(parts) or child.is_dir():
                    pending.append((child, index + 1))
            continue
        # ** can match no directories, or continue through real subdirectories.
        pending.append((path, index + 1))
        for name in glob.glob('*', root_dir=path):
            child = path / name
            if child.is_dir():
                _reject_symlink(child)
                pending.append((child, index))
            elif index + 1 == len(parts):
                _reject_symlink(child)
                matches.add(child)
    return sorted(matches)
