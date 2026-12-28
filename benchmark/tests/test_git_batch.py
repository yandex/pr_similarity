"""Batch Git object reads must reject damaged responses and bound captured data."""

import hashlib
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from benchmark.errors import BenchmarkError
from benchmark.vcs import git
from benchmark.vcs.git import GitCache, TreeEntry

_OID = hashlib.sha1(b'blob 1\0x').hexdigest()
_ENTRY = TreeEntry('100644', _OID)
_HEADER = f'{_OID} blob 1\n'.encode()
_RECORD = _HEADER + b'x\n'


@pytest.mark.parametrize(
    ('metadata', 'response'),
    [
        (b'', b''),
        (f'{_OID} missing\n'.encode(), b''),
        (b'0' * 40 + b' blob 1\n', _RECORD),
        (_HEADER.replace(b'blob', b'tree'), _RECORD),
        (_HEADER.replace(b' 1', b' -1'), _RECORD),
        (_HEADER + _HEADER, _RECORD),
        (_HEADER, b'0' * 40 + b' blob 1\nx\n'),
        (_HEADER, _RECORD.replace(b'blob', b'tree')),
        (_HEADER, _RECORD.replace(b' 1', b' 2')),
        (_HEADER, _HEADER + b'\n'),
        (_HEADER, _HEADER + b'y\n'),
        (_HEADER, _RECORD[:-1]),
        (_HEADER, _RECORD + b'\n'),
    ],
)
def test_invalid_batch(tmp_path: Path, metadata: bytes, response: bytes) -> None:
    """Validate metadata, framing and the payload hash independently."""
    cache = GitCache(tmp_path, 'https://github.com/owner/repo.git')
    with patch.object(cache, 'run', side_effect=[metadata, response]), pytest.raises(BenchmarkError) as caught:
        list(cache.blobs([_ENTRY]))
    assert caught.value.code == 'git_corrupt'


def test_invalid_oid_never_reaches_git(tmp_path: Path) -> None:
    """Do not let invalid input add another batch request."""
    cache = GitCache(tmp_path, 'https://github.com/owner/repo.git')
    with patch.object(cache, 'run') as run, pytest.raises(BenchmarkError) as caught:
        list(cache.blobs([TreeEntry('100644', _OID + '\nHEAD')]))
    assert caught.value.code == 'git_corrupt'
    run.assert_not_called()


def test_batch_byte_limit_and_oversized_blob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A large blob gets its own request between two batches of small blobs."""
    cache = GitCache(tmp_path, 'https://github.com/owner/repo.git')
    git.run_git(['init', '--bare', '-q', str(cache.path)])
    data = b'x' * 1024
    small = cache.run('hash-object', '-w', '--stdin', input_bytes=b'x').decode().strip()
    large = cache.run('hash-object', '-w', '--stdin', input_bytes=data).decode().strip()
    assert small == _OID
    entries = [_ENTRY, _ENTRY, TreeEntry('100644', large), _ENTRY, _ENTRY, _ENTRY]
    monkeypatch.setattr(git, '_BATCH_BYTES', 2 * len(_RECORD))
    with patch.object(cache, 'run', wraps=cache.run) as run:
        assert list(cache.blobs(entries)) == [b'x', b'x', data, b'x', b'x', b'x']
    batches = [call.kwargs['input_bytes'].splitlines() for call in run.call_args_list if call.args[1] == '--batch']
    assert list(map(len, batches)) == [2, 1, 2, 1]


def test_cancellation_between_blobs(tmp_path: Path) -> None:
    """Stop promptly even when Git has already returned the entire batch."""
    stop = threading.Event()
    cache = GitCache(tmp_path, 'https://github.com/owner/repo.git', stop=stop)
    with patch.object(cache, 'run', side_effect=[_HEADER * 2, _RECORD * 2]):
        contents = cache.blobs([_ENTRY, _ENTRY])
        assert next(contents) == b'x'
        stop.set()
        with pytest.raises(BenchmarkError) as caught:
            next(contents)
    assert caught.value.code == 'operation_cancelled'
