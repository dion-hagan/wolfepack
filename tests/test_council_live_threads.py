"""Hermetic unit and HTTP API tests for P0 Council & Mention Live-Thread Integration.

Covers every P0 safeguard and routing requirement:
- 409 busy responses on /reply (warm busy, agy_cli busy, cold claude active PID) never trigger mentions
- Agent-to-agent /reply skips mention consults by default; opt-in allow_mention_consult=True works
- Single self-mentions and mentions of the target thread's own Alpha are always skipped
- Live-thread routing resolves Den Lead, project lead_thread_id, and live Alpha sessions
  and delivers via warm /reply + notify_when_idle (or queues if busy) without spawning ghost clones
- Ephemeral fallback only runs when no live bound thread exists, and _invoke_alpha_turn defaults
  to strictly read-only (permission_mode='plan', read-only tools) and bounded timeout
- Explicit Councils post a concise completion summary back to their originating thread
- Council-internal agy conversations (including clipped >100-char labels & child subagents)
  are filtered out of antigravity_store and /api/sessions
- Council UI in index.html exposes Stop buttons wired to POST /api/councils/<id>/stop,
  and the endpoint stops running councils cleanly
"""

import base64
import http.client
import json
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT / "packages" / "wolfeden") not in sys.path:
    sys.path.insert(0, str(ROOT / "packages" / "wolfeden"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402
import session_ops as _session_ops  # noqa: E402


class _CouncilLiveHarnessMixin:
    """Isolated temp WolfeDen HTTP server with stubbed launches and sessions."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.den_lead_path = self.tmp / "den-lead.json"
        self.bridge_log_path = self.tmp / "bridge-log.jsonl"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.config_path = self.tmp / "wolfeden.json"
        self.alphas_path = self.tmp / "wolfeden-alphas.json"
        self.councils_path = self.tmp / "wolfeden-councils.json"
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.brain_dir = self.tmp / "agy-brain"
        self.brain_dir.mkdir(parents=True, exist_ok=True)
        self.repo_a = self.tmp / "repo-a"
        self.repo_b = self.tmp / "repo-b"
        self.repo_a.mkdir(parents=True, exist_ok=True)
        self.repo_b.mkdir(parents=True, exist_ok=True)

        self.config_path.write_text(
            json.dumps({
                "default_cwd": str(self.repo_a),
                "warm_sessions_enabled": True,
                "auto_compact_enabled": False,
                "auto_rotate_enabled": False,
                "archived_ids": [],
                "pinned_ids": [],
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        self.alphas_path.write_text(
            json.dumps({
                "alphas": [
                    {"handle": "sara", "name": "Sara", "model": "claude-opus", "pack_id": "claude", "traits": ["strategic", "decisive"]},
                    {"handle": "torin", "name": "Torin", "model": "antigravity-pro", "pack_id": "neon", "traits": ["fast", "cross-system"]},
                    {"handle": "wolfe", "name": "Wolfe", "model": "claude-opus", "pack_id": "claude", "traits": ["careful", "security-first"]},
                    {"handle": "codex", "name": "Codex", "model": "codex-gpt", "pack_id": "codex", "traits": ["pragmatic", "concise"]},
                ]
            }, indent=2) + "\n",
            encoding="utf-8",
        )

        self._saved = {
            "PROJECTS_PATH": _projects.PROJECTS_PATH,
            "PROJECTS_DIR": _projects.PROJECTS_DIR,
            "DEN_LEAD_PATH": _projects.DEN_LEAD_PATH,
            "BRIDGE_LOG_PATH": _bridge.BRIDGE_LOG_PATH,
            "RUNTIME_TOKENS_PATH": _server.RUNTIME_TOKENS_PATH,
            "WOLFEDEN_CONFIG_PATH": _server.WOLFEDEN_CONFIG_PATH,
            "ALPHAS_PATH": _council.ALPHAS_PATH,
            "COUNCILS_PATH": _council.COUNCILS_PATH,
            "RUNS_DIR": _server.RUNS_DIR,
            "DEMO_MODE": _server.DEMO_MODE,
        }
        _projects.PROJECTS_PATH = self.projects_path
        _projects.PROJECTS_DIR = self.projects_dir
        _projects.DEN_LEAD_PATH = self.den_lead_path
        _bridge.BRIDGE_LOG_PATH = self.bridge_log_path
        _server.RUNTIME_TOKENS_PATH = self.tokens_path
        _server.WOLFEDEN_CONFIG_PATH = self.config_path
        _council.ALPHAS_PATH = self.alphas_path
        _council.COUNCILS_PATH = self.councils_path
        _server.RUNS_DIR = self.runs_dir
        _server.DEMO_MODE = False

        _session_ops.reset_idle_waiters()
        _session_ops.reset_claude_auth_cache()
        _server._invalidate_sessions_cache()
        with _server._PARENT_WAKE_LOCK:
            _server._PARENT_WAKE_QUEUES.clear()
            _server._PARENT_WAKE_QUEUED_KEYS.clear()
            _server._PARENT_WAKE_DRAINING.clear()
        _server._ACTIVE_CLAUDE_PROCS.clear()

        self.proj_a, _ = _projects.create_project({
            "name": "WolfePack",
            "root_cwd": str(self.repo_a),
            "lead_alpha_handle": "torin",
        })
        self.proj_b, _ = _projects.create_project({
            "name": "AcmeApp",
            "root_cwd": str(self.repo_b),
            "lead_alpha_handle": "wolfe",
        })

        self.torin_run = "run-torin-live"
        self.sara_run = "run-sara-live"
        self.wolfe_run = "run-wolfe-live"
        self.beta_run = "run-beta-a"
        self.torin_id = f"harness:{self.torin_run}"
        self.sara_id = f"harness:{self.sara_run}"
        self.wolfe_id = f"harness:{self.wolfe_run}"
        self.beta_id = f"harness:{self.beta_run}"

        self._write_harness_run(
            self.torin_run,
            model="claude-opus",
            cwd=self.repo_a,
            role="alpha",
            label="Torin · WolfePack",
            project_id=self.proj_a["id"],
            alpha_handle="torin",
        )
        self._write_harness_run(
            self.sara_run,
            model="claude-opus",
            cwd=self.repo_a,
            role="den_lead",
            label="Sara · Den Lead",
            project_id="",
            alpha_handle="sara",
        )
        self._write_harness_run(
            self.wolfe_run,
            model="claude-opus",
            cwd=self.repo_b,
            role="alpha",
            label="Wolfe · AcmeApp",
            project_id=self.proj_b["id"],
            alpha_handle="wolfe",
        )
        self._write_harness_run(
            self.beta_run,
            model="deepseek",
            cwd=self.repo_a,
            role="beta",
            label="Rowan · Hearthworks",
            project_id=self.proj_a["id"],
        )

        _projects.set_project_lead_seat(self.proj_a["id"], lead_alpha_handle="torin", lead_thread_id=self.torin_id)
        _projects.set_project_lead_seat(self.proj_b["id"], lead_alpha_handle="wolfe", lead_thread_id=self.wolfe_id)
        _projects.assign_thread_project(self.torin_id, self.proj_a["id"])
        _projects.assign_thread_project(self.beta_id, self.proj_a["id"])
        _projects.assign_thread_project(self.wolfe_id, self.proj_b["id"])
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": self.sara_id})

        self.tok_torin = _server._issue_thread_token(
            self.torin_id, tier="alpha", project_id=self.proj_a["id"], alpha_handle="torin"
        )
        self.tok_sara = _server._issue_thread_token(
            self.sara_id, tier="den_lead", project_id="", alpha_handle="sara"
        )
        self.tok_beta = _server._issue_thread_token(
            self.beta_id, tier="beta", project_id=self.proj_a["id"]
        )

        self._real_list_agy = _agy_store.list_antigravity_sessions
        self._patches = [
            mock.patch.object(_server, "_all_runs_dirs", return_value=[self.runs_dir]),
            mock.patch.object(_server, "_list_claude_sessions", return_value=[]),
            mock.patch.object(_agy_store, "list_antigravity_sessions", return_value=[]),
            mock.patch.object(_server, "_compute_spend_guard", return_value={"failover_policy": {}, "effective_low_spend": False}),
            mock.patch.object(_session_ops, "check_claude_cli_auth", return_value={"ok": True, "authenticated": True}),
            mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None),
        ]
        for p in self._patches:
            p.start()

        self.httpd = _server.ThreadingHTTPServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._srv_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._srv_thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for p in reversed(self._patches):
            p.stop()
        _session_ops.reset_idle_waiters()
        with _server._PARENT_WAKE_LOCK:
            _server._PARENT_WAKE_QUEUES.clear()
            _server._PARENT_WAKE_QUEUED_KEYS.clear()
            _server._PARENT_WAKE_DRAINING.clear()
        _server._ACTIVE_CLAUDE_PROCS.clear()

        _projects.PROJECTS_PATH = self._saved["PROJECTS_PATH"]
        _projects.PROJECTS_DIR = self._saved["PROJECTS_DIR"]
        _projects.DEN_LEAD_PATH = self._saved["DEN_LEAD_PATH"]
        _bridge.BRIDGE_LOG_PATH = self._saved["BRIDGE_LOG_PATH"]
        _server.RUNTIME_TOKENS_PATH = self._saved["RUNTIME_TOKENS_PATH"]
        _server.WOLFEDEN_CONFIG_PATH = self._saved["WOLFEDEN_CONFIG_PATH"]
        _council.ALPHAS_PATH = self._saved["ALPHAS_PATH"]
        _council.COUNCILS_PATH = self._saved["COUNCILS_PATH"]
        _server.RUNS_DIR = self._saved["RUNS_DIR"]
        _server.DEMO_MODE = self._saved["DEMO_MODE"]
        self._tmp.cleanup()

    def _write_harness_run(
        self,
        run_id,
        *,
        model="claude-opus",
        cwd=None,
        role="alpha",
        label="Thread",
        project_id="",
        alpha_handle="",
        status="idle",
        pid=None,
    ):
        sid = str(uuid.uuid4())
        meta = {
            "run_id": run_id,
            "session_id": sid,
            "model": model,
            "cwd": str(cwd or self.repo_a),
            "role": role,
            "label": label,
            "display_title": label,
            "project_id": project_id,
            "alpha_handle": alpha_handle,
            "status": status,
            "pid": pid,
            "started_at": "2026-12-18T18:00:00.000Z",
            "updated_at": "2026-12-18T18:05:00.000Z",
            "permission_mode": "acceptEdits",
        }
        (self.runs_dir / f"{run_id}.meta.json").write_text(
            json.dumps(meta, indent=2) + "\n", encoding="utf-8"
        )
        (self.runs_dir / f"{run_id}.events.jsonl").write_text(
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": f"Ready from {label}"}]}}) + "\n",
            encoding="utf-8",
        )
        return meta

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"Content-Type": "application/json"}
        if headers is None:
            # headers=None models the owner's browser driving the UI; tests that mean
            # an agent caller pass headers explicitly (self._auth(...) below). H9
            # (wp-h9q.2) gates every mutating route behind the per-process Human
            # session token, so a tokenless owner request would 401 before reaching
            # the handler under test.
            hdrs[_server.HUMAN_SESSION_HEADER] = _server.get_human_session_token()
        else:
            hdrs.update(headers)
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        conn.close()
        try:
            parsed = json.loads(data) if data else {}
        except ValueError:
            parsed = {"raw": data}
        return resp.status, parsed

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}


class MentionSafeguardsAndLiveRoutingTests(_CouncilLiveHarnessMixin, unittest.TestCase):
    def test_409_busy_reply_never_triggers_mentions_warm_pool(self):
        enc = urllib.parse.quote(self.torin_id, safe="")
        with mock.patch.object(_providers, "resolve_execution_route", return_value={"transport": "claude_cli", "effective_model": "claude-opus"}), \
             mock.patch.object(_server._WARM_POOL, "send_message", side_effect=RuntimeError("warm worker is already running a turn")), \
             mock.patch.object(_council, "consult_alpha") as m_consult, \
             mock.patch.object(_server, "_deliver_bridge_message_to_thread") as m_deliver:
            st, body = self._req("POST", f"/api/sessions/{enc}/reply", {"message": "Hey @sara and @codex check this"})
        self.assertEqual(st, 409)
        self.assertIn("already running", body.get("error", ""))
        m_consult.assert_not_called()
        m_deliver.assert_not_called()

    def test_409_busy_reply_never_triggers_mentions_agy_cli_and_cold_claude(self):
        # 1. agy_cli busy -> 409 session_busy and zero mention consults.
        enc_h = urllib.parse.quote(self.torin_id, safe="")
        with mock.patch.object(_providers, "resolve_execution_route", return_value={"transport": "agy_cli", "effective_model": "antigravity-pro"}), \
             mock.patch.object(_server, "_is_session_busy", return_value=True), \
             mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy, \
             mock.patch.object(_council, "consult_alpha") as m_consult, \
             mock.patch.object(_server, "_deliver_bridge_message_to_thread") as m_deliver:
            st, body = self._req("POST", f"/api/sessions/{enc_h}/reply", {"message": "Hey @sara check this"})
        self.assertEqual(st, 409)
        self.assertEqual(body.get("code"), "session_busy")
        m_agy.assert_not_called()
        m_consult.assert_not_called()
        m_deliver.assert_not_called()

        # 2. cold Claude active PID -> 409 session_busy and zero mention consults.
        claude_uuid = str(uuid.uuid4())
        b64_rel = base64.urlsafe_b64encode(f"proj/{claude_uuid}.jsonl".encode("utf-8")).decode("ascii").rstrip("=")
        cid = f"claude:{b64_rel}"
        fake_meta = {
            "id": cid,
            "source": "claude",
            "session_id": claude_uuid,
            "cwd": str(self.repo_a),
            "model": "claude-opus",
            "role": "alpha",
            "label": "Torin",
        }
        enc_c = urllib.parse.quote(cid, safe="")
        with mock.patch.object(_server, "_session_items", return_value=(fake_meta, [], 0)), \
             mock.patch.object(_server._WARM_POOL, "is_warm", return_value=False), \
             mock.patch.object(_server, "_claude_active_pid", return_value=99999), \
             mock.patch.object(_council, "consult_alpha") as m_consult, \
             mock.patch.object(_server, "_deliver_bridge_message_to_thread") as m_deliver:
            st, body = self._req("POST", f"/api/sessions/{enc_c}/reply", {"message": "Hey @sara check this"})
        self.assertEqual(st, 409)
        self.assertEqual(body.get("code"), "session_busy")
        m_consult.assert_not_called()
        m_deliver.assert_not_called()

    def test_agent_to_agent_reply_skipped_by_default_and_opt_in_works(self):
        enc_beta = urllib.parse.quote(self.beta_id, safe="")
        with mock.patch.object(_providers, "resolve_execution_route", return_value={"transport": "claude_cli", "effective_model": "deepseek"}), \
             mock.patch.object(_server._WARM_POOL, "send_message") as m_send, \
             mock.patch.object(_server, "_deliver_bridge_message_to_thread", return_value=(True, "")) as m_deliver, \
             mock.patch.object(_council, "consult_alpha") as m_consult:
            # Agent caller (Alpha Torin replying to Beta Rowan) mentioning @sara -> skipped by default!
            st, body = self._req(
                "POST",
                f"/api/sessions/{enc_beta}/reply",
                {"message": "Rowan, coordinate with @sara on this."},
                headers=self._auth(self.tok_torin),
            )
            self.assertEqual(st, 202)
            self.assertEqual(body["consulted_alphas"], [])
            self.assertEqual(body["consult_council_ids"], [])
            self.assertEqual(body["consult_live_threads"], [])
            m_deliver.assert_not_called()
            m_consult.assert_not_called()
            self.assertEqual(m_send.call_count, 1)

            # Same agent caller with explicit opt-in allow_mention_consult=True -> routes to Sara's live thread!
            st2, body2 = self._req(
                "POST",
                f"/api/sessions/{enc_beta}/reply",
                {"message": "Rowan, coordinate with @sara on this.", "allow_mention_consult": True},
                headers=self._auth(self.tok_torin),
            )
            self.assertEqual(st2, 202)
            self.assertEqual(body2["consulted_alphas"], ["sara"])
            self.assertEqual(body2["consult_council_ids"], [])
            self.assertEqual(len(body2["consult_live_threads"]), 1)
            self.assertEqual(body2["consult_live_threads"][0]["thread_id"], self.sara_id)
            m_deliver.assert_called_once()
            m_consult.assert_not_called()

        # Non-boolean allow_mention_consult -> 400.
        st_bad, body_bad = self._req(
            "POST",
            f"/api/sessions/{enc_beta}/reply",
            {"message": "Hi", "allow_mention_consult": "yes"},
        )
        self.assertEqual(st_bad, 400)
        self.assertIn("boolean", body_bad.get("error", ""))

        # Human caller with explicit allow_mention_consult=False -> skipped.
        with mock.patch.object(_providers, "resolve_execution_route", return_value={"transport": "claude_cli", "effective_model": "deepseek"}), \
             mock.patch.object(_server._WARM_POOL, "send_message"), \
             mock.patch.object(_server, "_deliver_bridge_message_to_thread") as m_deliver, \
             mock.patch.object(_council, "consult_alpha") as m_consult:
            st3, body3 = self._req(
                "POST",
                f"/api/sessions/{enc_beta}/reply",
                {"message": "Mention @sara without consulting", "allow_mention_consult": False},
            )
            self.assertEqual(st3, 202)
            self.assertEqual(body3["consulted_alphas"], [])
            m_deliver.assert_not_called()
            m_consult.assert_not_called()

    def test_single_self_mention_and_target_thread_alpha_always_skipped(self):
        enc_torin = urllib.parse.quote(self.torin_id, safe="")
        with mock.patch.object(_providers, "resolve_execution_route", return_value={"transport": "claude_cli", "effective_model": "claude-opus"}), \
             mock.patch.object(_server._WARM_POOL, "send_message"), \
             mock.patch.object(_server, "_deliver_bridge_message_to_thread", return_value=(True, "")) as m_deliver, \
             mock.patch.object(_council, "consult_alpha") as m_consult:
            # 1. Single mention of target thread's own Alpha (@torin inside Torin's thread) -> skipped!
            st, body = self._req(
                "POST",
                f"/api/sessions/{enc_torin}/reply",
                {"message": "Hey @torin please check status"},
            )
            self.assertEqual(st, 202)
            self.assertEqual(body["consulted_alphas"], [])
            self.assertEqual(body["consult_council_ids"], [])
            self.assertEqual(body["consult_live_threads"], [])
            m_deliver.assert_not_called()
            m_consult.assert_not_called()

            # 2. Agent self-mention even with allow_mention_consult=True (@torin calling Beta mentioning @torin) -> skipped!
            enc_beta = urllib.parse.quote(self.beta_id, safe="")
            st2, body2 = self._req(
                "POST",
                f"/api/sessions/{enc_beta}/reply",
                {"message": "Ping @torin when done", "allow_mention_consult": True},
                headers=self._auth(self.tok_torin),
            )
            self.assertEqual(st2, 202)
            self.assertEqual(body2["consulted_alphas"], [])
            m_deliver.assert_not_called()
            m_consult.assert_not_called()

            # 3. Multiple mentions (@torin and @sara) in Torin's thread -> @torin skipped, only @sara routed!
            st3, body3 = self._req(
                "POST",
                f"/api/sessions/{enc_torin}/reply",
                {"message": "Looping in @torin and @sara on this"},
            )
            self.assertEqual(st3, 202)
            self.assertEqual(body3["consulted_alphas"], ["sara"])
            self.assertEqual(body3["consult_council_ids"], [])
            self.assertEqual(body3["consult_live_threads"][0]["thread_id"], self.sara_id)
            m_deliver.assert_called_once()
            m_consult.assert_not_called()

    def test_live_thread_routing_delivers_warm_reply_and_registers_idle_waiter_without_clone(self):
        enc_torin = urllib.parse.quote(self.torin_id, safe="")
        delivered_calls = []

        def fake_deliver(tid, prompt_text, *, is_bridge_reply=False):
            delivered_calls.append((tid, prompt_text))
            return True, ""

        with mock.patch.object(_providers, "resolve_execution_route", return_value={"transport": "claude_cli", "effective_model": "claude-opus"}), \
             mock.patch.object(_server._WARM_POOL, "send_message"), \
             mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=fake_deliver), \
             mock.patch.object(_council, "consult_alpha") as m_consult:
            st, body = self._req(
                "POST",
                f"/api/sessions/{enc_torin}/reply",
                {"message": "Ask @sara (Den Lead) and @wolfe (AcmeApp lead) for sign-off."},
            )

        self.assertEqual(st, 202)
        self.assertEqual(body["consulted_alphas"], ["sara", "wolfe"])
        self.assertEqual(body["consult_council_ids"], [])
        m_consult.assert_not_called()

        routed_ids = [r["thread_id"] for r in body["consult_live_threads"]]
        self.assertEqual(routed_ids, [self.sara_id, self.wolfe_id])
        self.assertEqual([c[0] for c in delivered_calls], [self.sara_id, self.wolfe_id])
        self.assertIn("Mention Consult", delivered_calls[0][1])

        # Both live targets have notify_when_idle waiters registered pointing back to Torin's thread!
        sara_waiters = _session_ops.list_idle_waiters(self.sara_id)
        wolfe_waiters = _session_ops.list_idle_waiters(self.wolfe_id)
        self.assertEqual(len(sara_waiters), 1)
        self.assertEqual(sara_waiters[0]["notify_target_id"], self.torin_id)
        self.assertEqual(len(wolfe_waiters), 1)
        self.assertEqual(wolfe_waiters[0]["notify_target_id"], self.torin_id)

        # When Sara finishes her turn, fire_idle_waiters delivers [Session Idle] back to Torin!
        callbacks = []
        with mock.patch.object(_server, "_enqueue_parent_callback", side_effect=lambda pid, item, **kw: callbacks.append((pid, item)) or {"queued": 1, "drained": 1}):
            res = _session_ops.fire_idle_waiters(self.sara_id, status_override="idle", srv=_server)
        self.assertEqual(res["fired"], 1)
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(callbacks[0][0], self.torin_id)
        self.assertIn("[Session Idle]", callbacks[0][1]["message"])

    def test_live_thread_routing_queues_when_target_busy_and_registers_waiter_on_drain(self):
        enc_torin = urllib.parse.quote(self.torin_id, safe="")

        def fake_busy(sid, meta=None):
            return sid == self.sara_id

        with mock.patch.object(_providers, "resolve_execution_route", return_value={"transport": "claude_cli", "effective_model": "claude-opus"}), \
             mock.patch.object(_server._WARM_POOL, "send_message"), \
             mock.patch.object(_server, "_is_session_busy", side_effect=fake_busy), \
             mock.patch.object(_server, "_deliver_bridge_message_to_thread") as m_deliver, \
             mock.patch.object(_council, "consult_alpha") as m_consult:
            st, body = self._req(
                "POST",
                f"/api/sessions/{enc_torin}/reply",
                {"message": "Hey @sara review when free"},
            )

        self.assertEqual(st, 202)
        self.assertEqual(body["consulted_alphas"], ["sara"])
        self.assertEqual(body["consult_council_ids"], [])
        self.assertEqual(len(body["consult_live_threads"]), 1)
        self.assertTrue(body["consult_live_threads"][0]["queued"])
        m_deliver.assert_not_called()
        m_consult.assert_not_called()

        # When Sara becomes idle, draining her callback queue delivers the consult AND arms the idle waiter!
        with mock.patch.object(_server, "_is_session_busy", return_value=False), \
             mock.patch.object(_server, "_deliver_parent_callback_to_thread", return_value=(True, "")) as m_cb:
            drain_res = _server._drain_parent_callback_queue(self.sara_id)
        self.assertEqual(drain_res["drained"], 1)
        m_cb.assert_called_once()
        self.assertEqual(m_cb.call_args.kwargs["sender"], "mention_consult")
        waiters = _session_ops.list_idle_waiters(self.sara_id)
        self.assertEqual(len(waiters), 1)
        self.assertEqual(waiters[0]["notify_target_id"], self.torin_id)

    def test_ephemeral_fallback_only_when_no_live_thread_exists(self):
        # @codex has no live bound thread -> falls back to read-only consult_alpha with origin_thread_id.
        enc_torin = urllib.parse.quote(self.torin_id, safe="")
        with mock.patch.object(_providers, "resolve_execution_route", return_value={"transport": "claude_cli", "effective_model": "claude-opus"}), \
             mock.patch.object(_server._WARM_POOL, "send_message"), \
             mock.patch.object(_council, "consult_alpha", return_value={"id": "cn_fallback1"}) as m_consult:
            st, body = self._req(
                "POST",
                f"/api/sessions/{enc_torin}/reply",
                {"message": "Hey @codex any thoughts?"},
            )
        self.assertEqual(st, 202)
        self.assertEqual(body["consulted_alphas"], ["codex"])
        self.assertEqual(body["consult_council_ids"], ["cn_fallback1"])
        self.assertEqual(body["consult_live_threads"], [])
        m_consult.assert_called_once()
        self.assertEqual(m_consult.call_args.kwargs["origin_thread_id"], self.torin_id)
        self.assertIs(m_consult.call_args.kwargs["on_complete"], _server._post_council_completion_summary)

    def test_beta_opt_in_live_routing_respects_project_fence(self):
        # Enable Beta consults on Project A, then mention @wolfe whose live seat is in Project B.
        _projects.update_project(self.proj_a["id"], {
            "bridge_policy": {**_projects.DEFAULT_BRIDGE_POLICY, "allow_beta_council_consults": True}
        })
        live_for_beta = _server._find_live_alpha_thread(
            "wolfe", project_id=self.proj_a["id"], exclude_thread_id=self.beta_id, same_project_only=True
        )
        self.assertIsNone(live_for_beta)
        # Same-project Alpha (@torin) IS resolved within Project A.
        live_same = _server._find_live_alpha_thread(
            "torin", project_id=self.proj_a["id"], exclude_thread_id=self.beta_id, same_project_only=True
        )
        self.assertIsNotNone(live_same)
        self.assertEqual(live_same["id"], self.torin_id)


class ReadOnlyCouncilAndSummaryTests(_CouncilLiveHarnessMixin, unittest.TestCase):
    def test_invoke_alpha_turn_defaults_read_only_and_bounded(self):
        with mock.patch.object(_providers, "run_provider_prompt", return_value={"ok": True, "text": "ok"}) as m_run:
            _server._invoke_alpha_turn({"handle": "sara", "model": "antigravity-pro"}, "prompt", str(self.repo_a))
        kwargs = m_run.call_args.kwargs
        self.assertEqual(kwargs["permission_mode"], "plan")
        self.assertNotEqual(kwargs["permission_mode"], "acceptEdits")
        self.assertEqual(kwargs["timeout"], _server.DEFAULT_COUNCIL_TURN_TIMEOUT_S)
        self.assertGreater(kwargs["timeout"], 0)
        self.assertEqual(kwargs["allowed_tools"], _server.COUNCIL_READ_ONLY_TOOLS)
        self.assertTrue(kwargs["ephemeral"])

    def test_provider_plan_mode_omits_dangerous_flags_for_agy_and_codex(self):
        captured_agy = []

        def fake_agy_stream(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured_agy.append((list(cmd), timeout))
            return True, "read-only agy reply", None, None

        with mock.patch.object(_providers, "_try_antigravity_sdk", return_value=None), \
             mock.patch.object(_providers, "probe_native_cli_status", return_value={"agy": {"bin_path": "agy", "authenticated": True}}), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_agy_stream):
            res = _providers.run_provider_prompt(
                "antigravity-pro",
                "Inspect only",
                str(self.repo_a),
                permission_mode="plan",
                timeout=120,
                on_event=lambda _e: None,
                allowed_tools=_server.COUNCIL_READ_ONLY_TOOLS,
            )
        self.assertTrue(res["ok"])
        agy_cmd, agy_to = captured_agy[0]
        self.assertEqual(agy_cmd[agy_cmd.index("--mode") + 1], "plan")
        self.assertNotIn("--dangerously-skip-permissions", agy_cmd)
        self.assertEqual(agy_to, 120)

        captured_codex = []

        def fake_codex_stream(cmd, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured_codex.append((list(cmd), timeout))
            return True, "read-only codex reply", None, None

        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_codex_stream):
            res2 = _providers.run_provider_prompt(
                "codex-gpt",
                "Inspect only",
                str(self.repo_a),
                permission_mode="plan",
                timeout=120,
                on_event=lambda _e: None,
                allowed_tools=_server.COUNCIL_READ_ONLY_TOOLS,
            )
        self.assertTrue(res2["ok"])
        codex_cmd, codex_to = captured_codex[0]
        self.assertNotIn("--full-auto", codex_cmd)
        self.assertEqual(codex_to, 120)

    def test_council_posts_concise_summary_back_to_origin_thread_on_completion(self):
        posted = []

        def fake_enqueue(pid, item, *, attempt_drain=True):
            posted.append((pid, item, attempt_drain))
            return {"queued": 1, "drained": 1}

        def fake_invoke(alpha, prompt, cwd, snapshot, on_event=None, stop_event=None):
            return {"ok": True, "text": f"{alpha['name']} recommends option B."}

        with mock.patch.object(_server, "_enqueue_parent_callback", side_effect=fake_enqueue):
            final = _council.start_council(
                {
                    "topic": "Decide queue transport",
                    "participants": ["wolfe", "torin"],
                    "max_rounds": 1,
                    "cwd": str(self.repo_a),
                    "origin_thread_id": self.torin_id,
                },
                fake_invoke,
                path=self.councils_path,
                alphas_path=self.alphas_path,
                background=False,
                on_complete=_server._post_council_completion_summary,
            )

        self.assertEqual(final["status"], "done")
        self.assertEqual(final["origin_thread_id"], self.torin_id)
        self.assertEqual(len(posted), 1)
        pid, item, attempt_drain = posted[0]
        self.assertEqual(pid, self.torin_id)
        self.assertTrue(attempt_drain)
        self.assertEqual(item["sender"], "council_summary")
        self.assertIn("[Council Finished]", item["message"])
        self.assertIn("Decide queue transport", item["message"])
        self.assertIn("Torin recommends option B.", item["message"])
        self.assertNotIn("@wolfe", item["message"])
        self.assertNotIn("@torin", item["message"])

    def test_post_councils_records_origin_and_stop_endpoint_stops_running_council(self):
        gate = threading.Event()
        started = threading.Event()

        def slow_invoke(alpha, prompt, cwd, snapshot, on_event=None, stop_event=None):
            started.set()
            gate.wait(timeout=3.0)
            return {"ok": True, "text": "finished"}

        with mock.patch.object(_server, "_invoke_alpha_turn", side_effect=slow_invoke):
            st, body = self._req(
                "POST",
                "/api/councils",
                {
                    "topic": "Long deliberation",
                    "participants": ["wolfe", "torin"],
                    "max_rounds": 2,
                    "cwd": str(self.repo_a),
                    "context_session_ids": [self.torin_id],
                    "auto_context": False,
                },
            )
            self.assertEqual(st, 201)
            cid = body["id"]
            self.assertEqual(body["council"]["origin_thread_id"], self.torin_id)
            started.wait(timeout=2.0)

            st_stop, body_stop = self._req("POST", f"/api/councils/{cid}/stop", {})
            self.assertEqual(st_stop, 200)
            self.assertTrue(body_stop["ok"])
            self.assertEqual(body_stop["council"]["status"], "stopped")
            gate.set()
            time.sleep(0.05)


class AgyCouncilSidebarFilterAndUiTests(_CouncilLiveHarnessMixin, unittest.TestCase):
    def _write_agy_transcript(self, conv_id, user_text, *, parent_sender=None):
        log_path = self.brain_dir / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        if parent_sender:
            lines.append({
                "type": "SYSTEM_MESSAGE",
                "created_at": "2026-12-18T19:00:00Z",
                "content": f"[Message] sender={parent_sender} content=Subagent task",
            })
        if user_text is not None:
            lines.append({
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-12-18T19:00:01Z",
                "content": f"<USER_REQUEST>\n{user_text}\n</USER_REQUEST>",
            })
        lines.append({
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": "2026-12-18T19:00:05Z",
            "model": "antigravity-pro",
            "content": "Done.",
        })
        log_path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    def test_council_internal_agy_conversations_filtered_from_store_and_api_sessions(self):
        # Realistic >100-char council prompt where "Council Topic:" appears past char 100!
        long_council_prompt = (
            "You are Sara (@sara).\n"
            "Traits: strategic, decisive, cross-project-coordinator, thorough, security-minded, calm.\n"
            "Persona instructions: Lead the den across projects.\n\n"
            "Council Topic: Architecture review for live threads\n"
            "Round: 1 of 2"
        )
        self._write_agy_transcript("conv-council-sara-1", long_council_prompt)
        self._write_agy_transcript("conv-council-child-1", None, parent_sender="conv-council-sara-1")
        self._write_agy_transcript("conv-normal-neon-1", "Help me refactor the database pool")

        # 1. antigravity_store filters out council transcript & its subagent by default.
        visible = self._real_list_agy(brain_dir=self.brain_dir)
        visible_ids = [s["session_id"] for s in visible]
        self.assertEqual(visible_ids, ["conv-normal-neon-1"])

        # 2. Even if list_antigravity_sessions returns raw council dicts (e.g. include_council_internal=True),
        #    GET /api/sessions STILL strips them and their subagents!
        all_agy = self._real_list_agy(brain_dir=self.brain_dir, include_council_internal=True)
        self.assertEqual(len(all_agy), 3)
        _server._invalidate_sessions_cache()
        with mock.patch.object(_agy_store, "list_antigravity_sessions", return_value=all_agy):
            st, body = self._req("GET", "/api/sessions")
        self.assertEqual(st, 200)
        sess_ids = {s["id"] for s in body.get("sessions", [])}
        self.assertIn("antigravity:conv-normal-neon-1", sess_ids)
        self.assertNotIn("antigravity:conv-council-sara-1", sess_ids)
        self.assertNotIn("antigravity:conv-council-child-1", sess_ids)

    def test_council_ui_exposes_stop_button_wired_to_stop_endpoint(self):
        html_path = ROOT / "packages" / "wolfeden" / "index.html"
        html = html_path.read_text(encoding="utf-8")
        self.assertIn("async function stopActiveCouncil(", html)
        self.assertIn('"/api/councils/" + encodeURIComponent(targetCid) + "/stop"', html)
        self.assertIn('data-stop-council="1"', html)
        self.assertIn('ev.target.closest("[data-stop-council]")', html)
        self.assertIn("el.hdrStopBtn.addEventListener(\"click\", stopActiveSession)", html)
        self.assertIn("el.composerStopBtn.addEventListener(\"click\", stopActiveSession)", html)
        self.assertIn("origin_thread_id: selThr || state.activeId || \"\"", html)


if __name__ == "__main__":
    unittest.main()
