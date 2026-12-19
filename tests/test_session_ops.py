#!/usr/bin/env python3
"""Track A hermetic test suite: zero-token status, session ops, warm messaging & notify_when_idle.

Covers every Track A deliverable end-to-end (stdlib-only, 100% hermetic):
1. Zero-token session status (`GET /api/sessions/<id>/status`) for harness & Claude sessions,
   bounded reads without calling `_session_items` or any LLM, preview precedence, PR/warm/approvals,
   DEMO_MODE, and strict project fencing.
2. Session management (`PATCH /api/sessions/<id>`, `POST /api/sessions/<id>/archive`,
   `POST /api/sessions/<id>/clear`): title/model/effort/archived updates, manager self-archiving,
   Claude `session_overrides`, Fresh Shift rotation & in-place reset, busy guards, and strict
   project fencing + Pup sibling-mutation denial (`pup_mutation_denied`).
3. Project-scoped session/transcript search (`GET /api/sessions/search?q=...`): Recall FTS5
   plus metadata fallback, strict zero-leakage project fencing, and Human cross-project queries.
4. Warm live messaging & Claude CLI auth preflight (`auth_required`): `_WARM_POOL` preference on
   `_post_reply` and `_deliver_bridge_message_to_thread`, no cold-spawn race when busy, cold active
   PID `409 session_busy`, `check_claude_cli_auth` JSON/text/timeout/cache tests, and warm bypass.
5. `notify_when_idle` & single `[Session Idle]` callback delivery via WolfeDen's existing
   non-blocking parent-callback queue (immediate, busy-queued + deferred drain, one-shot guarantee,
   poll watcher, validation, cross-project fence, and anti-double-wake parent disarm).
6. Skill validation (`skills/wolfeden-sessions/SKILL.md`): UTF-8/LF/frontmatter + `sync-skills.py`.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import council as _council  # noqa: E402
import permissions as _permissions  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import recall as _recall  # noqa: E402
import server as _server  # noqa: E402
import session_ops as _session_ops  # noqa: E402

CLAUDE_UUID_A = "11111111-2222-3333-4444-555555555555"
CLAUDE_UUID_B = "22222222-3333-4444-5555-666666666666"
OLD_TS = "2026-12-18T08:00:00Z"

CLAUDE_CLI_ROUTE = {
    "effective_model": "claude-sonnet",
    "resolved_route": "Anthropic/claude-sonnet",
    "transport": "claude_cli",
    "billing_source": "subscription",
    "billing_label": "Max Plan",
    "fallback_level": 0,
    "warning": "",
    "blocked": False,
    "requires_confirmation": False,
}

CCR_ROUTE = {
    "effective_model": "deepseek",
    "resolved_route": "OpenRouter/deepseek/deepseek-v4.1-flash",
    "transport": "ccr",
    "billing_source": "openrouter",
    "billing_label": "OpenRouter",
    "fallback_level": 0,
    "warning": "",
    "blocked": False,
    "requires_confirmation": False,
}


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path: pathlib.Path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


class _SessionOpsBase(unittest.TestCase):
    """Hermetic WolfeDen HTTP + module test base."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.pdir = self.root / "projects"
        self.runs_dir = self.root / "runs"
        self.claude_projects_dir = self.root / "claude_projects"
        self.repo_a = self.root / "repo_a"
        self.repo_b = self.root / "repo_b"
        for d in (self.pdir, self.runs_dir, self.claude_projects_dir, self.repo_a, self.repo_b):
            d.mkdir(parents=True, exist_ok=True)

        self.index_path = self.root / "wolfeden-projects.json"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.claude_settings_path = self.root / "claude-settings.json"
        self.recall_db_path = self.root / "wolfeden-recall.sqlite"

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(
            self.claude_settings_path,
            {"permissions": {"allow": [], "deny": [], "additionalDirectories": []}},
        )

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "PROJECTS_DIR", self.claude_projects_dir))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(
            mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", self.claude_settings_path)
        )
        self._stack.enter_context(mock.patch.object(_recall, "DEFAULT_RECALL_DB", self.recall_db_path))
        self._stack.enter_context(mock.patch.object(_server, "_RECALL_INDEX", None))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "_router_profiles_dirs", return_value=[]))
        self._stack.enter_context(mock.patch.object(_agy_store, "list_antigravity_sessions", return_value=[]))
        self._stack.enter_context(mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None))
        self._stack.enter_context(mock.patch.object(_server, "_git_branch_for", return_value=(None, None)))
        self._stack.enter_context(
            mock.patch.object(
                _server,
                "_compute_spend_guard",
                return_value={"effective_low_spend": False, "maintenance_mode": False, "failover_policy": {}},
            )
        )
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
                    "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                    "WOLFEPACK_RECALL_DB": str(self.recall_db_path),
                },
            )
        )

        self._orig_approvals = _server._APPROVALS
        _server._APPROVALS = _server._ApprovalRegistry()
        self._reset_caches()

        self.proj_a, _ = _projects.create_project({"name": "AlphaProj", "root_cwd": str(self.repo_a)})
        self.proj_b, _ = _projects.create_project({"name": "BetaProj", "root_cwd": str(self.repo_b)})
        self.pid_a = self.proj_a["id"]
        self.pid_b = self.proj_b["id"]

        self.httpd = _server.ThreadingHTTPServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._srv_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._srv_thread.start()

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        _server._APPROVALS = self._orig_approvals
        self._reset_caches()
        self._stack.close()
        self._tmp.cleanup()

    def _reset_caches(self):
        _server._reset_runtime_tokens_cache()
        _server._reset_parent_wake_state()
        _session_ops.reset_idle_waiters()
        _session_ops.reset_claude_auth_cache()
        _server._ACTIVE_CLAUDE_PROCS.clear()
        if isinstance(getattr(_server, "_roots_cache", None), dict):
            _server._roots_cache.clear()
        if isinstance(getattr(_server, "_walk_cache", None), dict):
            _server._walk_cache.update({"at": 0.0, "files": []})
        if isinstance(getattr(_server, "_scan_cache", None), dict):
            _server._scan_cache.clear()
        if isinstance(getattr(_server, "_harness_snippet_cache", None), dict):
            _server._harness_snippet_cache.clear()
        _server._WARM_POOL.shutdown_all()

    def _req(self, method: str, path: str, body=None, *, token: str | None = None, headers: dict | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        hdrs = dict(headers or {})
        if token is not None:
            hdrs["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def _tok(self, thread_id: str, tier: str, project_id: str = "") -> str:
        return _server._issue_thread_token(thread_id, project_id=project_id, tier=tier)

    def _seed_harness(
        self,
        run_id: str,
        *,
        role: str = "beta",
        model: str = "deepseek",
        effort: str = "",
        status: str = "done",
        cwd: str | None = None,
        project_id: str | None = None,
        parent_id: str | None = None,
        label: str | None = None,
        assistant_text: str = "Finished initial pass.",
        blocker_summary: str = "",
        session_id: str | None = None,
        updated_at: str = OLD_TS,
    ) -> str:
        cid = f"harness:{run_id}"
        eff_cwd = cwd or (str(self.repo_b) if project_id == self.pid_b else str(self.repo_a))
        meta = {
            "run_id": run_id,
            "role": role,
            "model": model,
            "effort": effort,
            "status": status,
            "cwd": eff_cwd,
            "label": label or run_id,
            "session_id": session_id or CLAUDE_UUID_A,
            "started_at": OLD_TS,
            "updated_at": updated_at,
            "finished_at": updated_at if status != "running" else None,
        }
        if project_id:
            meta["project_id"] = project_id
        if parent_id:
            meta["parent_id"] = parent_id
        if blocker_summary:
            meta["blocker_summary"] = blocker_summary
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        events = []
        if assistant_text:
            events.append(
                {
                    "type": "assistant",
                    "timestamp": updated_at,
                    "session_id": meta["session_id"],
                    "message": {
                        "id": f"msg_{run_id}",
                        "model": model,
                        "content": [{"type": "text", "text": assistant_text}],
                        "usage": {"input_tokens": 12, "output_tokens": 6},
                    },
                }
            )
        ev_path = self.runs_dir / f"{run_id}.events.jsonl"
        ev_path.write_text(
            ("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n") if events else "",
            encoding="utf-8",
            newline="\n",
        )
        if project_id:
            _projects.assign_thread_project(cid, project_id)
        return cid

    def _seed_claude(
        self,
        rel_dir: str,
        filename: str,
        *,
        session_id: str = CLAUDE_UUID_A,
        cwd: str | None = None,
        assistant_text: str = "Native Claude session reply.",
        project_id: str | None = None,
    ) -> str:
        eff_cwd = cwd or (str(self.repo_b) if project_id == self.pid_b else str(self.repo_a))
        target_path = self.claude_projects_dir / rel_dir / filename
        target_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            {
                "type": "user",
                "sessionId": session_id,
                "cwd": eff_cwd,
                "timestamp": OLD_TS,
                "message": {"role": "user", "content": "Hello native Claude"},
            },
            {
                "type": "assistant",
                "sessionId": session_id,
                "cwd": eff_cwd,
                "timestamp": OLD_TS,
                "message": {
                    "id": "msg_claude_1",
                    "role": "assistant",
                    "model": "claude-opus-4-6",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": assistant_text}],
                    "usage": {"input_tokens": 10, "output_tokens": 8},
                },
            },
        ]
        target_path.write_text(
            "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        _server._walk_cache.update({"at": 0.0, "files": []})
        _server._scan_cache.clear()
        cid = "claude:" + _server.encode_transcript_id(f"{rel_dir}/{filename}", None)
        if project_id:
            _projects.assign_thread_project(cid, project_id)
        return cid


class TestZeroTokenStatus(_SessionOpsBase):
    """1. Zero-token GET /api/sessions/<id>/status + project fencing."""

    def test_harness_status_snapshot_fields_and_zero_token(self):
        cid = self._seed_harness(
            "beta-stat-1",
            role="beta",
            model="deepseek",
            effort="high",
            project_id=self.pid_a,
            label="Rowan · Hearthworks",
            assistant_text="All unit checks passed cleanly.",
        )
        _server._APPROVALS.add(
            cid,
            "req-1",
            {"request_id": "req-1", "session_key": cid, "tool_name": "Bash"},
            {"_raw_input": {}},
        )
        fake_pr = {"number": 42, "url": "https://github.com/org/repo/pull/42", "state": "OPEN"}

        def _fake_attach_pr(entry):
            entry["pr"] = dict(fake_pr)
            entry["git_branch"] = "rowan/track-a"
            return entry

        with (
            mock.patch.object(_server, "_session_items", side_effect=AssertionError("must not parse full transcript")),
            mock.patch.object(_server._WARM_POOL, "is_warm", return_value=True),
            mock.patch.object(_server, "_attach_git_pr", side_effect=_fake_attach_pr),
        ):
            code, body = self._req("GET", f"/api/sessions/{urllib.parse.quote(cid, safe='')}/status")

        self.assertEqual(code, 200)
        expected_keys = {
            "ok",
            "id",
            "display_title",
            "role",
            "status",
            "model",
            "effort",
            "project_id",
            "is_warm",
            "archived",
            "last_assistant_snippet",
            "status_preview",
            "status_preview_kind",
            "pending_approval_count",
            "pr",
            "updated_at",
        }
        self.assertTrue(expected_keys.issubset(body.keys()))
        self.assertTrue(body["ok"])
        self.assertEqual(body["id"], cid)
        self.assertEqual(body["role"], "beta")
        self.assertEqual(body["model"], "deepseek")
        self.assertEqual(body["effort"], "high")
        self.assertEqual(body["project_id"], self.pid_a)
        self.assertTrue(body["is_warm"])
        self.assertFalse(body["archived"])
        self.assertEqual(body["pending_approval_count"], 1)
        self.assertEqual(body["pr"], fake_pr)
        self.assertIn("All unit checks passed", body["last_assistant_snippet"])

    def test_claude_status_snapshot_zero_token(self):
        cid = self._seed_claude(
            "proj_a",
            f"{CLAUDE_UUID_A}.jsonl",
            session_id=CLAUDE_UUID_A,
            assistant_text="Claude bounded tail snippet.",
            project_id=self.pid_a,
        )
        with mock.patch.object(_server, "_session_items", side_effect=AssertionError("must not parse full transcript")):
            code, body = self._req("GET", f"/api/sessions/{urllib.parse.quote(cid, safe='')}/status")
        self.assertEqual(code, 200)
        self.assertEqual(body["id"], cid)
        self.assertEqual(body["project_id"], self.pid_a)
        self.assertIn("Claude bounded tail snippet", body["last_assistant_snippet"])

    def test_status_preview_precedence(self):
        cid = self._seed_harness(
            "beta-prev",
            project_id=self.pid_a,
            assistant_text="Snippet fallback text.",
            blocker_summary="Waiting on staging key",
        )
        enc = urllib.parse.quote(cid, safe="")
        code, body = self._req("GET", f"/api/sessions/{enc}/status")
        self.assertEqual(code, 200)
        self.assertEqual(body["status_preview"], "Waiting on staging key")
        self.assertEqual(body["status_preview_kind"], "blocked")

        # Explicit preview overrides blocker_summary.
        _server._set_thread_preview(cid, "Working: running full test suite", kind="working")
        code2, body2 = self._req("GET", f"/api/sessions/{enc}/status")
        self.assertEqual(code2, 200)
        self.assertEqual(body2["status_preview"], "Working: running full test suite")
        self.assertEqual(body2["status_preview_kind"], "working")

    def test_status_errors_and_demo_mode(self):
        code, _ = self._req("GET", "/api/sessions/not-a-valid-id/status")
        self.assertEqual(code, 400)
        code, _ = self._req("GET", "/api/sessions/harness%3Adoes-not-exist/status")
        self.assertEqual(code, 404)
        code, body = self._req("GET", "/api/sessions/harness%3Adoes-not-exist/status", token="bad-token")
        self.assertEqual(code, 401)
        self.assertEqual(body.get("code"), "invalid_thread_token")

        with mock.patch.object(_server, "DEMO_MODE", True):
            demo_id = _server._demo_data.DEMO_SESSIONS[0]["id"]
            code_d, body_d = self._req("GET", f"/api/sessions/{urllib.parse.quote(demo_id, safe='')}/status")
            self.assertEqual(code_d, 200)
            self.assertEqual(body_d["id"], demo_id)

    def test_status_project_fencing(self):
        cid_a = self._seed_harness("beta-fa", role="beta", project_id=self.pid_a)
        cid_b = self._seed_harness("beta-fb", role="beta", project_id=self.pid_b)
        tok_alpha_a = self._tok("harness:alpha-a", "alpha", self.pid_a)
        tok_beta_a = self._tok(cid_a, "beta", self.pid_a)
        tok_pup_a = self._tok("harness:pup-a", "pup", self.pid_a)

        enc_a = urllib.parse.quote(cid_a, safe="")
        enc_b = urllib.parse.quote(cid_b, safe="")

        # Human can read both.
        self.assertEqual(self._req("GET", f"/api/sessions/{enc_a}/status")[0], 200)
        self.assertEqual(self._req("GET", f"/api/sessions/{enc_b}/status")[0], 200)

        # Same-project agents allowed; cross-project denied with 403 cross_project_denied.
        for tok in (tok_alpha_a, tok_beta_a, tok_pup_a):
            self.assertEqual(self._req("GET", f"/api/sessions/{enc_a}/status", token=tok)[0], 200)
            code, body = self._req("GET", f"/api/sessions/{enc_b}/status", token=tok)
            self.assertEqual(code, 403)
            self.assertEqual(body.get("code"), "cross_project_denied")


class TestSessionPatchAndArchive(_SessionOpsBase):
    """2. PATCH /api/sessions/<id> & POST /api/sessions/<id>/archive + fencing."""

    def test_patch_title_model_effort_harness_and_stop_idle_warm(self):
        cid = self._seed_harness("beta-patch-1", role="beta", model="deepseek", effort="", project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")
        tok = self._tok(cid, "beta", self.pid_a)

        with (
            mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False),
            mock.patch.object(_server._WARM_POOL, "stop") as mock_stop,
        ):
            code, body = self._req(
                "PATCH",
                f"/api/sessions/{enc}",
                {"display_title": "Rowan — Track A", "model": "glm", "effort": "high"},
                token=tok,
            )
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["display_title"], "Rowan — Track A")
        self.assertEqual(body["model"], "glm")
        self.assertEqual(body["effort"], "high")
        mock_stop.assert_called_once_with(cid)

        saved_meta = _read_json(self.runs_dir / "beta-patch-1.meta.json")
        self.assertEqual(saved_meta["model"], "glm")
        self.assertEqual(saved_meta["effort"], "high")

        # Clearing custom title with empty string removes custom override.
        code_clr, body_clr = self._req("PATCH", f"/api/sessions/{enc}", {"title": ""}, token=tok)
        self.assertEqual(code_clr, 200)
        self.assertNotEqual(body_clr["display_title"], "Rowan — Track A")

    def test_patch_claude_overrides_persisted_and_honored_by_reply(self):
        cid = self._seed_claude("proj_a", f"{CLAUDE_UUID_A}.jsonl", session_id=CLAUDE_UUID_A, project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")

        code, body = self._req(
            "PATCH",
            f"/api/sessions/{enc}",
            {"model": "claude-sonnet", "effort": "medium"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["model"], "claude-sonnet")
        self.assertEqual(body["effort"], "medium")

        ov = _session_ops.get_session_override(cid, srv=_server)
        self.assertEqual(ov, {"model": "claude-sonnet", "effort": "medium"})

        code_s, snap = self._req("GET", f"/api/sessions/{enc}/status")
        self.assertEqual(code_s, 200)
        self.assertEqual(snap["model"], "claude-sonnet")
        self.assertEqual(snap["effort"], "medium")

        with (
            mock.patch.object(_session_ops, "check_claude_cli_auth", return_value={"ok": True, "authenticated": True}),
            mock.patch.object(_server._WARM_POOL, "send_message") as mock_send,
        ):
            code_r, _ = self._req("POST", f"/api/sessions/{enc}/reply", {"message": "Use patched model"})
        self.assertEqual(code_r, 202)
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args.kwargs.get("model"), "claude-sonnet")
        self.assertEqual(mock_send.call_args.kwargs.get("effort"), "medium")

    def test_manager_self_archive_and_unarchive(self):
        cid = self._seed_harness("beta-self-arch", role="beta", project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")
        tok = self._tok(cid, "beta", self.pid_a)

        code, body = self._req("PATCH", f"/api/sessions/{enc}", {"archived": True}, token=tok)
        self.assertEqual(code, 200)
        self.assertTrue(body["archived"])
        self.assertTrue(body["status"]["archived"])

        cfg = _read_json(self.config_path)
        self.assertIn(cid, cfg.get("archived_ids") or [])

        code2, body2 = self._req("PATCH", f"/api/sessions/{enc}", {"archived": False}, token=tok)
        self.assertEqual(code2, 200)
        self.assertFalse(body2["archived"])

    def test_patch_validation_errors_and_demo_mode(self):
        cid = self._seed_harness("beta-val", role="beta", project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")

        self.assertEqual(self._req("PATCH", f"/api/sessions/{enc}", {})[0], 400)
        self.assertEqual(self._req("PATCH", f"/api/sessions/{enc}", {"bogus": 1})[0], 400)
        self.assertEqual(self._req("PATCH", f"/api/sessions/{enc}", {"model": "not-a-real-model-xyz"})[0], 400)
        self.assertEqual(self._req("PATCH", f"/api/sessions/{enc}", {"effort": "ludicrous"})[0], 400)
        self.assertEqual(self._req("PATCH", f"/api/sessions/{enc}", {"archived": "yes"})[0], 400)

        with mock.patch.object(_server, "DEMO_MODE", True):
            self.assertEqual(self._req("PATCH", f"/api/sessions/{enc}", {"archived": True})[0], 403)

    def test_patch_and_archive_fencing_and_pup_sibling_guard(self):
        cid_a1 = self._seed_harness("beta-a1", role="beta", project_id=self.pid_a)
        cid_pup_a = self._seed_harness("pup-a1", role="pup", project_id=self.pid_a)
        cid_b1 = self._seed_harness("beta-b1", role="beta", project_id=self.pid_b)

        tok_beta_a = self._tok(cid_a1, "beta", self.pid_a)
        tok_pup_a = self._tok(cid_pup_a, "pup", self.pid_a)

        enc_a1 = urllib.parse.quote(cid_a1, safe="")
        enc_pup_a = urllib.parse.quote(cid_pup_a, safe="")
        enc_b1 = urllib.parse.quote(cid_b1, safe="")

        # Cross-project denied on PATCH and /archive.
        code, body = self._req("PATCH", f"/api/sessions/{enc_b1}", {"archived": True}, token=tok_beta_a)
        self.assertEqual(code, 403)
        self.assertEqual(body.get("code"), "cross_project_denied")

        code_ar, body_ar = self._req("POST", f"/api/sessions/{enc_b1}/archive", {"archived": True}, token=tok_beta_a)
        self.assertEqual(code_ar, 403)
        self.assertEqual(body_ar.get("code"), "cross_project_denied")

        # Pup CANNOT mutate sibling session in the same project.
        code_ps, body_ps = self._req("PATCH", f"/api/sessions/{enc_a1}", {"title": "Hijack"}, token=tok_pup_a)
        self.assertEqual(code_ps, 403)
        self.assertEqual(body_ps.get("code"), "pup_mutation_denied")

        code_pa, body_pa = self._req("POST", f"/api/sessions/{enc_a1}/archive", {"archived": True}, token=tok_pup_a)
        self.assertEqual(code_pa, 403)
        self.assertEqual(body_pa.get("code"), "pup_mutation_denied")

        # Pup CAN self-archive itself.
        code_self, body_self = self._req("PATCH", f"/api/sessions/{enc_pup_a}", {"archived": True}, token=tok_pup_a)
        self.assertEqual(code_self, 200)
        self.assertTrue(body_self["archived"])


class TestSessionClear(_SessionOpsBase):
    """3. POST /api/sessions/<id>/clear (rotate, in-place reset, busy, claude, fencing)."""

    def test_clear_rotatable_beta_triggers_fresh_shift_with_empty_body(self):
        cid = self._seed_harness("beta-rot-1", role="beta", project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")
        tok = self._tok(cid, "beta", self.pid_a)

        fake_rot = {
            "ok": True,
            "rotated": True,
            "old_id": cid,
            "new_id": "harness:beta-rot-2",
            "new_run_id": "beta-rot-2",
            "shift_number": 2,
        }
        with mock.patch.object(_server, "_rotate_harness_thread", return_value=fake_rot) as mock_rot:
            code, body = self._req("POST", f"/api/sessions/{enc}/clear", body=None, token=tok)
        self.assertEqual(code, 200)
        self.assertEqual(body["mode"], "rotate")
        self.assertEqual(body["new_id"], "harness:beta-rot-2")
        mock_rot.assert_called_once()

    def test_clear_pup_self_and_explicit_in_place_reset(self):
        cid = self._seed_harness("pup-clr-1", role="pup", session_id=CLAUDE_UUID_A, project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")
        tok = self._tok(cid, "pup", self.pid_a)

        code, body = self._req("POST", f"/api/sessions/{enc}/clear", {"note": "fresh start"}, token=tok)
        self.assertEqual(code, 200)
        self.assertEqual(body["mode"], "in_place_reset")
        self.assertTrue(body["cleared"])

        meta = _read_json(self.runs_dir / "pup-clr-1.meta.json")
        self.assertIsNone(meta["session_id"])
        self.assertIn(CLAUDE_UUID_A, meta.get("prior_session_ids") or [])

        ev_text = (self.runs_dir / "pup-clr-1.events.jsonl").read_text(encoding="utf-8")
        self.assertIn("harness_clear", ev_text)

    def test_clear_busy_session_returns_409(self):
        cid = self._seed_harness("beta-busy-clr", role="beta", project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")
        with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
            code, body = self._req("POST", f"/api/sessions/{enc}/clear", {})
        self.assertEqual(code, 409)
        self.assertEqual(body.get("code"), "session_busy")

    def test_clear_claude_prefers_warm_and_checks_auth_when_cold(self):
        cid = self._seed_claude("proj_a", f"{CLAUDE_UUID_A}.jsonl", session_id=CLAUDE_UUID_A, project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")

        # Cold + logged out -> 401 auth_required.
        with mock.patch.object(
            _session_ops,
            "check_claude_cli_auth",
            return_value={"ok": False, "authenticated": False, "code": "auth_required", "error": "Logged out"},
        ):
            code_unauth, body_unauth = self._req("POST", f"/api/sessions/{enc}/clear", {})
        self.assertEqual(code_unauth, 401)
        self.assertEqual(body_unauth.get("code"), "auth_required")

        # Authenticated + warm_sessions_enabled -> sends /clear through _WARM_POOL.
        with (
            mock.patch.object(_session_ops, "check_claude_cli_auth", return_value={"ok": True, "authenticated": True}),
            mock.patch.object(_server._WARM_POOL, "send_message") as mock_send,
            mock.patch.object(_server, "_spawn_claude_reply") as mock_cold,
        ):
            code_ok, body_ok = self._req("POST", f"/api/sessions/{enc}/clear", {})
        self.assertEqual(code_ok, 202)
        self.assertEqual(body_ok["mode"], "native_slash_clear")
        self.assertTrue(body_ok["warm"])
        mock_send.assert_called_once()
        mock_cold.assert_not_called()

    def test_clear_fencing_and_pup_sibling_guard(self):
        cid_a = self._seed_harness("beta-clr-a", role="beta", project_id=self.pid_a)
        cid_pup_a = self._seed_harness("pup-clr-a", role="pup", project_id=self.pid_a)
        cid_b = self._seed_harness("beta-clr-b", role="beta", project_id=self.pid_b)

        tok_beta_a = self._tok(cid_a, "beta", self.pid_a)
        tok_pup_a = self._tok(cid_pup_a, "pup", self.pid_a)

        code_x, body_x = self._req(
            "POST", f"/api/sessions/{urllib.parse.quote(cid_b, safe='')}/clear", {}, token=tok_beta_a
        )
        self.assertEqual(code_x, 403)
        self.assertEqual(body_x.get("code"), "cross_project_denied")

        code_p, body_p = self._req(
            "POST", f"/api/sessions/{urllib.parse.quote(cid_a, safe='')}/clear", {}, token=tok_pup_a
        )
        self.assertEqual(code_p, 403)
        self.assertEqual(body_p.get("code"), "pup_mutation_denied")


class TestSessionSearch(_SessionOpsBase):
    """4. GET /api/sessions/search?q=... with strict project fencing."""

    def test_search_fts_metadata_and_strict_project_isolation(self):
        cid_a = self._seed_harness(
            "beta-srch-a",
            role="beta",
            project_id=self.pid_a,
            label="A-Search",
            assistant_text="Found nebula_token_alpha and shared_beacon_word in logs.",
        )
        cid_b = self._seed_harness(
            "beta-srch-b",
            role="beta",
            project_id=self.pid_b,
            label="B-Search",
            assistant_text="Found quasar_token_beta and shared_beacon_word in logs.",
        )
        cid_title_a = self._seed_harness(
            "beta-title-a",
            role="beta",
            project_id=self.pid_a,
            label="OrchidReleasePlan",
            assistant_text="",
        )
        tok_beta_a = self._tok(cid_a, "beta", self.pid_a)
        tok_alpha_a = self._tok("harness:alpha-srch-a", "alpha", self.pid_a)

        # Empty q -> 200 with empty results.
        code_e, body_e = self._req("GET", "/api/sessions/search?q=", token=tok_beta_a)
        self.assertEqual(code_e, 200)
        self.assertEqual(body_e["results"], [])

        # Agent in Project A searching shared word sees ONLY Project A (zero Project B leakage).
        for tok in (tok_beta_a, tok_alpha_a):
            code_s, body_s = self._req("GET", "/api/sessions/search?q=shared_beacon_word", token=tok)
            self.assertEqual(code_s, 200)
            sids = [r["session_id"] for r in body_s["results"]]
            self.assertIn(cid_a, sids)
            self.assertNotIn(cid_b, sids)

            # Term unique to Project B returns 0 hits for Project A caller.
            code_b, body_b = self._req("GET", "/api/sessions/search?q=quasar_token_beta", token=tok)
            self.assertEqual(code_b, 200)
            self.assertEqual(body_b["results"], [])

            # Explicit cross-project ?project_id=proj_b returns 403 cross_project_denied.
            code_f, body_f = self._req(
                "GET", f"/api/sessions/search?q=shared_beacon_word&project_id={self.pid_b}", token=tok
            )
            self.assertEqual(code_f, 403)
            self.assertEqual(body_f.get("code"), "cross_project_denied")

        # Metadata fallback matches display title even with empty transcript.
        code_m, body_m = self._req("GET", "/api/sessions/search?q=OrchidReleasePlan", token=tok_beta_a)
        self.assertEqual(code_m, 200)
        self.assertIn(cid_title_a, [r["session_id"] for r in body_m["results"]])

        # Human sees both projects and can filter by project_id.
        code_h, body_h = self._req("GET", "/api/sessions/search?q=shared_beacon_word")
        self.assertEqual(code_h, 200)
        human_sids = {r["session_id"] for r in body_h["results"]}
        self.assertEqual(human_sids, {cid_a, cid_b})

        code_hf, body_hf = self._req("GET", f"/api/sessions/search?q=shared_beacon_word&project_id={self.pid_b}")
        self.assertEqual(code_hf, 200)
        self.assertEqual([r["session_id"] for r in body_hf["results"]], [cid_b])


class TestWarmMessagingAndAuthPreflight(_SessionOpsBase):
    """5. Warm pool preference, busy-race protection & Claude CLI auth preflight."""

    def test_reply_prefers_warm_pool_over_cold_spawn(self):
        cid_h = self._seed_harness("beta-warm-h", role="beta", model="deepseek", project_id=self.pid_a)
        cid_c = self._seed_claude("proj_a", f"{CLAUDE_UUID_A}.jsonl", session_id=CLAUDE_UUID_A, project_id=self.pid_a)

        with (
            mock.patch.object(_providers, "resolve_execution_route", return_value=CCR_ROUTE),
            mock.patch.object(_session_ops, "check_claude_cli_auth", return_value={"ok": True, "authenticated": True}),
            mock.patch.object(_server._WARM_POOL, "send_message") as mock_warm,
            mock.patch.object(_server, "_launch_worker") as mock_cold_h,
            mock.patch.object(_server, "_spawn_claude_reply") as mock_cold_c,
        ):
            c1, b1 = self._req(
                "POST", f"/api/sessions/{urllib.parse.quote(cid_h, safe='')}/reply", {"message": "Ping harness"}
            )
            c2, b2 = self._req(
                "POST", f"/api/sessions/{urllib.parse.quote(cid_c, safe='')}/reply", {"message": "Ping claude"}
            )
        self.assertEqual(c1, 202)
        self.assertTrue(b1["warm"])
        self.assertEqual(c2, 202)
        self.assertTrue(b2["warm"])
        self.assertEqual(mock_warm.call_count, 2)
        mock_cold_h.assert_not_called()
        mock_cold_c.assert_not_called()

    def test_bridge_delivery_prefers_warm_and_never_cold_spawns_when_busy(self):
        cid_h = self._seed_harness("beta-brg-h", role="beta", model="deepseek", project_id=self.pid_a)
        cid_c = self._seed_claude("proj_a", f"{CLAUDE_UUID_A}.jsonl", session_id=CLAUDE_UUID_A, project_id=self.pid_a)

        with (
            mock.patch.object(_providers, "resolve_execution_route", return_value=CCR_ROUTE),
            mock.patch.object(_session_ops, "check_claude_cli_auth", return_value={"ok": True, "authenticated": True}),
            mock.patch.object(_server._WARM_POOL, "send_message", side_effect=RuntimeError("session is already busy")),
            mock.patch.object(_server, "_launch_worker") as mock_cold_h,
            mock.patch.object(_server, "_spawn_claude_reply") as mock_cold_c,
        ):
            ok_h, err_h = _server._deliver_bridge_message_to_thread(cid_h, "Hello busy harness")
            ok_c, err_c = _server._deliver_bridge_message_to_thread(cid_c, "Hello busy claude")

        self.assertFalse(ok_h)
        self.assertIn("busy", err_h)
        self.assertFalse(ok_c)
        self.assertIn("busy", err_c)
        mock_cold_h.assert_not_called()
        mock_cold_c.assert_not_called()

    def test_bridge_delivery_cold_harness_busy_never_spawns_second_worker(self):
        """Cold-spawn harness busy race: a busy harness never gets a second `_launch_worker`."""
        cid_h = self._seed_harness(
            "beta-brg-busy", role="beta", model="deepseek", status="running", project_id=self.pid_a
        )
        with (
            mock.patch.object(
                _server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": False}
            ),
            mock.patch.object(_server, "_pid_alive", return_value=True),
            mock.patch.object(_server, "_is_session_busy", return_value=True) as mock_busy,
            mock.patch.object(_providers, "resolve_execution_route", return_value=CCR_ROUTE),
            mock.patch.object(_server, "_launch_worker") as mock_cold_h,
        ):
            ok, err = _server._deliver_bridge_message_to_thread(cid_h, "Hello cold-busy harness")

        self.assertFalse(ok)
        self.assertEqual(err, "session is already busy")
        mock_busy.assert_called_once()
        mock_cold_h.assert_not_called()

    def test_cold_claude_active_pid_returns_409_session_busy(self):
        cid_c = self._seed_claude("proj_a", f"{CLAUDE_UUID_A}.jsonl", session_id=CLAUDE_UUID_A, project_id=self.pid_a)
        _server._ACTIVE_CLAUDE_PROCS[cid_c] = 987654
        with (
            mock.patch.object(_server._WARM_POOL, "is_warm", return_value=False),
            mock.patch.object(_server, "_pid_alive", return_value=True),
        ):
            code, body = self._req(
                "POST", f"/api/sessions/{urllib.parse.quote(cid_c, safe='')}/reply", {"message": "Don't race"}
            )
        self.assertEqual(code, 409)
        self.assertEqual(body.get("code"), "session_busy")

    def test_check_claude_cli_auth_unit_cases_and_cache(self):
        _session_ops.reset_claude_auth_cache()

        # 1. JSON loggedIn=true -> ok & cached.
        ok_proc = subprocess.CompletedProcess(
            ["claude", "auth", "status"], 0, stdout='{"loggedIn": true, "authMethod": "claude.ai"}\n', stderr=""
        )
        with (
            mock.patch.object(_server, "_find_claude_exe", return_value="claude"),
            mock.patch.object(subprocess, "run", return_value=ok_proc) as mock_run,
        ):
            res1 = _session_ops.check_claude_cli_auth(srv=_server)
            res2 = _session_ops.check_claude_cli_auth(srv=_server)
        self.assertTrue(res1["ok"])
        self.assertTrue(res1["authenticated"])
        self.assertEqual(res2, res1)
        self.assertEqual(mock_run.call_count, 1)  # cached!

        # 2. JSON loggedIn=false -> auth_required.
        _session_ops.reset_claude_auth_cache()
        out_proc = subprocess.CompletedProcess(
            ["claude", "auth", "status"], 1, stdout='{"loggedIn": false}\n', stderr=""
        )
        with (
            mock.patch.object(_server, "_find_claude_exe", return_value="claude"),
            mock.patch.object(subprocess, "run", return_value=out_proc),
        ):
            res_out = _session_ops.check_claude_cli_auth(srv=_server)
        self.assertFalse(res_out["ok"])
        self.assertEqual(res_out["code"], "auth_required")

        # 3. Non-JSON logged-out stderr -> auth_required.
        _session_ops.reset_claude_auth_cache()
        txt_proc = subprocess.CompletedProcess(
            ["claude", "auth", "status"], 1, stdout="", stderr="Error: not logged in. Please log in."
        )
        with (
            mock.patch.object(_server, "_find_claude_exe", return_value="claude"),
            mock.patch.object(subprocess, "run", return_value=txt_proc),
        ):
            res_txt = _session_ops.check_claude_cli_auth(srv=_server)
        self.assertFalse(res_txt["ok"])
        self.assertEqual(res_txt["code"], "auth_required")

        # 4. FileNotFoundError -> auth_required.
        _session_ops.reset_claude_auth_cache()
        with (
            mock.patch.object(_server, "_find_claude_exe", return_value="claude"),
            mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("no claude")),
        ):
            res_fnf = _session_ops.check_claude_cli_auth(srv=_server)
        self.assertFalse(res_fnf["ok"])
        self.assertEqual(res_fnf["code"], "auth_required")

        # 5. TimeoutExpired -> non-blocking ok=True and NOT cached.
        _session_ops.reset_claude_auth_cache()
        with (
            mock.patch.object(_server, "_find_claude_exe", return_value="claude"),
            mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(["claude"], 5.0)) as mock_t,
        ):
            res_t1 = _session_ops.check_claude_cli_auth(srv=_server)
            res_t2 = _session_ops.check_claude_cli_auth(srv=_server)
        self.assertTrue(res_t1["ok"])
        self.assertIsNone(res_t1["authenticated"])
        self.assertEqual(mock_t.call_count, 2)  # uncached!

        # 6. is_auth_error_text helper.
        self.assertTrue(_session_ops.is_auth_error_text("OAuth token has expired, please log in"))
        self.assertFalse(_session_ops.is_auth_error_text("All 42 unit tests passed"))

    def test_logged_out_auth_result_is_not_cached(self):
        """A logged-out preflight is never cached: `claude auth login` takes effect immediately."""
        _session_ops.reset_claude_auth_cache()
        out_proc = subprocess.CompletedProcess(
            ["claude", "auth", "status"], 1, stdout='{"loggedIn": false}\n', stderr=""
        )
        ok_proc = subprocess.CompletedProcess(
            ["claude", "auth", "status"], 0, stdout='{"loggedIn": true, "authMethod": "claude.ai"}\n', stderr=""
        )
        with (
            mock.patch.object(_server, "_find_claude_exe", return_value="claude"),
            mock.patch.object(subprocess, "run", side_effect=[out_proc, ok_proc]) as mock_run,
        ):
            res1 = _session_ops.check_claude_cli_auth(srv=_server)
            self.assertFalse(res1["ok"])
            self.assertEqual(res1["code"], "auth_required")
            # No 30s stale cache: the very next preflight re-probes and sees the login.
            res2 = _session_ops.check_claude_cli_auth(srv=_server)
        self.assertEqual(mock_run.call_count, 2)  # re-probed, not served from cache!
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["authenticated"])

    def test_reply_and_bridge_surface_auth_required_and_skip_when_warm(self):
        cid_c = self._seed_claude("proj_a", f"{CLAUDE_UUID_A}.jsonl", session_id=CLAUDE_UUID_A, project_id=self.pid_a)
        cid_h = self._seed_harness("beta-ccli", role="beta", model="claude-sonnet", project_id=self.pid_a)

        logged_out = {
            "ok": False,
            "authenticated": False,
            "code": "auth_required",
            "error": "Claude CLI is logged out. Run `claude auth login`.",
            "action": "Run `claude auth login`",
        }
        with (
            mock.patch.object(_providers, "resolve_execution_route", return_value=CLAUDE_CLI_ROUTE),
            mock.patch.object(_session_ops, "check_claude_cli_auth", return_value=logged_out),
        ):
            c1, b1 = self._req(
                "POST", f"/api/sessions/{urllib.parse.quote(cid_c, safe='')}/reply", {"message": "Resume claude"}
            )
            c2, b2 = self._req(
                "POST", f"/api/sessions/{urllib.parse.quote(cid_h, safe='')}/reply", {"message": "Resume harness claude"}
            )
            ok_b, err_b = _server._deliver_bridge_message_to_thread(cid_c, "Bridge ping")

        self.assertEqual(c1, 401)
        self.assertEqual(b1.get("code"), "auth_required")
        self.assertIn("claude auth login", b1.get("action", ""))
        self.assertEqual(c2, 401)
        self.assertEqual(b2.get("code"), "auth_required")
        self.assertFalse(ok_b)
        self.assertTrue(err_b.startswith("auth_required:"))

        # Already warm in _WARM_POOL -> skips preflight and succeeds!
        with (
            mock.patch.object(_server._WARM_POOL, "is_warm", return_value=True),
            mock.patch.object(_session_ops, "check_claude_cli_auth", side_effect=AssertionError("must skip when warm")),
            mock.patch.object(_server._WARM_POOL, "send_message") as mock_send,
        ):
            cw, bw = self._req(
                "POST", f"/api/sessions/{urllib.parse.quote(cid_c, safe='')}/reply", {"message": "Already warm!"}
            )
        self.assertEqual(cw, 202)
        self.assertTrue(bw["warm"])
        mock_send.assert_called_once()


class TestNotifyWhenIdle(_SessionOpsBase):
    """6. notify_when_idle + single structured [Session Idle] callback delivery."""

    def test_reply_notify_when_idle_defaults_and_validation(self):
        cid_caller = self._seed_harness("beta-caller", role="beta", project_id=self.pid_a)
        cid_target = self._seed_harness("beta-target", role="beta", project_id=self.pid_a)
        cid_other = self._seed_harness("beta-other-b", role="beta", project_id=self.pid_b)
        tok_caller = self._tok(cid_caller, "beta", self.pid_a)
        enc_target = urllib.parse.quote(cid_target, safe="")

        with (
            mock.patch.object(_providers, "resolve_execution_route", return_value=CCR_ROUTE),
            mock.patch.object(_server._WARM_POOL, "send_message"),
        ):
            # Agent defaults notify_target_thread_id to caller.thread_id.
            c_ok, b_ok = self._req(
                "POST",
                f"/api/sessions/{enc_target}/reply",
                {"message": "Run tests", "notify_when_idle": True},
                token=tok_caller,
            )
            self.assertEqual(c_ok, 202)
            self.assertTrue(b_ok.get("notify_when_idle"))
            self.assertEqual(b_ok.get("notify_target_thread_id"), cid_caller)
            self.assertTrue(_session_ops.has_idle_waiters(cid_target))

            # Non-bool notify_when_idle -> 400.
            self.assertEqual(
                self._req("POST", f"/api/sessions/{enc_target}/reply", {"message": "hi", "notify_when_idle": "yes"})[0],
                400,
            )
            # Human without notify_target_thread_id -> 400.
            self.assertEqual(
                self._req("POST", f"/api/sessions/{enc_target}/reply", {"message": "hi", "notify_when_idle": True})[0],
                400,
            )
            # Self-notification -> 400.
            self.assertEqual(
                self._req(
                    "POST",
                    f"/api/sessions/{enc_target}/reply",
                    {"message": "hi", "notify_when_idle": True, "notify_target_thread_id": cid_target},
                )[0],
                400,
            )
            # Cross-project notify_target_thread_id -> 403 cross_project_denied.
            c_x, b_x = self._req(
                "POST",
                f"/api/sessions/{enc_target}/reply",
                {"message": "hi", "notify_when_idle": True, "notify_target_thread_id": cid_other},
                token=tok_caller,
            )
            self.assertEqual(c_x, 403)
            self.assertEqual(b_x.get("code"), "cross_project_denied")

    def test_idle_callback_immediate_one_shot_and_busy_queue_drain(self):
        cid_caller = self._seed_harness("alpha-waiter", role="alpha", project_id=self.pid_a)
        cid_target = self._seed_harness(
            "beta-worker",
            role="beta",
            project_id=self.pid_a,
            label="Worker Beta",
            assistant_text="Completed migration cleanly.",
        )
        tok_caller = self._tok(cid_caller, "alpha", self.pid_a)

        with (
            mock.patch.object(_providers, "resolve_execution_route", return_value=CCR_ROUTE),
            mock.patch.object(_server._WARM_POOL, "send_message"),
        ):
            code, _ = self._req(
                "POST",
                f"/api/sessions/{urllib.parse.quote(cid_target, safe='')}/reply",
                {"message": "Do work", "notify_when_idle": True},
                token=tok_caller,
            )
        self.assertEqual(code, 202)

        delivered = []

        def _fake_deliver(parent_id, message_text, *, sender="beta_callback"):
            delivered.append((parent_id, message_text, sender))
            return True, ""

        with (
            mock.patch.object(_server, "_is_session_busy", return_value=False),
            mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver),
        ):
            res1 = _session_ops.fire_idle_waiters(cid_target, status_override="done", srv=_server)
            res2 = _session_ops.fire_idle_waiters(cid_target, status_override="done", srv=_server)

        self.assertEqual(res1["fired"], 1)
        self.assertEqual(res2["fired"], 0)  # strictly one-shot!
        self.assertEqual(len(delivered), 1)
        pid, msg, sender = delivered[0]
        self.assertEqual(pid, cid_caller)
        self.assertEqual(sender, "beta_callback")
        self.assertTrue(msg.startswith("[Session Idle]"))
        self.assertIn("Completed migration cleanly", msg)

        # Now test busy-caller non-blocking queuing + deferred drain.
        delivered.clear()
        _session_ops.register_idle_waiter(cid_target, cid_caller, caller_thread_id=cid_caller, turn_seq=2)
        with (
            mock.patch.object(_server, "_is_session_busy", return_value=True),
            mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver),
        ):
            _session_ops.fire_idle_waiters(cid_target, status_override="done", srv=_server)
            self.assertEqual(len(delivered), 0)  # queued, not delivered while busy!
            self.assertEqual(len(_server._PARENT_WAKE_QUEUES.get(cid_caller) or ()), 1)

        with (
            mock.patch.object(_server, "_is_session_busy", return_value=False),
            mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver),
        ):
            dres = _server._drain_parent_callback_queue(cid_caller)
        self.assertEqual(dres["drained"], 1)
        self.assertEqual(len(delivered), 1)
        self.assertTrue(delivered[0][1].startswith("[Session Idle]"))

    def test_poll_idle_waiters_and_anti_double_wake_disarm(self):
        cid_alpha = self._seed_harness("alpha-parent", role="alpha", project_id=self.pid_a)
        cid_child = self._seed_harness(
            "beta-child", role="beta", project_id=self.pid_a, parent_id=cid_alpha
        )
        tok_alpha = self._tok(cid_alpha, "alpha", self.pid_a)

        with (
            mock.patch.object(_providers, "resolve_execution_route", return_value=CCR_ROUTE),
            mock.patch.object(_server._WARM_POOL, "send_message"),
        ):
            code, _ = self._req(
                "POST",
                f"/api/sessions/{urllib.parse.quote(cid_child, safe='')}/reply",
                {"message": "Finish card", "notify_when_idle": True},
                token=tok_alpha,
            )
        self.assertEqual(code, 202)
        # Child's notify_armed is disarmed so Alpha gets ONE [Session Idle], not two wakes.
        child_meta = _read_json(self.runs_dir / "beta-child.meta.json")
        self.assertFalse(child_meta.get("notify_armed"))

        # poll_idle_waiters skips while busy, fires once when idle.
        delivered = []
        with (
            mock.patch.object(_server, "_is_session_busy", side_effect=lambda sid, *a: sid == cid_child),
            mock.patch.object(
                _server, "_deliver_parent_callback_to_thread", side_effect=lambda p, m, **kw: (delivered.append(m) or True, "")
            ),
        ):
            r_busy = _session_ops.poll_idle_waiters(srv=_server)
        self.assertEqual(r_busy["fired"], 0)
        self.assertTrue(_session_ops.has_idle_waiters(cid_child))

        with (
            mock.patch.object(_server, "_is_session_busy", return_value=False),
            mock.patch.object(
                _server, "_deliver_parent_callback_to_thread", side_effect=lambda p, m, **kw: (delivered.append(m) or True, "")
            ),
        ):
            r_idle = _session_ops.poll_idle_waiters(srv=_server)
        self.assertEqual(r_idle["fired"], 1)
        self.assertEqual(len(delivered), 1)
        self.assertTrue(delivered[0].startswith("[Session Idle]"))

    def test_poll_idle_waiters_does_not_fire_prematurely_and_stopped_callback_label(self):
        cid_caller = self._seed_harness("beta-watch-a", role="beta", project_id=self.pid_a)
        cid_target = self._seed_harness("beta-cold-a", role="beta", project_id=self.pid_a, label="Cold Beta")

        # Freshly registered waiter has NOT been observed busy yet -> poll must NOT fire prematurely!
        _session_ops.register_idle_waiter(cid_target, cid_caller, caller_thread_id=cid_caller, turn_seq=1)
        delivered = []
        with (
            mock.patch.object(_server, "_is_session_busy", return_value=False),
            mock.patch.object(
                _server,
                "_deliver_parent_callback_to_thread",
                side_effect=lambda p, m, **kw: (delivered.append(m) or True, ""),
            ),
        ):
            r_early = _session_ops.poll_idle_waiters(srv=_server)
        self.assertEqual(r_early["fired"], 0)
        self.assertEqual(len(delivered), 0)
        self.assertTrue(_session_ops.has_idle_waiters(cid_target))

        # Once target is observed busy, then transitions to idle -> fires exactly once!
        with (
            mock.patch.object(_server, "_is_session_busy", return_value=True),
            mock.patch.object(
                _server,
                "_deliver_parent_callback_to_thread",
                side_effect=lambda p, m, **kw: (delivered.append(m) or True, ""),
            ),
        ):
            self.assertEqual(_session_ops.poll_idle_waiters(srv=_server)["fired"], 0)
        with (
            mock.patch.object(_server, "_is_session_busy", return_value=False),
            mock.patch.object(
                _server,
                "_deliver_parent_callback_to_thread",
                side_effect=lambda p, m, **kw: (delivered.append(m) or True, ""),
            ),
        ):
            r_done = _session_ops.poll_idle_waiters(srv=_server)
        self.assertEqual(r_done["fired"], 1)
        self.assertEqual(len(delivered), 1)
        self.assertTrue(delivered[0].startswith("[Session Idle]"))

        # Stopped status uses [Session Stopped] header instead of [Session Idle].
        stop_msg = _session_ops.format_session_idle_callback(
            {"id": cid_target, "display_title": "Cold Beta", "role": "beta", "model": "deepseek"},
            status_override="stopped",
        )
        self.assertTrue(stop_msg.startswith("[Session Stopped]"))

    def test_unassigned_alpha_cannot_route_notify_or_read_project_sessions(self):
        cid_unassigned = self._seed_harness("alpha-free", role="alpha", project_id=None)
        cid_a = self._seed_harness("beta-proj-a", role="beta", project_id=self.pid_a)
        cid_b = self._seed_harness("beta-proj-b", role="beta", project_id=self.pid_b)
        tok_free_alpha = self._tok(cid_unassigned, "alpha", "")

        # Cannot read a project-assigned session's status.
        st_s, body_s = self._req("GET", f"/api/sessions/{urllib.parse.quote(cid_a, safe='')}/status", token=tok_free_alpha)
        self.assertEqual(st_s, 403)
        self.assertEqual(body_s.get("code"), "cross_project_denied")

        # Cannot search inside a project via ?project_id=.
        st_q, body_q = self._req("GET", f"/api/sessions/search?q=foo&project_id={self.pid_a}", token=tok_free_alpha)
        self.assertEqual(st_q, 403)
        self.assertEqual(body_q.get("code"), "cross_project_denied")

        # Cannot route notify_target_thread_id into a project-assigned thread.
        cid_free_target = self._seed_harness("beta-free", role="beta", project_id=None)
        st_r, body_r = self._req(
            "POST",
            f"/api/sessions/{urllib.parse.quote(cid_free_target, safe='')}/reply",
            {"message": "hi", "notify_when_idle": True, "notify_target_thread_id": cid_b},
            token=tok_free_alpha,
        )
        self.assertEqual(st_r, 403)
        self.assertEqual(body_r.get("code"), "cross_project_denied")

    def test_batch_archive_pin_and_alias_ids_enforce_fencing(self):
        cid_a = self._seed_harness("beta-af-1", role="beta", project_id=self.pid_a)
        cid_pup_a = self._seed_harness("pup-af-1", role="pup", project_id=self.pid_a)
        cid_b = self._seed_harness("beta-bf-1", role="beta", project_id=self.pid_b)
        tok_beta_a = self._tok(cid_a, "beta", self.pid_a)
        tok_pup_a = self._tok(cid_pup_a, "pup", self.pid_a)

        # Batch archive: cross-project denied; Pup sibling denied; Human succeeds.
        st_bx, b_bx = self._req("POST", "/api/sessions/archive", {"ids": [cid_b], "archived": True}, token=tok_pup_a)
        self.assertEqual(st_bx, 403)
        self.assertEqual(b_bx.get("code"), "cross_project_denied")

        st_bs, b_bs = self._req("POST", "/api/sessions/archive", {"ids": [cid_a], "archived": True}, token=tok_pup_a)
        self.assertEqual(st_bs, 403)
        self.assertEqual(b_bs.get("code"), "pup_mutation_denied")

        st_bh, _ = self._req("POST", "/api/sessions/archive", {"ids": [cid_b], "archived": True})
        self.assertEqual(st_bh, 200)

        # Pin: cross-project denied; Human succeeds.
        st_px, b_px = self._req(
            "POST", f"/api/sessions/{urllib.parse.quote(cid_b, safe='')}/pin", {"pinned": True}, token=tok_beta_a
        )
        self.assertEqual(st_px, 403)
        self.assertEqual(b_px.get("code"), "cross_project_denied")

        st_ph, _ = self._req("POST", f"/api/sessions/{urllib.parse.quote(cid_b, safe='')}/pin", {"pinned": True})
        self.assertEqual(st_ph, 200)

        # alias_ids smuggling on /archive & /pin: cross-project & Pup-sibling denied!
        st_ax, b_ax = self._req(
            "POST",
            f"/api/sessions/{urllib.parse.quote(cid_a, safe='')}/archive",
            {"archived": True, "alias_ids": [cid_b]},
            token=tok_beta_a,
        )
        self.assertEqual(st_ax, 403)
        self.assertEqual(b_ax.get("code"), "cross_project_denied")

        st_ap, b_ap = self._req(
            "POST",
            f"/api/sessions/{urllib.parse.quote(cid_pup_a, safe='')}/archive",
            {"archived": True, "alias_ids": [cid_a]},
            token=tok_pup_a,
        )
        self.assertEqual(st_ap, 403)
        self.assertEqual(b_ap.get("code"), "pup_mutation_denied")

        st_pp, b_pp = self._req(
            "POST",
            f"/api/sessions/{urllib.parse.quote(cid_a, safe='')}/pin",
            {"pinned": True, "alias_ids": [cid_b]},
            token=tok_beta_a,
        )
        self.assertEqual(st_pp, 403)
        self.assertEqual(b_pp.get("code"), "cross_project_denied")

    def test_demo_mode_status_enforces_fencing(self):
        tok_beta_a = self._tok("harness:beta-demo-a", "beta", self.pid_a)
        with mock.patch.object(_server, "DEMO_MODE", True):
            demo_id = _server._demo_data.DEMO_SESSIONS[0]["id"]
            enc = urllib.parse.quote(demo_id, safe="")
            self.assertEqual(self._req("GET", f"/api/sessions/{enc}/status")[0], 200)
            st_a, b_a = self._req("GET", f"/api/sessions/{enc}/status", token=tok_beta_a)
            self.assertEqual(st_a, 403)
            self.assertEqual(b_a.get("code"), "cross_project_denied")

    def test_unauthenticated_thread_id_header_cannot_mutate_sessions(self):
        cid_beta = self._seed_harness("beta-hdr-1", role="beta", project_id=self.pid_a)
        cid_pup = self._seed_harness("pup-hdr-1", role="pup", project_id=self.pid_a)
        spoof_headers = {"X-WolfeDen-Thread-Id": cid_beta}
        enc_pup = urllib.parse.quote(cid_pup, safe="")

        # Read-only status still allowed via X-WolfeDen-Thread-Id fallback within same project.
        self.assertEqual(self._req("GET", f"/api/sessions/{enc_pup}/status", headers=spoof_headers)[0], 200)

        # ALL mutating session ops require an authenticated Bearer token -> 401 auth_token_required!
        for method, path, payload in (
            ("PATCH", f"/api/sessions/{enc_pup}", {"archived": True}),
            ("POST", f"/api/sessions/{enc_pup}/clear", {}),
            ("POST", f"/api/sessions/{enc_pup}/archive", {"archived": True}),
            ("POST", f"/api/sessions/{enc_pup}/pin", {"pinned": True}),
            ("POST", "/api/sessions/archive", {"ids": [cid_pup], "archived": True}),
        ):
            st, body = self._req(method, path, payload, headers=spoof_headers)
            self.assertEqual(st, 401, f"{method} {path} should require Bearer token, got {st}: {body}")
            self.assertEqual(body.get("code"), "auth_token_required")

    def test_cold_claude_reply_fires_idle_callback_promptly_on_popen_exit(self):
        cid_alpha = self._seed_harness("alpha-cold-waiter", role="alpha", project_id=self.pid_a)
        cid_claude = self._seed_claude(
            "proj_a",
            "cold-watch.jsonl",
            session_id="cccccccc-1111-2222-3333-444444444444",
            project_id=self.pid_a,
        )
        tok_alpha = self._tok(cid_alpha, "alpha", self.pid_a)
        _write_json(self.config_path, {"warm_sessions_enabled": False})

        delivered = []
        done_ev = threading.Event()

        def _fake_deliver(parent_id, message_text, *, sender="beta_callback"):
            delivered.append((parent_id, message_text, sender))
            done_ev.set()
            return True, ""

        def _fake_spawn(*_args, **_kwargs):
            return subprocess.Popen([sys.executable, "-c", "pass"])

        with (
            mock.patch.object(_server, "_spawn_claude_reply", side_effect=_fake_spawn),
            mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=_fake_deliver),
        ):
            enc = urllib.parse.quote(cid_claude, safe="")
            st, body = self._req(
                "POST",
                f"/api/sessions/{enc}/reply",
                {"message": "ping cold claude", "notify_when_idle": True},
                token=tok_alpha,
            )
            self.assertEqual(st, 202, body)
            self.assertTrue(body.get("notify_when_idle"))
            self.assertEqual(body.get("notify_target_thread_id"), cid_alpha)
            self.assertTrue(done_ev.wait(timeout=5.0), "cold claude exit watcher did not fire [Session Idle]")
            self.assertEqual(len(delivered), 1)
            self.assertEqual(delivered[0][0], cid_alpha)
            self.assertIn("[Session Idle]", delivered[0][1])
            self.assertFalse(_session_ops.has_idle_waiters(cid_claude))


class TestPupProjectInheritanceAndFencing(_SessionOpsBase):
    """8. Inheriting project_id from explicit parent links without weakening fencing."""

    def _write_raw_meta(self, run_id: str, meta: dict) -> str:
        cid = f"harness:{run_id}"
        payload = {
            "run_id": run_id,
            "label": run_id,
            "role": "pup",
            "model": "deepseek",
            "status": "blocked",
            "cwd": str(self.repo_a),
            "started_at": OLD_TS,
            "updated_at": OLD_TS,
            "finished_at": OLD_TS,
        }
        payload.update(meta)
        _write_json(self.runs_dir / f"{run_id}.meta.json", payload)
        (self.runs_dir / f"{run_id}.events.jsonl").write_text(
            json.dumps({"type": "result", "timestamp": OLD_TS, "result": "blocked on scope"}) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        return cid

    def test_beta_archives_and_inspects_legacy_pup_via_parent_session_id(self):
        cid_beta_a = self._seed_harness("beta-inh-a", role="beta", project_id=self.pid_a)
        cid_beta_b = self._seed_harness("beta-inh-b", role="beta", project_id=self.pid_b)
        cid_pup = self._write_raw_meta(
            "pup-legacy-no-pid",
            {"parent_session_id": cid_beta_a},
        )

        tok_a = self._tok(cid_beta_a, "beta", self.pid_a)
        tok_b = self._tok(cid_beta_b, "beta", self.pid_b)
        enc_pup = urllib.parse.quote(cid_pup, safe="")

        # Same-project Beta can inspect status, PR binding, and archive its legacy Pup.
        st_s, body_s = self._req("GET", f"/api/sessions/{enc_pup}/status", token=tok_a)
        self.assertEqual(st_s, 200, body_s)
        self.assertEqual(body_s.get("project_id"), self.pid_a)

        st_pr, body_pr = self._req("GET", f"/api/sessions/{enc_pup}/pr", token=tok_a)
        self.assertEqual(st_pr, 200, body_pr)

        st_a, body_a = self._req(
            "POST", f"/api/sessions/{enc_pup}/archive", {"archived": True}, token=tok_a
        )
        self.assertEqual(st_a, 200, body_a)
        self.assertTrue(body_a.get("archived"))

        # Cross-project Beta is still denied on status, PR binding, and archive.
        for method, path, payload in (
            ("GET", f"/api/sessions/{enc_pup}/status", None),
            ("GET", f"/api/sessions/{enc_pup}/pr", None),
            ("POST", f"/api/sessions/{enc_pup}/archive", {"archived": False}),
        ):
            st_x, body_x = self._req(method, path, payload, token=tok_b)
            self.assertEqual(st_x, 403, f"{method} {path}: {body_x}")
            self.assertEqual(body_x.get("code"), "cross_project_denied")

    def test_multihop_parent_inheritance_and_bare_or_local_refs(self):
        # Only the root Alpha has a thread_projects entry; Beta and Pup have none.
        cid_alpha = self._write_raw_meta("alpha-root-a", {"role": "alpha"})
        _projects.assign_thread_project(cid_alpha, self.pid_a)
        cid_beta = self._write_raw_meta(
            "beta-mid-a", {"role": "beta", "parent_id": "local_alpha-root-a"}
        )
        cid_pup = self._write_raw_meta(
            "pup-leaf-a", {"role": "pup", "parent_session_id": "beta-mid-a"}
        )
        # Rotated shift inherits via rotated_from when thread_projects lacks direct entry.
        cid_rot = self._write_raw_meta(
            "beta-rot-child", {"role": "beta", "rotated_from": cid_alpha}
        )

        self.assertEqual(_server._resolve_session_project_id(cid_beta), self.pid_a)
        self.assertEqual(_server._resolve_session_project_id(cid_pup), self.pid_a)
        self.assertEqual(_server._resolve_session_project_id(cid_rot), self.pid_a)

        # Authoritative identity also resolves inherited project_id for legacy Pups.
        tier, resolved_pid, _ = _server._resolve_thread_authoritative_identity(cid_pup)
        self.assertEqual(tier, "pup")
        self.assertEqual(resolved_pid, self.pid_a)

        tok_beta = self._tok(cid_beta, "beta", self.pid_a)
        enc_pup = urllib.parse.quote(cid_pup, safe="")
        st, body = self._req(
            "POST", f"/api/sessions/{enc_pup}/archive", {"archived": True}, token=tok_beta
        )
        self.assertEqual(st, 200, body)
        self.assertTrue(body.get("archived"))

    def test_explicit_project_id_detached_fallback_and_cycles_enforced(self):
        cid_beta_a = self._seed_harness("beta-guard-a", role="beta", project_id=self.pid_a)
        tok_a = self._tok(cid_beta_a, "beta", self.pid_a)

        # 1. Explicit project_id beats parent inheritance.
        cid_cross = self._write_raw_meta(
            "pup-explicit-b", {"project_id": self.pid_b, "parent_session_id": cid_beta_a}
        )
        self.assertEqual(_server._resolve_session_project_id(cid_cross), self.pid_b)
        st_c, body_c = self._req(
            "POST",
            f"/api/sessions/{urllib.parse.quote(cid_cross, safe='')}/archive",
            {"archived": True},
            token=tok_a,
        )
        self.assertEqual(st_c, 403, body_c)
        self.assertEqual(body_c.get("code"), "cross_project_denied")

        # 2. Detached session NEVER inherits parent project_id.
        cid_detached = self._write_raw_meta(
            "pup-detached", {"parent_detached": True, "parent_session_id": cid_beta_a}
        )
        self.assertEqual(_server._resolve_session_project_id(cid_detached), "")
        st_d, body_d = self._req(
            "POST",
            f"/api/sessions/{urllib.parse.quote(cid_detached, safe='')}/archive",
            {"archived": True},
            token=tok_a,
        )
        self.assertEqual(st_d, 403, body_d)
        self.assertEqual(body_d.get("code"), "cross_project_denied")

        # 3. Visual fallback parent_id NEVER grants inheritance.
        fallback_sess = {
            "id": "harness:pup-visual-fallback",
            "parent_id": cid_beta_a,
            "parent_is_fallback": True,
        }
        self.assertEqual(_server._resolve_session_project_id(fallback_sess), "")
        allowed, st_fb, body_fb = _session_ops.check_session_access(
            {"kind": "agent", "authenticated": True, "tier": "beta", "project_id": self.pid_a, "thread_id": cid_beta_a},
            fallback_sess,
            action="mutate",
            srv=_server,
        )
        self.assertFalse(allowed)
        self.assertEqual(st_fb, 403)
        self.assertEqual((body_fb or {}).get("code"), "cross_project_denied")

        # 4. Cyclic parent chains (A -> B -> A and self-loop) resolve cleanly to "".
        cid_cyc_a = self._write_raw_meta("pup-cyc-a", {"parent_session_id": "harness:pup-cyc-b"})
        cid_cyc_b = self._write_raw_meta("pup-cyc-b", {"parent_session_id": "harness:pup-cyc-a"})
        cid_self = self._write_raw_meta("pup-cyc-self", {"parent_session_id": "pup-cyc-self"})
        self.assertEqual(_server._resolve_session_project_id(cid_cyc_a), "")
        self.assertEqual(_server._resolve_session_project_id(cid_cyc_b), "")
        self.assertEqual(_server._resolve_session_project_id(cid_self), "")

        # 5. Malformed/traversal parent refs are ignored cleanly.
        cid_trav = self._write_raw_meta("pup-trav", {"parent_session_id": "../beta-guard-a"})
        self.assertEqual(_server._resolve_session_project_id(cid_trav), "")


class TestWolfedenSessionsSkill(unittest.TestCase):
    """7. Cross-provider validation for skills/wolfeden-sessions/SKILL.md."""

    def test_skill_format_and_sync_skills_validation(self):
        skill_path = ROOT / "skills" / "wolfeden-sessions" / "SKILL.md"
        self.assertTrue(skill_path.is_file(), "skills/wolfeden-sessions/SKILL.md must exist")
        raw = skill_path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "SKILL.md must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "SKILL.md must use LF line endings")
        text = raw.decode("utf-8")
        self.assertIn("name: wolfeden-sessions", text)
        for token in ("/status", "PATCH", "/clear", "/search", "notify_when_idle", "auth_required"):
            self.assertIn(token, text)

        spec = importlib.util.spec_from_file_location("sync_skills_sess_test", ROOT / "scripts" / "sync-skills.py")
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            res_sync = mod.sync_skills(
                repo_dir=ROOT,
                claude_home=td_path / ".claude",
                gemini_config=td_path / ".gemini" / "config",
                codex_home=td_path / ".codex",
                targets=["claude", "antigravity", "codex"],
                skill_filter="wolfeden-sessions",
                check_only=False,
            )
            self.assertTrue(res_sync["ok"], res_sync)
            res_chk = mod.sync_skills(
                repo_dir=ROOT,
                claude_home=td_path / ".claude",
                gemini_config=td_path / ".gemini" / "config",
                codex_home=td_path / ".codex",
                targets=["claude", "antigravity", "codex"],
                skill_filter="wolfeden-sessions",
                check_only=True,
            )
            self.assertTrue(res_chk["ok"], res_chk)


if __name__ == "__main__":
    unittest.main()
