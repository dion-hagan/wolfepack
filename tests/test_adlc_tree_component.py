#!/usr/bin/env python3
"""Hermetic tests for the shared interactive ADLC execution tree (Bead wp-06a.97).

Three groups:

1. HTTP serving -- the ``/css/adlc-tree.css`` and ``/js/adlc-tree.js`` static
   routes and both host pages (``/about``, ``/guide``) over a real in-process
   server: 200s, correct content types, byte-identical assets, and the mount
   containers present on both pages.
2. Static gates -- LF/no-BOM/UTF-8 hygiene, zero duplication between the two
   host pages (one shared build), zero external CDN assets, the global
   timezone rule, full ``.adlc-*`` CSS scoping, 3-selector light-theme parity,
   reduced-motion CSS + JS support, responsive media queries, adlc- prefixed
   keyframes, hardware-scrubbed generic copy, the public JS API surface, the
   three markdown doc links, no production reference to the prototype file,
   and ``node --check`` syntax validity.
3. Node DOM harness -- a hermetic mini-DOM shim (this repo has no jsdom) that
   requires ``packages/wolfeden/js/adlc-tree.js`` and drives the real
   component: render counts and prototype geometry, playback controls and the
   phase engine, popover hover/pin/Escape/outside-click behaviour, popover
   position clamping math, travelling-packet animation, idempotent
   double-mount with per-instance marker uniqueness, reduced-motion
   start-paused behaviour, ``DOMContentLoaded`` auto-mount, and text-only
   rendering (zero ``innerHTML`` writes).

100% hermetic: ``tests._isolation.install_test_sandbox()`` runs at module
load before ``server`` is imported, the HTTP server binds an ephemeral
loopback port, every Node run happens in a per-test
``tempfile.TemporaryDirectory``, and no live WolfeDen state is read or
written.
"""

from __future__ import annotations

import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
MODULE_JS = WOLFEDEN_DIR / "js" / "adlc-tree.js"
MODULE_CSS = WOLFEDEN_DIR / "css" / "adlc-tree.css"
ABOUT_HTML = WOLFEDEN_DIR / "about.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
README_MD = ROOT / "README.md"
WORKFLOW_MD = ROOT / "docs" / "workflow.md"
HARNESS_MD = ROOT / "docs" / "wiki" / "Harness-Architecture.md"

CSS_LINK = '<link rel="stylesheet" href="/css/adlc-tree.css">'
JS_SCRIPT = '<script src="/js/adlc-tree.js" defer></script>'
ABOUT_MOUNT = ('<div id="aboutAdlcTreeMount" class="adlc-tree-mount" '
               'data-adlc-tree="sprint-walkthrough"></div>')
GUIDE_MOUNT = ('<div id="guideAdlcTreeMount" class="adlc-tree-mount" '
               'data-adlc-tree="sprint-walkthrough"></div>')

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing the wolfeden server so module-level
# state paths are redirected away from live ~/.wolfepack / ~/.claude state.
_isolation.install_test_sandbox()

import server as _server  # noqa: E402


# ---------------------------------------------------------------------------
# Shared extraction helpers (house patterns, same recipe as test_about_page.py)
# ---------------------------------------------------------------------------


def _attr_slice(html: str, attr_marker: str) -> str:
    """The full markup of the single element carrying ``attr_marker``.

    ``attr_marker`` is an exact attribute fragment such as ``id="hearthCard"``
    and must occur exactly once. The slice runs from the opening ``<`` through
    the matching close tag (depth counting).
    """
    assert html.count(attr_marker) == 1, "marker not unique: %r" % attr_marker
    attr_idx = html.index(attr_marker)
    open_start = html.rfind("<", 0, attr_idx)
    tag_match = re.match(r"<([a-zA-Z][a-zA-Z0-9-]*)", html[open_start:])
    assert tag_match, "no opening tag found for marker %r" % attr_marker
    tag = tag_match.group(1)
    pattern = re.compile(r"</?%s\b[^>]*>" % re.escape(tag), re.I)
    depth = 1
    pos = html.index(">", attr_idx) + 1
    while depth > 0:
        match = pattern.search(html, pos)
        assert match, "unbalanced <%s> for marker %r" % (tag, attr_marker)
        depth += -1 if match.group(0).startswith("</") else 1
        pos = match.end()
    return html[open_start:pos]


def _element_slice(html: str, element_id: str) -> str:
    """The full markup of the element carrying ``id="<element_id>"``."""
    return _attr_slice(html, 'id="%s"' % element_id)


def _css_selector_problems(css_text: str) -> list:
    """Return every scoping violation in ``css_text``.

    Rules (Bead wp-06a.97): every selector outside an @-rule context must
    contain ``.adlc-`` -- the component may only ever style its own subtree,
    never host page elements like ``body`` or ``.btn``; ``@keyframes`` names
    must start with ``adlc-``; keyframe step selectors (``from``/``to``/
    percentages) are exempt because they live inside the named block.
    """
    text = re.sub(r"/\*.*?\*/", "", css_text, flags=re.S)
    problems = []
    stack = []  # (selector text, inside @keyframes)
    seg_start = 0
    for i, ch in enumerate(text):
        if ch == "{":
            sel = text[seg_start:i].strip()
            inside_kf = stack[-1][1] if stack else False
            if sel.startswith("@"):
                parts = sel.split(None, 1)
                head = parts[0].lower()
                if head == "@keyframes":
                    name = parts[1].strip() if len(parts) > 1 else ""
                    if not name.startswith("adlc-"):
                        problems.append("keyframes not adlc- prefixed: @keyframes %s" % name)
                    stack.append((sel, True))
                else:
                    stack.append((sel, False))
            elif inside_kf:
                stack.append((sel, True))
            else:
                for part in sel.split(","):
                    part = part.strip()
                    if part and ".adlc-" not in part:
                        problems.append("unscoped selector: %r" % part)
                stack.append((sel, False))
            seg_start = i + 1
        elif ch == "}":
            if stack:
                stack.pop()
            seg_start = i + 1
    return problems


# ---------------------------------------------------------------------------
# Node harness plumbing (house pattern from test_comms_tree_ui.py)
# ---------------------------------------------------------------------------

_JS_HELPERS = r"""
function assert(cond, msg) { if (!cond) throw new Error('ASSERT: ' + msg); }
function eq(actual, expected, msg) {
  if (actual !== expected) {
    throw new Error('ASSERT: ' + msg + ' (got ' + JSON.stringify(actual) + ', want ' + JSON.stringify(expected) + ')');
  }
}
function near(actual, expected, msg) {
  if (Math.abs(actual - expected) > 0.15) {
    throw new Error('ASSERT: ' + msg + ' (got ' + actual + ', want ~' + expected + ')');
  }
}
function done(out) { console.log(JSON.stringify(Object.assign({ ok: true }, out || {}))); }
function pxNum(el, prop) { return parseFloat(el.style[prop]); }
function qAll(node, sel) { return node.querySelectorAll(sel); }
function one(node, sel) {
  const n = qAll(node, sel)[0];
  if (!n) throw new Error('ASSERT: missing ' + sel);
  return n;
}
function btnByLabel(node, label) {
  const btns = qAll(node, '.adlc-btn');
  for (let i = 0; i < btns.length; i++) if (btns[i].textContent === label) return btns[i];
  throw new Error('ASSERT: no .adlc-btn labelled ' + label);
}
"""

# A hand-rolled mini-DOM covering exactly the surface adlc-tree.js touches.
# It extends the tests/test_comms_tree_ui.py convention with: SVG
# createElementNS, createTextNode, path geometry parsed from the `d` attribute,
# window.matchMedia, a requestAnimationFrame queue, interval timers and
# document-level queries/children.
_JS_DOM = r"""
function makeShimDom() {
  const htmlWrites = [];

  function makeClassList() {
    const set = new Set();
    return {
      _set: set,
      add: function () { for (let i = 0; i < arguments.length; i++) set.add(String(arguments[i])); },
      remove: function () { for (let i = 0; i < arguments.length; i++) set.delete(String(arguments[i])); },
      contains: function (c) { return set.has(String(c)); },
      toggle: function (c, force) {
        const on = force === undefined ? !set.has(String(c)) : !!force;
        if (on) set.add(String(c)); else set.delete(String(c));
        return on;
      },
    };
  }

  function matches(el, sel) {
    if (!el || typeof el.tagName === 'undefined') return false; // text nodes etc.
    sel = String(sel).trim();
    const mAttr = sel.match(/^\[([^\]=]+)(?:=["']?([^"'\]]*)["']?)?\]$/);
    if (mAttr) {
      const name = mAttr[1];
      if (mAttr[2] === undefined) return el.hasAttribute(name);
      return el.getAttribute(name) === mAttr[2];
    }
    if (sel.charAt(0) === '.') return el.classList.contains(sel.slice(1));
    if (sel.charAt(0) === '#') return el.id === sel.slice(1);
    return el.tagName === sel.toUpperCase();
  }

  // Path geometry from the `d` attribute (M/L/C anchors, chords x1.12) -- the
  // same estimation the component falls back to without native SVG APIs.
  function parseAnchors(d) {
    const anchors = [];
    const re = /([MMLLC])\s*(-?[\d.]+)[ ,]+(-?[\d.]+)(?:[ ,]+(-?[\d.]+)[ ,]+(-?[\d.]+)[ ,]+(-?[\d.]+)[ ,]+(-?[\d.]+))?/g;
    let m;
    while ((m = re.exec(String(d || '')))) {
      if (m[1] === 'C') anchors.push([parseFloat(m[6]), parseFloat(m[7])]);
      else anchors.push([parseFloat(m[2]), parseFloat(m[3])]);
    }
    return anchors;
  }
  function anchorsOf(el) {
    if (!el._anchors) el._anchors = parseAnchors(el.getAttribute('d') || '');
    return el._anchors;
  }
  function pathLen(anchors) {
    let total = 0;
    for (let i = 1; i < anchors.length; i++) {
      total += Math.hypot(anchors[i][0] - anchors[i - 1][0], anchors[i][1] - anchors[i - 1][1]) * 1.12;
    }
    return total || 100;
  }
  function pathPoint(anchors, dist) {
    if (!anchors.length) return { x: 0, y: 0 };
    if (anchors.length === 1) return { x: anchors[0][0], y: anchors[0][1] };
    const total = pathLen(anchors);
    let remain = Math.max(0, Math.min(dist, total));
    for (let i = 1; i < anchors.length; i++) {
      const dx = anchors[i][0] - anchors[i - 1][0];
      const dy = anchors[i][1] - anchors[i - 1][1];
      const seg = Math.hypot(dx, dy) * 1.12;
      if (remain <= seg || i === anchors.length - 1) {
        const f = seg > 0 ? remain / seg : 0;
        return { x: anchors[i - 1][0] + dx * f, y: anchors[i - 1][1] + dy * f };
      }
      remain -= seg;
    }
    const last = anchors[anchors.length - 1];
    return { x: last[0], y: last[1] };
  }

  function makeEl(tag) {
    const cls = makeClassList();
    const el = {
      tagName: String(tag).toUpperCase(),
      id: '',
      attrs: Object.create(null),
      style: {},
      children: [],
      parentNode: null,
      listeners: Object.create(null),
      _text: '',
      offsetWidth: 0,
      offsetHeight: 0,
      scrollLeft: 0,
      classList: cls,
    };
    Object.defineProperty(el, 'className', {
      get: function () { return Array.from(cls._set).join(' '); },
      set: function (v) {
        cls._set.clear();
        String(v == null ? '' : v).split(/\s+/).filter(Boolean).forEach(function (c) { cls._set.add(c); });
      },
    });
    Object.defineProperty(el, 'textContent', {
      get: function () {
        if (el.children.length) {
          let out = '';
          for (const c of el.children) out += c.textContent;
          return out;
        }
        return el._text;
      },
      set: function (v) { el._text = String(v); el.children.length = 0; },
    });
    Object.defineProperty(el, 'innerHTML', {
      get: function () { return ''; },
      set: function (v) { htmlWrites.push(String(v)); },
    });
    Object.defineProperty(el, 'firstChild', { get: function () { return el.children[0] || null; } });
    Object.defineProperty(el, 'parentElement', { get: function () { return el.parentNode; } });
    el.setAttribute = function (k, v) {
      el.attrs[k] = String(v);
      if (k === 'class') el.className = v;
    };
    el.getAttribute = function (k) { return el.attrs[k] !== undefined ? el.attrs[k] : null; };
    el.hasAttribute = function (k) { return el.attrs[k] !== undefined; };
    el.removeAttribute = function (k) { delete el.attrs[k]; };
    el.appendChild = function (child) {
      if (!child) return child;
      if (child.parentNode && child.parentNode !== el) child.parentNode.removeChild(child);
      child.parentNode = el;
      el.children.push(child);
      return child;
    };
    el.removeChild = function (child) {
      const i = el.children.indexOf(child);
      if (i !== -1) el.children.splice(i, 1);
      child.parentNode = null;
      return child;
    };
    el.contains = function (node) {
      let cur = node;
      while (cur) {
        if (cur === el) return true;
        cur = cur.parentNode;
      }
      return false;
    };
    el.closest = function () { return null; };
    el.matches = function (sel) { return matches(el, sel); };
    el.querySelectorAll = function (sel) {
      const out = [];
      (function walk(node) {
        for (const c of node.children) {
          if (matches(c, sel)) out.push(c);
          if (c.children) walk(c);
        }
      })(el);
      return out;
    };
    el.querySelector = function (sel) { return el.querySelectorAll(sel)[0] || null; };
    el.addEventListener = function (t, fn) { (el.listeners[t] = el.listeners[t] || []).push(fn); };
    el.removeEventListener = function (t, fn) {
      const ls = el.listeners[t];
      if (!ls) return;
      const i = ls.indexOf(fn);
      if (i !== -1) ls.splice(i, 1);
    };
    el.dispatch = function (type, ev) {
      ev = ev || {};
      if (!ev.type) ev.type = type;
      if (!ev.target) ev.target = el;
      let stopped = false;
      ev.stopPropagation = function () { stopped = true; };
      if (typeof ev.preventDefault !== 'function') ev.preventDefault = function () {};
      let cur = el;
      while (cur) {
        const ls = (cur.listeners && cur.listeners[type]) || [];
        for (let i = 0; i < ls.length; i++) ls[i].call(cur, ev);
        if (stopped) break;
        cur = cur.parentNode;
      }
      return ev;
    };
    el.getBoundingClientRect = function () {
      return { width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0, x: 0, y: 0 };
    };
    el.focus = function () { shimDoc.activeElement = el; };
    if (el.tagName === 'PATH') {
      el.getTotalLength = function () { return pathLen(anchorsOf(el)); };
      el.getPointAtLength = function (l) { return pathPoint(anchorsOf(el), l); };
    }
    return el;
  }

  const shimDoc = makeEl('#document');
  shimDoc.readyState = 'complete';
  shimDoc.hidden = false;
  shimDoc.activeElement = null;
  shimDoc._byId = Object.create(null);
  shimDoc.createElement = function (tag) { return makeEl(tag); };
  shimDoc.createElementNS = function (ns, tag) { const e = makeEl(tag); e.namespaceURI = ns; return e; };
  shimDoc.createTextNode = function (text) { return { nodeType: 3, textContent: String(text), parentNode: null }; };
  shimDoc.getElementById = function (id) { return shimDoc._byId[id] || null; };
  shimDoc._listenerCount = function (t) { return (shimDoc.listeners[t] || []).length; };

  return { doc: shimDoc, makeEl: makeEl, matches: matches, htmlWrites: htmlWrites };
}

function buildMountFixture(shim) {
  const doc = shim.doc;
  const about = shim.makeEl('div');
  about.id = 'aboutAdlcTreeMount';
  about.className = 'adlc-tree-mount';
  about.setAttribute('data-adlc-tree', 'sprint-walkthrough');
  doc._byId['aboutAdlcTreeMount'] = about;
  doc.appendChild(about);
  return { about: about };
}

function addSecondMount(shim) {
  const guide = shim.makeEl('div');
  guide.id = 'guideAdlcTreeMount';
  guide.className = 'adlc-tree-mount';
  guide.setAttribute('data-adlc-tree', 'sprint-walkthrough');
  shim.doc._byId['guideAdlcTreeMount'] = guide;
  shim.doc.appendChild(guide);
  return guide;
}

function installGlobals(shim) {
  const g = globalThis;
  const mmObjects = [];
  g.window = {};
  g.window.matchMedia = function (q) {
    const mm = {
      media: q,
      matches: Boolean(g.__reducedMotion),
      _listeners: [],
      addEventListener: function (t, fn) { if (t === 'change') mm._listeners.push(fn); },
      removeEventListener: function (t, fn) { const i = mm._listeners.indexOf(fn); if (i !== -1) mm._listeners.splice(i, 1); },
      addListener: function (fn) { mm._listeners.push(fn); },
      removeListener: function (fn) { const i = mm._listeners.indexOf(fn); if (i !== -1) mm._listeners.splice(i, 1); },
    };
    mmObjects.push(mm);
    return mm;
  };
  g.document = shim.doc;
  const timers = [];
  const cleared = [];
  let seq = 0;
  g.setInterval = function (fn, ms) { seq += 1; const id = seq; timers.push({ id: id, fn: fn, ms: ms }); return id; };
  g.clearInterval = function (id) {
    cleared.push(id);
    for (let i = 0; i < timers.length; i++) {
      if (timers[i].id === id) { timers.splice(i, 1); return; }
    }
  };
  const rafQueue = [];
  g.requestAnimationFrame = function (fn) { rafQueue.push(fn); return rafQueue.length; };
  g.cancelAnimationFrame = function () {};
  g.pumpRaf = function (ts) { const q = rafQueue.splice(0); for (const fn of q) fn(ts); return q.length; };
  return { timers: timers, cleared: cleared, mmObjects: mmObjects, rafQueue: rafQueue, pumpRaf: g.pumpRaf };
}
"""


def _adlc_script(body: str, ready_state: str = "complete", reduced: bool = False) -> str:
    """Assemble one standalone Node script: shim + fixture + the real module."""
    parts = [
        _JS_HELPERS,
        _JS_DOM,
        "const shim = makeShimDom();",
        "shim.doc.readyState = " + json.dumps(ready_state) + ";",
        "globalThis.__reducedMotion = " + ("true" if reduced else "false") + ";",
        "const fx = buildMountFixture(shim);",
        "const env = installGlobals(shim);",
        "const api = require(" + json.dumps(str(MODULE_JS)) + ");",
    ]
    return (
        "\n".join(parts)
        + "\n(async function () {\n"
        + body
        + "\n})().catch(function (err) {"
        + " console.error(err && err.stack ? err.stack : String(err));"
        + " process.exit(1); });\n"
    )


def _run_node(script: str):
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not on PATH")
    env = dict(os.environ)
    env["TZ"] = "UTC"
    with tempfile.TemporaryDirectory(prefix="adlc-tree-test-") as td:
        run_js = pathlib.Path(td) / "run.js"
        run_js.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(run_js)],
            capture_output=True, text=True, errors="replace",
            timeout=30, env=env, check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(
                "node harness failed (rc=%s)\nstdout:\n%s\nstderr:\n%s"
                % (proc.returncode, proc.stdout, proc.stderr)
            )
        return json.loads(proc.stdout.strip())


def _node(body: str, **kw):
    return _run_node(_adlc_script(body, **kw))


# ---------------------------------------------------------------------------
# Group 1: HTTP routes + static asset fence
# ---------------------------------------------------------------------------


class TestAdlcTreeHttpServing(unittest.TestCase):
    """The component's assets and both host pages, exercised over real HTTP."""

    @classmethod
    def setUpClass(cls):
        cls._log_patch = mock.patch.object(
            _server.WolfeDenHandler, "log_message", return_value=None)
        cls._log_patch.start()
        cls.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        except Exception:
            pass
        cls._thread.join(timeout=5)
        cls._log_patch.stop()

    def _get_raw(self, raw_target: str):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.httpd.server_address[1], timeout=5)
        try:
            conn.request("GET", raw_target)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, resp.getheader("Content-Type") or "", body
        finally:
            conn.close()

    def test_component_css_served(self):
        status, ctype, body = self._get_raw("/css/adlc-tree.css")
        self.assertEqual(status, 200)
        self.assertIn("text/css", ctype)
        self.assertEqual(body, MODULE_CSS.read_bytes())

    def test_component_js_served(self):
        status, ctype, body = self._get_raw("/js/adlc-tree.js")
        self.assertEqual(status, 200)
        self.assertIn("javascript", ctype)
        self.assertEqual(body, MODULE_JS.read_bytes())

    def test_about_serves_page_with_tree_mount(self):
        status, ctype, body = self._get_raw("/about")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b'id="aboutAdlcTreeMount"', body)
        self.assertIn(b'data-adlc-tree="sprint-walkthrough"', body)
        self.assertIn(b"/css/adlc-tree.css", body)
        self.assertIn(b"/js/adlc-tree.js", body)
        # The page is served byte-identical to the file on disk (no injection).
        self.assertEqual(body, ABOUT_HTML.read_bytes())

    def test_guide_serves_page_with_tree_mount(self):
        status, ctype, body = self._get_raw("/guide")
        self.assertEqual(status, 200)
        self.assertIn("text/html", ctype)
        self.assertIn(b'id="guideAdlcTreeMount"', body)
        self.assertIn(b'data-adlc-tree="sprint-walkthrough"', body)
        self.assertIn(b"/css/adlc-tree.css", body)
        self.assertIn(b"/js/adlc-tree.js", body)


# ---------------------------------------------------------------------------
# Group 2: static gates on the component, the host pages and the docs
# ---------------------------------------------------------------------------


class TestAdlcTreeStaticGates(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.css_bytes = MODULE_CSS.read_bytes()
        cls.js_bytes = MODULE_JS.read_bytes()
        cls.css = cls.css_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")
        cls.about = ABOUT_HTML.read_text(encoding="utf-8")
        cls.guide = GUIDE_HTML.read_text(encoding="utf-8")
        cls.readme = README_MD.read_text(encoding="utf-8")
        cls.workflow = WORKFLOW_MD.read_text(encoding="utf-8")
        cls.harness = HARNESS_MD.read_text(encoding="utf-8")

    # -- file hygiene --------------------------------------------------------

    def test_component_files_utf8_no_bom_lf(self):
        for name, data in (("css", self.css_bytes), ("js", self.js_bytes),
                           ("test file", pathlib.Path(__file__).read_bytes())):
            self.assertFalse(data.startswith(b"\xef\xbb\xbf"), "%s has a BOM" % name)
            self.assertNotIn(b"\r\n", data, "%s has CRLF line endings" % name)
            data.decode("utf-8")  # raises on invalid UTF-8

    # -- zero duplication: one shared build referenced by both pages ----------

    def test_zero_duplication_both_pages_share_one_build(self):
        for page_name, page, mount in (("about", self.about, ABOUT_MOUNT),
                                       ("guide", self.guide, GUIDE_MOUNT)):
            self.assertEqual(page.count(CSS_LINK), 1, page_name)
            self.assertEqual(page.count(JS_SCRIPT), 1, page_name)
            self.assertEqual(page.count('data-adlc-tree="sprint-walkthrough"'), 1, page_name)
            self.assertIn(mount, page, page_name)
            # stylesheet in <head>, deferred script just before </body>
            self.assertLess(page.index(CSS_LINK), page.index(JS_SCRIPT), page_name)
            self.assertLess(page.index(JS_SCRIPT), page.rindex("</body>"), page_name)
        # Both pages point at the exact same two asset URLs -- no per-page copy.
        self.assertEqual(self.about.count("/css/adlc-tree.css"), self.guide.count("/css/adlc-tree.css"))
        self.assertEqual(self.about.count("/js/adlc-tree.js"), self.guide.count("/js/adlc-tree.js"))

    def test_mount_containers_inside_host_sections(self):
        assembly = _element_slice(self.about, "assembly-line")
        self.assertIn("aboutAdlcTreeMount", assembly)
        home = _element_slice(self.guide, "page-home")
        self.assertIn("guideAdlcTreeMount", home)
        # /about: the mount sits below the section head, before the old card.
        self.assertLess(assembly.index("section-head"), assembly.index("aboutAdlcTreeMount"))
        self.assertLess(assembly.index("aboutAdlcTreeMount"), assembly.index("assembly-card"))
        # /guide: the mount sits inside Start Here, before the quickstart block.
        self.assertIn("feat-block", home)
        self.assertLess(home.index("guideAdlcTreeMount"), home.index("5-Minute Quickstart"))

    # -- zero DOM loss on /about (the exact lists test_about_page.py asserts) --

    def test_about_assembly_line_dom_fully_preserved(self):
        assembly = _element_slice(self.about, "assembly-line")
        stations = ("station-ceo", "station-den-lead", "station-alpha",
                    "station-beta", "station-pups", "station-shipped")
        for station_id in stations:
            self.assertIn('id="%s"' % station_id, assembly)
        for frag in ('id="assemblyControls"', 'id="forwardRail"', 'id="returnRail"',
                     'id="conveyorCard"', 'id="conveyorTrack"', 'id="envelopeInspector"',
                     'id="envelopeJson"', 'id="assemblyPlayPauseBtn"', 'id="assemblyStepBtn"',
                     'id="assemblyResetBtn"', 'id="scenarioHappyBtn"', 'id="scenarioEscalationBtn"',
                     'id="envelopeCopyBtn"'):
            self.assertIn(frag, assembly)
        for env_id in ("fwd-dispatch", "fwd-bridge", "fwd-claim", "fwd-howl",
                       "ret-blocked-pass", "ret-beta-done", "ret-den-fyi", "ret-live-focus"):
            self.assertIn('data-envelope="%s"' % env_id, assembly)
        self.assertIn('data-scenario="happy"', assembly)
        self.assertIn('data-scenario="escalation"', assembly)

    # -- strict CSP: zero external CDN assets ---------------------------------

    def test_no_external_cdn_assets(self):
        html_patterns = (
            re.compile(r'<script[^>]+src\s*=\s*["\']?https?:', re.I),
            re.compile(r'<link[^>]+href\s*=\s*["\']?https?:', re.I),
            re.compile(r'<img[^>]+src\s*=\s*["\']?https?:', re.I),
        )
        for page_name, page in (("about", self.about), ("guide", self.guide)):
            for pat in html_patterns:
                self.assertIsNone(pat.search(page), "%s references an external asset" % page_name)
        # CSS: no imports, no url() fetches, no absolute URLs at all (checked
        # against the code with comments stripped -- the header comment
        # documents this very guarantee and would otherwise self-match).
        css_code = re.sub(r"/\*.*?\*/", "", self.css, flags=re.S)
        self.assertNotIn("@import", css_code)
        self.assertNotIn("url(", css_code)
        self.assertNotIn("http", css_code)
        # JS: no remote URLs and no mechanism to load or inject one. (The
        # header's usage comment shows the local <script src="/js/...">
        # include, so tag patterns are checked on the host pages above and
        # the injection mechanisms are checked here.)
        for pat in (r"https://", r"document\.write", r"\.innerHTML\s*=",
                    r"\beval\s*\(", r"new\s+Function", r"\bfetch\s*\(",
                    r"XMLHttpRequest", r"createElement\(\s*['\"]script"):
            self.assertIsNone(re.search(pat, self.js), "js contains %s" % pat)

    # -- global rules ---------------------------------------------------------

    def test_timezone_rule(self):
        tz = re.compile(r"\b(?:PT|PST|PDT)\b")
        for name, text in (("css", self.css), ("js", self.js),
                           ("about", self.about), ("guide", self.guide)):
            self.assertIsNone(tz.search(text), "%s contains a timezone literal" % name)

    def test_generic_copy_hardware_scrub(self):
        banned = (r"\bRTX\b", r"\b5090\b", r"\bM4\b", r"\b48\s*GB\b", r"\b32\s*GB\b",
                  r"C:[\\/]+Users", "beatstash")
        for name, text in (("css", self.css), ("js", self.js)):
            for pat in banned:
                self.assertIsNone(re.search(pat, text, re.IGNORECASE),
                                  "%s leaks private hardware/copy: %s" % (name, pat))
        # Hardware is named by class in the public copy, never by model.
        self.assertIn("Local GPU", self.js)

    def test_no_production_reference_to_prototype(self):
        for name, text in (("css", self.css), ("js", self.js),
                           ("about", self.about), ("guide", self.guide)):
            self.assertNotIn("_prototype-adlc-tree", text, name)

    # -- CSS scoping / theming / motion / responsiveness -----------------------

    def test_css_fully_scoped_under_tree_root(self):
        problems = _css_selector_problems(self.css)
        self.assertEqual(problems, [], "unscoped CSS: %s" % problems)
        self.assertIn(".adlc-tree-root {", self.css)

    def test_light_theme_parity_three_selectors(self):
        for sel in (':root[data-theme="light"] .adlc-tree-root',
                    'body.theme-light .adlc-tree-root',
                    'body.light .adlc-tree-root'):
            self.assertIn(sel, self.css)

    def test_reduced_motion_css_and_js(self):
        self.assertIn("@media (prefers-reduced-motion: reduce)", self.css)
        self.assertIn("prefers-reduced-motion", self.js)
        self.assertIn("matchMedia", self.js)

    def test_responsive_media_queries(self):
        self.assertIn("@media (max-width: 960px)", self.css)
        self.assertIn("@media (max-width: 640px)", self.css)
        # The DAG keeps a min-width floor so narrow viewports scroll instead of
        # squashing; the stage (not the page) absorbs the overflow.
        self.assertIn("min-width", self.css)
        self.assertIn("overflow-x", self.css)

    def test_keyframes_prefixed(self):
        self.assertIn("@keyframes adlc-flow-dash", self.css)
        self.assertIn("@keyframes adlc-pulse-ring", self.css)

    # -- JS public API surface --------------------------------------------------

    def test_js_public_api_surface(self):
        for needle in ("WolfeDenAdlcTree", "module.exports", "function mount(",
                       "function mountAll(", "'[data-adlc-tree]'", "DOMContentLoaded",
                       "data-adlc-mounted", "WeakMap"):
            self.assertIn(needle, self.js)

    # -- markdown docs link the live tree ---------------------------------------

    def test_docs_link_the_live_tree(self):
        for name, text in (("README", self.readme), ("workflow", self.workflow),
                           ("harness", self.harness)):
            self.assertIn("http://127.0.0.1:4100/about#assembly-line", text, name)
            self.assertIn("http://127.0.0.1:4100/guide", text, name)
            # The "GitHub strips <script>" note must be present in all three.
            self.assertIn("<script>", text, name)

    # -- syntax -------------------------------------------------------------------

    def test_node_check(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not on PATH")
        proc = subprocess.run([node, "--check", str(MODULE_JS)],
                              capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)


# ---------------------------------------------------------------------------
# Group 3: Node DOM harness -- drive the real component through the shim
# ---------------------------------------------------------------------------


class TestAdlcTreeNodeHarness(unittest.TestCase):

    def test_renders_full_tree_and_controls(self):
        result = _node(r"""
const root = one(fx.about, '.adlc-tree-root');
eq(qAll(root, '[data-adlc-node]').length, 19, '19 circle nodes render');
eq(qAll(root, '[data-adlc-edge]').length, 24, '24 communication edges render');
eq(qAll(root, '.adlc-phase-pill').length, 10, '10 phase pills render');
eq(qAll(root, '.adlc-tier-lbl').length, 8, '8 tier guide labels render');
eq(qAll(root, '.adlc-tier-line').length, 7, '7 tier guide lines render');
eq(qAll(root, '.adlc-leg-item').length, 5, '5 legend items render');
eq(qAll(root, '.adlc-edge-badge-txt').length, 24, '24 edge labels render');
eq(one(root, '.adlc-dag').getAttribute('viewBox'), '0 0 1160 1000', 'dag viewBox matches the prototype');
eq(one(root, '.adlc-phase-counter').textContent, 'Phase 1 / 10', 'boots on phase 1');
eq(one(root, '.adlc-phase-counter').getAttribute('role'), 'status', 'counter is a live region');
// header + chip copy
eq(one(root, '.adlc-eyebrow').textContent, 'WolfeDen ADLC · Interactive Execution Tree', 'eyebrow');
eq(one(root, '.adlc-title').textContent, 'How a Real Feature Flows From Prompt to Production', 'title');
eq(one(root, '.adlc-feature-chip').textContent, 'Example: Team Billing Export & Slack Spend Alerts', 'feature chip');
// six controls, prototype order
const labels = qAll(root, '.adlc-btn').map(function (b) { return b.textContent; });
eq(labels.join('|'), '⏸ Pause|← Prev|Next →|↺ Reset|⚡ Full-Tree Flow|1×', 'six controls in prototype order');
// popover starts hidden
const pop = one(root, '.adlc-popover');
eq(pop.getAttribute('role'), 'tooltip', 'popover role');
eq(pop.getAttribute('aria-hidden'), 'true', 'popover hidden initially');
assert(!pop.classList.contains('adlc-visible'), 'popover not visible initially');
// prototype geometry preserved on a sample node (gate0: cx 745, cy 534, R 23)
const gate0 = root.querySelector("[data-adlc-node='gate0']");
assert(gate0, 'gate0 node exists');
const circles = qAll(gate0, 'circle');
const circle = circles.filter(function (c) { return c.classList.contains('adlc-node-circle'); })[0];
const halo = circles.filter(function (c) { return c.classList.contains('adlc-node-halo'); })[0];
eq(circle.getAttribute('cx'), '745', 'gate0 cx preserved');
eq(circle.getAttribute('cy'), '534', 'gate0 cy preserved');
eq(circle.getAttribute('r'), '23', 'node radius R=23 preserved');
eq(halo.getAttribute('r'), '25', 'halo radius R+2 preserved');
// Fidelity decision: the node ring carries NO inline tone stroke -- the
// stylesheet's border-strong governs, exactly like the verified prototype
// where the CSS rule outranks presentation attributes. Tone colors live on
// the halo (inline style var) instead.
assert(!circle.style.stroke, 'no inline stroke on the node circle');
eq(halo.style.stroke, 'var(--adlc-danger)', 'halo carries the tone as an inline style var');
// dataset spot checks
eq(api.DATASETS['sprint-walkthrough'].nodes.length, 19, 'dataset: 19 nodes');
eq(api.DATASETS['sprint-walkthrough'].edges.length, 24, 'dataset: 24 edges');
eq(api.DATASETS['sprint-walkthrough'].phases.length, 10, 'dataset: 10 phases');
// every named communication edge from the bead brief survived the extraction
const edgeLabels = qAll(root, '.adlc-edge-badge-txt').map(function (t) { return t.textContent; });
const mustKeep = ['1. User Ask', 'bd create', 'Bridge Dispatch', 'Tool call -> Gate-0 DENY/PAUSE',
  'Tier-2 -> /approvals', 'Tier-3 -> 403 Human-Only', 'howl run (Basalt $0)',
  'Spillover ($0 Helium/LAN)', '2B/2R Review ($0)', 'Squash merge (CI SHA)', '0-drop verified'];
for (const want of mustKeep) assert(edgeLabels.indexOf(want) !== -1, 'edge label preserved: ' + want);
done({ nodes: 19, edges: 24 });
""")
        self.assertTrue(result.get("ok"))
        self.assertEqual(result.get("nodes"), 19)
        self.assertEqual(result.get("edges"), 24)

    def test_playback_controls_phase_engine(self):
        _node(r"""
const root = one(fx.about, '.adlc-tree-root');
const counter = one(root, '.adlc-phase-counter');
const btnPlay = btnByLabel(root, '⏸ Pause');
const btnPrev = btnByLabel(root, '← Prev');
const btnNext = btnByLabel(root, 'Next →');
const btnReset = btnByLabel(root, '↺ Reset');
const btnAmbient = btnByLabel(root, '⚡ Full-Tree Flow');
const btnSpeed = btnByLabel(root, '1×');
// autoplay: one interval at the prototype's 4200ms base
eq(env.timers.length, 1, 'one auto-advance interval armed');
eq(env.timers[0].ms, 4200, 'base interval is 4200ms');
// the interval actually drives the phase engine
env.timers[0].fn();
eq(counter.textContent, 'Phase 2 / 10', 'interval advances to phase 2');
btnNext.dispatch('click');
eq(counter.textContent, 'Phase 3 / 10', 'Next advances');
btnPrev.dispatch('click');
eq(counter.textContent, 'Phase 2 / 10', 'Prev goes back');
// prev from phase 1 wraps to the last phase
btnReset.dispatch('click');
eq(counter.textContent, 'Phase 1 / 10', 'Reset returns to phase 1');
btnPrev.dispatch('click');
eq(counter.textContent, 'Phase 10 / 10', 'Prev wraps around to phase 10');
eq(qAll(root, '.adlc-node-g').filter(function (g) { return g.classList.contains('adlc-active'); }).length,
   3, 'phase 10 lights its 3 nodes');
// play/pause toggle
btnPlay.dispatch('click');
eq(btnPlay.textContent, '▶ Play', 'pause flips the label');
assert(!btnPlay.classList.contains('adlc-btn-primary'), 'paused button loses primary styling');
eq(env.timers.length, 0, 'pause clears the interval');
btnPlay.dispatch('click');
eq(btnPlay.textContent, '⏸ Pause', 'resume flips the label back');
eq(env.timers.length, 1, 'resume re-arms the interval');
// speed cycle: 1x -> 1.8x
btnSpeed.dispatch('click');
eq(btnSpeed.textContent, '1.8×', 'speed toggles to 1.8x');
eq(env.timers.length, 1, 'speed keeps exactly one interval');
eq(env.timers[0].ms, 2333, '1.8x interval is 2333ms');
// setPhase marks every flow 'adlc-fast' at 1.8x (CSS only animates active ones),
// so the visible fast flows are the intersection: active AND fast.
eq(qAll(root, '.adlc-edge-flow').filter(function (p) { return p.classList.contains('adlc-fast'); }).length,
   24, 'all flows carry the fast class at 1.8x (CSS gates animation on adlc-active)');
eq(qAll(root, '.adlc-edge-flow').filter(function (p) {
      return p.classList.contains('adlc-fast') && p.classList.contains('adlc-active');
   }).length,
   2, 'phase 10 has exactly 2 active fast flows');
btnSpeed.dispatch('click');
eq(btnSpeed.textContent, '1×', 'speed cycles back to 1x');
eq(env.timers[0].ms, 4200, '1x interval restored');
// ambient full-tree flow: everything active, auto-advance suspended
btnAmbient.dispatch('click');
eq(counter.textContent, 'Full-Tree Flow', 'ambient counter');
eq(one(root, '.adlc-ticker-kicker').textContent, 'Full-Tree Live Flow', 'ambient kicker');
eq(one(root, '.adlc-ticker-title').textContent, 'End-to-End Multi-Agent ADLC Execution Tree', 'ambient title');
eq(qAll(root, '.adlc-node-g').filter(function (g) { return g.classList.contains('adlc-active'); }).length,
   19, 'ambient lights all 19 nodes');
eq(qAll(root, '.adlc-node-g').filter(function (g) { return g.classList.contains('adlc-dimmed'); }).length,
   0, 'ambient dims nothing');
eq(qAll(root, '.adlc-edge-g').filter(function (g) { return g.classList.contains('adlc-active'); }).length,
   24, 'ambient lights all 24 edges');
eq(env.timers.length, 0, 'ambient suspends auto-advance');
assert(btnAmbient.classList.contains('adlc-btn-active'), 'ambient button shows active');
// a pill click exits ambient and jumps straight to that phase
const pills = qAll(root, '.adlc-phase-pill');
pills[4].dispatch('click');
eq(counter.textContent, 'Phase 5 / 10', 'pill click jumps to phase 5');
assert(!btnAmbient.classList.contains('adlc-btn-active'), 'pill click exits ambient');
eq(qAll(root, '.adlc-phase-pill').filter(function (p) { return p.classList.contains('adlc-active'); }).length,
   1, 'exactly one active pill');
eq(env.timers.length, 1, 'auto-advance resumes after pill click');
// reset restores speed, phase 1 and playing state
btnSpeed.dispatch('click'); // to 1.8x first
btnReset.dispatch('click');
eq(counter.textContent, 'Phase 1 / 10', 'reset restores phase 1');
eq(btnSpeed.textContent, '1×', 'reset restores 1x speed');
eq(btnPlay.textContent, '⏸ Pause', 'reset resumes playback');
eq(env.timers[0].ms, 4200, 'reset restores the base interval');
done({});
""")

    def test_popover_hover_pin_and_dismiss(self):
        _node(r"""
const root = one(fx.about, '.adlc-tree-root');
const pop = one(root, '.adlc-popover');
const gate0 = root.querySelector("[data-adlc-node='gate0']");
const bridge = root.querySelector("[data-adlc-node='bridge']");
// hover opens the detail card
gate0.dispatch('mouseenter');
assert(pop.classList.contains('adlc-visible'), 'hover shows the popover');
eq(pop.getAttribute('aria-hidden'), 'false', 'aria-hidden flips to false');
eq(one(root, '.adlc-hc-title').textContent, 'Catches Fence Slip & Pauses Tier-2', 'hover title');
eq(one(root, '.adlc-hc-role').textContent, 'PreToolUse Hook & 4-Zone Fence', 'hover role');
eq(one(root, '.adlc-hc-cost').textContent, 'Fail-closed', 'hover cost');
eq(one(root, '.adlc-hc-code').tagName, 'PRE', 'code block is a <pre>');
assert(one(root, '.adlc-hc-code').textContent.indexOf('DENY') !== -1, 'code payload rendered');
eq(qAll(pop, '.adlc-hc-tag').length, 3, '3 tag chips rendered');
eq(qAll(pop, '.adlc-hc-tag')[0].textContent, '4-Zone Fence', 'first tag chip');
eq(one(root, '.adlc-hc-hint').children[0].textContent, 'Click circle to pin details', 'hover hint');
// hovering another node swaps the content
bridge.dispatch('mouseenter');
eq(one(root, '.adlc-hc-title').textContent, 'Bounded Envelope Wakes Billing Pack', 'hover switches node');
assert(qAll(pop, '.adlc-hc-tag').length >= 1, 'tags replaced');
// mouseleave hides again (nothing pinned)
bridge.dispatch('mouseleave');
assert(!pop.classList.contains('adlc-visible'), 'mouseleave hides the popover');
eq(pop.getAttribute('aria-hidden'), 'true', 'aria-hidden restored');
// click pins
gate0.dispatch('click');
assert(gate0.classList.contains('adlc-pinned'), 'node gains pinned class');
assert(pop.classList.contains('adlc-visible'), 'pinned popover visible');
assert(pop.classList.contains('adlc-pinned'), 'popover gains pinned class');
eq(one(root, '.adlc-hc-hint').children[0].textContent, 'Pinned · click anywhere to close', 'pinned hint');
// mouseleave while pinned does NOT hide
gate0.dispatch('mouseleave');
assert(pop.classList.contains('adlc-visible'), 'pin survives mouseleave');
// Escape closes
shim.doc.dispatch('keydown', { key: 'Escape' });
assert(!pop.classList.contains('adlc-visible'), 'Escape closes the pin');
assert(!gate0.classList.contains('adlc-pinned'), 'Escape clears the pinned class');
// click outside the tree closes
gate0.dispatch('click');
assert(gate0.classList.contains('adlc-pinned'), 'pinned again');
const outside = shim.makeEl('div');
shim.doc.dispatch('click', { target: outside });
assert(!pop.classList.contains('adlc-visible'), 'outside click closes the pin');
// click inside the tree keeps the pin
gate0.dispatch('click');
shim.doc.dispatch('click', { target: gate0 });
assert(gate0.classList.contains('adlc-pinned'), 'inside click keeps the pin');
// empty-stage click closes
const stage = one(root, '.adlc-stage');
stage.dispatch('click');
assert(!pop.classList.contains('adlc-visible'), 'stage click closes the pin');
// clicking the same node twice toggles the pin off
gate0.dispatch('click');
assert(gate0.classList.contains('adlc-pinned'), 'pinned via first click');
gate0.dispatch('click');
assert(!gate0.classList.contains('adlc-pinned'), 'second click unpins');
assert(!pop.classList.contains('adlc-visible'), 'unpin hides the popover');
// document-level listeners registered exactly once per instance
eq(shim.doc._listenerCount('keydown'), 1, 'one keydown listener');
eq(shim.doc._listenerCount('click'), 1, 'one document click listener');
done({});
""")

    def test_popover_position_clamping(self):
        _node(r"""
const root = one(fx.about, '.adlc-tree-root');
const pop = one(root, '.adlc-popover');
const svg = one(root, '.adlc-dag');
const stage = one(root, '.adlc-stage');
const rect928 = function () {
  return { width: 928, height: 800, top: 0, left: 0, right: 928, bottom: 800, x: 0, y: 0 };
};
svg.getBoundingClientRect = rect928;
stage.getBoundingClientRect = rect928;
pop.offsetWidth = 336;
pop.offsetHeight = 220;
stage.scrollLeft = 0;
// Right-most node (tier2_solver: cx 985): scaleX 0.8 -> px 788. The card would
// overflow the visible right edge (916), so it flips left of the circle:
// 788 - 18.4 - 336 - 14 = 419.6.
const tier2 = root.querySelector("[data-adlc-node='tier2_solver']");
tier2.dispatch('mouseenter');
near(pxNum(pop, 'left'), 419.6, 'flipped left position for the cx=985 node');
near(pxNum(pop, 'left') + 336, 755.6, 'flipped card stays inside the visible band');
near(pxNum(pop, 'top'), 350.2, 'top position (py 427.2 - 35% of card height)');
// Left-most node (pup_basalt: cx 195 -> px 156): stays on the right.
const basalt = root.querySelector("[data-adlc-node='pup_basalt']");
basalt.dispatch('mouseenter');
near(pxNum(pop, 'left'), 188.4, 'right-side position for the cx=195 node');
near(pxNum(pop, 'top'), 350.2, 'same row -> same top');
// Top row (ceo_ask: cy 52 -> py 41.6): top clamps to >= 10.
const ceo = root.querySelector("[data-adlc-node='ceo_ask']");
ceo.dispatch('mouseenter');
near(pxNum(pop, 'top'), 10, 'top row clamps to 10px');
near(pxNum(pop, 'left'), 464.4, 'top row keeps the right-side placement');
// Narrow (mobile) stage: the flipped card is narrower than the circle offset
// allows, so the left clamp pulls it to the visible edge (scrollLeft 0 + 12).
svg.getBoundingClientRect = function () {
  return { width: 400, height: 345, top: 0, left: 0, right: 400, bottom: 345, x: 0, y: 0 };
};
stage.getBoundingClientRect = svg.getBoundingClientRect;
stage.scrollLeft = 0;
basalt.dispatch('mouseenter');
near(pxNum(pop, 'left'), 12, 'mobile: clamped to the visible left edge');
near(pxNum(pop, 'top'), 107.2, 'mobile: top position (534 * 0.345 - 77)');
done({});
""")

    def test_idempotent_mount_and_unique_markers(self):
        _node(r"""
// auto-mount already ran at require time (readyState complete)
eq(qAll(fx.about, '.adlc-tree-root').length, 1, 'about auto-mounted exactly once');
eq(fx.about.getAttribute('data-adlc-mounted'), 'true', 'mounted attribute set');
// an explicit mount on the same container is a no-op returning the cached instance
const inst1 = api.mount(fx.about);
const inst2 = api.mount(fx.about);
assert(inst1 === inst2, 'mount is idempotent (same instance returned)');
eq(qAll(fx.about, '.adlc-tree-root').length, 1, 'no duplicate root after double mount');
eq(qAll(inst1.root, '[data-adlc-node]').length, 19, 'cached instance still renders 19 nodes');
eq(inst1.dataset, 'sprint-walkthrough', 'instance carries the dataset name');
// public API surface on window/global
assert(typeof api.mount === 'function', 'api.mount is a function');
assert(typeof api.mountAll === 'function', 'api.mountAll is a function');
assert(typeof globalThis.WolfeDenAdlcTree === 'object', 'WolfeDenAdlcTree exposed globally');
assert(globalThis.WolfeDenAdlcTree === api, 'global export is the same api');
eq(api.VERSION, '1.0.0', 'version string');
// a second container mounts independently, with unique per-instance marker ids
const guide = addSecondMount(shim);
const mounted = api.mountAll(shim.doc);
eq(mounted.length, 2, 'mountAll finds both containers');
eq(qAll(guide, '.adlc-tree-root').length, 1, 'guide mounted once');
function markerIds(container) {
  return qAll(container, 'marker').map(function (m) { return m.getAttribute('id'); });
}
const idsAbout = markerIds(fx.about);
const idsGuide = markerIds(guide);
eq(idsAbout.length, 6, '6 arrow markers per instance');
eq(idsGuide.length, 6, '6 arrow markers on the second instance');
for (const id of idsAbout) assert(idsGuide.indexOf(id) === -1, 'marker id unique across instances: ' + id);
assert(idsAbout.every(function (id) { return /-1$/.test(id); }), 'first instance uid is 1');
assert(idsGuide.every(function (id) { return /-2$/.test(id); }), 'second instance uid is 2');
// marker-end references resolve inside the same instance
const refAbout = qAll(fx.about, '.adlc-edge-flow')[0].getAttribute('marker-end');
const refGuide = qAll(guide, '.adlc-edge-flow')[0].getAttribute('marker-end');
assert(refAbout.indexOf('-1)') !== -1, 'first instance references its own markers: ' + refAbout);
assert(refGuide.indexOf('-2)') !== -1, 'second instance references its own markers: ' + refGuide);
// junk containers are rejected, never thrown on
eq(api.mount(null), null, 'null container rejected');
eq(api.mount({}), null, 'non-element rejected');
done({});
""")

    def test_reduced_motion_starts_paused(self):
        _node(r"""
// the fixture auto-mounted at require time with the preference on
const root = one(fx.about, '.adlc-tree-root');
const btnPlay = btnByLabel(root, '▶ Play');
assert(!btnPlay.classList.contains('adlc-btn-primary'), 'starts paused: no primary styling');
eq(env.timers.length, 0, 'no auto-advance interval under reduced motion');
eq(env.rafQueue.length, 0, 'packet animation never queued under reduced motion');
eq(qAll(root, '.adlc-packet').filter(function (p) { return p.getAttribute('opacity') !== '0'; }).length,
   0, 'all packets stay hidden');
eq(env.mmObjects.length, 1, 'matchMedia consulted once (single instance)');
// flipping the preference back off resumes packets
const mm = env.mmObjects[0];
mm._listeners[0]({ matches: false });
eq(env.rafQueue.length, 1, 'packets resume when motion is allowed');
eq(btnPlay.textContent, '▶ Play', 'playback stays paused until asked');
// flipping back on pauses cleanly again
mm._listeners[0]({ matches: true });
eq(env.timers.length, 0, 'still no interval');
env.pumpRaf(1000);
eq(env.rafQueue.length, 0, 'a queued tick self-cancels under reduced motion');
// pressing play under reduced motion still works (explicit user override)
btnPlay.dispatch('click');
eq(btnPlay.textContent, '⏸ Pause', 'user can still start playback');
eq(env.timers.length, 1, 'interval armed after explicit play');
done({});
""", reduced=True)

    def test_packets_animate_along_active_edges(self):
        _node(r"""
const root = one(fx.about, '.adlc-tree-root');
eq(env.rafQueue.length, 1, 'packet loop armed at boot');
env.pumpRaf(1000);
eq(env.rafQueue.length, 1, 'loop re-registers itself each frame');
const pkAsk = root.querySelector("[data-adlc-packet='e_ask_den']");
const pkBead = root.querySelector("[data-adlc-packet='e_den_bead']");
const pkCont = root.querySelector("[data-adlc-packet='e_rep_cont']");
// phase 1 lights exactly the two edges e_ask_den + e_den_bead
eq(pkAsk.getAttribute('opacity'), '0.95', 'active packet visible');
eq(pkBead.getAttribute('opacity'), '0.95', 'second active packet visible');
eq(pkCont.getAttribute('opacity'), '0', 'inactive packet hidden');
// e_ask_den runs the straight path (540,79) -> (540,132); stagger (i*0.17)%1
// puts edge 0 at prog 0 -> the path head.
eq(pkAsk.getAttribute('cx'), '540.0', 'packet x on the straight path');
eq(pkAsk.getAttribute('cy'), '79.0', 'packet starts at the path head (prog 0)');
eq(pkBead.getAttribute('cy'), '162.0', 'second packet stays on its row');
near(parseFloat(pkBead.getAttribute('cx')), 606.6, 'stagger places packet 2 at t=0.17');
// a second frame advances only the active packets (dt=50ms -> prog += 0.021)
const cy1 = pkAsk.getAttribute('cy');
env.pumpRaf(1050);
assert(pkAsk.getAttribute('cy') !== cy1, 'packet moves on the next frame');
near(parseFloat(pkAsk.getAttribute('cy')), 80.1, 'dt=50ms advances progress by 0.021');
eq(pkCont.getAttribute('opacity'), '0', 'inactive packet still hidden after a frame');
done({});
""")

    def test_dom_content_loaded_auto_mount(self):
        _node(r"""
eq(shim.doc._listenerCount('DOMContentLoaded'), 1, 'auto-mount defers to DOMContentLoaded');
eq(qAll(fx.about, '.adlc-tree-root').length, 0, 'nothing mounted while the document is loading');
eq(env.timers.length, 0, 'no timers before mount');
shim.doc.dispatch('DOMContentLoaded');
eq(qAll(fx.about, '.adlc-tree-root').length, 1, 'tree mounts on DOMContentLoaded');
eq(fx.about.getAttribute('data-adlc-mounted'), 'true', 'mounted attribute set');
eq(env.timers.length, 1, 'playback interval armed after mount');
eq(env.rafQueue.length, 1, 'packet loop armed after mount');
done({});
""", ready_state="loading")

    def test_text_only_rendering_no_html_injection(self):
        _node(r"""
eq(shim.htmlWrites.length, 0, 'component never writes innerHTML');
const root = one(fx.about, '.adlc-tree-root');
// legend labels are text nodes (createTextNode), never markup
eq(qAll(root, '.adlc-leg-item').map(function (li) { return li.textContent; }).join('|'),
   'Human CEO|Orchestration|$0 Local / Ship|Spillover / T2|Fence / Security',
   'legend renders as text nodes');
// the popover code payload is a <pre> holding plain text
const gate0 = root.querySelector("[data-adlc-node='gate0']");
gate0.dispatch('mouseenter');
const code = one(root, '.adlc-hc-code');
eq(code.tagName, 'PRE', 'code block element');
assert(code.textContent.indexOf('LOCK: prod billing rule -> Tier-3 Human-Only') !== -1,
       'multi-line code text intact');
eq(code.children.length, 0, 'code text is not markup');
eq(shim.htmlWrites.length, 0, 'still zero innerHTML writes after interaction');
done({});
""")


if __name__ == "__main__":
    unittest.main(verbosity=2)