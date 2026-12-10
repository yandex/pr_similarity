"""Local resource matching and regular-file input checks."""

import glob
import re
import stat
from pathlib import Path
from urllib.parse import unquote, urlsplit

from benchmark.errors import BenchmarkError


def _file_uri_glob_class(members: list[tuple[str, bool]]) -> str:
    """Preserve native class grammar, quoting syntax changed by percent decoding."""
    original_negation = members[0] == ('!', False)

    def range_separators(*, respect_escapes: bool) -> list[int]:
        """Identify operators before fnmatch removes reversed ranges."""
        negated = original_negation if respect_escapes else members[0][0] == '!'
        index = 2 if negated else 1
        separators: list[int] = []
        while index + 1 < len(members):
            char, encoded = members[index]
            if char == '-' and not (respect_escapes and encoded):
                separators.append(index)
                index += 3
            else:
                index += 1
        return separators

    separators = range_separators(respect_escapes=True)
    if (
        members[0] != ('!', True)
        and all(char != ']' or index == int(original_negation) for index, (char, _) in enumerate(members))
        and separators == range_separators(respect_escapes=False)
    ):
        # Already-literal encoded members retain all native fnmatch behavior,
        # including changes to neighboring characters after range cleanup.
        return '[' + ''.join(char for char, _ in members) + ']'

    # Only an originally leading encoded '!' is protected from negation.
    # Other exclamation marks keep their native role after range cleanup.
    tokens = [(char, index == 0 and encoded and char == '!') for index, (char, encoded) in enumerate(members)]
    chunks: list[list[tuple[str, bool]]] = []
    start = 0
    for separator in separators:
        chunks.append(tokens[start:separator])
        start = separator + 1
    chunks.append(tokens[start:])
    # Follow fnmatch's right-to-left cleanup without reparsing literal hyphens
    # inside chunks as new range operators when their neighbors disappear.
    for index in range(len(chunks) - 1, 0, -1):
        if chunks[index - 1][-1][0] > chunks[index][0][0]:
            chunks[index - 1] = chunks[index - 1][:-1] + chunks[index][1:]
            del chunks[index]
    negated = bool(chunks[0]) and chunks[0][0] == ('!', False)
    if negated:
        chunks[0] = chunks[0][1:]
    atoms: list[tuple[str, bool]] = []
    for index, chunk in enumerate(chunks):
        if index:
            atoms.append(('-', True))
        atoms.extend((char, False) for char, _ in chunk)

    index = 0
    pieces: list[str] = []
    literals: set[str] = set()
    while index < len(atoms):
        start = end = ord(atoms[index][0])
        if index + 2 < len(atoms) and atoms[index + 1] == ('-', True):
            end = ord(atoms[index + 2][0])
            index += 2
        index += 1
        # These characters have positional meaning in a glob class. Split any
        # ranges around them, then place them in unambiguous literal positions.
        for special in '!-]':
            point = ord(special)
            if start <= point <= end:
                literals.add(special)
                if start < point:
                    pieces.append(chr(start) if start == point - 1 else f'{chr(start)}-{chr(point - 1)}')
                start = point + 1
        if start <= end:
            pieces.append(chr(start) if start == end else f'{chr(start)}-{chr(end)}')
    body = (']' if ']' in literals else '') + ''.join(pieces)
    body += ('!' if '!' in literals else '') + ('-' if '-' in literals else '')
    if not body:
        return '[!z-a]' if negated else '[z-a]'
    if body == '!' and not negated:
        return '!'
    if body == '!-' and not negated:
        body = '-!'
    return '[' + ('!' if negated else '') + body + ']'


def _file_uri_glob(path: str) -> str:
    """Decode URI glob syntax while retaining the origin of each class member."""
    tokens: list[tuple[str, bool]] = []
    for match in re.finditer(r'(?:%[0-9a-fA-F]{2})+|[^%]+', path):
        value = match.group()
        encoded = value.startswith('%')
        tokens.extend((char, encoded) for char in unquote(value, errors='strict'))
    result: list[str] = []
    index = 0
    while index < len(tokens):
        char, encoded = tokens[index]
        if char == '[' and not encoded:
            end = index + 1
            if end < len(tokens) and tokens[end] == ('!', False):
                end += 1
            if end < len(tokens) and tokens[end] == (']', False):
                end += 1
            while end < len(tokens) and tokens[end] != (']', False) and tokens[end][0] != '/':
                end += 1
            if end < len(tokens) and tokens[end] == (']', False):
                members = tokens[index + 1 : end]
                # Only encoded class syntax needs rebuilding. Leave ordinary
                # members to fnmatch, including its handling of invalid ranges.
                if any(escaped and member in '!-]' for member, escaped in members):
                    result.append(_file_uri_glob_class(members))
                else:
                    result.append('[' + ''.join(member for member, _ in members) + ']')
                index = end + 1
                continue
            # An unmatched raw '[' must stay literal even when escaping a later
            # encoded character introduces a closing bracket into the pattern.
            result.append(glob.escape(char))
        else:
            result.append(glob.escape(char) if encoded else char)
        index += 1
    return ''.join(result)


def file_uri_path(value: str, *, glob_pattern: bool = False) -> str:
    """Decode a local POSIX file URI once, keeping encoded glob characters literal.

    Only input patterns preserve unescaped glob syntax. Runtime URI consumers
    need the decoded filename, without glob escaping. Frozen portable references
    use a separate literal format and must not pass through this function.
    """
    message = 'Local file URIs require an absolute UTF-8 path and no remote host, query or fragment.'
    if not value.lower().startswith('file:') or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise BenchmarkError('resource_uri', message)
    try:
        parsed = urlsplit(value)
        if (
            parsed.netloc.lower() not in ('', 'localhost')
            or not parsed.path.startswith('/')
            or '?' in value
            or '#' in value
            or re.search(r'%(?![0-9a-fA-F]{2})|%2[fF]', parsed.path)
        ):
            raise ValueError('unsupported file URI')
        path = unquote(parsed.path, errors='strict')
        if '\x00' in path:
            raise ValueError('NUL in file URI')
    except (ValueError, UnicodeError) as error:
        raise BenchmarkError('resource_uri', message) from error
    if glob_pattern:
        return _file_uri_glob(parsed.path)
    return path


def local_resource_pattern(value: str, *, plugin: bool = False) -> str | None:
    """Select local paths/URI patterns, leaving native dependencies unchanged."""
    try:
        parsed = urlsplit(value)
    except ValueError as error:
        raise BenchmarkError('resource_uri', 'Cannot parse the configured resource URI.') from error
    if parsed.scheme in ('http', 'https') or value.startswith('{env:'):
        return None
    if plugin and not (parsed.scheme == 'file' or value.startswith(('.', '/', '~'))):
        return None
    return file_uri_path(value, glob_pattern=True) if parsed.scheme == 'file' else value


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
