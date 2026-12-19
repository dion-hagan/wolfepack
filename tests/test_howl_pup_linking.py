"""Hermetic unit tests for howl Pup transcript linking, guardrail stripping, and CCR/Local billing."""

import datetime
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class HowlPupLinkingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)

        self.main_repo = self.tmp / "main-repo"
        self.main_runs = self.main_repo / "packages" / "packrun" / "runs"
        self.main_runs.mkdir(parents=True, exist_ok=True)

        self.claude_home = self.tmp / "claude-home"
        self.projects_dir = self.claude_home / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)

        self.ccr_projects = self.tmp / "ccr-profile" / "projects"
        self.ccr_projects.mkdir(parents=True, exist_ok=True)

        # Snapshot and isolate all module-level caches/maps so tests never leak state.
        self._saved_scan_cache = dict(_server._scan_cache)
        self._saved_walk_cache = dict(_server._walk_cache)
        self._saved_roots_cache = dict(_server._roots_cache)
        self._saved_name_map = dict(_server._SESSION_NAME_MAP)
        self._saved_alias_map = dict(_server._ALIAS_TO_CANONICAL)

        _server._scan_cache.clear()
        _server._walk_cache.clear()
        _server._walk_cache.update({"at": 0.0, "files": []})
        _server._roots_cache.clear()
        _server._roots_cache.update({"at": 0.0, "roots": []})
        _server._SESSION_NAME_MAP.clear()
        _server._ALIAS_TO_CANONICAL.clear()
        _server._invalidate_sessions_cache()
        self.addCleanup(self._restore_caches)

        env_overrides = {"WOLFEDEN_PROJECTS_DIRS": str(self.ccr_projects)}
        self._env_patch = mock.patch.dict(os.environ, env_overrides, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        if "ANTHROPIC_API_KEY" in os.environ:
            os.environ.pop("ANTHROPIC_API_KEY", None)

        patches = [
            mock.patch.object(_server, "RUNS_DIR", self.main_runs),
            mock.patch.object(_server, "EXTRA_RUNS_DIRS", []),
            mock.patch.object(_server, "PROJECTS_DIR", self.projects_dir),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.claude_home / "wolfeden.json"),
            mock.patch.object(_providers, "PROFILES_PATH", self.claude_home / "wolfeden-profiles.json"),
            mock.patch.object(_server, "_router_profiles_dirs", return_value=[]),
            mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[]),
            mock.patch.object(_server, "_attach_git_pr", side_effect=lambda s: s),
            mock.patch.object(_server, "_compute_spend_guard", return_value={}),
            mock.patch.object(_projects, "load_projects_state", return_value={"projects": [], "thread_projects": {}}),
            mock.patch.object(_providers, "load_profiles_state", return_value={"profiles": []}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _restore_caches(self):
        _server._scan_cache.clear()
        _server._scan_cache.update(self._saved_scan_cache)
        _server._walk_cache.clear()
        _server._walk_cache.update(self._saved_walk_cache)
        _server._roots_cache.clear()
        _server._roots_cache.update(self._saved_roots_cache)
        _server._SESSION_NAME_MAP.clear()
        _server._SESSION_NAME_MAP.update(self._saved_name_map)
        _server._ALIAS_TO_CANONICAL.clear()
        _server._ALIAS_TO_CANONICAL.update(self._saved_alias_map)
        _server._invalidate_sessions_cache()

    def _clear_scan_caches(self):
        _server._scan_cache.clear()
        _server._walk_cache.update({"at": 0.0, "files": []})
        _server._roots_cache.update({"at": 0.0, "roots": []})
        _server._invalidate_sessions_cache()

    def _write_meta(self, runs_dir, run_id, **fields):
        runs_dir.mkdir(parents=True, exist_ok=True)
        now = _now_iso()
        meta = {
            "run_id": run_id,
            "label": fields.pop("label", run_id),
            "model": fields.pop("model", "deepseek"),
            "resolved_model": fields.pop("resolved_model", "OpenRouter/deepseek/deepseek-v4.1-flash[1m]"),
            "cwd": str(self.tmp),
            "permission_mode": "acceptEdits",
            "sender": "orchestrator",
            "parent_session_id": None,
            "role": "pup",
            "status": "done",
            "started_at": now,
            "updated_at": now,
            "session_id": None,
        }
        meta.update(fields)
        path = runs_dir / f"{run_id}.meta.json"
        path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return path

    def _write_transcript(
        self,
        root_dir,
        rel_project,
        filename,
        *,
        prompt,
        model,
        session_id=None,
        include_session_id=True,
        extra_lines=None,
    ):
        now = _now_iso()
        out_dir = root_dir / rel_project
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / filename
        user_obj = {
            "type": "user",
            "timestamp": now,
            "cwd": str(self.tmp),
            "message": {"role": "user", "content": prompt},
        }
        asst_obj = {
            "type": "assistant",
            "timestamp": now,
            "cwd": str(self.tmp),
            "message": {
                "id": "msg_001",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": "Finished task cleanly."}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 1200, "output_tokens": 350},
            },
        }
        if include_session_id and session_id:
            user_obj["sessionId"] = session_id
            asst_obj["sessionId"] = session_id
        lines = [json.dumps(user_obj), json.dumps(asst_obj)]
        for extra in (extra_lines or []):
            lines.append(json.dumps(extra))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_worktree_howl_pup_links_and_dedupes_ccr_transcript(self):
        wt1 = self.tmp / "wt1"
        wt1_runs = wt1 / "packages" / "packrun" / "runs"
        wt1_runs.mkdir(parents=True, exist_ok=True)

        # Register wt1 under main_repo/.git/worktrees/wt1/gitdir.
        wt_meta_dir = self.main_repo / ".git" / "worktrees" / "wt1"
        wt_meta_dir.mkdir(parents=True, exist_ok=True)
        (wt_meta_dir / "gitdir").write_text(str(wt1 / ".git") + "\n", encoding="utf-8")

        self._write_meta(
            self.main_runs,
            "beta-001",
            role="beta",
            label="Hearthworks Beta",
            model="claude-sonnet",
            resolved_model="claude-sonnet",
        )
        sid = "11111111-2222-3333-4444-555555555555"
        self._write_meta(
            wt1_runs,
            "pup-001",
            parent_session_id="harness:beta-001",
            label="Write test sandbox core + guard",
            role="pup",
            model="deepseek",
            resolved_model="OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
            session_id=sid,
        )
        self._write_transcript(
            self.ccr_projects,
            "C--code-wolfepack",
            f"{sid}.jsonl",
            prompt=(
                "[HEADLESS PUP GUARDRAIL: Prefer native Read, Grep, and Glob tools over shell pipelines "
                "for searching/inspecting files. If a shell command is denied for approval, never retry "
                "it more than once — switch to native tools or report the limitation.]\n\n"
                "Write test sandbox core + guard"
            ),
            model="deepseek/deepseek-v4.1-flash",
            session_id=sid,
        )

        self._clear_scan_caches()
        sessions = _server._list_sessions()

        # No duplicate orphan claude: entry should survive for the linked session_id.
        raw_claudes = [s for s in sessions if s.get("source") == "claude" and s.get("session_id") == sid]
        self.assertEqual(raw_claudes, [])

        by_id = {s["id"]: s for s in sessions}
        self.assertIn("harness:pup-001", by_id)
        pup = by_id["harness:pup-001"]
        self.assertEqual(pup["parent_id"], "harness:beta-001")
        self.assertEqual(pup["label"], "Write test sandbox core + guard")
        self.assertEqual(pup["display_title"], "Write test sandbox core + guard")
        self.assertEqual(pup["role"], "pup")
        self.assertEqual(pup["provider_id"], "openrouter")
        self.assertEqual(pup["billing_source"], "openrouter_api")
        self.assertEqual(pup["billing_label"], "OpenRouter API")
        self.assertEqual(pup["stats"]["cost_mode"], "api")
        self.assertTrue(any(aid.startswith("claude:") for aid in pup.get("alias_ids", [])))

    def test_worktree_runs_discovery_is_cached_and_detects_new_worktree(self):
        def _register_worktree(name):
            wt_root = self.tmp / name
            wt_runs = wt_root / "packages" / "packrun" / "runs"
            wt_runs.mkdir(parents=True, exist_ok=True)
            meta_dir = self.main_repo / ".git" / "worktrees" / name
            meta_dir.mkdir(parents=True, exist_ok=True)
            (meta_dir / "gitdir").write_text(str(wt_root / ".git") + "\n", encoding="utf-8")
            return wt_runs

        def _norm(dirs):
            return {os.path.normcase(str(d)) for d in dirs}

        glob_calls = []
        real_glob = pathlib.Path.glob

        def counting_glob(self, pattern):
            glob_calls.append(pattern)
            return real_glob(self, pattern)

        wt1_runs = _register_worktree("wt1")
        with mock.patch.object(pathlib.Path, "glob", counting_glob):
            first = _server._all_runs_dirs()
            first_globs = len(glob_calls)
            second = _server._all_runs_dirs()
        # First call must actually scan the worktrees dir; the second must be served
        # entirely from the TTL cache (zero additional glob calls, identical result).
        self.assertGreaterEqual(first_globs, 1)
        self.assertEqual(len(glob_calls), first_globs)
        self.assertEqual(second, first)
        self.assertIn(os.path.normcase(str(wt1_runs)), _norm(second))

        # A worktree created after caching is picked up once the cache is invalidated.
        wt2_runs = _register_worktree("wt2")
        _server._invalidate_worktree_runs_cache()
        third = _server._all_runs_dirs()
        third_norm = _norm(third)
        self.assertIn(os.path.normcase(str(wt1_runs)), third_norm)
        self.assertIn(os.path.normcase(str(wt2_runs)), third_norm)

    def test_fallback_packrun_runs_dir_and_uuid_stem_fallback(self):
        self._write_meta(
            self.main_runs,
            "beta-001",
            role="beta",
            label="Hearthworks Beta",
            model="claude-sonnet",
            resolved_model="claude-sonnet",
        )
        fallback_runs = self.claude_home / "packrun-runs"
        sid2 = "22222222-3333-4444-5555-666666666666"
        self._write_meta(
            fallback_runs,
            "pup-fb",
            parent_session_id="harness:beta-001",
            label="Audit fallback run",
            role="pup",
            model="glm",
            resolved_model="OpenRouter/z-ai/glm-5.3-flash[1m]",
            session_id=sid2,
        )
        # Omit sessionId inside JSONL lines to verify path.stem UUID fallback.
        self._write_transcript(
            self.ccr_projects,
            "C--code-wolfepack",
            f"{sid2}.jsonl",
            prompt="[HEADLESS PUP GUARDRAIL: Prefer native tools.]\n\nAudit fallback run",
            model="z-ai/glm-5.3-flash",
            session_id=sid2,
            include_session_id=False,
        )

        self._clear_scan_caches()
        sessions = _server._list_sessions()
        raw_claudes = [s for s in sessions if s.get("source") == "claude" and s.get("session_id") == sid2]
        self.assertEqual(raw_claudes, [])

        by_id = {s["id"]: s for s in sessions}
        self.assertIn("harness:pup-fb", by_id)
        pup = by_id["harness:pup-fb"]
        self.assertEqual(pup["parent_id"], "harness:beta-001")
        self.assertEqual(pup["label"], "Audit fallback run")
        self.assertEqual(pup["provider_id"], "openrouter")
        self.assertEqual(pup["billing_source"], "openrouter_api")

    def test_guardrail_prefix_stripped_and_raw_transcript_untouched(self):
        sid = "33333333-4444-5555-6666-777777777777"
        path = self._write_transcript(
            self.ccr_projects,
            "C--code-wolfepack",
            f"{sid}.jsonl",
            prompt=(
                "[HEADLESS PUP GUARDRAIL: Prefer native Read, Grep, and Glob tools over shell pipelines "
                "for searching/inspecting files. If a shell command is denied for approval, never retry "
                "it more than once — switch to native tools or report the limitation.]\n\n"
                "Write test sandbox for Alpha bridge"
            ),
            model="deepseek/deepseek-v4.1-flash",
            session_id=sid,
        )
        before_bytes = path.read_bytes()

        self._clear_scan_caches()
        entry = _server._scan_claude_file(path)
        self.assertIsNotNone(entry)
        self.assertNotIn("HEADLESS", entry["label"])
        self.assertNotIn("GUARDRAIL", entry["label"])
        self.assertNotIn("HEADLESS", entry["display_title"])
        self.assertNotIn("GUARDRAIL", entry["display_title"])
        self.assertIn("Write test sandbox", entry["label"])
        # Even though the prompt mentions "Alpha", headless guardrail marks it as a pup.
        self.assertEqual(entry["role"], "pup")
        # Raw transcript file must remain byte-for-byte untouched.
        self.assertEqual(path.read_bytes(), before_bytes)

    def test_stacked_truncated_and_normal_bracket_prefixes(self):
        stacked = {
            "type": "user",
            "message": {
                "role": "user",
                "content": (
                    "[LOW-SPEND BUILDER GUARDRAIL: Never run git push.]\n\n"
                    "[HEADLESS PUP GUARDRAIL: Prefer native Read, Grep, and Glob tools.]\n\n"
                    "Fix parser edge case"
                ),
            },
        }
        self.assertEqual(_server._first_user_prompt(stacked), "Fix parser edge case")

        reviewer_prompt = "[LOW-SPEND REVIEWER GUARDRAIL: Read-only pass.]\n\nReview PR #42"
        self.assertEqual(_server._guardrail_role_hint(reviewer_prompt), "reviewer")
        self.assertEqual(
            _server._smart_title("", reviewer_prompt, "reviewer", fallback_id="rev-1"),
            "Review PR #42",
        )

        truncated = "[HEADLESS PUP GUARDRAIL: Prefer native Read, Grep, and Glob tools over shell pipelines for searchi"
        title = _server._smart_title("", truncated, "pup", fallback_id="abc123")
        self.assertNotIn("HEADLESS", title)
        self.assertNotIn("GUARDRAIL", title)

        normal = {
            "type": "user",
            "message": {"role": "user", "content": "[Bug] Login button misaligned"},
        }
        self.assertEqual(_server._first_user_prompt(normal), "[Bug] Login button misaligned")

    def test_later_user_turn_with_guardrail_text_does_not_demote_alpha(self):
        sid = "44444444-5555-6666-7777-888888888888"
        now = _now_iso()
        path = self._write_transcript(
            self.projects_dir,
            "C--code-wolfepack",
            f"{sid}.jsonl",
            prompt="You're the orchestrator for WolfePack Alpha coordination.",
            model="claude-opus-4-6",
            session_id=sid,
            extra_lines=[
                {
                    "type": "user",
                    "timestamp": now,
                    "sessionId": sid,
                    "cwd": str(self.tmp),
                    "message": {
                        "role": "user",
                        "content": "[HEADLESS PUP GUARDRAIL: quoted bug report from Dion]",
                    },
                }
            ],
        )
        self._clear_scan_caches()
        entry = _server._scan_claude_file(path)
        self.assertEqual(entry["role"], "alpha")

    def test_ccr_openrouter_and_local_claude_transcripts_billing_and_provider(self):
        cases = [
            ("deepseek/deepseek-v4.1-flash", "openrouter", "openrouter_api", "OpenRouter API", "api"),
            ("z-ai/glm-5.3-flash", "openrouter", "openrouter_api", "OpenRouter API", "api"),
            ("glm-5.4", "openrouter", "openrouter_api", "OpenRouter API", "api"),
            ("qwen4-35b-a3b", "local-vllm", "local", "Local · $0", "local"),
            ("vLLM/qwen4-35b-a3b", "local-vllm", "local", "Local · $0", "local"),
            ("basalt/qwen4-35b-a3b", "local-basalt", "local", "Local Basalt ($0)", "local"),
            ("qwen4-35b-a3b-nvfp4", "local-basalt", "local", "Local Basalt ($0)", "local"),
            ("qwen/qwen3-coder", "openrouter", "openrouter_api", "OpenRouter API", "api"),
        ]
        sid_by_model = {}
        for idx, (model, *_rest) in enumerate(cases, start=1):
            sid = f"aaaa000{idx}-1111-2222-3333-444444444444"
            sid_by_model[model] = sid
            self._write_transcript(
                self.ccr_projects,
                "C--code-wolfepack",
                f"{sid}.jsonl",
                prompt=f"Run task for {model}",
                model=model,
                session_id=sid,
            )

        self._clear_scan_caches()
        sessions = _server._list_sessions()
        by_sid = {s.get("session_id"): s for s in sessions}

        for model, exp_prov, exp_bsrc, exp_blbl, exp_cmode in cases:
            with self.subTest(model=model):
                sess = by_sid[sid_by_model[model]]
                self.assertEqual(sess["provider_id"], exp_prov)
                self.assertEqual(sess["billing_source"], exp_bsrc)
                self.assertEqual(sess["billing_label"], exp_blbl)
                self.assertEqual(sess["stats"]["cost_mode"], exp_cmode)
                self.assertFalse(sess["uses_claude_model"])

    def test_stats_provider_fallback_overrides_claude_plan(self):
        cases = [
            ("OpenRouter", "openrouter", "openrouter_api", "OpenRouter API"),
            ("Local", "local-vllm", "local", "Local · $0"),
            ("vLLM", "local-vllm", "local", "Local · $0"),
            ("Local Basalt", "local-basalt", "local", "Local Basalt ($0)"),
        ]
        for stats_prov, exp_prov, exp_bsrc, exp_blbl in cases:
            with self.subTest(stats_provider=stats_prov):
                entry = {
                    "source": "claude",
                    "model": "custom-unknown-model",
                    "resolved_model": "custom-unknown-model",
                    "stats": {"provider": stats_prov},
                }
                self.assertEqual(_server._provider_for_session(entry), exp_prov)
                b_src, b_lbl = _server._session_billing_info(entry)
                self.assertEqual(b_src, exp_bsrc)
                self.assertEqual(b_lbl, exp_blbl)

    def test_genuine_claude_models_still_report_claude_plan(self):
        models = ("claude-sonnet-4-5", "claude-opus-4-6", "claude-haiku-4-5")
        sid_by_model = {}
        for idx, model in enumerate(models, start=1):
            sid = f"bbbb000{idx}-1111-2222-3333-444444444444"
            sid_by_model[model] = sid
            self._write_transcript(
                self.projects_dir,
                "C--code-wolfepack",
                f"{sid}.jsonl",
                prompt=f"Native Claude task on {model}",
                model=model,
                session_id=sid,
            )

        self._clear_scan_caches()
        sessions = _server._list_sessions()
        by_sid = {s.get("session_id"): s for s in sessions}

        for model in models:
            with self.subTest(model=model):
                sess = by_sid[sid_by_model[model]]
                self.assertEqual(sess["provider_id"], "claude")
                self.assertEqual(sess["billing_source"], "plan")
                self.assertEqual(sess["billing_label"], "Claude Plan")
                self.assertEqual(sess["stats"]["cost_mode"], "plan")
                self.assertTrue(sess["uses_claude_model"])

    def test_session_items_detail_reports_openrouter_billing(self):
        sid = "cccc0001-1111-2222-3333-444444444444"
        path = self._write_transcript(
            self.ccr_projects,
            "C--code-wolfepack",
            f"{sid}.jsonl",
            prompt="[HEADLESS PUP GUARDRAIL: Prefer native tools.]\n\nCheck single-session detail",
            model="deepseek/deepseek-v4.1-flash",
            session_id=sid,
        )
        self._clear_scan_caches()
        rel, root_tag = _server._transcript_rel(path)
        encoded_key = _server.encode_transcript_id(rel, root_tag)
        src, decoded_key = _server._decode_session_id("claude:" + encoded_key)
        self.assertEqual(src, "claude")
        meta, _items, _total = _server._session_items(src, decoded_key, 0)
        self.assertEqual(meta["provider_id"], "openrouter")
        self.assertEqual(meta["billing_source"], "openrouter_api")
        self.assertEqual(meta["billing_label"], "OpenRouter API")
        self.assertNotIn("HEADLESS", meta["display_title"])
        self.assertNotIn("GUARDRAIL", meta["display_title"])


if __name__ == "__main__":
    unittest.main()
