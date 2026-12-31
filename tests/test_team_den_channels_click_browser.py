"""Hermetic rendered-browser regression tests for wp-m2a.8 (channel click no-op).

Why this file exists
--------------------
The CEO live regression: in the real WolfeDen UI, clicking a visible Team Den
channel row fetched the channel's messages and highlighted the row, but the
main pane never switched — ``#tdChannelsView`` stayed ``data-tdch-active=
"false"`` / ``display:none``, no error appeared anywhere. The click path's
rejection was swallowed by an empty ``.catch`` in ``onSectionClick``.

Root cause (wp-m2a.8): ``resolveTimers()`` in
``packages/wolfeden/js/team-den-channels.js`` returned the raw native
``win.setTimeout`` / ``win.clearTimeout`` references. ``scheduleRead`` calls
them as ``timers.schedule(...)`` / ``timers.clear(...)``, so the native timer
ran with ``this`` = the plain timers object and Chromium threw
``TypeError: Illegal invocation``. The throw landed in ``scheduleRead`` inside
``openChannel``'s success path (after ``emit()``, before ``return res``), so
``selectChannel``'s ``await controller.openChannel(id)`` rejected, its
post-fetch pane-activation block (``ui.active = true`` + ``hideThreadSurface``
+ ``renderView``) never ran, and the rejection was silently swallowed.
Deterministic in any real browser; invisible to the Node fake-DOM suite whose
timer stubs are plain JS functions that ignore ``this``.

Approach
--------
The REAL rendered entrypoint: ``packages/wolfeden/index.html`` (+ its real
``js/`` and ``css/``) is served over 127.0.0.1 from an ephemeral port and
every ``/api/*`` surface is mocked via ``page.route`` with realistic fixture
payloads. The test drives the actual UI like a user: Team Den layout toggle ->
project rail tile -> visible channel row click. No live WolfeDen state, no
:4100, no message is ever posted.

Interaction notes: the sidebar re-renders (innerHTML swap) on every emit and
poll pulse, so assertions re-query the live DOM and clicks go through fresh
selectors — never a stale element handle. Mobile (390) keeps the sidebar
off-canvas until opened; the expand button is clicked with the real UI before
retrying the row click. Setup steps (layout toggle, rail tile, session row)
fall back to a dispatched native ``element.click()`` only when Playwright's
actionability check cannot reach them, and the regression interaction itself
(the channel row click) is always a real click or a loud failure.

Coverage
--------
1. Desktop (1440): clicking a visible channel row opens the conversation —
   view active, non-zero size, message text rendered, row highlighted; the
   debounced read POST fires; channel-to-channel switching works; the
   keyboard path (focus + Enter on a row button) opens a channel; selection
   survives the 1.2s poll pulses; clicking a session row (normal chat) closes
   the channel view and restores the Threads surface; re-opening works.
2. Mobile (390): the same visible-row click opens the conversation.

Pre-fix failure: the first "view active" wait times out (attribute stuck
"false") and the test fails with the pane/controller diagnostics attached.

Skipped when the ``playwright`` package or its Chromium browser is absent;
the skip reason carries the exact launch error (wp-ew5.2 convention).
"""
from __future__ import annotations

import ctypes
import functools
import http.server
import json
import os
import pathlib
import threading
import time

import pytest

pytest.importorskip("playwright")

from playwright.sync_api import sync_playwright  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"

PID = "wp-demo"
CID_GENERAL = "ch-general"
CID_OPS = "ch-ops-pulse"
CID_DEPLOYS = "ch-deploys"

CHANNELS = [
    # NOTE: system-kind rows with unread_count == 0 are "quiet-hidden" in the
    # standard UI mode (team-den-channels.js decorateChannelRow: folded read
    # system feeds get display:none), so they cannot receive a real click.
    # Unread keeps them visible — that is the click target the CEO used.
    {"id": CID_OPS, "slug": "ops-pulse", "kind": "system", "status": "active",
     "display_name": "Ops Pulse", "project_id": PID, "unread_count": 1,
     "last_message_at": "2026-12-23T12:00:00Z", "last_seq": 3},
    {"id": CID_DEPLOYS, "slug": "deploys", "kind": "system", "status": "active",
     "display_name": "Deploys", "project_id": PID, "unread_count": 1,
     "last_message_at": "2026-12-23T11:00:00Z", "last_seq": 1},
    {"id": "ch-init-demo", "slug": "init-wp-demo", "kind": "initiative", "status": "active",
     "display_name": "Demo Initiative", "project_id": PID, "initiative_id": "epic-demo",
     "unread_count": 2, "last_message_at": "2026-12-23T10:00:00Z", "last_seq": 2},
    {"id": CID_GENERAL, "slug": "general", "kind": "custom", "status": "active",
     "display_name": "General", "project_id": PID, "unread_count": 0,
     "last_message_at": "2026-12-23T09:00:00Z", "last_seq": 2},
]

MESSAGES = {
    CID_OPS: [
        {"id": "m1", "seq": 1, "ts": "2026-12-23T11:59:00Z", "kind": "note",
         "body": "ops pulse one", "author": {"kind": "system", "handle": "system"},
         "meta": {}, "reactions": []},
    ],
    CID_GENERAL: [
        {"id": "g1", "seq": 1, "ts": "2026-12-23T08:59:00Z", "kind": "note",
         "body": "hello general",
         "author": {"kind": "human", "handle": "dion", "display_name": "Dion"},
         "meta": {}, "reactions": []},
        {"id": "g2", "seq": 2, "ts": "2026-12-23T09:00:00Z", "kind": "note",
         "body": "second note",
         "author": {"kind": "agent", "handle": "rook", "display_name": "Rook"},
         "meta": {}, "reactions": []},
    ],
}

SESSIONS = [
    {"id": "sess-1", "title": "Demo Alpha", "status": "idle", "project_id": PID,
     "can_reply": True, "role": "alpha", "handle": "rook", "model": "claude-x"},
    {"id": "sess-2", "title": "Demo Beta", "status": "running", "project_id": PID,
     "can_reply": True, "role": "beta", "handle": "sara", "model": "claude-y"},
]

PROJECTS = [
    {"id": PID, "slug": "demo", "name": "Demo Pack", "status": "active",
     "color": "#e89c52", "packs": []},
]

ALPHAS = [
    {"handle": "rook", "display_name": "Rook", "role": "alpha", "emoji": "\U0001f43a"},
    {"handle": "sara", "display_name": "Sara", "role": "beta", "emoji": "\U0001f98a"},
]


# ---------------------------------------------------------------------------
# Chromium cache helpers (wp-ew5.2 convention, copied from the bead-attachments
# browser tests: the Gate0 sandbox redirects LOCALAPPDATA/USERPROFILE, so the
# real OS profile is resolved via CSIDL_PROFILE).
# ---------------------------------------------------------------------------

def _cache_has_chromium(path_str) -> bool:
    if not path_str:
        return False
    try:
        return any(c.is_dir() and c.name.startswith("chromium")
                   for c in pathlib.Path(path_str).iterdir())
    except OSError:
        return False


def _real_profile_ms_playwright() -> str:
    try:
        buf = ctypes.create_unicode_buffer(260)
        # CSIDL_PROFILE = 0x0028 — real user profile dir, ignores env vars
        if (ctypes.windll.shell32.SHGetFolderPathW(None, 0x0028, None, 0, buf) == 0
                and buf.value):
            return str(pathlib.Path(buf.value) / "AppData" / "Local" / "ms-playwright")
    except Exception:
        pass
    return ""


def _ensure_browsers_path():
    preset = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if _cache_has_chromium(preset):
        return
    local = os.environ.get("LOCALAPPDATA")
    candidates = [
        str(pathlib.Path(local) / "ms-playwright") if local else "",
        _real_profile_ms_playwright(),
    ]
    for cand in candidates:
        if _cache_has_chromium(cand):
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = cand
            return


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass


@pytest.fixture(scope="module")
def den_server():
    """Serve the REAL packages/wolfeden (index.html + js/ + css/)."""
    handler = functools.partial(_QuietHandler, directory=str(WOLFEDEN_DIR))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield "http://127.0.0.1:%d" % httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


@pytest.fixture(scope="module")
def browser():
    _ensure_browsers_path()
    pw = sync_playwright().start()
    try:
        b = pw.chromium.launch(headless=True)
    except Exception as exc:  # missing browser / blocked binary: skip, loudly
        pw.stop()
        pytest.skip("chromium unavailable: %s" % exc)
    try:
        yield b
    finally:
        b.close()
        pw.stop()


# ---------------------------------------------------------------------------
# API mock (every /api/* surface the rendered entrypoint touches)
# ---------------------------------------------------------------------------

def _make_route_handler(api_log, fail_state=None):
    """Route handler for every /api/* surface the rendered entrypoint touches.

    ``fail_state`` (optional, mutable) drives the wp-m2a.8 failure/recovery
    scenarios: while ``fail_state["cid"]`` matches a channel id, that
    channel's messages GET fails at HTTP level with ``status``/``error``
    instead of serving the mock messages. Setting ``fail_state["cid"] = ""``
    flips the mock back to success — the retry button then has something to
    recover from. ``None`` keeps every response healthy (all existing tests).
    """
    from urllib.parse import urlparse

    def handler(route):
        req = route.request
        path_only = urlparse(req.url).path
        api_log.append("%s %s" % (req.method, req.url))
        try:
            if req.method == "GET" and path_only == "/api/events":
                route.fulfill(status=200,
                              headers={"content-type": "text/event-stream",
                                       "cache-control": "no-cache"},
                              body="retry: 60000\n\n")
                return
            if req.method == "GET" and path_only == "/api/config":
                body = {"ok": True}
            elif req.method == "GET" and path_only == "/api/sessions":
                body = {"ok": True, "sessions": SESSIONS}
            elif req.method == "GET" and path_only == "/api/projects":
                body = {"ok": True, "projects": PROJECTS}
            elif req.method == "GET" and path_only == "/api/councils":
                body = {"ok": True, "councils": []}
            elif req.method == "GET" and path_only == "/api/alphas":
                body = {"ok": True, "alphas": ALPHAS}
            elif req.method == "GET" and path_only == "/api/channels":
                body = {"ok": True, "project_id": PID, "channels": CHANNELS,
                        "unread_by_channel": {"ch-init-demo": 2}}
            elif (req.method == "GET" and path_only.startswith("/api/channels/")
                  and path_only.endswith("/messages")):
                cid = path_only.split("/")[3]
                if fail_state and fail_state.get("cid") == cid:
                    route.fulfill(
                        status=int(fail_state.get("status", 500)),
                        headers={"content-type": "application/json"},
                        body=json.dumps({"error": fail_state.get("error", "simulated outage")}))
                    return
                body = {"ok": True, "messages": MESSAGES.get(cid, []), "last_seq": 2}
            elif (req.method == "POST" and path_only.startswith("/api/channels/")
                  and path_only.endswith("/read")):
                body = {"ok": True}
            else:
                body = {"ok": True}
            route.fulfill(status=200,
                          headers={"content-type": "application/json"},
                          body=json.dumps(body))
        except Exception as exc:  # never let the mock hang the page
            api_log.append("MOCK-ERROR %s: %s" % (type(exc).__name__, exc))
            try:
                route.fulfill(status=500, body="mock error")
            except Exception:
                pass
    return handler


# ---------------------------------------------------------------------------
# Driving the real rendered entrypoint
# ---------------------------------------------------------------------------

def _dispatch_click(page, selector):
    """Fallback for setup steps only: a native element.click() dispatched in
    the page (still a real DOM click event; used when Playwright's
    actionability check cannot reach an element, e.g. off-viewport chrome)."""
    page.evaluate(
        """(sel) => { var el = document.querySelector(sel);
             if (el && typeof el.click === 'function') el.click();
             else throw new Error('no element for ' + sel); }""",
        selector)


def _boot_den_page(browser_obj, server, width, height, fail_state=None):
    """Load the real index.html, mock the API, toggle Team Den, pick the
    project in the rail — the state just before a user clicks a channel row.
    The rail tile only appears once fetchProjects rides the 10-tick poll
    (~12s), exactly like a real first load. ``fail_state`` (see
    _make_route_handler) injects the HTTP-level open failure."""
    context = browser_obj.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    api_log = []
    page_errors = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.route("**/api/**", _make_route_handler(api_log, fail_state=fail_state))
    page.goto(server + "/index.html", wait_until="load")
    page.wait_for_timeout(1200)
    try:
        page.click("#layoutModeToggleBtn", timeout=5000)
    except Exception:
        _dispatch_click(page, "#layoutModeToggleBtn")
    page.wait_for_function(
        "() => document.documentElement.getAttribute('data-layout') === 'team-den'",
        timeout=8000)
    rail_sel = '[data-rail-project="%s"]' % PID
    try:
        page.wait_for_selector(rail_sel, state="attached", timeout=25000)
    except Exception:
        pytest.fail("rail tile for %s never appeared at %dx%d (layout=%s); "
                    "projects mock or rail rendering is broken"
                    % (PID, width, height,
                       page.evaluate("document.documentElement.getAttribute('data-layout')")))
    # Mobile (<=820px, wp-06a.25): #projectRail is an off-canvas drawer
    # (visibility: hidden) until opened via the bottom-bar Projects toggle.
    opened_rail_drawer = False
    try:
        if not page.is_visible(rail_sel) and page.is_visible('[data-rail-toggle="1"]'):
            page.click('[data-rail-toggle="1"]', timeout=3000)
            page.wait_for_selector(rail_sel, state="visible", timeout=5000)
            opened_rail_drawer = True
    except Exception:
        pass
    try:
        page.click(rail_sel, timeout=5000)
    except Exception:
        _dispatch_click(page, rail_sel)
    if opened_rail_drawer:
        try:
            page.evaluate(
                """() => {
                    var app = document.getElementById('appRoot');
                    var bd = document.getElementById('railDrawerBackdrop');
                    if (app && app.classList.contains('rail-drawer-open') && bd) bd.click();
                }"""
            )
        except Exception:
            pass
    page.wait_for_timeout(1200)
    return context, page, api_log, page_errors


def _row_selector(cid):
    return '#tdChannelsSection [data-channel-id="%s"]' % cid


def _wait_row_attached(page, cid, timeout=15000):
    sel = _row_selector(cid)
    page.wait_for_selector(sel, state="attached", timeout=timeout)
    return sel


def _click_row(page, cid, what):
    """Real click on a visible channel row. On mobile the sidebar can be
    off-canvas (row 'visible' to Playwright but outside the viewport); open
    the real expand button and retry once. Failure is loud, with geometry."""
    sel = _wait_row_attached(page, cid)
    try:
        page.click(sel, timeout=6000)
        return
    except Exception:
        pass
    # Off-canvas sidebar: click the real expand button, then retry.
    try:
        if page.is_visible("#expandSidebarBtn"):
            page.click("#expandSidebarBtn", timeout=3000)
            page.wait_for_timeout(700)
    except Exception:
        pass
    try:
        page.click(sel, timeout=6000)
    except Exception:
        diag = page.evaluate(
            """(sel) => { var el = document.querySelector(sel);
                if (!el) return '(row gone)';
                var r = el.getBoundingClientRect();
                return JSON.stringify({rect: r.toJSON(),
                    sidebarCollapsed: document.getElementById('appRoot')
                        ? document.getElementById('appRoot').classList.contains('sidebar-collapsed') : null,
                    bodyMobileSidebarOpen: document.body.classList.contains('mobile-sidebar-open')});
            }""", sel)
        pytest.fail("%s: row click never landed. Geometry: %s" % (what, diag))


def _view_diag(page):
    return page.evaluate(
        """(function(){
            var v = document.getElementById('tdChannelsView');
            if (!v) return '(no view)';
            return JSON.stringify({
                active: v.getAttribute('data-tdch-active'),
                inlineDisplay: v.style.display,
                computedDisplay: window.getComputedStyle(v).display,
                rectH: Math.round(v.getBoundingClientRect().height),
                headerLen: (document.getElementById('tdchViewHeaderSlot')||{innerHTML:''}).innerHTML.length,
                timelineLen: (document.getElementById('tdchViewTimelineSlot')||{innerHTML:''}).innerHTML.length,
                handleActive: window._wolfedenTeamDenChannelsMount
                    ? window._wolfedenTeamDenChannelsMount.getActiveChannelId() : '(no handle)'
            });
        })()""")


def _assert_view_active(page, timeout=6000, what="channel view"):
    """Wait for the pane to actually open; on timeout fail with diagnostics."""
    try:
        page.wait_for_function(
            """() => { var v = document.getElementById('tdChannelsView');
                   return v && v.getAttribute('data-tdch-active') === 'true'; }""",
            timeout=timeout)
    except Exception:
        pytest.fail("%s did not open after the click. Diagnostics: %s"
                    % (what, _view_diag(page)))


def _assert_view_inactive(page, timeout=4000, what="channel view close"):
    try:
        page.wait_for_function(
            """() => { var v = document.getElementById('tdChannelsView');
                   return v && v.getAttribute('data-tdch-active') === 'false'; }""",
            timeout=timeout)
    except Exception:
        pytest.fail("%s did not close. Diagnostics: %s" % (what, _view_diag(page)))


def _timeline_text(page):
    return page.evaluate(
        "(document.getElementById('tdchViewTimelineSlot')||{textContent:''}).textContent")


def _header_text(page):
    return page.evaluate(
        "(document.getElementById('tdchViewHeaderSlot')||{textContent:''}).textContent")


def _wait_timeline_contains(page, needle, timeout=6000, what="timeline"):
    """Wait until the timeline actually shows ``needle``.

    A channel switch must NOT assert immediately after ``_assert_view_active``:
    when the view was already open, that attribute is already "true" and the
    assert passes instantly — while the new channel's messages fetch (route
    interception round trip) is still in flight. renderView fills header and
    timeline in the same pass after the fetch resolves, so waiting on the
    timeline text is the reliable "switch completed" signal.
    """
    try:
        page.wait_for_function(
            """(needle) => { var t = document.getElementById('tdchViewTimelineSlot');
                   return t && t.textContent.indexOf(needle) !== -1; }""",
            arg=needle, timeout=timeout)
    except Exception:
        pytest.fail("%s: %r never appeared. Timeline now: %r | view: %s"
                    % (what, needle, _timeline_text(page)[:200], _view_diag(page)))


def _wait_header_contains(page, needle, timeout=6000, what="header"):
    """Same wait semantics as _wait_timeline_contains, for the channel header."""
    try:
        page.wait_for_function(
            """(needle) => { var h = document.getElementById('tdchViewHeaderSlot');
                   return h && h.textContent.indexOf(needle) !== -1; }""",
            arg=needle, timeout=timeout)
    except Exception:
        pytest.fail("%s: %r never appeared. Header now: %r | view: %s"
                    % (what, needle, _header_text(page)[:200], _view_diag(page)))


def _wait_error_panel(page, what, timeout=6000):
    """Wait for the in-pane open-failure panel (wp-m2a.8 MUST FIX).

    Returns the visible panel locator. Fails loudly with the same geometry
    diagnostics as the other wait helpers — an absent panel is the silent
    no-op this regression is about, so it must never pass quietly."""
    sel = '[data-tdch-view-error="true"]'
    try:
        page.wait_for_selector(sel, state="visible", timeout=timeout)
    except Exception:
        pytest.fail("%s: visible error panel (%s) never appeared. "
                    "Timeline now: %r | view: %s"
                    % (what, sel, _timeline_text(page)[:200], _view_diag(page)))
    return page.locator(sel).first


def _assert_error_panel_gone(page, what):
    count = page.locator('[data-tdch-view-error="true"]').count()
    assert count == 0, \
        "%s: error panel still in the DOM (count=%d) — retry success must clear it. Timeline: %r" \
        % (what, count, _timeline_text(page)[:200])


def _live_row_class(page, cid):
    """The sidebar re-renders on every emit/pulse; always read the LIVE row."""
    return page.evaluate(
        """(sel) => { var r = document.querySelector(sel);
             return r ? (r.getAttribute('class') || '') : '(row gone)'; }""",
        _row_selector(cid))


def _poll_api_log(page, api_log, needle, timeout_ms=4000):
    """True when ``needle`` shows up in api_log within timeout_ms.

    Polls with ``page.wait_for_timeout`` — NOT ``time.sleep``: in the sync
    API a raw sleep blocks the greenlet hub, so pending ``page.route``
    handlers never run and intercepted requests (the read POST at click
    +400ms) stall in the driver queue unseen. Every wait must yield.
    """
    elapsed = 0
    step = 100
    while elapsed < timeout_ms:
        if any(needle in c for c in api_log):
            return True
        page.wait_for_timeout(step)
        elapsed += step
    return any(needle in c for c in api_log)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_channel_row_click_opens_conversation_desktop(browser, den_server):
    """Real rendered entrypoint, 1440x900: visible row click (and keyboard)
    opens the conversation; poll pulses keep it; normal chat still works."""
    context, page, api_log, page_errors = _boot_den_page(browser, den_server, 1440, 900)
    try:
        # --- the CEO regression itself: click a visible channel row ---------
        api_log.clear()
        _click_row(page, CID_GENERAL, "desktop first open")
        _assert_view_active(page, what="channel view after row click")

        # Pane really rendered the conversation, not just an attribute flip.
        assert page.evaluate(
            "() => { var v = document.getElementById('tdChannelsView');"
            " var cs = window.getComputedStyle(v);"
            " return cs.display !== 'none' && v.getBoundingClientRect().height > 0; }"
        ), "view is still hidden/zero-sized after open"
        _wait_timeline_contains(page, "hello general", what="first open timeline")
        _wait_header_contains(page, "General", what="first open header")
        assert "is-active" in _live_row_class(page, CID_GENERAL), \
            "clicked row lost its active highlight (live class=%r)" % _live_row_class(page, CID_GENERAL)

        # The debounced read confirmation must fire (openChannel success path).
        assert _poll_api_log(page, api_log, "/read"), \
            "no debounced read POST after a successful open"

        # --- channel-to-channel switch --------------------------------------
        _click_row(page, CID_OPS, "desktop switch to Ops Pulse")
        _assert_view_active(page, what="channel view after switching to Ops Pulse")
        _wait_timeline_contains(page, "ops pulse one", what="switch to Ops Pulse")

        # --- keyboard path: focus the row button, press Enter ----------------
        sel_dep = _wait_row_attached(page, CID_DEPLOYS)
        page.focus(sel_dep)
        page.keyboard.press("Enter")
        _assert_view_active(page, what="channel view after keyboard Enter on a row")
        _wait_header_contains(page, "Deploys", what="keyboard activation on Deploys")

        # --- selection survives the 1.2s poll pulses -------------------------
        page.wait_for_timeout(3200)
        assert page.evaluate(
            """() => { var v = document.getElementById('tdChannelsView');
                   return v && v.getAttribute('data-tdch-active') === 'true'; }"""
        ), "view closed itself during poll pulses (selection not preserved)"
        assert "Deploys" in _header_text(page), \
            "selection changed during poll pulses"

        # --- normal chat: clicking a session row yields the Threads surface --
        session_list = page.query_selector("#sessionList")
        assert session_list is not None, "#sessionList missing from the real UI"
        try:
            page.click("#sessionList .session-item", timeout=4000)
        except Exception:
            _dispatch_click(page, "#sessionList .session-item")
        _assert_view_inactive(page, what="channel view after session click")
        col = page.evaluate(
            """() => { var c = document.querySelector('.thread-col');
                   return c ? window.getComputedStyle(c).display : '(none)'; }""")
        assert col != "none", \
            "Threads surface (.thread-col) was not restored after closing the view"

        # --- re-opening still works after a close (hide/restore idempotence) --
        _click_row(page, CID_GENERAL, "desktop re-open after session click")
        _assert_view_active(page, what="channel view on re-open after session click")
        _wait_timeline_contains(page, "hello general", what="re-open timeline")

        assert not page_errors, "page errors during the desktop flow: %s" % page_errors[:5]
    finally:
        context.close()


def test_channel_row_click_opens_conversation_mobile(browser, den_server):
    """Real rendered entrypoint at 390x844: the visible row click opens the
    conversation on the mobile layout (sidebar may need the expand button)."""
    context, page, api_log, page_errors = _boot_den_page(browser, den_server, 390, 844)
    try:
        _click_row(page, CID_GENERAL, "mobile open")
        _assert_view_active(page, what="channel view after mobile row click")
        _wait_timeline_contains(page, "hello general", what="mobile open timeline")
        assert not page_errors, "page errors during the mobile flow: %s" % page_errors[:5]
    finally:
        context.close()


def test_channel_open_failure_shows_error_and_retry_desktop(browser, den_server):
    """wp-m2a.8 MUST FIX, 1440x900: when opening an existing channel fails at
    the HTTP level, the pane must show a visible, accessible error + retry
    (role="alert" panel, real button) instead of a silent blank timeline;
    poll pulses must not take it over; retry success clears it; normal chat
    navigation still works."""
    fail_state = {"cid": CID_GENERAL, "status": 500, "error": "simulated outage"}
    context, page, api_log, page_errors = _boot_den_page(
        browser, den_server, 1440, 900, fail_state=fail_state)
    try:
        # --- failed open: pane activates on a visible error panel -----------
        _click_row(page, CID_GENERAL, "desktop failed open")
        _assert_view_active(page, what="pane after failed open")
        _wait_header_contains(page, "General", what="failed open header")
        panel = _wait_error_panel(page, what="desktop failed open")

        # Accessible: a real alert role and a real focusable retry button.
        assert panel.get_attribute("role") == "alert", \
            "error panel is not an accessible alert (role=%r)" % panel.get_attribute("role")
        retry = panel.locator("[data-tdch-retry-channel]")
        assert retry.count() == 1, "retry button missing from the error panel"
        retry.wait_for(state="visible", timeout=3000)
        assert retry.is_enabled(), "retry button is not enabled"
        assert "simulated outage" in panel.inner_text(), \
            "the failure detail is not shown to the user (panel text: %r)" % panel.inner_text()[:200]

        # --- no stale-poll takeover: 1.2s pulses keep panel + selection -----
        page.wait_for_timeout(3200)
        assert page.locator('[data-tdch-view-error="true"]').count() == 1, \
            "error panel vanished during poll pulses"
        _assert_view_active(page, what="pane during poll pulses")

        # --- retry success: error clears, timeline loads ---------------------
        fail_state["cid"] = ""
        retry.click(timeout=5000)
        _wait_timeline_contains(page, "hello general", what="retry success timeline")
        _assert_error_panel_gone(page, "after a successful retry")

        # --- normal chat preserved: session row closes the view -------------
        try:
            page.click("#sessionList .session-item", timeout=4000)
        except Exception:
            _dispatch_click(page, "#sessionList .session-item")
        _assert_view_inactive(page, what="channel view after session click")
        col = page.evaluate(
            """() => { var c = document.querySelector('.thread-col');
                   return c ? window.getComputedStyle(c).display : '(none)'; }""")
        assert col != "none", \
            "Threads surface (.thread-col) was not restored after closing the view"

        assert not page_errors, "page errors during the desktop failure/recovery flow: %s" % page_errors[:5]
    finally:
        context.close()


def test_channel_open_failure_shows_error_and_retry_mobile(browser, den_server):
    """wp-m2a.8 MUST FIX at 390x844: the same visible error + retry contract
    on the mobile layout (off-canvas sidebar expand to click the row, then
    the in-pane retry button recovers once the mock flips to success)."""
    fail_state = {"cid": CID_GENERAL, "status": 500, "error": "simulated outage"}
    context, page, api_log, page_errors = _boot_den_page(
        browser, den_server, 390, 844, fail_state=fail_state)
    try:
        _click_row(page, CID_GENERAL, "mobile failed open")
        _assert_view_active(page, what="pane after mobile failed open")
        panel = _wait_error_panel(page, what="mobile failed open")
        assert panel.get_attribute("role") == "alert", \
            "error panel is not an accessible alert (role=%r)" % panel.get_attribute("role")
        retry = panel.locator("[data-tdch-retry-channel]")
        retry.wait_for(state="visible", timeout=3000)

        # Retry on mobile: the pane (and its retry button) is the surface.
        fail_state["cid"] = ""
        retry.click(timeout=5000)
        _wait_timeline_contains(page, "hello general", what="mobile retry success timeline")
        _assert_error_panel_gone(page, "after a successful mobile retry")

        assert not page_errors, "page errors during the mobile failure/recovery flow: %s" % page_errors[:5]
    finally:
        context.close()


def test_channel_open_promise_rejection_shows_error_and_retry_desktop(browser, den_server):
    """wp-m2a.8 MUST FIX (promise-rejection branch), 1440x900: requestJson
    never rejects on the network (fetch failures resolve as network_error,
    JSON parse failures resolve too), so a rejection can only come from an
    internal throw — exactly the shape of the original CEO-regression bug
    (the timer throw landed in openChannel's success path AFTER its
    synchronous activeChannelId assignment). Stub the controller's
    openChannel to reject the same way, for one click only:

      * the pane must still open on the visible, accessible error + retry
        panel (selectChannel's catch records it, the activation guard runs);
      * the corrected console guard must trace it (console is an object —
        the old `typeof w.console === "function"` check never fired);
      * retry (stub disarmed) must clear the error and load the timeline."""
    context, page, api_log, page_errors = _boot_den_page(browser, den_server, 1440, 900)
    console_msgs = []
    page.on("console", lambda msg: console_msgs.append(msg.text))
    try:
        _wait_row_attached(page, CID_GENERAL)
        # One-shot rejection stub on the LIVE controller (the same object the
        # mount closure calls). The real openChannel runs first — so the sync
        # activeChannelId assignment, messages and read POST all happen — and
        # the outcome is then replaced by a rejection, faithfully mimicking an
        # internal throw after the assignment. __rejectNext is consumed by the
        # first call, so the retry exercises the unstubbed path.
        page.evaluate(
            """() => {
                var m = window._wolfedenTeamDenChannelsMount;
                var c = m.controller;
                var orig = c.openChannel;
                c.openChannel = function (cid) {
                    var p = orig.call(c, cid);
                    if (c.openChannel.__rejectNext) {
                        c.openChannel.__rejectNext = false;
                        return p.then(function () {
                            throw new Error("simulated internal rejection");
                        });
                    }
                    return p;
                };
                c.openChannel.__rejectNext = true;
            }""")

        _click_row(page, CID_GENERAL, "desktop rejected open")
        _assert_view_active(page, what="pane after rejected open")
        panel = _wait_error_panel(page, what="desktop rejected open")
        assert panel.get_attribute("role") == "alert", \
            "error panel is not an accessible alert (role=%r)" % panel.get_attribute("role")
        assert "simulated internal rejection" in panel.inner_text(), \
            "the rejection detail is not shown (panel text: %r)" % panel.inner_text()[:200]

        # The console trace proves the corrected guard fires (recordOpenFailure).
        assert any("[tdch] channel open failed" in t for t in console_msgs), \
            "no console trace for the rejected open (console is an object — " \
            "the old typeof === 'function' guard was dead code). msgs: %r" % console_msgs[:5]

        retry = panel.locator("[data-tdch-retry-channel]")
        retry.wait_for(state="visible", timeout=3000)
        retry.click(timeout=5000)
        _wait_timeline_contains(page, "hello general", what="rejection retry timeline")
        _assert_error_panel_gone(page, "after rejection retry success")

        assert not page_errors, \
            "page errors during the desktop rejection flow: %s" % page_errors[:5]
    finally:
        context.close()


def test_team_den_shares_single_events_sse_stream_desktop(browser, den_server):
    """Regression: Team Den channels must reuse index.html's single /api/events
    EventSource instead of opening a second SSE connection per tab (which
    exhausted Edge/Chromium's 6-connection HTTP/1.1 pool across 2 tabs)."""
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_init_script(
        """(() => {
            const Native = window.EventSource;
            if (!Native) return;
            window.__eventsSources = [];
            class TrackedEventSource extends Native {
                constructor(url, initDict) {
                    super(url, initDict);
                    try {
                        if (String(url).includes("/api/events")) {
                            window.__eventsSources.push(this);
                        }
                    } catch (_) {}
                }
            }
            window.EventSource = TrackedEventSource;
        })();"""
    )
    page = context.new_page()
    api_log = []
    page_errors = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.route("**/api/**", _make_route_handler(api_log))
    try:
        page.goto(den_server + "/index.html", wait_until="load")
        page.wait_for_timeout(1200)
        try:
            page.click("#layoutModeToggleBtn", timeout=5000)
        except Exception:
            _dispatch_click(page, "#layoutModeToggleBtn")
        page.wait_for_function(
            "() => document.documentElement.getAttribute('data-layout') === 'team-den'",
            timeout=8000)
        page.wait_for_selector('[data-rail-project="%s"]' % PID, timeout=25000)
        try:
            page.click('[data-rail-project="%s"]' % PID, timeout=5000)
        except Exception:
            _dispatch_click(page, '[data-rail-project="%s"]' % PID)
        page.wait_for_timeout(1200)

        _click_row(page, CID_GENERAL, "desktop shared SSE stream")
        _wait_timeline_contains(page, "hello general", what="initial general timeline")

        es_info = page.evaluate(
            """() => ({
                count: (window.__eventsSources || []).length,
                urls: (window.__eventsSources || []).map(es => String(es.url || ""))
            })"""
        )
        assert es_info["count"] == 1, \
            "expected exactly 1 /api/events EventSource after Team Den activation, got %r" % es_info

        page.evaluate(
            """(args) => {
                const es = window.__eventsSources[0];
                const payload = JSON.stringify({
                    project_id: args.pid,
                    channel_id: args.cid,
                    message: {
                        id: "g-sse-1",
                        seq: 9,
                        ts: "2026-12-23T09:05:00Z",
                        kind: "note",
                        body: "shared sse live update",
                        author: { kind: "agent", handle: "rook", display_name: "Rook" },
                        meta: {},
                        reactions: []
                    }
                });
                es.dispatchEvent(new MessageEvent("channel_message", { data: payload }));
            }""",
            {"pid": PID, "cid": CID_GENERAL},
        )
        _wait_timeline_contains(page, "shared sse live update", what="shared SSE live update")

        assert not page_errors, \
            "page errors during shared SSE stream test: %s" % page_errors[:5]
    finally:
        context.close()