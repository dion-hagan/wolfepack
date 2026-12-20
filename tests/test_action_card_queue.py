#!/usr/bin/env python3
"""Hermetic unit, Node.js, and Playwright E2E tests for Busy-Thread Action-Card Queueing (Bead wp-06a.2).

Covers:
1. Static CSS & syntax invariants: `.action-card.is-decided.is-queued` dark and
   light-theme overrides (`:root[data-theme="light"]`, `body.theme-light`,
   `body.light`), zero hardcoded timezones, and `node --check`.
2. Node.js execution over verbatim code extracted from `packages/wolfeden/index.html`:
   - (a) Busy-thread click enqueues into `state.messageQueues['session:' + id]`
     instead of firing raw `POST /api/sessions/<id>/reply` (active running,
     `replyInFlight`, non-active running thread, and non-empty existing queue).
   - (b) Multiple mid-turn card clicks preserve strict FIFO order and persist
     `status: "decided", queued: true` across reload/re-render.
   - (c) Composer draft text (`el.replyInput.value`) and pending attachments
     (`state.attachments`) remain completely untouched.
   - (d) Server `409` busy (`session_busy` / `already_running` / busy message)
     race fallback enqueues cleanly without erroring, while non-busy `409`
     (`ROUTING_BLOCKED`) and `500` surface inline error and re-enable retry.
   - (e) Allowlisted `api_action` still fires immediately while follow-up chat
     reply queues; `api_action`-only cards settle directly to `Decided`.
   - (f) `maybeFlushMessageQueue` + `dispatchQueuedSessionMessage` flush queued
     action-card replies in FIFO order, transition `Decided (Queued)` ->
     `Decided`, handle transient `409 session_busy` re-queue quietly, and
     preserve FIFO across `409 shift_rotated` re-targeting.
3. Playwright Chromium E2E (Dark + Light theme parity): live busy thread with
   multiple decision cards, untouched composer draft, immediate `api_action`,
   queued bar + sidebar badge, and idle FIFO auto-flush.
"""
from __future__ import annotations

import contextlib
import datetime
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

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import fleet_planner as _fleet_planner  # noqa: E402
import janitor as _janitor  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment guard
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


_MARKER_HELPERS = "// --- Interactive Action / Decision Cards (wp-muq) ---"
_MARKER_HELPERS_END = "// --- End Interactive Action / Decision Cards helpers (wp-muq) ---"
_MARKER_REPORT_WIRING = "// --- Browser wiring for Inline HTML Report Cards (wp-z20) ---"
_CSS_COMMENT = "/* Interactive Action / Decision Cards (wp-muq) */"


def _extract_inline_js(html: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


_JS_QUEUE_HARNESS = r'''
const assert = require("assert");

function unescapeHtml(s) {
  return String(s)
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&amp;/g, "&");
}

function actionCardMd(obj, lang) {
  return "```" + (lang || "action-card") + "\n" + JSON.stringify(obj) + "\n```";
}

function makeMemoryStorage() {
  const map = new Map();
  return {
    getItem: function (k) { return map.has(k) ? map.get(k) : null; },
    setItem: function (k, v) { map.set(String(k), String(v)); },
    removeItem: function (k) { map.delete(String(k)); },
    clear: function () { map.clear(); },
    _map: map,
  };
}

global.localStorage = makeMemoryStorage();
const _domCards = [];
global.document = {
  querySelectorAll: function (sel) {
    if (sel === "[data-action-card-key]") return _domCards.slice();
    return [];
  },
  createElement: function (tag) {
    return { tagName: tag, className: "", textContent: "" };
  },
};

function createMockActionCardEl(attrs, classStr, card) {
  const a = Object.assign({}, attrs || {});
  const cardEl = { _attrs: a, _cls: new Set(String(classStr || "").split(/\s+/).filter(Boolean)) };
  cardEl.classList = {
    add: function (c) { cardEl._cls.add(c); },
    remove: function (c) { cardEl._cls.delete(c); },
    contains: function (c) { return cardEl._cls.has(c); },
    toggle: function (c, on) {
      if (on === undefined) { if (cardEl._cls.has(c)) cardEl._cls.delete(c); else cardEl._cls.add(c); return; }
      if (on) cardEl._cls.add(c); else cardEl._cls.delete(c);
    },
  };
  cardEl.getAttribute = function (n) { return Object.prototype.hasOwnProperty.call(a, n) ? a[n] : null; };
  cardEl.setAttribute = function (n, v) { a[n] = String(v); };
  cardEl.removeAttribute = function (n) { delete a[n]; };
  const multi = !!(card && card.multi_select);
  const locked = /(?:^|\s)is-(?:decided|dismissed)(?:\s|$)/.test(String(classStr || ""));
  const opts = (card && Array.isArray(card.options)) ? card.options : [];
  const controls = { all: [], checks: [] };
  opts.forEach(function (o) {
    if (multi) {
      const cb = { type: "checkbox", checked: false, disabled: locked, value: String(o.id) };
      controls.checks.push(cb);
      controls.all.push(cb);
    } else {
      controls.all.push({ type: "button", disabled: locked, optionId: String(o.id) });
    }
  });
  if (multi) controls.all.push({ type: "button", disabled: locked, submit: true });
  controls.all.push({ type: "button", disabled: locked, dismiss: true });
  const note = (card && card.follow_up_note) ? { type: "input", value: "", disabled: locked } : null;
  if (note) controls.all.push(note);
  cardEl._note = note;
  cardEl._controls = controls;
  cardEl._banner = { textContent: "" };
  cardEl._status = { textContent: "" };
  cardEl._error = { textContent: "" };
  cardEl._pill = { textContent: "" };
  cardEl._headRight = {
    querySelector: function (sel) { return sel === ".action-card-state-pill" ? cardEl._pill : null; },
    appendChild: function (child) { cardEl._pill = child; },
  };
  cardEl.querySelectorAll = function (sel) {
    if (sel === ".action-card-checkbox") return controls.checks;
    if (sel === ".action-card-opt, .action-card-btn, .action-card-checkbox, .action-card-note-input") return controls.all;
    if (sel === ".action-card-note-input") return note ? [note] : [];
    return [];
  };
  cardEl.querySelector = function (sel) {
    if (sel === ".action-card-decided-banner") return cardEl._banner;
    if (sel === ".action-card-status") return cardEl._status;
    if (sel === ".action-card-error") return cardEl._error;
    if (sel === ".action-card-note-input") return note;
    if (sel === ".action-card-head-right") return cardEl._headRight;
    return null;
  };
  _domCards.push(cardEl);
  return cardEl;
}

function mockActionCardFromMarkdown(md) {
  const html = renderMarkdown(md);
  const key = html.match(/data-action-card-key="([^"]*)"/);
  if (!key) throw new Error("rendered markdown carries no action card: " + html);
  const thread = html.match(/data-action-thread-id="([^"]*)"/);
  const payload = html.match(/data-action-card-payload="([^"]*)"/);
  const classMatch = html.match(/<div class="(action-card[^"]*)"/);
  const cardJson = payload ? JSON.parse(unescapeHtml(payload[1])) : null;
  const elNode = createMockActionCardEl(
    {
      "data-action-card-key": unescapeHtml(key[1]),
      "data-action-thread-id": thread ? unescapeHtml(thread[1]) : "",
      "data-action-card-payload": payload ? unescapeHtml(payload[1]) : "",
    },
    classMatch ? classMatch[1] : "action-card",
    cardJson
  );
  return { el: elNode, html: html, key: unescapeHtml(key[1]), card: cardJson };
}

function jsonRes(status, obj) {
  const txt = JSON.stringify(obj);
  return {
    ok: status >= 200 && status < 300,
    status: status,
    text: async function () { return txt; },
    json: async function () { return obj; },
  };
}

// Runtime shell globals expected by the extracted queue functions.
const QUEUE_LS_KEY = "wolfeden.messageQueues.v1";
const hooks = {
  savedQueues: 0,
  renderedBar: 0,
  renderedSidebar: 0,
  polledActive: 0,
  fetchedSessions: 0,
  toasts: [],
  jumpedTo: [],
};

const state = {
  view: "threads",
  activeId: "harness:alpha-1",
  activeCouncilId: null,
  activeMeta: { id: "harness:alpha-1", status: "running", can_reply: true },
  activeCouncil: null,
  sessions: [
    { id: "harness:alpha-1", status: "running", can_reply: true },
    { id: "harness:alpha-2", status: "running", can_reply: true },
    { id: "harness:idle-1", status: "done", can_reply: true },
  ],
  replyInFlight: false,
  attachments: [{ path: "/tmp/keep-me.png", name: "keep-me.png" }],
  messageQueues: {},
  flushingQueueKeys: new Set(),
};

const el = {
  replyInput: { value: "My unsent composer draft!", style: { height: "42px" }, scrollHeight: 42, focus: function () {} },
  replyModel: { value: "claude-opus" },
  replyEffort: { value: "high" },
  replyPermMode: { value: "default" },
  replyError: { textContent: "", _cls: new Set(), classList: { add: function (c) { el.replyError._cls.add(c); }, remove: function (c) { el.replyError._cls.delete(c); }, contains: function (c) { return el.replyError._cls.has(c); } } },
  composerStatus: { textContent: "" },
  queuedMessagesBar: { style: { display: "none" }, innerHTML: "", addEventListener: function () {} },
};

function saveMessageQueues() {
  hooks.savedQueues += 1;
  localStorage.setItem(QUEUE_LS_KEY, JSON.stringify(state.messageQueues || {}));
}
function renderSidebar() { hooks.renderedSidebar += 1; }
function updateHeader() {}
async function pollActive() { hooks.polledActive += 1; }
async function fetchSessions() { hooks.fetchedSessions += 1; }
async function selectSession(id) { state.activeId = id; }
function showRotationToast(msg, target) { hooks.toasts.push({ msg: msg, target: target }); }
async function jumpToLiveShift(target) {
  hooks.jumpedTo.push(target);
  state.activeId = target;
  state.activeMeta = { id: target, status: "done", can_reply: true };
}
function renderAttachmentBar() {}
function fetchCouncils() {}
function renderCouncilThread() {}
'''


_JS_TEST_BUSY_FIFO_AND_DRAFT = r'''
(async function () {
  const fetchCalls = [];
  const spyFetch = async function (url, init) {
    fetchCalls.push({ url: url, init: init });
    return jsonRes(200, { ok: true });
  };

  // (a) + (b) + (c): Multiple clicks while active thread is running enqueue in FIFO
  // order without firing /reply or disturbing composer draft / attachments.
  const c1 = mockActionCardFromMarkdown(actionCardMd({
    id: "card-1",
    title: "Choose deployment window",
    category: "decision",
    options: [
      { id: "now", label: "Deploy now", style: "primary", reply_text: "Ship now." },
      { id: "later", label: "Wait for Pulse", style: "secondary" },
    ],
  }));
  const c2 = mockActionCardFromMarkdown(actionCardMd({
    id: "card-2",
    title: "Select follow-up checks",
    category: "choice",
    multi_select: true,
    follow_up_note: true,
    options: [
      { id: "lint", label: "Run lint", reply_text: "Run ruff + node --check" },
      { id: "e2e", label: "Run E2E", reply_text: "Run Playwright E2E" },
    ],
  }));
  c2.el._controls.checks[0].checked = true;
  c2.el._controls.checks[1].checked = true;
  c2.el._note.value = "Include light mode";

  const r1 = await handleActionCardAction(c1.el, "select", "now", { fetchImpl: spyFetch });
  const r2 = await handleActionCardAction(c2.el, "submit_multi", "", { fetchImpl: spyFetch });

  assert.strictEqual(fetchCalls.length, 0, "busy thread must NOT call raw POST /reply");
  assert.strictEqual(r1.ok, true);
  assert.strictEqual(r1.queued, true);
  assert.strictEqual(r1.queueKey, "session:harness:alpha-1");
  assert.strictEqual(r1.queuePosition, 1);
  assert.strictEqual(r2.ok, true);
  assert.strictEqual(r2.queued, true);
  assert.strictEqual(r2.queuePosition, 2);

  // Composer draft and attachments MUST remain untouched!
  assert.strictEqual(el.replyInput.value, "My unsent composer draft!", "composer draft must stay untouched");
  assert.strictEqual(state.attachments.length, 1, "pending attachments must stay untouched");
  assert.strictEqual(state.attachments[0].path, "/tmp/keep-me.png");

  // Queue holds exact FIFO order.
  const q = state.messageQueues["session:harness:alpha-1"];
  assert.strictEqual(Array.isArray(q) && q.length, 2, "expected 2 FIFO queued replies");
  assert.strictEqual(q[0].message, "Ship now.");
  assert.strictEqual(q[0].cardKey, c1.key);
  assert.strictEqual(q[0].source, "action_card");
  assert.ok(q[1].message.indexOf("Run ruff + node --check") !== -1);
  assert.ok(q[1].message.indexOf("Include light mode") !== -1);
  assert.strictEqual(q[1].cardKey, c2.key);

  // Immediate UI feedback: Decided (Queued) + .is-queued + queued bar + sidebar.
  assert.strictEqual(c1.el.classList.contains("is-decided"), true);
  assert.strictEqual(c1.el.classList.contains("is-queued"), true);
  assert.ok(c1.el._pill.textContent.indexOf("Decided (Queued): Deploy now") === 0, "pill: " + c1.el._pill.textContent);
  assert.ok(c1.el._banner.textContent.indexOf("Decided (Queued): Deploy now") === 0);
  assert.ok(el.queuedMessagesBar.innerHTML.indexOf("Queued (2)") !== -1, "queued bar rendered");
  assert.ok(hooks.savedQueues >= 2, "queues persisted to localStorage");
  assert.ok(hooks.renderedSidebar >= 2, "sidebar badge refreshed");

  // Reload persistence: re-rendering markdown restores Decided (Queued) & .is-queued.
  actionCardStateCache.clear();
  const c1Reload = mockActionCardFromMarkdown(actionCardMd({
    id: "card-1",
    title: "Choose deployment window",
    category: "decision",
    options: [
      { id: "now", label: "Deploy now", style: "primary", reply_text: "Ship now." },
      { id: "later", label: "Wait for Pulse", style: "secondary" },
    ],
  }));
  assert.ok(c1Reload.html.indexOf("action-card is-decided is-queued") !== -1, "reload keeps is-queued class");
  assert.ok(c1Reload.html.indexOf("Decided (Queued): Deploy now") !== -1, "reload keeps Decided (Queued) label");

  // Non-active running thread also queues onto its own thread key.
  state.activeId = "harness:idle-1";
  state.activeMeta = { id: "harness:idle-1", status: "done", can_reply: true };
  const cBg = mockActionCardFromMarkdown(actionCardMd({
    id: "card-bg",
    title: "Background approval",
    options: [{ id: "ok", label: "Approve", reply_text: "Approved in background." }],
  }));
  cBg.el.setAttribute("data-action-thread-id", "harness:alpha-2");
  actionCardRegistry.set(cBg.key, { card: cBg.card, rawCode: "", threadId: "harness:alpha-2" });
  const rBg = await handleActionCardAction(cBg.el, "select", "ok", { fetchImpl: spyFetch });
  assert.strictEqual(rBg.ok, true);
  assert.strictEqual(rBg.queued, true);
  assert.strictEqual(rBg.queueKey, "session:harness:alpha-2");
  assert.strictEqual(fetchCalls.length, 0, "non-active running thread must also queue");

  // Idle thread with replyInFlight === true ALSO queues instead of raw reply.
  state.replyInFlight = true;
  const cInflight = mockActionCardFromMarkdown(actionCardMd({
    id: "card-inflight",
    title: "In-flight guard",
    options: [{ id: "go", label: "Go", reply_text: "Go after inflight." }],
  }));
  const rInflight = await handleActionCardAction(cInflight.el, "select", "go", { fetchImpl: spyFetch });
  assert.strictEqual(rInflight.ok, true);
  assert.strictEqual(rInflight.queued, true);
  assert.strictEqual(rInflight.queueKey, "session:harness:idle-1");
  assert.strictEqual(fetchCalls.length, 0, "replyInFlight must queue instead of raw POST");

  // Already-non-empty queue preserves FIFO even after replyInFlight clears.
  state.replyInFlight = false;
  const cTail = mockActionCardFromMarkdown(actionCardMd({
    id: "card-tail",
    title: "Tail FIFO check",
    options: [{ id: "tail", label: "Tail", reply_text: "Second in idle queue." }],
  }));
  const rTail = await handleActionCardAction(cTail.el, "select", "tail", { fetchImpl: spyFetch });
  assert.strictEqual(rTail.ok, true);
  assert.strictEqual(rTail.queued, true);
  assert.strictEqual(rTail.queuePosition, 2, "must append behind existing queued item");
  assert.strictEqual(fetchCalls.length, 0);

  console.log("ACTION_CARD_QUEUE_BUSY_FIFO_DRAFT_OK");
})().catch(function (err) { console.error(err); process.exit(1); });
'''


_JS_TEST_409_AND_API_ACTION = r'''
(async function () {
  // Set active thread to idle so handleActionCardAction attempts direct POST /reply.
  state.activeId = "harness:idle-1";
  state.activeMeta = { id: "harness:idle-1", status: "done", can_reply: true };
  state.sessions = [{ id: "harness:idle-1", status: "done", can_reply: true }];
  state.messageQueues = {};

  // (d1) Race-condition 409 session_busy falls back cleanly into the queue.
  const calls1 = [];
  const busyFetch = async function (url, init) {
    calls1.push({ url: url, init: init });
    return jsonRes(409, { error: "Session is currently running; wait for the turn to finish", code: "session_busy" });
  };
  const cBusy409 = mockActionCardFromMarkdown(actionCardMd({
    id: "card-409-busy",
    title: "Race 409 busy",
    options: [{ id: "a", label: "Proceed", reply_text: "Proceed on race." }],
  }));
  const rBusy409 = await handleActionCardAction(cBusy409.el, "select", "a", { fetchImpl: busyFetch });
  assert.strictEqual(calls1.length, 1);
  assert.strictEqual(rBusy409.ok, true);
  assert.strictEqual(rBusy409.queued, true);
  assert.strictEqual(cBusy409.el._error.textContent, "", "409 busy must not show an inline error");
  assert.strictEqual(cBusy409.el.classList.contains("is-queued"), true);
  assert.strictEqual(state.messageQueues["session:harness:idle-1"].length, 1);
  assert.strictEqual(state.messageQueues["session:harness:idle-1"][0].message, "Proceed on race.");

  // (d2) Race-condition 409 already_running also falls back cleanly.
  state.messageQueues = {};
  const alreadyFetch = async function () {
    return jsonRes(409, { status: "already_running", error: "Already running" });
  };
  const cAlready = mockActionCardFromMarkdown(actionCardMd({
    id: "card-409-already",
    title: "Race 409 already_running",
    options: [{ id: "a", label: "Continue", reply_text: "Continue please." }],
  }));
  const rAlready = await handleActionCardAction(cAlready.el, "select", "a", { fetchImpl: alreadyFetch });
  assert.strictEqual(rAlready.ok, true);
  assert.strictEqual(rAlready.queued, true);
  assert.strictEqual(state.messageQueues["session:harness:idle-1"].length, 1);

  // (d3) Non-busy 409 (ROUTING_BLOCKED) MUST NOT enqueue; shows error & unlocks card!
  state.messageQueues = {};
  const blockedFetch = async function () {
    return jsonRes(409, { code: "ROUTING_BLOCKED", error: "Routing blocked by policy" });
  };
  const cBlocked = mockActionCardFromMarkdown(actionCardMd({
    id: "card-409-blocked",
    title: "Policy block",
    options: [{ id: "a", label: "Try", reply_text: "Try anyway." }],
  }));
  const rBlocked = await handleActionCardAction(cBlocked.el, "select", "a", { fetchImpl: blockedFetch });
  assert.strictEqual(rBlocked.ok, false);
  assert.ok(cBlocked.el._error.textContent.indexOf("Routing blocked") !== -1);
  assert.strictEqual(cBlocked.el._controls.all[0].disabled, false, "non-busy 409 must unlock card for retry");
  assert.strictEqual(state.messageQueues["session:harness:idle-1"], undefined);

  // (e1) Allowlisted api_action fires IMMEDIATELY on a busy thread while follow-up chat reply queues!
  state.activeId = "harness:alpha-1";
  state.activeMeta = { id: "harness:alpha-1", status: "running", can_reply: true };
  state.sessions = [{ id: "harness:alpha-1", status: "running", can_reply: true }];
  state.messageQueues = {};
  const apiCalls = [];
  const apiFetch = async function (url, init) {
    apiCalls.push({ url: url, method: init.method, body: JSON.parse(init.body) });
    return jsonRes(200, { ok: true, dry_run: true });
  };
  const cApiAndReply = mockActionCardFromMarkdown(actionCardMd({
    id: "card-api-plus-reply",
    title: "Run Janitor & notify",
    category: "cleanup",
    options: [{
      id: "dry",
      label: "Dry-run Janitor",
      style: "primary",
      api_action: { method: "POST", path: "/api/janitor/run", body: { dry_run: true } },
      reply_text: "I ran a Janitor dry-run — review the output next.",
    }],
  }));
  const rApi = await handleActionCardAction(cApiAndReply.el, "select", "dry", { fetchImpl: apiFetch });
  assert.strictEqual(rApi.ok, true);
  assert.strictEqual(rApi.queued, true);
  assert.strictEqual(rApi.apiResults.length, 1);
  assert.strictEqual(apiCalls.length, 1, "ONLY api_action must fire immediately; chat reply must queue");
  assert.strictEqual(apiCalls[0].url, "/api/janitor/run");
  assert.deepStrictEqual(apiCalls[0].body, { dry_run: true });
  assert.strictEqual(state.messageQueues["session:harness:alpha-1"].length, 1);
  assert.strictEqual(state.messageQueues["session:harness:alpha-1"][0].message, "I ran a Janitor dry-run — review the output next.");
  assert.strictEqual(cApiAndReply.el.classList.contains("is-queued"), true);

  // (e2) Allowlisted api_action ONLY (no reply_text, no note) fires immediately and does NOT queue!
  const cApiOnly = mockActionCardFromMarkdown(actionCardMd({
    id: "card-api-only",
    title: "Silent config toggle",
    category: "config",
    options: [{
      id: "cfg",
      label: "Save config",
      api_action: { method: "PATCH", path: "/api/config", body: { low_spend_mode: false } },
    }],
  }));
  const rApiOnly = await handleActionCardAction(cApiOnly.el, "select", "cfg", { fetchImpl: apiFetch });
  assert.strictEqual(rApiOnly.ok, true);
  assert.strictEqual(rApiOnly.queued, false);
  assert.strictEqual(apiCalls.length, 2);
  assert.strictEqual(apiCalls[1].url, "/api/config");
  assert.strictEqual(state.messageQueues["session:harness:alpha-1"].length, 1, "api_action-only must not add to queue");
  assert.strictEqual(cApiOnly.el.classList.contains("is-queued"), false);

  console.log("ACTION_CARD_QUEUE_409_AND_API_OK");
})().catch(function (err) { console.error(err); process.exit(1); });
'''


_JS_TEST_FLUSH_AND_ROTATION = r'''
(async function () {
  // Set up active running thread and enqueue 2 decision cards.
  state.activeId = "harness:shift-1";
  state.activeMeta = { id: "harness:shift-1", status: "running", can_reply: true };
  state.sessions = [{ id: "harness:shift-1", status: "running", can_reply: true }];
  state.messageQueues = {};

  const c1 = mockActionCardFromMarkdown(actionCardMd({
    id: "flush-1",
    title: "Step 1",
    options: [{ id: "a", label: "First", reply_text: "Decision 1" }],
  }));
  const c2 = mockActionCardFromMarkdown(actionCardMd({
    id: "flush-2",
    title: "Step 2",
    options: [{ id: "b", label: "Second", reply_text: "Decision 2" }],
  }));

  await handleActionCardAction(c1.el, "select", "a", { fetchImpl: async function () { throw new Error("should not call"); } });
  await handleActionCardAction(c2.el, "select", "b", { fetchImpl: async function () { throw new Error("should not call"); } });
  assert.strictEqual(state.messageQueues["session:harness:shift-1"].length, 2);
  assert.strictEqual(c1.el.classList.contains("is-queued"), true);
  assert.strictEqual(c2.el.classList.contains("is-queued"), true);

  // 1) Transient 409 session_busy during flush keeps FIFO intact with zero red error banner.
  global.fetch = async function () {
    return jsonRes(409, { code: "session_busy", error: "Still finishing" });
  };
  await maybeFlushMessageQueue("session:harness:shift-1");
  assert.strictEqual(state.messageQueues["session:harness:shift-1"].length, 2, "must re-queue at head");
  assert.strictEqual(state.messageQueues["session:harness:shift-1"][0].message, "Decision 1", "FIFO order kept");
  assert.strictEqual(el.replyError.classList.contains("show"), false, "transient busy must not flash red replyError");
  assert.strictEqual(c1.el.classList.contains("is-queued"), true, "still queued until accepted");

  // 2) 409 shift_rotated re-targets BOTH card1 and card2 to shift-2 in strict FIFO order!
  global.fetch = async function () {
    return jsonRes(409, { code: "shift_rotated", live_target_id: "harness:shift-2", error: "Shift rotated" });
  };
  await maybeFlushMessageQueue("session:harness:shift-1");
  assert.strictEqual(state.messageQueues["session:harness:shift-1"], undefined, "old shift queue drained");
  const moved = state.messageQueues["session:harness:shift-2"];
  assert.strictEqual(Array.isArray(moved) && moved.length, 2, "both items moved to live shift");
  assert.strictEqual(moved[0].message, "Decision 1");
  assert.strictEqual(moved[1].message, "Decision 2");
  assert.strictEqual(c1.el.classList.contains("is-queued"), true, "remains queued until live shift accepts");

  // 3) Live shift accepts card1 then card2 in strict FIFO order and upgrades DOM + persisted state!
  const sentOrder = [];
  global.fetch = async function (url, init) {
    sentOrder.push({ url: url, body: JSON.parse(init.body) });
    return jsonRes(200, { ok: true, id: "harness:shift-2" });
  };
  await maybeFlushMessageQueue("session:harness:shift-2");
  assert.strictEqual(sentOrder.length, 1);
  assert.strictEqual(sentOrder[0].url, "/api/sessions/harness%3Ashift-2/reply");
  assert.strictEqual(sentOrder[0].body.message, "Decision 1");
  assert.strictEqual(c1.el.classList.contains("is-queued"), false, "card1 transitioned from Queued -> Decided");
  assert.ok(c1.el._pill.textContent.indexOf("Decided: First") === 0, "pill updated: " + c1.el._pill.textContent);
  assert.strictEqual(getActionCardState(c1.key).queued, false, "persisted queued cleared for card1");
  assert.strictEqual(c2.el.classList.contains("is-queued"), true, "card2 still queued");

  await maybeFlushMessageQueue("session:harness:shift-2");
  assert.strictEqual(sentOrder.length, 2);
  assert.strictEqual(sentOrder[1].body.message, "Decision 2");
  assert.strictEqual(c2.el.classList.contains("is-queued"), false, "card2 transitioned from Queued -> Decided");
  assert.ok(c2.el._pill.textContent.indexOf("Decided: Second") === 0);
  assert.strictEqual(getActionCardState(c2.key).queued, false);
  assert.strictEqual(state.messageQueues["session:harness:shift-2"], undefined, "queue empty after FIFO flush");

  console.log("ACTION_CARD_QUEUE_FLUSH_ROTATION_OK");
})().catch(function (err) { console.error(err); process.exit(1); });
'''


class TestActionCardQueueStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def test_queued_css_dark_and_light_parity(self) -> None:
        css_start = self.html.index(_CSS_COMMENT)
        css_end = self.html.index("</style>", css_start)
        css_block = self.html[css_start:css_end]

        self.assertIn(".action-card.is-decided.is-queued", css_block)
        self.assertIn(".action-card.is-decided.is-queued .action-card-state-pill", css_block)
        self.assertIn(".action-card.is-decided.is-queued .action-card-decided-banner", css_block)
        for prefix in (':root[data-theme="light"]', "body.theme-light", "body.light"):
            for sel in (
                ".action-card.is-decided.is-queued",
                ".action-card.is-decided.is-queued .action-card-state-pill",
                ".action-card.is-decided.is-queued .action-card-decided-banner",
            ):
                self.assertIn(f"{prefix} {sel}", css_block, f"missing light-theme rule: {prefix} {sel}")

    def test_inline_js_passes_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        js = _extract_inline_js(self.html)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            p = pathlib.Path(tmpdir) / "index_inline.js"
            p.write_text(js, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, "node --check failed:\n" + proc.stderr)


class TestActionCardQueueNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        copy_start = cls.html.index("const COPY_ICON_SVG =")
        copy_end = cls.html.index("\n", copy_start)
        cls.copy_icon_src = cls.html[copy_start:copy_end]

        esc_start = cls.html.index("function esc(str) {")
        ansi_start = cls.html.index("const ANSI_ESCAPE_RE", esc_start)
        cls.helper_src = cls.html[esc_start:ansi_start]

        hl_start = cls.html.index("const _HL_KEYWORDS = new Set([")
        hl_end = cls.html.index("window._onChatImgError = function", hl_start)
        cls.highlight_src = cls.html[hl_start:hl_end]

        card_start = cls.html.index("function splitTableRow(")
        card_end = cls.html.index(_MARKER_REPORT_WIRING, card_start)
        cls.card_src = cls.html[card_start:card_end]

        # Extract the real queue helpers verbatim from index.html.
        q_start = cls.html.index("  function activeQueueKey() {")
        q_end = cls.html.index("  if (el.queuedMessagesBar) {", q_start)
        cls.queue_src = cls.html[q_start:q_end]

        cls.bundle = "\n".join(
            (cls.copy_icon_src, cls.helper_src, cls.highlight_src, cls.card_src, _JS_QUEUE_HARNESS, cls.queue_src)
        )

    def _run_js(self, script: str, marker: str, name: str) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            p = pathlib.Path(tmpdir) / name
            p.write_text(self.bundle + "\n" + script, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(p)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        self.assertEqual(proc.returncode, 0, f"Node test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn(marker, proc.stdout)

    def test_busy_thread_queues_fifo_and_preserves_composer_draft(self) -> None:
        self._run_js(_JS_TEST_BUSY_FIFO_AND_DRAFT, "ACTION_CARD_QUEUE_BUSY_FIFO_DRAFT_OK", "t_busy_fifo.js")

    def test_409_busy_fallback_and_immediate_api_action(self) -> None:
        self._run_js(_JS_TEST_409_AND_API_ACTION, "ACTION_CARD_QUEUE_409_AND_API_OK", "t_409_api.js")

    def test_fifo_flush_and_shift_rotation_retargeting(self) -> None:
        self._run_js(_JS_TEST_FLUSH_AND_ROTATION, "ACTION_CARD_QUEUE_FLUSH_ROTATION_OK", "t_flush_rot.js")


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestActionCardQueuePlaywrightE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = contextlib.ExitStack()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self._stack.callback(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.projects_dir = self.root / "projects"
        self.repo_dir = self.root / "repo"
        for d in (self.runs_dir, self.projects_dir, self.repo_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.config_path = self.root / "wolfeden.json"
        self.projects_path = self.root / "wolfeden-projects.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.councils_path = self.root / "wolfeden-councils.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.tasks_path = self.root / "wolfeden-tasks.json"
        self.creds_path = self.root / ".credentials.json"
        self.bridge_log_path = self.root / "bridge-log.jsonl"
        self.runtime_tokens_path = self.root / "runtime-tokens.json"
        self.fleet_policy_path = self.root / "fleet-policy.json"
        self.fleet_audit_path = self.root / "fleet-audit.jsonl"
        self.janitor_cfg_path = self.root / "janitor.json"
        self.janitor_audit_path = self.root / "janitor-audit.jsonl"
        self.schedules_path = self.root / "schedules.json"

        self.run_id = "e2e-cardqueue-1"
        self.session_id = f"harness:{self.run_id}"
        self._seed_fixtures()

        def _patch(obj, attr, val):
            old = getattr(obj, attr)
            self._stack.callback(lambda: setattr(obj, attr, old))
            setattr(obj, attr, val)

        _patch(_projects, "PROJECTS_PATH", self.projects_path)
        _patch(_projects, "PROJECTS_DIR", self.projects_dir)
        _patch(_bridge, "BRIDGE_LOG_PATH", self.bridge_log_path)
        _patch(_server, "RUNTIME_TOKENS_PATH", self.runtime_tokens_path)
        _patch(_server, "RUNS_DIR", self.runs_dir)
        _patch(_server, "EXTRA_RUNS_DIRS", [])
        _patch(_server, "PROJECTS_DIR", self.projects_dir)
        _patch(_server, "WOLFEDEN_CONFIG_PATH", self.config_path)
        _patch(_server, "WOLFEDEN_TASKS_PATH", self.tasks_path)
        _patch(_server, "CLAUDE_CREDENTIALS_PATH", self.creds_path)
        _patch(_council, "ALPHAS_PATH", self.alphas_path)
        _patch(_council, "COUNCILS_PATH", self.councils_path)
        _patch(_providers, "PROFILES_PATH", self.profiles_path)
        _patch(_fleet_planner, "DEFAULT_FLEET_POLICY_PATH", self.fleet_policy_path)
        _patch(_fleet_planner, "DEFAULT_FLEET_AUDIT_PATH", self.fleet_audit_path)
        _patch(_janitor, "DEFAULT_JANITOR_CONFIG_PATH", self.janitor_cfg_path)
        _patch(_janitor, "DEFAULT_JANITOR_AUDIT_PATH", self.janitor_audit_path)
        _patch(_scheduler, "DEFAULT_SCHEDULES_PATH", self.schedules_path)
        _patch(_scheduler, "default_schedules_path", lambda: self.schedules_path)
        _patch(_server, "DEMO_MODE", False)
        _patch(_server, "_AGY_USAGE_SUBPROCESS_ENABLED", False)
        _patch(_server, "_list_claude_sessions", lambda *a, **kw: [])
        if hasattr(_server, "_agy_store"):
            _patch(_server._agy_store, "list_antigravity_sessions", lambda *a, **kw: [])
        _patch(_server, "_fetch_repo_prs_sync", lambda *a, **kw: {})
        if hasattr(_server, "_list_codex_sessions"):
            _patch(_server, "_list_codex_sessions", lambda *a, **kw: [])

        reset_server_caches()
        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

        def _stop():
            self.httpd.shutdown()
            self.httpd.server_close()
            reset_server_caches()

        self._stack.callback(_stop)

    def tearDown(self) -> None:
        self._stack.close()

    def _write_json(self, path: pathlib.Path, data) -> None:
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")

    def _seed_fixtures(self) -> None:
        self._write_json(self.config_path, {"warm_sessions_enabled": True})
        self._write_json(self.alphas_path, {"alphas": [{"handle": "torin", "name": "Torin", "model": "claude-opus"}]})
        self._write_json(self.profiles_path, {"profiles": [{"id": "claude", "name": "Claude", "slots": {}}]})
        self._write_json(
            self.projects_path,
            {
                "projects": [
                    {
                        "id": "proj_cq",
                        "slug": "cq",
                        "name": "CardQueue Repo",
                        "cwd": str(self.repo_dir),
                        "lead_alpha_handle": "torin",
                        "status": "active",
                    }
                ],
                "active_project_id": "proj_cq",
            },
        )
        self._write_meta("running")
        card1 = {
            "id": "e2e-card-1",
            "title": "Approve release track",
            "category": "decision",
            "options": [
                {"id": "ship", "label": "Ship Release", "style": "primary", "reply_text": "Ship Release approved"},
                {"id": "hold", "label": "Hold", "style": "secondary"},
            ],
        }
        card2 = {
            "id": "e2e-card-2",
            "title": "Run Janitor dry-run",
            "category": "cleanup",
            "options": [
                {
                    "id": "jan",
                    "label": "Dry-Run Now",
                    "style": "primary",
                    "api_action": {"method": "POST", "path": "/api/janitor/run", "body": {"dry_run": True}},
                    "reply_text": "Janitor dry-run triggered",
                }
            ],
        }
        md_text = (
            "Two decisions ready:\n\n"
            "```action-card\n" + json.dumps(card1) + "\n```\n\n"
            "```decision-card\n" + json.dumps(card2) + "\n```\n"
        )
        events = [
            {"type": "system", "subtype": "init", "session_id": self.run_id},
            {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": md_text}]},
            },
        ]
        with (self.runs_dir / f"{self.run_id}.events.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
            for ev in events:
                fh.write(json.dumps(ev) + "\n")

    def _write_meta(self, status: str) -> None:
        now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta = {
            "session_id": self.run_id,
            "agent_title": "Busy Alpha Thread",
            "role": "alpha",
            "status": status,
            "model": "claude-opus",
            "cwd": str(self.repo_dir),
            "started_at": now_iso,
            "updated_at": now_iso,
            "ended_at": None if status == "running" else now_iso,
        }
        if status == "running":
            meta["pid"] = os.getpid()
        self._write_json(self.runs_dir / f"{self.run_id}.meta.json", meta)
        reset_server_caches()

    def _run_theme_pass(self, browser, theme: str) -> None:
        self._write_meta("running")
        ctx = browser.new_context(viewport={"width": 1360, "height": 900})
        if theme == "light":
            ctx.add_init_script(
                "try { localStorage.setItem('wolfeden.theme', 'light'); } catch (_) {}"
                "document.addEventListener('DOMContentLoaded', () => {"
                " document.documentElement.setAttribute('data-theme', 'light');"
                " document.documentElement.classList.add('theme-light');"
                " if (document.body) document.body.classList.add('theme-light', 'light');"
                "});"
            )
        page = ctx.new_page()
        page_errors = []
        console_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

        reply_posts = []
        janitor_posts = []

        def _handle_reply(route):
            body = json.loads(route.request.post_data or "{}")
            reply_posts.append(body.get("message", ""))
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "id": self.session_id}))

        def _handle_janitor(route):
            body = json.loads(route.request.post_data or "{}")
            janitor_posts.append(body)
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "dry_run": True}))

        page.route("**/api/sessions/*/reply", _handle_reply)
        page.route("**/api/janitor/run", _handle_janitor)

        try:
            page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=20000)
            page.wait_for_selector(".action-card", timeout=15000)
            cards = page.locator(".action-card")
            self.assertEqual(cards.count(), 2, f"[{theme}] expected 2 rendered action cards")

            # Draft text in composer MUST remain untouched by card clicks.
            page.fill("#replyInput", "Do not clobber my draft")

            # Click Card 1 while thread is running -> queued, no /reply call.
            cards.nth(0).locator('[data-action-card-option="ship"]').click()
            page.wait_for_function(
                "() => document.querySelectorAll('.action-card')[0].classList.contains('is-queued')",
                timeout=8000,
            )
            self.assertEqual(reply_posts, [], f"[{theme}] busy click must not hit /reply")
            self.assertIn("Decided (Queued): Ship Release", cards.nth(0).locator(".action-card-state-pill").inner_text())
            self.assertEqual(page.input_value("#replyInput"), "Do not clobber my draft")

            # Click Card 2 (api_action + reply_text) while still running -> api_action fires immediately, chat reply queues #2.
            cards.nth(1).locator('[data-action-card-option="jan"]').click()
            page.wait_for_function(
                "() => document.querySelectorAll('.action-card')[1].classList.contains('is-queued')",
                timeout=8000,
            )
            self.assertEqual(len(janitor_posts), 1, f"[{theme}] allowlisted api_action must fire immediately")
            self.assertEqual(janitor_posts[0], {"dry_run": True})
            self.assertEqual(reply_posts, [], f"[{theme}] card 2 chat reply must still queue while busy")
            self.assertEqual(page.input_value("#replyInput"), "Do not clobber my draft")

            bar_text = page.locator("#queuedMessagesBar").inner_text()
            self.assertIn("Queued (2)", bar_text)
            self.assertLess(
                bar_text.index("Ship Release approved"),
                bar_text.index("Janitor dry-run triggered"),
                f"[{theme}] queued bar must preserve FIFO order",
            )

            # Transition thread to done (idle) -> poll auto-flushes FIFO and upgrades cards to Decided!
            self._write_meta("done")
            page.wait_for_function(
                "() => !document.querySelectorAll('.action-card')[0].classList.contains('is-queued')"
                " && !document.querySelectorAll('.action-card')[1].classList.contains('is-queued')",
                timeout=12000,
            )
            self.assertEqual(
                reply_posts,
                ["Ship Release approved", "Janitor dry-run triggered"],
                f"[{theme}] queued replies must auto-flush in strict FIFO order",
            )
            self.assertNotIn("Queued", cards.nth(0).locator(".action-card-state-pill").inner_text())
            self.assertIn("Decided: Ship Release", cards.nth(0).locator(".action-card-state-pill").inner_text())
            self.assertIn("Decided: Dry-Run Now", cards.nth(1).locator(".action-card-state-pill").inner_text())
            self.assertEqual(page.input_value("#replyInput"), "Do not clobber my draft")
            self.assertEqual(page_errors, [], f"[{theme}] unexpected page errors: {page_errors}")
            self.assertEqual(console_errors, [], f"[{theme}] unexpected console errors: {console_errors}")
        finally:
            ctx.close()

    def test_dark_and_light_busy_action_card_queue_e2e(self) -> None:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                self._run_theme_pass(browser, "dark")
                self._run_theme_pass(browser, "light")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
