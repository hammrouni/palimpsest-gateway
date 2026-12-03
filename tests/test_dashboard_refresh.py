"""The dashboard keeps itself current: page lifecycle, change feed, latest-wins loads.

Static checks on the bundle plus small node runs of the pure helpers. The browser
behaviour itself (refresh on change, drawers) is exercised by hand against a
running gateway; these pin the contracts it depends on.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

DASH = pathlib.Path(__file__).resolve().parent.parent / "app" / "static" / "dashboard"


def _js(name: str) -> str:
    return (DASH / name).read_text(encoding="utf-8").replace("\r\n", "\n")


def _function(source: str, name: str) -> str:
    start = source.index(f"function {name}(")
    if source[max(0, start - 6) : start] == "async ":
        start -= 6
    return source[start : source.index("\n}\n", start) + 3]


def _node(script: str) -> dict:
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


# -- bundle wiring ------------------------------------------------------------------


def test_drawers_load_before_the_shell_and_have_a_mount_point():
    html = _js("index.html")
    scripts = re.findall(r'<script src="([^"]+)"', html)
    assert scripts.index("drawers.js") < scripts.index("app.js")
    assert '<aside id="drawer"' in html


@pytest.mark.parametrize("name", ["drawers.js", "app.js", "insights.js", "live.js", "livehistory.js", "supermode.js"])
def test_no_markup_injection_anywhere(name):
    js = _js(name)
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in js, (name, sink)


@needs_node
@pytest.mark.parametrize("name", ["drawers.js", "app.js", "insights.js", "live.js", "livehistory.js", "supermode.js"])
def test_every_script_parses(name):
    result = subprocess.run(["node", "--check", str(DASH / name)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_merged_key_pages_keep_their_old_addresses():
    js = _js("app.js")
    aliases = js[js.index("const ROUTE_ALIASES = {") : js.index("};", js.index("const ROUTE_ALIASES"))]
    assert "'pool-keys': 'keys'" in aliases
    assert "'utilization-failover': 'keys'" in aliases
    sections = js[js.index("const SECTIONS = [") : js.index("\n];", js.index("const SECTIONS"))]
    assert "id: 'pool-keys'" not in sections and "id: 'utilization-failover'" not in sections
    assert "drawer: (id) => openKeyDrawer(id)" in sections
    assert "drawer: (id) => openUserDrawer(id)" in sections


def test_route_change_disposes_the_previous_page_and_the_shell_polls_the_change_feed():
    js = _js("app.js")
    route = _function(js, "renderRoute")
    assert route.index("disposePage();") < route.index("section.render(els.view)")
    assert "const CHANGES_PATH = '/operator/v1/changes'" in js
    assert "setInterval(shellTick, 1000)" in js
    assert "visibilitychange" in js
    tick = _function(js, "shellTick")
    assert "document.hidden" in tick
    assert "refreshAlertBadge()" in tick


def test_a_refresh_waits_for_dialogs_and_unsaved_edits():
    js = _js("app.js")
    guard = _function(js, "canAutoRefresh")
    assert "els.modal.open" in guard and "currentPage.dirty" in guard and "document.hidden" in guard
    drawers = _js("drawers.js")
    assert "drawerState.dirty" in _function(drawers, "drawerCanRefresh")


@pytest.mark.parametrize(
    ("source", "page"),
    [
        ("app.js", "renderKeys"),
        ("app.js", "renderSessions"),
        ("app.js", "renderRequests"),
        ("insights.js", "renderOverview"),
        ("insights.js", "renderAlerts"),
    ],
)
def test_busy_pages_refresh_on_a_timer(source, page):
    assert "intervalMs: AUTO_REFRESH_MS" in _function(_js(source), page)


@pytest.mark.parametrize(("source", "page"), [("app.js", "renderConfiguration"), ("insights.js", "renderAudit")])
def test_forms_and_the_audit_log_refresh_on_changes_only(source, page):
    body = _function(_js(source), page)
    assert "registerPage(" in body and "intervalMs" not in body


def test_alerts_auto_refresh_never_redraws_the_rules_form():
    insights = _js("insights.js")
    assert "alertsPage.rules" not in _function(insights, "refreshActiveAlerts")


# -- the reported bugs ---------------------------------------------------------------


def test_live_polls_one_at_a_time_and_a_stale_start_installs_no_timers():
    live = _js("live.js")
    poll = _function(live, "livePoll")
    assert "livePage.polling" in poll and "finally" in poll
    start = _function(live, "liveStart")
    assert "stale()" in start
    assert start.index("if (stale())") < start.index("setInterval(livePoll")
    assert "document.hidden" in _function(live, "liveTick")
    assert "registerPage({ dispose: liveStop })" in live


def test_the_limits_view_is_read_only_until_sync_now():
    js = _js("app.js")
    view = _function(js, "showProviderLimits")
    assert "sync-limits" not in view and "method: 'POST'" not in view
    content = _function(js, "providerLimitsContent")
    assert "'Sync now'" in content and "'/sync-limits'" in content


def test_saving_a_key_reloads_the_whole_list():
    js = _js("app.js")
    form = _function(js, "buildEditForm")
    assert "afterKeyChange()" in form
    assert "loadKeysPage({ quiet: true })" in _function(js, "afterKeyChange")


def test_clearing_a_pause_keeps_its_message():
    js = _js("app.js")
    models = _function(js, "drawUnavailableModels")
    assert "loadHealth" not in models and "reloadKeys()" in models
    loader = _function(js, "loadKeysPage")
    # A quiet reload reports only failures, never the summary over an action's message.
    assert "} else if (!quiet) {" in loader


def test_deleting_a_user_forgets_the_cached_name():
    delete = _function(_js("app.js"), "deleteAccount")
    assert "delete accountNames[account.id]" in delete and "forgetAccountNames()" in delete


def test_filtered_loads_are_latest_wins():
    js = _js("app.js")
    for loader, gate in [
        ("loadUsage", "usageLoad("),
        ("loadSessions", "sessionsLoad("),
        ("loadRequests", "requestsLoad("),
        ("loadKeysPage", "keysLoad("),
    ]:
        assert gate in _function(js, loader), loader
    assert "state.gate(fetch)" in _function(_js("insights.js"), "runLoad")
    assert "supermodeRankingLoad(" in _function(_js("supermode.js"), "loadSupermodeRanking")


# -- the helpers themselves ------------------------------------------------------------


@needs_node
def test_latest_only_drops_an_older_answer_that_lands_last():
    js = _js("app.js")
    script = (
        "class SignedOut extends Error {}\n"
        + js[js.index("class Superseded") : js.index("/* The API refused a request")]
        + """
const gate = latestOnly();
const later = (value, ms) => new Promise((resolve) => setTimeout(() => resolve(value), ms));
const failLater = (ms) => new Promise((_, reject) => setTimeout(() => reject(new Error('boom')), ms));
(async () => {
  const slow = gate(() => later('old', 50)).then((v) => v, (e) => e.constructor.name);
  const fast = gate(() => later('new', 5)).then((v) => v, (e) => e.constructor.name);
  const slowError = gate(() => failLater(30)).then((v) => v, (e) => e.constructor.name);
  const newest = gate(() => later('newest', 60)).then((v) => v, (e) => e.constructor.name);
  console.log(JSON.stringify({ slow: await slow, fast: await fast, slowError: await slowError, newest: await newest }));
})();
"""
    )
    assert _node(script) == {"slow": "Superseded", "fast": "Superseded", "slowError": "Superseded", "newest": "newest"}


@needs_node
def test_countdown_text_ticks_in_seconds_under_an_hour():
    js = _js("app.js")
    script = (
        _function(js, "humanizeSeconds")
        + _function(js, "countdownText")
        + "console.log(JSON.stringify([0, 42, 61, 3599, 7260].map(countdownText)));"
    )
    assert _node(script) == ["0s", "42s", "1m 01s", "59m 59s", "2h 1m"]
