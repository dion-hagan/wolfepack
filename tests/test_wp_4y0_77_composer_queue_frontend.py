#!/usr/bin/env python3
"""Hermetic frontend regression tests for wp-4y0.77.

Covers composer queue message-swallowing & FIFO-jump fixes:
1. Server-authoritative hydrate(tid) restores active server items into host
   state.messageQueues, restores mirrors, preserves unsynced pendingRows, and
   does NOT resurrect delivered/cancelled items.
2. postEnqueue / onLocalEnqueue sends full metadata (client_msg_id, local_id,
   rawMsg, model, effort, permission_mode, attachments, card_id, cardKey,
   decision_meta) and stamps serverId back onto the local queue item.
3. hasPendingFifo returns true for queued local/server send_now/claimed items
   and pending rows, false for send_later/deferred-only items, and sendReply()
   in index.html wires hasPendingFifo so Message B cannot jump ahead of A.
4. Non-destructive flushSessionQueue keeps the queue intact in memory and
   localStorage WHILE /reply is in flight (zero _dispatching persisted),
   removes ONLY the matching item after confirmation, and confirms via
   POST /confirm (never DELETE).
5. HTTP 409 queue_item_in_flight keeps the item intact with no dispatchFailed
   flag and triggers re-hydration.
6. HTTP 409 shift_rotated calls POST /api/sessions/<old>/queue/transfer and
   moves items/mirrors/pending to the live shift without calling DELETE.
7. Cross-tab mergeSaveLocalStorage preserves unrelated tab keys and
   installStorageSync notifies listeners on external changes.
8. index.html stays strictly net <= +30 lines, adds zero new inline named
   function declarations, uses UTF-8 no BOM + LF, and passes Monolith Freeze.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
JS_MODULE = ROOT / "packages" / "wolfeden" / "js" / "composer-queue.js"
INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"
NODE = shutil.which("node")


def _run_node(script: str, marker: str, tc: unittest.TestCase) -> None:
    if not NODE:
        tc.skipTest("node not available on PATH")
    prelude = (
        '"use strict";\n'
        'const assert = require("assert");\n'
        f'const MOD_PATH = {json.dumps(JS_MODULE.as_posix())};\n'
        'const mod = require(MOD_PATH);\n'
        'function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }\n'
        'function makeLocalStorage(initial) {\n'
        '  const store = Object.assign({}, initial || {});\n'
        '  return {\n'
        '    _store: store,\n'
        '    getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },\n'
        '    setItem(k, v) { store[k] = String(v); },\n'
        '    removeItem(k) { delete store[k]; },\n'
        '  };\n'
        '}\n'
        'function makeHost(ls, lsKey) {\n'
        '  const queues = {};\n'
        '  let renders = 0;\n'
        '  const rotations = [];\n'
        '  const host = {\n'
        '    queues, rotations,\n'
        '    getRenders() { return renders; },\n'
        '    getQueue(k) { return queues[k] || []; },\n'
        '    setQueue(k, list) { if (Array.isArray(list) && list.length) queues[k] = list; else delete queues[k]; },\n'
        '    saveKey(k) { mod.mergeSaveLocalStorage(lsKey, queues, k); },\n'
        '    render() { renders++; },\n'
        '    isBusy() { return false; },\n'
        '    dispatchSession: async () => true,\n'
        '    onShiftRotated(oldTid, liveTid, moved) { rotations.push({ oldTid, liveTid, moved }); },\n'
        '  };\n'
        '  return host;\n'
        '}\n'
        'function jsonRes(status, body) {\n'
        '  return Promise.resolve({ ok: status >= 200 && status < 300, status, json: () => Promise.resolve(body) });\n'
        '}\n'
        'function srvItem(id, text, extra) {\n'
        '  return Object.assign({\n'
        '    id, thread_id: "th-1", source: "composer", sender: "human",\n'
        '    text, priority: "normal", delivery_mode: "send_now", status: "queued",\n'
        '    defer_reason: "", defer_until: null, metadata: {},\n'
        '    created_at: "2027-01-02T12:00:00Z", updated_at: "2027-01-02T12:00:00Z"\n'
        '  }, extra || {});\n'
        '}\n'
        'function run(fn) {\n'
        '  fn().then(() => process.exit(0)).catch(err => {\n'
        '    console.error("FAIL:", err && err.stack ? err.stack : err);\n'
        '    process.exit(1);\n'
        '  });\n'
        '}\n'
    )
    with tempfile.TemporaryDirectory(prefix="wp-4y0-77-node-", ignore_cleanup_errors=True) as td:
        p = pathlib.Path(td) / "case.js"
        p.write_text(prelude + "\n" + script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [NODE, str(p)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    tc.assertEqual(
        proc.returncode, 0,
        f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
    )
    tc.assertIn(marker, proc.stdout)


class TestComposerQueueFrontend(unittest.TestCase):
    def test_hydrate_restores_server_items_preserves_pending_drops_delivered(self) -> None:
        _run_node(
            r"""
run(async () => {
  mod.reset();
  const ls = makeLocalStorage();
  globalThis.localStorage = ls;
  const host = makeHost(ls, "wolfeden_msg_queues_v1");
  // Simulate a stale local item that was already delivered on server.
  host.setQueue("session:th-1", [
    { id: "q_old_delivered", message: "already sent", client_msg_id: "c_old" }
  ]);
  const calls = [];
  mod.init({
    host,
    fetchImpl(url, init) {
      calls.push({ url, method: (init && init.method) || "GET", body: init && init.body ? JSON.parse(init.body) : null });
      if ((init && init.method) === "POST") {
        // Leave pending POST failed so it stays in pendingRows.
        return jsonRes(503, { ok: false, error: "offline" });
      }
      return jsonRes(200, {
        ok: true,
        thread_id: "th-1",
        items: [
          srvItem("q_srv_1", "from server", {
            metadata: { local_id: "q_loc_1", client_msg_id: "cmsg_1", rawMsg: "raw server", model: "opus", effort: "high", permission_mode: "auto", attachments: [{ path: "/tmp/a.png" }] }
          }),
          srvItem("q_srv_2", "delivered item", { status: "delivered", metadata: { local_id: "q_old_delivered" } }),
          srvItem("q_srv_3", "cancelled item", { status: "cancelled", metadata: { local_id: "q_cancelled" } }),
          srvItem("q_srv_cb", "beta callback", { source: "callback" }),
          srvItem("q_srv_def", "deferred note", { status: "deferred", metadata: { local_id: "q_loc_def" } }),
        ]
      });
    }
  });
  const pendingItem = { id: "q_pending", client_msg_id: "cmsg_p", rawMsg: "still local", message: "still local", model: "sonnet" };
  host.setQueue("session:th-1", host.getQueue("session:th-1").concat([pendingItem]));
  await mod.onLocalEnqueue("session:th-1", pendingItem);
  await mod.onThreadSwitch("th-1");
  const q = host.getQueue("session:th-1");
  assert.deepStrictEqual(q.map(x => x.id), ["q_loc_1", "q_loc_def", "q_pending"], "must restore active server items + pending, drop delivered/cancelled/callback");
  assert.strictEqual(q[0].serverId, "q_srv_1");
  assert.strictEqual(q[0].client_msg_id, "cmsg_1");
  assert.strictEqual(q[0].rawMsg, "raw server");
  assert.strictEqual(q[0].model, "opus");
  assert.strictEqual(q[0].effort, "high");
  assert.strictEqual(q[0].permission_mode, "auto");
  assert.deepStrictEqual(q[0].attachments, [{ path: "/tmp/a.png" }]);
  assert.strictEqual(mod.getState().mirrors["th-1"]["q_loc_1"], "q_srv_1");
  assert.strictEqual(mod.getState().mirrors["th-1"]["q_loc_def"], "q_srv_def");
  const saved = JSON.parse(ls.getItem("wolfeden_msg_queues_v1"));
  assert.deepStrictEqual(saved["session:th-1"].map(x => x.id), ["q_loc_1", "q_loc_def", "q_pending"]);
  console.log("HYDRATE_OK");
});
""",
            "HYDRATE_OK",
            self,
        )

    def test_post_enqueue_full_metadata_and_stamps_server_id(self) -> None:
        _run_node(
            r"""
run(async () => {
  mod.reset();
  const ls = makeLocalStorage();
  globalThis.localStorage = ls;
  const host = makeHost(ls, "wolfeden_msg_queues_v1");
  let postedBody = null;
  mod.init({
    host,
    fetchImpl(url, init) {
      postedBody = JSON.parse(init.body);
      return jsonRes(200, { ok: true, item: srvItem("q_srv_99", postedBody.text, { metadata: postedBody.metadata }) });
    }
  });
  const localItem = {
    id: "q_loc_99",
    client_msg_id: "cmsg_99",
    rawMsg: "raw hi",
    message: "[Attached image: x.png]\n\nraw hi",
    model: "claude-opus",
    effort: "max",
    permission_mode: "plan",
    attachments: [{ path: "x.png" }],
    card_id: "card_1",
    cardKey: "ck_1",
    decision_meta: { choice: "a" },
    source: "composer",
    delivery_mode: "send_later",
  };
  host.setQueue("session:th-1", [localItem]);
  const res = await mod.onLocalEnqueue("session:th-1", localItem);
  assert.strictEqual(res.ok, true);
  assert.strictEqual(res.serverId, "q_srv_99");
  assert.strictEqual(localItem.serverId, "q_srv_99");
  assert.strictEqual(postedBody.delivery_mode, "send_later");
  assert.strictEqual(postedBody.metadata.local_id, "q_loc_99");
  assert.strictEqual(postedBody.metadata.client_msg_id, "cmsg_99");
  assert.strictEqual(postedBody.metadata.rawMsg, "raw hi");
  assert.strictEqual(postedBody.metadata.model, "claude-opus");
  assert.strictEqual(postedBody.metadata.effort, "max");
  assert.strictEqual(postedBody.metadata.permission_mode, "plan");
  assert.deepStrictEqual(postedBody.metadata.attachments, [{ path: "x.png" }]);
  assert.strictEqual(postedBody.metadata.card_id, "card_1");
  assert.strictEqual(postedBody.metadata.cardKey, "ck_1");
  assert.deepStrictEqual(postedBody.metadata.decision_meta, { choice: "a" });
  assert.strictEqual(mod.getState().mirrors["th-1"]["q_loc_99"], "q_srv_99");
  const saved = JSON.parse(ls.getItem("wolfeden_msg_queues_v1"));
  assert.strictEqual(saved["session:th-1"][0].serverId, "q_srv_99");
  console.log("META_STAMP_OK");
});
""",
            "META_STAMP_OK",
            self,
        )

    def test_has_pending_fifo_and_send_reply_wiring(self) -> None:
        _run_node(
            r"""
run(async () => {
  mod.reset();
  mod.init({
    fetchImpl() {
      return jsonRes(200, {
        ok: true,
        items: [srvItem("q_s_later", "later", { delivery_mode: "send_later" })]
      });
    }
  });
  await mod.onThreadSwitch("th-1");
  assert.strictEqual(mod.hasPendingFifo("th-1", []), false, "send_later-only server item must not block FIFO");
  assert.strictEqual(mod.hasPendingFifo("th-1", [{ id: "1", delivery_mode: "send_later" }]), false);
  assert.strictEqual(mod.hasPendingFifo("th-1", [{ id: "2", status: "deferred", delivery_mode: "send_now" }]), false);
  assert.strictEqual(mod.hasPendingFifo("th-1", [{ id: "3", delivery_mode: "send_now" }]), true);
  assert.strictEqual(mod.hasPendingFifo("th-1", [{ id: "4", dispatchFailed: true }]), true, "failed item must still guard FIFO order");

  // Server-only claimed send_now item also blocks FIFO.
  mod.init({
    fetchImpl() {
      return jsonRes(200, {
        ok: true,
        items: [srvItem("q_s_claimed", "in turn", { status: "claimed", delivery_mode: "send_now" })]
      });
    }
  });
  await mod.onThreadSwitch("th-1");
  assert.strictEqual(mod.hasPendingFifo("th-1", []), true, "claimed send_now item on server must block FIFO");
  console.log("FIFO_OK");
});
""",
            "FIFO_OK",
            self,
        )
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn("WolfeDenComposerQueue.hasPendingFifo", html)
        self.assertIn("if (_enq && !isCurrentTargetBusy() && !state.replyInFlight) maybeFlushMessageQueue(_qKey);", html)

    def test_non_destructive_flush_keeps_queue_intact_mid_flight_and_confirms(self) -> None:
        _run_node(
            r"""
run(async () => {
  mod.reset();
  const ls = makeLocalStorage();
  globalThis.localStorage = ls;
  const host = makeHost(ls, "wolfeden_msg_queues_v1");
  const itemA = { id: "q_a", serverId: "q_srv_a", client_msg_id: "c_a", message: "Msg A", delivery_mode: "send_now" };
  const itemB = { id: "q_b", serverId: "q_srv_b", client_msg_id: "c_b", message: "Msg B", delivery_mode: "send_now" };
  host.setQueue("session:th-1", [itemA]);
  host.saveKey("session:th-1");

  const calls = [];
  let releaseReply;
  const replyGate = new Promise(r => { releaseReply = r; });

  host.dispatchSession = async (tid, it) => {
    // Mid-flight assertion: itemA MUST still be in host queue and localStorage!
    assert.strictEqual(host.getQueue("session:th-1").length, 1, "queue must NOT be emptied before confirmation");
    assert.strictEqual(it._dispatching, true, "transient _dispatching set in memory");
    assert.strictEqual(mod.hasPendingFifo("th-1", host.getQueue("session:th-1")), true, "flushing lock guards FIFO");
    // Enqueue itemB while itemA is in flight.
    host.setQueue("session:th-1", host.getQueue("session:th-1").concat([itemB]));
    host.saveKey("session:th-1");
    const persisted = JSON.parse(ls.getItem("wolfeden_msg_queues_v1"));
    assert.deepStrictEqual(persisted["session:th-1"].map(x => x.id), ["q_a", "q_b"]);
    assert.strictEqual(persisted["session:th-1"][0]._dispatching, undefined, "_dispatching must never persist to localStorage");
    await replyGate;
    return { ok: true };
  };

  mod.init({
    host,
    fetchImpl(url, init) {
      calls.push({ url, method: (init && init.method) || "GET" });
      return jsonRes(200, { ok: true });
    }
  });

  const p = mod.flushSessionQueue("th-1");
  await sleep(10);
  assert.strictEqual(host.getQueue("session:th-1").length, 2, "both items present while in flight");
  releaseReply();
  const ok = await p;
  assert.strictEqual(ok, true);
  assert.deepStrictEqual(host.getQueue("session:th-1").map(x => x.id), ["q_b"], "only confirmed itemA removed; itemB preserved");
  assert.strictEqual(calls.filter(c => c.method === "DELETE").length, 0, "must confirm delivery, never DELETE");
  assert.strictEqual(calls.filter(c => c.method === "POST" && c.url.endsWith("/q_srv_a/confirm")).length, 1);

  // Hard failure keeps itemB in its original slot.
  host.dispatchSession = async (tid, it) => { it.dispatchFailed = true; it.lastError = "boom"; return false; };
  const ok2 = await mod.flushSessionQueue("th-1");
  assert.strictEqual(ok2, false);
  assert.deepStrictEqual(host.getQueue("session:th-1").map(x => x.id), ["q_b"]);
  assert.strictEqual(host.getQueue("session:th-1")[0].dispatchFailed, true);
  console.log("FLUSH_SAFE_OK");
});
""",
            "FLUSH_SAFE_OK",
            self,
        )

    def test_in_flight_409_leaves_item_intact_and_rehydrates(self) -> None:
        _run_node(
            r"""
run(async () => {
  mod.reset();
  const ls = makeLocalStorage();
  globalThis.localStorage = ls;
  const host = makeHost(ls, "wolfeden_msg_queues_v1");
  const item = { id: "q_1", serverId: "q_srv_1", client_msg_id: "c_1", message: "Owned by drain" };
  host.setQueue("session:th-1", [item]);
  host.saveKey("session:th-1");
  host.dispatchSession = async () => ({ ok: false, inFlight: true });
  let hydrateCalls = 0;
  mod.init({
    host,
    fetchImpl(url, init) {
      if (!init || !init.method || init.method === "GET") {
        hydrateCalls++;
        return jsonRes(200, { ok: true, items: [srvItem("q_srv_1", "Owned by drain", { status: "claimed", metadata: { local_id: "q_1" } })] });
      }
      return jsonRes(500, { ok: false, error: "unexpected " + init.method });
    }
  });
  const ok = await mod.flushSessionQueue("th-1");
  await sleep(15);
  assert.strictEqual(ok, false);
  assert.strictEqual(hydrateCalls, 1, "409 queue_item_in_flight must trigger hydrate refresh");
  const q = host.getQueue("session:th-1");
  assert.strictEqual(q.length, 1);
  assert.strictEqual(q[0].dispatchFailed, false, "must NOT mark item as failed on in_flight");
  assert.strictEqual(q[0].status, "claimed");
  console.log("IN_FLIGHT_OK");
});
""",
            "IN_FLIGHT_OK",
            self,
        )

    def test_shift_rotated_transfers_without_delete(self) -> None:
        _run_node(
            r"""
run(async () => {
  mod.reset();
  const ls = makeLocalStorage();
  globalThis.localStorage = ls;
  const host = makeHost(ls, "wolfeden_msg_queues_v1");
  host.setQueue("session:old-th", [
    { id: "q_1", serverId: "q_srv_1", client_msg_id: "c_1", message: "First" },
    { id: "q_2", serverId: "q_srv_2", client_msg_id: "c_2", message: "Second" },
  ]);
  host.setQueue("session:live-th", [
    { id: "q_3", serverId: "q_srv_3", client_msg_id: "c_3", message: "Existing live" },
  ]);
  host.dispatchSession = async () => ({ ok: false, rotatedTo: "live-th" });
  const calls = [];
  mod.init({
    host,
    fetchImpl(url, init) {
      calls.push({ url, method: (init && init.method) || "GET", body: init && init.body ? JSON.parse(init.body) : null });
      return jsonRes(200, { ok: true, transferred: 2 });
    }
  });
  const ok = await mod.flushSessionQueue("old-th");
  assert.strictEqual(ok, true);
  assert.strictEqual(calls.filter(c => c.method === "DELETE").length, 0, "must NEVER DELETE on shift_rotated");
  const xfer = calls.filter(c => c.method === "POST" && c.url.endsWith("/old-th/queue/transfer"));
  assert.strictEqual(xfer.length, 1);
  assert.deepStrictEqual(xfer[0].body, { target_thread_id: "live-th" });
  assert.strictEqual(host.getQueue("session:old-th").length, 0);
  assert.deepStrictEqual(host.getQueue("session:live-th").map(x => x.id), ["q_1", "q_2", "q_3"]);
  assert.strictEqual(host.rotations.length, 1);
  assert.strictEqual(host.rotations[0].oldTid, "old-th");
  assert.strictEqual(host.rotations[0].liveTid, "live-th");
  console.log("ROTATED_TRANSFER_OK");
});
""",
            "ROTATED_TRANSFER_OK",
            self,
        )

    def test_cross_tab_merge_save_and_storage_sync(self) -> None:
        _run_node(
            r"""
run(async () => {
  mod.reset();
  const lsKey = "wolfeden_msg_queues_v1";
  const ls = makeLocalStorage({
    [lsKey]: JSON.stringify({ "session:tabB": [{ id: "b1", message: "from tab B" }] })
  });
  globalThis.localStorage = ls;
  const listeners = {};
  globalThis.addEventListener = (t, fn) => { (listeners[t] = listeners[t] || []).push(fn); };
  globalThis.removeEventListener = (t, fn) => {
    listeners[t] = (listeners[t] || []).filter(x => x !== fn);
  };
  // Tab A saves only session:tabA -> session:tabB must survive.
  mod.mergeSaveLocalStorage(lsKey, { "session:tabA": [{ id: "a1", message: "from tab A", _dispatching: true }] }, "session:tabA");
  let stored = JSON.parse(ls.getItem(lsKey));
  assert.deepStrictEqual(Object.keys(stored).sort(), ["session:tabA", "session:tabB"]);
  assert.strictEqual(stored["session:tabA"][0]._dispatching, undefined);

  // Tab A deletes session:tabA via touchedKey -> session:tabB STILL survives.
  mod.mergeSaveLocalStorage(lsKey, {}, "session:tabA");
  stored = JSON.parse(ls.getItem(lsKey));
  assert.deepStrictEqual(Object.keys(stored), ["session:tabB"]);

  // Storage sync event delivers parsed object to listener.
  const seen = [];
  const detach = mod.installStorageSync(lsKey, (next) => seen.push(next));
  listeners.storage[0]({ key: "unrelated", newValue: "{}" });
  assert.strictEqual(seen.length, 0);
  listeners.storage[0]({ key: lsKey, newValue: JSON.stringify({ "session:tabC": [{ id: "c1" }] }) });
  assert.strictEqual(seen.length, 1);
  assert.deepStrictEqual(Object.keys(seen[0]), ["session:tabC"]);
  detach();
  assert.strictEqual(listeners.storage.length, 0);
  console.log("CROSS_TAB_OK");
});
""",
            "CROSS_TAB_OK",
            self,
        )

    def test_index_html_budget_encoding_and_monolith_freeze(self) -> None:
        for path in (JS_MODULE, INDEX_HTML, pathlib.Path(__file__)):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

        diff_proc = subprocess.run(
            ["git", "diff", "--unified=0", "--", "packages/wolfeden/index.html"],
            capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT), timeout=30,
        )
        self.assertEqual(diff_proc.returncode, 0, diff_proc.stderr)
        added = [ln[1:] for ln in diff_proc.stdout.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
        removed = [ln[1:] for ln in diff_proc.stdout.splitlines() if ln.startswith("-") and not ln.startswith("---")]
        net = len(added) - len(removed)
        self.assertLessEqual(net, 30, f"index.html net delta {net} exceeds +30 limit")

        named_fn_re = re.compile(r"\bfunction\s+[A-Za-z_$][A-Za-z0-9_$]*\s*\(")
        new_named_fns = {ln.strip() for ln in added if named_fn_re.search(ln)} - {ln.strip() for ln in removed if named_fn_re.search(ln)}
        # Allow existing function signature changes (e.g. saveMessageQueues(), dispatchQueuedSessionMessage()).
        allowed_existing = {
            "function saveMessageQueues(touchedKey) {",
        }
        unexpected = new_named_fns - allowed_existing
        self.assertEqual(unexpected, set(), f"Unexpected new inline named functions in index.html: {unexpected}")

        if FREEZE_SCRIPT.is_file():
            py_exe = sys.executable if (sys.executable and os.path.isfile(sys.executable)) else (shutil.which("python") or shutil.which("python3") or sys.executable)
            proc = subprocess.run(
                [py_exe, str(FREEZE_SCRIPT), "--strict", "--base", "origin/main"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=str(ROOT), timeout=120,
            )
            self.assertEqual(proc.returncode, 0, f"Monolith freeze failed:\n{proc.stdout}\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
