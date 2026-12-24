"""Actual browser metrics, accessible markers and guarded owner/admin deletion."""

from pathlib import Path

import pytest
import test_ui
from helpers import archive_fixture, inference
from playwright.sync_api import Page, Route, expect
from starlette.applications import Starlette
from test_task_sort import prepare_tasks
from viewer.util import digest, json_bytes, parse_json, require_object
from viewer.validation.archive import validate_archive

browser_page = test_ui.browser_page


@pytest.mark.parametrize(
    'mode,sources,amount,native_zeros,source_label,detail',
    [
        ('api_key', {'opencode': 1}, 0, 1, 'Reported by OpenCode', 'Native zero reported'),
        ('chatgpt_oauth', {'opencode': 1}, 0, 1, 'Reported by OpenCode', 'Subscription zero reported'),
        (None, {'opencode': 1}, 0, 1, 'Reported by OpenCode', 'Native zero reported'),
        ('api_key', {'reprice': 1}, 1.25, 0, 'Saved reprice', 'API-equivalent estimate'),
        ('api_key', {'opencode': 1, 'reprice': 1}, 2.5, 0, 'Native + saved reprice', 'Mixed pricing sources'),
    ],
)
def test_catalogue_cost_tooltip(
    browser_page: test_ui.BrowserPage,
    mode: str | None,
    sources: dict[str, int],
    amount: float,
    native_zeros: int,
    source_label: str,
    detail: str,
) -> None:
    """Read the displayed amount and its source through the catalogue's focusable Cost control."""
    page, origin, _, _ = browser_page

    def serve_cost(route: Route) -> None:
        """Supply a complete cost measurement with the requested provenance."""
        response = route.fetch()
        data = response.json()
        for row in data['items']:
            row['auth_mode'] = mode
            row['cost'].update(
                amount=amount,
                known_subtotal=amount,
                known_tasks=sum(sources.values()),
                total_tasks=sum(sources.values()),
                sources=sources,
                native_zero_tasks=native_zeros,
            )
        route.fulfill(response=response, json=data)

    page.route('**/baskets/*/runs?*', serve_cost)
    page.goto(origin)
    cost = page.locator('tr.run-row [data-label="Cost"] button').first
    expect(cost).to_have_text(f'${amount:.2f}')
    cost.focus()
    tooltip = page.get_by_role('tooltip', name='Cost')
    expect(tooltip).to_contain_text(source_label)
    expect(tooltip).to_contain_text(detail)
    if native_zeros:
        expect(tooltip).to_contain_text('Zero does not verify free API usage')


def test_browser_delete_rejects_overwrite_after_confirmation_view(
    browser_page: tuple[Page, str, Starlette, list[str]], tmp_path: Path
) -> None:
    """Verify browser delete rejects overwrite after confirmation view."""
    page, origin, app, _ = browser_page
    svc = app.state.service
    rid = next(iter(svc.runs))
    page.goto(origin + '/run?run_id=' + rid)
    page.wait_for_selector('.run-header')
    browser_login(page, 'alice')
    remove = page.get_by_role('button', name='Delete Run', exact=True)
    expect(remove).to_be_visible()
    old = svc.runs[rid]['marker']['archive_sha256']
    frozen_basket = require_object(parse_json(svc.store.get(svc.runs[rid]['prefix'] + 'data/basket.json')))
    path = tmp_path / 'replacement.tar.gz'

    def change(report: dict, basket: dict, files: dict[str, bytes]) -> None:
        """Replace the agent name while preserving the original frozen basket."""
        report['agent']['name'] = 'Replaced after page load'
        basket.clear()
        basket.update(frozen_basket)
        report['tasks'][0]['agent_task'] = basket['tasks'][0]['agent_task']
        files['basket.json'] = json_bytes(basket)
        report['basket']['sha256'] = digest(files['basket.json'])

    archive_fixture(path, run_id=rid, configure=change)
    svc.publish(
        validate_archive(path, tmp_path / 'replacement-data', svc.config.limits), 'alice', 'replacement', overwrite=True
    )
    assert svc.runs[rid]['marker']['archive_sha256'] != old
    page.once('dialog', lambda dialog: dialog.accept())
    remove.click()
    expect(page.locator('#error')).to_contain_text('Run changed')
    assert rid in svc.runs


def add_partial_run(app: Starlette, tmp_path: Path) -> str:
    """Publish a run with one measured task and one timeout lacking metrics."""

    def configure(report: dict, basket: dict, files: dict[str, bytes]) -> None:
        """Combine known zero cost with unavailable timeout metrics and scoring."""
        report['agent']['name'] = 'Partial run'
        first, second = report['tasks']
        first['telemetry']['tokens'] = dict(cache_read=100, input=20, output=5, cache_write=0, reasoning=2, total=127)
        first['telemetry']['cost']['amount'] = 0
        first['execution']['duration_seconds'] = 5507
        report['run'].update(finished_at='2026-09-30T13:31:47Z', updated_at='2026-09-30T13:31:47Z')
        second['execution']['status'] = 'timeout'
        second['execution']['duration_seconds'] = None
        second['telemetry']['tokens'] = {k: None for k in first['telemetry']['tokens']}
        second['telemetry']['cost']['amount'] = None
        second['scoring'].update(
            status='unavailable',
            Mf_mlp=None,
            LCf_mlp=None,
            counts=None,
            files=[],
            error={'code': 'fixture_unavailable', 'message': 'Scoring unavailable in this fixture.'},
        )
        report['summary'].update(scored_tasks=1, timeout_tasks=1, error_tasks=0)
        report['agent']['auth_mode'] = 'chatgpt_oauth'
        identity = {'identity_version': 1, 'auth_mode': 'chatgpt_oauth', 'native_config': {'model': 'openai/Alpha'}}
        report['inference'] = inference('openai/Alpha', None)
        files['config_identity.json'] = json_bytes(identity)
        report['config']['identity_sha256'] = digest(json_bytes(identity))

    path = tmp_path / 'partial.tar.gz'
    report, _ = archive_fixture(path, prepare=prepare_tasks(2), configure=configure)
    svc = app.state.service
    svc.publish(validate_archive(path, tmp_path / 'partial-data', svc.config.limits), 'alice', 'partial')
    return report['run']['id']


def browser_login(page: Page, user: str) -> None:
    """Sign in through the account dialog and wait for authenticated controls."""
    page.get_by_role('button', name='Log in', exact=True).click()
    page.locator('#account-login').fill(user)
    page.locator('#account-password').fill('secret')
    page.locator('#account-submit').click()
    expect(page.get_by_role('button', name='Log out', exact=True)).to_be_visible()


def assert_duration_cards_fit(page: Page) -> None:
    """Check that hour-long values fit on a single line inside their cards at tablet widths."""
    for width in (680, 700, 720):
        page.set_viewport_size({'width': width, 'height': 850})
        for label in ('Median time', 'Total Agent Time', 'Wall Time'):
            card = page.locator(f'.stat[data-metric="{label}"]')
            value = card.locator('.summary-number')
            expect(value).to_have_text('1h 31m 47s')
            assert value.evaluate('''element => {
                const range = document.createRange();
                range.selectNodeContents(element);
                const lines = [...range.getClientRects()];
                const card = element.closest('.stat').getBoundingClientRect();
                return lines.length === 1 && lines[0].left >= card.left && lines[0].right <= card.right;
            }''')


def test_partial_metrics_tooltip_duration_and_layout(
    browser_page: tuple[Page, str, Starlette, list[str]], tmp_path: Path
) -> None:
    """Verify partial metrics tooltip duration and layout."""
    page, origin, app, _ = browser_page
    rid = add_partial_run(app, tmp_path)
    page.goto(origin)
    page.wait_for_selector('tr.run-row')
    row = page.locator('tr.run-row[data-run-id="' + rid + '"]')
    efficiency = row.locator('td[data-label="η"] .value-tip-anchor')
    expect(efficiency).to_contain_text('≤')
    efficiency.focus()
    expect(page.locator('.unified-popover:visible')).to_contain_text('Known token subtotal')
    heading = page.get_by_role('columnheader', name='η', exact=True).first
    expect(heading).to_have_css('text-transform', 'none')
    expect(heading.locator('button')).to_have_count(0)
    heading.click()
    expect(page.locator('#sort')).to_have_value('score')
    expect(page.locator('#sort option').last).to_have_text('Token efficiency (η)')
    page.locator('#sort').select_option('eta')
    expect(page.locator('#sort')).to_have_value('eta')
    expect(page.locator('#direction')).to_have_value('desc')
    sorted_url = page.url
    assert 'sort=eta' in sorted_url
    tokens = row.locator('td[data-label="Tokens"]').locator('button')
    expect(tokens.locator('.compact-total')).to_have_text('127')
    expect(tokens.locator('.usage-status')).to_have_text('Partial')
    tokens.focus()
    expect(page.locator('.unified-popover:visible')).to_contain_text('Partial = known subtotal')
    tokens.click()
    assert page.url == sorted_url
    page.keyboard.press('Escape')
    row.locator('td[data-label="Cost"]').locator('button').click()
    expect(page.locator('.unified-popover:visible')).to_contain_text('Subscription zero reported')
    page.goto(origin + '/run?run_id=' + rid)
    expect(page.locator('#task-sort option[value="eta"]')).to_have_count(0)
    cards = page.locator('.run-summary-grid > .stat')
    expect(cards).to_have_count(9)
    assert cards.evaluate_all('cards => cards.map(card => card.dataset.metric)') == [
        'Score',
        'F1 files',
        'Tasks',
        'Token efficiency (η)',
        'Median time',
        'Total Agent Time',
        'Wall Time',
        'Tokens',
        'Cost',
    ]
    tops = cards.evaluate_all('cards => cards.map(card => card.offsetTop)')
    assert tops[:4] == [tops[0]] * 4 and tops[4:] == [tops[4]] * 5 and tops[0] < tops[4]
    efficiency_card = page.locator('.stat[data-metric="Token efficiency (η)"]')
    expect(efficiency_card).to_contain_text('≤')
    expect(efficiency_card.locator('.metric-context')).to_have_text('Score per 1B tokens across selected tasks')
    upper = page.evaluate('''() => efficiencyView({
        score: 0.4, eta: 4.001, tokens: {total: {status: 'partial'}}
    }).textContent''')
    assert upper == '≤ 4.01'
    assert_duration_cards_fit(page)
    assert page.evaluate('[time(59.94),time(59.96),time(60),time(3599.6),time(5507.4),time(0),time(null)]') == [
        '59.9 s',
        '1m 0s',
        '1m 0s',
        '1h 0m 0s',
        '1h 31m 47s',
        '0.0 s',
        '—',
    ]
    page.set_viewport_size({'width': 320, 'height': 800})
    assert page.evaluate('document.documentElement.scrollWidth') <= 320
    browser = page.context.browser
    assert browser is not None
    touch = browser.new_context(has_touch=True, viewport={'width': 320, 'height': 800})
    try:
        mobile = touch.new_page()
        mobile.goto(origin + '/run?run_id=' + rid)
        mobile.locator('.task-metrics [data-metric="tokens"] button').first.tap()
        expect(mobile.locator('.unified-popover:visible')).to_contain_text('Final attempts only')
    finally:
        touch.close()


def test_owner_delete_cancel_confirm_and_admin_foreign_run(
    browser_page: tuple[Page, str, Starlette, list[str]],
) -> None:
    """Verify owner delete cancel confirm and admin foreign run."""
    page, origin, app, _ = browser_page
    svc = app.state.service
    rid = next(iter(svc.runs))
    page.goto(origin + '/run?run_id=' + rid)
    page.wait_for_selector('.run-header')
    expect(page.get_by_role('button', name='Delete Run', exact=True)).to_have_count(0)
    browser_login(page, 'alice')
    remove = page.get_by_role('button', name='Delete Run', exact=True)
    expect(remove).to_be_visible()
    page.once('dialog', lambda dialog: dialog.dismiss())
    remove.click()
    assert rid in svc.runs
    page.once('dialog', lambda dialog: dialog.accept())
    remove.click()
    page.wait_for_url(origin + '/')
    assert rid not in svc.runs
    page.get_by_role('button', name='Log out', exact=True).click()
    expect(page.get_by_role('button', name='Log in', exact=True)).to_be_visible()
    rid = next(iter(svc.runs))
    page.goto(origin + '/run?run_id=' + rid)
    browser_login(page, 'operator')
    page.once('dialog', lambda dialog: dialog.accept())
    page.get_by_role('button', name='Delete Run', exact=True).click()
    page.wait_for_url(origin + '/')
    assert rid not in svc.runs
