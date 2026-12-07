"""Local resource globs preserve matching semantics without traversing links."""

import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest
from benchmark import local_resources
from benchmark.errors import BenchmarkError
from benchmark.local_resources import expand_local_resources


def write_resources(directory: Path, names: list[str]) -> list[Path]:
    """Create a small resource tree and return its sorted file paths."""
    paths = []
    for name in names:
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'Instructions from {name}.\n')
        paths.append(path)
    return sorted(paths)


@pytest.mark.parametrize('pattern', ['rules/**/*.md', 'rules/**/**/*.md', 'rules/**/**/**/*.md'])
def test_recursive_patterns_select_each_depth_once(tmp_path: Path, pattern: str) -> None:
    """Repeated recursive components do not omit or duplicate instructions."""
    expected = write_resources(tmp_path, ['rules/root.md', 'rules/one/middle.md', 'rules/one/two/deep.md'])
    write_resources(tmp_path, ['rules/one/ignored.txt'])

    assert expand_local_resources(pattern, tmp_path) == expected


def test_terminal_recursive_component_includes_files_and_directories(tmp_path: Path) -> None:
    """A trailing ** keeps the root, nested directories and their regular files."""
    files = write_resources(tmp_path, ['rules/root.md', 'rules/one/nested.txt'])
    empty = tmp_path / 'rules/empty'
    empty.mkdir()
    expected = sorted([tmp_path / 'rules', tmp_path / 'rules/one', empty, *files])

    assert expand_local_resources('rules/**', tmp_path) == expected


def test_ordinary_wildcards_keep_their_component_semantics(tmp_path: Path) -> None:
    """Stars, single-character wildcards and character classes remain usable."""
    write_resources(tmp_path, ['rules/a1.md', 'rules/b2.md', 'rules/c3.md', 'rules/long.md', 'rules/sub/a1.md'])

    assert expand_local_resources('rules/[ab]?.md', tmp_path) == [tmp_path / 'rules/a1.md', tmp_path / 'rules/b2.md']
    assert expand_local_resources('rules/a?.md', tmp_path) == [tmp_path / 'rules/a1.md']
    assert expand_local_resources('rules/*/a*.md', tmp_path) == [tmp_path / 'rules/sub/a1.md']


def test_hidden_resources_require_explicit_components(tmp_path: Path) -> None:
    """Recursive wildcards exclude hidden entries unless the pattern names them."""
    write_resources(tmp_path, ['rules/root.md', 'rules/.root.md', 'rules/.hidden/secret.md', 'rules/one/.nested.md'])

    assert expand_local_resources('rules/**/*.md', tmp_path) == [tmp_path / 'rules/root.md']
    assert expand_local_resources('rules/**/.*.md', tmp_path) == [
        tmp_path / 'rules/.root.md',
        tmp_path / 'rules/one/.nested.md',
    ]
    assert expand_local_resources('rules/.hidden/**/*.md', tmp_path) == [tmp_path / 'rules/.hidden/secret.md']


def test_relative_and_absolute_patterns_select_the_same_resources(tmp_path: Path) -> None:
    """Absolute patterns and YAML-relative patterns agree independently of cwd."""
    expected = write_resources(tmp_path, ['rules/root.md', 'rules/nested/deep.md'])

    assert expand_local_resources('rules/**/*.md', tmp_path) == expected
    assert expand_local_resources(str(tmp_path / 'rules/**/*.md'), tmp_path / 'unused') == expected


def test_config_directory_is_literal_even_with_glob_metacharacters(tmp_path: Path) -> None:
    """The YAML directory is a path, not another part of the user's glob."""
    directory = tmp_path / 'config[1]?*'
    expected = write_resources(directory, ['rules/root.md', 'rules/nested/deep.md'])
    write_resources(tmp_path / 'config1xx', ['rules/unrelated.md'])

    assert expand_local_resources('rules/**/*.md', directory) == expected


@pytest.mark.parametrize('pattern', ['absent.md', 'missing/**/*.md', 'rules/**/*.txt'])
def test_missing_patterns_have_no_matches(tmp_path: Path, pattern: str) -> None:
    """The callers retain ownership of their missing-resource error messages."""
    write_resources(tmp_path, ['rules/root.md'])

    assert expand_local_resources(pattern, tmp_path) == []


@pytest.mark.parametrize('pattern', ['rules/**/*.md', 'rules/link/**/*.md', 'rules/*/**/*.md'])
def test_directory_symlinks_are_rejected_before_target_is_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: str
) -> None:
    """Recursive, literal and ordinary wildcard prefixes cannot traverse a link."""
    write_resources(tmp_path, ['rules/ordinary/middle.md', 'extra/nested/external.md'])
    link = tmp_path / 'rules/link'
    link.symlink_to('../extra', target_is_directory=True)
    external = tmp_path / 'extra'
    original_scandir = os.scandir

    def checked_scandir(path: str | os.PathLike[str]) -> Iterator[os.DirEntry[str]]:
        """Guard both paths into the external directory, then return the real scandir iterator."""
        candidate = Path(path)
        assert not candidate.is_relative_to(link), 'The glob descended through the directory symlink.'
        assert not candidate.is_relative_to(external), 'The glob scanned the external resource directory.'
        return original_scandir(path)

    monkeypatch.setattr(os, 'scandir', checked_scandir)

    with pytest.raises(BenchmarkError) as caught:
        expand_local_resources(pattern, tmp_path)

    assert caught.value.code == 'resource_symlink'


def test_recursive_pattern_rejects_a_directory_symlink_loop(tmp_path: Path) -> None:
    """A cyclic directory link is rejected rather than repeatedly traversed."""
    write_resources(tmp_path, ['rules/root.md'])
    (tmp_path / 'rules/loop').symlink_to('.', target_is_directory=True)

    with pytest.raises(BenchmarkError) as caught:
        expand_local_resources('rules/**/*.md', tmp_path)

    assert caught.value.code == 'resource_symlink'


@pytest.mark.parametrize('pattern', ['rules/*.md', 'rules/**/*.md', 'rules/**'])
def test_terminal_file_symlink_is_rejected(tmp_path: Path, pattern: str) -> None:
    """A matching symlink is invalid even when its target is a regular file."""
    write_resources(tmp_path, ['rules/root.md', 'outside.md'])
    (tmp_path / 'rules/linked.md').symlink_to('../outside.md')

    with pytest.raises(BenchmarkError) as caught:
        expand_local_resources(pattern, tmp_path)

    assert caught.value.code == 'resource_symlink'


def test_read_local_resource_rejects_fifo_before_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A selected named pipe must fail before a blocking read can begin."""
    fifo = tmp_path / 'rule.md'
    os.mkfifo(fifo)
    original_read = Path.read_bytes

    def checked_read(path: Path) -> bytes:
        """Turn an attempted FIFO read into an immediate test failure."""
        assert path != fifo, 'The resource reader tried to read a FIFO.'
        return original_read(path)

    monkeypatch.setattr(Path, 'read_bytes', checked_read)
    with pytest.raises(BenchmarkError) as caught:
        local_resources.read_local_resource(fifo)
    assert caught.value.code == 'resource_type'
    assert caught.value.paths == [str(fifo)]
    assert repr(str(fifo)) in caught.value.message


@pytest.mark.parametrize('kind', [stat.S_IFCHR, stat.S_IFBLK, stat.S_IFSOCK])
def test_resource_reader_rejects_special_file_modes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: int) -> None:
    """Devices and sockets are rejected without creating or opening privileged nodes."""
    resource = tmp_path / 'rule.md'
    resource.write_bytes(b'Ordinary fixture bytes.\n')
    original_stat = Path.stat
    original_read = Path.read_bytes

    def checked_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        """Keep real metadata except for the selected fixture's file type."""
        result = original_stat(path, follow_symlinks=follow_symlinks)
        if path != resource:
            return result
        values = list(result)
        values[stat.ST_MODE] = kind | stat.S_IMODE(result.st_mode)
        return os.stat_result(values)

    def checked_read(path: Path) -> bytes:
        """Prove type validation happens before the selected file is opened."""
        assert path != resource, 'The resource reader tried to read a special file.'
        return original_read(path)

    monkeypatch.setattr(Path, 'stat', checked_stat)
    monkeypatch.setattr(Path, 'read_bytes', checked_read)
    with pytest.raises(BenchmarkError) as caught:
        local_resources.read_local_resource(resource)
    assert caught.value.code == 'resource_type'
    assert caught.value.paths == [str(resource)]


def test_regular_resource_guard_rejects_directory(tmp_path: Path) -> None:
    """A directory can be selected by a glob but cannot be read as a file."""
    directory = tmp_path / 'rules'
    directory.mkdir()
    with pytest.raises(BenchmarkError) as caught:
        local_resources.require_regular_file(directory)
    assert caught.value.code == 'resource_type'
    assert caught.value.paths == [str(directory)]


@pytest.mark.parametrize('operation', ['require_regular_file', 'read_local_resource'])
def test_missing_resource_keeps_oserror_boundary(tmp_path: Path, operation: str) -> None:
    """Callers retain ownership of missing-path diagnostics."""
    with pytest.raises(FileNotFoundError):
        getattr(local_resources, operation)(tmp_path / 'missing.md')


@pytest.mark.parametrize('content', [b'', b'Ordinary instructions.\n'])
def test_resource_reader_preserves_regular_file_bytes(tmp_path: Path, content: bytes) -> None:
    """A zero-byte regular file remains a valid resource."""
    path = tmp_path / 'rule.md'
    path.write_bytes(content)
    local_resources.require_regular_file(path)
    assert local_resources.read_local_resource(path) == content


@pytest.mark.parametrize('pattern', ['rules/**/*.md', 'rules/*/*.md'])
def test_unselected_fifo_does_not_block_file_patterns(tmp_path: Path, pattern: str) -> None:
    """An unrelated pipe cannot broaden a file pattern or prevent its matches."""
    expected = write_resources(tmp_path, ['rules/ordinary/middle.md'])
    os.mkfifo(tmp_path / 'rules/asset.png')
    assert expand_local_resources(pattern, tmp_path) == expected
