"""Hermetic browser (Playwright) regression tests for wp-ew5.2 "Attachment Story".

Approach
--------
A minimal static fixture page is written to a pytest temp dir and served over
127.0.0.1 on an ephemeral port (``http.server``, quiet handler). The page
loads the real ``packages/wolfeden/js/bead-attachments.js`` and replaces
``window.fetch`` with an in-page mock, so:

* no live WolfeDen server, no :4100, no real API and no live home state;
* the module runs its real controller (injected styles, popover, modal,
  toast, document-level event delegation) against fixture data;
* every API surface the module touches is stubbed: the bead GET (refresh),
  the bead list GET (picker), the attachment content GET (preview) and the
  attachment POST (attach flow), including 403 fence bodies.

Coverage
--------
1. Story / gallery layout at desktop (1440), iPad (768) and iPhone (390):
   the progression story renders oldest-first with no ``reversed`` on the
   ``<ol>``, the gallery grid + filter pills render, no horizontal overflow
   at any width, and the mobile touch-target minimums hold.
2. Preview controls: HTML attachments open in a hard-sandboxed iframe
   (``sandbox="allow-scripts"``, no same-origin), image attachments render
   as blob URLs, the modal stays inside the viewport, Escape closes it.
   wp-ew5.4 adds: the prominent Documents & Reports section (count badge,
   format/kind/stage pills, Preview + Full Screen actions) and the preview
   modal's Full-Screen toggle (100vw x 100vh, aria-pressed, Escape exits
   full-screen before closing, state resets on close).
3. Attach controls: the chat-card attach button opens the bead picker
   (bottom sheet on phones), the mocked bead list renders, search filters
   it, and a successful pick POSTs, toasts and updates the count pills on
   both the kanban bead card and the preview deck's ``.bead-pretty-meta``
   (the deck button's pill row is a sibling, found via the closest
   ``.bead-pretty`` — the wp-ew5.2 review fix).
4. Fence wording in the live UI: a 403 ``demo_mode`` body reads as a
   demo-mode refusal (never "your session"), and ``pup_forbidden`` never
   contradicts the fence with "may attach".

Skipped when the ``playwright`` package or its Chromium browser is absent;
the skip reason carries the exact launch error.
"""
from __future__ import annotations

import functools
import http.server
import os
import pathlib
import shutil
import threading

import pytest

pytest.importorskip("playwright")

from playwright.sync_api import sync_playwright  # noqa: E402

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
MODULE_JS = REPO_ROOT / "packages" / "wolfeden" / "js" / "bead-attachments.js"

VIEWPORTS = (
    ("desktop", 1440, 900),
    ("ipad", 768, 1024),
    ("iphone", 390, 844),
)

# ---------------------------------------------------------------------------
# Static fixture page (mocked API; the real module JS is copied next to it)
# ---------------------------------------------------------------------------

FIXTURE_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ba browser fixture</title>
<style>
  /* Minimal app-like chrome so the overflow checks are meaningful. */
  html, body { margin: 0; padding: 0; }
  body { background: #101014; color: #e6e6e6; font-family: system-ui, sans-serif; }
  .fixture-wrap { max-width: 1100px; margin: 0 auto; padding: 12px;
                  display: flex; flex-direction: column; gap: 14px; }
  .fixture-box { border: 1px solid rgba(127,127,127,.35); border-radius: 10px; padding: 10px; }
  .bead-context-row { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; font-size: 11px; }
  .bead-pretty-head { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .bead-pretty-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
  .bead-pretty-actions { margin-left: auto; }
  .bead-pretty-title { font-weight: 600; margin-top: 6px; }
</style>
</head>
<body>
<select id="beadsProjectSelect" hidden>
  <option value="p1" selected>p1</option>
</select>
<div class="fixture-wrap">
  <div class="fixture-box" id="deck-box">
    <div class="bead-pretty">
      <div class="bead-pretty-head">
        <div class="bead-pretty-meta" id="deck-meta"><span>wp-1</span></div>
        <div class="bead-pretty-actions">
          <button type="button" class="bead-deck-open-btn" data-bead-deck-open="wp-1">Open Show Page &rarr;</button>
        </div>
      </div>
      <div class="bead-pretty-title">Attachment story fixture bead</div>
    </div>
  </div>
  <div class="fixture-box" id="card-box">
    <div class="bead-card" data-bead-id="wp-1">
      <div class="bead-context-row" id="kanban-row"><span>wp-1</span></div>
    </div>
  </div>
  <div class="fixture-box" id="chat-box">
    <div class="html-report-card">
      <span class="html-report-head-right" id="chat-attach-slot"></span>
    </div>
  </div>
  <div id="show-slot"></div>
</div>
<script>
/* --- in-page API mock (installed before the module script) --- */
window.__baMockCalls = [];
window.__baMockConfig = {
  postStatus: 201,
  postBody: { ok: true, created: true, attachment: {
    id: "att-new", title: "Weekly report.html", kind: "report", stage: "build",
    mime_type: "text/html", size_bytes: 2048, created_at: "2026-12-22T10:00:00Z",
    author: { handle: "torin", kind: "human" } } },
  refreshCount: 2,
};
window.__baFixtureStory = [
  { id: "e1", event_type: "created", stage: "scoping", title: "Bead created",
    ts: "2026-12-19T09:00:00Z", summary: "Filed by the manager.",
    author: { handle: "torin", kind: "human" } },
  { id: "e2", event_type: "status", stage: "build", title: "Moved to build",
    ts: "2026-12-20T09:30:00Z", author: { handle: "wolves", kind: "agent" } },
  { id: "e3", event_type: "attachment", stage: "review", title: "Weekly report",
    ts: "2026-12-21T10:00:00Z", attachment_id: "att-html",
    author: { handle: "wolves", kind: "agent" } },
];
window.fetch = function (url, init) {
  var u = String(url);
  var method = (init && init.method) || "GET";
  window.__baMockCalls.push({ url: u, method: method });
  function jsonRes(body, status) {
    return Promise.resolve(new Response(JSON.stringify(body), {
      status: status || 200,
      headers: { "Content-Type": "application/json" }
    }));
  }
  var qi = u.indexOf("?");
  var base = qi === -1 ? u : u.slice(0, qi);
  if (method === "POST" && base.indexOf("/api/beads/") === 0 && base.indexOf("/attachments") !== -1) {
    return jsonRes(window.__baMockConfig.postBody, window.__baMockConfig.postStatus);
  }
  if (method === "GET" && u.indexOf("/api/beads?") === 0) {
    // no WolfeDenAsyncUX adapter in the fixture: apiFetchJson puts the raw
    // parsed body in res.data, and the module reads res.data.beads directly.
    return jsonRes({ ok: true, beads: [
      { id: "wp-1", title: "Attachment story fixture", status: "open", _project_id: "p1" },
      { id: "wp-2", title: "Target bead", status: "open", _project_id: "p1" },
      { id: "wp-3", title: "Another bead", status: "in_progress", _project_id: "p1" }
    ] });
  }
  if (method === "GET" && base.indexOf("/content") !== -1) {
    var parts = base.split("/");
    var aid = parts[parts.length - 2];
    if (aid === "att-html") {
      return Promise.resolve(new Response("<h1>Weekly</h1><p>Sandboxed report.</p>",
        { status: 200, headers: { "Content-Type": "text/html" } }));
    }
    if (aid === "att-img") {
      // real 1x1 transparent PNG so the preview <img> decodes cleanly
      var b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
      var bin = atob(b64);
      var png = new Uint8Array(bin.length);
      for (var j = 0; j < bin.length; j++) png[j] = bin.charCodeAt(j);
      return Promise.resolve(new Response(png,
        { status: 200, headers: { "Content-Type": "image/png" } }));
    }
    return jsonRes({ ok: false, error: "attachment not found" }, 404);
  }
  if (method === "GET" && base.indexOf("/api/beads/") === 0) {
    var n = window.__baMockConfig.refreshCount;
    var atts = [];
    for (var i = 0; i < n; i++) {
      atts.push({ id: "att-r" + i, kind: "report", stage: "build", title: "Refreshed " + i,
        mime_type: "text/html", size_bytes: 1024, created_at: "2026-12-22T09:00:00Z",
        author: { handle: "torin", kind: "human" } });
    }
    // refreshBead reads res.data.bead.wolfeden (res.data = the raw body here),
    // so bead sits at the top level of the JSON body.
    return jsonRes({ ok: true, project_id: "p1", bead: {
      id: "wp-1", _project_id: "p1",
      wolfeden: { attachment_count: n, attachments: atts, story: window.__baFixtureStory } } });
  }
  return jsonRes({ ok: false, error: "unmocked: " + u }, 404);
};
</script>
<script src="/bead-attachments.js"></script>
<script>
/* --- render the fixture surfaces through the real module builders --- */
(function () {
  var ba = window.WolfeDenBeadAttachments;
  var BEAD = {
    id: "wp-1", title: "Attachment story fixture", _project_id: "p1",
    wolfeden: {
      attachment_count: 2,
      attachments: [
        { id: "att-html", kind: "report", stage: "build", title: "Weekly report",
          mime_type: "text/html", size_bytes: 2048, created_at: "2026-12-20T09:00:00Z",
          author: { handle: "torin", kind: "human" } },
        { id: "att-img", kind: "screenshot", stage: "review", title: "Phone shot",
          mime_type: "image/png", size_bytes: 4096, created_at: "2026-12-21T09:00:00Z",
          author: { handle: "wolves", kind: "agent" } }
      ],
      story: window.__baFixtureStory
    }
  };
  /* pills as index.html's hooks pre-render them on card + deck summary */
  document.getElementById("kanban-row").insertAdjacentHTML("beforeend", ba.countPillHtml(BEAD));
  document.getElementById("deck-meta").insertAdjacentHTML("beforeend", ba.countPillHtml(BEAD));
  document.getElementById("chat-attach-slot").innerHTML =
    ba.chatCardAttachHtml("card-1", "<h1>Weekly report</h1><p>Body text.</p>", "html", false);
  document.getElementById("show-slot").innerHTML = ba.beadShowHtml(BEAD, BEAD.wolfeden, "wp-1");
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Fixtures: static server, browser, pages
# ---------------------------------------------------------------------------


def _cache_has_chromium(path_str) -> bool:
    """True when ``path_str`` is a browser cache that actually holds chromium."""
    if not path_str:
        return False
    try:
        return any(c.is_dir() and c.name.startswith("chromium")
                   for c in pathlib.Path(path_str).iterdir())
    except OSError:
        return False


def _real_profile_ms_playwright() -> str:
    """The per-user ms-playwright cache under the *real* OS profile.

    The Gate0 test sandbox redirects LOCALAPPDATA/USERPROFILE into a
    throwaway temp dir, so env vars alone can point at an empty mirror.
    CSIDL_PROFILE (same trick as tests/_isolation.py) returns the true
    Windows profile directory regardless of env redirection.
    """
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(260)
        # CSIDL_PROFILE = 0x0028 — real user profile dir, ignores env vars
        if (ctypes.windll.shell32.SHGetFolderPathW(None, 0x0028, None, 0, buf) == 0
                and buf.value):
            return str(pathlib.Path(buf.value) / "AppData" / "Local" / "ms-playwright")
    except Exception:
        pass
    return ""


def _ensure_browsers_path():
    """Set PLAYWRIGHT_BROWSERS_PATH explicitly (wp-ew5.2 test convention).

    Keeps an inherited value only when it actually resolves to a browser
    cache; otherwise points the variable at the first candidate that holds
    a chromium directory: %LOCALAPPDATA%\\ms-playwright, then the real OS
    profile's AppData\\Local\\ms-playwright (sandbox-safe). When no
    candidate has chromium the variable is left untouched and the launch
    error surfaces verbatim in the skip reason.
    """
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
    def log_message(self, fmt, *args):  # silence per-request stderr noise
        pass


@pytest.fixture(scope="module")
def ba_server(tmp_path_factory):
    """Serve the fixture page + the real module JS from a temp dir."""
    root = tmp_path_factory.mktemp("ba-browser-site")
    shutil.copyfile(MODULE_JS, root / "bead-attachments.js")
    (root / "index.html").write_text(FIXTURE_HTML, encoding="utf-8", newline="\n")
    handler = functools.partial(_QuietHandler, directory=str(root))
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
        b = pw.chromium.launch()
    except Exception as exc:  # missing browser / blocked binary: skip, loudly
        pw.stop()
        pytest.skip("chromium unavailable: %s" % exc)
    try:
        yield b
    finally:
        b.close()
        pw.stop()


def _open_page(browser_obj, server, width, height):
    context = browser_obj.new_context(viewport={"width": width, "height": height})
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(server + "/index.html")
    page.wait_for_function(
        "() => window.WolfeDenBeadAttachments && window.WolfeDenBeadAttachments.isInitialized()"
    )
    return context, page, errors


@pytest.fixture(params=VIEWPORTS, ids=[v[0] for v in VIEWPORTS])
def ba_page(request, browser, ba_server):
    """Fixture page at each viewport; fails the test on any page error."""
    _name, w, h = request.param
    context, page, errors = _open_page(browser, ba_server, w, h)
    yield page
    context.close()
    assert not errors, "uncaught page errors: %s" % errors


@pytest.fixture()
def desktop_page(browser, ba_server):
    context, page, errors = _open_page(browser, ba_server, 1440, 900)
    yield page
    context.close()
    assert not errors, "uncaught page errors: %s" % errors


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _assert_no_h_overflow(page):
    metrics = page.evaluate(
        """() => ({
            doc: document.documentElement.scrollWidth,
            body: document.body.scrollWidth,
            vw: window.innerWidth,
        })"""
    )
    assert metrics["doc"] <= metrics["vw"] + 1, "document overflows viewport: %s" % metrics
    assert metrics["body"] <= metrics["vw"] + 1, "body overflows viewport: %s" % metrics


def _open_picker(page):
    page.locator(".ba-attach-btn").click()
    rows = page.locator(".ba-pop-row")
    rows.first.wait_for(timeout=5000)
    return rows


# ---------------------------------------------------------------------------
# 1. Story / gallery layout at all three viewports
# ---------------------------------------------------------------------------


def test_story_layout_and_overflow(ba_page):
    page = ba_page
    story = page.locator("ol.ba-story")
    assert story.count() == 1
    assert story.get_attribute("reversed") is None, "ascending story must not be reversed"
    items = page.locator("ol.ba-story > li.ba-story-item")
    assert items.count() == 3
    ids = [items.nth(i).get_attribute("data-ba-story-item") for i in range(items.count())]
    assert ids == ["e1", "e2", "e3"], "story must render oldest-first (ascending)"
    _assert_no_h_overflow(page)


def test_gallery_and_attach_controls(ba_page):
    page = ba_page
    vw = page.viewport_size["width"]
    # gallery grid + counts
    assert page.locator(".ba-grid .ba-card").count() == 2
    assert page.locator(".ba-gallery-count").first.inner_text().startswith("2 attachment")
    # filter pills: All + 2 kinds, All + 2 stages
    assert page.locator("[data-ba-filter-kind]").count() == 3
    assert page.locator("[data-ba-filter-stage]").count() == 3
    # upload + refresh controls
    upload = page.locator("[data-ba-upload-btn]")
    assert upload.is_visible()
    assert not upload.is_disabled()
    assert page.locator("[data-ba-refresh]").first.is_visible()
    # count pills pre-rendered on the kanban card + preview deck + head
    assert page.locator("#kanban-row .ba-count-pill .ba-count-n").inner_text() == "2"
    assert page.locator("#deck-meta .ba-count-pill .ba-count-n").inner_text() == "2"
    assert page.locator('[data-ba-head-count="wp-1"]').inner_text() == "2"
    # chat-card attach button present (label hides on phones, button stays)
    assert page.locator(".ba-attach-btn").is_visible()
    if vw <= 640:
        # mobile touch-target minimums from the module's <=640px media query
        pill_box = page.locator(".ba-pill").first.bounding_box()
        assert pill_box and pill_box["height"] >= 30, "pill touch target too small: %s" % pill_box
        up_box = upload.bounding_box()
        assert up_box and up_box["height"] >= 32, "upload button too small: %s" % up_box
    _assert_no_h_overflow(page)


# ---------------------------------------------------------------------------
# 2. Preview controls
# ---------------------------------------------------------------------------


def test_preview_modal_and_sandbox(ba_page):
    page = ba_page
    vw = page.viewport_size["width"]
    modal = page.locator(".ba-modal")
    # HTML attachment -> hard-sandboxed iframe (content load is async: wait)
    page.locator('.ba-card[data-ba-att="att-html"] .ba-card-main').click()
    modal.wait_for(state="visible", timeout=5000)
    iframe = page.locator(".ba-modal-body iframe")
    iframe.wait_for(state="visible", timeout=5000)
    assert iframe.count() == 1
    assert iframe.get_attribute("sandbox") == "allow-scripts"
    assert iframe.get_attribute("referrerpolicy") == "no-referrer"
    srcdoc = iframe.get_attribute("srcdoc") or ""
    assert "Sandboxed report." in srcdoc
    status = page.locator("[data-ba-modal-status]")
    status.wait_for(state="visible", timeout=5000)
    assert "sandboxed iframe" in status.inner_text()
    box = page.locator(".ba-modal-panel").bounding_box()
    assert box and box["x"] >= -1 and box["x"] + box["width"] <= vw + 1, box
    # Escape closes the modal
    page.keyboard.press("Escape")
    modal.wait_for(state="hidden", timeout=5000)
    # image attachment -> blob URL inside the modal
    page.locator('.ba-card[data-ba-att="att-img"] .ba-card-main').click()
    modal.wait_for(state="visible", timeout=5000)
    img = page.locator(".ba-modal-imgwrap img")
    img.wait_for(state="visible", timeout=5000)
    assert img.count() == 1
    src = img.get_attribute("src") or ""
    assert src.startswith("blob:"), src
    page.locator(".ba-modal-head [data-ba-modal-close]").click()
    modal.wait_for(state="hidden", timeout=5000)


# ---------------------------------------------------------------------------
# 2b. wp-ew5.4: Documents & Reports section + Full-Screen preview modal
# ---------------------------------------------------------------------------


def test_documents_reports_section_live(ba_page):
    page = ba_page
    # prominent section leads the bead view, with the live count badge
    docs_card = page.locator(".ba-docs-card")
    assert docs_card.count() == 1
    assert docs_card.get_attribute("data-ba-docs-card") == "wp-1"
    assert "Documents & Reports" in page.locator(".ba-docs-head").inner_text()
    assert page.locator('[data-ba-docs-count="wp-1"]').inner_text() == "1 attached"
    # only the HTML report surfaces; the screenshot stays gallery-only
    doc_cards = page.locator(".ba-docs-list .ba-doc-card")
    assert doc_cards.count() == 1
    assert doc_cards.first.get_attribute("data-ba-doc-att") == "att-html"
    # format badge + kind/stage pills + real title + one-click actions
    assert page.locator(".ba-doc-card .ba-format-badge.ba-fmt-html").count() == 1
    assert page.locator(".ba-doc-card .ba-kind-badge.ba-kind-report").count() == 1
    assert page.locator(".ba-doc-card .ba-stage-badge.ba-stage-build").count() == 1
    assert "Weekly report" in page.locator(".ba-doc-title").first.inner_text()
    assert page.locator('.ba-doc-card [data-ba-preview="att-html"]:not([data-ba-fullscreen])').count() == 1
    assert page.locator('.ba-doc-card [data-ba-fullscreen="1"]').count() == 1
    # the section sits above the Progression Story card
    show_html = page.locator("#show-slot").inner_html()
    assert show_html.index("ba-docs-card") < show_html.index("ba-story-card")
    _assert_no_h_overflow(page)


def test_fullscreen_toggle_and_escape(ba_page):
    page = ba_page
    modal = page.locator(".ba-modal")
    toggle = page.locator("[data-ba-fullscreen-toggle]")
    vw = page.viewport_size["width"]
    vh = page.viewport_size["height"]
    # open the HTML report from the docs card's Preview button (windowed)
    page.locator('.ba-doc-card [data-ba-preview="att-html"]:not([data-ba-fullscreen])').click()
    modal.wait_for(state="visible", timeout=5000)
    page.locator(".ba-modal-body iframe").wait_for(state="visible", timeout=5000)
    assert toggle.get_attribute("aria-pressed") == "false"
    assert "Full Screen" in toggle.inner_text()
    # toggle on: is-fullscreen class + data-fullscreen + label flip
    toggle.click()
    assert modal.evaluate("el => el.classList.contains('is-fullscreen')")
    assert modal.get_attribute("data-fullscreen") == "true"
    assert toggle.get_attribute("aria-pressed") == "true"
    assert "Exit Full Screen" in toggle.inner_text()
    box = page.locator(".ba-modal-panel").bounding_box()
    assert box and box["width"] >= vw - 1 and box["height"] >= vh - 1, box
    # Escape exits Full-Screen first; the modal stays open
    page.keyboard.press("Escape")
    assert not modal.evaluate("el => el.classList.contains('is-fullscreen')")
    assert modal.get_attribute("data-fullscreen") == "false"
    assert modal.is_visible()
    assert toggle.get_attribute("aria-pressed") == "false"
    # second Escape closes the modal
    page.keyboard.press("Escape")
    modal.wait_for(state="hidden", timeout=5000)
    # the docs card's Full Screen button opens directly in Full-Screen
    page.locator('.ba-doc-card [data-ba-fullscreen="1"]').click()
    modal.wait_for(state="visible", timeout=5000)
    assert modal.evaluate("el => el.classList.contains('is-fullscreen')")
    assert toggle.get_attribute("aria-pressed") == "true"
    # the close button works straight from Full-Screen
    page.locator(".ba-modal-head [data-ba-modal-close]").click()
    modal.wait_for(state="hidden", timeout=5000)
    # reopening after a full-screen close starts windowed (state reset)
    page.locator('.ba-doc-card [data-ba-preview="att-html"]:not([data-ba-fullscreen])').click()
    modal.wait_for(state="visible", timeout=5000)
    assert not modal.evaluate("el => el.classList.contains('is-fullscreen')")
    assert toggle.get_attribute("aria-pressed") == "false"
    page.locator(".ba-modal-head [data-ba-modal-close]").click()
    modal.wait_for(state="hidden", timeout=5000)
    _assert_no_h_overflow(page)


# ---------------------------------------------------------------------------
# 3. Attach controls + picker
# ---------------------------------------------------------------------------


def test_attach_picker_opens_and_filters(ba_page):
    page = ba_page
    vw = page.viewport_size["width"]
    rows = _open_picker(page)
    pop = page.locator(".ba-popover")
    assert pop.is_visible()
    if vw <= 640:
        assert "ba-pop-sheet" in (pop.get_attribute("class") or ""), "phone picker must be a bottom sheet"
    box = pop.bounding_box()
    assert box, "popover has no box"
    assert box["x"] >= -1 and box["x"] + box["width"] <= vw + 1, "popover escapes viewport: %s" % box
    # mocked bead list renders in picker order
    assert rows.count() == 3
    ids = [rows.nth(i).get_attribute("data-ba-pick-bead") for i in range(rows.count())]
    assert ids == ["wp-1", "wp-2", "wp-3"]
    # search filters the list
    page.locator("[data-ba-pop-search]").fill("wp-3")
    assert rows.count() == 1
    assert rows.first.get_attribute("data-ba-pick-bead") == "wp-3"
    # Escape closes the picker
    page.keyboard.press("Escape")
    assert not pop.is_visible()


def test_attach_flow_posts_and_updates_pills(desktop_page):
    page = desktop_page
    rows = _open_picker(page)
    row = rows.nth(0)  # wp-1
    assert row.get_attribute("data-ba-pick-bead") == "wp-1"
    row.click()
    toast = page.locator(".ba-toast")
    toast.wait_for(state="visible", timeout=5000)
    assert "Attached." in toast.inner_text()
    assert "is-ok" in (toast.get_attribute("class") or "")
    # the POST went to the right endpoint
    calls = page.evaluate("() => window.__baMockCalls")
    posts = [c for c in calls
             if c["method"] == "POST" and c["url"].startswith("/api/beads/wp-1/attachments")]
    assert len(posts) == 1, posts
    # count pills updated on the kanban card AND the preview deck: the deck
    # button's pill row (.bead-pretty-meta) is a sibling, reached via the
    # closest .bead-pretty — the wp-ew5.2 review fix.
    assert page.locator("#kanban-row .ba-count-pill .ba-count-n").inner_text() == "3"
    assert page.locator("#deck-meta .ba-count-pill .ba-count-n").inner_text() == "3"
    assert page.locator('[data-ba-head-count="wp-1"]').inner_text() == "3"
    # gallery re-rendered with the new attachment first
    cards = page.locator(".ba-grid .ba-card")
    assert cards.count() == 3
    assert cards.first.get_attribute("data-ba-att") == "att-new"
    # picker closes itself after the success beat
    page.wait_for_function("() => document.querySelector('.ba-popover').hidden === true",
                           timeout=5000)


def test_deck_pill_updates_after_api_refresh(desktop_page):
    page = desktop_page
    page.evaluate("() => { window.__baMockConfig.refreshCount = 3; }")
    page.evaluate("() => window.WolfeDenBeadAttachments.refreshBead('wp-1')")
    # preview deck pill (found via closest .bead-pretty from the deck button)
    assert page.locator("#deck-meta .ba-count-pill .ba-count-n").inner_text() == "3"
    # kanban card pill + head count + gallery all follow the refreshed record
    assert page.locator("#kanban-row .ba-count-pill .ba-count-n").inner_text() == "3"
    assert page.locator('[data-ba-head-count="wp-1"]').inner_text() == "3"
    assert page.locator(".ba-grid .ba-card").count() == 3
    calls = page.evaluate("() => window.__baMockCalls")
    assert any(c["method"] == "GET" and c["url"].startswith("/api/beads/wp-1?") for c in calls)


# ---------------------------------------------------------------------------
# 4. Fence wording in the live UI (describeAttachResult paths)
# ---------------------------------------------------------------------------


def test_fence_wording_in_live_ui(desktop_page):
    page = desktop_page
    rows = _open_picker(page)
    pop = page.locator(".ba-popover")
    status = page.locator("[data-ba-pop-status]")

    # demo mode: an instance-wide refusal, never a blame on the session
    page.evaluate(
        """() => {
          window.__baMockConfig.postStatus = 403;
          window.__baMockConfig.postBody = { ok: false,
            error: "Bead attachments cannot be written in demo mode",
            code: "demo_mode" };
        }"""
    )
    rows.nth(0).click()  # wp-1
    page.wait_for_function(
        """() => { const el = document.querySelector('[data-ba-pop-status]');
                   return el && !el.hidden && el.textContent.indexOf('Demo mode') !== -1; }""",
        timeout=5000,
    )
    demo_text = status.inner_text()
    assert "403" in demo_text
    assert "your session" not in demo_text, "demo_mode must not blame the session"
    assert "is-err" in (status.get_attribute("class") or "")
    # failure keeps the picker open and shows no success toast
    assert pop.is_visible()
    assert not page.locator(".ba-toast").is_visible()

    # pup_forbidden: plain refusal, never "may attach, but ..."
    page.evaluate(
        """() => {
          window.__baMockConfig.postStatus = 403;
          window.__baMockConfig.postBody = { ok: false,
            error: "Pups have read-only access to Beads",
            code: "pup_forbidden" };
        }"""
    )
    rows.nth(1).click()  # wp-2
    page.wait_for_function(
        """() => { const el = document.querySelector('[data-ba-pop-status]');
                   return el && el.textContent.indexOf('Pup') !== -1
                       && el.textContent.indexOf('403') !== -1; }""",
        timeout=5000,
    )
    pup_text = status.inner_text()
    assert "may attach" not in pup_text, "pup_forbidden wording must not contradict the fence"