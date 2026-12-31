#!/usr/bin/env python3
"""Tests for wp-06a.95: Batched multi-action-card decision submission.

Covers:
a. Single pending card in a turn -> shouldBatchCard() returns False and
   maybeHandleAction() passes straight through (instant 1-click UX unchanged).
b. 2+ pending cards in a turn -> staging card #1 does NOT send a reply,
   renders "Submit all decisions (1/2)", keeps controls enabled so selection
   can change before submit, and staging card #2 updates to (2/2).
c. Per-card note (typed before or edited after staging), multi-select submit,
   and per-card dismiss staging all work cleanly.
d. Submitting calls sendCombinedReply EXACTLY ONCE with ONE combined message
   quoting header, card IDs, titles, chosen options (or Dismissed), and notes,
   marks submitted cards confirmed, and removes the batch bar once <2 remain.
e. Allowlisted local /api/... api_action executes during batch submit while
   external and traversal URLs are blocked with per-card feedback without
   losing other cards' choices.
f. Double-click guard prevents duplicate sends, Clear selections resets staged
   state, partial submits keep remaining cards interactive, and send failures
   preserve staged choices for retry.
g. Static hygiene: LF, no BOM, node --check, zero innerHTML sinks, Dark + Light
   CSS triad parity, 44px mobile touch targets, and Monolith Freeze untouched.
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
JS_FILE = WOLFEDEN_DIR / "js" / "action-card-batch.js"
CSS_FILE = WOLFEDEN_DIR / "css" / "action-card-batch.css"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
SERVER_PY = WOLFEDEN_DIR / "server.py"

HARNESS_PREAMBLE = r"""
class MockClassList {
  constructor(el) { this.el = el; this._set = new Set(); }
  add(...names) { names.forEach(n => n && this._set.add(n)); this._sync(); }
  remove(...names) { names.forEach(n => this._set.delete(n)); this._sync(); }
  contains(n) { return this._set.has(n); }
  toggle(n, force) {
    if (force === undefined) {
      if (this._set.has(n)) { this._set.delete(n); this._sync(); return false; }
      this._set.add(n); this._sync(); return true;
    }
    if (force) this._set.add(n); else this._set.delete(n);
    this._sync();
    return Boolean(force);
  }
  _sync() { this.el._className = Array.from(this._set).join(" "); }
  _load(str) {
    this._set = new Set(String(str || "").split(/\s+/).filter(Boolean));
    this._sync();
  }
}

class MockElement {
  constructor(tagName, ownerDocument) {
    this.nodeType = 1;
    this.tagName = String(tagName || "div").toUpperCase();
    this.ownerDocument = ownerDocument;
    this.parentNode = null;
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.classList = new MockClassList(this);
    this._className = "";
    this.textContent = "";
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.type = "";
  }
  get parentElement() { return this.parentNode; }
  get className() { return this._className; }
  set className(val) { this.classList._load(val); }
  get nextSibling() {
    if (!this.parentNode) return null;
    const idx = this.parentNode.children.indexOf(this);
    return idx >= 0 && idx + 1 < this.parentNode.children.length
      ? this.parentNode.children[idx + 1]
      : null;
  }
  setAttribute(k, v) {
    const key = String(k);
    const val = String(v);
    this.attributes.set(key, val);
    if (key === "class") this.className = val;
    if (key === "value") this.value = val;
    if (key === "type") this.type = val;
  }
  getAttribute(k) {
    return this.attributes.has(String(k)) ? this.attributes.get(String(k)) : null;
  }
  hasAttribute(k) { return this.attributes.has(String(k)); }
  removeAttribute(k) { this.attributes.delete(String(k)); }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  insertBefore(newNode, refNode) {
    if (newNode.parentNode) newNode.parentNode.removeChild(newNode);
    newNode.parentNode = this;
    if (!refNode) {
      this.children.push(newNode);
      return newNode;
    }
    const idx = this.children.indexOf(refNode);
    if (idx === -1) this.children.push(newNode);
    else this.children.splice(idx, 0, newNode);
    return newNode;
  }
  removeChild(child) {
    const idx = this.children.indexOf(child);
    if (idx !== -1) {
      this.children.splice(idx, 1);
      child.parentNode = null;
    }
    return child;
  }
  remove() {
    if (this.parentNode) this.parentNode.removeChild(this);
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatchEvent(type) {
    const fns = this.listeners.get(type) || [];
    for (const fn of fns) fn({ type, target: this });
  }
  matches(selector) {
    return String(selector).split(",").some(part => matchesSingle(this, part.trim()));
  }
  querySelectorAll(selector) {
    const out = [];
    const walk = node => {
      for (const ch of node.children) {
        if (ch.matches(selector)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function matchesSingle(el, sel) {
  if (!sel || !el) return false;
  const parts = sel.match(/(\.[a-zA-Z0-9_-]+|\[[^\]]+\]|[a-zA-Z][a-zA-Z0-9_-]*)/g) || [];
  if (!parts.length) return false;
  for (const p of parts) {
    if (p.startsWith(".")) {
      if (!el.classList.contains(p.slice(1))) return false;
    } else if (p.startsWith("[")) {
      const inner = p.slice(1, -1);
      const eq = inner.indexOf("=");
      if (eq === -1) {
        if (!el.hasAttribute(inner)) return false;
      } else {
        const k = inner.slice(0, eq).trim();
        const v = inner.slice(eq + 1).trim().replace(/^["']|["']$/g, "");
        if (el.getAttribute(k) !== v) return false;
      }
    } else {
      if (el.tagName !== p.toUpperCase()) return false;
    }
  }
  return true;
}

class MockDocument {
  createElement(tag) { return new MockElement(tag, this); }
}

function makeCard(doc, cardObj, opts) {
  const o = opts || {};
  const card = doc.createElement("div");
  card.className = "action-card" + (o.extraClass ? " " + o.extraClass : "");
  card.setAttribute("data-action-card-key", o.cardKey || cardObj.id);
  card.setAttribute("data-action-card-title", cardObj.title || "");
  card.setAttribute("data-action-card-payload", JSON.stringify(cardObj));

  const titleEl = doc.createElement("div");
  titleEl.className = "action-card-title";
  titleEl.textContent = cardObj.title || "";
  card.appendChild(titleEl);

  const optsWrap = doc.createElement("div");
  optsWrap.className = "action-card-options";
  for (const opt of (cardObj.options || [])) {
    if (cardObj.multi_select) {
      const row = doc.createElement("label");
      row.className = "action-card-check-opt";
      const cb = doc.createElement("input");
      cb.className = "action-card-checkbox";
      cb.type = "checkbox";
      cb.value = opt.id;
      cb.checked = Array.isArray(o.checkedIds) && o.checkedIds.includes(opt.id);
      row.appendChild(cb);
      optsWrap.appendChild(row);
    } else {
      const btn = doc.createElement("button");
      btn.type = "button";
      btn.className = "action-card-opt";
      btn.setAttribute("data-option-id", opt.id);
      btn.textContent = opt.label;
      optsWrap.appendChild(btn);
    }
  }
  card.appendChild(optsWrap);

  const noteInput = doc.createElement("input");
  noteInput.className = "action-card-note-input";
  noteInput.value = o.note || "";
  card.appendChild(noteInput);

  const banner = doc.createElement("div");
  banner.className = "action-card-decided-banner";
  card.appendChild(banner);

  const statusEl = doc.createElement("div");
  statusEl.className = "action-card-status";
  card.appendChild(statusEl);

  const errEl = doc.createElement("div");
  errEl.className = "action-card-error";
  card.appendChild(errEl);

  return card;
}

const batch = require(process.argv[1]);
"""


def run_node_scenario(script_body: str) -> dict:
    full = (
        HARNESS_PREAMBLE
        + "\n(async () => {\n"
        + script_body
        + "\n})().then(res => { console.log(JSON.stringify(res)); })"
        + ".catch(err => { console.error(err); process.exit(1); });\n"
    )
    proc = subprocess.run(
        ["node", "-e", full, str(JS_FILE)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(proc.stdout.strip())


class TestBatchedActionCardsBehavior(unittest.TestCase):
    def test_a_single_pending_card_passes_through(self) -> None:
        res = run_node_scenario(r"""
          const doc = new MockDocument();
          const turn = doc.createElement("div");
          turn.className = "msg";
          const c1 = makeCard(doc, { id: "card_1", title: "Ship now?", options: [{ id: "yes", label: "Yes" }] });
          turn.appendChild(c1);

          const singleBatch = batch.shouldBatchCard(c1);
          const singleAction = batch.maybeHandleAction(c1, "option", "yes", {}, {});

          // Adding a decided sibling still leaves only 1 pending card -> no batch.
          const c2 = makeCard(doc, { id: "card_2", title: "Old?", options: [{ id: "ok", label: "OK" }] }, { extraClass: "is-decided" });
          turn.appendChild(c2);
          const withDecidedBatch = batch.shouldBatchCard(c1);

          // Also verify floating card outside any turn container returns false.
          const floating = makeCard(doc, { id: "card_f", title: "Float", options: [{ id: "a", label: "A" }] });
          const floatingBatch = batch.shouldBatchCard(floating);

          return {
            singleBatch,
            singleAction,
            withDecidedBatch,
            floatingBatch,
            barRendered: Boolean(turn.querySelector("[data-action-card-batch-bar]")),
          };
        """)
        self.assertFalse(res["singleBatch"])
        self.assertEqual(res["singleAction"], {"handled": False, "batched": False})
        self.assertFalse(res["withDecidedBatch"])
        self.assertFalse(res["floatingBatch"])
        self.assertFalse(res["barRendered"])

    def test_b_stage_change_selection_and_bar_updates(self) -> None:
        res = run_node_scenario(r"""
          const doc = new MockDocument();
          const turn = doc.createElement("div");
          turn.className = "msg";
          const c1 = makeCard(doc, {
            id: "wp-card-1",
            title: "Deploy target",
            options: [{ id: "staging", label: "Staging" }, { id: "prod", label: "Production" }],
          });
          const c2 = makeCard(doc, {
            id: "wp-card-2",
            title: "Run smoke tests",
            options: [{ id: "run", label: "Run" }, { id: "skip", label: "Skip" }],
          });
          turn.appendChild(c1);
          turn.appendChild(c2);

          let sendCalls = 0;
          const deps = {
            document: doc,
            sendCombinedReply: async () => { sendCalls += 1; return { ok: true }; },
          };

          const shouldBatch = batch.shouldBatchCard(c1, deps);
          const r1 = batch.maybeHandleAction(c1, "select", "staging", {}, deps);
          const barAfter1 = turn.querySelector("[data-action-card-batch-bar]");
          const submitLabel1 = barAfter1.querySelector(".action-card-batch-submit").textContent;
          const submitDisabled1 = barAfter1.querySelector(".action-card-batch-submit").disabled;
          const c1ButtonsDisabled = c1.querySelectorAll(".action-card-opt").some(b => b.disabled);
          const c1Opt1Pressed = c1.querySelector('[data-option-id="staging"]').getAttribute("aria-pressed");
          const c1Status = c1.querySelector(".action-card-status").textContent;

          // Change selection on card 1 before submitting.
          batch.maybeHandleAction(c1, "option", "prod", {}, deps);
          const c1Opt1PressedAfter = c1.querySelector('[data-option-id="staging"]').getAttribute("aria-pressed");
          const c1Opt2PressedAfter = c1.querySelector('[data-option-id="prod"]').getAttribute("aria-pressed");
          const c1Opt2Class = c1.querySelector('[data-option-id="prod"]').classList.contains("is-staged-choice");

          // Stage card 2.
          batch.maybeHandleAction(c2, "option", "run", {}, deps);
          const barCount = turn.querySelectorAll("[data-action-card-batch-bar]").length;
          const submitLabel2 = barAfter1.querySelector(".action-card-batch-submit").textContent;
          const readyLabel = barAfter1.querySelector(".action-card-batch-count").textContent;

          return {
            shouldBatch,
            r1Handled: r1.handled,
            sendCalls,
            submitLabel1,
            submitDisabled1,
            c1ButtonsDisabled,
            c1HasBatchClass: c1.classList.contains("is-batch-staged"),
            c1Opt1Pressed,
            c1Status,
            c1Opt1PressedAfter,
            c1Opt2PressedAfter,
            c1Opt2Class,
            barCount,
            submitLabel2,
            readyLabel,
          };
        """)
        self.assertTrue(res["shouldBatch"])
        self.assertTrue(res["r1Handled"])
        self.assertEqual(res["sendCalls"], 0)
        self.assertEqual(res["submitLabel1"], "Submit all decisions (1/2)")
        self.assertFalse(res["submitDisabled1"])
        self.assertFalse(res["c1ButtonsDisabled"])
        self.assertTrue(res["c1HasBatchClass"])
        self.assertEqual(res["c1Opt1Pressed"], "true")
        self.assertIn("Staged", res["c1Status"])
        self.assertEqual(res["c1Opt1PressedAfter"], "false")
        self.assertEqual(res["c1Opt2PressedAfter"], "true")
        self.assertTrue(res["c1Opt2Class"])
        self.assertEqual(res["barCount"], 1)
        self.assertEqual(res["submitLabel2"], "Submit all decisions (2/2)")
        self.assertEqual(res["readyLabel"], "Ready to send all 2")

    def test_c_and_d_note_multiselect_dismiss_and_single_combined_submit(self) -> None:
        res = run_node_scenario(r"""
          const doc = new MockDocument();
          const turn = doc.createElement("div");
          turn.className = "msg";

          const c1 = makeCard(doc, {
            id: "cmt_101",
            title: "Merge strategy",
            options: [{ id: "squash", label: "Squash merge" }, { id: "rebase", label: "Rebase" }],
          });
          const c2 = makeCard(doc, {
            id: "cmt_202",
            title: "Follow-up checks",
            multi_select: true,
            options: [
              { id: "lint", label: "Run lint" },
              { id: "e2e", label: "Run E2E" },
              { id: "docs", label: "Check docs" },
            ],
          }, { checkedIds: ["lint", "e2e"], note: "Focus on mobile" });
          const c3 = makeCard(doc, {
            id: "cmt_303",
            title: "Optional cleanup",
            options: [{ id: "clean", label: "Clean now" }],
          });
          turn.appendChild(c1);
          turn.appendChild(c2);
          turn.appendChild(c3);

          const sent = [];
          const confirmed = [];
          const deps = {
            document: doc,
            sendCombinedReply: async (text, meta) => {
              sent.push({ text, meta });
              return { ok: true };
            },
            markCardConfirmed: (cardEl, stateObj) => {
              confirmed.push({ key: cardEl.getAttribute("data-action-card-key"), status: stateObj.status });
              cardEl.classList.add(stateObj.status === "dismissed" ? "is-dismissed" : "is-decided");
            },
          };

          const interceptor = batch.installDelegatedBatchInterceptor(deps);
          interceptor.maybeHandleAction(c1, "option", "squash", {});
          // Edit note on card 1 AFTER staging to confirm live sync.
          const c1Note = c1.querySelector(".action-card-note-input");
          c1Note.value = "Keep PR title plain";
          c1Note.dispatchEvent("input");

          interceptor.maybeHandleAction(c2, "submit_multi", null, {});
          interceptor.maybeHandleAction(c3, "dismiss", null, {});
          const c3DismissClass = c3.classList.contains("is-batch-staged-dismiss");

          const outcome = await interceptor.submitBatch(turn);
          const barAfter = turn.querySelector("[data-action-card-batch-bar]");

          return {
            c3DismissClass,
            ok: outcome.ok,
            submittedCount: outcome.submittedCount,
            sentCount: sent.length,
            replyText: sent[0] ? sent[0].text : "",
            metaBatch: sent[0] ? sent[0].meta.batch : false,
            metaCount: sent[0] ? sent[0].meta.count : 0,
            confirmed,
            barRemoved: !barAfter,
          };
        """)
        self.assertTrue(res["c3DismissClass"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["submittedCount"], 3)
        self.assertEqual(res["sentCount"], 1)
        self.assertTrue(res["metaBatch"])
        self.assertEqual(res["metaCount"], 3)
        text = res["replyText"]
        self.assertTrue(text.startswith("Decisions (3/3):"))
        for needle in (
            "Merge strategy [cmt_101]",
            "Squash merge (squash)",
            "Note: Keep PR title plain",
            "Follow-up checks [cmt_202]",
            "Run lint (lint), Run E2E (e2e)",
            "Note: Focus on mobile",
            "Optional cleanup [cmt_303]",
            "Choice: Dismissed",
        ):
            self.assertIn(needle, text)
        self.assertEqual(
            res["confirmed"],
            [
                {"key": "cmt_101", "status": "decided"},
                {"key": "cmt_202", "status": "decided"},
                {"key": "cmt_303", "status": "dismissed"},
            ],
        )
        self.assertTrue(res["barRemoved"])

    def test_e_api_action_allowlist_and_error_isolation(self) -> None:
        res = run_node_scenario(r"""
          const doc = new MockDocument();
          const turn = doc.createElement("div");
          turn.className = "msg";

          const c1 = makeCard(doc, {
            id: "api_ok",
            title: "Run janitor dry run",
            options: [{
              id: "dry",
              label: "Dry run",
              api_action: { method: "POST", path: "/api/janitor/run", body: { dry_run: true } },
            }],
          });
          const c2 = makeCard(doc, {
            id: "api_ext",
            title: "External attempt",
            options: [{
              id: "ext",
              label: "Call external",
              api_action: { method: "POST", path: "https://evil.example/api/pwn", body: {} },
            }],
          });
          const c3 = makeCard(doc, {
            id: "api_trav",
            title: "Traversal attempt",
            options: [{
              id: "trav",
              label: "Traverse",
              api_action: { method: "POST", path: "/api/safe/../secret", body: {} },
            }],
          });
          turn.appendChild(c1);
          turn.appendChild(c2);
          turn.appendChild(c3);

          const fetched = [];
          const sent = [];
          const deps = {
            document: doc,
            fetchImpl: async (url, init) => {
              fetched.push({ url, method: init.method, body: JSON.parse(init.body) });
              return { ok: true, status: 200, json: async () => ({ queued: true }) };
            },
            sendCombinedReply: async (text, meta) => {
              sent.push({ text, meta });
              return { ok: true };
            },
          };

          batch.stageCardChoice(c1, { actionType: "option", optionId: "dry" }, deps);
          batch.stageCardChoice(c2, { actionType: "option", optionId: "ext" }, deps);
          batch.stageCardChoice(c3, { actionType: "option", optionId: "trav" }, deps);

          const outcome = await batch.submitBatch(turn, deps);

          return {
            ok: outcome.ok,
            submittedCount: outcome.submittedCount,
            failedCount: outcome.failedCount,
            fetched,
            sentCount: sent.length,
            replyText: sent[0] ? sent[0].text : "",
            c1Status: c1.querySelector(".action-card-status").textContent,
            c2Error: c2.querySelector(".action-card-error").textContent,
            c3Error: c3.querySelector(".action-card-error").textContent,
            c1Decided: c1.classList.contains("is-decided"),
            c2StillStaged: c2.classList.contains("is-batch-staged"),
            c3StillStaged: c3.classList.contains("is-batch-staged"),
            barStatus: turn.querySelector(".action-card-batch-status").textContent,
          };
        """)
        self.assertTrue(res["ok"])
        self.assertEqual(res["submittedCount"], 1)
        self.assertEqual(res["failedCount"], 2)
        self.assertEqual(
            res["fetched"],
            [{"url": "/api/janitor/run", "method": "POST", "body": {"dry_run": True}}],
        )
        self.assertEqual(res["sentCount"], 1)
        self.assertIn("POST /api/janitor/run (ok)", res["replyText"])
        self.assertIn("Blocked external", res["c2Error"])
        self.assertIn("Blocked path traversal", res["c3Error"])
        self.assertTrue(res["c1Decided"])
        self.assertTrue(res["c2StillStaged"])
        self.assertTrue(res["c3StillStaged"])
        self.assertIn("2 card(s) need attention", res["barStatus"])

    def test_f_double_click_guard_clear_partial_and_send_retry(self) -> None:
        res = run_node_scenario(r"""
          const doc = new MockDocument();
          const turn = doc.createElement("div");
          turn.className = "msg";
          const c1 = makeCard(doc, { id: "g1", title: "One", options: [{ id: "a", label: "A" }] });
          const c2 = makeCard(doc, { id: "g2", title: "Two", options: [{ id: "b", label: "B" }] });
          const c3 = makeCard(doc, { id: "g3", title: "Three", options: [{ id: "c", label: "C" }] });
          turn.appendChild(c1);
          turn.appendChild(c2);
          turn.appendChild(c3);

          // Test Clear selections.
          batch.stageCardChoice(c1, { actionType: "option", optionId: "a" }, { document: doc });
          batch.clearTurnSelections(turn, { document: doc });
          const bar = turn.querySelector("[data-action-card-batch-bar]");
          const afterClearDisabled = bar.querySelector(".action-card-batch-submit").disabled;
          const afterClearLabel = bar.querySelector(".action-card-batch-submit").textContent;
          const afterClearClass = c1.classList.contains("is-batch-staged");

          // Stage 2 of 3, simulate send failure -> choices preserved.
          batch.stageCardChoice(c1, { actionType: "option", optionId: "a" }, { document: doc });
          batch.stageCardChoice(c2, { actionType: "option", optionId: "b" }, { document: doc });
          const failRes = await batch.submitBatch(turn, {
            document: doc,
            sendCombinedReply: async () => { throw new Error("Network down"); },
          });
          const preservedCount = batch.getStagedEntries(turn, { document: doc }).length;

          // Double-click guard while sendCombinedReply is in flight.
          let resolveSend;
          let markStarted;
          const started = new Promise(r => { markStarted = r; });
          let sendCalls = 0;
          const deps = {
            document: doc,
            sendCombinedReply: () => new Promise(r => {
              sendCalls += 1;
              resolveSend = r;
              markStarted();
            }),
          };
          const p1 = batch.submitBatch(turn, deps);
          const p2 = batch.submitBatch(turn, deps);
          const duringGuard = await p2;
          await started;
          const p3 = await batch.submitBatch(turn, deps);
          resolveSend({ ok: true });
          const done1 = await p1;

          // 1 pending card left -> bar removed.
          const barAfterPartial = turn.querySelector("[data-action-card-batch-bar]");

          return {
            afterClearDisabled,
            afterClearLabel,
            afterClearClass,
            failOk: failRes.ok,
            failError: failRes.error,
            preservedCount,
            sendCalls,
            duringGuardSkipped: duringGuard.skipped,
            duringGuardReason: duringGuard.reason,
            midFlightSkipped: p3.skipped,
            midFlightReason: p3.reason,
            done1Ok: done1.ok,
            done1ReplyHeader: done1.replyText.split("\n")[0],
            barAfterPartialRemoved: !barAfterPartial,
            c3StillPending: !c3.classList.contains("is-decided"),
          };
        """)
        self.assertTrue(res["afterClearDisabled"])
        self.assertEqual(res["afterClearLabel"], "Submit all decisions (0/3)")
        self.assertFalse(res["afterClearClass"])
        self.assertFalse(res["failOk"])
        self.assertEqual(res["failError"], "Network down")
        self.assertEqual(res["preservedCount"], 2)
        self.assertEqual(res["sendCalls"], 1)
        self.assertTrue(res["duringGuardSkipped"])
        self.assertEqual(res["duringGuardReason"], "submitting")
        self.assertTrue(res["midFlightSkipped"])
        self.assertEqual(res["midFlightReason"], "submitting")
        self.assertTrue(res["done1Ok"])
        self.assertEqual(res["done1ReplyHeader"], "Decisions (2/3):")
        self.assertTrue(res["barAfterPartialRemoved"])
        self.assertTrue(res["c3StillPending"])

    def test_f_non_throwing_send_failure_and_api_retry_skip(self) -> None:
        res = run_node_scenario(r"""
          const doc = new MockDocument();
          const turn = doc.createElement("div");
          turn.className = "msg";
          const c1 = makeCard(doc, {
            id: "r1",
            title: "Run janitor",
            options: [{
              id: "run",
              label: "Run",
              api_action: { method: "POST", path: "/api/janitor/run", body: { dry_run: true } },
            }],
          });
          const c2 = makeCard(doc, {
            id: "r2",
            title: "Follow up",
            options: [{ id: "ok", label: "OK" }],
          });
          turn.appendChild(c1);
          turn.appendChild(c2);

          let apiCalls = 0;
          const fetchImpl = async (url, init) => {
            apiCalls += 1;
            return { ok: true, status: 200, json: async () => ({ run: apiCalls }) };
          };

          batch.stageCardChoice(c1, { actionType: "option", optionId: "run" }, { document: doc });
          batch.stageCardChoice(c2, { actionType: "option", optionId: "ok" }, { document: doc });

          const failRes = await batch.submitBatch(turn, {
            document: doc,
            fetchImpl,
            sendCombinedReply: async () => ({ ok: false, error: "Backend rejected reply" }),
          });
          const preservedAfterFail = batch.getStagedEntries(turn, { document: doc }).length;
          const barErr = turn.querySelector(".action-card-batch-status").textContent;
          const c1StillStaged = c1.classList.contains("is-batch-staged");

          const retryRes = await batch.submitBatch(turn, {
            document: doc,
            fetchImpl,
            sendCombinedReply: async () => ({ ok: true, queued: false }),
          });

          return {
            failOk: failRes.ok,
            failError: failRes.error,
            preservedAfterFail,
            barErr,
            c1StillStaged,
            apiCallsAfterRetry: apiCalls,
            retryOk: retryRes.ok,
            retrySubmitted: retryRes.submittedCount,
            c1Decided: c1.classList.contains("is-decided"),
          };
        """)
        self.assertFalse(res["failOk"])
        self.assertEqual(res["failError"], "Backend rejected reply")
        self.assertEqual(res["preservedAfterFail"], 2)
        self.assertEqual(res["barErr"], "Backend rejected reply")
        self.assertTrue(res["c1StillStaged"])
        self.assertEqual(res["apiCallsAfterRetry"], 1)
        self.assertTrue(res["retryOk"])
        self.assertEqual(res["retrySubmitted"], 2)
        self.assertTrue(res["c1Decided"])

    def test_f_default_host_deps_adapter(self) -> None:
        res = run_node_scenario(r"""
          const doc = new MockDocument();
          const turn = doc.createElement("div");
          turn.className = "msg";
          const card1 = { id: "h1", title: "First", options: [{ id: "a", label: "A" }] };
          const card2 = { id: "h2", title: "Second", options: [{ id: "b", label: "B" }] };
          const c1 = makeCard(doc, card1);
          const c2 = makeCard(doc, card2);
          c1.setAttribute("data-action-thread-id", "sess-123");
          c2.setAttribute("data-action-thread-id", "sess-123");
          turn.appendChild(c1);
          turn.appendChild(c2);

          const reg = new Map([
            ["h1", { card: card1, threadId: "sess-123" }],
            ["h2", { card: card2, threadId: "sess-123" }],
          ]);
          const states = new Map();
          const synced = [];
          const fetched = [];
          const queued = [];

          // 1) POST /api/sessions/<tid>/reply with decision_meta
          const depsPost = batch.createDefaultHostDeps({
            cardEl: c1,
            actionCardRegistry: reg,
            getActionCardState: (k) => states.get(k) || null,
            setActionCardState: (k, st) => states.set(k, st),
            applyActionCardConfirmedDom: (el, st) => el.classList.add(st.status === "dismissed" ? "is-dismissed" : "is-decided"),
            syncActionCardTwins: (k, st) => synced.push({ k, status: st.status }),
            getActionCardThreadId: (tid) => tid || "fallback-tid",
            validateActionCardApiAction: (a) => ({ ok: true, method: a.method, path: a.path, body: a.body || {}, label: a.method + " " + a.path }),
            buildActionCardReplyText: (c, opts, note) => c.title + ": " + opts.map(o => o.label).join(","),
            buildActionCardDecisionMeta: (c, opts, note, txt) => ({ card_id: c.id, reply: txt }),
            isTargetBusy: () => false,
            enqueueReply: (tid, msg, meta) => { queued.push({ tid, msg, meta }); return { queueKey: "session:" + tid, position: 1 }; },
            readReplyResponse: async (r) => ({ ok: r.ok, status: r.status, error: r.ok ? "" : "boom", data: null }),
            isBusyResponse: () => false,
            isShiftRotatedResponse: () => false,
            inFlight: new Set(),
            options: {
              fetchImpl: async (url, init) => {
                fetched.push({ url, method: init.method, body: JSON.parse(init.body) });
                return { ok: true, status: 200 };
              },
            },
          });
          batch.maybeHandleAction(c1, "select", "a", {}, Object.assign({ document: doc }, depsPost));
          batch.maybeHandleAction(c2, "select", "b", {}, Object.assign({ document: doc }, depsPost));
          const postRes = await batch.submitBatch(turn, Object.assign({ document: doc }, depsPost));

          // 2) Busy target queues via enqueueReply
          const c3 = makeCard(doc, { id: "h3", title: "Third", options: [{ id: "x", label: "X" }] });
          const c4 = makeCard(doc, { id: "h4", title: "Fourth", options: [{ id: "y", label: "Y" }] });
          c3.setAttribute("data-action-thread-id", "sess-busy");
          c4.setAttribute("data-action-thread-id", "sess-busy");
          const turn2 = doc.createElement("div");
          turn2.className = "msg";
          turn2.appendChild(c3);
          turn2.appendChild(c4);
          const depsBusy = batch.createDefaultHostDeps({
            cardEl: c3,
            actionCardRegistry: new Map(),
            getActionCardThreadId: (tid) => tid,
            isTargetBusy: () => true,
            enqueueReply: (tid, msg, meta) => { queued.push({ tid, msg, meta }); return { queueKey: "session:" + tid, position: 2 }; },
            options: {},
          });
          batch.maybeHandleAction(c3, "select", "x", {}, Object.assign({ document: doc }, depsBusy));
          batch.maybeHandleAction(c4, "select", "y", {}, Object.assign({ document: doc }, depsBusy));
          const busyRes = await batch.submitBatch(turn2, Object.assign({ document: doc }, depsBusy));

          return {
            postOk: postRes.ok,
            fetched,
            synced,
            statesCount: states.size,
            busyOk: busyRes.ok,
            busyQueued: busyRes.sendResult && busyRes.sendResult.queued,
            queuedCount: queued.length,
            queuedTid: queued[0] ? queued[0].tid : "",
            queuedHasBatchMeta: Boolean(queued[0] && queued[0].meta && queued[0].meta.decisionMeta && queued[0].meta.decisionMeta.batch),
          };
        """)
        self.assertTrue(res["postOk"])
        self.assertEqual(len(res["fetched"]), 1)
        self.assertEqual(res["fetched"][0]["url"], "/api/sessions/sess-123/reply")
        self.assertEqual(res["fetched"][0]["method"], "POST")
        self.assertTrue(res["fetched"][0]["body"]["decision_meta"]["batch"])
        self.assertEqual(res["fetched"][0]["body"]["decision_meta"]["count"], 2)
        self.assertEqual(res["statesCount"], 2)
        self.assertEqual(len(res["synced"]), 2)
        self.assertTrue(res["busyOk"])
        self.assertTrue(res["busyQueued"])
        self.assertEqual(res["queuedCount"], 1)
        self.assertEqual(res["queuedTid"], "sess-busy")
        self.assertTrue(res["queuedHasBatchMeta"])


class TestBatchedActionCardsStaticHygiene(unittest.TestCase):
    def test_g_lf_no_bom_and_no_html_sinks(self) -> None:
        for path in (JS_FILE, CSS_FILE, pathlib.Path(__file__)):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {path}")

        js_text = JS_FILE.read_text(encoding="utf-8")
        # Strip comments so doc comments explaining the guarantee don't trip the regex.
        code_only = re.sub(r"/\*.*?\*/", "", js_text, flags=re.S)
        code_only = re.sub(r"//[^\n]*", "", code_only)
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(sink, code_only, f"Forbidden DOM sink {sink} in {JS_FILE}")

    def test_g_node_syntax_check(self) -> None:
        proc = subprocess.run(
            ["node", "--check", str(JS_FILE)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_g_css_dark_light_parity_and_touch_targets(self) -> None:
        css = CSS_FILE.read_text(encoding="utf-8")
        for var in ("--surface", "--border", "--text", "--muted", "--accent", "--ok", "--danger"):
            self.assertIn(var, css, f"Missing CSS token reference {var}")
        for sel in (':root[data-theme="light"]', "body.theme-light", "body.light"):
            self.assertIn(sel, css, f"Missing light theme override selector {sel}")
        for cls in (".action-card.is-batch-staged", ".action-card-opt.is-staged-choice", ".action-card-batch-bar"):
            self.assertIn(cls, css, f"Missing required class {cls}")
        self.assertRegex(css, r"min-height:\s*44px")

    def test_g_index_html_batch_hook_and_monolith_freeze(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        css_tier3 = '<link rel="stylesheet" href="/css/action-card-tier3.css">'
        css_batch = '<link rel="stylesheet" href="/css/action-card-batch.css">'
        js_tier3 = '<script src="/js/action-card-tier3.js"></script>'
        js_batch = '<script src="/js/action-card-batch.js"></script>'
        self.assertIn(css_batch, html)
        self.assertIn(js_batch, html)
        self.assertLess(html.index(css_tier3), html.index(css_batch))
        self.assertLess(html.index(js_tier3), html.index(js_batch))

        # Verify handleActionCardAction delegates to WolfeDenActionCardBatch.maybeHandleAction
        # with safe guards so extracted-chunk Node tests (no window) and bypassBatch/autoSelected pass through.
        fn_start = html.index("async function handleActionCardAction(")
        fn_slice = html[fn_start : fn_start + 2500]
        self.assertIn("options.bypassBatch !== true", fn_slice)
        self.assertIn("options.autoSelected !== true", fn_slice)
        self.assertIn('typeof window !== "undefined"', fn_slice)
        self.assertIn("window.WolfeDenActionCardBatch.maybeHandleAction", fn_slice)
        self.assertIn("window.WolfeDenActionCardBatch.createDefaultHostDeps", fn_slice)
        self.assertIn("if (batchRes && batchRes.handled) return batchRes;", fn_slice)

        # server.py must stay untouched, and index.html diff must satisfy the tight <= +20 budget.
        proc = subprocess.run(
            ["git", "diff", "--name-only", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        changed = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
        self.assertNotIn("packages/wolfeden/server.py", changed)

        freeze = subprocess.run(
            [
                "python",
                str(ROOT / "scripts" / "check-monolith-freeze.py"),
                "--strict",
                "--json",
                "--max-index-html-net",
                "20",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(freeze.returncode, 0, freeze.stdout + "\n" + freeze.stderr)
        report = json.loads(freeze.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["counts"]["violations"], 0)


if __name__ == "__main__":
    unittest.main()
