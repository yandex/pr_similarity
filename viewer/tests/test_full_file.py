"""Full source views preserve context, file existence and display budgets."""

from pathlib import Path

import pytest
from test_absent_role_diff import empty_role_archive
from viewer.config import Config
from viewer.models.report import ReportFile, ReportFileExists
from viewer.persistence.database import Database
from viewer.persistence.storage import MemoryStore
from viewer.presentation import queries as queries
from viewer.presentation.file_views import file_view
from viewer.service import ViewerService
from viewer.util import digest


def test_full_context_numbers_and_literal_code() -> None:
    """Retain context numbering and literal HTML in added source rows."""
    before = [f'line {i}\n' for i in range(30)]
    after = before.copy()
    after[15] = '<script>not executed</script>\n'
    result = queries.full_file_lines(before, after, 10000, 100)
    assert not result['truncated'] and len(result['lines']) == 31
    assert result['lines'][0] == dict(kind='context', text='line 0', base_line=1, result_line=1)
    assert result['lines'][-1]['text'] == 'line 29'
    assert result['lines'][15] == dict(kind='removed', text='line 15', base_line=16, result_line=None)
    assert result['lines'][16] == dict(
        kind='added',
        text='<script>not executed</script>',
        base_line=None,
        result_line=16,
    )


def test_unchanged_empty_and_no_final_newline() -> None:
    """Handle unchanged files, empty files and unterminated final lines."""
    assert queries.full_file_lines([], [], 100, 10) == {'lines': [], 'truncated': False}
    result = queries.full_file_lines(['a\n', 'b'], ['a\n', 'b'], 100, 10)
    assert [x['text'] for x in result['lines']] == ['a', 'b']
    assert all(x['kind'] == 'context' for x in result['lines'])


@pytest.mark.parametrize('before,after,kind', [([], ['x\n'], 'added'), (['x\n'], [], 'removed')])
def test_whole_add_delete(before: list[str], after: list[str], kind: str) -> None:
    """Identify rows from whole-file additions and removals."""
    assert queries.full_file_lines(before, after, 100, 10)['lines'][0]['kind'] == kind


def test_display_limits() -> None:
    """Apply byte and line limits without displaying partial rows."""
    assert queries.full_file_lines([], ['é\n'], 2, 10) == {'lines': [], 'truncated': True}
    result = queries.full_file_lines(['a\n', 'b\n'], ['a\n', 'b\n'], 100, 1)
    assert result['truncated'] and len(result['lines']) == 1


@pytest.mark.parametrize(
    'oversized_role, human_truncated, agent_truncated',
    [('base', True, True), ('human', True, False), ('ai', False, True)],
)
@pytest.mark.parametrize(
    'oversized_source, line_limit',
    [(b'x' * 201 + b'\n', 100), (b'line\n' * 4, 2)],
    ids=['byte-limit', 'line-limit'],
)
def test_diff_truncation_only_uses_sources_in_that_panel(
    oversized_role: str,
    human_truncated: bool,
    agent_truncated: bool,
    oversized_source: bytes,
    line_limit: int,
) -> None:
    """Only the shared base and the panel's own source contribute to its truncation flag."""
    row = ReportFile(
        path='file.py',
        changed_human=True,
        changed_agent=True,
        human_loc=1,
        agent_loc=1,
        loc_weight=1,
        mlp=1.0,
        branch='default',
        base='base',
        human='human',
        ai='ai',
        exists=ReportFileExists(base=True, human=True, ai=True),
    )
    sources = {'base': b'one\n', 'human': b'two\n', 'ai': b'three\n'}
    sources[oversized_role] = oversized_source
    result = file_view(row, lambda path, limit: sources[path][:limit], 200, line_limit)

    assert result['human_diff']['truncated'] is human_truncated
    assert result['agent_diff']['truncated'] is agent_truncated


@pytest.mark.parametrize(
    'exists,state',
    [
        ((False, True, True), 'added'),
        ((True, False, False), 'deleted'),
        ((False, False, True), 'absent'),
    ],
)
def test_real_archive_empty_roles(tmp_path: Path, exists: tuple[bool, bool, bool], state: str) -> None:
    """Keep empty source-role existence visible after archive publication."""
    imported = empty_role_archive(tmp_path / 'empty.tar.gz', exists)
    config = Config(runtime=tmp_path / 'runtime', storage='mock')
    svc = ViewerService(config, MemoryStore(), Database(config.runtime))
    svc.publish(imported, 'alice', 'empty')
    task = imported.report.tasks[0]
    file = task.scoring.files[0]
    result = queries.file_diff(svc, imported.report.run.id, task.id, digest(file.path.encode()), full=True)
    assert (
        result['human_file']['state'] == state
        and result['human_file']['lines'] == []
        and not result['human_file']['truncated']
    )
    svc.db.close()
