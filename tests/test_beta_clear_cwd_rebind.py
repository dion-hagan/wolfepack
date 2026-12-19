#!/usr/bin/env python3
"""Hermetic test suite for Option (b) Reusable Named Betas: cwd rebind on /clear and PATCH.

Covers, end-to-end against a live hermetic WolfeDen HTTP server (stdlib-only, 100% hermetic):
1. ``POST /api/sessions/<id>/clear`` with ``{"cwd": ...}`` (plus optional
   ``display_title`` / ``label``): Fresh Shift rotation onto a project-fenced
   worktree, identity inheritance (display_title, role, project_id, parent_id,
   model, effort), ``role.local.md`` context injection from the NEW cwd into
   ``pending_compaction_summary``, cascade archiving of the old shift and of
   finished direct-child Pups, and title/label overrides.
2. /clear rejections: out-of-fence targets 403 ``outside_project_fence`` for an
   agent token and a human caller alike (fence checked before existence, so a
   missing outside path never leaks), invalid shapes 400 ``invalid_cwd``, and
   busy sessions 409 ``session_busy`` (warm pool busy or on-disk running pid).
3. ``PATCH /api/sessions/<id>`` with ``{"cwd": ...}`` on idle cold harness
   sessions (Beta and Alpha): in-place rebind persisted to the meta file and
   surfaced by ``GET /api/sessions/<id>/status``; running/warm 409
   ``session_busy``; out-of-fence 403; invalid shapes 400; cross-project agent
   caller 403 ``cross_project_denied``; validate-before-write atomicity.
4. Native ``claude:<uuid>`` sessions reject a cwd rebind on both PATCH and
   /clear with 409 ``immutable_field``.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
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
OLD_TS = "2026-12-18T08:00:00Z"

# Distinctive markers planted in role.local.md files inside the fenced worktrees;
# a Fresh Shift created in one of them must quote its marker in the handoff brief.
ROLE_WT_ROOT = "Bridget worktree role marker WT-ROOT-7391 for the fresh shift."
ROLE_WT_RW = "Bridget extra-dir role marker WT-RW-2845 for the fresh shift."


class _DummyRecallIndex:
    """Stand-in so the rotation's background recall thread never opens sqlite."""

    def index_session(self, *args, **kwargs):
        return None


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path: pathlib.Path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


class _RebindBase(unittest.TestCase):
    """Hermetic WolfeDen HTTP + module test base (mirrors tests/test_session_ops.py)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.pdir = self.root / "projects"
        self.runs_dir = self.root / "runs"
        self.claude_projects_dir = self.root / "claude_projects"
        self.repo_a = self.root / "repo_a"
        self.repo_b = self.root / "repo_b"
        self.extra_ro = self.root / "shared_ro"
        self.extra_rw = self.root / "shared_rw"
        for d in (
            self.pdir,
            self.runs_dir,
            self.claude_projects_dir,
            self.repo_a,
            self.repo_b,
            self.extra_ro,
            self.extra_rw,
        ):
            d.mkdir(parents=True, exist_ok=True)

        # Worktrees inside the project write fence: one under root_cwd, one under
        # the rw extra_dir. Each carries a role.local.md for context injection.
        self.wt_root = self.repo_a / ".claude" / "worktrees" / "wt1"
        self.wt_rw = self.extra_rw / "wt2"
        self.wt_root.mkdir(parents=True, exist_ok=True)
        self.wt_rw.mkdir(parents=True, exist_ok=True)
        (self.wt_root / "role.local.md").write_text(ROLE_WT_ROOT, encoding="utf-8", newline="\n")
        (self.wt_rw / "role.local.md").write_text(ROLE_WT_RW, encoding="utf-8", newline="\n")
        # A plain file inside the fence: in-fence but not a directory -> invalid_cwd.
        (self.repo_a / "notes.txt").write_text("not a directory\n", encoding="utf-8", newline="\n")

        self.index_path = self.root / "wolfeden-projects.json"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.claude_settings_path = self.root / "claude-settings.json"
        self.recall_db_path = self.root / "wolfeden-recall.sqlite"
        self.pr_bindings_path = self.root / "pr-bindings.json"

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
        # Rotation spawns a daemon recall-index thread; keep it away from sqlite so
        # TemporaryDirectory cleanup never trips over an open handle on Windows.
        self._stack.enter_context(
            mock.patch.object(_server, "_get_recall_index", return_value=_DummyRecallIndex())
        )
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
                    "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                    "WOLFEPACK_RECALL_DB": str(self.recall_db_path),
                    "WOLFEPACK_PR_BINDINGS_FILE": str(self.pr_bindings_path),
                },
            )
        )

        self._orig_approvals = _server._APPROVALS
        _server._APPROVALS = _server._ApprovalRegistry()
        self._reset_caches()

        self.proj_a, _ = _projects.create_project(
            {
                "name": "AlphaProj",
                "root_cwd": str(self.repo_a),
                "extra_dirs": [
                    {"path": str(self.extra_rw), "mode": "rw"},
                    {"path": str(self.extra_ro), "mode": "ro"},
                ],
            }
        )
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
        _server._invalidate_sessions_cache()
        _server._WARM_POOL.shutdown_all()

    def _req(self, method: str, path: str, body=None, *, token: str | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        hdrs = {}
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
        display_title: str | None = None,
        pid: int | None = None,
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
        if display_title:
            meta["display_title"] = display_title
        if pid is not None:
            meta["pid"] = pid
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


class TestClearCwdRebind(_RebindBase):
    """1. POST /api/sessions/<id>/clear with cwd: Fresh Shift rotation onto a fenced worktree."""

    def test_clear_cwd_rotates_fresh_shift_into_worktree(self):
        cid = self._seed_harness(
            "beta-rebind-1",
            role="beta",
            model="deepseek",
            effort="high",
            project_id=self.pid_a,
            display_title="Rowan · Hearthworks",
            parent_id="harness:alpha-parent",
        )
        enc = urllib.parse.quote(cid, safe="")
        target = str(self.wt_root.resolve())

        code, body = self._req("POST", f"/api/sessions/{enc}/clear", {"cwd": str(self.wt_root)})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["mode"], "rotate")
        new_id = body["new_id"]
        self.assertNotEqual(new_id, cid)
        self.assertEqual(body["cwd"], target)

        # The fresh shift inherits identity, lands on the new cwd, and starts at 0%.
        new_meta = _read_json(self.runs_dir / f"{body['new_run_id']}.meta.json")
        self.assertEqual(new_meta["cwd"], target)
        self.assertEqual(new_meta["compaction_count"], 0)
        self.assertIsNone(new_meta["session_id"])
        self.assertEqual(new_meta["rotated_from"], cid)
        self.assertEqual(new_meta["display_title"], "Rowan · Hearthworks")
        self.assertEqual(new_meta["role"], "beta")
        self.assertEqual(new_meta["project_id"], self.pid_a)
        self.assertEqual(new_meta["parent_id"], "harness:alpha-parent")
        self.assertEqual(new_meta["model"], "deepseek")
        self.assertEqual(new_meta["effort"], "high")
        # Handoff brief quotes role.local.md from the NEW cwd, not the old one.
        self.assertIn("WT-ROOT-7391", new_meta["pending_compaction_summary"])

        # Old shift retired and archived; nothing left pointing at the old cwd.
        old_meta = _read_json(self.runs_dir / "beta-rebind-1.meta.json")
        self.assertEqual(old_meta["rotated_to"], new_id)
        cfg = _read_json(self.config_path)
        self.assertIn(cid, cfg.get("archived_ids") or [])

    def test_clear_cwd_rw_extra_dir_and_done_pup_child_archived(self):
        cid = self._seed_harness("beta-rebind-2", role="beta", project_id=self.pid_a)
        pup = self._seed_harness("pup-rebind-child", role="pup", project_id=self.pid_a, parent_id=cid)
        enc = urllib.parse.quote(cid, safe="")

        code, body = self._req("POST", f"/api/sessions/{enc}/clear", {"cwd": str(self.wt_rw)})
        self.assertEqual(code, 200)
        self.assertEqual(body["mode"], "rotate")
        self.assertEqual(body["cwd"], str(self.wt_rw.resolve()))
        self.assertGreaterEqual(body["archived_children_count"], 1)

        new_meta = _read_json(self.runs_dir / f"{body['new_run_id']}.meta.json")
        self.assertEqual(new_meta["cwd"], str(self.wt_rw.resolve()))
        self.assertIn("WT-RW-2845", new_meta["pending_compaction_summary"])

        # Old shift AND the finished direct-child Pup are cascade-archived.
        cfg = _read_json(self.config_path)
        archived = set(cfg.get("archived_ids") or [])
        self.assertIn(cid, archived)
        self.assertIn(pup, archived)

    def test_clear_cwd_display_title_and_label_overrides(self):
        cid = self._seed_harness(
            "beta-rebind-3",
            role="beta",
            project_id=self.pid_a,
            display_title="Rowan · Hearthworks",
        )
        enc = urllib.parse.quote(cid, safe="")

        code, body = self._req(
            "POST",
            f"/api/sessions/{enc}/clear",
            {"cwd": str(self.wt_root), "display_title": "Rowan · Rebind", "label": "rowan-rebind"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(body["mode"], "rotate")
        self.assertEqual(body["display_title"], "Rowan · Rebind")

        new_meta = _read_json(self.runs_dir / f"{body['new_run_id']}.meta.json")
        self.assertEqual(new_meta["display_title"], "Rowan · Rebind")
        self.assertTrue(new_meta["is_renamed"])
        self.assertEqual(new_meta["label"], "rowan-rebind")

        cfg = _read_json(self.config_path)
        self.assertEqual((cfg.get("custom_titles") or {}).get(body["new_id"]), "Rowan · Rebind")

    def test_clear_cwd_outside_project_fence_denied(self):
        cid = self._seed_harness("beta-rebind-4", role="beta", project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")
        tok = self._tok(cid, "beta", self.pid_a)

        # Another project's root, a read-only extra dir, and a missing path that is
        # outside the fence (denied before existence, so no leak) all give 403.
        targets = (str(self.repo_b), str(self.extra_ro), str(self.root / "ghost_outside"))
        for target in targets:
            code, body = self._req("POST", f"/api/sessions/{enc}/clear", {"cwd": target})
            self.assertEqual(code, 403, msg=target)
            self.assertEqual(body.get("code"), "outside_project_fence", msg=target)
            # An authenticated same-project agent caller is denied identically.
            code_a, body_a = self._req("POST", f"/api/sessions/{enc}/clear", {"cwd": target}, token=tok)
            self.assertEqual(code_a, 403, msg=target)
            self.assertEqual(body_a.get("code"), "outside_project_fence", msg=target)

        # Nothing was mutated: same cwd, no rotation, not archived.
        meta = _read_json(self.runs_dir / "beta-rebind-4.meta.json")
        self.assertEqual(meta["cwd"], str(self.repo_a))
        self.assertNotIn("rotated_to", meta)
        cfg = _read_json(self.config_path)
        self.assertNotIn(cid, cfg.get("archived_ids") or [])

    def test_clear_cwd_invalid_values_rejected(self):
        cid = self._seed_harness("beta-rebind-5", role="beta", project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")

        bad_targets = (
            str(self.repo_a / "ghost-wt"),  # inside the fence but missing
            str(self.repo_a / "notes.txt"),  # inside the fence but a file
            "sub",  # relative path
            "",  # empty string
            123,  # not a string
        )
        for target in bad_targets:
            code, body = self._req("POST", f"/api/sessions/{enc}/clear", {"cwd": target})
            self.assertEqual(code, 400, msg=repr(target))
            self.assertEqual(body.get("code"), "invalid_cwd", msg=repr(target))

        meta = _read_json(self.runs_dir / "beta-rebind-5.meta.json")
        self.assertEqual(meta["cwd"], str(self.repo_a))
        self.assertNotIn("rotated_to", meta)

    def test_clear_busy_session_rejected(self):
        # Warm pool reports a turn in flight.
        cid_warm = self._seed_harness("beta-rebind-6", role="beta", project_id=self.pid_a)
        enc_warm = urllib.parse.quote(cid_warm, safe="")
        with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
            code, body = self._req("POST", f"/api/sessions/{enc_warm}/clear", {"cwd": str(self.wt_root)})
        self.assertEqual(code, 409)
        self.assertEqual(body.get("code"), "session_busy")

        # On-disk status running with a live pid.
        cid_run = self._seed_harness(
            "beta-rebind-7", role="beta", project_id=self.pid_a, status="running", pid=os.getpid()
        )
        enc_run = urllib.parse.quote(cid_run, safe="")
        code2, body2 = self._req("POST", f"/api/sessions/{enc_run}/clear", {"cwd": str(self.wt_root)})
        self.assertEqual(code2, 409)
        self.assertEqual(body2.get("code"), "session_busy")

        for run_id in ("beta-rebind-6", "beta-rebind-7"):
            meta = _read_json(self.runs_dir / f"{run_id}.meta.json")
            self.assertEqual(meta["cwd"], str(self.repo_a))
            self.assertNotIn("rotated_to", meta)


class TestPatchCwdRebind(_RebindBase):
    """2. PATCH /api/sessions/<id> cwd rebind on idle cold harness sessions."""

    def test_patch_cwd_idle_harness_rebinds_in_place(self):
        cid = self._seed_harness("beta-patch-1", role="beta", project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")

        code, body = self._req("PATCH", f"/api/sessions/{enc}", {"cwd": str(self.wt_root)})
        self.assertEqual(code, 200)
        self.assertEqual(body["cwd"], str(self.wt_root.resolve()))
        self.assertIn("cwd", body["updated"])

        # Persisted on disk and reflected by the zero-token status snapshot.
        meta = _read_json(self.runs_dir / "beta-patch-1.meta.json")
        self.assertEqual(meta["cwd"], str(self.wt_root.resolve()))
        code_s, snap = self._req("GET", f"/api/sessions/{enc}/status")
        self.assertEqual(code_s, 200)
        self.assertEqual(snap["cwd"], str(self.wt_root.resolve()))

        # A rw extra_dir target rebinds the same way.
        code2, body2 = self._req("PATCH", f"/api/sessions/{enc}", {"cwd": str(self.wt_rw)})
        self.assertEqual(code2, 200)
        self.assertEqual(body2["cwd"], str(self.wt_rw.resolve()))

        # An idle Alpha rebinds identically.
        cid_alpha = self._seed_harness("alpha-patch-1", role="alpha", project_id=self.pid_a)
        enc_alpha = urllib.parse.quote(cid_alpha, safe="")
        code3, body3 = self._req("PATCH", f"/api/sessions/{enc_alpha}", {"cwd": str(self.wt_root)})
        self.assertEqual(code3, 200)
        self.assertEqual(body3["cwd"], str(self.wt_root.resolve()))
        meta_a = _read_json(self.runs_dir / "alpha-patch-1.meta.json")
        self.assertEqual(meta_a["cwd"], str(self.wt_root.resolve()))

    def test_patch_cwd_busy_or_warm_rejected(self):
        # Running with a live pid: cwd is immutable until the turn ends.
        cid_run = self._seed_harness(
            "beta-patch-2", role="beta", project_id=self.pid_a, status="running", pid=os.getpid()
        )
        enc_run = urllib.parse.quote(cid_run, safe="")
        code, body = self._req("PATCH", f"/api/sessions/{enc_run}", {"cwd": str(self.wt_root)})
        self.assertEqual(code, 409)
        self.assertEqual(body.get("code"), "session_busy")

        # Warm idle (is_warm True, not busy): still a conflict, use /clear instead.
        cid_warm = self._seed_harness("beta-patch-3", role="beta", project_id=self.pid_a)
        enc_warm = urllib.parse.quote(cid_warm, safe="")
        with mock.patch.object(_server._WARM_POOL, "is_warm", return_value=True):
            code2, body2 = self._req("PATCH", f"/api/sessions/{enc_warm}", {"cwd": str(self.wt_root)})
        self.assertEqual(code2, 409)
        self.assertEqual(body2.get("code"), "session_busy")

        for run_id in ("beta-patch-2", "beta-patch-3"):
            meta = _read_json(self.runs_dir / f"{run_id}.meta.json")
            self.assertEqual(meta["cwd"], str(self.repo_a))

    def test_patch_cwd_fence_validation_and_atomicity(self):
        cid = self._seed_harness("beta-patch-4", role="beta", project_id=self.pid_a)
        enc = urllib.parse.quote(cid, safe="")

        # Out-of-fence targets are denied: another project's root, a ro extra dir.
        for target in (str(self.repo_b), str(self.extra_ro)):
            code, body = self._req("PATCH", f"/api/sessions/{enc}", {"cwd": target})
            self.assertEqual(code, 403, msg=target)
            self.assertEqual(body.get("code"), "outside_project_fence", msg=target)

        # Invalid shapes: relative, empty, null, and a missing in-fence directory.
        for target in ("sub", "", None, str(self.repo_a / "ghost-wt")):
            code, body = self._req("PATCH", f"/api/sessions/{enc}", {"cwd": target})
            self.assertEqual(code, 400, msg=repr(target))
            self.assertEqual(body.get("code"), "invalid_cwd", msg=repr(target))

        # Atomicity: a rejected cwd must not save the display_title sent alongside it.
        code_a, body_a = self._req(
            "PATCH", f"/api/sessions/{enc}", {"display_title": "ShouldNotSave", "cwd": str(self.repo_b)}
        )
        self.assertEqual(code_a, 403)
        self.assertEqual(body_a.get("code"), "outside_project_fence")
        cfg = _read_json(self.config_path)
        self.assertNotIn(cid, cfg.get("custom_titles") or {})
        self.assertNotIn("ShouldNotSave", (cfg.get("custom_titles") or {}).values())

        meta = _read_json(self.runs_dir / "beta-patch-4.meta.json")
        self.assertEqual(meta["cwd"], str(self.repo_a))

    def test_patch_cwd_cross_project_agent_denied(self):
        cid_b = self._seed_harness("beta-patch-5", role="beta", project_id=self.pid_b)
        cid_a = self._seed_harness("beta-patch-6", role="beta", project_id=self.pid_a)
        tok_a = self._tok(cid_a, "beta", self.pid_a)
        enc_b = urllib.parse.quote(cid_b, safe="")

        code, body = self._req("PATCH", f"/api/sessions/{enc_b}", {"cwd": str(self.repo_a)}, token=tok_a)
        self.assertEqual(code, 403)
        self.assertEqual(body.get("code"), "cross_project_denied")

        meta = _read_json(self.runs_dir / "beta-patch-5.meta.json")
        self.assertEqual(meta["cwd"], str(self.repo_b))


class TestCwdImmutableOnClaude(_RebindBase):
    """3. Native claude sessions reject a cwd rebind on both PATCH and /clear."""

    def test_cwd_immutable_field_on_claude_session(self):
        cid = self._seed_claude(
            "proj_a", f"{CLAUDE_UUID_A}.jsonl", session_id=CLAUDE_UUID_A, project_id=self.pid_a
        )
        enc = urllib.parse.quote(cid, safe="")

        code, body = self._req("PATCH", f"/api/sessions/{enc}", {"cwd": str(self.wt_root)})
        self.assertEqual(code, 409)
        self.assertEqual(body.get("code"), "immutable_field")

        code2, body2 = self._req("POST", f"/api/sessions/{enc}/clear", {"cwd": str(self.wt_root)})
        self.assertEqual(code2, 409)
        self.assertEqual(body2.get("code"), "immutable_field")


class TestReviewHardening(_RebindBase):
    """4. Scratch-exemption rejection and non-rotatable in-place cwd rebind."""

    def test_exempt_scratch_dir_rejected_by_cwd_fence_on_clear_and_patch(self):
        scratch_dir = self.root / "external_scratch_outside_project"
        scratch_dir.mkdir(parents=True, exist_ok=True)
        cid = self._seed_harness("beta-scratch-1", role="beta", project_id=self.pid_a)
        tok = self._tok("harness:alpha-1", "alpha", self.pid_a)
        enc = urllib.parse.quote(cid, safe="")

        with mock.patch.dict(os.environ, {"WOLFEDEN_SCRATCH_DIR": str(scratch_dir)}):
            fence = _permissions.evaluate_project_path_fence(self.proj_a, str(scratch_dir), is_write=True)
            self.assertTrue(fence.get("allowed"))
            self.assertTrue(fence.get("exempt"))

            code_c, body_c = self._req(
                "POST", f"/api/sessions/{enc}/clear", {"cwd": str(scratch_dir)}, token=tok
            )
            self.assertEqual(code_c, 403, body_c)
            self.assertEqual(body_c.get("code"), "outside_project_fence")

            code_p, body_p = self._req(
                "PATCH", f"/api/sessions/{enc}", {"cwd": str(scratch_dir)}, token=tok
            )
            self.assertEqual(code_p, 403, body_p)
            self.assertEqual(body_p.get("code"), "outside_project_fence")

        meta = _read_json(self.runs_dir / "beta-scratch-1.meta.json")
        self.assertEqual(meta["cwd"], str(self.repo_a))

    def test_clear_in_place_rebinds_cwd_for_non_rotatable_pup(self):
        cid = self._seed_harness("pup-inplace-1", role="pup", project_id=self.pid_a)
        tok = self._tok(cid, "pup", self.pid_a)
        enc = urllib.parse.quote(cid, safe="")

        code, body = self._req(
            "POST",
            f"/api/sessions/{enc}/clear",
            {"cwd": str(self.wt_root), "label": "pup-rebound"},
            token=tok,
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body.get("mode"), "in_place_reset")
        self.assertEqual(pathlib.Path(body["cwd"]).resolve(), self.wt_root.resolve())

        meta = _read_json(self.runs_dir / "pup-inplace-1.meta.json")
        self.assertEqual(pathlib.Path(meta["cwd"]).resolve(), self.wt_root.resolve())
        self.assertEqual(meta["label"], "pup-rebound")
        self.assertIsNone(meta["session_id"])


if __name__ == "__main__":
    unittest.main()
