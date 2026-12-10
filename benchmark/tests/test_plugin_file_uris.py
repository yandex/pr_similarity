"""Local plugin URIs retain exact filenames across freezing and installation."""

import glob
import os
from importlib.resources import files
from pathlib import Path
from urllib.parse import unquote, urlsplit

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
from benchmark.json_types import JsonObject
from benchmark.models.report import ReportAgentInput
from benchmark.persistence.artifact_refs import reference
from benchmark.persistence.storage import read_json, write_json

FILE_URI_CHARACTER_CLASS_CASES = [
    pytest.param('[a%2A].js', '[a*].js', ['*.js', 'a.js'], ['a].js', '*].js'], id='star'),
    pytest.param('[a%3F].js', '[a?].js', ['?.js', 'a.js'], ['?].js', 'a].js'], id='question-mark'),
    pytest.param('[a%5B].js', '[a[].js', ['[.js', 'a.js'], ['[].js', 'a].js'], id='opening-bracket'),
    pytest.param('[a%5D].js', '[]a].js', ['].js', 'a.js'], ['a].js', 'b.js'], id='closing-bracket'),
    pytest.param('[a%2Dc].js', '[-ac].js', ['-.js', 'a.js', 'c.js'], ['b.js', 'd.js'], id='literal-hyphen'),
    pytest.param('[%21a].js', '[a!].js', ['!.js', 'a.js'], ['b.js', 'c.js'], id='literal-exclamation'),
    pytest.param('[!a%2A].js', '[!a*].js', ['b.js'], ['a.js', '*.js', 'b].js'], id='negated-class'),
    pytest.param(
        '[a-c%2A].js',
        '[a-c*].js',
        ['*.js', 'a.js', 'b.js', 'c.js'],
        ['d.js', 'a].js', '*].js'],
        id='range-and-literal',
    ),
    pytest.param('[a-%63].js', '[a-c].js', ['a.js', 'b.js', 'c.js'], ['-.js', 'd.js'], id='encoded-range-endpoint'),
    pytest.param(
        '[a%2A%3F].js',
        '[a*?].js',
        ['*.js', '?.js', 'a.js'],
        ['*?.js', 'a].js', '?].js'],
        id='consecutive-escapes',
    ),
    pytest.param(
        '[]a%2A].js',
        '[]a*].js',
        ['*.js', '].js', 'a.js'],
        [']].js', 'a].js', '*].js'],
        id='leading-closing-bracket',
    ),
    pytest.param('[a%2A.js', '[[]a[*].js', ['[a*.js'], ['[abc.js', 'a.js', '*.js'], id='unmatched-opening-bracket'),
    pytest.param('[%21%2D].js', '[-!].js', ['!.js', '-.js'], ['a.js', '[!].js'], id='exclamation-and-hyphen'),
    pytest.param('[%21].js', '!.js', ['!.js'], ['a.js', '[!].js'], id='only-exclamation'),
    pytest.param('[!%21].js', '[!!].js', ['*.js', 'a.js'], ['!.js', 'a].js'], id='negated-exclamation'),
    pytest.param(
        '[0-%5D].js',
        '[]0-\\].js',
        ['0.js', '9.js', '@.js', 'A.js', 'Z.js', '[.js', '].js'],
        ['-.js', '^.js', 'a.js'],
        id='closing-bracket-range-endpoint',
    ),
    pytest.param('[!z-%61].js', '[!z-a].js', ['*.js', 'a.js', 'z.js'], ['aa.js', 'a].js'], id='negated-empty-range'),
    # Native fnmatch removes the reversed range before interpreting the
    # remaining leading '!'. Encoding ordinary members must preserve this.
    pytest.param('[9-0!x].js', '[9-0!x].js', ['!.js', 'a.js'], ['x.js'], id='native-empty-range-negation'),
    pytest.param('[9-0!%78].js', '[9-0!x].js', ['!.js', 'a.js'], ['x.js'], id='encoded-letter-after-empty-range'),
    pytest.param('[%39-%30!x].js', '[9-0!x].js', ['!.js', 'a.js'], ['x.js'], id='encoded-reversed-range-endpoints'),
    pytest.param('[9-0!%2A].js', '[9-0!*].js', ['!.js', 'a.js'], ['*.js'], id='encoded-star-after-empty-range'),
    pytest.param(
        '[9-0!%5B].js',
        '[9-0![].js',
        ['!.js', 'a.js'],
        ['[.js'],
        id='encoded-opening-bracket-after-empty-range',
    ),
    # Already-literal punctuation must retain native range cleanup and the
    # resulting role of a neighboring '!'; cover both reviewer spellings.
    pytest.param(
        '[9-0!x-].js',
        '[9-0!x-].js',
        ['!.js', 'a.js'],
        ['-.js', 'x.js'],
        id='raw-trailing-hyphen-after-empty-range',
    ),
    pytest.param(
        '[9-0!x%2D].js',
        '[9-0!x-].js',
        ['!.js', 'a.js'],
        ['-.js', 'x.js'],
        id='encoded-trailing-hyphen-after-empty-range',
    ),
    pytest.param(
        '[9-0!x!].js',
        '[9-0!x!].js',
        ['a.js'],
        ['!.js', 'x.js'],
        id='raw-trailing-exclamation-after-empty-range',
    ),
    pytest.param(
        '[9-0!x%21].js',
        '[9-0!x!].js',
        ['a.js'],
        ['!.js', 'x.js'],
        id='encoded-trailing-exclamation-after-empty-range',
    ),
    pytest.param(
        '[]-0!x].js',
        '[]-0!x].js',
        ['!.js', '].js', 'a.js'],
        ['x.js'],
        id='raw-leading-closing-bracket-range',
    ),
    pytest.param(
        '[%5D-0!x].js',
        '[]-0!x].js',
        ['!.js', '].js', 'a.js'],
        ['x.js'],
        id='encoded-leading-closing-bracket-range',
    ),
    pytest.param('[9-0%21x].js', '[9-0!x].js', ['!.js', 'a.js'], ['x.js'], id='encoded-exclamation-becomes-negation'),
    pytest.param(
        '[9-0%21].js',
        '[9-0!].js',
        ['!.js', '-.js', 'a.js', 'x.js'],
        ['.js', 'aa.js'],
        id='encoded-exclamation-after-empty-range',
    ),
    # CPython's fnmatch cases distinguish edge hyphens, leading brackets,
    # negation and reversed ranges from escaping outside a character class.
    pytest.param('[%2Db].js', '[-b].js', ['-.js', 'b.js'], ['a.js'], id='leading-hyphen'),
    pytest.param('[b%2D].js', '[b-].js', ['-.js', 'b.js'], ['a.js'], id='trailing-hyphen'),
    pytest.param('[!b%2D].js', '[!b-].js', ['!.js', 'a.js', 'x.js'], ['-.js', 'b.js'], id='negated-trailing-hyphen'),
    pytest.param('[!%5D].js', '[!]].js', ['!.js', 'a.js'], ['].js'], id='negated-closing-bracket'),
    pytest.param('[%5D].js', '[]].js', ['].js'], ['a.js', '[]].js'], id='only-closing-bracket'),
    pytest.param(
        '[d-b%5B-^].js',
        '[d-b[-^].js',
        ['[.js', '].js', '^.js'],
        ['a.js', 'b.js', 'd.js'],
        id='opening-bracket-range-after-empty-range',
    ),
    pytest.param(
        '[%21z-a].js',
        '!.js',
        ['!.js'],
        ['a.js', 'x.js', 'z.js'],
        id='literal-leading-exclamation-with-empty-range',
    ),
    pytest.param(
        '[9-0!%2Dx].js',
        '[!x-].js',
        ['!.js', 'a.js'],
        ['-.js', 'x.js'],
        id='literal-range-hyphen-after-empty-range',
    ),
    pytest.param(
        '[%210x-a-b].js',
        '[-!0b].js',
        ['!.js', '-.js', '0.js', 'b.js'],
        ['1.js', 'a.js', 'x.js'],
        id='range-cleanup-retains-literal-hyphen',
    ),
    pytest.param(
        '[9-0!x%2Dy].js',
        '[!xy-].js',
        ['!.js', 'a.js'],
        ['-.js', 'x.js', 'y.js'],
        id='negation-before-encoded-range-hyphen',
    ),
    pytest.param(
        '[9-0%21x%2Dy].js',
        '[!xy-].js',
        ['!.js', 'a.js'],
        ['-.js', 'x.js', 'y.js'],
        id='encoded-negation-before-encoded-range-hyphen',
    ),
]


def plugin_config(directory: Path, plugins: list[str]) -> RunConfig:
    """Load a minimal native configuration with real declared plugin inputs."""
    path = directory / 'agent.yaml'
    path.write_text(
        yaml.safe_dump(
            {
                'schema_version': 1,
                'agent': {
                    'name': 'plugin-uri-fixture',
                    'runtime': 'opencode:v1.18.33',
                    'config': {'opencode_json': {'model': 'example/model', 'plugin': plugins}},
                },
            }
        )
    )
    return load_config(path)


def plugin_values(native: JsonObject) -> list[str]:
    """Check the native plugin list before inspecting its exact values."""
    values = native['plugin']
    assert isinstance(values, list) and all(isinstance(value, str) for value in values)
    return [value for value in values if isinstance(value, str)]


def assert_installed_plugin(runtime: Path, value: str, relative: str, content: bytes) -> None:
    """Bind a real URI's decoded target to the installed file and original bytes."""
    target = Path('/benchmark-runtime') / relative
    assert value == target.as_uri()
    parsed = urlsplit(value)
    assert parsed.scheme == 'file' and parsed.netloc == ''
    assert parsed.query == '' and parsed.fragment == ''
    decoded = Path(unquote(parsed.path))
    assert decoded == target
    assert (runtime / decoded.relative_to('/benchmark-runtime')).read_bytes() == content


@pytest.mark.parametrize('input_kind', ['file_uri', 'path'])
@pytest.mark.parametrize(
    ('folder', 'name'),
    [
        ('plugins', 'plugin.js'),
        ('my plugins', 'my plugin.js'),
        ('плагины', 'плагин.js'),
        ('plugins', 'plugin#v1.js'),
        ('plugins', 'plugin%20.js'),
        ('plugins', 'plugin%2fother.js'),
        ('plugins', 'plugin[1]?.js'),
        ('plugins', 'plugin*.js'),
        ('plugins', 'plugin[.js'),
    ],
)
def test_local_plugin_roundtrip_preserves_literal_filename(
    tmp_path: Path, input_kind: str, folder: str, name: str
) -> None:
    """URI encoding must not alter identities, copied bytes or portable references."""
    plugin = tmp_path / folder / name
    plugin.parent.mkdir()
    content = b'export default async () => ({ tool: {} });\n'
    plugin.write_bytes(content)
    # Decoding wildcard characters must not select this additional plugin.
    (plugin.parent / 'plugin1x.js').write_bytes(b'export default { name: "not selected" };\n')
    # Plain paths remain glob patterns; as_uri() names this one literal file.
    plain = glob.escape(str(plugin))
    plain_identity = plugin_config(tmp_path, [plain]).identity()
    value = plugin.as_uri() if input_kind == 'file_uri' else plain
    config = plugin_config(tmp_path, [value])
    assert config.identity() == plain_identity
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    relative = 'resources/1-0-0/' + name
    portable = validate_agent_input(run, selected, config.identity())
    assert plugin_values(portable) == ['file://' + relative]
    frozen_bytes = (run / selected.config.path).read_bytes()
    frozen_receipt = selected.config.to_wire()
    plugin.unlink()
    moved = tmp_path / 'moved'
    run.rename(moved)
    runtime = tmp_path / 'runtime'
    installed = install_agent_input(moved, selected, config.identity(), runtime)
    assert_installed_plugin(runtime, plugin_values(installed)[0], relative, content)
    effective = save_effective(moved, installed)
    assert read_json(moved / effective.path) == portable
    assert validate_agent_input(moved, selected, config.identity()) == portable
    assert (moved / selected.config.path).read_bytes() == frozen_bytes
    assert selected.config.to_wire() == frozen_receipt


def test_file_uri_decodes_percent_escapes_once(tmp_path: Path) -> None:
    """A literal percent sequence must not select a similarly named decoded file."""
    plugin = tmp_path / 'plugin%20.js'
    content = b'export default { name: "literal percent" };\n'
    plugin.write_bytes(content)
    (tmp_path / 'plugin .js').write_bytes(b'export default { name: "wrong file" };\n')
    config = plugin_config(tmp_path, [plugin.as_uri()])
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    assert (run / 'agent/resources/1-0-0/plugin%20.js').read_bytes() == content
    runtime = tmp_path / 'runtime'
    native = install_agent_input(run, selected, config.identity(), runtime)
    assert_installed_plugin(runtime, plugin_values(native)[0], 'resources/1-0-0/plugin%20.js', content)


def test_native_plugin_entries_keep_order_and_nonlocal_values(tmp_path: Path) -> None:
    """Local URI rewriting cannot decode native package, HTTP or environment entries."""
    first = tmp_path / 'first plugin.js'
    second = tmp_path / 'second#plugin.js'
    first.write_bytes(b'export default { name: "first" };\n')
    second.write_bytes(b'export default { name: "second" };\n')
    unchanged = ['fixture-plugin@1.2.3', 'https://example.test/a%20b.js?version=1#entry', '{env:OPTIONAL_PLUGIN}']
    values = [first.as_uri(), unchanged[0], unchanged[1], second.as_uri(), unchanged[2]]
    config = plugin_config(tmp_path, values)
    resources = [(resource.field, resource.index) for resource in config.identity().resources]
    assert resources == [('plugin', 0), ('plugin', 3)]
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    runtime = tmp_path / 'runtime'
    installed = plugin_values(install_agent_input(run, selected, config.identity(), runtime))
    assert [installed[1], installed[2], installed[4]] == unchanged
    assert_installed_plugin(runtime, installed[0], 'resources/1-0-0/first plugin.js', first.read_bytes())
    assert_installed_plugin(runtime, installed[3], 'resources/1-3-0/second#plugin.js', second.read_bytes())


@pytest.mark.parametrize('name', ['plugin%20#v1.js', 'plugin%2fother.js', 'plugin%2e%2e.js'])
def test_existing_literal_frozen_plugin_reference_remains_unchanged(tmp_path: Path, name: str) -> None:
    """Read the existing portable format without interpreting its percent or hash characters."""
    content = b'export default { name: "legacy frozen plugin" };\n'
    plugin = tmp_path / name
    plugin.write_bytes(content)
    config = plugin_config(tmp_path, [str(plugin)])
    run = tmp_path / 'run'
    agent = run / 'agent'
    relative = 'resources/1-0-0/' + name
    resource = agent / relative
    resource.parent.mkdir(parents=True)
    resource.write_bytes(content)
    instructions = files('benchmark').joinpath('resources/task_instructions.txt').read_bytes()
    (agent / 'task_instructions.txt').write_bytes(instructions)
    # Construct the established wire representation without calling the new producer.
    portable: JsonObject = {'model': 'example/model', 'plugin': ['file://' + relative]}
    write_json(agent / 'opencode.json', portable, preserve_order=True)
    selected = ReportAgentInput(
        config=reference(run, 'agent/opencode.json'),
        resources=[reference(run, 'agent/' + relative), reference(run, 'agent/task_instructions.txt')],
    )
    before = {receipt.path: (run / receipt.path).read_bytes() for receipt in [selected.config, *selected.resources]}
    plugin.unlink()
    assert validate_agent_input(run, selected, config.identity()) == portable
    runtime = tmp_path / 'runtime'
    installed = install_agent_input(run, selected, config.identity(), runtime)
    assert_installed_plugin(runtime, plugin_values(installed)[0], relative, content)
    effective = save_effective(run, installed)
    assert read_json(run / effective.path) == portable
    assert {path: (run / path).read_bytes() for path in before} == before


def test_unfrozen_preparation_encodes_local_plugin_uri(tmp_path: Path) -> None:
    """The legacy preparation path must provide the same usable native URI."""
    plugin = tmp_path / 'plugin%20#v1.js'
    content = b'export default { name: "unfrozen plugin" };\n'
    plugin.write_bytes(content)
    config = plugin_config(tmp_path, [str(plugin)])
    source = tmp_path / 'source'
    source.mkdir()
    runtime = tmp_path / 'runtime'
    sandbox = Sandbox('/usr/bin/bwrap', source, source, tmp_path / 'home', runtime, Path('/usr/bin/true'))
    invocation = Invocation(config, sandbox, tmp_path / 'artifacts', tmp_path / 'logs')
    invocation.prepare('Task: fixture')
    native = read_json(runtime / 'config.json')
    assert_installed_plugin(runtime, plugin_values(native)[0], 'resources/1-0-0/plugin%20#v1.js', content)


def test_changed_file_uri_resource_is_rejected_after_loading(tmp_path: Path) -> None:
    """Decoding a URI cannot bypass the resource identity frozen by the loader."""
    plugin = tmp_path / 'my plugin.js'
    plugin.write_bytes(b'export default { version: 1 };\n')
    config = plugin_config(tmp_path, [plugin.as_uri()])
    plugin.write_bytes(b'export default { version: 2 };\n')
    run = tmp_path / 'run'
    run.mkdir()
    with pytest.raises(BenchmarkError) as caught:
        freeze_agent_input(run, config)
    assert caught.value.code == 'resource_changed'


@pytest.mark.parametrize('pattern', ['*.js', '[ab].js'])
def test_file_uri_patterns_preserve_unescaped_globs(tmp_path: Path, pattern: str) -> None:
    """Encoded directory names and deliberately unescaped globs work together."""
    directory = tmp_path / 'my plugins'
    directory.mkdir()
    contents = {'a.js': b'export default { name: "a" };\n', 'b.js': b'export default { name: "b" };\n'}
    for name, content in contents.items():
        (directory / name).write_bytes(content)
    (directory / 'ignored.txt').write_text('Not a plugin.\n')
    value = directory.as_uri() + '/' + pattern
    config = plugin_config(tmp_path, [value])
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    runtime = tmp_path / 'runtime'
    installed = plugin_values(install_agent_input(run, selected, config.identity(), runtime))
    assert len(installed) == 2
    for index, (name, content) in enumerate(contents.items()):
        assert_installed_plugin(runtime, installed[index], f'resources/1-0-{index}/' + name, content)


@pytest.mark.parametrize(('pattern', 'plain_pattern', 'expected', 'ignored'), FILE_URI_CHARACTER_CLASS_CASES)
def test_file_uri_character_classes_freeze_exact_plugins(
    tmp_path: Path, pattern: str, plain_pattern: str, expected: list[str], ignored: list[str]
) -> None:
    """URI literals retain their class membership without selecting similarly named files."""
    directory = tmp_path / 'my plugins'
    directory.mkdir()
    contents = {name: ('// ' + name + '\nexport default {};\n').encode() for name in expected + ignored}
    for name, content in contents.items():
        (directory / name).write_bytes(content)
    assert sorted(glob.glob(plain_pattern, root_dir=directory)) == expected
    config = plugin_config(tmp_path, [directory.as_uri() + '/' + pattern])
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    portable = validate_agent_input(run, selected, config.identity())
    relatives = [f'resources/1-0-{index}/{name}' for index, name in enumerate(expected)]
    assert plugin_values(portable) == ['file://' + relative for relative in relatives]
    assert [receipt.path for receipt in selected.resources] == [
        *['agent/' + relative for relative in relatives],
        'agent/task_instructions.txt',
    ]
    assert config.identity() == plugin_config(tmp_path, [glob.escape(str(directory)) + '/' + plain_pattern]).identity()
    for name, relative in zip(expected, relatives, strict=True):
        assert (run / 'agent' / relative).read_bytes() == contents[name]
    runtime = tmp_path / 'runtime'
    installed = install_agent_input(run, selected, config.identity(), runtime)
    assert [Path(unquote(urlsplit(value).path)).name for value in plugin_values(installed)] == expected
    for name, relative, value in zip(expected, relatives, plugin_values(installed), strict=True):
        assert_installed_plugin(runtime, value, relative, contents[name])
    effective = save_effective(run, installed)
    assert read_json(run / effective.path) == portable


@pytest.mark.parametrize('pattern', ['[z-a].js', '[z-%61].js'])
def test_file_uri_empty_character_class_does_not_match(tmp_path: Path, pattern: str) -> None:
    """Decoding a range endpoint cannot turn an empty class into a matching pattern."""
    for name in ['a.js', 'z.js', '-.js', '[z-a].js']:
        (tmp_path / name).write_text('export default {};\n')
    with pytest.raises(BenchmarkError) as caught:
        plugin_config(tmp_path, [tmp_path.as_uri() + '/' + pattern])
    assert caught.value.code == 'resource_missing'


def test_localhost_file_uri_selects_the_local_file(tmp_path: Path) -> None:
    """The standard localhost authority is accepted without becoming a directory name."""
    plugin = tmp_path / 'my plugin.js'
    content = b'export default { name: "localhost" };\n'
    plugin.write_bytes(content)
    value = plugin.as_uri().replace('file:///', 'file://LOCALHOST/')
    config = plugin_config(tmp_path, [value])
    run = tmp_path / 'run'
    run.mkdir()
    selected = freeze_agent_input(run, config)
    runtime = tmp_path / 'runtime'
    installed = plugin_values(install_agent_input(run, selected, config.identity(), runtime))
    assert_installed_plugin(runtime, installed[0], 'resources/1-0-0/my plugin.js', content)


@pytest.mark.parametrize(
    'case',
    [
        'remote_authority',
        'relative_path',
        'query',
        'empty_query',
        'fragment',
        'empty_fragment',
        'malformed_escape',
        'invalid_utf8',
        'nul',
        'raw_control',
        'encoded_separator',
    ],
)
def test_unsupported_file_uris_fail_before_selecting_resources(tmp_path: Path, case: str) -> None:
    """Reject ambiguous or unsupported URI syntax instead of reading a different local file."""
    plugin = tmp_path / 'plugin.js'
    plugin.write_text('export default {};\n')
    uri = plugin.as_uri()
    values = {
        'remote_authority': uri.replace('file:///', 'file://remote.invalid/'),
        'relative_path': 'file:plugin.js',
        'query': uri + '?version=1',
        'empty_query': uri + '?',
        'fragment': uri + '#entry',
        'empty_fragment': uri + '#',
        'malformed_escape': uri.replace('plugin.js', 'plugin%2.js'),
        'invalid_utf8': uri.replace('plugin.js', 'plugin%FF.js'),
        'nul': uri.replace('plugin.js', 'plugin%00.js'),
        'raw_control': uri.replace('plugin.js', 'plug\tin.js'),
        'encoded_separator': uri.replace('/plugin.js', '%2Fplugin.js'),
    }
    with pytest.raises(BenchmarkError) as caught:
        plugin_config(tmp_path, [values[case]])
    assert caught.value.code == 'resource_uri'


@pytest.mark.parametrize('linked', ['file', 'directory'])
def test_file_uri_cannot_hide_a_resource_symlink(tmp_path: Path, linked: str) -> None:
    """Decoding URI path components retains selected-link and directory-prefix checks."""
    directory = tmp_path / 'actual'
    directory.mkdir()
    plugin = directory / 'plugin.js'
    plugin.write_text('export default {};\n')
    if linked == 'file':
        selected = tmp_path / 'linked plugin.js'
        selected.symlink_to(plugin)
    else:
        link = tmp_path / 'linked plugins'
        link.symlink_to(directory, target_is_directory=True)
        selected = link / 'plugin.js'
    with pytest.raises(BenchmarkError) as caught:
        plugin_config(tmp_path, [selected.as_uri()])
    assert caught.value.code == 'resource_symlink'


def test_file_uri_rejects_fifo_before_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An encoded URI cannot bypass the nonblocking special-file rejection."""
    fifo = tmp_path / 'my plugin.js'
    os.mkfifo(fifo)
    original_read = Path.read_bytes

    def checked_read(path: Path) -> bytes:
        """Fail immediately if type validation ever attempts to open the named pipe."""
        assert path != fifo, 'URI resource validation attempted to read a FIFO.'
        return original_read(path)

    monkeypatch.setattr(Path, 'read_bytes', checked_read)
    with pytest.raises(BenchmarkError) as caught:
        plugin_config(tmp_path, [fifo.as_uri()])
    assert caught.value.code == 'resource_type'
    assert caught.value.paths == [str(fifo)]


@pytest.mark.parametrize('component', ['.', '..', '%2e%2e'])
def test_effective_runtime_uri_rejects_directory_traversal(tmp_path: Path, component: str) -> None:
    """Portable snapshots cannot preserve dot-segment aliases as resource owners."""
    native: JsonObject = {'plugin': [f'file:///benchmark-runtime/resources/1-0-0/{component}/plugin.js']}
    with pytest.raises(BenchmarkError) as caught:
        save_effective(tmp_path, native)
    assert caught.value.code == 'invalid_agent_input'
