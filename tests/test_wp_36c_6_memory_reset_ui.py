#!/usr/bin/env python3
"""Hermetic tests for wp-36c.6 — Memory Settings Reset & Clear UI.

Covers:
1. File hygiene (UTF-8 without BOM, LF-only line endings) for touched/added files.
2. JS syntax validation (`node --check`) on `memory-skills.js` and `impact-confirm.js`.
3. Static contracts:
   - `packages/wolfeden/css/memory-reset.css` uses theme tokens only (zero hex/rgb/hsl
     color literals) and defines responsive tablet/phone media blocks.
   - `packages/wolfeden/index.html` loads `/css/memory-reset.css` via a single thin
     `<link>` tag.
   - `scripts/check-monolith-freeze.py --strict` passes with zero violations on the
     live working diff.
4. Node unit tests on pure helpers exported by `WolfeDenMemorySkills`:
   - `truncatePreview` bounds long lines/char counts and marks truncation.
   - `buildResetConfirmSpec` produces moderate/high severity specs with bounded repo
     default previews for `rules`, `user`, `memory`, and `all`, and high-severity
     backup-warning specs for `mode="clear"`.
   - `formatResetError` formats 403/401/400/network errors cleanly.
   - `renderResetStatusHtml` escapes backup paths and summary text against XSS.
5. Node fake-DOM behavioral tests on `WolfeDenMemorySkills.init()`:
   - Renders `RULES.md` card and all Reset/Clear buttons (`rules`, `user`, `memory`,
     `all`) idempotently on repeated `init()`.
   - Fail-closed when `WolfeDenImpactConfirm` is unavailable: NEVER calls
     `window.confirm`, NEVER calls `POST /api/memory/reset`, surfaces visible error.
   - Cancelling the Impact Confirmation modal after `GET /api/memory/defaults` preview
     issues zero `POST /api/memory/reset` requests.
   - Confirming Reset (`mode="default"`) for `rules`, `user`, `memory`, and `all`
     fetches `GET /api/memory/defaults`, passes bounded preview to the modal, submits
     `POST /api/memory/reset` with exact `{kind, mode: "default", confirm: true, sync: true}`,
     displays returned backup path, and refreshes Memory state.
   - Confirming Clear (`mode="clear"`) opens a `severity: "high"` modal explaining
     clearing + backup, skips `GET /api/memory/defaults`, submits
     `POST /api/memory/reset` with `{kind, mode: "clear", confirm: true, sync: true}`,
     displays returned backup path, and refreshes Memory state.
   - `GET /api/memory/defaults` failure aborts without opening modal or posting reset.
   - `POST /api/memory/reset` errors (`403`, `400`, network `0`) display visible error
     feedback in `#memoryResetStatus` and `#memoryError`.
   - XSS safety: hostile backup paths containing `<script>` / `<img onerror=...>` are
     escaped cleanly in `#memoryResetStatus.innerHTML`, and markup inside repo defaults
     is handled via `textContent` when passed through `impact-confirm.js`.
   - `renderMemoryState` remains backwards-compatible when `st.rules` is absent.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
MEM_JS = WOLFEDEN_DIR / "js" / "memory-skills.js"
IMPACT_JS = WOLFEDEN_DIR / "js" / "impact-confirm.js"
RESET_CSS = WOLFEDEN_DIR / "css" / "memory-reset.css"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"


def _require_node() -> str:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is not available on PATH")
    return node


def _run_node(script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    node = _require_node()
    with tempfile.TemporaryDirectory(prefix="wd-wp36c6-") as td:
        script_path = pathlib.Path(td) / "harness.js"
        script_path.write_bytes(script.replace("\r\n", "\n").encode("utf-8"))
        return subprocess.run(
            [node, str(script_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*[\s\S]*?\*/", "", css)


class TestMemoryResetStaticContracts(unittest.TestCase):
    def test_files_are_utf8_no_bom_lf_only(self):
        for path in (MEM_JS, RESET_CSS, pathlib.Path(__file__)):
            with self.subTest(path=path.name):
                self.assertTrue(path.is_file(), f"Missing {path}")
                raw = path.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has UTF-8 BOM")
                self.assertNotIn(b"\r\n", raw, f"{path.name} uses CRLF line endings")
                raw.decode("utf-8")

    def test_js_passes_node_check(self):
        node = _require_node()
        for js_path in (MEM_JS, IMPACT_JS):
            with self.subTest(file=js_path.name):
                proc = subprocess.run(
                    [node, "--check", str(js_path)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, f"node --check failed for {js_path.name}: {proc.stderr}")

    def test_css_uses_theme_tokens_only_and_has_responsive_rules(self):
        css = _strip_css_comments(RESET_CSS.read_text(encoding="utf-8"))
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", css), "Hardcoded hex color found in memory-reset.css")
        self.assertIsNone(re.search(r"\brgba?\s*\(", css, re.I), "Hardcoded rgb/rgba color found in memory-reset.css")
        self.assertIsNone(re.search(r"\bhsla?\s*\(", css, re.I), "Hardcoded hsl/hsla color found in memory-reset.css")
        self.assertIn("var(--", css)
        self.assertIn("@media (max-width: 820px)", css)
        self.assertIn("@media (max-width: 640px)", css)

    def test_index_html_links_memory_reset_css(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertEqual(
            html.count('<link rel="stylesheet" href="/css/memory-reset.css">'),
            1,
            "index.html must contain exactly one <link> to /css/memory-reset.css",
        )

    def test_memory_skills_never_calls_window_confirm_for_reset(self):
        src = MEM_JS.read_text(encoding="utf-8")
        start = src.index("async function resetMemoryDoc")
        end = src.index("async function saveMemDoc")
        block = src[start:end]
        self.assertNotIn("confirm(", block)
        self.assertNotIn("window.confirm", block)
        self.assertIn("impactAsk(", block)
        self.assertIn("/api/memory/defaults", block)
        self.assertIn("/api/memory/reset", block)

    def test_monolith_freeze_strict_passes(self):
        self.assertTrue(FREEZE_SCRIPT.is_file(), f"Missing {FREEZE_SCRIPT}")
        proc = subprocess.run(
            ["python", str(FREEZE_SCRIPT), "--strict"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"check-monolith-freeze.py --strict failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )


class TestMemoryResetPureHelpers(unittest.TestCase):
    def test_pure_helpers_under_node(self):
        mem_src = MEM_JS.read_text(encoding="utf-8")
        script = mem_src + """
;
const assert = require("assert");
const M = globalThis.WolfeDenMemorySkills;
assert.ok(M, "WolfeDenMemorySkills exported");
assert.strictEqual(M.approxTokensClient(""), 0);

// truncatePreview bounds both line count and char count
const longLines = Array.from({ length: 20 }, (_, i) => "Line " + (i + 1) + " content").join("\\n");
const truncatedByLines = M.truncatePreview(longLines, 5, 500);
assert.ok(truncatedByLines.includes("Line 1 content"));
assert.ok(truncatedByLines.includes("Line 5 content"));
assert.ok(!truncatedByLines.includes("Line 6 content"));
assert.ok(truncatedByLines.includes("truncated"));

const longOneLine = "x".repeat(600);
const truncatedByChars = M.truncatePreview(longOneLine, 8, 120);
assert.ok(truncatedByChars.length < 160);
assert.ok(truncatedByChars.includes("truncated"));
assert.strictEqual(M.truncatePreview("   ", 8, 120), "(empty)");

// buildResetConfirmSpec: single default (moderate) with bounded preview
const defaultsBundle = {
  ok: true,
  defaults: {
    rules: {
      default_content: "# Standing Rules\\n- Rule A\\n- Rule B",
      default_tokens: 12,
      current_content: "# Custom Rules\\n- My Rule",
      current_tokens: 9,
      matches_default: false,
    },
    user: {
      default_content: "# User Default",
      default_tokens: 5,
      current_content: "# User Default",
      current_tokens: 5,
      matches_default: true,
    },
    memory: {
      default_content: "# Memory Default\\n" + "m".repeat(700),
      default_tokens: 200,
      current_content: "# Old Memory",
      current_tokens: 40,
      matches_default: false,
    },
  },
};

const rulesDefSpec = M.buildResetConfirmSpec("rules", "default", defaultsBundle);
assert.strictEqual(rulesDefSpec.severity, "moderate");
assert.strictEqual(rulesDefSpec.target, "RULES.md");
assert.ok(rulesDefSpec.detail.includes("# Standing Rules"));
assert.ok(rulesDefSpec.impacts.some((s) => s.includes("9 tok") && s.includes("12 tok")));
assert.ok(rulesDefSpec.impacts.some((s) => s.includes("backup")));
assert.ok(rulesDefSpec.impacts.some((s) => s.includes("sync: true")));

const memDefSpec = M.buildResetConfirmSpec("memory", "default", defaultsBundle);
assert.ok(memDefSpec.detail.includes("truncated"), "long default preview must be bounded");
assert.ok(memDefSpec.detail.length < 600);

const allDefSpec = M.buildResetConfirmSpec("all", "default", defaultsBundle);
assert.strictEqual(allDefSpec.severity, "high");
assert.strictEqual(allDefSpec.target, "RULES.md, USER.md, MEMORY.md");
assert.ok(allDefSpec.detail.includes("RULES.md"));
assert.ok(allDefSpec.detail.includes("USER.md"));
assert.ok(allDefSpec.detail.includes("MEMORY.md"));
assert.ok(allDefSpec.impacts.some((s) => s.includes("already matches")));

// buildResetConfirmSpec: clear is always high severity with backup notice
for (const k of ["rules", "user", "memory", "all"]) {
  const clearSpec = M.buildResetConfirmSpec(k, "clear", null);
  assert.strictEqual(clearSpec.severity, "high", "clear severity must be high for " + k);
  assert.ok(clearSpec.detail.toLowerCase().includes("backup"));
  assert.ok(clearSpec.impacts.some((s) => s.toLowerCase().includes("backup")));
  assert.ok(clearSpec.impacts.some((s) => s.includes("sync: true")));
}

// formatResetError handles 403/401/400/network
assert.ok(M.formatResetError({ status: 403, error: "" }).includes("403"));
assert.ok(M.formatResetError({ status: 401, error: "" }).includes("401"));
assert.ok(M.formatResetError({ status: 400, error: "budget_exceeded" }).includes("budget_exceeded"));
assert.ok(M.formatResetError({ status: 0, errorKind: "network", error: "" }).toLowerCase().includes("network"));

// renderResetStatusHtml strictly escapes XSS in summary and backup paths
const hostile = M.renderResetStatusHtml(
  "Reset <img src=x onerror=alert(1)>",
  { rules: "C:\\\\bak\\\\<script>alert(1)</script>.md" },
  undefined
);
assert.ok(!hostile.includes("<script>"), "raw <script> must not appear");
assert.ok(!hostile.includes("<img "), "raw <img> must not appear");
assert.ok(hostile.includes("&lt;script&gt;alert(1)&lt;/script&gt;.md"));
assert.ok(hostile.includes("&lt;img src=x onerror=alert(1)&gt;"));

console.log("PURE_HELPERS_OK");
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("PURE_HELPERS_OK", proc.stdout)


class TestMemoryResetDomFlows(unittest.TestCase):
    def test_dom_flows_fail_closed_preview_reset_clear_errors_xss(self):
        mem_src = MEM_JS.read_text(encoding="utf-8")
        impact_src = IMPACT_JS.read_text(encoding="utf-8")
        script = r"""
const assert = require("assert");

// Minimal fake DOM tailored to memory-skills.js and impact-confirm.js
function createFakeDom() {
  const byId = new Map();
  const docListeners = [];

  class FakeClassList {
    constructor(el) { this.el = el; }
    _parts() {
      return String(this.el.className || "").split(/\s+/).filter(Boolean);
    }
    contains(name) { return this._parts().includes(name); }
    add(...names) {
      const set = new Set(this._parts());
      for (const n of names) if (n) set.add(n);
      this.el.className = Array.from(set).join(" ");
    }
    remove(...names) {
      const rm = new Set(names);
      this.el.className = this._parts().filter((p) => !rm.has(p)).join(" ");
    }
    toggle(name, force) {
      const has = this.contains(name);
      const want = force === undefined ? !has : Boolean(force);
      if (want) this.add(name); else this.remove(name);
      return want;
    }
  }

  class FakeElement {
    constructor(tagName, id) {
      this.tagName = String(tagName || "div").toUpperCase();
      this._id = "";
      this.className = "";
      this.classList = new FakeClassList(this);
      this.style = {};
      this.dataset = {};
      this.attrs = {};
      this.children = [];
      this.parentNode = null;
      this.listeners = {};
      this.value = "";
      this.disabled = false;
      this.readOnly = false;
      this._textContent = "";
      this._innerHTML = "";
      if (id) this.id = id;
    }
    get id() { return this._id; }
    set id(v) {
      if (this._id && byId.get(this._id) === this) byId.delete(this._id);
      this._id = String(v || "");
      if (this._id) byId.set(this._id, this);
    }
    get textContent() {
      if (this.children.length) {
        return this._textContent + this.children.map((c) => c.textContent).join("");
      }
      return this._textContent;
    }
    set textContent(v) {
      this._textContent = v == null ? "" : String(v);
      this.children = [];
      this._innerHTML = "";
    }
    get innerHTML() { return this._innerHTML; }
    set innerHTML(v) {
      this._innerHTML = v == null ? "" : String(v);
      this.children = [];
    }
    get nextSibling() {
      if (!this.parentNode) return null;
      const idx = this.parentNode.children.indexOf(this);
      return idx >= 0 && idx + 1 < this.parentNode.children.length ? this.parentNode.children[idx + 1] : null;
    }
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.children.push(child);
      return child;
    }
    insertBefore(child, ref) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      if (!ref) {
        this.children.push(child);
      } else {
        const idx = this.children.indexOf(ref);
        if (idx >= 0) this.children.splice(idx, 0, child);
        else this.children.push(child);
      }
      return child;
    }
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) {
        this.children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    }
    setAttribute(k, v) {
      this.attrs[k] = String(v);
      if (k === "id") this.id = v;
      if (k === "class") this.className = String(v);
    }
    getAttribute(k) {
      if (k === "id") return this._id || null;
      return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
    }
    removeAttribute(k) { delete this.attrs[k]; }
    addEventListener(type, fn) {
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    }
    click() {
      const fns = this.listeners.click || [];
      for (const fn of fns) fn({ currentTarget: this, target: this });
    }
    focus() { document.activeElement = this; }
    querySelectorAll() { return []; }
    findAllByClass(cls, out) {
      out = out || [];
      if (this.classList.contains(cls)) out.push(this);
      for (const c of this.children) c.findAllByClass(cls, out);
      return out;
    }
  }

  const body = new FakeElement("body");
  const settingsInner = new FakeElement("div");
  settingsInner.className = "settings-inner";
  body.appendChild(settingsInner);

  const memSyncBar = new FakeElement("div", "memorySyncBar");
  const memErr = new FakeElement("div", "memoryError");
  memErr.className = "error-banner";
  const grid = new FakeElement("div");
  grid.className = "hermes-grid";

  const userCard = new FakeElement("div");
  userCard.className = "hermes-card";
  const userBudget = new FakeElement("input", "userBudgetInput");
  userBudget.value = "500";
  const userPill = new FakeElement("span", "userMemPill");
  const userMeter = new FakeElement("div", "userMemMeter");
  const userEd = new FakeElement("textarea", "userMemEditor");
  userCard.appendChild(userBudget);
  userCard.appendChild(userPill);
  userCard.appendChild(userMeter);
  userCard.appendChild(userEd);

  const packCard = new FakeElement("div");
  packCard.className = "hermes-card";
  const packBudget = new FakeElement("input", "packBudgetInput");
  packBudget.value = "800";
  const packPill = new FakeElement("span", "packMemPill");
  const packMeter = new FakeElement("div", "packMemMeter");
  const packEd = new FakeElement("textarea", "packMemEditor");
  packCard.appendChild(packBudget);
  packCard.appendChild(packPill);
  packCard.appendChild(packMeter);
  packCard.appendChild(packEd);

  grid.appendChild(userCard);
  grid.appendChild(packCard);

  settingsInner.appendChild(memSyncBar);
  settingsInner.appendChild(memErr);
  settingsInner.appendChild(grid);

  const docObj = {
    body,
    activeElement: null,
    getElementById(id) { return byId.get(id) || null; },
    createElement(tag) { return new FakeElement(tag); },
    contains(node) {
      let cur = node;
      while (cur) {
        if (cur === body) return true;
        cur = cur.parentNode;
      }
      return false;
    },
    addEventListener(type, fn, capture) {
      docListeners.push({ type, fn, capture: Boolean(capture) });
    },
    removeEventListener(type, fn, capture) {
      const idx = docListeners.findIndex((l) => l.type === type && l.fn === fn && l.capture === Boolean(capture));
      if (idx >= 0) docListeners.splice(idx, 1);
    },
  };

  return { document: docObj, byId, grid, memErr, userEd, packEd };
}

function makeMemoryState(overrides) {
  return Object.assign({
    last_synced_at: "2026-12-28T05:00:00Z",
    user: { kind: "user", filename: "USER.md", content: "# User Updated", tokens: 3, budget: 500 },
    memory: { kind: "memory", filename: "MEMORY.md", content: "# Memory Updated", tokens: 3, budget: 800 },
    rules: { kind: "rules", filename: "RULES.md", content: "# Rules Updated\\n- Rule 1", tokens: 6, budget: 400, entries: [{ rule: "Rule 1" }] },
    sync: { providers: [{ provider: "claude", active: true, in_sync: true, status: "in_sync" }] },
  }, overrides || {});
}

function makeDefaultsPayload() {
  return {
    ok: true,
    defaults: {
      rules: { default_content: "# Repo Default RULES\\n<script>alert(1)</script>", default_tokens: 10, current_content: "# Old RULES", current_tokens: 4, matches_default: false },
      user: { default_content: "# Repo Default USER", default_tokens: 6, current_content: "# Old USER", current_tokens: 3, matches_default: false },
      memory: { default_content: "# Repo Default MEMORY", default_tokens: 8, current_content: "# Old MEMORY", current_tokens: 5, matches_default: false },
    },
  };
}

function jsonResponse(status, obj) {
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    text: () => Promise.resolve(JSON.stringify(obj)),
  });
}

(async function run() {
  const dom = createFakeDom();
  globalThis.document = dom.document;
  globalThis.window = globalThis;
  globalThis.confirm = () => { throw new Error("window.confirm must NEVER be called!"); };
  globalThis.alert = () => {};
  const toasts = [];
  globalThis.WolfeDenAsyncUX = {
    showAsyncToast(msg, opts) { toasts.push({ msg, opts }); return null; },
  };

  let fetchCalls = [];
  let fetchHandler = () => jsonResponse(404, { error: "unexpected" });
  globalThis.fetch = (url, opts) => {
    const entry = { url: String(url), method: (opts && opts.method) || "GET", body: opts && opts.body ? JSON.parse(opts.body) : null };
    fetchCalls.push(entry);
    return fetchHandler(entry);
  };

  // Load memory-skills.js WITHOUT impact-confirm.js first to verify fail-closed!
  """ + mem_src + r"""

  const api1 = globalThis.WolfeDenMemorySkills.init({});
  // Verify RULES.md card and all 8 action buttons exist
  for (const id of [
    "rulesMemCard", "rulesMemEditor", "rulesMemPill", "rulesEntriesPill", "rulesMemMeter",
    "resetAllMemBtn", "clearAllMemBtn", "memoryResetStatus",
    "resetUserMemBtn", "clearUserMemBtn",
    "resetPackMemBtn", "clearPackMemBtn",
    "resetRulesMemBtn", "clearRulesMemBtn",
  ]) {
    assert.ok(dom.document.getElementById(id), "Expected element #" + id);
  }
  // Idempotent on re-init: still 3 cards in grid
  const api = globalThis.WolfeDenMemorySkills.init({});
  assert.strictEqual(dom.grid.children.length, 3, "Repeated init must not duplicate RULES.md card");

  // 1) Fail-closed when WolfeDenImpactConfirm is unavailable
  fetchCalls = [];
  fetchHandler = (req) => {
    if (req.url === "/api/memory/defaults") return jsonResponse(200, makeDefaultsPayload());
    throw new Error("Should not call " + req.url + " when confirm module missing");
  };
  const fcRes = await api.resetMemoryDoc("rules", "default");
  assert.strictEqual(fcRes.ok, false);
  assert.strictEqual(fcRes.cancelled, true);
  assert.strictEqual(fetchCalls.filter((c) => c.url === "/api/memory/reset").length, 0);
  const statusEl = dom.document.getElementById("memoryResetStatus");
  assert.ok(statusEl.textContent.toLowerCase().includes("confirmation module"));

  // Fail-closed for Clear too
  fetchCalls = [];
  const fcClear = await api.resetMemoryDoc("user", "clear");
  assert.strictEqual(fcClear.ok, false);
  assert.strictEqual(fcClear.cancelled, true);
  assert.strictEqual(fetchCalls.length, 0);

  // Now load real impact-confirm.js module!
  """ + impact_src + r"""
  assert.ok(globalThis.WolfeDenImpactConfirm, "WolfeDenImpactConfirm loaded");

  // 2) Cancel flow for Reset to Defaults: fetches defaults, shows modal with preview, cancels => zero POST
  fetchCalls = [];
  fetchHandler = (req) => {
    if (req.url === "/api/memory/defaults") return jsonResponse(200, makeDefaultsPayload());
    throw new Error("Unexpected call on cancel: " + req.url);
  };
  const cancelPromise = api.resetMemoryDoc("rules", "default");
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(globalThis.WolfeDenImpactConfirm.isOpen(), true);
  // Check modal uses textContent (no innerHTML injection)
  const cancelBackdrop = dom.document.body.children.find((c) => c.classList.contains("wd-ic-backdrop"));
  assert.ok(cancelBackdrop, "Modal backdrop should be mounted");
  assert.ok(cancelBackdrop.textContent.includes("# Repo Default RULES"));
  assert.ok(cancelBackdrop.textContent.includes("<script>alert(1)</script>"));
  // Click Cancel
  const cancelBtn = cancelBackdrop.findAllByClass("wd-ic-cancel")[0];
  cancelBtn.click();
  const cancelRes = await cancelPromise;
  assert.strictEqual(cancelRes.cancelled, true);
  assert.strictEqual(fetchCalls.filter((c) => c.url === "/api/memory/defaults").length, 1);
  assert.strictEqual(fetchCalls.filter((c) => c.url === "/api/memory/reset").length, 0);

  // 3) Confirm Reset for all 4 kinds ("rules", "user", "memory", "all")
  for (const kind of ["rules", "user", "memory", "all"]) {
    fetchCalls = [];
    const backupKey = kind === "all" ? "rules" : kind;
    const backupPath = "C:\\\\sandbox\\\\backups\\\\" + backupKey.toUpperCase() + "-20261228T050000Z.md";
    fetchHandler = (req) => {
      if (req.url === "/api/memory/defaults") return jsonResponse(200, makeDefaultsPayload());
      if (req.url === "/api/memory/reset") {
        return jsonResponse(200, {
          ok: true,
          mode: "default",
          backups: { [backupKey]: backupPath },
          state: makeMemoryState(),
        });
      }
      if (req.url === "/api/memory") return jsonResponse(200, makeMemoryState());
      if (req.url.startsWith("/api/skills/proposals")) return jsonResponse(200, { proposals: [] });
      if (req.url === "/api/skills/audit") return jsonResponse(200, { in_sync: true, skills: [] });
      return jsonResponse(404, { error: "unknown" });
    };
    const p = api.resetMemoryDoc(kind, "default");
    await new Promise((r) => setTimeout(r, 10));
    const bd = dom.document.body.children.find((c) => c.classList.contains("wd-ic-backdrop"));
    assert.ok(bd, "modal must open for reset " + kind);
    const confirmBtn = bd.findAllByClass("wd-ic-confirm")[0];
    confirmBtn.click();
    const res = await p;
    assert.strictEqual(res.ok, true, "reset failed for " + kind);
    const resetCall = fetchCalls.find((c) => c.url === "/api/memory/reset");
    assert.ok(resetCall, "POST /api/memory/reset missing for " + kind);
    assert.strictEqual(resetCall.method, "POST");
    assert.deepStrictEqual(resetCall.body, { kind, mode: "default", confirm: true, sync: true });
    assert.ok(statusEl.innerHTML.includes(backupKey.toUpperCase() + "-20261228T050000Z.md"));
    assert.ok(fetchCalls.some((c) => c.url === "/api/memory"), "Memory state must refresh after reset");
    assert.strictEqual(dom.document.getElementById("rulesMemEditor").value, "# Rules Updated\\n- Rule 1");
    assert.strictEqual(dom.document.getElementById("rulesEntriesPill").textContent, "1 rule");
  }

  // 4) Confirm Clear opens high-severity modal, skips /api/memory/defaults, sends mode:"clear"
  fetchCalls = [];
  const hostileBackup = "C:\\\\bak\\\\<img src=x onerror=alert(1)><script>boom()</script>.md";
  fetchHandler = (req) => {
    if (req.url === "/api/memory/reset") {
      return jsonResponse(200, {
        ok: true,
        mode: "clear",
        backups: { memory: hostileBackup },
        state: makeMemoryState(),
      });
    }
    if (req.url === "/api/memory") return jsonResponse(200, makeMemoryState());
    if (req.url.startsWith("/api/skills/proposals")) return jsonResponse(200, { proposals: [] });
    if (req.url === "/api/skills/audit") return jsonResponse(200, { in_sync: true, skills: [] });
    throw new Error("Unexpected fetch in clear flow: " + req.url);
  };
  const clearP = api.resetMemoryDoc("memory", "clear");
  await new Promise((r) => setTimeout(r, 10));
  const clearBd = dom.document.body.children.find((c) => c.classList.contains("wd-ic-backdrop"));
  assert.ok(clearBd, "clear modal must open");
  assert.ok(clearBd.findAllByClass("wd-ic-sev-high").length === 1, "clear modal must use high severity");
  clearBd.findAllByClass("wd-ic-confirm")[0].click();
  const clearRes = await clearP;
  assert.strictEqual(clearRes.ok, true);
  assert.strictEqual(fetchCalls.filter((c) => c.url === "/api/memory/defaults").length, 0);
  const clearCall = fetchCalls.find((c) => c.url === "/api/memory/reset");
  assert.deepStrictEqual(clearCall.body, { kind: "memory", mode: "clear", confirm: true, sync: true });
  // XSS check on status banner HTML
  assert.ok(!statusEl.innerHTML.includes("<script>"), "raw <script> must be escaped");
  assert.ok(!statusEl.innerHTML.includes("<img "), "raw <img> must be escaped");
  assert.ok(statusEl.innerHTML.includes("&lt;script&gt;boom()&lt;/script&gt;"));

  // 5) GET /api/memory/defaults failure aborts cleanly (no modal, no POST)
  fetchCalls = [];
  fetchHandler = () => jsonResponse(500, { error: "defaults boom" });
  const defErrRes = await api.resetMemoryDoc("user", "default");
  assert.strictEqual(defErrRes.ok, false);
  assert.strictEqual(globalThis.WolfeDenImpactConfirm.isOpen(), false);
  assert.strictEqual(fetchCalls.filter((c) => c.url === "/api/memory/reset").length, 0);
  assert.ok(dom.memErr.textContent.includes("defaults boom"));

  // 6) POST /api/memory/reset error handling: 403, 400, network 0
  for (const tc of [
    { name: "403", respond: () => jsonResponse(403, { error: "Human/CEO approval required", code: "human_approval_required" }), expect: "Human/CEO approval" },
    { name: "400", respond: () => jsonResponse(400, { error: "budget_exceeded", code: "budget_exceeded" }), expect: "budget_exceeded" },
    { name: "network", respond: () => Promise.reject(new Error("ECONNREFUSED")), expect: "ECONNREFUSED" },
  ]) {
    fetchCalls = [];
    fetchHandler = (req) => {
      if (req.url === "/api/memory/reset") return tc.respond();
      throw new Error("Unexpected " + req.url);
    };
    const ep = api.resetMemoryDoc("rules", "clear");
    await new Promise((r) => setTimeout(r, 10));
    const ebd = dom.document.body.children.find((c) => c.classList.contains("wd-ic-backdrop"));
    ebd.findAllByClass("wd-ic-confirm")[0].click();
    const eres = await ep;
    assert.strictEqual(eres.ok, false, tc.name + " should fail");
    assert.ok(statusEl.textContent.includes(tc.expect), tc.name + " status missing: " + statusEl.textContent);
    assert.ok(dom.memErr.textContent.includes(tc.expect), tc.name + " memErr missing: " + dom.memErr.textContent);
  }

  // 7) renderMemoryState backwards compatibility when st.rules is omitted
  api.renderMemoryState({
    user: { content: "# Only User", budget: 500 },
    memory: { content: "# Only Memory", budget: 800 },
  });
  assert.strictEqual(dom.userEd.value, "# Only User");
  assert.strictEqual(dom.packEd.value, "# Only Memory");

  assert.ok(toasts.some((t) => t.opts && t.opts.kind === "ok"), "success toast should use kind:'ok'");
  console.log("DOM_FLOWS_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("DOM_FLOWS_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
