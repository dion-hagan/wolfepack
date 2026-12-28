"""wp-bl9.9 — Den Lead Model Stack Save & Rotate Seat impact modal.

Hermetic coverage for the standing two-action modal shown when the human
changes Settings -> Den Lead -> Model Stack while a Den Lead seat is live.
Nothing here touches live state: the Node harnesses run in TemporaryDirectory
sandboxes with a fake DOM, and the backend tests reuse the isolated
``_HermeticDenLeadMixin`` (temp paths + stubbed launches) from test_den_lead.

1. Module contract — ``js/den-lead-stack-modal.js`` exports the pure
   ``needsModal`` gate + ``askStackSwitch``, builds every node with
   textContent (zero innerHTML), and follows the impact-confirm IIFE pattern.
2. CSS token parity — the appended wp-bl9.9 section of
   ``css/impact-confirm.css`` is CSS-variable-only (no hex literals) and adds
   the stack-compare cells + secondary ghost button classes.
3. Static wiring — index.html loads the module after impact-confirm.js and
   before the inline app script; ``saveDenLeadSettings`` gates on
   ``needsModal``, fails closed when the dialog module is unavailable,
   PATCHes before launching with ``force_new: true`` on rotate, and keeps the
   wp-bl9.8 metadata-only payload lines. server.py carries the outgoing
   seat's identity onto the successor inside ``_boot_den_lead_seat``.
4. Node harness — the real module under a fake DOM (gate truth table, dialog
   structure, rotate/metadata/cancel exits, Escape/backdrop, Tab trap,
   single instance, XSS literal) and the verbatim ``saveDenLeadSettings``
   from index.html driven through stubbed fetch/DOM:
   live+changed -> modal -> rotate = PATCH then force_new launch;
   metadata = PATCH only; unchanged stack or offline seat = direct save;
   cancel = zero fetches; missing module = fail closed.
5. Backend — PATCH /api/den-lead and POST /api/den-lead/launch (including
   ``force_new`` rotation) stay Human-only (403 human_approval_required for
   agents); force_new rotation rebinds den-lead.json, carries the custom
   seat title onto the successor, and leaves the old seat's meta untouched
   (running work is never killed); metadata-only save never rebinds.
6. Monolith Freeze --strict over the live working diff, plus the bead's
   own +25/+25 net-line budget for index.html and server.py.
7. Docs parity — faq.md, guide.html and the guide-app.js offline fallback
   all describe the modal while keeping every wp-bl9.8 pinned phrase.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT / "packages" / "wolfeden") not in sys.path:
    sys.path.insert(0, str(ROOT / "packages" / "wolfeden"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MODAL_JS = ROOT / "packages" / "wolfeden" / "js" / "den-lead-stack-modal.js"
IMPACT_CSS = ROOT / "packages" / "wolfeden" / "css" / "impact-confirm.css"
INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"
SERVER_PY = ROOT / "packages" / "wolfeden" / "server.py"
GUIDE_HTML = ROOT / "packages" / "wolfeden" / "guide.html"
GUIDE_APP_JS = ROOT / "packages" / "wolfeden" / "js" / "guide-app.js"
FAQ_MD = ROOT / "docs" / "faq.md"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"

# The wp-bl9.9 bead gate: the two frozen files may grow at most this much net.
FROZEN_NET_LIMIT = 25

SARA_CUSTOM = "🦊 Sara · Den Lead"
DEN_FAQ_SLUG = "why-didnt-the-den-lead-switch-to-the-new-model-stack-i-saved"

MODULE_SRC = MODAL_JS.read_text(encoding="utf-8")
INDEX_TEXT = INDEX_HTML.read_text(encoding="utf-8")
SERVER_TEXT = SERVER_PY.read_text(encoding="utf-8")


def _text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _node_available() -> bool:
    return shutil.which("node") is not None


def _python_exe() -> str:
    """A launchable interpreter.

    Under some sandboxes ``sys.executable`` points at a shadow path that does
    not exist on disk, so subprocess launches fail with WinError 2. Fall back
    to PATH-resolved ``python`` in that case.
    """
    if sys.executable and pathlib.Path(sys.executable).exists():
        return sys.executable
    return shutil.which("python") or "python"


def _run_node_script(script: str) -> str:
    """Run a JS harness in a throwaway temp dir; skip when node is absent."""
    if not _node_available():
        raise unittest.SkipTest("node not available for JS harness")
    with tempfile.TemporaryDirectory(prefix="wp-bl9-9-node-") as td:
        script_path = pathlib.Path(td) / "h.js"
        script_path.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [shutil.which("node"), str(script_path)],
            capture_output=True, encoding="utf-8", errors="replace",
            timeout=120, cwd=td,
        )
    if proc.returncode != 0:
        raise AssertionError(
            "node harness failed (rc=%s):\n%s" % (proc.returncode, (proc.stderr or "")[-4000:])
        )
    return proc.stdout or ""


# --- Shared fake-DOM prelude (same spirit as tests/test_impact_confirm_ui.py) --
_JS_PRELUDE = r"""
function assert(c, m) { if (!c) throw new Error("assert failed: " + m); }
function makeFakeDoc() {
  var keyListeners = [];
  function makeEl(tag) {
    var el = {
      tagName: String(tag).toUpperCase(),
      children: [], parentNode: null, textContent: "",
      attrs: {}, disabled: false, value: "", checked: false, id: "",
      listeners: {},
      classList: {
        _c: {},
        add: function (c) { this._c[c] = true; },
        remove: function (c) { delete this._c[c]; },
        toggle: function (c, on) {
          if (on === undefined) on = !this._c[c];
          if (on) this._c[c] = true; else delete this._c[c];
        },
        contains: function (c) { return Boolean(this._c[c]); },
      },
      setAttribute: function (k, v) { this.attrs[k] = String(v); if (k === "id") this.id = String(v); },
      getAttribute: function (k) { return this.attrs[k] === undefined ? null : this.attrs[k]; },
      appendChild: function (c) { c.parentNode = this; this.children.push(c); return c; },
      removeChild: function (c) {
        var i = this.children.indexOf(c);
        if (i >= 0) this.children.splice(i, 1);
        c.parentNode = null;
        return c;
      },
      addEventListener: function (t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); },
      removeEventListener: function (t, fn) {
        var a = this.listeners[t] || [];
        var i = a.indexOf(fn);
        if (i >= 0) a.splice(i, 1);
      },
      focus: function () { docRef.activeElement = this; },
      dispatchEvent: function (ev) {
        ev.target = ev.target || this;
        var a = (this.listeners[ev.type] || []).slice();
        for (var i = 0; i < a.length; i++) a[i].call(this, ev);
        return true;
      },
    };
    return el;
  }
  var body = makeEl("body");
  var docRef = {
    body: body,
    activeElement: null,
    createElement: function (tag) { return makeEl(tag); },
    addEventListener: function (type, fn, capture) {
      if (capture) keyListeners.push({ type: type, fn: fn });
    },
    removeEventListener: function (type, fn) {
      for (var i = keyListeners.length - 1; i >= 0; i--) {
        if (keyListeners[i].type === type && keyListeners[i].fn === fn) keyListeners.splice(i, 1);
      }
    },
    contains: function (node) {
      var n = node;
      while (n) { if (n === body) return true; n = n.parentNode; }
      return false;
    },
    getElementById: function () { return null; },
    dispatchDocKeydown: function (key) {
      var ev = { type: "keydown", key: key, preventDefault: function () {}, stopPropagation: function () {} };
      keyListeners.slice().forEach(function (e) { e.fn(ev); });
    },
  };
  return docRef;
}
function _walk(root, fn) {
  (root.children || []).forEach(function (c) { fn(c); _walk(c, fn); });
}
function findByClass(root, cls) {
  var out = [];
  _walk(root, function (c) { if (c.classList && c.classList.contains(cls)) out.push(c); });
  return out;
}
function findAllTags(root, tag) {
  var out = [];
  _walk(root, function (c) { if (c.tagName === tag) out.push(c); });
  return out;
}
"""


def _load_module_js() -> str:
    return (
        "var MODULE_SRC = " + json.dumps(MODULE_SRC) + ";\n"
        "function loadModule(win, doc) {\n"
        "  globalThis.window = win;\n"
        "  globalThis.document = doc;\n"
        "  var f = new Function(MODULE_SRC);\n"
        "  f();\n"
        "  return win.WolfeDenLeadStackModal;\n"
        "}\n"
    )


# =============================================================================
# 1. Module contract (static text checks)
# =============================================================================
class TestStackModalModuleContract(unittest.TestCase):
    def test_iife_and_exports(self):
        self.assertIn("(function (global) {", MODULE_SRC)
        self.assertIn('})(typeof window !== "undefined" ? window : globalThis);', MODULE_SRC)
        self.assertIn("global.WolfeDenLeadStackModal = {", MODULE_SRC)
        for export in ("needsModal:", "askStackSwitch:", "isOpen:", "close:", "normalizeSpec:"):
            self.assertIn(export, MODULE_SRC, export)

    def test_result_constants(self):
        self.assertIn('var RESULT_ROTATE = "rotate";', MODULE_SRC)
        self.assertIn('var RESULT_METADATA = "metadata";', MODULE_SRC)
        self.assertIn('var RESULT_CANCEL = "cancel";', MODULE_SRC)

    def test_zero_innerhtml(self):
        # Skip the leading doc comment (it states the rule); code must never use it.
        code = MODULE_SRC[MODULE_SRC.index("*/") + 2:]
        self.assertNotIn("innerHTML", code)
        self.assertNotIn("outerHTML", code)
        self.assertNotIn("insertAdjacentHTML", code)
        self.assertNotIn("document.write", code)

    def test_gate_is_pure_and_trimmed(self):
        self.assertIn("function needsModal(currentStackId, targetStackId, seatLive)", MODULE_SRC)
        self.assertIn("if (!seatLive) return false;", MODULE_SRC)

    def test_escape_capture_phase_and_single_instance(self):
        self.assertIn('d.addEventListener("keydown", onDocKeydown, true);', MODULE_SRC)
        self.assertIn("if (ev.stopPropagation) ev.stopPropagation();", MODULE_SRC)
        self.assertIn('if (current || !d || !d.body) { resolve(RESULT_CANCEL); return; }', MODULE_SRC)

    def test_reuses_impact_confirm_classes(self):
        for cls in ("wd-ic-backdrop", "wd-ic-modal", "wd-ic-pill", "wd-ic-title",
                    "wd-ic-target-name", "wd-ic-detail", "wd-ic-impacts", "wd-ic-actions"):
            self.assertIn(cls, MODULE_SRC, cls)

    def test_no_fetch_inside_module(self):
        # The dialog never mutates anything itself; the call site does.
        self.assertNotIn("fetch(", MODULE_SRC)


# =============================================================================
# 2. CSS token parity (vars only, no new hex literals)
# =============================================================================
class TestStackModalCss(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = _text(IMPACT_CSS)
        marker = "Den Lead Model Stack switch modal (wp-bl9.9)"
        begin = cls.css.index(marker)
        end = cls.css.index("/* Tablet:", begin)
        cls.section = cls.css[begin:end]

    def test_section_adds_stack_compare_classes(self):
        for cls_name in (".wd-ic-stack-compare", ".wd-ic-stack-cell", ".is-target",
                         ".wd-ic-stack-label", ".wd-ic-stack-name", ".wd-ic-stack-arrow",
                         ".wd-ic-secondary"):
            self.assertIn(cls_name, self.section, cls_name)

    def test_section_is_vars_only_no_hex(self):
        hexes = re.findall(r"#[0-9a-fA-F]{3,8}\b", self.section)
        self.assertEqual(hexes, [], f"hex literal in wp-bl9.9 CSS section: {hexes}")
        self.assertIn("var(--", self.section)

    def test_whole_file_hex_set_unchanged(self):
        # Only the two button-gradient mirror hexes may exist in the file.
        hexes = set(re.findall(r"#[0-9a-fA-F]{3,8}\b", self.css))
        self.assertLessEqual(hexes, {"#efaa64", "#1a140f"})

    def test_phone_bottom_sheet_rules_untouched(self):
        self.assertIn(".wd-ic-actions { flex-direction: column-reverse; }", self.css)
        self.assertIn(".wd-ic-btn { min-height: 44px; width: 100%; }", self.css)


# =============================================================================
# 3. Static wiring (index.html + server.py)
# =============================================================================
class TestStackModalWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tag_modal = '<script src="/js/den-lead-stack-modal.js"></script>'
        cls.tag_impact = '<script src="/js/impact-confirm.js"></script>'
        m = re.search(r"async function saveDenLeadSettings\(\) \{.*?\n  \}", INDEX_TEXT, re.S)
        cls.save_fn = m.group(0) if m else ""
        m2 = re.search(r"def _boot_den_lead_seat\(.*?\n(?=def )", SERVER_TEXT, re.S)
        cls.boot_fn = m2.group(0) if m2 else ""

    def test_module_tag_loads_after_impact_confirm_before_app_use(self):
        self.assertIn(self.tag_modal, INDEX_TEXT)
        i_impact = INDEX_TEXT.index(self.tag_impact)
        i_modal = INDEX_TEXT.index(self.tag_modal)
        i_use = INDEX_TEXT.index("async function saveDenLeadSettings()")
        self.assertLess(i_impact, i_modal)
        self.assertLess(i_modal, i_use)

    def test_save_fn_extracts(self):
        self.assertTrue(self.save_fn.startswith("async function saveDenLeadSettings()"))

    def test_save_fn_gates_on_needs_modal(self):
        self.assertIn("window.WolfeDenLeadStackModal", self.save_fn)
        self.assertIn("sm.needsModal(prevStack, payload.model_stack_id, seatLive)", self.save_fn)
        self.assertIn("findLiveDenLeadSession(state.denLead || {})", self.save_fn)

    def test_save_fn_fails_closed_without_dialog_module(self):
        self.assertIn("Confirmation module unavailable", self.save_fn)
        self.assertIn('typeof sm.askStackSwitch !== "function"', self.save_fn)

    def test_save_fn_rotate_branch_patches_then_launches_force_new(self):
        i_patch = self.save_fn.index('fetch("/api/den-lead"')
        i_launch = self.save_fn.index('fetch("/api/den-lead/launch"')
        self.assertGreater(i_launch, i_patch)
        self.assertIn("force_new: true", self.save_fn)
        self.assertIn('stackChoice === "rotate"', self.save_fn)
        self.assertIn("Seat rotated to", self.save_fn)

    def test_save_fn_metadata_and_cancel_branches(self):
        self.assertIn("Cancelled — Den Lead settings unchanged.", self.save_fn)
        self.assertIn('"Saved ✓"', self.save_fn)
        self.assertIn("Stack saved, but seat rotation failed:", self.save_fn)

    def test_save_fn_keeps_bl98_metadata_payload(self):
        self.assertIn('thread_id: getVal("dlThreadSelect") || null', self.save_fn)
        self.assertIn('model_stack_id: getVal("dlModelStackSelect") || "claude"', self.save_fn)
        self.assertIn('alpha_handle: getVal("dlAlphaSelect") || null', self.save_fn)

    def test_boot_fn_carries_identity_to_successor(self):
        self.assertTrue(self.boot_fn.startswith("def _boot_den_lead_seat"))
        self.assertIn("wp-bl9.9", self.boot_fn)
        self.assertIn("resolve_den_lead_successor_title(", self.boot_fn)
        self.assertIn("carry_den_lead_identity(", self.boot_fn)
        self.assertIn('if old_tid and new_tid and new_tid != old_tid:', self.boot_fn)

    def test_boot_fn_carry_never_breaks_launch(self):
        i_carry = self.boot_fn.index("carry_den_lead_identity(")
        tail = self.boot_fn[i_carry:]
        self.assertIn("except Exception:", tail)
        # The carry sits after the rebind and before the 202 response.
        self.assertLess(self.boot_fn.index("carry_den_lead_identity("),
                        self.boot_fn.index("return 202, {"))


# =============================================================================
# 4a. Node harness — pure gate + dialog structure/exits (fake DOM)
# =============================================================================
class TestStackModalNodeDialog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        script = (
            _JS_PRELUDE
            + _load_module_js()
            + r"""
async function main() {
  var win = {};
  var doc = makeFakeDoc();
  var modal = loadModule(win, doc);
  assert(modal, "module exported");
  assert(modal.RESULTS.ROTATE === "rotate" && modal.RESULTS.METADATA === "metadata"
         && modal.RESULTS.CANCEL === "cancel", "results exported");

  // --- needsModal truth table (pure gate) ---
  assert(modal.needsModal("claude", "neon", true) === true, "live+changed -> modal");
  assert(modal.needsModal("claude", "claude", true) === false, "unchanged -> no modal");
  assert(modal.needsModal("claude", "neon", false) === false, "offline -> no modal");
  assert(modal.needsModal("claude", "", true) === false, "empty target -> no modal");
  assert(modal.needsModal(" neon ", "neon", true) === false, "whitespace trims");
  assert(modal.needsModal(null, "neon", true) === true, "null current changed");
  assert(modal.needsModal("claude", "neon", 1) === true, "truthy seatLive");
  assert(modal.needsModal("claude", "neon", "no") === true, "truthy seatLive string");

  // --- normalizeSpec defaults ---
  var ns = modal.normalizeSpec({ currentStackName: "Claude Pack", targetStackName: "Neon Pack" });
  assert(ns.title === "Switch Den Lead Model Stack?", "default title");
  assert(ns.rotateLabel === "Save & Rotate Seat to Neon Pack", "default rotate label");
  assert(ns.metadataLabel === "Save Metadata Only", "default metadata label");
  assert(ns.cancelLabel === "Cancel", "default cancel label");
  assert(ns.impacts.length === 4, "four default impacts");
  assert(ns.detail.indexOf("Settings → Den Lead") >= 0, "default detail mentions the setting");
  var nsRun = modal.normalizeSpec({ targetStackName: "Neon Pack", seatStatus: "running" });
  assert(nsRun.detail.indexOf("(running)") >= 0, "seat status in detail");
  var nsCust = modal.normalizeSpec({ targetStackName: "Neon Pack", rotateLabel: "Go", metadataLabel: "Meta", cancelLabel: "No" });
  assert(nsCust.rotateLabel === "Go" && nsCust.metadataLabel === "Meta" && nsCust.cancelLabel === "No", "custom labels");

  // --- dialog structure ---
  var prevFocus = doc.createElement("button");
  doc.body.appendChild(prevFocus);
  prevFocus.focus();
  var p = modal.askStackSwitch({ currentStackName: "Claude Pack", targetStackName: "Neon Pack", seatTitle: "🦊 Sara · Den Lead" });
  assert(modal.isOpen(), "isOpen after ask");
  var bds = findByClass(doc.body, "wd-ic-backdrop");
  assert(bds.length === 1, "one backdrop");
  var mEl = findByClass(bds[0], "wd-ic-modal")[0];
  assert(mEl.classList.contains("wd-ic-sev-moderate"), "moderate severity class");
  assert(mEl.getAttribute("role") === "alertdialog" && mEl.getAttribute("aria-modal") === "true", "aria dialog");
  assert(findByClass(mEl, "wd-ic-pill")[0].textContent === "Moderate impact", "pill text");
  assert(findByClass(mEl, "wd-ic-title")[0].textContent === "Switch Den Lead Model Stack?", "title rendered");
  var cells = findByClass(mEl, "wd-ic-stack-cell");
  assert(cells.length === 2, "two compare cells");
  assert(!cells[0].classList.contains("is-target") && cells[1].classList.contains("is-target"), "target cell accented");
  var names = findByClass(mEl, "wd-ic-stack-name").map(function (n) { return n.textContent; });
  assert(names[0] === "Claude Pack" && names[1] === "Neon Pack", "compare names current->target");
  assert(findByClass(mEl, "wd-ic-stack-arrow").length === 1, "arrow between cells");
  assert(findByClass(mEl, "wd-ic-target-name")[0].textContent === "🦊 Sara · Den Lead", "seat title shown");
  var lis = findByClass(mEl, "wd-ic-impacts")[0].children;
  assert(lis.length === 4, "four impact bullets");
  var btns = findByClass(mEl, "wd-ic-btn");
  assert(btns.length === 3, "three buttons");
  assert(btns[0].textContent === "Cancel", "cancel label");
  assert(btns[1].textContent === "Save Metadata Only", "metadata label");
  assert(btns[2].textContent === "Save & Rotate Seat to Neon Pack", "rotate label names the target");
  assert(btns[0].classList.contains("wd-ic-cancel") && btns[1].classList.contains("wd-ic-secondary")
         && btns[2].classList.contains("wd-ic-confirm"), "button classes");
  assert(doc.activeElement === btns[0], "focus starts on Cancel");

  // --- single instance: second ask resolves cancel, first stays open ---
  var p2 = modal.askStackSwitch({ targetStackName: "Codex Pack" });
  assert((await p2) === "cancel", "double ask cancels");
  assert(modal.isOpen() && findByClass(doc.body, "wd-ic-backdrop").length === 1, "first dialog untouched");

  // --- rotate exit ---
  btns[2].dispatchEvent({ type: "click", target: btns[2] });
  assert((await p) === "rotate", "rotate resolves rotate");
  assert(!modal.isOpen(), "closed after rotate");
  assert(findByClass(doc.body, "wd-ic-backdrop").length === 0, "backdrop removed");
  assert(doc.activeElement === prevFocus, "focus restored to opener");

  // --- metadata exit ---
  var p3 = modal.askStackSwitch({ targetStackName: "Neon Pack" });
  var b3 = findByClass(doc.body, "wd-ic-btn")[1];
  b3.dispatchEvent({ type: "click", target: b3 });
  assert((await p3) === "metadata", "metadata resolves metadata");

  // --- escape exit (capture phase) ---
  var p4 = modal.askStackSwitch({ targetStackName: "Neon Pack" });
  doc.dispatchDocKeydown("Escape");
  assert((await p4) === "cancel", "escape cancels");

  // --- backdrop exit vs inner click ---
  var p5 = modal.askStackSwitch({ targetStackName: "Neon Pack" });
  var bd5 = findByClass(doc.body, "wd-ic-backdrop")[0];
  bd5.dispatchEvent({ type: "click", target: bd5 });
  assert((await p5) === "cancel", "backdrop click cancels");
  var p6 = modal.askStackSwitch({ targetStackName: "Neon Pack" });
  var inner = findByClass(doc.body, "wd-ic-modal")[0];
  inner.dispatchEvent({ type: "click", target: inner });
  assert(modal.isOpen(), "inner click keeps the dialog open");

  // --- Tab trap wraps across the three buttons ---
  var btns6 = findByClass(doc.body, "wd-ic-btn");
  btns6[2].focus();
  doc.dispatchDocKeydown("Tab");
  assert(doc.activeElement === btns6[0], "Tab wraps forward to Cancel");
  doc.dispatchDocKeydown("Tab");
  assert(doc.activeElement === btns6[1], "Tab moves to Save Metadata Only");
  doc.dispatchDocKeydown("Escape");
  await p6;

  // --- zero XSS: markup in the seat title renders literally ---
  var p7 = modal.askStackSwitch({ targetStackName: "Neon Pack", seatTitle: "<img src=x onerror=alert(1)>" });
  var bd7 = findByClass(doc.body, "wd-ic-backdrop")[0];
  assert(findByClass(bd7, "wd-ic-target-name")[0].textContent === "<img src=x onerror=alert(1)>", "markup stays text");
  assert(findAllTags(bd7, "IMG").length === 0, "no img element created");
  findByClass(bd7, "wd-ic-btn")[0].dispatchEvent({ type: "click", target: findByClass(bd7, "wd-ic-btn")[0] });
  await p7;

  // --- close() exits cancel ---
  var p8 = modal.askStackSwitch({ targetStackName: "Neon Pack" });
  modal.close();
  assert((await p8) === "cancel", "close resolves cancel");
  assert(!modal.isOpen(), "closed");

  console.log("DIALOG_OK");
}
main().then(function () {}, function (e) { console.error(e && e.stack || e); process.exit(1); });
"""
        )
        cls.stdout = _run_node_script(script)

    def test_dialog_harness_passes(self):
        self.assertIn("DIALOG_OK", self.stdout)


# =============================================================================
# 4b. Node harness — verbatim saveDenLeadSettings handler simulation
# =============================================================================
_HANDLER_JS_TEMPLATE = r"""
__PRELUDE__
__MODULE_LOADER__
var FN_SRC = __FN_SRC__;
var PATCH_OK = { ok: true, status: 200, body: { ok: true, den_lead: { alpha_handle: "sara", model_stack_id: "neon", thread_id: "harness:dl-old" } } };
var LAUNCH_OK = { ok: true, status: 202, body: { ok: true, reused: false, thread_id: "harness:dl-new", id: "harness:dl-new", den_lead: { model_stack_id: "neon", thread_id: "harness:dl-new" } } };

function seedDom(doc, cfg) {
  var reg = {};
  function seed(id, props) {
    var n = doc.createElement("div");
    n.id = id;
    Object.keys(props).forEach(function (k) { n[k] = props[k]; });
    reg[id] = n;
    return n;
  }
  seed("dlStatusText", { textContent: "" });
  seed("dlSaveBtn", { disabled: false });
  seed("dlAlphaSelect", { value: "sara" });
  seed("dlThreadSelect", { value: "" });
  seed("dlModelStackSelect", { value: cfg.stackValue });
  seed("dlDirectWakeSelect", { value: "only_when_no_live_lead" });
  seed("dlSolvePermsCheck", { checked: true });
  doc.getElementById = function (id) { return reg[id] || null; };
  return reg;
}

async function runScenario(cfg) {
  var win = {};
  var doc = makeFakeDoc();
  var reg = seedDom(doc, cfg);
  if (cfg.withModule !== false) loadModule(win, doc);
  var fetchCalls = [];
  var responses = (cfg.responses || []).slice();
  function fetchStub(url, opts) {
    fetchCalls.push({
      url: url,
      method: (opts && opts.method) || "GET",
      body: opts && opts.body ? JSON.parse(opts.body) : null,
    });
    var r = responses.length ? responses.shift() : { ok: true, status: 200, body: {} };
    return Promise.resolve({ ok: r.ok, status: r.status, json: function () { return Promise.resolve(r.body); } });
  }
  var state = {
    view: cfg.view || "threads",
    denLead: { alpha_handle: "sara", model_stack_id: cfg.prevStack, thread_id: "harness:dl-old", live_session_title: "🦊 Sara · Den Lead" },
  };
  var selected = [];
  var viewSwitches = [];
  var fn = new Function("state", "document", "window", "fetch", "findLiveDenLeadSession", "stackProfileList",
    "renderDenLeadCard", "renderDenLeadSettings", "renderSidebar", "fetchProjects", "fetchSessions", "fetchDenLead",
    "switchView", "renderM4Surfaces", "selectSession", "return (" + FN_SRC + ")");
  // fn() executes the new-Function wrapper, which binds the dependency params
  // in scope and *returns* the inner saveDenLeadSettings function expression;
  // calling it runs the handler and yields its promise.
  var handler = fn(state, doc, win, fetchStub,
    function () { return cfg.seatLive ? { id: "harness:dl-old" } : null; },
    function () {
      return [{ id: "claude", name: "Claude Pack" }, { id: "neon", name: "Neon Pack" },
              { id: "codex", name: "Codex Pack" }, { id: "hybrid", name: "Hybrid Pack" }];
    },
    function () {}, function () {}, function () {},
    function () { return Promise.resolve(); },
    function () { return Promise.resolve(); },
    function () { return Promise.resolve(); },
    function (v) { viewSwitches.push(v); },
    function () {},
    function (tid) { selected.push(tid); return Promise.resolve(); });
  var p = handler();
  var openedNow = findByClass(doc.body, "wd-ic-backdrop").length;
  if (cfg.clickLabel) {
    var btns = findByClass(doc.body, "wd-ic-btn");
    var btn = null;
    for (var i = 0; i < btns.length; i++) { if (btns[i].textContent === cfg.clickLabel) btn = btns[i]; }
    assert(btn, "button not found: " + cfg.clickLabel);
    btn.dispatchEvent({ type: "click", target: btn });
  }
  for (var t = 0; t < 60; t++) { await new Promise(function (r) { setTimeout(r, 0); }); }
  await p;
  return {
    fetchCalls: fetchCalls,
    status: reg.dlStatusText.textContent,
    disabled: reg.dlSaveBtn.disabled,
    selected: selected,
    viewSwitches: viewSwitches,
    openedNow: openedNow,
    backdropsAfter: findByClass(doc.body, "wd-ic-backdrop").length,
    denLeadStack: (state.denLead || {}).model_stack_id,
  };
}

async function main() {
  // A: live seat + changed stack + Save & Rotate Seat -> PATCH then force_new launch.
  var a = await runScenario({
    prevStack: "claude", stackValue: "neon", seatLive: true, view: "cards",
    clickLabel: "Save & Rotate Seat to Neon Pack",
    responses: [PATCH_OK, LAUNCH_OK],
  });
  assert(a.openedNow === 1, "A: modal opened");
  assert(a.fetchCalls.length === 2, "A: two fetches, got " + JSON.stringify(a.fetchCalls.map(function (c) { return c.url; })));
  assert(a.fetchCalls[0].url === "/api/den-lead" && a.fetchCalls[0].method === "PATCH", "A: PATCH first");
  assert(a.fetchCalls[0].body.model_stack_id === "neon", "A: PATCH carries the new stack");
  assert(a.fetchCalls[1].url === "/api/den-lead/launch" && a.fetchCalls[1].method === "POST", "A: launch second");
  assert(a.fetchCalls[1].body.force_new === true, "A: launch forces a fresh seat");
  assert(a.status === "Seat rotated to Neon Pack ✓", "A: success status, got " + a.status);
  assert(a.disabled === false, "A: save button re-enabled");
  assert(JSON.stringify(a.selected) === JSON.stringify(["harness:dl-new"]), "A: selected the new seat");
  assert(JSON.stringify(a.viewSwitches) === JSON.stringify(["threads"]), "A: switched to threads view");
  assert(a.backdropsAfter === 0, "A: modal removed");
  assert(a.denLeadStack === "neon", "A: state.denLead updated");
  console.log("SCENARIO_A_OK");

  // B: live seat + changed stack + Save Metadata Only -> PATCH only.
  var b = await runScenario({
    prevStack: "claude", stackValue: "neon", seatLive: true,
    clickLabel: "Save Metadata Only", responses: [PATCH_OK],
  });
  assert(b.openedNow === 1, "B: modal opened");
  assert(b.fetchCalls.length === 1 && b.fetchCalls[0].url === "/api/den-lead", "B: PATCH only");
  assert(b.status === "Saved ✓", "B: saved status");
  console.log("SCENARIO_B_OK");

  // C: unchanged stack (live seat) -> no modal, direct save.
  var c = await runScenario({ prevStack: "claude", stackValue: "claude", seatLive: true, responses: [PATCH_OK] });
  assert(c.openedNow === 0, "C: no modal");
  assert(c.fetchCalls.length === 1 && c.fetchCalls[0].url === "/api/den-lead", "C: direct PATCH");
  assert(c.status === "Saved ✓", "C: saved status");
  console.log("SCENARIO_C_OK");

  // D: changed stack but offline seat -> no modal, direct save.
  var d = await runScenario({ prevStack: "claude", stackValue: "neon", seatLive: false, responses: [PATCH_OK] });
  assert(d.openedNow === 0, "D: no modal");
  assert(d.fetchCalls.length === 1 && d.fetchCalls[0].url === "/api/den-lead", "D: direct PATCH");
  assert(d.status === "Saved ✓", "D: saved status");
  console.log("SCENARIO_D_OK");

  // E: cancel -> zero fetches, unchanged settings, button re-enabled.
  var e = await runScenario({
    prevStack: "claude", stackValue: "neon", seatLive: true,
    clickLabel: "Cancel", responses: [PATCH_OK],
  });
  assert(e.openedNow === 1, "E: modal opened");
  assert(e.fetchCalls.length === 0, "E: nothing saved");
  assert(e.status === "Cancelled — Den Lead settings unchanged.", "E: cancel status");
  assert(e.disabled === false, "E: save button re-enabled");
  assert(e.backdropsAfter === 0, "E: modal removed");
  console.log("SCENARIO_E_OK");

  // F: dialog module missing + gate would fire -> fail closed, no save.
  var f = await runScenario({ withModule: false, prevStack: "claude", stackValue: "neon", seatLive: true });
  assert(f.openedNow === 0, "F: no dialog to open");
  assert(f.fetchCalls.length === 0, "F: nothing saved");
  assert(f.status === "Confirmation module unavailable — reload the page before switching stacks.", "F: visible fail-closed message");
  assert(f.disabled === false, "F: save button untouched");
  console.log("SCENARIO_F_OK");

  // F2: dialog module missing + unchanged stack -> inline gate passes, direct save.
  var f2 = await runScenario({ withModule: false, prevStack: "claude", stackValue: "claude", seatLive: true, responses: [PATCH_OK] });
  assert(f2.fetchCalls.length === 1 && f2.status === "Saved ✓", "F2: direct save without the module");
  console.log("SCENARIO_F2_OK");

  // G: PATCH rejected (403 human_approval_required) -> surface the error, never launch.
  var g = await runScenario({
    prevStack: "claude", stackValue: "neon", seatLive: true,
    clickLabel: "Save & Rotate Seat to Neon Pack",
    responses: [{ ok: false, status: 403, body: { error: "human_approval_required" } }],
  });
  assert(g.fetchCalls.length === 1 && g.fetchCalls[0].url === "/api/den-lead", "G: no launch after failed PATCH");
  assert(g.status === "human_approval_required", "G: server error surfaced");
  console.log("SCENARIO_G_OK");

  // H: PATCH ok but rotation launch fails -> metadata save kept, failure visible.
  var h = await runScenario({
    prevStack: "claude", stackValue: "neon", seatLive: true,
    clickLabel: "Save & Rotate Seat to Neon Pack",
    responses: [PATCH_OK, { ok: false, status: 500, body: { error: "boom" } }],
  });
  assert(h.fetchCalls.length === 2, "H: PATCH + launch attempted");
  assert(h.status === "Stack saved, but seat rotation failed: boom", "H: partial-failure status");
  console.log("SCENARIO_H_OK");

  console.log("HANDLER_OK");
}
main().then(function () {}, function (e) { console.error(e && e.stack || e); process.exit(1); });
"""


class TestSaveDenLeadHandlerNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        m = re.search(r"async function saveDenLeadSettings\(\) \{.*?\n  \}", INDEX_TEXT, re.S)
        if not m:
            raise AssertionError("saveDenLeadSettings not found in index.html")
        cls.fn_src = m.group(0)
        script = (
            _HANDLER_JS_TEMPLATE
            .replace("__PRELUDE__", _JS_PRELUDE)
            .replace("__MODULE_LOADER__", _load_module_js())
            .replace("__FN_SRC__", json.dumps(cls.fn_src))
        )
        cls.stdout = _run_node_script(script)

    def test_all_handler_scenarios_pass(self):
        for marker in ("SCENARIO_A_OK", "SCENARIO_B_OK", "SCENARIO_C_OK", "SCENARIO_D_OK",
                       "SCENARIO_E_OK", "SCENARIO_F_OK", "SCENARIO_F2_OK",
                       "SCENARIO_G_OK", "SCENARIO_H_OK", "HANDLER_OK"):
            self.assertIn(marker, self.stdout, marker)

    def test_handler_extraction_is_the_live_function(self):
        self.assertIn("WolfeDenLeadStackModal", self.fn_src)
        self.assertTrue(self.fn_src.rstrip().endswith("}"))


# =============================================================================
# 5. Backend — human-only boundary + rotation identity carry (hermetic HTTP)
# =============================================================================
from tests.test_den_lead import _HermeticDenLeadMixin  # noqa: E402  (installs the sandbox)
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402


class TestDenLeadStackRotationBackend(_HermeticDenLeadMixin, unittest.TestCase):
    def _read_config(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def _write_config(self, cfg):
        self.config_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    def _meta(self, tid):
        run_id = tid.split(":", 1)[1] if ":" in tid else tid
        p = self.runs_dir / ("%s.meta.json" % run_id)
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def _bind_seat(self):
        st, body = self._req("PATCH", "/api/den-lead", {"alpha_handle": "sara", "model_stack_id": "claude"})
        self.assertEqual(st, 200, body)
        st, body = self._req("POST", "/api/den-lead/launch", {})
        self.assertEqual(st, 202, body)
        return body["thread_id"]

    def test_patch_and_force_new_launch_are_human_only(self):
        tid = self._bind_seat()
        tok = _server._issue_thread_token(tid, project_id="", tier="den_lead", alpha_handle="sara")
        # The seat's own token may not PATCH its stack, nor rotate itself.
        st, body = self._req("PATCH", "/api/den-lead", {"model_stack_id": "neon"}, headers=self._auth(tok))
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")
        st, body = self._req("POST", "/api/den-lead/launch", {"force_new": True}, headers=self._auth(tok))
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")
        # Nothing moved: still bound to the original seat on the original stack.
        dl = _projects.load_den_lead()
        self.assertEqual(dl["thread_id"], tid)
        self.assertEqual(dl["model_stack_id"], "claude")

    def test_force_new_rotation_carries_title_and_spares_old_seat(self):
        old_tid = self._bind_seat()
        # The first boot had no outgoing thread: no identity was invented.
        self.assertFalse(self._read_config().get("custom_titles", {}).get(old_tid))
        # The seat is mid-turn (the fake launcher wrote "done"; make it running).
        run_id = old_tid.split(":", 1)[1]
        meta_p = self.runs_dir / ("%s.meta.json" % run_id)
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        meta["status"] = "running"
        meta_p.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        # The human renamed the seat.
        cfg = self._read_config()
        cfg["custom_titles"] = {old_tid: SARA_CUSTOM}
        self._write_config(cfg)

        # Save Metadata Only first (the modal's secondary action): rebind-free.
        st, body = self._req("PATCH", "/api/den-lead", {"model_stack_id": "neon"})
        self.assertEqual(st, 200, body)
        self.assertEqual(_projects.load_den_lead()["thread_id"], old_tid)

        # Now rotate: force_new boots a fresh seat on the new stack.
        st, body = self._req("POST", "/api/den-lead/launch", {"force_new": True})
        self.assertEqual(st, 202, body)
        self.assertFalse(body["reused"])
        new_tid = body["thread_id"]
        self.assertNotEqual(new_tid, old_tid)
        self.assertEqual(body["den_lead"]["model_stack_id"], "neon")

        # den-lead.json rebound to the successor on the new stack.
        dl = _projects.load_den_lead()
        self.assertEqual(dl["thread_id"], new_tid)
        self.assertEqual(dl["model_stack_id"], "neon")

        # The custom title carried onto the successor (config + run meta).
        cfg2 = self._read_config()
        self.assertEqual((cfg2.get("custom_titles") or {}).get(new_tid), SARA_CUSTOM)
        meta2 = self._meta(new_tid)
        self.assertIsNotNone(meta2)
        self.assertEqual(meta2.get("display_title"), SARA_CUSTOM)
        self.assertTrue(meta2.get("is_renamed"))

        # The old seat was never killed: its meta is untouched and still running.
        meta1 = self._meta(old_tid)
        self.assertIsNotNone(meta1)
        self.assertEqual(meta1.get("status"), "running")

    def test_rotation_without_custom_title_carries_persona_title(self):
        old_tid = self._bind_seat()
        st, body = self._req("PATCH", "/api/den-lead", {"model_stack_id": "neon"})
        self.assertEqual(st, 200, body)
        st, body = self._req("POST", "/api/den-lead/launch", {"force_new": True})
        self.assertEqual(st, 202, body)
        new_tid = body["thread_id"]
        self.assertNotEqual(new_tid, old_tid)
        meta2 = self._meta(new_tid)
        self.assertIsNotNone(meta2)
        # "<Persona> · Den Lead" fallback: the resolver always yields a title.
        self.assertEqual(meta2.get("display_title"), "Sara · Den Lead")

    def test_metadata_only_save_never_rebinds_or_carries(self):
        tid = self._bind_seat()
        cfg = self._read_config()
        cfg["custom_titles"] = {tid: SARA_CUSTOM}
        self._write_config(cfg)
        st, body = self._req("PATCH", "/api/den-lead", {"model_stack_id": "neon"})
        self.assertEqual(st, 200, body)
        dl = _projects.load_den_lead()
        self.assertEqual(dl["thread_id"], tid)          # seat binding unchanged
        self.assertEqual(dl["model_stack_id"], "neon")  # metadata updated
        # No successor exists: the custom title stayed on the old seat only.
        titles = self._read_config().get("custom_titles") or {}
        self.assertEqual(titles.get(tid), SARA_CUSTOM)
        self.assertEqual(len(titles), 1)


# =============================================================================
# 6. Monolith Freeze + the bead's +25/+25 net-line budget
# =============================================================================
class TestMonolithFreezeBudget(unittest.TestCase):
    def test_freeze_strict_passes_on_working_diff(self):
        proc = subprocess.run(
            [_python_exe(), str(FREEZE_SCRIPT), "--strict"],
            capture_output=True, encoding="utf-8", errors="replace",
            cwd=str(ROOT), timeout=180,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout or "") + "\n" + (proc.stderr or ""))
        self.assertIn("PASS", proc.stdout or "")

    def test_net_line_budget_plus_25(self):
        proc = subprocess.run(
            ["git", "diff", "--numstat", "HEAD", "--",
             "packages/wolfeden/index.html", "packages/wolfeden/server.py"],
            capture_output=True, encoding="utf-8", errors="replace",
            cwd=str(ROOT), timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or "")
        nets = {}
        for line in (proc.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            added, deleted, path = parts[0], parts[1], parts[2]
            if added == "-" or deleted == "-":
                continue
            nets[path] = nets.get(path, 0) + int(added) - int(deleted)
        for path in ("packages/wolfeden/index.html", "packages/wolfeden/server.py"):
            self.assertLessEqual(
                nets.get(path, 0), FROZEN_NET_LIMIT,
                "%s grew net %s lines (budget +%s)" % (path, nets.get(path, 0), FROZEN_NET_LIMIT),
            )


# =============================================================================
# 7. Docs parity (faq.md + guide.html + guide-app.js fallback)
# =============================================================================
class TestStackModalDocs(unittest.TestCase):
    def test_faq_entry_documents_the_modal_and_keeps_manual_steps(self):
        faq = _text(FAQ_MD)
        begin = faq.index('### "Why didn\'t the Den Lead switch to the new Model Stack I saved?"')
        end = faq.index("### ", begin + 10)
        entry = faq[begin:end]
        self.assertIn("confirmation modal", entry)
        self.assertIn("Save & Rotate Seat to the new stack", entry)
        self.assertIn("Save Metadata Only", entry)
        self.assertIn("**Cancel** changes nothing", entry)
        self.assertIn("durable context", entry)
        # The wp-bl9.8 five-step manual fallback survives verbatim.
        for step in range(1, 6):
            self.assertIn("\n  %d." % step, entry, "manual step %d missing" % step)
        for phrase in ("Power User", "1. Den Lead", "(Auto - launch on demand)",
                       "Save Den Lead", "Launch / Focus Den Lead Seat",
                       "PATCH /api/den-lead", "POST /api/den-lead/launch",
                       '"force_new": true', "Human/CEO-only"):
            self.assertIn(phrase, entry, phrase)

    def test_guide_html_documents_the_modal_in_all_three_places(self):
        guide = _text(GUIDE_HTML)
        self.assertIn("Save &amp; Rotate Seat</strong> vs <strong>Save Metadata Only</strong> modal (wp-bl9.9)", guide)
        self.assertIn("is a modal pick when the seat is live, and a two-step manual move otherwise", guide)
        self.assertIn("opens the <strong>Save &amp; Rotate Seat</strong> vs <strong>Save Metadata Only</strong> modal", guide)
        # wp-bl9.8 pinned guide facts survive.
        self.assertIn("Den Lead Model Stack &amp; Seat Thread", guide)
        self.assertIn("two-step manual move", guide)
        self.assertIn("Three stack-switch paths", guide)
        self.assertIn("stack_cutover", guide)

    def test_guide_app_fallback_documents_the_modal_within_window(self):
        js = _text(GUIDE_APP_JS)
        base = js.index('slug: "%s"' % DEN_FAQ_SLUG)
        window = js[base:base + 3000]
        self.assertIn("Save & Rotate Seat to the new stack", window)
        self.assertIn("Save Metadata Only", window)
        self.assertIn("confirmation modal" if "confirmation modal" in window else "opens a modal", window)
        # wp-bl9.8 pinned fallback phrases survive inside the 3000-char window.
        for phrase in ("Launch / Focus Den Lead Seat", "force_new",
                       "(Auto - launch on demand)", "stack_cutover",
                       "_rotate_den_lead_on_failover", "den-lead.json"):
            self.assertIn(phrase, window, phrase)


# =============================================================================
# 8. File hygiene
# =============================================================================
class TestStackModalFileHygiene(unittest.TestCase):
    def test_lf_without_bom(self):
        for path in (MODAL_JS, IMPACT_CSS, INDEX_HTML, SERVER_PY, GUIDE_HTML,
                     GUIDE_APP_JS, FAQ_MD):
            raw = path.read_bytes()
            self.assertNotIn(b"\r\n", raw, "CRLF found in %s" % path.name)
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM found in %s" % path.name)


if __name__ == "__main__":
    unittest.main(verbosity=2)