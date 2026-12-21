#!/usr/bin/env python3
"""Unit tests for the 5 Hermes-inspired WolfePack harness upgrades:
1. recall.py       — SQLite FTS5 cross-session search + skill mention counting
2. memory_store.py — Bounded USER.md + MEMORY.md token budgets & cross-provider sync
3. skill_curator.py — Skill proposal queue, validation, approve/reject, staleness audit
4. scheduler.py    — Pure-Python 5-field cron parser & zero-token pre-flight watchers
5. checkpoints.py  — Git plumbing turn checkpoints, diff preview & /undo restore
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import checkpoints as _cp
import memory_store as _mem
import recall as _recall
import scheduler as _sched
import skill_curator as _curator


class RecallIndexTests(unittest.TestCase):
    def test_index_search_filters_punctuation_and_skill_mentions(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = pathlib.Path(td) / "recall.sqlite"
            idx = _recall.RecallIndex(db_path)

            s1 = {
                "id": "claude:sess-1",
                "source": "claude",
                "provider_id": "claude",
                "display_title": "Fix vLLM timeout",
                "cwd": "C:/code/wolfepack",
                "project_name": "wolfepack",
                "model": "claude-opus",
                "updated_at": "2026-12-18T01:00:00Z",
                "turns": 2,
                "total_tokens": 1200,
                "status": "idle",
            }
            items1 = [
                {"kind": "user", "text": "Why is local-vllm timing out on port 8100?", "ts": "2026-12-18T00:58:00Z"},
                {"kind": "assistant", "text": "Used create-skill and bumped --max-model-len to 65536 on RTX 5090.", "ts": "2026-12-18T01:00:00Z"},
            ]
            s2 = {
                "id": "antigravity:sess-2",
                "source": "antigravity",
                "provider_id": "antigravity",
                "display_title": "AcmeApp Bunny CDN",
                "cwd": "C:/code/acme-app",
                "project_name": "acme-app",
                "model": "antigravity-pro",
                "updated_at": "2026-12-18T02:00:00Z",
                "turns": 1,
                "total_tokens": 900,
                "status": "idle",
            }
            items2 = [
                {"kind": "user", "text": "Check Bunny pull-zone token signing", "ts": "2026-12-18T01:59:00Z"},
                {"kind": "assistant", "text": "Signed URLs expire after 3600s; see bunnyfolders.py.", "ts": "2026-12-18T02:00:00Z"},
            ]

            self.assertTrue(idx.index_session(s1, items1))
            # Incremental no-op when unchanged
            self.assertFalse(idx.index_session(s1, items1))
            self.assertTrue(idx.index_session(s2, items2))

            # Search with special punctuation spanning two messages in same session -> broad match
            res = idx.search("local-vllm --max-model-len")
            self.assertGreaterEqual(res["total"], 1)
            self.assertEqual(res["match_mode"], "broad")
            self.assertTrue(all(r["session_id"] == "claude:sess-1" for r in res["results"]))

            # Single-message exact match
            res_exact = idx.search("RTX 5090 65536")
            self.assertEqual(res_exact["total"], 1)
            self.assertEqual(res_exact["match_mode"], "exact")
            self.assertEqual(res_exact["results"][0]["session_id"], "claude:sess-1")

            # Provider filter works
            res_agy = idx.search("Bunny", provider="antigravity")
            self.assertGreaterEqual(res_agy["total"], 1)
            self.assertTrue(all(r["session_id"] == "antigravity:sess-2" for r in res_agy["results"]))
            res_wrong_prov = idx.search("Bunny", provider="claude")
            self.assertEqual(res_wrong_prov["total"], 0)

            # Skill mention counter
            counts = idx.count_skill_mentions(["create-skill", "nonexistent-skill"])
            self.assertGreaterEqual(counts["create-skill"]["mentions"], 1)
            self.assertEqual(counts["nonexistent-skill"]["mentions"], 0)

            st = idx.status()
            self.assertEqual(st["total_sessions"], 2)
            self.assertEqual(st["total_messages"], 4)


class MemoryStoreTests(unittest.TestCase):
    def test_budget_enforcement_and_cross_provider_sync(self):
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            (home / ".gemini").mkdir(parents=True)
            (home / ".codex").mkdir(parents=True)
            (home / ".codex" / "AGENTS.md").write_text("# Existing Codex Rules\n\nKeep me!\n", encoding="utf-8")

            mem_dir = home / ".wolfepack" / "memory"
            state = _mem.get_memory_state(mem_dir, home_dir=home)
            self.assertEqual(state["user"]["budget"], _mem.DEFAULT_USER_BUDGET)
            self.assertEqual(state["memory"]["budget"], _mem.DEFAULT_MEMORY_BUDGET)
            self.assertFalse(state["sync"]["in_sync"])

            # Save within budget succeeds
            _mem.save_memory_doc(
                "user",
                "# User\n- Dion prefers concise answers and PT timestamps.\n",
                mem_dir=mem_dir,
                home_dir=home,
            )

            # Over-budget raises BudgetExceededError unless force=True
            huge = ("token word " * 400) + "\n"
            with self.assertRaises(_mem.BudgetExceededError):
                _mem.save_memory_doc("user", huge, mem_dir=mem_dir, home_dir=home)

            # Force save allowed
            forced = _mem.save_memory_doc("user", huge, force=True, mem_dir=mem_dir, home_dir=home)
            self.assertEqual(forced["user"]["status"], "over")

            # Restore clean doc and sync across all 3 providers
            _mem.save_memory_doc(
                "user",
                "# User\n- Dion prefers concise answers and PT timestamps.\n",
                mem_dir=mem_dir,
                home_dir=home,
            )
            sync_res = _mem.sync_memory_to_providers(mem_dir, home_dir=home)
            self.assertTrue(sync_res["ok"])
            self.assertTrue(sync_res["sync"]["in_sync"])

            claude_rule = home / ".claude" / "rules" / "wolfepack-memory.md"
            agy_rule = home / ".gemini" / "config" / "plugins" / "wolfepack" / "rules" / "MEMORY.md"
            codex_agents = home / ".codex" / "AGENTS.md"
            self.assertTrue(claude_rule.is_file())
            self.assertTrue(agy_rule.is_file())
            codex_text = codex_agents.read_text(encoding="utf-8")
            self.assertIn("Keep me!", codex_text)
            self.assertIn(_mem.MARKER_START, codex_text)
            self.assertIn("Dion prefers concise answers", codex_text)

            # Re-syncing Codex is idempotent and doesn't duplicate blocks
            _mem.sync_memory_to_providers(mem_dir, home_dir=home)
            codex_text2 = codex_agents.read_text(encoding="utf-8")
            self.assertEqual(codex_text2.count(_mem.MARKER_START), 1)


class SkillCuratorTests(unittest.TestCase):
    def test_proposal_lifecycle_and_audit(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            (repo / "skills").mkdir(parents=True)
            pdir = root / "proposals"

            prop = _curator.create_proposal(
                name="Fix VLLM Port",
                description="Recover cleanly when local vLLM port 8100 is already bound.",
                content="# Fix vLLM Port\n\n1. Check `netstat -ano` for port 8100.\n2. Restart vLLM cleanly.\n",
                reason="Hit twice this week on Windows.",
                proposed_by="sara",
                repo_dir=repo,
                proposals_dir=pdir,
            )
            self.assertEqual(prop["name"], "fix-vllm-port")
            self.assertEqual(prop["status"], "pending")
            self.assertFalse(prop["is_update"])

            pending = _curator.list_proposals(status="pending", proposals_dir=pdir)
            self.assertEqual(len(pending), 1)

            # Approve without running real home-dir sync-skills.py
            approved = _curator.approve_proposal(
                prop["id"],
                repo_dir=repo,
                proposals_dir=pdir,
                run_sync=False,
            )
            self.assertEqual(approved["status"], "approved")
            skill_md = repo / "skills" / "fix-vllm-port" / "SKILL.md"
            self.assertTrue(skill_md.is_file())
            raw = skill_md.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", raw)

            # Reject flow
            prop2 = _curator.create_proposal(
                name="bad-idea",
                description="A temporary workflow that should be rejected.",
                content="# Bad Idea\n\nDo something temporary that we do not want to keep.\n",
                repo_dir=repo,
                proposals_dir=pdir,
            )
            rejected = _curator.reject_proposal(prop2["id"], reason="One-off task", proposals_dir=pdir)
            self.assertEqual(rejected["status"], "rejected")

            # Audit reports the approved skill cleanly
            audit = _curator.audit_skills(repo_dir=repo, proposals_dir=pdir)
            self.assertEqual(audit["total_skills"], 1)
            self.assertEqual(audit["pending_proposals"], 0)
            self.assertEqual(audit["skills"][0]["name"], "fix-vllm-port")


class CronSchedulerTests(unittest.TestCase):
    def test_cron_parser_and_sunday_handling(self):
        # 2026-12-20 is a Sunday (weekday() == 6 -> cron dow 0 or 7)
        sunday = datetime.datetime(2026, 12, 20, 9, 30)
        monday = datetime.datetime(2026, 12, 21, 9, 30)
        self.assertTrue(_sched.cron_matches("30 9 * * 0", sunday))
        self.assertTrue(_sched.cron_matches("30 9 * * 7", sunday))
        self.assertFalse(_sched.cron_matches("30 9 * * 1-5", sunday))
        self.assertTrue(_sched.cron_matches("30 9 * * 1-5", monday))
        self.assertTrue(_sched.cron_matches("*/15 * * * *", sunday))
        self.assertIsNotNone(_sched.next_run_iso("*/10 * * * *", sunday))

        with self.assertRaises(ValueError):
            _sched.parse_cron("not a cron")

    def test_zero_token_skip_and_trigger_and_dedup_tick(self):
        with tempfile.TemporaryDirectory() as td:
            store = pathlib.Path(td) / "schedules.json"
            dispatched: list[dict] = []

            def fake_runner(sched, check_output):
                dispatched.append({"name": sched["name"], "prompt": sched["rendered_prompt"], "check": check_output})
                return {"ok": True, "summary": "Pup launched", "session_id": "harness:run-1"}

            sched = _sched.CronScheduler(store, action_runner=fake_runner)

            # 1. Zero-token check that exits 0 -> skipped_zero_token
            s_ok = sched.create_schedule(
                {
                    "name": "Green Watch",
                    "cron": "* * * * *",
                    "check_cmd": f'"{sys.executable}" -c "import sys; sys.exit(0)"',
                    "trigger_on": "nonzero",
                    "action_type": "run_pup",
                    "prompt": "Alert: {check_output}",
                }
            )
            r1 = sched.execute_schedule(s_ok["id"], manual=True)
            self.assertEqual(r1["run"]["status"], "skipped_zero_token")
            self.assertEqual(len(dispatched), 0)

            # 2. Zero-token check that exits 1 -> wakes action_runner with {check_output}
            s_fail = sched.create_schedule(
                {
                    "name": "Red Watch",
                    "cron": "30 9 * * *",
                    "check_cmd": f'"{sys.executable}" -c "import sys; print(\'ALERT_BOOM\'); sys.exit(1)"',
                    "trigger_on": "nonzero",
                    "action_type": "run_pup",
                    "prompt": "Investigate: {check_output}",
                }
            )
            now_dt = datetime.datetime(2026, 12, 21, 9, 30)
            fired1 = sched.tick(now=now_dt, async_dispatch=False)
            self.assertIn(s_fail["id"], fired1)
            self.assertEqual(len(dispatched), 1)
            self.assertIn("ALERT_BOOM", dispatched[0]["prompt"])

            # Same minute tick must NOT re-fire!
            fired2 = sched.tick(now=now_dt, async_dispatch=False)
            self.assertEqual(fired2, [])


class CheckpointsTests(unittest.TestCase):
    def _git(self, cwd: pathlib.Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def test_capture_diff_and_restore_preserves_env_and_index(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            cp_dir = root / "checkpoints"
            repo.mkdir()

            self._git(repo, "init")
            self._git(repo, "config", "user.email", "test@example.com")
            self._git(repo, "config", "user.name", "Test")

            (repo / ".gitignore").write_text(".env\n", encoding="utf-8")
            (repo / ".env").write_text("SECRET_KEY=live-keep-me\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "keep.py").write_text("k = 'orig'\n", encoding="utf-8")
            self._git(repo, "add", ".gitignore", "app.py", "keep.py")
            self._git(repo, "commit", "-m", "init")

            # Stage a change in the user's real index to prove checkpoints never clobber .git/index
            (repo / "keep.py").write_text("k = 'staged'\n", encoding="utf-8")
            self._git(repo, "add", "keep.py")

            cp1 = _cp.capture_checkpoint("sess-demo", repo, prompt_preview="Edit app.py", checkpoints_dir=cp_dir)
            self.assertIsNotNone(cp1)

            # Simulate an agent turn making bad edits: modifying app.py, adding junk.py, deleting keep.py,
            # while .env remains untouched.
            (repo / "app.py").write_text("x = 999 # broken\n", encoding="utf-8")
            (repo / "junk.py").write_text("junk = True\n", encoding="utf-8")
            (repo / "nested").mkdir()
            (repo / "nested" / "extra.py").write_text("extra = 1\n", encoding="utf-8")
            (repo / "keep.py").unlink()

            diff = _cp.diff_checkpoint("sess-demo", cp1["id"], checkpoints_dir=cp_dir)
            self.assertTrue(diff["has_changes"])
            paths = {f["path"] for f in diff["files"]}
            self.assertIn("app.py", paths)
            self.assertIn("junk.py", paths)
            self.assertIn("nested/extra.py", paths)
            self.assertIn("keep.py", paths)
            self.assertNotIn(".env", paths)

            # Restore checkpoint
            res = _cp.restore_checkpoint("sess-demo", cp1["id"], checkpoints_dir=cp_dir)
            self.assertTrue(res["ok"])
            self.assertIsNotNone(res["backup_checkpoint"])
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "x = 1\n")
            self.assertEqual((repo / "keep.py").read_text(encoding="utf-8"), "k = 'staged'\n")
            self.assertFalse((repo / "junk.py").exists())
            self.assertFalse((repo / "nested").exists())
            # Ignored .env must stay untouched!
            self.assertEqual((repo / ".env").read_text(encoding="utf-8"), "SECRET_KEY=live-keep-me\n")
            # Real .git/index still has keep.py staged!
            staged = self._git(repo, "diff", "--cached", "--name-only")
            self.assertIn("keep.py", staged)

            # Undo the undo using the auto-created backup checkpoint!
            undo_undo = _cp.restore_checkpoint(
                "sess-demo",
                res["backup_checkpoint"]["id"],
                create_backup=False,
                checkpoints_dir=cp_dir,
            )
            self.assertTrue(undo_undo["ok"])
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "x = 999 # broken\n")
            self.assertTrue((repo / "junk.py").exists())


class WolfedenHttpIntegrationTests(unittest.TestCase):
    def _req(self, base_url: str, method: str, path: str, body: dict | None = None):
        import urllib.error
        import urllib.request

        import server as _srv
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if method in ("POST", "PATCH", "PUT", "DELETE"):
            headers[_srv.HUMAN_SESSION_HEADER] = _srv.get_human_session_token()
        req = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_all_five_upgrade_endpoints_end_to_end(self):
        import threading
        import server as _srv

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            old_env = {
                k: os.environ.get(k)
                for k in (
                    "WOLFEPACK_RECALL_DB",
                    "WOLFEPACK_MEMORY_DIR",
                    "WOLFEPACK_PROPOSALS_DIR",
                    "WOLFEPACK_SCHEDULES_FILE",
                    "WOLFEPACK_CHECKPOINTS_DIR",
                )
            }
            os.environ["WOLFEPACK_RECALL_DB"] = str(root / "recall.sqlite")
            os.environ["WOLFEPACK_MEMORY_DIR"] = str(root / "memory")
            os.environ["WOLFEPACK_PROPOSALS_DIR"] = str(root / "proposals")
            os.environ["WOLFEPACK_SCHEDULES_FILE"] = str(root / "schedules.json")
            os.environ["WOLFEPACK_CHECKPOINTS_DIR"] = str(root / "checkpoints")
            _srv._RECALL_INDEX = None
            _srv._CRON_SCHEDULER = None

            httpd = _srv.WolfeDenServer(("127.0.0.1", 0), _srv.WolfeDenHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. Recall status + search
                code, st = self._req(base, "GET", "/api/recall/status")
                self.assertEqual(code, 200)
                self.assertIn("total_sessions", st)

                # Seed one session into the recall index and search via HTTP
                _srv._get_recall_index().index_session(
                    {"id": "claude:http-1", "provider_id": "claude", "display_title": "HTTP Test", "updated_at": "2026-12-18T02:00:00Z"},
                    [{"kind": "assistant", "text": "Configured zero-token cron watcher cleanly."}],
                )
                code, sres = self._req(base, "GET", "/api/recall/search?q=zero-token")
                self.assertEqual(code, 200)
                self.assertEqual(sres["total"], 1)

                # 2. Memory GET + over-budget 422 + valid save + dry-run sync
                code, mem = self._req(base, "GET", "/api/memory")
                self.assertEqual(code, 200)
                self.assertEqual(mem["user"]["budget"], 500)

                code, err = self._req(base, "POST", "/api/memory", {"kind": "user", "content": "word " * 700})
                self.assertEqual(code, 422)
                self.assertEqual(err["code"], "BUDGET_EXCEEDED")

                code, saved = self._req(base, "POST", "/api/memory", {"kind": "user", "content": "# User\n- Prefers PT.\n"})
                self.assertEqual(code, 200)
                self.assertTrue(saved["ok"])

                code, sync_dry = self._req(base, "POST", "/api/memory/sync", {"dry_run": True})
                self.assertEqual(code, 200)
                self.assertTrue(sync_dry["dry_run"])

                # 3. Skill proposals create -> list -> reject & audit
                code, prop = self._req(
                    base,
                    "POST",
                    "/api/skills/proposals",
                    {
                        "name": "sample-http-skill",
                        "description": "Sample skill created in HTTP integration test.",
                        "content": "# Sample\n\n1. Step one.\n2. Step two.\n",
                    },
                )
                self.assertEqual(code, 201)
                pid = prop["proposal"]["id"]

                code, plist = self._req(base, "GET", "/api/skills/proposals?status=pending")
                self.assertEqual(code, 200)
                self.assertEqual(len(plist["proposals"]), 1)

                code, rej = self._req(base, "POST", f"/api/skills/proposals/{pid}/reject", {"reason": "test cleanup"})
                self.assertEqual(code, 200)
                self.assertEqual(rej["proposal"]["status"], "rejected")

                code, aud = self._req(base, "GET", "/api/skills/audit")
                self.assertEqual(code, 200)
                self.assertGreaterEqual(aud["total_skills"], 1)

                # 4. Cron schedules CRUD + zero-token Run Now
                code, created = self._req(
                    base,
                    "POST",
                    "/api/schedules",
                    {
                        "name": "HTTP Zero-Token Check",
                        "cron": "*/10 * * * *",
                        "check_cmd": f'"{sys.executable}" -c "import sys; sys.exit(0)"',
                        "trigger_on": "nonzero",
                        "action_type": "run_pup",
                        "prompt": "Handle alert: {check_output}",
                    },
                )
                self.assertEqual(code, 201)
                sid = created["schedule"]["id"]

                code, run_res = self._req(base, "POST", f"/api/schedules/{sid}/run?sync=1", {})
                self.assertEqual(code, 200)
                self.assertEqual(run_res["run"]["status"], "skipped_zero_token")

                code, patched = self._req(base, "PATCH", f"/api/schedules/{sid}", {"enabled": False})
                self.assertEqual(code, 200)
                self.assertFalse(patched["schedule"]["enabled"])

                code, deleted = self._req(base, "DELETE", f"/api/schedules/{sid}")
                self.assertEqual(code, 200)
                self.assertTrue(deleted["ok"])

                # 5. Checkpoints list endpoint returns 200 cleanly
                code, cps = self._req(base, "GET", "/api/sessions/harness:demo-cp/checkpoints")
                self.assertEqual(code, 200)
                self.assertEqual(cps["checkpoints"], [])
            finally:
                httpd.shutdown()
                httpd.server_close()
                _srv._RECALL_INDEX = None
                _srv._CRON_SCHEDULER = None
                for k, v in old_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
