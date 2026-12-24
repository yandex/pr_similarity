"""Public runner, real Git/bubblewrap/native SQLite and host operations roundtrip offline."""

import json
import lzma
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NoReturn

import pytest
import yaml
from benchmark.config import RunConfig, load_config
from benchmark.execution.provisioning import Runtime
from benchmark.metrics.rescore import rescore
from benchmark.models import Report, State
from benchmark.models.base import WireModel
from benchmark.models.evidence import Seal, Start
from benchmark.models.report import ReportTask
from benchmark.models.runtime import ProvisioningReceipt
from benchmark.persistence.run_store import RunStore
from benchmark.persistence.storage import (
    bytes_sha256,
    canonical_bytes,
    read_json,
    write_json,
)
from benchmark.persistence.triplets import read_triplets
from benchmark.pricing.operations import reprice
from benchmark.publication.archive import create_archive, verify_archive
from benchmark.runtime import coordinator
from benchmark.runtime.runner import run
from benchmark.validation.basket import load_basket
from benchmark.validation.contracts import validate_document
from benchmark.validation.triplet_paths import triplet_path
from benchmark.vcs.git import GitCache
from host_requirements import require_proc_children
from test_basket import FixtureBasket, payload
from test_pricing import policy
from test_workspace import git


@dataclass(frozen=True)
class Workflow:
    """Own local immutable inputs and the only replaced network provisioning adapter."""

    config: RunConfig
    dataset: Path
    runtime: Runtime
    pricing: Path


def _history(root: Path) -> tuple[GitCache, str, str]:
    """Create real source commits and prefill the exact HTTPS-keyed bare cache offline."""
    repository = root / 'repository'
    repository.mkdir()
    git(repository, 'init', '-q')
    (repository / 'src').mkdir()
    before_files = {
        'value.py': 'value = 1\n',
        'deleted.py': 'deleted = True\n',
        'empty.py': '',
        'shape.py': 'shape = 1\n',
        'naïve file.py': 'greeting = "Hello"\n',
    }
    for name, content in before_files.items():
        (repository / 'src' / name).write_text(content, encoding='utf-8')
    git(repository, 'add', '.')
    git(repository, 'commit', '-qm', 'before-only source')
    before = git(repository, 'rev-parse', 'HEAD')
    (repository / 'src/value.py').write_text('value = 2\n')
    (repository / 'src/deleted.py').unlink()
    (repository / 'src/added.py').write_text('added = True\n')
    (repository / 'src/human-only.py').write_text('human_only = True\n')
    (repository / 'src/empty.py').chmod(0o755)
    (repository / 'src/shape.py').unlink()
    (repository / 'src/shape.py').mkdir()
    (repository / 'src/shape.py/leaf.py').write_text('leaf = 2\n')
    (repository / 'src/naïve file.py').write_text('greeting = "Привет"\n', encoding='utf-8')
    git(repository, 'add', '.')
    git(repository, 'commit', '-qm', 'human reference')
    after = git(repository, 'rev-parse', 'HEAD')
    cache = GitCache(root / 'cache/git', 'https://github.com/owner/repo.git')
    cache.path.parent.mkdir(parents=True)
    subprocess.run(['git', 'clone', '--bare', '-q', str(repository), str(cache.path)], check=True)
    return cache, before, after


def _basket(cache: GitCache, before: str, after: str, version: int) -> FixtureBasket:
    """Bind every changed source blob/mode to real endpoint trees in a frozen basket."""
    data = payload(version=version)
    row = data['tasks'][0]
    trees = {role: cache.tree(revision) for role, revision in [('before', before), ('after', after)]}
    row['workspace'] = '.'
    row['revisions'].update(before=before, after=after)
    for role, revision in [('before', before), ('after', after)]:
        row['revisions'][role + '_tree'] = cache.run('rev-parse', revision + '^{tree}').decode().strip()
    row['provenance']['retrieval'].update({key: value for key, value in row['revisions'].items() if key != 'policy'})
    row['provenance']['source_revisions'].update(base_sha=before, head_sha=after)
    files = []
    for path in sorted(trees['before'].keys() | trees['after'].keys()):
        base, human = trees['before'].get(path), trees['after'].get(path)
        if base == human:
            continue
        item = {
            'path': path,
            'status': 'added' if base is None else ('deleted' if human is None else 'modified'),
            'additions': 0 if human is None else len(cache.blob(human).splitlines()),
            'deletions': 0 if base is None else len(cache.blob(base).splitlines()),
        }
        for role, entry in [('before', base), ('after', human)]:
            item[role + '_blob'], item[role + '_mode'] = (None, None) if entry is None else (entry.oid, entry.mode)
        files.append(item)
    row['changes']['files'] = files
    additions, deletions = (sum(item[key] for item in files) for key in ('additions', 'deletions'))
    row['changes']['stats'] = {
        'files_count': len(files),
        'additions': additions,
        'deletions': deletions,
        'changed_lines': additions + deletions,
        'patch_chars': 0,
    }
    return data


def _inputs(root: Path, basket_version: int = 3) -> Workflow:
    """Freeze UTF-8 operator config, untouched compact basket bytes and synthetic tariff inputs."""
    cache, before, after = _history(root)
    dataset = root / 'basket.json'
    template = Path(__file__).parent / f'fixtures/basket-v{basket_version}/github.json'
    template_bytes = template.read_bytes()
    data = _basket(cache, before, after, basket_version)
    frozen = canonical_bytes(data) + b'\n'
    dataset.write_bytes(frozen)
    basket = load_basket(dataset)
    assert basket.schema_version == basket_version and basket.content == frozen
    cache.verify_reference(basket.rows[0])
    assert template.read_bytes() == template_bytes
    executable = root / 'controlled-opencode'
    executable.write_bytes((Path(__file__).parent / 'fixtures/native-workflow.py').read_bytes())
    executable.chmod(0o755)
    native = {
        'model': 'provider/model',
        'provider': {'provider': {'models': {'model': {'options': {'reasoningEffort': 'medium'}}}}},
    }
    config_path = root / 'config.yaml'
    config_path.write_text(
        yaml.safe_dump(
            {
                'schema_version': 1,
                'workers': 1,
                'tags': ['model:user-label', 'Setup:Офлайн', 'Setup:Офлайн'],
                'agent': {
                    'name': 'Offline artifact workflow',
                    'runtime': 'opencode:v1.18.33',
                    'config': {'opencode_json': native},
                    'timeout_seconds': 10,
                },
                'provisioning': {'cache_dir': str(root / 'cache')},
                'sandbox': {'executable': '/usr/bin/bwrap', 'auto_install': False},
            },
            allow_unicode=True,
        ),
        encoding='utf-8',
    )
    runtime = Runtime(
        executable,
        ProvisioningReceipt(
            selector='opencode:v1.18.33',
            actual_version='1.18.33',
            asset_name='offline-native-fixture.py',
            platform='linux-x64-offline-fixture',
            archive_sha256=bytes_sha256(executable.read_bytes()),
            binary_sha256=bytes_sha256(executable.read_bytes()),
        ),
    )
    tariffs = policy()
    tariffs['models'][0].update(provider='provider', model='model', long_context=None)
    pricing = root / 'pricing.yaml'
    pricing.write_text(yaml.safe_dump(tariffs))
    return Workflow(load_config(config_path), dataset, runtime, pricing)


def _serialization(directory: Path, frozen_basket: bytes) -> None:
    """Check complete JSON serialization separately from frozen inputs and compact JSONL."""
    assert (directory / 'basket.json').read_bytes() == frozen_basket
    for path in directory.rglob('*.json'):
        if path == directory / 'basket.json':
            continue
        content = path.read_bytes()
        data = json.loads(content)
        if path.name in (
            'report.json',
            'run.json',
            'state.json',
            'start.json',
            'seal.json',
            'outcome.json',
            'scoring.json',
        ):
            assert data['schema_version'] == 2
        assert content == (json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode('utf-8'), path
        assert b'\r\n' not in content and content.endswith(b'\n')
    events = list(directory.rglob('*.jsonl'))
    assert events
    for path in events:
        for line in path.read_text(encoding='utf-8').splitlines():
            assert line == json.dumps(json.loads(line), ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    assert not list(directory.glob('*.html')) and not list(directory.glob('*.md'))
    assert not (directory / 'checkpoint.json').exists()


def _roles(directory: Path, report: object) -> None:
    """Prove original paths/extensions and all role-pair availability without fabricating absent files."""
    report = Report.model_validate(report)
    row = report.tasks[0]
    assert row.artifacts.triplets_manifest is not None
    index_path = directory / row.artifacts.triplets_manifest
    bundle = read_triplets(index_path.parent, owner=row, run_id=report.run.id)
    entries = {entry.path: entry for entry in bundle.index.entries}
    assert {'src/value.py', 'src/empty.py', 'src/shape.py', 'src/shape.py/leaf.py'} <= entries.keys()
    for path, entry in entries.items():
        parents = {
            Path(value.path).parent
            for value in (entry.files.base, entry.files.human, entry.files.ai)
            if value is not None
        }
        assert len(parents) <= 1
        for role, exists, mode, receipt in (
            ('base', entry.exists.base, entry.modes.base, entry.files.base),
            ('human', entry.exists.human, entry.modes.human, entry.files.human),
            ('ai', entry.exists.ai, entry.modes.ai, entry.files.ai),
        ):
            if exists:
                assert receipt is not None and receipt.path == triplet_path(entry.number, path, role)
                content = (index_path.parent / receipt.path).read_bytes()
                assert receipt.size_bytes == len(content) and receipt.sha256 == bytes_sha256(content)
            else:
                assert receipt is None and mode is None
    value_exists = entries['src/value.py'].exists
    assert value_exists.base and value_exists.human and value_exists.ai
    empty = entries['src/empty.py'].files
    assert all(receipt is not None and receipt.size_bytes == 0 for receipt in (empty.base, empty.human, empty.ai))
    for path, expected in [
        ('src/deleted.py', (True, False, False)),
        ('src/added.py', (False, True, True)),
        ('src/human-only.py', (False, True, False)),
        ('src/agent-only.py', (False, False, True)),
        ('src/shape.py', (True, False, False)),
        ('src/shape.py/leaf.py', (False, True, True)),
    ]:
        actual = entries[path].exists
        assert (actual.base, actual.human, actual.ai) == expected


def _export(directory: Path, archive: Path) -> None:
    """Export actual producer evidence only when the bounded fixture output is explicitly requested."""
    destination = os.environ.get('PRSIM_ARTIFACT_FIXTURE_DIR')
    if destination is None:
        return
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=True)
    saved = root / directory.name
    shutil.copytree(directory, saved)
    shutil.copyfile(archive, root / 'producer.tar.gz')
    for name in ('report.json', 'basket.json', 'config_identity.json', 'manifest.json', 'run.json'):
        shutil.copyfile(directory / name, root / name)
    report = Report.model_validate(read_json(directory / 'report.json'))
    write_json(
        root / 'current.json',
        {
            'run_directory': saved.name,
            'archive': 'producer.tar.gz',
            'run_id': report.run.id,
            'adapter': 'provider-free executable fixture',
            'sandbox': read_json(directory / '_meta/sandbox.json'),
            'native_attempt': report.tasks[0].final_attempt,
            'role_pairs': ['base-human', 'base-ai', 'human-ai'],
            'source_cases': [
                'modified',
                'added',
                'deleted',
                'human-only',
                'agent-only',
                'existing-empty',
                'file-to-directory',
                'unicode-space-path',
            ],
        },
    )


@pytest.mark.parametrize('basket_version', [1, 2, 3])
def test_public_runner_native_artifact_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, basket_version: int
) -> None:
    """Execute the public runner and every host operation using real current producer artifacts."""
    inputs = _inputs(tmp_path, basket_version)
    frozen = inputs.dataset.read_bytes()
    monkeypatch.setattr(coordinator, 'provision_opencode', lambda *_args, **_kwargs: inputs.runtime)
    code, directory = run(inputs.config, inputs.dataset, output=tmp_path / 'runs', progress='off')
    assert code == 0
    report = Report.model_validate(read_json(directory / 'report.json'))
    validate_document('report', report)
    assert report.schema_version == 2
    assert re.fullmatch(r'\d{8}T\d{6}Z-offline-artifact-workflow-[0-9a-f]{8}', directory.name)
    stamp = datetime.fromisoformat(report.run.created_at).strftime('%Y%m%dT%H%M%SZ')
    assert directory.name.startswith(stamp + '-offline-artifact-workflow-')
    assert report.run.tags == inputs.config.data.tags
    assert report.inference.configured.effort.value == 'medium'
    assert report.inference.effective.model.value == 'provider/model'
    row = report.tasks[0]
    assert row.execution.status == 'completed' and row.scoring.status == 'available'
    assert row.progress.phase == 'completed'
    assert row.final_attempt is not None
    assert (
        row.progress.updated_at is not None
        and row.final_attempt is not None
        and row.final_attempt.finished_at is not None
    )
    assert datetime.fromisoformat(row.progress.updated_at) >= datetime.fromisoformat(row.final_attempt.finished_at)
    original_progress = row.progress.model_copy(deep=True)
    assert row.telemetry.tokens.total == 16 and row.telemetry.cost.amount == 0.5
    _roles(directory, report)
    assert (
        row.artifacts.outcome is not None
        and row.artifacts.agent_log is not None
        and row.telemetry.session_db is not None
    )
    outcome = directory / row.artifacts.outcome
    assert row.final_attempt is not None
    original_outcome, original_attempt = outcome.read_bytes(), row.final_attempt.model_copy(deep=True)
    seal = directory / Path(row.artifacts.outcome).with_name('seal.json')
    original_seal = seal.read_bytes()
    assert Seal.model_validate(read_json(seal)).native_timing.finished_at == original_attempt.finished_at
    assert 'Offline fixture: Завершено' in (directory / row.artifacts.agent_log).read_text(encoding='utf-8')
    assert row.telemetry.session_db is not None
    assert b'OFFLINE_PRIVATE_SENTINEL' not in lzma.decompress((directory / row.telemetry.session_db.path).read_bytes())
    human_log = (directory / 'run.log').read_text(encoding='utf-8')
    assert 'Task 001/1 · attempt 1' in human_log
    assert 'Final: processed 1/1; tasks complete 1/1; native completed 1' in human_log
    assert 'Final states: {' not in human_log
    for log in directory.rglob('*.log'):
        assert '"sessionID"' not in log.read_text(encoding='utf-8')
    moved = tmp_path / 'relocated' / directory.name
    moved.parent.mkdir()
    directory.rename(moved)
    (moved / 'report.json').unlink()

    def forbidden(*_args: object, **_kwargs: object) -> NoReturn:
        """Any provisioning or native replay after a completed move is a regression."""
        raise AssertionError('completed resume must use saved native facts')

    monkeypatch.setattr(coordinator, 'provision_opencode', forbidden)
    assert run(inputs.config, inputs.dataset, resume=moved, progress='off')[0] == 0
    assert rescore(moved, level='ERROR') == 0
    assert reprice(moved, inputs.pricing, level='ERROR') == 0
    current = Report.model_validate(read_json(moved / 'report.json'))
    assert current.tasks[0].final_attempt == original_attempt
    assert current.tasks[0].progress == original_progress
    resumed_log = (moved / 'run.log').read_text(encoding='utf-8')
    assert 'Resume plan: reused 1; host-only recovery 0; new attempts 0; blocked 0.' in resumed_log
    assert 'All-attempt native reported: known subtotal USD 0.5' in resumed_log
    assert (moved / row.artifacts.outcome).read_bytes() == original_outcome
    assert (moved / seal.relative_to(directory)).read_bytes() == original_seal
    assert current.last_rescore is not None and current.last_reprice is not None
    assert len(list(moved.glob('tasks/*/attempts/*/start.json'))) == 1
    assert current.tasks[0].telemetry.api_equivalent is not None
    price = current.tasks[0].telemetry.api_equivalent
    assert price is not None and price.amount is not None and price.amount > 0
    archive = create_archive(moved, tmp_path / 'producer.tar.gz')
    assert verify_archive(archive.path).complete
    with tarfile.open(archive.path, 'r:gz') as saved:
        member = saved.extractfile('basket.json')
        assert member is not None
        with member:
            assert member.read() == frozen
    _serialization(moved, frozen)
    _export(moved, archive.path)


def _process_identity(pid: int) -> tuple[str, int] | None:
    """Inspect only an owned PID's state/start identity without reading process environments."""
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    except OSError:
        return None
    return fields[0], int(fields[19])


class ProcessIdentity(WireModel):
    """Identify a test-owned child without inspecting its environment."""

    pid: int
    start_time: int


class CrashNotice(WireModel):
    """Describe the exact durable boundary reached by the owned crash driver."""

    boundary: str
    run_directory: str
    pid: int
    descendants: list[ProcessIdentity]


def _living(descendants: list[ProcessIdentity]) -> list[int]:
    """Return still-running descendants while protecting against PID reuse and zombies."""
    result = []
    for item in descendants:
        identity = _process_identity(item.pid)
        if identity is not None and identity[1] == item.start_time and identity[0] != 'Z':
            result.append(item.pid)
    return result


def _kill_owned(process: subprocess.Popen, descendants: list[ProcessIdentity]) -> None:
    """SIGKILL the owned driver group and require namespaced descendants to die with their parent."""
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=5)
    deadline = time.monotonic() + 3
    while _living(descendants) and time.monotonic() < deadline:
        time.sleep(0.02)
    remaining = _living(descendants)
    try:
        assert not remaining, f'bubblewrap descendants survived parent SIGKILL: {remaining}'
    finally:
        for pid in _living(descendants):
            os.kill(pid, signal.SIGKILL)


def _crash(root: Path, boundary: str) -> tuple[Path, CrashNotice]:
    """Pause a real subprocess at one durable boundary, kill it and retain exact evidence."""
    driver = Path(__file__).parent / 'fixtures/artifact-crash-driver.py'
    environment = os.environ.copy()
    environment['PRSIM_CRASH_NATIVE'] = 'hold-native-process-for-crash-test'
    paused = root / 'paused.json'
    # SIGKILL skips the driver's cleanup, so the parent owns its temporary files.
    with TemporaryDirectory(dir=root) as temporary, (root / 'driver.log').open('wb') as log:
        environment['TMPDIR'] = temporary
        process = subprocess.Popen(
            [sys.executable, str(driver), str(root), boundary],
            cwd=Path(__file__).parents[1],
            env=environment,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        notice = None
        try:
            # Includes cold Python discovery, venv bootstrap and real sandbox mounts.
            # This watchdog bounds reaching the boundary, not the recovery assertions.
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline and not paused.is_file() and process.poll() is None:
                time.sleep(0.02)
            assert paused.is_file(), (root / 'driver.log').read_text(encoding='utf-8')
            notice = CrashNotice.model_validate(read_json(paused))
            assert notice.boundary == boundary and notice.pid == process.pid
            (projection,) = Path(temporary).glob('benchmark-python-bin-*')
            assert (projection / 'bin-1').is_dir()
        finally:
            _kill_owned(process, [] if notice is None else notice.descendants)
        assert process.returncode == -signal.SIGKILL
    assert not projection.exists()
    assert notice is not None
    return Path(notice.run_directory), notice


@pytest.mark.parametrize('basket_version', [1, 2, 3])
@pytest.mark.parametrize('boundary', ['reserved', 'native', 'seal', 'outcome', 'state'])
def test_sigkill_recovers_only_state_owned_native_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, basket_version: int
) -> None:
    """Real process crashes never replay a complete seal/outcome or double-account saved usage."""
    if boundary == 'native':
        require_proc_children()
    inputs = _inputs(tmp_path, basket_version)
    config = inputs.config
    if boundary == 'native':
        path = tmp_path / 'config.yaml'
        data = yaml.safe_load(path.read_text())
        data['agent']['credentials'] = {'OFFLINE_HOLD': 'PRSIM_CRASH_NATIVE'}
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding='utf-8')
        config = load_config(path)
        monkeypatch.setenv('PRSIM_CRASH_NATIVE', 'continue-native-process-after-crash-test')
    directory, notice = _crash(tmp_path, boundary)
    if boundary == 'native':
        assert notice.descendants, 'live-native boundary must observe the actual sandbox child'
    first = next(directory.glob('tasks/*/attempts/001'))
    start = (first / 'start.json').read_bytes()
    initial = Start.model_validate(read_json(first / 'start.json')).attempt
    original_seal = (first / 'seal.json').read_bytes() if (first / 'seal.json').exists() else None
    original_outcome = (first / 'outcome.json').read_bytes() if (first / 'outcome.json').exists() else None
    selected = State.model_validate(read_json(directory / '_meta/state.json')).tasks[0]
    assert initial is not None and selected.attempt is not None
    assert selected.attempt.id == initial.id and selected.next_sequence == 2
    if boundary == 'state':
        assert selected.processing_status == 'completed'
        assert selected.progress.phase == 'completed'
        assert Report.model_validate(read_json(directory / 'report.json')).tasks[0].processing_status != 'completed'
    if boundary in ('reserved', 'native'):
        assert original_seal is None and original_outcome is None
        snapshot = RunStore.open(directory).snapshot().tasks[0]
        assert snapshot.scoring.status == 'pending' and snapshot.telemetry.tokens.total is None
        monkeypatch.setattr(coordinator, 'provision_opencode', lambda *_args, **_kwargs: inputs.runtime)
    else:
        assert original_seal is not None
        assert selected.outcome is not None if boundary == 'state' else selected.outcome is None

        def forbidden(*_args: object, **_kwargs: object) -> NoReturn:
            """Reject native replay when complete sealed evidence permits host recovery."""
            raise AssertionError('sealed crash recovery must not provision native runtime')

        monkeypatch.setattr(coordinator, 'provision_opencode', forbidden)
    assert run(config, inputs.dataset, resume=directory, progress='off')[0] == 0
    report = RunStore.open(directory).snapshot()
    row = report.tasks[0]
    expected_sequence = 2 if boundary in ('reserved', 'native') else 1
    assert row.final_attempt is not None
    assert row.final_attempt.sequence == expected_sequence
    assert len(list(directory.glob('tasks/*/attempts/*/start.json'))) == expected_sequence
    assert (first / 'start.json').read_bytes() == start
    if original_seal is not None:
        assert (first / 'seal.json').read_bytes() == original_seal
        native = Seal.model_validate(json.loads(original_seal))
        assert row.final_attempt == native.task.final_attempt
    else:
        assert initial is not None and row.final_attempt is not None
        assert row.final_attempt.id != initial.id
        assert (
            State.model_validate(read_json(directory / '_meta/state.json')).tasks[0].history[0].attempt.id == initial.id
        )
    if original_outcome is not None:
        assert (first / 'outcome.json').read_bytes() == original_outcome
    elif original_seal is not None:
        assert not (first / 'outcome.json').exists(), 'host recovery must not invent a native outcome'
    assert row.telemetry.tokens.total == 16
    native_cost = report.costs.all_attempts.native_reported
    assert native_cost.known_subtotal == '0.5' and native_cost.coverage.known_requests == 1
    assert len(list(directory.glob('tasks/*/attempts/*/telemetry/usage.json'))) == 1
    if boundary in ('reserved', 'native'):
        assert native_cost.amount is None and native_cost.coverage.total_attempts == 2
        assert State.model_validate(read_json(directory / '_meta/state.json')).tasks[0].history[0].seal is None
    else:
        assert native_cost.amount == '0.5' and native_cost.coverage.total_attempts == 1

    if boundary == 'native' and basket_version == 3:
        _verify_old_history_repair(directory, inputs, row, config, monkeypatch)

    archive = create_archive(directory, tmp_path / 'recovered.tar.gz')
    verify_archive(archive.path)
    _export(directory, archive.path)


def _verify_old_history_repair(
    directory: Path, inputs: Workflow, row: ReportTask, config: RunConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repair pre-marker history while preserving the selected attempt and scores."""
    # Emulate a completed pre-fix run: history has no recovery marker yet.
    saved = read_json(directory / '_meta/state.json')
    tasks = saved['tasks']
    assert isinstance(tasks, list) and isinstance(tasks[0], dict)
    history = tasks[0]['history']
    assert isinstance(history, list) and isinstance(history[0], dict)
    marker = history[0].pop('interruption')
    assert isinstance(marker, dict) and isinstance(marker['path'], str)
    marker_path = marker['path']
    tasks[0].pop('interruption', None)
    saved['schema_version'] = 2
    (directory / marker_path).unlink()
    write_json(directory / '_meta/state.json', saved)
    RunStore.open(directory).rebuild()

    def forbidden_repair(*_args: object, **_kwargs: object) -> NoReturn:
        """Completed selected work must not call a model to repair old history."""
        raise AssertionError('history repair must not provision a runtime')

    monkeypatch.setattr(coordinator, 'provision_opencode', forbidden_repair)
    assert run(config, inputs.dataset, resume=directory, progress='off')[0] == 0
    repaired = RunStore.open(directory)
    assert repaired.state.tasks[0].attempt == row.final_attempt
    assert repaired.state.tasks[0].history[0].interruption is not None
    assert len(list(directory.glob('tasks/*/attempts/*/start.json'))) == 2
    assert repaired.snapshot().tasks[0].scoring == row.scoring
    assert rescore(directory, level='ERROR') == 0
    # Unknown historic usage remains a repricing gap, with a valid selected operation.
    assert reprice(directory, inputs.pricing, level='ERROR') == 1
