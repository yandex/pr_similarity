"""Frozen native inputs retain meaning, resource ownership and relocatability."""

import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml
from benchmark.config import RunConfig, load_config
from benchmark.errors import BenchmarkError
from benchmark.execution.agent_input import (
    freeze_agent_input,
    install_agent_input,
    save_effective,
    validate_agent_input,
)
from benchmark.execution.opencode import Invocation
from benchmark.execution.sandbox import Sandbox
from benchmark.json_types import JsonObject, JsonValue
from benchmark.persistence.artifact_refs import reference
from benchmark.persistence.storage import read_json, write_json


def native_object(value: JsonValue) -> JsonObject:
    """Check open native configuration containers before inspecting their keys."""
    assert isinstance(value, dict)
    return value


def config_fixture(tmp_path: Path) -> RunConfig:
    """Declare real local resources and order-sensitive native permissions."""
    skills = tmp_path / 'tdd'
    skills.mkdir()
    (skills / 'SKILL.md').write_text('Use a failing test first.\n')
    (tmp_path / 'rules.md').write_text('Read the task.\n')
    native = {
        'model': 'openai/fixture',
        'provider': {'openai': {'options': {'apiKey': '{env:OPENAI_API_KEY}'}}},
        'permission': {'*': 'allow', '*.secret': 'deny'},
        'skills': {'paths': ['tdd']},
        'instructions': ['rules.md'],
    }
    path = tmp_path / 'agent.yaml'
    path.write_text(
        yaml.safe_dump(
            {
                'schema_version': 1,
                'agent': {
                    'name': 'fixture',
                    'runtime': 'opencode:v1.18.33',
                    'config': {'opencode_json': native},
                },
            },
            sort_keys=False,
        )
    )
    return load_config(path)


def test_frozen_input_is_portable_native_json_with_ordered_permissions(tmp_path: Path) -> None:
    """Verify frozen input is portable native json with ordered permissions."""
    config = config_fixture(tmp_path)
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    native = read_json(run / selected.config.path)
    assert (
        native_object(native_object(native_object(native['provider'])['openai'])['options'])['apiKey']
        == '{env:OPENAI_API_KEY}'
    )
    assert list(native_object(native['permission'])) == ['*', '*.secret']
    assert native_object(native['skills'])['paths'] == ['resources/2-0-0/tdd']
    assert native['instructions'] == ['resources/0-0-0/rules.md']
    assert str(tmp_path) not in json.dumps(native)
    validate_agent_input(run, selected, config.identity())
    moved = tmp_path / 'moved'
    run.rename(moved)
    validate_agent_input(moved, selected, config.identity())


def test_changed_resource_after_loader_cannot_enter_frozen_input(tmp_path: Path) -> None:
    """Verify changed resource after loader cannot enter frozen input."""
    config = config_fixture(tmp_path)
    (tmp_path / 'tdd/SKILL.md').write_text('Changed after validation.\n')
    run = tmp_path / 'run'
    run.mkdir()
    with pytest.raises(BenchmarkError, match='resource'):
        freeze_agent_input(run, config)


@pytest.mark.parametrize('pattern', ['rules/**/*.md', 'rules'])
def test_freeze_rejects_resource_replaced_by_fifo_before_copying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pattern: str
) -> None:
    """A file replaced by a pipe after loading cannot enter a copy or byte read."""
    config_fixture(tmp_path)
    ordinary = tmp_path / 'rules/ordinary'
    ordinary.mkdir(parents=True)
    (ordinary / 'middle.md').write_text('Ordinary instructions.\n')
    fifo = tmp_path / 'rules/root.md'
    fifo.write_text('Instructions before validation.\n')
    path = tmp_path / 'agent.yaml'
    data = yaml.safe_load(path.read_text())
    data['agent']['config']['opencode_json']['instructions'] = [pattern]
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    config = load_config(path)
    fifo.unlink()
    os.mkfifo(fifo)
    original_read = Path.read_bytes
    original_copy = shutil.copyfile

    def checked_read(resource: Path) -> bytes:
        """Keep the regression bounded even if freezing attempts to hash the pipe."""
        assert not resource.is_fifo(), 'Freezing tried to read a FIFO.'
        return original_read(resource)

    def checked_copy(
        source: str | os.PathLike[str], target: str | os.PathLike[str], *, follow_symlinks: bool = True
    ) -> str | os.PathLike[str]:
        """Reject attempted pipe copies before delegating regular files to shutil."""
        assert not Path(source).is_fifo(), 'Freezing tried to copy a FIFO.'
        return original_copy(source, target, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, 'read_bytes', checked_read)
    monkeypatch.setattr(shutil, 'copyfile', checked_copy)
    run = tmp_path / 'run'
    run.mkdir()
    with pytest.raises(BenchmarkError) as caught:
        freeze_agent_input(run, config)
    assert caught.value.code == 'resource_type'
    assert caught.value.paths == [str(fifo)]
    assert str(fifo) in caught.value.message


@pytest.mark.parametrize('field', ['instructions_file', 'setup'])
def test_freeze_rejects_harness_resource_replaced_by_fifo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    """Recheck custom instructions and setup scripts before freezing their bytes."""
    config_fixture(tmp_path)
    fifo = tmp_path / 'resource.txt'
    fifo.write_text('Instructions before validation.\n')
    path = tmp_path / 'agent.yaml'
    data = yaml.safe_load(path.read_text())
    data['agent'][field] = {'script': fifo.name} if field == 'setup' else fifo.name
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    config = load_config(path)
    fifo.unlink()
    os.mkfifo(fifo)
    original_read = Path.read_bytes

    def checked_read(resource: Path) -> bytes:
        """Fail immediately if the changed host file reaches a read."""
        assert not resource.is_fifo(), 'Freezing tried to read a FIFO.'
        return original_read(resource)

    monkeypatch.setattr(Path, 'read_bytes', checked_read)
    run = tmp_path / 'run'
    run.mkdir()
    with pytest.raises(BenchmarkError) as caught:
        freeze_agent_input(run, config)
    assert caught.value.code == 'resource_type'
    assert caught.value.paths == [str(fifo)]
    assert str(fifo) in caught.value.message


def test_zero_byte_local_resource_still_freezes_and_installs(tmp_path: Path) -> None:
    """An empty regular file remains a valid resource distinct from an empty directory."""
    config_fixture(tmp_path)
    (tmp_path / 'rules.md').write_bytes(b'')
    config = load_config(tmp_path / 'agent.yaml')
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    native = validate_agent_input(run, selected, config.identity())
    instructions = native['instructions']
    assert isinstance(instructions, list) and len(instructions) == 1 and isinstance(instructions[0], str)
    assert (run / 'agent' / instructions[0]).read_bytes() == b''
    runtime = tmp_path / 'runtime'
    installed = install_agent_input(run, selected, config.identity(), runtime)['instructions']
    assert isinstance(installed, list) and len(installed) == 1 and isinstance(installed[0], str)
    assert (runtime / installed[0].removeprefix('/benchmark-runtime/')).read_bytes() == b''


@pytest.mark.parametrize('field', ['model', 'permission', 'resource', 'foreign', 'secret'])
def test_rehashed_tampering_cannot_change_semantic_input(tmp_path: Path, field: str) -> None:
    """Verify rehashed tampering cannot change semantic input."""
    config = config_fixture(tmp_path)
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    native = read_json(run / selected.config.path)
    if field == 'model':
        native['model'] = 'openai/other'
    elif field == 'permission':
        native['permission'] = dict(reversed(list(native_object(native['permission']).items())))
    elif field == 'resource':
        receipt = next(r for r in selected.resources if r.path.endswith('SKILL.md'))
        (run / receipt.path).write_text('Forged resource.\n')
        replacement = reference(run, receipt.path)
        receipt.size_bytes, receipt.sha256 = replacement.size_bytes, replacement.sha256
    elif field == 'secret':
        native_object(native_object(native_object(native['provider'])['openai'])['options'])[
            'apiKey'
        ] = 'literal-credential'
    else:
        native['instructions'] = ['../foreign.md']
    write_json(run / selected.config.path, native)
    selected.config = reference(run, selected.config.path)
    with pytest.raises(BenchmarkError):
        validate_agent_input(run, selected, config.identity())


def test_effective_snapshot_is_atomic_and_shared_across_concurrent_attempts(tmp_path: Path) -> None:
    """Verify effective snapshot is atomic and shared across concurrent attempts."""
    run = tmp_path / 'run'
    run.mkdir()
    native = {'model': 'openai/fixture', 'instructions': ['/benchmark-runtime/resources/0-0-0/rules.md']}
    with ThreadPoolExecutor(max_workers=8) as pool:
        refs = list(pool.map(lambda _: save_effective(run, native), range(16)))
    assert all(ref == refs[0] for ref in refs)
    assert len(list(run.glob('agent/effective/*.json'))) == 1
    assert read_json(run / refs[0].path)['instructions'] == ['resources/0-0-0/rules.md']
    assert save_effective(run, {**native, 'model': 'openai/other'}) != refs[0]


def test_glob_resources_keep_their_single_semantic_input_slot(tmp_path: Path) -> None:
    """Verify glob resources keep their single semantic input slot."""
    config = config_fixture(tmp_path)
    (tmp_path / 'extra.md').write_text('Another rule.\n')
    data = yaml.safe_load((tmp_path / 'agent.yaml').read_text())
    data['agent']['config']['opencode_json']['instructions'] = ['*.md']
    (tmp_path / 'agent.yaml').write_text(yaml.safe_dump(data, sort_keys=False))
    config = load_config(tmp_path / 'agent.yaml')
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    instructions = validate_agent_input(run, selected, config.identity())['instructions']
    assert isinstance(instructions, list) and len(instructions) == 2


@pytest.mark.parametrize('pattern', ['rules/**/*.md', 'rules/**/**/*.md'])
def test_recursive_instruction_glob_freezes_and_installs_each_file_once(tmp_path: Path, pattern: str) -> None:
    """Root and nested rules survive freezing and installation, without repeated ** duplicates."""
    config_fixture(tmp_path)
    contents = {
        'root.md': b'Root instructions.\n',
        'one/middle.md': b'Middle instructions.\n',
        'one/two/deep.md': b'Deep instructions.\n',
    }
    for relative, content in contents.items():
        resource = tmp_path / 'rules' / relative
        resource.parent.mkdir(parents=True, exist_ok=True)
        resource.write_bytes(content)
    data = yaml.safe_load((tmp_path / 'agent.yaml').read_text())
    data['agent']['config']['opencode_json']['instructions'] = [pattern]
    (tmp_path / 'agent.yaml').write_text(yaml.safe_dump(data, sort_keys=False))
    config = load_config(tmp_path / 'agent.yaml')
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    native = validate_agent_input(run, selected, config.identity())
    instructions = native['instructions']
    assert isinstance(instructions, list) and len(instructions) == len(contents)
    expected = {Path(relative).name: content for relative, content in contents.items()}
    frozen_contents = {}
    for value in instructions:
        assert isinstance(value, str)
        frozen_contents[Path(value).name] = (run / 'agent' / value).read_bytes()
    assert frozen_contents == expected
    runtime = tmp_path / 'runtime'
    installed = install_agent_input(run, selected, config.identity(), runtime)['instructions']
    assert isinstance(installed, list) and len(installed) == len(contents)
    installed_contents = {}
    for value in installed:
        assert isinstance(value, str)
        installed_contents[Path(value).name] = (runtime / value.removeprefix('/benchmark-runtime/')).read_bytes()
    assert installed_contents == expected


@pytest.mark.parametrize('pattern', ['rules/**/*.md', 'rules/*/*.md'])
@pytest.mark.parametrize('broken', [False, True])
def test_unselected_file_symlink_does_not_block_instruction_glob(tmp_path: Path, pattern: str, broken: bool) -> None:
    """An unrelated file link cannot block or enter the selected instructions."""
    config_fixture(tmp_path)
    ordinary = tmp_path / 'rules/ordinary'
    ordinary.mkdir(parents=True)
    expected = b'Ordinary instructions.\n'
    (ordinary / 'middle.md').write_bytes(expected)
    external = b'Unselected image bytes.\n'
    (tmp_path / 'outside.png').write_bytes(external)
    target = '../missing.png' if broken else '../outside.png'
    (tmp_path / 'rules/asset.png').symlink_to(target)
    path = tmp_path / 'agent.yaml'
    data = yaml.safe_load(path.read_text())
    data['agent']['config']['opencode_json']['instructions'] = [pattern]
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    config = load_config(path)
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    instructions = validate_agent_input(run, selected, config.identity())['instructions']
    assert isinstance(instructions, list) and len(instructions) == 1
    assert isinstance(instructions[0], str)
    assert (run / 'agent' / instructions[0]).read_bytes() == expected
    assert all(child.read_bytes() != external for child in (run / 'agent').rglob('*') if child.is_file())
    runtime = tmp_path / 'runtime'
    installed = install_agent_input(run, selected, config.identity(), runtime)['instructions']
    assert isinstance(installed, list) and len(installed) == 1 and isinstance(installed[0], str)
    assert (runtime / installed[0].removeprefix('/benchmark-runtime/')).read_bytes() == expected


@pytest.mark.parametrize('pattern', ['rules/**', 'rules/**/**'])
def test_recursive_skill_glob_omits_empty_directory_references(tmp_path: Path, pattern: str) -> None:
    """An empty glob match cannot create an unbacked native resource reference."""
    config_fixture(tmp_path)
    shared = tmp_path / 'rules/shared'
    (shared / 'empty').mkdir(parents=True)
    content = b'A shared skill.\n'
    (shared / 'SKILL.md').write_bytes(content)
    path = tmp_path / 'agent.yaml'
    data = yaml.safe_load(path.read_text())
    data['agent']['config']['opencode_json']['skills']['paths'] = [pattern]
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    config = load_config(path)
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    native = validate_agent_input(run, selected, config.identity())
    paths = native_object(native['skills'])['paths']
    # The glob retains rules/, shared/ and SKILL.md, but omits the empty match.
    assert isinstance(paths, list) and len(paths) == 3
    assert all(isinstance(value, str) and not value.endswith('/empty') for value in paths)
    frozen_skills = [receipt for receipt in selected.resources if receipt.path.endswith('/SKILL.md')]
    assert len(frozen_skills) == 3
    assert all((run / receipt.path).read_bytes() == content for receipt in frozen_skills)
    moved = tmp_path / 'moved'
    run.rename(moved)
    runtime = tmp_path / 'runtime'
    installed = install_agent_input(moved, selected, config.identity(), runtime)
    installed_paths = native_object(installed['skills'])['paths']
    assert isinstance(installed_paths, list) and len(installed_paths) == 3
    for value in installed_paths:
        assert isinstance(value, str)
        assert (runtime / value.removeprefix('/benchmark-runtime/')).exists()
    for receipt in frozen_skills:
        assert (runtime / receipt.path.removeprefix('agent/')).read_bytes() == content
    assert not list(runtime.rglob('empty'))


@pytest.mark.parametrize('pattern', ['rules/**', 'rules'])
def test_directory_resource_validation_preserves_component_order(tmp_path: Path, pattern: str) -> None:
    """Sibling punctuation cannot reorder the files bound by a directory identity."""
    config_fixture(tmp_path)
    shared = tmp_path / 'rules/shared'
    shared.mkdir(parents=True)
    contents = {'shared/a.md': b'Nested rule.\n', 'shared-extra.md': b'Sibling rule.\n'}
    for relative, content in contents.items():
        (tmp_path / 'rules' / relative).write_bytes(content)
    path = tmp_path / 'agent.yaml'
    data = yaml.safe_load(path.read_text())
    data['agent']['config']['opencode_json']['skills']['paths'] = [pattern]
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    config = load_config(path)
    resource = next(item for item in config.identity().resources if item.field == 'paths')
    assert [item.path for item in resource.files[:2]] == ['shared/a.md', 'shared-extra.md']
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    validate_agent_input(run, selected, config.identity())
    runtime = tmp_path / 'runtime'
    installed = install_agent_input(run, selected, config.identity(), runtime)
    paths = native_object(installed['skills'])['paths']
    assert isinstance(paths, list) and paths and isinstance(paths[0], str)
    root = runtime / paths[0].removeprefix('/benchmark-runtime/')
    assert {relative: (root / relative).read_bytes() for relative in contents} == contents
    for value in paths:
        assert isinstance(value, str)
        assert (runtime / value.removeprefix('/benchmark-runtime/')).exists()


@pytest.mark.parametrize(
    ('pattern', 'expected_names'),
    [('rules/**', {'show.md', '.hidden.md'}), ('rules/**/*.md', {'show.md'})],
)
def test_selected_directory_and_file_glob_have_distinct_hidden_file_behavior(
    tmp_path: Path, pattern: str, expected_names: set[str]
) -> None:
    """Selecting a whole directory includes hidden files that a file glob excludes."""
    config_fixture(tmp_path)
    rules = tmp_path / 'rules'
    rules.mkdir()
    for name in ['show.md', '.hidden.md']:
        (rules / name).write_text(f'Instructions from {name}.\n')
    path = tmp_path / 'agent.yaml'
    data = yaml.safe_load(path.read_text())
    data['agent']['config']['opencode_json']['skills']['paths'] = [pattern]
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    config = load_config(path)
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    resources = [receipt for receipt in selected.resources if receipt.path.startswith('agent/resources/2-')]
    assert {Path(receipt.path).name for receipt in resources} == expected_names
    runtime = tmp_path / 'runtime'
    install_agent_input(run, selected, config.identity(), runtime)
    for receipt in resources:
        assert (runtime / receipt.path.removeprefix('agent/')).read_bytes() == (run / receipt.path).read_bytes()


def test_freeze_rejects_directory_symlink_added_after_config_validation(tmp_path: Path) -> None:
    """A newly linked directory is rejected before its instructions are copied."""
    config_fixture(tmp_path)
    ordinary = tmp_path / 'rules/ordinary'
    ordinary.mkdir(parents=True)
    (ordinary / 'middle.md').write_text('Ordinary instructions.\n')
    extra = tmp_path / 'extra/nested'
    extra.mkdir(parents=True)
    external = b'External instructions.\n'
    (extra / 'external.md').write_bytes(external)
    path = tmp_path / 'agent.yaml'
    data = yaml.safe_load(path.read_text())
    data['agent']['config']['opencode_json']['instructions'] = ['rules/**/*.md']
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    config = load_config(path)
    (tmp_path / 'rules/link').symlink_to('../extra', target_is_directory=True)
    run = tmp_path / 'run'
    run.mkdir()
    with pytest.raises(BenchmarkError) as caught:
        freeze_agent_input(run, config)
    assert all(child.read_bytes() != external for child in (run / 'agent').rglob('*') if child.is_file())
    assert caught.value.code == 'resource_symlink'


def test_freeze_rejects_directory_replaced_by_symlink_with_identical_files(tmp_path: Path) -> None:
    """Matching bytes cannot hide a directory swapped for a symlink after loading."""
    config_fixture(tmp_path)
    ordinary = tmp_path / 'rules/ordinary'
    ordinary.mkdir(parents=True)
    (ordinary / 'middle.md').write_text('Ordinary instructions.\n')
    path = tmp_path / 'agent.yaml'
    data = yaml.safe_load(path.read_text())
    data['agent']['config']['opencode_json']['instructions'] = ['rules/**/*.md']
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    config = load_config(path)
    ordinary.rename(tmp_path / 'extra')
    ordinary.symlink_to('../extra', target_is_directory=True)
    run = tmp_path / 'run'
    run.mkdir()
    with pytest.raises(BenchmarkError) as caught:
        freeze_agent_input(run, config)
    assert caught.value.code == 'resource_symlink'
    assert not list((run / 'agent').rglob('middle.md'))


def test_ten_task_preparations_use_one_frozen_input_without_rereading_host_resources(tmp_path: Path) -> None:
    """Each private launcher uses the frozen snapshot; durable resources stay shared."""
    config = config_fixture(tmp_path)
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    frozen_skill = (run / 'agent/resources/2-0-0/tdd/SKILL.md').read_bytes()
    (tmp_path / 'tdd/SKILL.md').write_text('Host resource changed after freeze.\n')
    for task in range(10):
        private = tmp_path / f'private-{task}'
        source = private / 'source'
        source.mkdir(parents=True)
        sandbox = Sandbox(
            '/usr/bin/bwrap', source, source, private / 'home', private / 'runtime', Path('/usr/bin/true')
        )
        attempt = run / f'tasks/{task + 1:03d}-fixture/attempts/001'
        invocation = Invocation(config, sandbox, attempt, attempt, run_directory=run, agent_input=selected)
        invocation.prepare(f'Task {task}')
        assert (sandbox.runtime_files / 'resources/2-0-0/tdd/SKILL.md').read_bytes() == frozen_skill
        assert not (attempt / 'runtime').exists()
        assert read_json(attempt / 'launch.json')['agent_input'] == selected.to_wire()
    assert len(list(run.rglob('SKILL.md'))) == 1
    assert len(list(run.glob('agent/opencode.json'))) == 1


def test_effective_snapshot_rejects_a_symlink_ancestor_before_writing(tmp_path: Path) -> None:
    """Verify effective snapshot rejects a symlink ancestor before writing."""
    run = tmp_path / 'run'
    outside = tmp_path / 'outside'
    run.mkdir()
    outside.mkdir()
    (run / 'agent').symlink_to(outside, target_is_directory=True)
    with pytest.raises(BenchmarkError):
        save_effective(run, {'model': 'openai/fixture'})
    assert list(outside.iterdir()) == []
