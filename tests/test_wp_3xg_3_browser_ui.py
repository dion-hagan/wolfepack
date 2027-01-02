"""Hermetic AT-8 verification tests for wp-3xg.3 Dockable Browser Workspace UI.

Covers:
1. Syntax validation (``node --check``) on ``browser-workspace.js`` and ``plugin-slots.js``.
2. ``workspace.dock`` registration in ``plugin-slots.js`` preserving all prior slots
   and enforcing exclusive single-owner quarantine.
3. Full Node.js DOM simulation of ``window.WolfeDenBrowserWorkspace``:
   - Canonical DOM IDs & ARIA roles/attributes
   - State machine transitions: agent -> takeover -> human -> gate -> stopped
   - Canvas input forwarding hard-gated strictly to ``state === "human"``
   - ``resume()`` calls ``/resume``, ``cancel()`` calls ``/cancel``,
     ``approveGate()`` calls ``/approve`` with ``auto_pick: false``
   - ``Ctrl+Shift+B`` and ``Cmd+Shift+B`` toggle dock open/closed
   - ``popout()`` allowed on localhost only, blocked & hidden on non-localhost
   - ``loadAudit()`` renders safely without innerHTML and formats timestamps
     with browser-local ``Intl.DateTimeFormat`` (zero hardcoded PT/PST/PDT)
4. CSS & security contract checks:
   - Warm Obsidian (dark) & Editorial Ivory (light) tokens
   - Desktop split-pane (360px / 55vw), iPad (768px-1099px), iOS Phone (<768px, 44px, safe-area-inset-bottom)
   - ``prefers-reduced-motion``, zero external CDNs, zero third-party ``<iframe>``
   - UTF-8 (no BOM) and LF line endings across touched files
5. ``packages/wolfeden/index.html`` Monolith Freeze delta (net <= +10 lines, zero new inline functions).
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
BROWSER_JS = WOLFEDEN_DIR / "js" / "browser-workspace.js"
BROWSER_CSS = WOLFEDEN_DIR / "css" / "browser-workspace.css"
PLUGIN_SLOTS_JS = WOLFEDEN_DIR / "js" / "plugin-slots.js"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
CORE_CONTRACTS_JSON = WOLFEDEN_DIR / "core-contracts.json"

PRIOR_14_SLOTS = (
    "nav.primary",
    "inbox.card.<mime>",
    "bead.detail.tab",
    "header.status",
    "settings.section",
    "thread.card",
    "cockpit.widget",
    "composer.action",
    "command.palette",
    "compute.provider",
    "guide.section",
    "onboarding.steps",
    "desktop.trayItem",
    "mobile.card",
)


def _require_node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return node


def _run_node(script: str, *args: str) -> dict:
    node = _require_node()
    proc = subprocess.run(
        [node, "-e", script, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}


# --- 1. Syntax & File Hygiene -------------------------------------------------


def test_node_syntax_check() -> None:
    node = _require_node()
    for path in (BROWSER_JS, PLUGIN_SLOTS_JS):
        proc = subprocess.run(
            [node, "--check", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )
        assert proc.returncode == 0, f"node --check failed for {path.name}: {proc.stderr or proc.stdout}"


@pytest.mark.parametrize("path", [BROWSER_JS, BROWSER_CSS, PLUGIN_SLOTS_JS], ids=lambda p: p.name)
def test_utf8_no_bom_and_lf_endings(path: pathlib.Path) -> None:
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have a UTF-8 BOM"
    assert b"\r\n" not in raw, f"{path.name} must use LF line endings"
    raw.decode("utf-8")


# --- 2. plugin-slots.js workspace.dock registration ---------------------------


def test_plugin_slots_workspace_dock_registry() -> None:
    contracts = json.loads(CORE_CONTRACTS_JSON.read_text(encoding="utf-8"))
    slots = contracts["v1UiSlots"]
    assert len(slots) == 15
    for name in PRIOR_14_SLOTS:
        assert name in slots
    assert "workspace.dock" in slots
    assert slots["workspace.dock"]["exclusive"] is True
    assert slots["workspace.dock"]["maxOwners"] == 1

    script = r"""
const assert = require("assert");
const ps = require(process.argv[1]);

assert.deepStrictEqual(ps.V1_SLOTS, [
  "nav.primary",
  "inbox.card.<mime>",
  "bead.detail.tab",
  "header.status",
  "settings.section",
]);
assert.strictEqual(ps.WORKSPACE_DOCK_SLOT, "workspace.dock");
assert.ok(ps.V1_1_SLOTS.includes("workspace.dock"));
assert.strictEqual(ps.isSupportedSlot("workspace.dock"), true);
assert.strictEqual(ps.isExclusiveSlotByDefault("workspace.dock"), true);
assert.strictEqual(ps.isSupportedSlot("nav.primary"), true);
assert.strictEqual(ps.isSupportedSlot("inbox.card.application/pdf"), true);
assert.strictEqual(ps.isSupportedSlot("bead.detail.tab"), true);
assert.strictEqual(ps.isSupportedSlot("header.status"), true);
assert.strictEqual(ps.isSupportedSlot("settings.section"), true);
assert.strictEqual(ps.isSupportedSlot("thread.card"), false);

const reg = ps.createSlotRegistry();
assert.strictEqual(reg.register({ pluginId: "local.alpha", slot: "workspace.dock", priority: 10 }).ok, true);
assert.strictEqual(reg.register({ pluginId: "local.beta", slot: "workspace.dock", priority: 20 }).ok, true);
const conflict = reg.resolveSlot("workspace.dock");
assert.strictEqual(conflict.status, "conflict");
assert.strictEqual(conflict.winner, null);
assert.strictEqual(conflict.quarantined.length, 2);

reg.setSlotBinding("workspace.dock", "local.alpha");
const bound = reg.resolveSlot("workspace.dock");
assert.strictEqual(bound.status, "bound");
assert.strictEqual(bound.winner.pluginId, "local.alpha");
assert.strictEqual(bound.quarantined.length, 1);

console.log(JSON.stringify({ ok: true, slotCount: ps.V1_1_SLOTS.length }));
"""
    res = _run_node(script, str(PLUGIN_SLOTS_JS))
    assert res["ok"] is True
    assert res["slotCount"] == 6


# --- 3. Node DOM Simulation (AT-8) --------------------------------------------


def test_browser_workspace_dom_state_machine_and_input_fence() -> None:
    script = r"""
const assert = require("assert");

// Minimal hermetic DOM implementation
function makeClassList(el) {
  const set = new Set();
  return {
    add: (...names) => names.forEach((n) => n && set.add(n)),
    remove: (...names) => names.forEach((n) => set.delete(n)),
    contains: (n) => set.has(n),
    _toString: () => Array.from(set).join(" "),
  };
}

function makeElement(tag, doc) {
  const attrs = Object.create(null);
  const listeners = Object.create(null);
  const styleProps = Object.create(null);
  const el = {
    tagName: String(tag).toUpperCase(),
    id: "",
    className: "",
    textContent: "",
    hidden: false,
    disabled: false,
    tabIndex: -1,
    width: 0,
    height: 0,
    children: [],
    parentNode: null,
    classList: null,
    style: {
      setProperty: (k, v) => { styleProps[k] = String(v); },
      getPropertyValue: (k) => styleProps[k] || "",
    },
    get firstChild() { return el.children[0] || null; },
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = el.children.indexOf(child);
      if (idx !== -1) {
        el.children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    },
    setAttribute(k, v) {
      const val = String(v);
      attrs[k] = val;
      if (k === "id") el.id = val;
      if (k === "class") el.className = val;
      if (k === "hidden") el.hidden = true;
    },
    getAttribute(k) {
      if (k === "id" && el.id) return el.id;
      return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
    },
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    removeEventListener(type, fn) {
      if (!listeners[type]) return;
      listeners[type] = listeners[type].filter((f) => f !== fn);
    },
    dispatchEvent(ev) {
      const e = Object.assign({
        target: el,
        preventDefault() { this.defaultPrevented = true; },
      }, ev);
      const list = listeners[e.type] || [];
      list.forEach((fn) => fn(e));
      return e;
    },
    focus() { doc.activeElement = el; },
    getBoundingClientRect() { return { left: 0, top: 0, width: el.width || 1280, height: el.height || 800 }; },
    getContext() { return { drawImage() {} }; },
    querySelector(sel) {
      if (sel.startsWith(".")) {
        const cls = sel.slice(1);
        return findFirst(el, (n) => String(n.className || "").split(/\s+/).includes(cls));
      }
      return null;
    },
    getElementById(id) {
      return findFirst(el, (n) => n.id === id);
    },
  };
  el.classList = makeClassList(el);
  return el;
}

function findFirst(root, pred) {
  if (pred(root)) return root;
  for (const child of root.children || []) {
    const found = findFirst(child, pred);
    if (found) return found;
  }
  return null;
}

function collectAll(root, pred, out = []) {
  if (pred(root)) out.push(root);
  for (const child of root.children || []) collectAll(child, pred, out);
  return out;
}

function makeDoc() {
  const docListeners = Object.create(null);
  const doc = {
    readyState: "complete",
    activeElement: null,
    body: null,
    createElement(tag) { return makeElement(tag, doc); },
    getElementById(id) { return findFirst(doc.body, (n) => n.id === id); },
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      if (!docListeners[type]) return;
      docListeners[type] = docListeners[type].filter((f) => f !== fn);
    },
    dispatchEvent(ev) {
      const e = Object.assign({
        preventDefault() { this.defaultPrevented = true; },
      }, ev);
      (docListeners[e.type] || []).forEach((fn) => fn(e));
      return e;
    },
  };
  doc.body = makeElement("body", doc);
  return doc;
}

function makeWin(hostname) {
  const winListeners = Object.create(null);
  return {
    innerWidth: 1440,
    location: { hostname, host: hostname + ":8787", protocol: "http:" },
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      if (!winListeners[type]) return;
      winListeners[type] = winListeners[type].filter((f) => f !== fn);
    },
  };
}

const bw = require(process.argv[1]);

(async () => {
  const calls = [];
  const fetchImpl = async (url, init) => {
    const method = (init && init.method) || "GET";
    const body = init && init.body ? JSON.parse(init.body) : null;
    calls.push({ method, url, body });
    if (url.endsWith("/takeover")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, session: { session_id: "sess_1", state: "HUMAN_TAKEOVER" } }) };
    }
    if (url.endsWith("/resume")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, session: { session_id: "sess_1", state: "AGENT_CONTROL" } }) };
    }
    if (url.endsWith("/cancel")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, session: { session_id: "sess_1", state: "STOPPED" } }) };
    }
    if (url.endsWith("/approve")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, session: { session_id: "sess_1", state: "AGENT_CONTROL" } }) };
    }
    if (url.endsWith("/popout")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, session: { session_id: "sess_1", popout_visible: Boolean(body && body.visible) } }) };
    }
    if (url.endsWith("/input")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, forwarded: true }) };
    }
    if (url.includes("/audit")) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          ok: true,
          entries: [
            { ts_utc: "2027-01-02T13:15:30Z", event: "session_started", actor_tier: "alpha", actor_handle: "torin" },
            { ts_utc: "2027-01-02T13:16:00Z", event: "<img src=x onerror=alert(1)>", actor_tier: "human", actor_handle: "" },
          ],
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  };

  // --- Localhost desktop full flow ---
  const doc = makeDoc();
  const win = makeWin("127.0.0.1");
  bw.init({ doc, win, location: win.location, fetchImpl, connectStream: false });

  const dock = doc.getElementById("wdWorkspaceDock");
  const pill = doc.getElementById("wdBrowserHeaderPill");
  const banner = doc.getElementById("wdBrowserOwnerBanner");
  const canvas = doc.getElementById("wdBrowserCanvas");
  const takeoverBtn = doc.getElementById("wdBrowserTakeoverBtn");
  const stopBtn = doc.getElementById("wdBrowserStopBtn");
  const popoutBtn = doc.getElementById("wdBrowserPopoutBtn");
  const gateDialog = doc.getElementById("wdBrowserGateDialog");
  const auditDrawer = doc.getElementById("wdBrowserAuditDrawer");

  assert.ok(dock, "#wdWorkspaceDock missing");
  assert.ok(pill, "#wdBrowserHeaderPill missing");
  assert.ok(banner, "#wdBrowserOwnerBanner missing");
  assert.ok(canvas, "#wdBrowserCanvas missing");
  assert.ok(takeoverBtn, "#wdBrowserTakeoverBtn missing");
  assert.ok(stopBtn, "#wdBrowserStopBtn missing");
  assert.ok(popoutBtn, "#wdBrowserPopoutBtn missing");
  assert.ok(gateDialog, "#wdBrowserGateDialog missing");
  assert.ok(auditDrawer, "#wdBrowserAuditDrawer missing");

  // Zero iframes anywhere
  assert.strictEqual(collectAll(doc.body, (n) => n.tagName === "IFRAME").length, 0);

  // Accessibility attributes
  assert.strictEqual(dock.getAttribute("aria-label"), "Authenticated Browser Workspace");
  assert.strictEqual(banner.getAttribute("role"), "status");
  assert.strictEqual(banner.getAttribute("aria-live"), "polite");
  assert.strictEqual(gateDialog.getAttribute("role"), "alertdialog");
  assert.strictEqual(gateDialog.getAttribute("aria-modal"), "true");

  // Localhost popout visible
  assert.strictEqual(bw.isLocalhostClient(win.location), true);
  assert.strictEqual(popoutBtn.hidden, false);

  // Keyboard toggle: Ctrl+Shift+B and Cmd+Shift+B
  assert.strictEqual(bw.getState().open, false);
  doc.dispatchEvent({ type: "keydown", ctrlKey: true, shiftKey: true, key: "B" });
  assert.strictEqual(bw.getState().open, true);
  assert.strictEqual(dock.getAttribute("data-dock-open"), "true");
  doc.dispatchEvent({ type: "keydown", metaKey: true, shiftKey: true, key: "b" });
  assert.strictEqual(bw.getState().open, false);
  assert.strictEqual(dock.getAttribute("data-dock-open"), "false");

  // Attach session -> agent state
  bw.open({ session_id: "sess_1", profile_id: "prof_docs", url: "https://example.com/docs", state: "AGENT_CONTROL" });
  assert.strictEqual(dock.getAttribute("data-state"), "agent");
  assert.strictEqual(takeoverBtn.textContent, "Take Over");
  assert.strictEqual(gateDialog.hidden, true);

  // Render frame onto canvas
  assert.strictEqual(bw.renderFrame({ width: 1024, height: 640, seq: 7, data_b64: "AAAA", mime: "image/jpeg" }), true);
  assert.strictEqual(canvas.width, 1024);
  assert.strictEqual(canvas.height, 640);
  assert.strictEqual(bw.getState().lastFrameSeq, 7);

  // Canvas input BLOCKED in agent
  const inputCallsBefore = () => calls.filter((c) => c.url.endsWith("/input")).length;
  canvas.dispatchEvent({ type: "pointerdown", clientX: 50, clientY: 60, button: 0 });
  canvas.dispatchEvent({ type: "keydown", key: "a", code: "KeyA" });
  assert.strictEqual(inputCallsBefore(), 0, "input must be blocked in agent state");

  // State -> takeover (input still BLOCKED)
  bw.setState("takeover", { reason: "MFA required" });
  assert.strictEqual(dock.getAttribute("data-state"), "takeover");
  assert.strictEqual(takeoverBtn.textContent, "Take Over Now");
  canvas.dispatchEvent({ type: "pointerdown", clientX: 50, clientY: 60, button: 0 });
  assert.strictEqual(inputCallsBefore(), 0, "input must be blocked in takeover state");

  // Takeover -> human (input ALLOWED)
  await bw.takeover("login_wall");
  assert.strictEqual(dock.getAttribute("data-state"), "human");
  assert.strictEqual(takeoverBtn.textContent, "Resume Agent");
  canvas.dispatchEvent({ type: "pointerdown", clientX: 100, clientY: 200, button: 0 });
  canvas.dispatchEvent({ type: "keydown", key: "Enter", code: "Enter" });
  assert.strictEqual(inputCallsBefore(), 2, "input must forward in human state");
  assert.strictEqual(bw.getState().forwardedInputCount, 2);

  // Gate state (input BLOCKED, alertdialog open, strictly zero auto-pick)
  bw.setState("gate", { approval_id: "apr_42", title: "Confirm Action", detail: "checkout blocked" });
  assert.strictEqual(dock.getAttribute("data-state"), "gate");
  assert.strictEqual(gateDialog.hidden, false);
  canvas.dispatchEvent({ type: "pointerdown", clientX: 10, clientY: 10, button: 0 });
  assert.strictEqual(inputCallsBefore(), 2, "input must be blocked in gate state");

  // Approve gate calls /approve with auto_pick: false
  await bw.approveGate("approve_once");
  const approveCall = calls.find((c) => c.url.endsWith("/approve"));
  assert.ok(approveCall, "/approve must be called");
  assert.strictEqual(approveCall.method, "POST");
  assert.strictEqual(approveCall.body.auto_pick, false);
  assert.strictEqual(approveCall.body.decision, "approve_once");
  assert.strictEqual(approveCall.body.approval_id, "apr_42");
  assert.strictEqual(gateDialog.hidden, true);

  // Resume calls /resume
  await bw.takeover("again");
  await bw.resume();
  const resumeCall = calls.find((c) => c.url.endsWith("/resume"));
  assert.ok(resumeCall, "/resume must be called");
  assert.strictEqual(dock.getAttribute("data-state"), "agent");

  // Popout on localhost calls /popout
  await bw.popout(true);
  const popoutCall = calls.find((c) => c.url.endsWith("/popout"));
  assert.ok(popoutCall, "/popout must be called on localhost");
  assert.strictEqual(popoutCall.body.visible, true);

  // Load audit renders with Intl.DateTimeFormat and zero unescaped HTML
  await bw.loadAudit(50);
  assert.strictEqual(bw.getState().auditCount, 2);
  const auditNodes = collectAll(auditDrawer, (n) => String(n.className || "").includes("wd-bw-audit-event"));
  assert.strictEqual(auditNodes[1].textContent, "<img src=x onerror=alert(1)>");
  const formattedTs = bw.formatAuditTimestamp("2027-01-02T13:15:30Z");
  assert.ok(formattedTs.length > 0 && formattedTs !== "2027-01-02T13:15:30Z");
  assert.ok(!/\b(PT|PST|PDT)\b/.test(formattedTs) || Intl.DateTimeFormat().resolvedOptions().timeZone.includes("Los_Angeles"));

  // Stop calls /cancel -> stopped (input BLOCKED)
  await bw.cancel("done");
  const cancelCall = calls.find((c) => c.url.endsWith("/cancel"));
  assert.ok(cancelCall, "/cancel must be called");
  assert.strictEqual(dock.getAttribute("data-state"), "stopped");
  canvas.dispatchEvent({ type: "pointerdown", clientX: 5, clientY: 5, button: 0 });
  assert.strictEqual(inputCallsBefore(), 2, "input must be blocked in stopped state");

  // Destroy cleanly
  bw.destroy();
  assert.strictEqual(doc.getElementById("wdWorkspaceDock"), null);

  // --- Non-localhost client hides and blocks popout ---
  const remoteWin = makeWin("den.example.com");
  const remoteDoc = makeDoc();
  bw.init({ doc: remoteDoc, win: remoteWin, location: remoteWin.location, fetchImpl, connectStream: false });
  assert.strictEqual(bw.isLocalhostClient(remoteWin.location), false);
  assert.strictEqual(remoteDoc.getElementById("wdBrowserPopoutBtn").hidden, true);
  const denied = await bw.popout(true);
  assert.strictEqual(denied.ok, false);
  assert.strictEqual(denied.error, "non_localhost");
  bw.destroy();

  console.log(JSON.stringify({ ok: true, calls: calls.length }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    res = _run_node(script, str(BROWSER_JS))
    assert res["ok"] is True
    assert res["calls"] >= 7


# --- 4. CSS, Theme, Security & Timestamp Hygiene ------------------------------


def test_css_tokens_viewports_and_accessibility() -> None:
    css = BROWSER_CSS.read_text(encoding="utf-8")

    # Warm Obsidian (dark) & Editorial Ivory (light) tokens
    for tok in ("#0b0a09", "#191613", "#1c1814", "#f8f5ef", "#fdfbf7", "#f0ebe2"):
        assert tok in css, f"missing palette token {tok}"

    # Semantic control-owner accents (dark + light)
    for tok in ("#e8863e", "#bf4f12", "#eb7368", "#b42b23", "#58c285", "#177240"):
        assert tok in css, f"missing semantic accent token {tok}"

    # 3-Viewport responsive cut matrix
    assert "min-width: 360px" in css
    assert "max-width: 55vw" in css
    assert "min-width: 768px" in css and "max-width: 1099px" in css
    assert "max-width: 767px" in css
    assert "min-height: 44px" in css
    assert "min-width: 44px" in css
    assert "safe-area-inset-bottom" in css
    assert "prefers-reduced-motion: reduce" in css

    # Zero external CDNs
    assert "http://" not in css and "https://" not in css
    assert "@import" not in css


def test_js_security_and_timestamp_hygiene() -> None:
    js = BROWSER_JS.read_text(encoding="utf-8")
    assert "innerHTML" not in js, "browser-workspace.js must never assign innerHTML"
    assert "outerHTML" not in js, "browser-workspace.js must never assign outerHTML"
    assert "document.write" not in js
    assert "<iframe" not in js.lower(), "zero third-party iframes allowed"
    assert "http://" not in js and "https://" not in js, "zero external CDN URLs allowed"
    assert "Intl.DateTimeFormat" in js
    assert "auto_pick: false" in js
    assert not re.search(r"\b(PST|PDT|America/Los_Angeles)\b", js), "zero hardcoded PT/PST/PDT timestamps"


# --- 5. index.html Ultra-Thin Monolith Freeze Check ---------------------------


def test_index_html_thin_wiring_only() -> None:
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert '<link rel="stylesheet" href="/css/browser-workspace.css">' in html
    assert '<script src="/js/browser-workspace.js"></script>' in html

    proc = subprocess.run(
        ["git", "diff", "--numstat", "origin/main", "--", "packages/wolfeden/index.html"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    line = proc.stdout.strip()
    if not line:
        # Already merged into origin/main with both assets verified above.
        return
    added_s, deleted_s, _ = line.split("\t", 2)
    net = int(added_s) - int(deleted_s)
    assert net <= 10, f"index.html net growth {net} exceeds +10 limit"

    diff = subprocess.run(
        ["git", "diff", "-U0", "origin/main", "--", "packages/wolfeden/index.html"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    ).stdout
    added_lines = [ln[1:] for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    assert not any(re.match(r"^\s*function\s+[A-Za-z_$][\w$]*\s*\(", ln) for ln in added_lines), (
        "index.html must not add any new inline named function declarations"
    )
