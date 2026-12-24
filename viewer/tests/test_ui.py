"""Rendered browser behavior against a live local server and in-memory S3."""

import socket
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import httpx
import pytest
import uvicorn
from helpers import FileCallback, archive_fixture, inference
from playwright.sync_api import Page, Route, expect, sync_playwright
from starlette.applications import Starlette
from test_task_sort import prepare_tasks
from viewer.config import Config, Limits
from viewer.persistence.storage import MemoryStore
from viewer.util import digest, json_bytes
from viewer.validation.archive import validate_archive
from viewer.web.api import create_app

type BrowserPage = tuple[Page, str, Starlette, list[str]]


def _publication_variant(name: str, basket: str, score: float, status: str) -> FileCallback:
    """Build one named model, basket and execution variant for browser fixtures."""

    def change(report: dict, source: dict, files: dict[str, bytes]) -> None:
        """Bind the selected model, basket, score and execution status to the archive."""
        report['agent']['name'] = name
        model = 'openai/' + ('Beta' if name == 'Agent B' else 'Alpha')
        effort = 'low' if name == 'Agent C' else 'high'
        report['inference'] = inference(model, effort)
        identity = {
            'identity_version': 1,
            'native_config': {
                'model': model,
                'provider': {'openai': {'models': {model.split('/', 1)[1]: {'options': {'reasoningEffort': effort}}}}},
            },
        }
        files['config_identity.json'] = json_bytes(identity)
        report['config']['identity_sha256'] = digest(json_bytes(identity))
        report['run']['tags'] = [
            *['setup: long environment setting ' + str(i) for i in range(8)],
            'sys:pinned',
        ]
        source['meta']['name'] = basket
        source['tasks'][0]['task'] = {
            'task': '<script>window.__viewerInjected = true</script>',
            'subtasks': [],
        }
        source['tasks'][0]['agent_task'] = 'Task: <script>window.__viewerInjected = true</script>'
        report['tasks'][0]['agent_task'] = source['tasks'][0]['agent_task']
        files['basket.json'] = json_bytes(source)
        report['basket']['sha256'] = digest(files['basket.json'])
        row = report['tasks'][0]
        row['scoring'].update(Mf_mlp=score, LCf_mlp=score)
        row['scoring']['files'][0]['mlp'] = score
        row['telemetry']['cost']['amount'] = score
        row['execution']['status'] = status
        report['summary']['error_tasks'] = 1 if status == 'error' else 0

    return change


@pytest.fixture
def browser_page(tmp_path: Path) -> Iterator[tuple[Page, str, Starlette, list[str]]]:
    """Yield a Chromium page against a local viewer populated with three runs."""
    token = tmp_path / 'admin'
    token.write_text('A' * 32)
    token.chmod(0o400)
    config = Config(runtime=tmp_path / 'runtime', admin_token_file=token, storage='mock')
    app = create_app(config, MemoryStore())
    app.state.service.db.create_user('operator', 'secret', role='admin')
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    origin = 'http://127.0.0.1:' + str(port)
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, access_log=False, log_level='error'))
    thread = threading.Thread(target=server.run)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    try:
        with httpx.Client(base_url=origin) as client:
            assert (
                client.post(
                    '/api/v1/admin/users',
                    json={'login': 'alice', 'password': 'secret'},
                    headers={'Authorization': 'Bearer ' + 'A' * 32},
                ).status_code
                == 201
            )
            for name, basket, score, status in [
                ('Agent A', 'Basket A', 0.8, 'completed'),
                ('Agent B', 'Basket B', 0.5, 'completed'),
                ('Agent C', 'Basket A', 0.2, 'error'),
            ]:

                change = _publication_variant(name, basket, score, status)

                path = tmp_path / (name + '.tar.gz')
                report, manifest = archive_fixture(path, run_id=str(uuid.uuid4()), configure=change)
                grant = client.post('/api/v1/auth/publish-token', json={'login': 'alice', 'password': 'secret'}).json()
                data = path.read_bytes()
                headers = {
                    'Authorization': 'Bearer ' + grant['token'],
                    'Content-Type': 'application/gzip',
                    'Idempotency-Key': str(uuid.uuid4()),
                    'X-Archive-SHA256': digest(data),
                    'X-Report-SHA256': manifest['report_sha256'],
                }
                result = client.put('/api/v1/runs/' + report['run']['id'], content=data, headers=headers)
                assert result.status_code == 201, result.text
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(viewport={'width': 1600, 'height': 1100})
            context.route(
                '**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort()
            )
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            yield page, origin, app, errors
            context.close()
            browser.close()
            assert errors == []
    finally:
        server.should_exit = True
        thread.join(timeout=20)
        assert not thread.is_alive()


def test_catalogue_filters_pinned_expansion_and_task_statuses(
    browser_page: tuple[Page, str, Starlette, list[str]],
) -> None:
    """Verify catalogue filters pinned expansion and task statuses."""
    page, origin, app, errors = browser_page
    page.goto(origin)
    page.wait_for_selector('tr.run-row')
    assert page.locator('.basket').count() == 2
    assert page.locator('tr.run-row').count() == 3
    assert page.locator('#filter-effort').count() == 0
    assert page.locator('table').first.locator('th').all_text_contents() == [
        '№',
        '★',
        'Run',
        'Model',
        'Setup',
        'Date',
        'Score',
        'F1 files',
        'Tasks',
        'Median time',
        'Tokens',
        'Cost',
        'η',
    ]
    row = page.locator('tr.run-row').filter(has=page.get_by_role('link', name='Agent A', exact=True))
    assert row.locator('td').nth(3).inner_text() == 'openai/Alpha [high]'
    assert row.locator('td[data-label="Cost"]').inner_text() == '$0.80'
    initial_box = row.bounding_box()
    assert initial_box is not None
    before = initial_box['height']
    row.get_by_role('button', name='Expand setup tags for Agent A').click()
    page.wait_for_function(
        '() => document.querySelector(\'button[aria-label="Collapse setup tags for Agent A"]\') !== null'
    )
    expanded_box = row.bounding_box()
    assert expanded_box is not None and expanded_box['height'] > before
    assert page.url == origin + '/'
    assert row.get_by_role('button', name='Pin Agent A', exact=True).is_disabled()
    page.get_by_role('button', name='Log in', exact=True).click()
    page.locator('#account-login').fill('operator')
    page.locator('#account-password').fill('secret')
    page.locator('#account-submit').click()
    page.get_by_role('link', name='Users', exact=True).wait_for()
    row.get_by_role('button', name='Pin Agent A', exact=True).click()
    page.get_by_role('button', name='Unpin Agent A', exact=True).wait_for()
    page.get_by_role('button', name='Show Pinned Only').click()
    page.wait_for_function('() => document.querySelectorAll(\'tr.run-row\').length === 1')
    assert page.get_by_role('link', name='Agent A', exact=True).count() == 1
    page.get_by_role('button', name='Show Pinned Only').click()
    page.wait_for_function('() => document.querySelectorAll(\'tr.run-row\').length === 3')
    page.get_by_role('button', name='Choose Model', exact=True).click()
    page.get_by_role('checkbox', name='openai/Beta [high]', exact=True).check()
    page.keyboard.press('Escape')
    page.wait_for_function('() => document.querySelectorAll(\'tr.run-row\').length === 1')
    assert page.get_by_role('link', name='Agent B', exact=True).count() == 1
    page.get_by_role('button', name='Reset', exact=True).click()
    page.wait_for_function('() => document.querySelectorAll(\'tr.run-row\').length === 3')
    agent_c_row = page.locator('tr.run-row').filter(has=page.get_by_role('link', name='Agent C', exact=True))
    assert agent_c_row.locator('td').nth(6).inner_text() == '—'
    assert agent_c_row.locator('td[data-label="Cost"]').inner_text() == '—\nUnavailable'
    page.locator('#statuses input[value=fail]').check()
    page.wait_for_function(
        (
            '() => ([...document.querySelectorAll(\'tr.run-row\')].find(r=>r.text'
            'Content.includes(\'Agent C\'))?.children[6].textContent ?? \'\u2014\') !== \'\u2014\''
        )
    )
    assert float(agent_c_row.locator('td').nth(6).inner_text()) == 0.2
    page.screenshot(path='/tmp/prsim-viewer-catalogue.png', full_page=True)


def test_leaderboard_link_restores_filters_and_metrics_in_another_tab(browser_page: BrowserPage) -> None:
    """A shared comparison overrides tab preferences and keeps distinct efforts and basket identity."""
    page, origin, _, _ = browser_page
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=origin)
    page.context.new_cdp_session(page).send('Emulation.setTimezoneOverride', {'timezoneId': 'UTC'})
    page.goto(origin + '/?unrelated=private')
    expect(page.locator('tr.run-row')).to_have_count(3)
    history_length = page.evaluate('history.length')
    page.get_by_role('button', name='Choose Model').click()
    for model in ['openai/Alpha [high]', 'openai/Alpha [low]']:
        page.get_by_role('checkbox', name=model, exact=True).check()
    page.keyboard.press('Escape')
    page.get_by_role('button', name='Choose Baskets').click()
    page.get_by_role('checkbox', name='Basket A [').check()
    page.keyboard.press('Escape')
    basket = page.locator('#filter-basket').input_value()
    page.locator('#statuses input[value=fail]').check()
    page.locator('#pr').select_option('FCpr')
    page.locator('#file').select_option('Mf')
    page.locator('#sort').select_option('eta')
    page.locator('#direction').select_option('asc')
    page.locator('#search-toggle').click()
    page.locator('#search').fill('Agent')
    page.locator('#date-from').fill('2020-11-01T06:30')
    expect(page.locator('tr.run-row')).to_have_count(2)
    page.wait_for_url(lambda url: 'from=' in url)
    address = page.url
    assert page.evaluate('history.length') == history_length
    query = parse_qs(urlsplit(address).query)
    assert query.pop('unrelated') == ['private']
    assert query['basket'] == [basket]
    page.get_by_role('button', name='Copy link', exact=True).click()
    expect(page.locator('#copy-link')).to_have_text('Copied')
    link = page.evaluate('navigator.clipboard.readText()')
    assert link.startswith(origin + '/?') and parse_qs(urlsplit(link).query) == query

    other = page.context.new_page()
    # 06:30 UTC is the second occurrence of 01:30 in New York on this date.
    page.context.new_cdp_session(other).send('Emulation.setTimezoneOverride', {'timezoneId': 'America/New_York'})
    other.add_init_script('''if (location.pathname === '/') {
        sessionStorage.setItem('prsim-selection', JSON.stringify({pr: 'Mpr', file: 'LCf', statuses: ['OK']}));
    }''')
    with other.expect_request('**/baskets/*/runs?*') as runs:
        other.goto(address)
    params = parse_qs(urlsplit(runs.value.url).query)
    assert params['sort'] == ['eta'] and params['direction'] == ['asc']
    assert params['basket'] == [basket]
    assert params['model'] == ['openai/Alpha [high]', 'openai/Alpha [low]']
    assert params['from'] == ['2020-11-01T06:30:00.000Z']
    expect(other.locator('tr.run-row')).to_have_count(2)
    expect(other.locator('#filter-warning')).to_be_hidden()
    expect(other.locator('#filter-model')).to_have_values(['openai/Alpha [high]', 'openai/Alpha [low]'])
    expect(other.locator('#filter-basket')).to_have_values([basket])
    expect(other.locator('#sort')).to_have_value('eta')
    expect(other.locator('#direction')).to_have_value('asc')
    expect(other.locator('#search')).to_be_visible()
    expect(other.locator('#search')).to_have_value('Agent')
    expect(other.locator('#date-from')).to_have_value('2020-11-01T01:30')
    row = other.locator('tr.run-row').filter(has_text='Agent C')
    expect(row.locator('td[data-label="Score"]')).to_have_text('0.200')
    link_to_run = row.get_by_role('link', name='Agent C', exact=True)
    link_to_run.click()
    expect(other.locator('.task')).to_have_count(1)
    expect(other.locator('#pr')).to_have_value('FCpr')
    expect(other.locator('#file')).to_have_value('Mf')
    expect(other.locator('#statuses input[value=fail]')).to_be_checked()
    expect(other.locator('#copy-link')).to_be_hidden()


def test_leaderboard_link_empty_statuses_and_reset(browser_page: BrowserPage) -> None:
    """Empty statuses are intentional. Stale choices and invalid sort keys cannot break the catalogue."""
    page, origin, _, _ = browser_page
    page.goto(origin + '/?statuses=&pinned=1&sort=unknown&from=invalid')
    expect(page.locator('#counts')).to_have_text('0 shown / 3 runs')
    expect(page.locator('#statuses input:checked')).to_have_count(0)
    expect(page.locator('#pinned-only')).to_have_attribute('aria-pressed', 'true')
    expect(page.locator('#sort')).to_have_value('score')
    expect(page.locator('#date-from')).to_have_value('')
    page.locator('#reset').click()
    expect(page.locator('tr.run-row')).to_have_count(3)
    assert page.url == origin + '/'
    page.reload()
    expect(page.locator('tr.run-row')).to_have_count(3)
    expect(page.locator('#statuses input:checked')).to_have_count(3)

    page.goto(origin + '/?basket=gone')
    expect(page.locator('tr.run-row')).to_have_count(3)
    expect(page.locator('#filter-basket')).to_have_values([])
    expect(page.locator('#filter-warning')).to_be_visible()
    page.wait_for_url(lambda url: 'basket=' not in url)
    page.locator('#reset').click()
    expect(page.locator('#filter-warning')).to_be_hidden()


def test_run_expands_without_url_change_and_escapes_html(
    browser_page: tuple[Page, str, Starlette, list[str]], tmp_path: Path
) -> None:
    """Verify run expands without url change and escapes html."""
    page, origin, app, errors = browser_page
    page.goto(origin)
    page.wait_for_selector('tr.run-row')
    properties = [
        'fontFamily',
        'fontSize',
        'lineHeight',
        'backgroundColor',
        'color',
        'borderWidth',
        'borderRadius',
        'padding',
    ]
    style = '(e,properties)=>Object.fromEntries(properties.map(p=>[p,getComputedStyle(e)[p]]))'
    page.locator('#file').select_option('Mf')
    page.wait_for_function('() => document.getElementById(\'activity\').textContent === \'\'')
    page.get_by_role('link', name='Agent A', exact=True).click()
    page.wait_for_selector('.task>summary')
    url = page.url
    assert '/run?run_id=' in url
    assert page.locator('#file').input_value() == 'Mf'
    page.locator('.task-toggle').click()
    page.wait_for_selector('.condition')
    assert '<script>' in page.locator('.condition').inner_text()
    assert page.evaluate('window.__viewerInjected') is None
    page.locator('button.file').click()
    page.wait_for_selector('.diff-grid')
    assert page.locator('.diff-panel h4').all_text_contents() == ['Human (+1 −0)', 'Agent (+1 −0)']
    assert 'print(' in page.locator('.diff-panel pre').first.inner_text()
    assert page.url == url
    page.get_by_role('button', name='Close diff', exact=True).click()
    page.get_by_text('Run Metric Settings', exact=True).click()
    page.locator('#file').select_option('Mf')
    page.wait_for_function('() => document.getElementById(\'activity\').textContent === \'\'')
    assert page.url == url
    assert page.locator('.task').count() == 1
    archive = page.get_by_role('link', name='Download Run Archive', exact=True)
    assert archive.count() == 0
    page.get_by_role('button', name='Log in', exact=True).click()
    page.locator('#account-login').fill('operator')
    page.locator('#account-password').fill('secret')
    page.locator('#account-submit').click()
    expect(archive).to_be_visible()
    page.mouse.move(0, 0)
    assert archive.evaluate(style, properties) == page.locator('button.config-button').evaluate(style, properties)
    rid = next(rid for rid, meta in app.state.service.metadata.items() if meta['display_name'] == 'Agent A')
    assert archive.get_attribute('download') == rid + '.tar.gz'
    with page.expect_download() as downloaded:
        archive.click()
    downloaded.value.save_as(tmp_path / 'downloaded.tar.gz')
    assert (
        digest((tmp_path / 'downloaded.tar.gz').read_bytes()) == app.state.service.runs[rid]['marker']['archive_sha256']
    )
    assert page.url == url
    page.get_by_role('button', name='Log out', exact=True).click()
    expect(archive).to_have_count(0)
    page.screenshot(path='/tmp/prsim-viewer-run.png', full_page=True)


def test_late_task_error_and_diff_response_do_not_replace_current_view(
    browser_page: tuple[Page, str, Starlette, list[str]], tmp_path: Path
) -> None:
    """Verify late task error and diff response do not replace current view."""
    page, origin, app, errors = browser_page
    svc = app.state.service
    path = tmp_path / 'late-sorting.tar.gz'
    report, _ = archive_fixture(path, prepare=prepare_tasks(6))
    svc.publish(validate_archive(path, tmp_path / 'late-sorting', svc.config.limits), 'alice', 'late-sorting')
    page.goto(origin + '/run?run_id=' + report['run']['id'])
    page.wait_for_selector('.task')
    first = page.locator('.task').first
    id = first.get_attribute('data-task-id')
    assert id is not None
    pattern = '**/tasks/' + quote(id, safe='') + '?*'
    pending = []

    def intercept(route: Route) -> None:
        """Hold the first matching request and allow subsequent requests to proceed."""
        if not pending:
            pending.append(route)
        else:
            route.continue_()

    page.route(pattern, intercept)
    with page.expect_request(pattern):
        first.locator('.task-toggle').click()
    page.locator('#task-direction').select_option('asc')
    page.wait_for_function('() => document.querySelector("#activity").textContent === ""')
    page.locator('.task[data-task-id="' + id + '"] .condition').wait_for()
    pending[0].fulfill(
        status=409,
        content_type='application/json',
        body='{"error":{"code":"run_changed","message":"OLD_RESPONSE_ERROR"}}',
    )
    assert page.locator('#error').is_hidden()
    diff = []
    pattern = '**/tasks/' + quote(id, safe='') + '/files/*?*'
    page.route(pattern, lambda route: diff.append(route))
    task = page.locator('.task[data-task-id="' + id + '"]')
    with page.expect_request(pattern):
        task.locator('button.file').click()
    page.locator('#task-sort').select_option('total_tokens')
    page.wait_for_function('() => document.querySelector("#activity").textContent === ""')
    diff[0].fulfill(
        status=409, content_type='application/json', body='{"error":{"code":"run_changed","message":"OLD_DIFF_ERROR"}}'
    )
    assert not page.locator('#diff-dialog').evaluate('(d)=>d.open')
    expect(page.locator('.task[data-task-id="' + id + '"] button.file')).to_be_focused()


def test_task_link_disallows_script_scheme(browser_page: tuple[Page, str, Starlette, list[str]]) -> None:
    """Verify task link disallows script scheme."""
    page, origin, app, errors = browser_page
    rid = next(rid for rid, meta in app.state.service.metadata.items() if meta['display_name'] == 'Agent A')

    def response(route: Route) -> None:
        """Inject a script-scheme pull-request URL into the task response."""
        source = route.fetch()
        data = source.json()
        data['items'][0]['url'] = 'javascript:window.__badLink=true'
        route.fulfill(response=source, json=data)

    page.route('**/api/v1/runs/' + rid + '/tasks?*', response)
    page.goto(origin + '/run?run_id=' + rid)
    page.wait_for_selector('.task')
    assert page.locator('.task summary a.title').count() == 0
    page.locator('.task-toggle').click()
    page.wait_for_selector('.condition')
    assert page.locator('.task-source-link').count() == 0
    assert page.evaluate('window.__badLink') is None


def test_guest_login_users_and_password_change(browser_page: tuple[Page, str, Starlette, list[str]]) -> None:
    """Verify guest login users and password change."""
    page, origin, app, errors = browser_page
    page.goto(origin)
    page.wait_for_selector('tr.run-row')
    assert page.locator('#account-dialog').evaluate('(d) => d.open') is False
    assert page.get_by_role('link', name='Users', exact=True).count() == 0
    page.get_by_role('button', name='Log in', exact=True).click()
    page.locator('#account-login').fill('operator')
    page.locator('#account-password').fill('secret')
    page.locator('#account-submit').click()
    page.get_by_role('link', name='Users', exact=True).click()
    page.wait_for_selector('tr[data-login=alice]')
    page.get_by_role('textbox', name='New user login', exact=True).fill('new-user')
    page.get_by_role('textbox', name='New user password', exact=True).fill('new-secret')
    page.get_by_role('button', name='Create user', exact=True).click()
    row = page.locator('tr[data-login=new-user]')
    row.wait_for()
    assert row.locator('td').nth(1).inner_text() == 'user'
    row.get_by_role('button', name='Disable', exact=True).click()
    row.get_by_role('button', name='Enable', exact=True).wait_for()
    page.get_by_role('button', name='Change password', exact=True).click()
    page.locator('#account-password').fill('secret')
    page.locator('#account-new-password').fill('new-secret')
    page.locator('#account-confirm-password').fill('new-secret')
    page.locator('#account-submit').click()
    page.locator('#account').get_by_role('button', name='Log in', exact=True).wait_for()
    assert app.state.service.db.authenticate('operator', 'new-secret')['role'] == 'admin'


def test_admin_rows_have_no_access_or_reset_controls(browser_page: tuple[Page, str, Starlette, list[str]]) -> None:
    """Verify admin rows have no access or reset controls."""
    page, origin, app, errors = browser_page
    app.state.service.db.create_user('second', 'secret', role='admin')
    page.goto(origin + '/admin/users')
    page.get_by_role('button', name='Log in', exact=True).click()
    page.locator('#account-login').fill('operator')
    page.locator('#account-password').fill('secret')
    page.locator('#account-submit').click()
    page.wait_for_selector('tr[data-login=second]')
    for name in ('operator', 'second'):
        row = page.locator('tr[data-login="' + name + '"]')
        assert row.locator('button,input').count() == 0
    assert page.locator('tr[data-login=alice]').get_by_role('button', name='Disable', exact=True).is_visible()
    assert page.locator('tr[data-login=alice]').get_by_role('button', name='Reset password', exact=True).is_visible()
    page.get_by_role('button', name='Change password', exact=True).click()
    expect(page.locator('#account-confirm-password')).to_be_visible()


def test_pending_user_list_discards_response_after_admin_session_loss(
    browser_page: tuple[Page, str, Starlette, list[str]],
) -> None:
    """Verify pending user list discards response after admin session loss."""
    page, origin, app, errors = browser_page
    page.goto(origin + '/admin/users')
    page.get_by_role('button', name='Log in', exact=True).click()
    page.locator('#account-login').fill('operator')
    page.locator('#account-password').fill('secret')
    page.locator('#account-submit').click()
    page.wait_for_selector('tr[data-login=operator]')
    page.evaluate('''async () => {
      const original = window.fetch; let release;
      window.fetch = (...args) => String(args[0]).includes('/admin/users?') ? new Promise(resolve => {
        release = () => resolve(new Response(JSON.stringify(
          {items:[{login:'operator',role:'admin',enabled:true}],total:1})));
      }) : original(...args);
      try {
        const pending = window.viewerRenderUsers();
        window.viewerAccount.actor = null; release(); await pending;
      } finally {window.fetch = original;}
    }''')
    expect(page.locator('#content')).to_have_text('Administrator access required.')
    assert page.locator('#content').locator('button,input').count() == 0


def test_password_confirmation_requires_matching_typed_value(
    browser_page: tuple[Page, str, Starlette, list[str]],
) -> None:
    """Verify password confirmation requires matching typed value."""
    page, origin, app, errors = browser_page
    page.goto(origin)
    page.get_by_role('button', name='Log in', exact=True).click()
    page.locator('#account-login').fill('operator')
    page.locator('#account-password').fill('secret')
    page.locator('#account-submit').click()
    page.get_by_role('button', name='Change password', exact=True).click()
    confirm = page.locator('#account-confirm-password')
    assert confirm.count() == 1
    assert confirm.is_visible() and confirm.evaluate('(input)=>input.required')
    assert (
        confirm.evaluate(
            (
                'input=>input.dispatchEvent(new ClipboardEvent("paste",{bubbles:tr'
                'ue,cancelable:true,clipboardData:new DataTransfer()}))'
            )
        )
        is False
    )
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
    page.evaluate('navigator.clipboard.writeText("clipboard-probe")')
    confirm.press('Control+v')
    assert confirm.input_value() == ''
    changes = []
    page.on(
        'request',
        lambda request: (
            changes.append(request) if request.method == 'PUT' and request.url.endswith('/auth/password') else None
        ),
    )
    page.locator('#account-password').fill('secret')
    page.locator('#account-new-password').fill('changed')
    confirm.press_sequentially('different')
    page.locator('#account-submit').click()
    expect(page.locator('#account-error')).to_have_text('New passwords do not match.')
    assert not changes and app.state.service.db.authenticate('operator', 'secret')['role'] == 'admin'
    confirm.fill('')
    confirm.press_sequentially('changed')
    page.locator('#account-submit').click()
    page.locator('#account').get_by_role('button', name='Log in', exact=True).wait_for()
    assert len(changes) == 1 and app.state.service.db.authenticate('operator', 'changed')['role'] == 'admin'
    assert confirm.input_value() == '' and page.locator('#account-new-password').input_value() == ''
    page.get_by_role('button', name='Log in', exact=True).click()
    assert confirm.is_hidden() and not confirm.evaluate('(input)=>input.required')
    expect(page.locator('#account-login-hint')).to_be_visible()


def test_pagination_keeps_baskets_and_unknown_inference(
    browser_page: tuple[Page, str, Starlette, list[str]], tmp_path: Path
) -> None:
    """Verify pagination keeps baskets and unknown inference."""
    page, origin, app, errors = browser_page
    svc = app.state.service
    i = 0

    def change(report: dict, source: dict, files: dict[str, bytes]) -> None:
        """Create another named run in the shared basket for pagination checks."""
        report['agent']['name'] = 'Bulk ' + str(i)
        source['meta']['name'] = 'Basket A'
        source['tasks'][0]['task'] = {
            'task': '<script>window.__viewerInjected = true</script>',
            'subtasks': [],
        }
        source['tasks'][0]['agent_task'] = 'Task: <script>window.__viewerInjected = true</script>'
        report['tasks'][0]['agent_task'] = source['tasks'][0]['agent_task']
        files['basket.json'] = json_bytes(source)
        report['basket']['sha256'] = digest(files['basket.json'])
        report['tasks'][0]['scoring'].update(Mf_mlp=0.3, LCf_mlp=0.3)
        report['tasks'][0]['scoring']['files'][0]['mlp'] = 0.3

    for i in range(23):
        path = tmp_path / ('bulk-' + str(i) + '.tar.gz')
        report, _ = archive_fixture(path, run_id=str(uuid.uuid4()), configure=change)
        imported = validate_archive(path, tmp_path / ('bulk-data-' + str(i)), Limits())
        svc.publish(imported, 'alice', 'bulk-' + str(i))
    page.goto(origin)
    page.wait_for_selector('tr.run-row')
    basket = page.locator('.basket').filter(has_text='Basket A')
    assert basket.locator('tr.run-row').count() == 25
    assert basket.locator('.pagination').count() == 0
    assert page.locator('.basket').filter(has_text='Basket B').locator('.pagination').count() == 0
    report, _ = archive_fixture(tmp_path / 'extra.tar.gz', run_id=str(uuid.uuid4()), configure=change)
    svc.publish(validate_archive(tmp_path / 'extra.tar.gz', tmp_path / 'extra-data', Limits()), 'alice', 'extra')
    extra = report['run']['id']
    page.goto(origin)
    page.wait_for_selector('.basket .pagination')
    basket = page.locator('.basket').filter(has_text='Basket A')
    bulk = basket.locator('tr.run-row').filter(has_text='Bulk').first
    assert bulk.locator('td').nth(3).inner_text() == 'unknown'
    assert bulk.locator('td').nth(4).inner_text() == '—'
    basket.get_by_role('button', name='Next', exact=True).click()
    page.wait_for_function(
        '() => document.querySelector(\'.basket .pagination\')?.textContent.includes(\'26\u201326\')'
    )
    assert basket.locator('tr.run-row').count() == 1
    assert page.locator('.basket').count() == 2
    assert basket.locator('td').first.inner_text() == '26'
    svc.delete(extra)
    page.evaluate('reload()')
    expect(basket.locator('.run-row')).to_have_count(25)
    assert basket.locator('.pagination').count() == 0


def test_catalogue_width_follows_widest_expanded_basket(browser_page: BrowserPage) -> None:
    """Give both tables the same bounded width and wrap setup before a run name."""
    page, origin, app, _ = browser_page
    service = app.state.service
    run_id = next(rid for rid in service.runs if service.run(rid)['display_name'] == 'Agent B')
    name = 'DeepSeek V4.1 Flash 0910 [high] - Baseline'
    service.patch_metadata(run_id, 'alice', {'display_name': name, 'tags': ['long-setup-tag-' * 5]})
    page.set_viewport_size({'width': 1920, 'height': 1080})
    page.goto(origin)
    link = page.get_by_role('link', name=name, exact=True)
    expect(link).to_be_visible()
    tables = page.locator('.basket table:visible')
    widths = tables.evaluate_all('tables => tables.map(table => table.offsetWidth)')
    assert len(widths) == 2 and widths[0] == widths[1] <= 1440
    line_count = '''element => {
        const range = document.createRange();
        range.selectNodeContents(element);
        return range.getClientRects().length;
    }'''
    assert link.evaluate(line_count) == 1
    assert page.locator('tr.run-row', has=link).locator('[data-label="Setup"] .tag').evaluate(line_count) > 1
    page.locator('.basket', has=link).get_by_role('button', name='Collapse basket').click()
    expect(tables).to_have_count(1)
    assert tables.evaluate('table => table.offsetWidth') < widths[0]


def test_catalogue_five_tag_preview_sixth_collapses_into_plus(
    browser_page: tuple[Page, str, Starlette, list[str]],
) -> None:
    """Verify catalogue five tag preview sixth collapses into plus."""
    page, origin, app, errors = browser_page
    svc = app.state.service
    rid = next(r for r in svc.runs if svc.run(r)['display_name'] == 'Agent A')
    for count in (5, 6):
        svc.patch_metadata(rid, 'alice', {'tags': ['setup-tag-' + str(i) for i in range(count)]})
        page.goto(origin)
        page.wait_for_selector('tr.run-row')
        row = page.locator('tr.run-row').filter(has=page.get_by_role('link', name='Agent A', exact=True))
        setup = row.locator('td').nth(4)
        assert setup.locator('.tag').count() == 5
        if count == 5:
            assert setup.locator('button').count() == 0
        else:
            expect(setup.get_by_role('button', name='Expand setup tags for Agent A')).to_have_text('+1')
            setup.get_by_role('button', name='Expand setup tags for Agent A').click()
            assert setup.locator('.tag').count() == 6
            setup.get_by_role('button', name='Collapse setup tags for Agent A').click()
            assert setup.locator('.tag').count() == 5


def test_settings_guest_message_layout_hide_and_cache_refresh(
    browser_page: tuple[Page, str, Starlette, list[str]],
) -> None:
    """Verify settings guest message layout hide and cache refresh."""
    page, origin, app, errors = browser_page
    page.goto(origin + '/settings')
    page.get_by_text('Administrator access required.', exact=True).wait_for()
    assert not page.locator('#account-dialog').evaluate('(d)=>d.open')
    page.get_by_role('button', name='Log in', exact=True).click()
    page.locator('#account-login').fill('operator')
    page.locator('#account-password').fill('secret')
    page.locator('#account-submit').click()
    page.get_by_role('checkbox', name='Hide Basket A', exact=True).wait_for()
    page.get_by_role('checkbox', name='Hide Basket A', exact=True).check()
    page.get_by_role('checkbox', name='Collapse Basket B', exact=True).check()
    page.get_by_role('button', name='Save basket layout', exact=True).click()
    expect(page.get_by_role('button', name='Save basket layout', exact=True)).to_be_enabled()
    page.get_by_role('button', name='Refresh caches', exact=True).click()
    expect(page.get_by_role('button', name='Refresh caches', exact=True)).to_be_enabled()
    page.goto(origin)
    page.wait_for_selector('.basket')
    assert page.locator('.basket').count() == 1
    basket = page.locator('.basket').filter(has_text='Basket B')
    assert basket.get_by_role('button', name='Expand basket', exact=True).is_visible()
    assert basket.locator('table').is_hidden()
    basket.get_by_role('button', name='Expand basket', exact=True).click()
    assert basket.locator('table').is_visible()


def test_hidden_basket_removes_facets_and_stale_selected_filter(
    browser_page: tuple[Page, str, Starlette, list[str]],
) -> None:
    """Verify hidden basket removes facets and stale selected filter."""
    page, origin, app, errors = browser_page
    svc = app.state.service
    page.goto(origin)
    page.wait_for_selector('tr.run-row')
    page.get_by_role('button', name='Choose Model', exact=True).click()
    page.get_by_role('checkbox', name='openai/Beta [high]', exact=True).check()
    page.keyboard.press('Escape')
    page.wait_for_function('() => document.querySelectorAll(\'tr.run-row\').length===1')
    rid = next(r for r in svc.runs if svc.run(r)['display_name'] == 'Agent B')
    basket_hash = svc.run(rid)['basket_hash']
    svc.set_settings(
        svc.settings()['revision'], svc.order, {k: {'hidden': k == basket_hash, 'collapsed': False} for k in svc.order}
    )
    page.locator('#direction').select_option('asc')
    expect(page.locator('#counts')).to_have_text('2 shown / 2 runs')
    expect(page.locator('tr.run-row')).to_have_count(2)
    assert page.locator('#filter-model option').all_text_contents() == [
        'openai/Alpha [high]',
        'openai/Alpha [low]',
    ]
    assert page.locator('#filter-basket option[value="' + basket_hash + '"]').count() == 0
    assert page.locator('#filter-model').evaluate('(s)=>s.selectedOptions.length') == 0
    page.goto(origin + '/run?run_id=' + rid)
    page.wait_for_selector('.task')
    svc.set_settings(
        svc.settings()['revision'], svc.order, {k: {'hidden': True, 'collapsed': False} for k in svc.order}
    )
    page.goto(origin)
    expect(page.locator('#counts')).to_have_text('0 shown / 0 runs')
    expect(page.get_by_text('No published runs.', exact=True)).to_be_visible()
    assert page.locator('.basket').count() == 0
    assert 'hidden from home' not in page.locator('#content').inner_text()


def test_guest_config_dialog_close_and_late_response(browser_page: tuple[Page, str, Starlette, list[str]]) -> None:
    """Verify guest config dialog close and late response."""
    page, origin, app, errors = browser_page
    page.goto(origin)
    page.wait_for_selector('tr.run-row')
    assert page.locator('button.config-button').count() == 0
    page.get_by_role('link', name='Agent A', exact=True).click()
    page.wait_for_selector('.task')
    page.get_by_role('button', name='opencode.json', exact=True).click()
    page.wait_for_selector('#config-content pre')
    assert 'model' in page.locator('#config-content pre').inner_text()
    assert 'native_config' not in page.locator('#config-content pre').inner_text()
    assert 'timeout_seconds' not in page.locator('#config-content pre').inner_text()
    page.get_by_role('button', name='Close config', exact=True).click()
    assert not page.locator('#config-dialog').evaluate('(d)=>d.open')
    rid = next(rid for rid, meta in app.state.service.metadata.items() if meta['display_name'] == 'Agent A')
    pattern = '**/api/v1/runs/' + rid + '/config?*'
    page.route(
        pattern,
        lambda route: route.fulfill(
            status=503, content_type='application/json', body='{"error":{"message":"Try later"}}'
        ),
    )
    page.reload()
    expect(page.locator('.config-availability')).to_have_text('Could not load configs')
    expect(page.locator('.config-button')).to_be_disabled()
    page.unroute(pattern)
    page.get_by_role('button', name='Retry', exact=True).click()
    expect(page.locator('.config-button')).to_be_enabled()
    page.locator('.config-button').click()
    expect(page.locator('#config-content pre')).to_be_visible()
    page.keyboard.press('Escape')
    pending = []
    page.route(pattern, lambda route: pending.append(route))
    page.reload()
    page.wait_for_selector('.task')
    page.wait_for_function('document.querySelector(\'.config-availability\').textContent === \'Loading configs…\'')
    row = app.state.service.run(rid)
    page.evaluate('row => { window.viewerOpenConfig(row, document.querySelector(\'.config-button\')); }', row)
    page.keyboard.press('Escape')
    assert pending
    pending[0].fulfill(status=200, content_type='application/json', body='{"supported":true,"config":{"model":"late"}}')
    expect(page.locator('.config-button')).to_be_enabled()
    assert not page.locator('#config-dialog').evaluate('(d)=>d.open')
    assert page.locator('#config-content pre').count() == 0


def test_task_sorting_pr_links_expansion_and_config_preservation(
    browser_page: tuple[Page, str, Starlette, list[str]], tmp_path: Path
) -> None:
    """Verify task sorting pr links expansion and config preservation."""
    page, origin, app, errors = browser_page
    svc = app.state.service
    path = tmp_path / 'sorting.tar.gz'
    report, _ = archive_fixture(path, prepare=prepare_tasks(6))
    svc.publish(validate_archive(path, tmp_path / 'sorting-data', svc.config.limits), 'alice', 'sorting')
    page.goto(origin + '/run?run_id=' + report['run']['id'])
    page.wait_for_selector('.task')

    def numbers() -> list[int]:
        """Read request numbers from the currently rendered task captions."""
        return page.locator('.task>summary .title').evaluate_all(
            '(titles)=>titles.map(t=>Number(t.textContent.match(/#(\\d+)/)[1]))'
        )

    assert numbers() == [6, 5, 4, 3, 2, 1]
    first = page.locator('.task').first
    first.locator('summary .title').click()
    page.wait_for_selector('.condition')
    assert first.evaluate('(d)=>d.open') is True
    link = first.get_by_role('link', name='Open Human PR', exact=True)
    assert link.get_attribute('target') == '_blank' and link.get_attribute('rel') == 'noopener noreferrer'
    with page.expect_popup() as popup:
        link.click()
    popup.value.close()
    assert first.evaluate('(d)=>d.open') is True
    id = first.get_attribute('data-task-id')
    assert id is not None
    url = page.url
    page.locator('#task-direction').select_option('asc')
    page.wait_for_function('() => document.querySelector("#activity").textContent === ""')
    assert numbers() == [1, 2, 3, 4, 5, 6]
    assert page.locator('.task[data-task-id="' + id + '"]').evaluate('(d)=>d.open')
    page.get_by_role('button', name='Original task order', exact=True).click()
    expect(page.locator('#task-direction')).to_be_disabled()
    assert page.locator('#task-direction').input_value() == 'asc'
    page.locator('button.config-button').click()
    page.wait_for_selector('#config-content pre')
    page.locator('#task-sort').select_option('time')
    page.wait_for_function('() => document.querySelector("#activity").textContent === ""')
    assert page.locator('#config-dialog').evaluate('(d)=>d.open')
    page.get_by_role('button', name='Close config', exact=True).click()
    expect(page.locator('button.config-button')).to_be_focused()
    page.reload()
    page.wait_for_selector('.task')
    assert page.locator('#task-sort').input_value() == 'time'
    assert page.url == url


def test_known_model_without_effort_has_no_brackets_or_effort_cell(
    browser_page: tuple[Page, str, Starlette, list[str]], tmp_path: Path
) -> None:
    """A model without a configured level occupies only the Model column."""
    page, origin, app, errors = browser_page

    def configure(report: dict, basket: dict, files: dict[str, bytes]) -> None:
        """Publish a known model without configured reasoning effort or setup tags."""
        report['agent']['name'] = 'No effort'
        report['run']['tags'] = []
        report['inference'] = inference('openai/no-effort', None)
        identity = {'identity_version': 1, 'native_config': {'model': 'openai/no-effort'}}
        files['config_identity.json'] = json_bytes(identity)
        report['config']['identity_sha256'] = digest(json_bytes(identity))

    path = tmp_path / 'no-effort.tar.gz'
    report, _ = archive_fixture(path, run_id=str(uuid.uuid4()), configure=configure)
    imported = validate_archive(path, tmp_path / 'no-effort', Limits())
    app.state.service.publish(imported, 'alice', 'no-effort')
    page.goto(origin)
    page.get_by_role('link', name='No effort', exact=True).wait_for()
    row = page.locator('tr.run-row').filter(has=page.get_by_role('link', name='No effort', exact=True))
    assert row.locator('td').nth(3).inner_text() == 'openai/no-effort'
    assert row.locator('td').count() == 13
    assert 'effort' not in app.state.service.run(report['run']['id'])['tag_groups']
    assert page.locator('#filter-effort').count() == 0
    assert errors == []


def test_gitlab_original_link_and_run_report_label(browser_page: tuple[Page, str, Starlette, list[str]]) -> None:
    """The request kind controls MR wording without making the task title navigate."""
    page, origin, app, errors = browser_page
    rid = next(rid for rid, meta in app.state.service.metadata.items() if meta['display_name'] == 'Agent A')

    def response(route: Route) -> None:
        """Present a GitLab request through the same typed task response fields."""
        source = route.fetch()
        data = source.json()
        data['items'][0]['kind'] = 'merge_request'
        data['items'][0]['url'] = 'https://gitlab.com/mailman/mailman/-/merge_requests/1'
        route.fulfill(response=source, json=data)

    page.route('**/api/v1/runs/' + rid + '/tasks?*', response)
    page.goto(origin + '/run?run_id=' + rid)
    expect(page.locator('#page-kind')).to_have_text('Run Report')
    first = page.locator('.task').first
    first.locator('summary .title').click()
    expect(first.get_by_role('link', name='Open Human MR', exact=True)).to_have_attribute(
        'href', 'https://gitlab.com/mailman/mailman/-/merge_requests/1'
    )
    assert page.url.startswith(origin + '/run?')
    assert not errors


def test_original_link_survives_task_api_failure(browser_page: tuple[Page, str, Starlette, list[str]]) -> None:
    """Moving navigation inside the card must not make it depend on lazy detail loading."""
    page, origin, app, errors = browser_page
    rid = next(rid for rid, meta in app.state.service.metadata.items() if meta['display_name'] == 'Agent A')
    page.goto(origin + '/run?run_id=' + rid)
    first = page.locator('.task').first
    first.wait_for()
    identifier = first.get_attribute('data-task-id')
    assert identifier is not None
    page.route(
        '**/tasks/' + quote(identifier, safe='') + '?*',
        lambda route: route.fulfill(
            status=503, content_type='application/json', body='{"error":{"message":"Fixture task unavailable"}}'
        ),
    )
    first.locator('summary .title').click()
    expect(first.locator('.task-body')).to_contain_text('Fixture task unavailable')
    expect(first.get_by_role('link', name='Open Human PR', exact=True)).to_be_visible()
    first.locator('summary .title').click()
    first.locator('summary .title').click()
    expect(first.locator('.task-body')).to_have_count(1)
    expect(first.get_by_role('link', name='Open Human PR', exact=True)).to_be_visible()
    assert not errors


def test_collapsed_baskets_wait_for_expansion(browser_page: BrowserPage) -> None:
    """Collapsed baskets render their headers without fetching run pages."""
    page, origin, app, _ = browser_page
    svc = app.state.service
    svc.set_settings(
        svc.settings()['revision'],
        svc.order,
        {key: {'hidden': False, 'collapsed': True} for key in svc.order},
    )
    requests = []
    page.on('request', lambda request: requests.append(request.url) if '/runs?' in request.url else None)
    page.goto(origin)
    expect(page.locator('.basket')).to_have_count(2)
    page.wait_for_timeout(200)
    assert requests == []
    page.get_by_role('button', name='Expand basket', exact=True).first.click()
    expect(page.locator('tr.run-row').first).to_be_visible()
    assert len(requests) == 1


def test_slow_basket_does_not_block_other_sections(browser_page: BrowserPage) -> None:
    """One pending page leaves other basket headers and rows usable."""
    page, origin, _, _ = browser_page
    held = []

    def delay_first(route: Route) -> None:
        """Hold one basket response while allowing its sibling section to load."""
        if not held:
            held.append(route)
        else:
            route.continue_()

    page.route('**/baskets/*/runs?*', delay_first)
    page.goto(origin)
    expect(page.locator('.basket')).to_have_count(2)
    expect(page.locator('tr.run-row').first).to_be_visible()
    held[0].continue_()
    expect(page.locator('tr.run-row')).to_have_count(3)


def test_offscreen_basket_loads_on_scroll(browser_page: BrowserPage) -> None:
    """An expanded basket below the viewport waits until approached."""
    page, origin, _, _ = browser_page

    def tall_first_basket(route: Route) -> None:
        """Extend the first section so the second basket starts outside the viewport."""
        response = route.fetch()
        route.fulfill(
            response=response, body=response.text() + '\n.basket:first-child {margin-bottom: 2500px !important}'
        )

    page.route('**/assets/style.css', tall_first_basket)
    requests = []
    page.on('request', lambda request: requests.append(request.url) if '/runs?' in request.url else None)
    page.goto(origin)
    expect(page.locator('.basket')).to_have_count(2)
    expect(page.locator('tr.run-row').first).to_be_visible()
    assert len(requests) == 1
    page.locator('.basket').last.scroll_into_view_if_needed()
    expect(page.locator('tr.run-row')).to_have_count(3)
    assert len(requests) == 2


def test_old_basket_response_ignored_after_filter_change(browser_page: BrowserPage) -> None:
    """A delayed page cannot replace the results of a newer filter selection."""
    page, origin, _, _ = browser_page
    held = []

    def delay_old(route: Route) -> None:
        """Delay unfiltered results until the newer model selection has rendered."""
        if 'model=' in route.request.url:
            route.continue_()
        else:
            held.append(route)

    page.route('**/baskets/*/runs?*', delay_old)
    page.goto(origin)
    expect(page.locator('.basket')).to_have_count(2)
    page.wait_for_timeout(200)
    assert len(held) == 2
    page.get_by_role('button', name='Choose Model', exact=True).click()
    page.get_by_role('checkbox', name='openai/Beta [high]', exact=True).check()
    page.keyboard.press('Escape')
    expect(page.get_by_role('link', name='Agent B', exact=True)).to_be_visible()
    for route in held:
        with page.expect_response(route.request.url) as response:
            route.continue_()
        response.value.finished()
    page.wait_for_timeout(200)
    expect(page.locator('tr.run-row')).to_have_count(1)
    expect(page.get_by_role('link', name='Agent B', exact=True)).to_be_visible()


def test_settings_progress_preserves_unsaved_layout(browser_page: BrowserPage) -> None:
    """Activity polling preserves unsaved layout and discovers new work after a partial result."""
    page, origin, _, _ = browser_page
    polls = []
    terminal = False

    def stats(route: Route) -> None:
        """Return active or partial refresh progress without changing the layout response."""
        response = route.fetch()
        data = response.json()
        polls.append(route.request.url)
        data['refresh_job'] = {
            'status': 'partial' if terminal else 'running',
            'request_id': 'refresh-test',
            'checked': len(polls),
            'total': 10,
            'errors': 1 if terminal else 0,
            'active': [] if terminal else [{'run_id': 'run-test', 'stage': 'download', 'bytes': 12}],
        }
        data['activity'] = {
            'items': [dict(data['refresh_job'], kind='refresh', name='All published runs')],
            'total': 1,
            'limit': 100,
        }
        route.fulfill(response=response, json=data)

    page.route('**/admin/stats', stats)
    page.goto(origin + '/settings')
    page.get_by_role('button', name='Log in', exact=True).click()
    page.locator('#account-login').fill('operator')
    page.locator('#account-password').fill('secret')
    page.locator('#account-submit').click()
    checkbox = page.get_by_role('checkbox', name='Hide Basket A', exact=True)
    checkbox.check()
    page.evaluate('document.querySelector(\'.basket-layout-table\').dataset.testIdentity = \'original\'')
    terminal = True
    expect(page.locator('#refresh-progress')).to_contain_text('completed with errors')
    expect(checkbox).to_be_checked()
    expect(page.locator('.basket-layout-table')).to_have_attribute('data-test-identity', 'original')
    expect(page.get_by_role('button', name='Refresh caches', exact=True)).to_be_disabled()
    count = len(polls)
    page.wait_for_timeout(2300)
    assert len(polls) > count


def test_basket_failure_has_local_retry(browser_page: BrowserPage) -> None:
    """A failed basket retries without reloading the other loaded section."""
    page, origin, _, _ = browser_page
    calls = []
    failed_url = None

    def fail_once(route: Route) -> None:
        """Fail one basket request and allow its local retry to complete."""
        nonlocal failed_url
        calls.append(route.request.url)
        if failed_url is None:
            failed_url = route.request.url
            route.fulfill(status=503, json={'error': {'message': 'Basket temporarily unavailable'}})
        else:
            route.continue_()

    page.route('**/baskets/*/runs?*', fail_once)
    page.goto(origin)
    expect(page.get_by_role('button', name='Retry', exact=True)).to_be_visible()
    expect(page.locator('tr.run-row').first).to_be_visible()
    assert len(calls) == 2
    page.get_by_role('button', name='Retry', exact=True).click()
    expect(page.locator('tr.run-row')).to_have_count(3)
    assert len(calls) == 3
    assert calls[-1] == failed_url


def test_leaderboard_repeated_parameters(browser_page: BrowserPage) -> None:
    """Use the same scalar values as the API for repeated scoring parameters."""
    page, origin, _, _ = browser_page
    page.goto(origin + '/?statuses=OK&statuses=fail&pr=FCpr&pr=Mpr&file=Mf&file=LCf')
    row = page.locator('tr.run-row').filter(has_text='Agent C')
    expect(row.locator('td[data-label="Score"]')).to_have_text('0.200')
    expect(page.locator('#pr')).to_have_value('Mpr')
    expect(page.locator('#file')).to_have_value('LCf')
    assert parse_qs(urlsplit(page.url).query)['statuses'] == ['fail']


def test_leaderboard_invalid_settings(browser_page: BrowserPage) -> None:
    """Discard obsolete options consistently across tabs and explain the fallback."""
    page, origin, _, _ = browser_page
    page.goto(origin + '/?pr=Mpr&file=Mf&statuses=fail')
    expect(page.locator('tr.run-row')).to_have_count(3)
    page.goto(origin + '/?pr=retired&file=retired')
    expect(page.locator('#filter-warning')).to_be_visible()
    expect(page.locator('#pr')).to_have_value('LCpr')
    expect(page.locator('#file')).to_have_value('LCf')

    page.goto(origin + '/?statuses=OK,unknown')
    expect(page.locator('#filter-warning')).to_be_visible()
    expect(page.locator('#statuses input:checked')).to_have_count(1)
    expect(page.locator('#statuses input[value=OK]')).to_be_checked()
    page.goto(origin + '/?statuses=unknown')
    expect(page.locator('#filter-warning')).to_be_visible()
    expect(page.locator('#statuses input:checked')).to_have_count(3)

    page.goto(origin + '/?pinned=true')
    expect(page.locator('#filter-warning')).to_be_visible()
    expect(page.locator('#pinned-only')).to_have_attribute('aria-pressed', 'false')


def test_leaderboard_selection_after_error(browser_page: BrowserPage) -> None:
    """Allow removing a restored model when the first request fails."""
    page, origin, _, _ = browser_page
    page.route('**/api/v1/baskets?*', lambda route: route.fulfill(status=503, json={}), times=1)
    page.goto(origin + '/?model=openai%2FAlpha+%5Bhigh%5D&pr=Mpr')
    expect(page.locator('#error')).to_be_visible()
    page.get_by_role('button', name='Remove openai/Alpha [high] from Model').click()
    expect(page.locator('tr.run-row')).to_have_count(3)
    page.wait_for_url(lambda url: 'model=' not in url)
    expect(page.locator('#pr')).to_have_value('Mpr')


def test_leaderboard_storage_failure(browser_page: BrowserPage) -> None:
    """Use link settings even if the previous preferences cannot be replaced."""
    page, origin, _, _ = browser_page
    page.add_init_script('''Storage.prototype.setItem = () => {
        throw new DOMException('Full', 'QuotaExceededError');
    };''')
    page.goto(origin + '/?statuses=fail&pr=FCpr&file=Mf')
    page.get_by_role('link', name='Agent C', exact=True).click()
    expect(page.locator('.task')).to_have_count(1)
    expect(page.locator('#statuses input[value=fail]')).to_be_checked()
    expect(page.locator('#pr')).to_have_value('FCpr')
    expect(page.locator('#file')).to_have_value('Mf')


def test_leaderboard_cached_report_link(browser_page: BrowserPage) -> None:
    """Restore the actual cached catalogue after a report changed the tab's preferences."""
    fixture_page, origin, _, _ = browser_page
    browser = fixture_page.context.browser
    assert browser is not None
    with browser.browser_type.launch(
        channel='chromium', ignore_default_args=['--disable-back-forward-cache']
    ) as chromium:
        page = chromium.new_page()
        page.add_init_script('''window.addEventListener('pageshow', event => {
            window.restoredFromCache = event.persisted;
        });''')
        page.goto(origin + '/?statuses=OK&pr=Mpr&file=Mf')
        link = page.get_by_role('link', name='Agent C', exact=True)
        link.click()
        page.get_by_text('Run Metric Settings', exact=True).click()
        page.locator('#statuses input[value=fail]').check()
        expect(page.locator('.selection-note')).to_have_text('1 / 1 selected for metrics')
        page.evaluate('history.back()')
        expect(link).to_be_visible()
        assert page.evaluate('window.restoredFromCache') is True
        assert parse_qs(urlsplit(page.url).query)['statuses'] == ['OK']
        link.click()
        expect(page.locator('.selection-note')).to_have_text('0 / 1 selected for metrics')
        expect(page.locator('#statuses input[value=fail]')).not_to_be_checked()


def test_leaderboard_explicit_defaults(browser_page: BrowserPage) -> None:
    """Preserve the shareable default selection until Reset."""
    page, origin, _, _ = browser_page
    address = origin + '/?statuses=OK%2Cno-op%2Ctimeout&pr=LCpr&file=LCf&sort=score&direction=desc'
    page.goto(address)
    expect(page.locator('tr.run-row')).to_have_count(3)
    query = parse_qs(urlsplit(page.url).query)
    assert set(query.pop('statuses')[0].split(',')) == {'OK', 'no-op', 'timeout'}
    assert query == {'pr': ['LCpr'], 'file': ['LCf'], 'sort': ['score'], 'direction': ['desc']}
    page.locator('#reset').click()
    expect(page).to_have_url(origin + '/')


def test_leaderboard_delayed_warning(browser_page: BrowserPage) -> None:
    """The search debounce must leave a more recent warning visible."""
    page, origin, _, _ = browser_page
    pending: list[Route] = []
    page.clock.install(time='2026-01-01T00:00:00Z')
    page.route('**/api/v1/baskets?*', lambda route: pending.append(route), times=1)
    with page.expect_request('**/api/v1/baskets?*'):
        page.goto(origin + '/?basket=gone&q=A')
    page.clock.pause_at('2026-01-01T00:01:00Z')
    page.locator('#search').fill('Agent')
    pending[0].continue_()
    expect(page.locator('#filter-warning')).to_be_visible()
    page.clock.fast_forward(250)
    expect(page.locator('#filter-warning')).to_be_visible()


def test_leaderboard_copy_confirmation(browser_page: BrowserPage) -> None:
    """Give each copy its own confirmation interval and clear it on edits."""
    page, origin, _, _ = browser_page
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=origin)
    page.clock.install(time='2026-01-01T00:00:00Z')
    page.goto(origin + '/?pr=Mpr')
    expect(page.locator('tr.run-row')).to_have_count(3)
    page.clock.pause_at('2026-01-01T00:01:00Z')
    page.locator('#search-toggle').click()
    page.locator('#search').fill('Agent')
    copy = page.locator('#copy-link')
    copy.click()
    expect(copy).to_have_text('Copied')
    page.clock.fast_forward(1250)
    expect(copy).to_have_text('Copied')
    page.locator('#pr').select_option('FCpr')
    expect(copy).to_have_text('Copy link')
    copy.click()
    expect(copy).to_have_text('Copied')
    page.clock.fast_forward(700)
    expect(copy).to_have_text('Copied')
    page.clock.fast_forward(1800)
    expect(copy).to_have_text('Copy link')


def test_leaderboard_history(browser_page: BrowserPage) -> None:
    """Restore the full selection across same-document Back and Forward."""
    page, origin, _, _ = browser_page
    page.goto(origin + '/?pr=Mpr')
    expect(page.locator('tr.run-row')).to_have_count(3)
    page.goto(page.url + '#content')
    page.locator('#pinned-only').click()
    expect(page.locator('#counts')).to_have_text('0 shown / 3 runs')
    page.go_back()
    expect(page.locator('#counts')).to_have_text('3 shown / 3 runs')
    expect(page.locator('#pinned-only')).to_have_attribute('aria-pressed', 'false')
    page.go_forward()
    expect(page.locator('#counts')).to_have_text('0 shown / 3 runs')
    expect(page.locator('#pinned-only')).to_have_attribute('aria-pressed', 'true')


def test_leaderboard_invalid_dates(browser_page: BrowserPage) -> None:
    """Keep the other filters when a date cannot be used."""
    page, origin, _, _ = browser_page
    invalid = [
        '20260930T120000Z',
        '202609',
        '2026-09-30T12:00:00',
        '0000-01-01T00:00:00Z',
        '2026-02-30T00:00:00Z',
    ]
    for value in invalid:
        page.goto(origin + '/?model=openai%2FBeta+%5Bhigh%5D&to=' + value)
        expect(page.locator('#filter-warning')).to_be_visible()
        expect(page.locator('#counts')).to_have_text('1 shown / 3 runs')
        assert 'to' not in parse_qs(urlsplit(page.url).query)


def test_leaderboard_date_precision(browser_page: BrowserPage) -> None:
    """Keep the API precision for both inclusive and exclusive bounds."""
    page, origin, _, _ = browser_page
    instant = '2026-09-30T12:00:00.000001Z'
    for key, count in [('from', 0), ('to', 3)]:
        page.goto(origin + '/?' + key + '=' + instant)
        expect(page.locator('#counts')).to_have_text(f'{count} shown / 3 runs')
        assert parse_qs(urlsplit(page.url).query)[key] == [instant]


def test_leaderboard_zone_change(browser_page: BrowserPage) -> None:
    """A manually entered instant stays fixed when the system time zone changes."""
    page, origin, _, _ = browser_page
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=origin)
    session = page.context.new_cdp_session(page)
    session.send('Emulation.setTimezoneOverride', {'timezoneId': 'UTC'})
    page.goto(origin)
    page.locator('#search-toggle').click()
    page.locator('#date-from').fill('2026-09-30T12:00')
    expect(page.locator('#counts')).to_have_text('3 shown / 3 runs')
    session.send('Emulation.setTimezoneOverride', {'timezoneId': 'America/New_York'})
    page.locator('#copy-link').click()
    expect(page.locator('#copy-link')).to_have_text('Copied')
    link = page.evaluate('navigator.clipboard.readText()')
    assert parse_qs(urlsplit(link).query)['from'] == ['2026-09-30T12:00:00.000Z']
    page.goto(link)
    expect(page.locator('#counts')).to_have_text('3 shown / 3 runs')


def test_leaderboard_local_year_zero(browser_page: BrowserPage) -> None:
    """A UTC date outside the local control range remains visible and removable."""
    page, origin, _, _ = browser_page
    session = page.context.new_cdp_session(page)
    session.send('Emulation.setTimezoneOverride', {'timezoneId': 'America/New_York'})
    instant = '0001-01-01T00:00:00Z'
    page.goto(origin + '/?to=' + instant)
    expect(page.locator('#counts')).to_have_text('0 shown / 3 runs')
    expect(page.locator('#date-to')).to_have_value(instant)
    assert parse_qs(urlsplit(page.url).query)['to'] == [instant]
    page.get_by_role('button', name='Clear to').click()
    expect(page.locator('#counts')).to_have_text('3 shown / 3 runs')
    expect(page.locator('#date-to')).to_have_attribute('type', 'datetime-local')


def test_leaderboard_repeated_hour_edit(browser_page: BrowserPage) -> None:
    """Keep the second occurrence when editing the end of a fall-back interval."""
    page, origin, _, _ = browser_page
    session = page.context.new_cdp_session(page)
    session.send('Emulation.setTimezoneOverride', {'timezoneId': 'America/New_York'})
    page.goto(origin + '/?from=2026-11-01T05:45:00Z&to=2026-11-01T06:15:00Z')
    expect(page.locator('#date-from-offset')).to_have_text('GMT-04:00')
    expect(page.locator('#date-to-offset')).to_have_text('GMT-05:00')
    page.locator('#date-to').fill('2026-11-01T01:16')
    page.wait_for_url(lambda url: parse_qs(urlsplit(url).query).get('to') == ['2026-11-01T06:16:00.000Z'])
    expect(page.locator('#date-to-offset')).to_have_text('GMT-05:00')


def test_leaderboard_skipped_hour(browser_page: BrowserPage) -> None:
    """Show the actual boundary when the entered local time does not exist."""
    page, origin, _, _ = browser_page
    session = page.context.new_cdp_session(page)
    session.send('Emulation.setTimezoneOverride', {'timezoneId': 'America/New_York'})
    page.goto(origin + '/?from=2026-03-08T06:30:00Z&to=2026-03-08T07:15:00Z')
    page.locator('#date-from').fill('2026-03-08T02:30')
    expect(page.locator('#date-from-warning')).to_be_visible()
    expect(page.locator('#date-from')).to_have_value('2026-03-08T03:30')
    page.wait_for_url(lambda url: parse_qs(urlsplit(url).query).get('from') == ['2026-03-08T07:30:00.000Z'])


def test_report_metric_selection_survives_reload(browser_page: BrowserPage) -> None:
    """Report edits and Reset replace the shared selection without adding history entries."""
    page, origin, _, _ = browser_page
    page.goto(origin + '/?statuses=OK&pr=Mpr&file=Mf')
    page.get_by_role('link', name='Agent C', exact=True).click()
    note = page.locator('.selection-note')
    expect(note).to_have_text('0 / 1 selected for metrics')
    run_id = parse_qs(urlsplit(page.url).query)['run_id']
    history_length = page.evaluate('history.length')
    page.get_by_text('Run Metric Settings', exact=True).click()
    page.locator('#statuses input[value=fail]').check()
    expect(note).to_have_text('1 / 1 selected for metrics')
    page.locator('#pr').select_option('FCpr')
    page.locator('#file').select_option('LCf')
    page.reload()
    expect(note).to_have_text('1 / 1 selected for metrics')
    expect(page.locator('#pr')).to_have_value('FCpr')
    expect(page.locator('#file')).to_have_value('LCf')
    assert parse_qs(urlsplit(page.url).query)['run_id'] == run_id
    page.get_by_text('Run Metric Settings', exact=True).click()
    page.locator('#reset').click()
    expect(note).to_have_text('0 / 1 selected for metrics')
    page.reload()
    expect(note).to_have_text('0 / 1 selected for metrics')
    query = parse_qs(urlsplit(page.url).query)
    assert query['run_id'] == run_id
    assert query['pr'] == ['LCpr'] and query['file'] == ['LCf']
    assert set(query['statuses'][0].split(',')) == {'OK', 'no-op', 'timeout'}
    assert page.evaluate('history.length') == history_length


def test_report_metric_history(browser_page: BrowserPage) -> None:
    """Restore report scores and controls together on same-document Back and Forward."""
    page, origin, _, _ = browser_page
    page.goto(origin)
    run_id = page.locator('tr.run-row').filter(has_text='Agent C').get_attribute('data-run-id')
    assert run_id
    page.goto(f'{origin}/run?run_id={run_id}&statuses=OK,unknown&pr=Mpr&file=Mf')
    warning = page.locator('#filter-warning')
    note = page.locator('.selection-note')
    fail = page.locator('#statuses input[value=fail]')
    expect(note).to_have_text('0 / 1 selected for metrics')
    original = page.url
    page.goto(original + '#content')
    page.get_by_text('Run Metric Settings', exact=True).click()
    page.locator('#pr').select_option('FCpr')
    page.locator('#file').select_option('LCf')
    fail.check()
    expect(note).to_have_text('1 / 1 selected for metrics')
    expect(warning).to_be_hidden()
    edited = page.url
    assert edited.endswith('#content')
    page.go_back()
    expect(page).to_have_url(original)
    expect(note).to_have_text('0 / 1 selected for metrics')
    expect(fail).not_to_be_checked()
    expect(warning).to_be_visible()
    expect(page.locator('#pr')).to_have_value('Mpr')
    expect(page.locator('#file')).to_have_value('Mf')
    page.go_forward()
    expect(page).to_have_url(edited)
    expect(note).to_have_text('1 / 1 selected for metrics')
    expect(fail).to_be_checked()
    expect(warning).to_be_hidden()
    expect(page.locator('#pr')).to_have_value('FCpr')
    expect(page.locator('#file')).to_have_value('LCf')


def test_leaderboard_middle_click(browser_page: BrowserPage) -> None:
    """Open a report in a new Chromium tab without inheriting the catalogue's storage."""
    fixture_page, origin, _, _ = browser_page
    browser = fixture_page.context.browser
    assert browser is not None
    with browser.browser_type.launch(channel='chromium') as chromium:
        page = chromium.new_page()
        page.goto(origin + '/?statuses=OK,fail&pr=FCpr&file=Mf')
        link = page.get_by_role('link', name='Agent C', exact=True)
        with page.context.expect_page() as opened:
            link.click(button='middle')
        report = opened.value
        expect(report.locator('.task')).to_have_count(1)
        expect(report.locator('.selection-note')).to_have_text('1 / 1 selected for metrics')
        expect(report.locator('#pr')).to_have_value('FCpr')
        expect(report.locator('#file')).to_have_value('Mf')
        expect(report.locator('#statuses input[value=fail]')).to_be_checked()


def test_leaderboard_back_during_search(browser_page: BrowserPage) -> None:
    """A pending search must not write into the previous history entry."""
    page, origin, _, _ = browser_page
    page.clock.install(time='2026-01-01T00:00:00Z')
    page.goto(origin)
    expect(page.locator('tr.run-row')).to_have_count(3)
    page.goto(origin + '/#content')
    page.locator('#search-toggle').click()
    page.clock.pause_at('2026-01-01T00:01:00Z')
    page.locator('#search').fill('Beta')
    page.go_back()
    page.clock.fast_forward(500)
    expect(page).to_have_url(origin + '/')
    expect(page.locator('#search')).to_have_value('')
    expect(page.locator('tr.run-row')).to_have_count(3)
    page.go_forward()
    expect(page).to_have_url(origin + '/#content')
    expect(page.locator('#search')).to_have_value('')


def test_leaderboard_links_after_failed_refresh(browser_page: BrowserPage) -> None:
    """Visible rows use current scoring settings even if the catalogue cannot refresh."""
    page, origin, _, _ = browser_page
    page.goto(origin + '/?statuses=OK&pr=Mpr&file=Mf')
    link = page.get_by_role('link', name='Agent C', exact=True)
    expect(link).to_be_visible()
    page.route('**/api/v1/baskets?*', lambda route: route.fulfill(status=503, json={}))
    page.locator('#statuses input[value=fail]').check()
    expect(page.locator('#error')).to_be_visible()
    href = link.get_attribute('href')
    assert href
    assert parse_qs(urlsplit(href).query)['statuses'] == ['OK,fail']
    page.locator('tr.run-row').filter(has=link).press('Enter')
    expect(page.locator('.selection-note')).to_have_text('1 / 1 selected for metrics')
    expect(page.locator('#statuses input[value=fail]')).to_be_checked()


def test_leaderboard_out_of_range_year(browser_page: BrowserPage) -> None:
    """Invalid manual edits must not leak into requests, the address or the clipboard."""
    page, origin, _, _ = browser_page
    page.context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=origin)
    page.context.new_cdp_session(page).send('Emulation.setTimezoneOverride', {'timezoneId': 'UTC'})
    page.goto(origin + '/?from=2026-01-01T10:00:00Z')
    expect(page.locator('tr.run-row')).to_have_count(3)
    field = page.locator('#date-from')
    with page.expect_request('**/api/v1/baskets?*') as request:
        field.fill('20261-01-01T10:00')
    assert 'from' not in parse_qs(urlsplit(request.value.url).query)
    expect(page.locator('#date-from-warning')).to_be_visible()
    expect(page.locator('#error')).to_be_hidden()
    page.wait_for_url(lambda url: 'from=' not in url)
    page.locator('#copy-link').click()
    expect(page.locator('#copy-link')).to_have_text('Copied')
    link = page.evaluate('navigator.clipboard.readText()')
    assert 'from' not in parse_qs(urlsplit(link).query)
    field.fill('2026-01-01T10:00')
    expect(page.locator('#date-from-warning')).to_be_hidden()
    page.wait_for_url(lambda url: 'from=' in url)
