"""Hermetic tests for reply-model persistence (wp-06a.45, brg_1be87628d9).

The bug: switching an Alpha thread from ``codex-gpt`` to Antigravity Neon left
the stale ``"model"`` in ``meta.json``, because ``_update_harness_meta_atomic``
MERGES and neither spawn function ever wrote ``model``/``requested_model``/
``effort``. ``_deliver_bridge_message_to_thread`` re-routes Bridge dispatches
from ``meta["model"]``, so the thread kept dispatching back to Codex until a
message was sent.

Covers four layers, all hermetic:

1. Static contract — ``index.html`` carries only the thin ``<link>``/
   ``<script>`` tags plus the one guarded ``getState`` wiring line (Monolith
   Freeze §22); the CSS uses theme tokens only (zero hex/rgba literals); the
   JS passes ``node --check`` and is UMD-exported.
2. Backend — a full ``_spawn_agy_run_thread`` / ``_spawn_codex_run_thread``
   run (canned stream, mocked Popen) over a meta.json pre-seeded with the
   stale codex model proves the spawn now overwrites ``model``,
   ``requested_model`` and ``effort``, and that an empty effort arg preserves
   the stored value. The PATCH endpoint's own HTTP contract is already covered
   by ``tests/test_session_ops.py``; the merge semantics the fix relies on are
   pinned by ``TestHarnessMetaMerge``.
3. Behaviour — the module runs under Node against the hand-rolled fake DOM +
   fake fetch (repo convention per tests/test_composer_queue_ui.py, no jsdom):
   idle PATCH + local mirror + "Saved" pill, busy "Applies on send" cue, skip
   paths (no active thread / council / antigravity / keep-current), graceful
   500 + network-failure handling (no mirror on rejection), per-field effort
   semantics, the stale-response sequence guard and reset() teardown.
4. Monolith Freeze — ``scripts/check-monolith-freeze.py --strict`` passes on
   the live worktree diff.

Sandbox rule: ``install_test_sandbox()`` runs before any backend import.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "packages" / "wolfeden")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from tests import _isolation
except ImportError:  # pragma: no cover - only when run as a bare script
    sys.path.insert(0, str(ROOT))
    from tests import _isolation

install_test_sandbox = _isolation.install_test_sandbox
install_test_sandbox()

import server as _server  # noqa: E402

JS_MODULE = ROOT / "packages" / "wolfeden" / "js" / "reply-model-persist.js"
CSS_FILE = ROOT / "packages" / "wolfeden" / "css" / "reply-model-persist.css"
INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"
NODE = shutil.which("node")


def _python_executable() -> str:
    """Prefer sys.executable; fall back to PATH resolution (Gate0-safe)."""
    if sys.executable and os.path.isfile(sys.executable):
        return sys.executable
    for name in ("python", "python3", "py"):
        found = shutil.which(name)
        if found and os.path.isfile(found):
            return found
    return sys.executable


# --- 1. Static contract -------------------------------------------------------


class TestStaticContract(unittest.TestCase):
    def test_files_exist(self) -> None:
        self.assertTrue(JS_MODULE.is_file(), f"missing {JS_MODULE}")
        self.assertTrue(CSS_FILE.is_file(), f"missing {CSS_FILE}")

    def test_index_html_has_thin_link_and_script_tags(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        self.assertEqual(
            src.count('<link rel="stylesheet" href="/css/reply-model-persist.css">'), 1
        )
        self.assertEqual(
            src.count('<script src="/js/reply-model-persist.js"></script>'), 1
        )

    def test_index_html_wiring_is_one_guarded_hook(self) -> None:
        src = INDEX_HTML.read_text(encoding="utf-8")
        hits = [ln for ln in src.splitlines() if "WolfeDenReplyModelPersist.init" in ln]
        self.assertEqual(len(hits), 1, "expected exactly one guarded wiring hook")
        ln = hits[0]
        # House hook style: typeof guard + try/catch, and it hands the module a
        # live getter for the IIFE-scoped `state` (the module cannot read it as
        # a global).
        self.assertIn('typeof window !== "undefined"', ln)
        self.assertIn("getState", ln)
        self.assertIn("try {", ln)
        self.assertIn("catch (_) {}", ln)
        # The host's pre-existing composer-summary listeners stay untouched.
        self.assertIn(
            'el.replyModel.addEventListener("change", updateComposerOptsSummary)', src
        )
        self.assertIn(
            'el.replyEffort.addEventListener("change", updateComposerOptsSummary)', src
        )

    def test_css_uses_theme_tokens_only(self) -> None:
        css = CSS_FILE.read_text(encoding="utf-8")
        hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
        self.assertIsNone(hex_re.search(css), "CSS must not contain hex color literals")
        self.assertNotIn("rgba(", css, "CSS must not contain rgba() literals")
        self.assertNotIn("hsl(", css, "CSS must not contain hsl() literals")
        for token in ("--border", "--surface-2", "--muted", "--ok", "--danger"):
            self.assertIn(f"var({token})", css, f"CSS never uses token {token}")
        for cls in (".rmp-pill", ".is-visible", ".is-saved", ".is-cue", ".is-error"):
            self.assertIn(cls, css, f"CSS is missing the {cls} class")
        self.assertIn("pointer-events: none", css)
        self.assertIn("@media (max-width: 480px)", css)

    def test_js_passes_node_check(self) -> None:
        if not NODE:
            self.skipTest("node not available on PATH")
        proc = subprocess.run(
            [NODE, "--check", str(JS_MODULE)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, "node --check failed:\n" + proc.stderr)

    def test_js_is_umd_exported_and_safe(self) -> None:
        js = JS_MODULE.read_text(encoding="utf-8")
        self.assertIn("module.exports = api", js)
        self.assertIn("root.WolfeDenReplyModelPersist = api", js)
        # The session id is URL-encoded into the PATCH path (never raw).
        self.assertIn("encodeURIComponent(activeId)", js)
        # Every public path is wrapped: persistence must never throw.
        self.assertIn("catch (_)", js)


# --- 2a. Backend: the merge semantics the fix relies on ------------------------


class TestHarnessMetaMerge(unittest.TestCase):
    def test_omitted_keys_survive_the_merge(self) -> None:
        """_update_harness_meta_atomic MERGES — why a spawn that omits "model"
        leaves the stale value the bridge router re-dispatches from."""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            meta_path = pathlib.Path(tmp) / "merge-probe.meta.json"
            meta_path.write_text(
                json.dumps({"model": "codex-gpt", "effort": "high"}),
                encoding="utf-8", newline="\n",
            )
            _server._update_harness_meta_atomic(
                meta_path, {"status": "running"}, run_id="merge-probe"
            )
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["status"], "running")
            self.assertEqual(meta["model"], "codex-gpt")  # omitted key survives
            self.assertEqual(meta["effort"], "high")


# --- 2b. Backend: spawn-time persistence (agy + codex) --------------------------

CONV_ID = "11111111-2222-3333-4444-555555555555"
CODEX_THREAD_ID = "22222222-3333-4444-5555-666666666666"

# What a previous codex turn left behind in meta.json (the brg_1be87628d9 seed).
STALE_SEED = {
    "model": "codex-gpt",
    "requested_model": "codex-gpt",
    "effort": "high",
    "status": "done",
    "transport": "codex_cli",
    "actual_model": "gpt-5.1-codex",
    "resolved_model": "gpt-5.1-codex",
}


def _agy_init_ev():
    return {"event": "init", "conversation_id": CONV_ID,
            "init": {"model": "gemini-test-model"}}


def _agy_agent_done(text="hi"):
    return {"event": "step_update", "conversation_id": CONV_ID,
            "step_update": {"step_index": 0, "step_type": "agent_response",
                            "state": "DONE", "text_delta": text}}


def _agy_result():
    return {"event": "result", "conversation_id": CONV_ID,
            "result": {"status": "SUCCESS", "response": "hi",
                       "num_turns": 1, "duration_seconds": 0.1}}


def _codex_env(obj):
    """Wrap one event in the real Codex CLI's ``{"id": ..., "msg": {...}}``
    envelope (same shape tests/test_codex_cli_transport.py feeds the pump)."""
    return json.dumps({"id": "evt_%s" % uuid.uuid4().hex[:8], "msg": obj},
                      ensure_ascii=False)


def _codex_stream_lines():
    return [
        _codex_env({"type": "thread.started", "thread_id": CODEX_THREAD_ID}),
        _codex_env({"type": "item.completed",
                    "item": {"id": "item_1", "type": "agent_message",
                             "text": "done"}}),
        _codex_env({"type": "turn.completed",
                    "usage": {"input_tokens": 5, "output_tokens": 3}}),
    ]


class _FakeStdin(io.StringIO):
    """StringIO that survives close() so the stdin feed thread never errors."""

    def close(self):
        pass


class _FakeProc:
    """Finite pipes, instant exit — all the reaper and the stream pump need."""

    def __init__(self, pid, stdout_text):
        self.pid = pid
        self.stdout = io.StringIO(stdout_text or "")
        self.stderr = io.StringIO("")
        self.stdin = _FakeStdin()
        self.killed = False

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0

    def terminate(self):
        self.killed = True

    def kill(self):
        self.killed = True


def _seed_meta(runs_dir, run_id, seed):
    (runs_dir / ("%s.meta.json" % run_id)).write_text(
        json.dumps(seed, indent=2), encoding="utf-8", newline="\n"
    )


def _read_meta(runs_dir, run_id):
    try:
        return json.loads(
            (runs_dir / ("%s.meta.json" % run_id)).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None


def _wait_terminal(runs_dir, run_id, timeout=10.0):
    """Poll meta until a terminal status AND the pump thread dropped its
    _ACTIVE_PROVIDER_RUNS entry (same recipe as test_agy_thinking_blocks)."""
    cid = "harness:%s" % run_id
    deadline = time.time() + timeout
    while time.time() < deadline:
        meta = _read_meta(runs_dir, run_id)
        if meta:
            status = meta.get("status")
            if status in ("done", "failed") and cid not in _server._ACTIVE_PROVIDER_RUNS:
                return meta
        time.sleep(0.02)
    raise AssertionError("run %s never reached a terminal status" % run_id)


def _spawn_agy_and_read_meta(run_id, model, effort, seed, stream_events):
    """One full _spawn_agy_run_thread over a stale meta.json; return final meta."""
    stdout_text = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in stream_events)
    spawns = []

    def _fake_popen(cmd_args, **kwargs):
        proc = _FakeProc(4000 + len(spawns), stdout_text)
        spawns.append(proc)
        return proc

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        runs_dir = pathlib.Path(tmp) / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        _seed_meta(runs_dir, run_id, seed)
        with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
             mock.patch.object(_server._providers, "_find_agy_bin", return_value="agy"), \
             mock.patch.object(_server._permissions, "get_effective_additional_dirs", return_value=[]), \
             mock.patch.object(_server.subprocess, "Popen", side_effect=_fake_popen), \
             mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None), \
             mock.patch.object(_server, "_maybe_notify_parent_on_child_done", return_value=None), \
             mock.patch.object(_server, "_drain_parent_callback_queue", return_value=None):
            _server._spawn_agy_run_thread(
                run_id=run_id,
                model=model,
                cwd=tmp,
                prompt_text="do the thing",
                effort=effort,
            )
            return _wait_terminal(runs_dir, run_id)


def _spawn_codex_and_read_meta(run_id, model, effort, seed):
    """One full _spawn_codex_run_thread over a stale meta.json; return final meta."""
    stdout_text = "".join(ln + "\n" for ln in _codex_stream_lines())
    spawns = []

    def _fake_popen(cmd_args, **kwargs):
        proc = _FakeProc(5000 + len(spawns), stdout_text)
        spawns.append(proc)
        return proc

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        runs_dir = pathlib.Path(tmp) / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        _seed_meta(runs_dir, run_id, seed)
        with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
             mock.patch.object(_server._providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_server._providers, "resolve_codex_model", side_effect=lambda m: m), \
             mock.patch.object(_server._providers, "resolve_codex_effort", side_effect=lambda e: e), \
             mock.patch.object(_server._providers, "provider_for_model", return_value="codex"), \
             mock.patch.object(_server._providers, "is_pup_sandbox_role", return_value=False), \
             mock.patch.object(_server, "_thread_env", return_value={}), \
             mock.patch.object(_server._permissions, "get_effective_additional_dirs", return_value=[]), \
             mock.patch.object(_server.subprocess, "Popen", side_effect=_fake_popen), \
             mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None), \
             mock.patch.object(_server, "_maybe_notify_parent_on_child_done", return_value=None), \
             mock.patch.object(_server, "_drain_parent_callback_queue", return_value=None):
            _server._spawn_codex_run_thread(
                run_id=run_id,
                model=model,
                cwd=tmp,
                prompt_text="do the thing",
                effort=effort,
            )
            return _wait_terminal(runs_dir, run_id)


class TestAgySpawnMetaPersist(unittest.TestCase):
    def test_transport_switch_overwrites_stale_model_and_effort(self) -> None:
        meta = _spawn_agy_and_read_meta(
            "rmp-agy-switch", "antigravity-pro", "medium", dict(STALE_SEED),
            [_agy_init_ev(), _agy_agent_done(), _agy_result()],
        )
        # The brg_1be87628d9 endpoint: the bridge router's key no longer says
        # codex after an agy turn.
        self.assertNotEqual(meta.get("model"), "codex-gpt")
        self.assertEqual(meta.get("model"), "antigravity-pro")
        self.assertEqual(meta.get("requested_model"), "antigravity-pro")
        self.assertEqual(meta.get("effort"), "medium")
        # The rest of the init seed is intact.
        self.assertEqual(meta.get("transport"), "agy_cli")
        self.assertTrue(meta.get("actual_model"))
        self.assertEqual(meta.get("status"), "done")

    def test_empty_effort_arg_preserves_the_stored_value(self) -> None:
        meta = _spawn_agy_and_read_meta(
            "rmp-agy-effort", "antigravity-pro", "", dict(STALE_SEED),
            [_agy_init_ev(), _agy_agent_done(), _agy_result()],
        )
        self.assertEqual(meta.get("model"), "antigravity-pro")
        self.assertEqual(meta.get("requested_model"), "antigravity-pro")
        self.assertEqual(
            meta.get("effort"), "high",
            "an empty effort arg must not clobber the stored value",
        )


class TestCodexSpawnMetaPersist(unittest.TestCase):
    def test_switch_back_overwrites_stale_agy_model(self) -> None:
        seed = dict(STALE_SEED)
        seed["model"] = "antigravity-pro"
        seed["requested_model"] = "antigravity-pro"
        seed["transport"] = "agy_cli"
        meta = _spawn_codex_and_read_meta("rmp-codex-switch", "gpt-5.1-codex", "medium", seed)
        self.assertEqual(meta.get("model"), "gpt-5.1-codex")
        self.assertEqual(meta.get("requested_model"), "gpt-5.1-codex")
        self.assertEqual(meta.get("effort"), "medium")
        self.assertEqual(meta.get("transport"), "codex_cli")
        self.assertEqual(meta.get("actual_model"), "gpt-5.1-codex")
        # thread.started was actually processed (the stream ran to completion).
        self.assertEqual(meta.get("session_id"), CODEX_THREAD_ID)
        self.assertEqual(meta.get("codex_thread_id"), CODEX_THREAD_ID)

    def test_empty_effort_arg_preserves_the_stored_value(self) -> None:
        meta = _spawn_codex_and_read_meta("rmp-codex-effort", "gpt-5.1-codex", "", dict(STALE_SEED))
        self.assertEqual(meta.get("model"), "gpt-5.1-codex")
        self.assertEqual(meta.get("effort"), "high")


# --- 3. Behaviour under Node (fake DOM + fake fetch) ---------------------------

_NODE_PRELUDE = r""""use strict";
/* Fake-DOM + fake-fetch harness for packages/wolfeden/js/reply-model-persist.js.
 * Repo convention (tests/test_composer_queue_ui.py, tests/test_action_card_queue.py):
 * hand-rolled shims, no jsdom. The module is required once with no global
 * document, so its browser auto-init stays dormant; scenarios call
 * init({doc, fetchImpl, getState}) explicitly. */
const assert = require("assert");
const MOD_PATH = __MOD_PATH__;
const mod = require(MOD_PATH);

function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }

let callLog = [];

function makeEl(tag) {
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    id: "",
    className: "",
    textContent: "",
    value: "",
    children: [],
    parentNode: null,
    attributes: {},
    listeners: {},
    _removed: false
  };
  Object.defineProperty(el, "nextSibling", {
    configurable: true,
    get: function () {
      if (!el.parentNode) return null;
      const i = el.parentNode.children.indexOf(el);
      return (i >= 0 && i + 1 < el.parentNode.children.length) ? el.parentNode.children[i + 1] : null;
    }
  });
  el.getAttribute = function (n) {
    return Object.prototype.hasOwnProperty.call(el.attributes, n) ? el.attributes[n] : null;
  };
  el.setAttribute = function (n, v) {
    el.attributes[n] = String(v);
    if (n === "id") el.id = String(v);
  };
  el.appendChild = function (c) {
    c.parentNode = el;
    el.children.push(c);
    return c;
  };
  el.insertBefore = function (c, ref) {
    c.parentNode = el;
    if (ref == null) { el.children.push(c); return c; }
    const i = el.children.indexOf(ref);
    if (i >= 0) el.children.splice(i, 0, c);
    else el.children.push(c);
    return c;
  };
  el.remove = function () {
    el._removed = true;
    if (el.parentNode) {
      const i = el.parentNode.children.indexOf(el);
      if (i >= 0) el.parentNode.children.splice(i, 1);
      el.parentNode = null;
    }
  };
  el.addEventListener = function (t, f) {
    (el.listeners[t] = el.listeners[t] || []).push(f);
  };
  el.removeEventListener = function (t, f) {
    const arr = el.listeners[t] || [];
    const i = arr.indexOf(f);
    if (i >= 0) arr.splice(i, 1);
  };
  el.dispatch = function (t) {
    (el.listeners[t] || []).slice().forEach(function (f) { f({ type: t, target: el }); });
  };
  el.closest = function (sel) {
    let cur = el;
    while (cur) {
      if (String(sel).charAt(0) === ".") {
        if (String(cur.className || "").split(/\s+/).indexOf(String(sel).slice(1)) !== -1) return cur;
      } else if (cur.tagName === String(sel).toUpperCase()) {
        return cur;
      }
      cur = cur.parentNode;
    }
    return null;
  };
  return el;
}

/* The composer corner the module decorates:
 * body > .composer-bar-left > label > select#replyModel, label > select#replyEffort
 * plus #composerControls (fallback anchor). */
function makeWorld() {
  const registry = {};
  const doc = {
    createElement: function (t) { return makeEl(t); },
    getElementById: function (id) { return registry[id] || null; },
    body: makeEl("body"),
    addEventListener: function () {}
  };
  const barLeft = makeEl("div");
  barLeft.className = "composer-bar-left";
  const modelLabel = makeEl("label");
  const modelSel = makeEl("select");
  modelSel.id = "replyModel";
  modelLabel.appendChild(modelSel);
  barLeft.appendChild(modelLabel);
  const effortLabel = makeEl("label");
  const effortSel = makeEl("select");
  effortSel.id = "replyEffort";
  effortLabel.appendChild(effortSel);
  barLeft.appendChild(effortLabel);
  registry["replyModel"] = modelSel;
  registry["replyEffort"] = effortSel;
  const controls = makeEl("div");
  controls.id = "composerControls";
  registry["composerControls"] = controls;
  doc.body.appendChild(barLeft);
  doc.body.appendChild(controls);
  return { doc: doc, registry: registry, barLeft: barLeft, controls: controls,
           modelSel: modelSel, effortSel: effortSel };
}

function findPill(root) {
  let found = null;
  (function walk(n) {
    if (found) return;
    n.children.forEach(function (c) {
      if (found) return;
      if (String(c.className || "").split(/\s+/).indexOf(mod.PILL_CLASS) !== -1) { found = c; return; }
      walk(c);
    });
  })(root);
  return found;
}

function makeState(over) {
  return Object.assign({
    activeId: "claude:thr-1",
    activeMeta: { id: "claude:thr-1", status: "idle", source: "claude",
                  model: "claude-sonnet", effort: "medium" },
    sessions: [
      { id: "claude:thr-1", status: "idle", source: "claude",
        model: "claude-sonnet", effort: "medium" },
      { id: "codex:thr-2", status: "idle", source: "codex",
        model: "codex-gpt", effort: "high" }
    ],
    replyInFlight: false,
    activeCouncilId: null
  }, over || {});
}

function makeFetch(handler) {
  return function (url, init) {
    const rec = {
      url: String(url),
      method: (init && init.method) || "GET",
      headers: (init && init.headers) || {},
      body: null
    };
    if (init && init.body != null) {
      try { rec.body = JSON.parse(init.body); } catch (_) { rec.body = init.body; }
    }
    callLog.push(rec);
    const res = handler(rec, callLog.length);
    return Promise.resolve(res).then(function (r) {
      return {
        ok: r.status >= 200 && r.status < 300,
        status: r.status,
        json: function () { return Promise.resolve(r.body); }
      };
    });
  };
}

function jsonRes(status, body) { return { status: status, body: body }; }

function runScenario(fn) {
  fn().then(function () {
    process.exit(0);
  }).catch(function (err) {
    console.error("SCENARIO FAIL:", err && err.stack ? err.stack : err);
    process.exit(1);
  });
}
"""


class TestNodeBehaviour(unittest.TestCase):
    """Drives the module under Node with the fake DOM/fetch harness above."""

    def _bundle(self) -> str:
        return _NODE_PRELUDE.replace("__MOD_PATH__", json.dumps(JS_MODULE.as_posix()))

    def _run_js(self, script: str, marker: str, name: str) -> None:
        if not NODE:
            self.skipTest("node not available on PATH")
        with tempfile.TemporaryDirectory(
            prefix="reply-model-persist-node-", ignore_cleanup_errors=True
        ) as tmpdir:
            p = pathlib.Path(tmpdir) / name
            p.write_text(self._bundle() + "\n" + script, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [NODE, str(p)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=60,
            )
        self.assertEqual(
            proc.returncode, 0,
            f"Node test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        self.assertIn(marker, proc.stdout)

    # -- scenarios ------------------------------------------------------------

    def test_api_surface_and_dormant_boot(self) -> None:
        self._run_js(_JS_API, "RMP_API_OK", "t_api.js")

    def test_idle_model_change_patches_and_mirrors(self) -> None:
        self._run_js(_JS_IDLE_MODEL, "RMP_IDLE_MODEL_OK", "t_idle_model.js")

    def test_busy_thread_shows_applies_on_send_cue(self) -> None:
        self._run_js(_JS_BUSY, "RMP_BUSY_OK", "t_busy.js")

    def test_skip_paths_never_patch(self) -> None:
        self._run_js(_JS_SKIPS, "RMP_SKIPS_OK", "t_skips.js")

    def test_server_and_network_errors_are_graceful(self) -> None:
        self._run_js(_JS_ERRORS, "RMP_ERRORS_OK", "t_errors.js")

    def test_effort_field_semantics(self) -> None:
        self._run_js(_JS_EFFORT, "RMP_EFFORT_OK", "t_effort.js")

    def test_stale_patch_response_is_dropped(self) -> None:
        self._run_js(_JS_STALE, "RMP_STALE_OK", "t_stale.js")

    def test_reset_detaches_listeners_and_clears_state(self) -> None:
        self._run_js(_JS_RESET, "RMP_RESET_OK", "t_reset.js")


_JS_API = r"""
runScenario(async function () {
  // Required with no global document: the browser auto-init must stay dormant.
  assert.strictEqual(mod.isReady(), false, "auto-init must stay dormant without a document");
  assert.strictEqual(typeof mod.init, "function");
  assert.strictEqual(typeof mod.reset, "function");
  assert.strictEqual(typeof mod.onComposerOptsChange, "function");
  assert.strictEqual(typeof mod.showCue, "function");
  assert.strictEqual(typeof mod.hideCue, "function");
  assert.strictEqual(typeof mod.getState, "function");
  assert.strictEqual(mod.PILL_ID, "replyModelPersistPill");
  assert.strictEqual(mod.PILL_CLASS, "rmp-pill");
  assert.deepStrictEqual(mod.BUSY_STATUSES, ["running", "queued", "starting"]);
  mod.reset();  // teardown with nothing booted must not throw
  assert.strictEqual(mod.isReady(), false);
  console.log("RMP_API_OK");
});
"""

_JS_IDLE_MODEL = r"""
runScenario(async function () {
  const w = makeWorld();
  const st = makeState();
  w.modelSel.value = "antigravity-pro";
  w.effortSel.value = "medium";
  mod.init({
    doc: w.doc,
    timeoutMs: 5000,
    getState: function () { return st; },
    fetchImpl: makeFetch(function () { return jsonRes(200, { ok: true }); })
  });
  assert.strictEqual(mod.isReady(), true);
  assert.deepStrictEqual(mod.getState().attachedIds, ["replyModel", "replyEffort"]);
  // Fire through the module's own change listener on the real select element.
  w.modelSel.dispatch("change");
  await sleep(30);
  assert.strictEqual(callLog.length, 1, "exactly one PATCH expected");
  const rec = callLog[0];
  assert.strictEqual(rec.method, "PATCH");
  assert.strictEqual(rec.url, "/api/sessions/" + encodeURIComponent("claude:thr-1"));
  // Only the changed field is sent: the effort select did not change.
  assert.deepStrictEqual(rec.body, { model: "antigravity-pro" });
  assert.strictEqual(rec.headers["Content-Type"], "application/json");
  // Local mirror: sessions entry + activeMeta, untouched fields keep values.
  assert.strictEqual(st.sessions[0].model, "antigravity-pro");
  assert.strictEqual(st.activeMeta.model, "antigravity-pro");
  assert.strictEqual(st.sessions[0].effort, "medium");
  // The other session is not touched.
  assert.strictEqual(st.sessions[1].model, "codex-gpt");
  // "Saved" pill, anchored inside .composer-bar-left beside the controls.
  const pill = findPill(w.barLeft);
  assert.ok(pill, "pill must be anchored inside .composer-bar-left");
  assert.strictEqual(pill.textContent, "Saved");
  assert.ok(String(pill.className).indexOf("is-visible") !== -1);
  assert.ok(String(pill.className).indexOf("is-saved") !== -1);
  const pillState = mod.getState().pill;
  assert.strictEqual(pillState.text, "Saved");
  assert.strictEqual(pillState.kind, "saved");
  assert.strictEqual(pillState.visible, true);
  mod.reset();
  console.log("RMP_IDLE_MODEL_OK");
});
"""

_JS_BUSY = r"""
runScenario(async function () {
  const w = makeWorld();
  let st = makeState({
    activeMeta: { id: "claude:thr-1", status: "running", source: "claude",
                  model: "claude-sonnet", effort: "medium" },
    sessions: [{ id: "claude:thr-1", status: "running", source: "claude",
                 model: "claude-sonnet", effort: "medium" }]
  });
  mod.init({
    doc: w.doc, timeoutMs: 5000, getState: function () { return st; },
    fetchImpl: makeFetch(function () { return jsonRes(200, { ok: true }); })
  });
  // Status running: no PATCH, subtle cue instead.
  w.modelSel.value = "antigravity-pro";
  w.modelSel.dispatch("change");
  await sleep(20);
  assert.strictEqual(callLog.length, 0, "a busy thread must not be PATCHed");
  assert.strictEqual(st.sessions[0].model, "claude-sonnet", "no mirror while busy");
  const pill = findPill(w.barLeft);
  assert.ok(pill);
  assert.strictEqual(pill.textContent, "Applies on send");
  assert.ok(String(pill.className).indexOf("is-cue") !== -1);
  mod.reset();
  callLog.length = 0;
  // Idle status but a reply in flight still counts as busy.
  st = makeState({ replyInFlight: true });
  w.modelSel.value = "gpt-5.1";
  w.modelSel.dispatch("change");
  await sleep(20);
  assert.strictEqual(callLog.length, 0, "replyInFlight counts as busy");
  assert.strictEqual(st.sessions[0].model, "claude-sonnet");
  mod.reset();
  console.log("RMP_BUSY_OK");
});
"""

_JS_SKIPS = r"""
runScenario(async function () {
  const w = makeWorld();
  const fetchImpl = makeFetch(function () { return jsonRes(200, { ok: true }); });
  // No active thread.
  let st = makeState({ activeId: null, activeMeta: null, sessions: [] });
  mod.init({ doc: w.doc, timeoutMs: 5000, getState: function () { return st; }, fetchImpl: fetchImpl });
  w.modelSel.value = "antigravity-pro";
  let r = await mod.onComposerOptsChange("replyModel");
  assert.strictEqual(r.ok, false);
  assert.strictEqual(r.reason, "no_active_thread");
  // Council view is not a thread.
  st = makeState({ activeCouncilId: "council-1" });
  r = await mod.onComposerOptsChange("replyModel");
  assert.strictEqual(r.reason, "no_active_thread");
  // Antigravity IDE transcripts are read-only (the server 409s): skipped.
  st = makeState({
    activeId: "antigravity:conv-9",
    activeMeta: { id: "antigravity:conv-9", status: "idle", source: "antigravity",
                  model: "gemini-3-pro", effort: "" },
    sessions: [{ id: "antigravity:conv-9", status: "idle", source: "antigravity",
                 model: "gemini-3-pro", effort: "" }]
  });
  r = await mod.onComposerOptsChange("replyModel");
  assert.strictEqual(r.reason, "read_only_source");
  // Source derived from the id prefix when the meta carries none.
  st = makeState({ activeId: "antigravity:conv-9",
                   activeMeta: { id: "antigravity:conv-9", status: "idle" }, sessions: [] });
  r = await mod.onComposerOptsChange("replyModel");
  assert.strictEqual(r.reason, "read_only_source");
  // "Keep current" (empty model select) is never persisted.
  st = makeState();
  w.modelSel.value = "";
  r = await mod.onComposerOptsChange("replyModel");
  assert.strictEqual(r.reason, "nothing_to_persist");
  assert.strictEqual(callLog.length, 0, "skip paths must not PATCH");
  mod.reset();
  console.log("RMP_SKIPS_OK");
});
"""

_JS_ERRORS = r"""
runScenario(async function () {
  const w = makeWorld();
  // Server 500: no mirror, error cue, the patch is recorded for diagnostics.
  let st = makeState();
  mod.init({
    doc: w.doc, timeoutMs: 5000, getState: function () { return st; },
    fetchImpl: makeFetch(function () { return jsonRes(500, { error: "boom" }); })
  });
  w.modelSel.value = "antigravity-pro";
  await mod.onComposerOptsChange("replyModel");
  await sleep(10);
  assert.strictEqual(callLog.length, 1);
  assert.strictEqual(st.sessions[0].model, "claude-sonnet", "a rejected PATCH must not mirror");
  assert.strictEqual(st.activeMeta.model, "claude-sonnet");
  const pill = findPill(w.barLeft);
  assert.ok(pill);
  assert.strictEqual(pill.textContent, "Not saved");
  assert.ok(String(pill.className).indexOf("is-error") !== -1);
  const lp = mod.getState().lastPatch;
  assert.strictEqual(lp.ok, false);
  assert.strictEqual(lp.status, 500);
  mod.reset();
  // Network throw: same graceful failure, and never an unhandled rejection.
  callLog.length = 0;
  st = makeState();
  mod.init({
    doc: w.doc, timeoutMs: 5000, getState: function () { return st; },
    fetchImpl: function () { return Promise.reject(new Error("net down")); }
  });
  w.modelSel.value = "gpt-5.1";
  await mod.onComposerOptsChange("replyModel");
  await sleep(10);
  assert.strictEqual(st.sessions[0].model, "claude-sonnet");
  const lp2 = mod.getState().lastPatch;
  assert.strictEqual(lp2.ok, false);
  assert.strictEqual(lp2.error, "net down");
  const pill2 = findPill(w.barLeft);
  assert.strictEqual(pill2.textContent, "Not saved");
  mod.reset();
  console.log("RMP_ERRORS_OK");
});
"""

_JS_EFFORT = r"""
runScenario(async function () {
  const w = makeWorld();
  const st = makeState();
  mod.init({
    doc: w.doc, timeoutMs: 5000, getState: function () { return st; },
    fetchImpl: makeFetch(function () { return jsonRes(200, { ok: true }); })
  });
  // "" effort is the legal "Default": sent as an empty string to clear it.
  w.effortSel.value = "";
  await mod.onComposerOptsChange("replyEffort");
  await sleep(10);
  assert.strictEqual(callLog.length, 1);
  assert.strictEqual(callLog[0].url, "/api/sessions/" + encodeURIComponent("claude:thr-1"));
  assert.deepStrictEqual(callLog[0].body, { effort: "" });
  assert.strictEqual(st.sessions[0].effort, "");
  assert.strictEqual(st.activeMeta.effort, "");
  // A model select value present but unchanged is NOT sent on an effort change.
  w.effortSel.value = "high";
  w.modelSel.value = "gpt-5.1-codex";
  await mod.onComposerOptsChange("replyEffort");
  await sleep(10);
  assert.strictEqual(callLog.length, 2);
  assert.deepStrictEqual(callLog[1].body, { effort: "high" });
  assert.strictEqual(st.sessions[0].effort, "high");
  assert.strictEqual(st.sessions[0].model, "claude-sonnet", "model untouched by an effort change");
  mod.reset();
  console.log("RMP_EFFORT_OK");
});
"""

_JS_STALE = r"""
runScenario(async function () {
  const w = makeWorld();
  const st = makeState();
  let n = 0;
  mod.init({
    doc: w.doc, timeoutMs: 5000, getState: function () { return st; },
    fetchImpl: makeFetch(function (rec, i) {
      n++;
      if (n === 1) {
        // First PATCH is slow: the user changes the select again before it lands.
        return new Promise(function (resolve) {
          setTimeout(function () { resolve(jsonRes(200, { ok: true })); }, 80);
        });
      }
      return jsonRes(200, { ok: true });
    })
  });
  w.modelSel.value = "model-B";
  w.modelSel.dispatch("change");   // patch seq 1 (slow)
  w.modelSel.value = "model-C";
  w.modelSel.dispatch("change");   // patch seq 2 (fast)
  await sleep(250);
  assert.strictEqual(callLog.length, 2);
  assert.deepStrictEqual(callLog[0].body, { model: "model-B" });
  assert.deepStrictEqual(callLog[1].body, { model: "model-C" });
  // The stale reply must not overwrite the newer mirror or re-cue the pill.
  assert.strictEqual(st.sessions[0].model, "model-C");
  assert.strictEqual(st.activeMeta.model, "model-C");
  const pill = findPill(w.barLeft);
  assert.strictEqual(pill.textContent, "Saved");
  mod.reset();
  console.log("RMP_STALE_OK");
});
"""

_JS_RESET = r"""
runScenario(async function () {
  const w = makeWorld();
  const st = makeState();
  mod.init({
    doc: w.doc, timeoutMs: 5000, getState: function () { return st; },
    fetchImpl: makeFetch(function () { return jsonRes(200, { ok: true }); })
  });
  assert.strictEqual(mod.isReady(), true);
  w.modelSel.value = "antigravity-pro";
  await mod.onComposerOptsChange("replyModel");
  await sleep(10);
  assert.strictEqual(callLog.length, 1);
  mod.reset();
  assert.strictEqual(mod.isReady(), false);
  assert.deepStrictEqual(mod.getState().attachedIds, []);
  assert.strictEqual(mod.getState().lastPatch, null);
  assert.strictEqual(mod.getState().pill.visible, false);
  // Detached: firing change after reset must not PATCH.
  callLog.length = 0;
  w.modelSel.value = "gpt-5.1";
  w.modelSel.dispatch("change");
  await sleep(20);
  assert.strictEqual(callLog.length, 0, "reset must detach the change listeners");
  console.log("RMP_RESET_OK");
});
"""


# --- 4. Monolith Freeze gate ----------------------------------------------------


class TestMonolithFreezeLiveDiff(unittest.TestCase):
    def test_freeze_strict_passes_on_working_diff(self) -> None:
        """Run scripts/check-monolith-freeze.py --strict over the live worktree diff.

        Same harness as tests/test_composer_queue_ui.py: on a clean checkout the
        diff is empty and this passes trivially; with wp-06a.45 changes present
        it proves the thin-tag budget holds (index.html +4 lines, no inline
        growth, server.py within +120).
        """
        if not FREEZE_SCRIPT.is_file():
            self.skipTest("check-monolith-freeze.py not present")
        proc = subprocess.run(
            [_python_executable(), str(FREEZE_SCRIPT), "--strict"],
            capture_output=True,
            cwd=str(ROOT),
            timeout=180,
        )
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        self.assertEqual(
            proc.returncode, 0,
            f"Monolith Freeze --strict failed on the working diff:\n--- stdout ---\n{out}\n--- stderr ---\n{err}",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)