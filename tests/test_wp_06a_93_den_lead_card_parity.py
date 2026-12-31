#!/usr/bin/env python3
"""Regression tests for wp-06a.93: Den Lead sidebar card Wave 3 parity.

Covers:
1. Wave 3 CSS extends every de-pilled 2-line card and .session-row-2 hover-hide
   rule to #denLeadCard .session-item (no :not(.den-lead-session-item) gap),
   adds touch/mobile/reduced-motion parity, and harmonizes the live-thread
   shell, gear button, and active gold accent across Dark + Light themes.
2. Wave 3 JS syncSessionRows() moves .session-time into .session-row-1 for
   #denLeadCard .session-item.den-lead-session-item (and child rows) identically
   to #sessionList, and setupGuardedObservers() observes #denLeadCard.
3. Zero DOM loss: gear button and Approvals (N) pill stay mounted and never
   display:none / visibility:hidden stripped by Wave 3 CSS.
4. Monolith Freeze clean: packages/wolfeden/index.html and server.py untouched.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
CSS_FILE = WOLFEDEN_DIR / "css" / "ui-polish-wave3.css"
JS_FILE = WOLFEDEN_DIR / "js" / "ui-polish-wave3.js"

LIGHT_PREFIXES = (
    ':root[data-theme="light"]',
    "body.theme-light",
    "body.light",
)


class TestDenLeadCardWave3CSS(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.css_bytes = CSS_FILE.read_bytes()
        cls.css = cls.css_bytes.decode("utf-8")

    def test_css_lf_no_bom(self) -> None:
        self.assertFalse(self.css_bytes.startswith(b"\xef\xbb\xbf"), "CSS must not have BOM")
        self.assertNotIn(b"\r\n", self.css_bytes, "CSS must use LF line endings")

    def test_no_den_lead_exclusion_remains(self) -> None:
        self.assertNotIn(":not(.den-lead-session-item)", self.css)

    def test_den_lead_inherits_all_depilled_row_and_hover_hide_rules(self) -> None:
        expected_selectors = (
            "#denLeadCard .session-item",
            "#denLeadCard .session-item:hover",
            "#denLeadCard .session-item.active",
            "#denLeadCard .session-item .session-label",
            "#denLeadCard .session-item .session-time",
            "#denLeadCard .session-item .kid-count",
            "#denLeadCard .session-item .queue-badge",
            "#denLeadCard .session-item .status-badge-blocked",
            "#denLeadCard .session-item .status-badge-partial",
            "#denLeadCard .session-item .approval-badge",
            "#denLeadCard .session-item .session-row-2",
            "#denLeadCard .session-item:hover .session-row-2",
            "#denLeadCard .session-item:focus-within .session-row-2",
            "#denLeadCard .session-item .session-row-2 > *",
            "#denLeadCard .session-item .session-row-2 a.pr-pill",
            "#denLeadCard .session-item .session-row-2 a.pr-pill:hover",
        )
        for sel in expected_selectors:
            self.assertIn(sel, self.css, f"Missing Wave 3 parity selector: {sel}")

        # Verify .session-row-2 default hidden + hover/focus-within flex reveal.
        m_hide = re.search(
            r"#denLeadCard\s+\.session-item\s+\.session-row-2\s*\{([^}]*)\}",
            self.css,
        )
        self.assertIsNotNone(m_hide, "Expected default #denLeadCard .session-row-2 rule")
        self.assertRegex(m_hide.group(1), r"display\s*:\s*none\s*;")

        m_rev = re.search(
            r"#denLeadCard\s+\.session-item:focus-within\s+\.session-row-2\s*\{([^}]*)\}",
            self.css,
        )
        self.assertIsNotNone(m_rev, "Expected focus-within reveal rule for #denLeadCard")
        self.assertRegex(m_rev.group(1), r"display\s*:\s*flex\s*;")

    def test_touch_mobile_and_reduced_motion_parity(self) -> None:
        m_mobile = re.search(r"@media\s*\(max-width:\s*768px\)\s*\{(.+?)\n\}", self.css, re.S)
        self.assertIsNotNone(m_mobile)
        mobile_block = m_mobile.group(1)
        self.assertIn("#denLeadCard .session-item .session-row-2", mobile_block)
        self.assertRegex(mobile_block, r"display\s*:\s*flex\s*;")
        self.assertIn("#denLeadCard .den-lead-gear-btn", mobile_block)

        m_hover_none = re.search(r"@media\s*\(hover:\s*none\)\s*\{(.+?)\n\}", self.css, re.S)
        self.assertIsNotNone(m_hover_none)
        hn_block = m_hover_none.group(1)
        self.assertIn("#denLeadCard .session-item .session-row-2", hn_block)
        self.assertRegex(hn_block, r"display\s*:\s*flex\s*;")
        self.assertIn("#denLeadCard .den-lead-gear-btn", hn_block)

        m_rm = re.search(r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{(.+?)\n\}", self.css, re.S)
        self.assertIsNotNone(m_rm)
        rm_block = m_rm.group(1)
        self.assertIn("#denLeadCard .session-item", rm_block)
        self.assertIn("#denLeadCard .den-lead-gear-btn", rm_block)

    def test_shell_dark_and_light_triad_harmonization(self) -> None:
        for base in (
            "#denLeadCard.has-live-thread",
            "#denLeadCard .session-item.den-lead-session-item:hover",
            "#denLeadCard .session-item.den-lead-session-item.active",
        ):
            self.assertIn(base, self.css)
            for prefix in LIGHT_PREFIXES:
                self.assertIn(f"{prefix} {base}", self.css, f"Missing light override: {prefix} {base}")

        self.assertIn("--w3-hover", self.css)
        self.assertIn("--w3-rule-soft", self.css)
        self.assertIn("var(--den-lead-gold, var(--w3-ember))", self.css)

    def test_zero_dom_loss_no_display_none_on_gear_or_approvals(self) -> None:
        for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", self.css):
            sel, body = match.group(1), match.group(2)
            if "den-lead-gear-btn" in sel or "den-approvals-pill" in sel or "den-lead-actions" in sel:
                self.assertNotRegex(
                    body,
                    r"display\s*:\s*none",
                    f"Wave 3 CSS must never hide {sel.strip()} with display:none",
                )
                self.assertNotRegex(
                    body,
                    r"visibility\s*:\s*hidden",
                    f"Wave 3 CSS must never hide {sel.strip()} with visibility:hidden",
                )


class TestDenLeadCardWave3JS(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.js_bytes = JS_FILE.read_bytes()
        cls.js = cls.js_bytes.decode("utf-8")

    def _run_node(self, body: str) -> dict:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            sp = pathlib.Path(td) / "run.js"
            sp.write_text(body, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(sp)], capture_output=True, text=True, encoding="utf-8", timeout=30
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            return json.loads(proc.stdout.strip())

    def test_js_hygiene_and_no_exclusion(self) -> None:
        self.assertFalse(self.js_bytes.startswith(b"\xef\xbb\xbf"), "JS must not have BOM")
        self.assertNotIn(b"\r\n", self.js_bytes, "JS must use LF line endings")
        self.assertNotIn(":not(.den-lead-session-item)", self.js)
        self.assertIn('getElementById("denLeadCard")', self.js)

        node = shutil.which("node")
        if node is not None:
            proc = subprocess.run([node, "--check", str(JS_FILE)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_sync_session_rows_and_observer_behavior_in_node_vm(self) -> None:
        res = self._run_node(
            f"""
            const fs = require("fs");
            const vm = require("vm");
            const src = fs.readFileSync({json.dumps(JS_FILE.as_posix())}, "utf8");

            function makeEl(tag, classes, attrs) {{
              const el = {{
                tagName: tag.toUpperCase(),
                id: (attrs && attrs.id) || "",
                classes: new Set(classes || []),
                attrs: Object.assign({{}}, attrs || {{}}),
                children: [],
                parentElement: null,
                textContent: "",
                style: {{}},
                classList: {{
                  contains(c) {{ return el.classes.has(c); }},
                  add(c) {{ el.classes.add(c); }},
                  remove(c) {{ el.classes.delete(c); }},
                  toggle(c, on) {{ if (on === undefined) on = !el.classes.has(c); if (on) el.classes.add(c); else el.classes.delete(c); }},
                }},
                appendChild(child) {{
                  if (child.parentElement) {{
                    const prev = child.parentElement.children;
                    const idx = prev.indexOf(child);
                    if (idx !== -1) prev.splice(idx, 1);
                  }}
                  child.parentElement = el;
                  el.children.push(child);
                  return child;
                }},
                insertBefore(child, ref) {{
                  if (child.parentElement) {{
                    const prev = child.parentElement.children;
                    const idx = prev.indexOf(child);
                    if (idx !== -1) prev.splice(idx, 1);
                  }}
                  child.parentElement = el;
                  const refIdx = el.children.indexOf(ref);
                  if (refIdx === -1) el.children.push(child);
                  else el.children.splice(refIdx, 0, child);
                  return child;
                }},
                getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(el.attrs, k) ? el.attrs[k] : null; }},
                setAttribute(k, v) {{ el.attrs[k] = String(v); }},
                querySelector(sel) {{ return queryAll(el, sel)[0] || null; }},
                querySelectorAll(sel) {{ return queryAll(el, sel); }},
              }};
              return el;
            }}

            function matchesSimple(el, sel) {{
              if (sel.startsWith(".")) return el.classes.has(sel.slice(1));
              return el.tagName.toLowerCase() === sel.toLowerCase();
            }}

            function queryAll(root, sel) {{
              const out = [];
              function walk(node) {{
                for (const ch of node.children) {{
                  if (matchesSimple(ch, sel)) out.push(ch);
                  walk(ch);
                }}
              }}
              walk(root);
              return out;
            }}

            function buildRow(rowClasses, includeActions) {{
              const item = makeEl("div", ["session-item"].concat(rowClasses || []));
              const row1 = makeEl("div", ["session-row-1"]);
              const label = makeEl("span", ["session-label"]);
              row1.appendChild(label);
              const actions = includeActions ? makeEl("span", ["row-actions"]) : null;
              if (actions) row1.appendChild(actions);
              const row2 = makeEl("div", ["session-row-2"]);
              const time = makeEl("span", ["session-time"]);
              time.textContent = "3m";
              row2.appendChild(time);
              item.appendChild(row1);
              item.appendChild(row2);
              return {{ item, row1, row2, actions, time }};
            }}

            const sessionList = makeEl("div", ["session-list"], {{ id: "sessionList" }});
            const denLeadCard = makeEl("div", ["den-lead-card", "has-live-thread"], {{ id: "denLeadCard" }});
            const gearBtn = makeEl("button", ["den-lead-gear-btn"], {{ "data-den-lead-action": "settings" }});
            const approvalsPill = makeEl("button", ["den-approvals-pill"], {{ id: "denApprovalsPillBtn" }});

            const alphaRow = buildRow(["tier-alpha"], true);
            const denRow = buildRow(["den-lead-session-item"], true);
            const denChildRow = buildRow(["tier-pup"], false);

            sessionList.appendChild(alphaRow.item);
            denLeadCard.appendChild(denRow.item);
            denLeadCard.appendChild(gearBtn);
            denLeadCard.appendChild(approvalsPill);
            denLeadCard.appendChild(denChildRow.item);

            const byId = {{
              sessionList,
              denLeadCard,
            }};

            const observed = [];
            let observerCb = null;
            let rafQueue = [];

            const document = {{
              readyState: "complete",
              getElementById(id) {{ return byId[id] || null; }},
              addEventListener() {{}},
              querySelector() {{ return null; }},
              querySelectorAll() {{ return []; }},
            }};

            const context = {{
              document,
              MutationObserver: function (cb) {{
                observerCb = cb;
                this.observe = function (target, opts) {{
                  observed.push({{ id: target.id, opts }});
                }};
              }},
              requestAnimationFrame(fn) {{ rafQueue.push(fn); }},
              setTimeout(fn) {{ rafQueue.push(fn); }},
              console,
            }};
            context.window = context;

            vm.runInNewContext(src, context);

            const obsDen = observed.find((o) => o.id === "denLeadCard");
            const obsList = observed.find((o) => o.id === "sessionList");

            // Check initial init() pass moved time in Alpha, Den Lead, and Den Lead child.
            const alphaOrderOk = alphaRow.row1.children.indexOf(alphaRow.time) < alphaRow.row1.children.indexOf(alphaRow.actions);
            const denOrderOk = denRow.row1.children.indexOf(denRow.time) < denRow.row1.children.indexOf(denRow.actions);
            const denChildMoved = denChildRow.time.parentElement === denChildRow.row1;

            // Second explicit syncSessionRows() must be a no-op (idempotent).
            const denRow1Before = denRow.row1.children.length;
            context.WolfeDenWave3.syncSessionRows();
            const denIdempotent = denRow.row1.children.length === denRow1Before && denRow.time.parentElement === denRow.row1;

            // Simulate live renderDenLeadCard() inserting a fresh row and firing observer.
            const freshDenRow = buildRow(["den-lead-session-item"], true);
            denLeadCard.appendChild(freshDenRow.item);
            const beforeFlush = freshDenRow.time.parentElement === freshDenRow.row2;
            observerCb([]);
            while (rafQueue.length) {{
              const fn = rafQueue.shift();
              fn();
            }}
            const afterFlushMoved = freshDenRow.time.parentElement === freshDenRow.row1;
            const afterFlushBeforeActions = freshDenRow.row1.children.indexOf(freshDenRow.time) < freshDenRow.row1.children.indexOf(freshDenRow.actions);

            // Missing #sessionList still syncs #denLeadCard cleanly.
            delete byId.sessionList;
            const soloRow = buildRow(["den-lead-session-item"], true);
            denLeadCard.appendChild(soloRow.item);
            context.WolfeDenWave3.syncSessionRows();

            console.log(JSON.stringify({{
              hasDenObs: Boolean(obsDen),
              denObsChildListOnly: Boolean(obsDen && obsDen.opts.childList === true && !obsDen.opts.attributes),
              hasListObs: Boolean(obsList),
              alphaMoved: alphaRow.time.parentElement === alphaRow.row1,
              alphaOrderOk,
              denMoved: denRow.time.parentElement === denRow.row1,
              denOrderOk,
              denChildMoved,
              denIdempotent,
              beforeFlush,
              afterFlushMoved,
              afterFlushBeforeActions,
              soloMovedWithoutSessionList: soloRow.time.parentElement === soloRow.row1,
              gearStillMounted: denLeadCard.children.includes(gearBtn),
              approvalsStillMounted: denLeadCard.children.includes(approvalsPill),
            }}));
            """
        )
        for key, val in res.items():
            self.assertTrue(val, f"Expected {key} to be True, got {res!r}")


class TestDenLeadCardZeroDomLossAndFreeze(unittest.TestCase):
    def test_index_html_keeps_den_lead_controls_mounted(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        for needle in (
            'id="denLeadCard"',
            "den-lead-gear-btn",
            "den-approvals-pill",
            "denApprovalsPillBtn",
            'data-den-lead-action", "settings"',
            'data-den-lead-action", "approvals"',
        ):
            self.assertIn(needle, html, f"Expected {needle} to remain in index.html")

    def test_monolith_freeze_index_and_server_untouched(self) -> None:
        proc = subprocess.run(
            ["git", "diff", "--name-only", "--", "packages/wolfeden/index.html", "packages/wolfeden/server.py"],
            capture_output=True, text=True, timeout=30, cwd=str(ROOT),
        )
        if proc.returncode != 0:
            self.skipTest("git diff unavailable")
        self.assertEqual(
            proc.stdout.strip(),
            "",
            f"Monolith freeze violated; modified files: {proc.stdout.strip()}",
        )


if __name__ == "__main__":
    unittest.main()
