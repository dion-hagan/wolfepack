#!/usr/bin/env python3
"""Track 1 Milestone 1 test suite: Projects v2, project-scoped bounded memory, and HTTP.

Covers three M1 deliverables end to end:

1. ``projects.py``   — lazy v1->v2 migration, legacy ``cwd`` aliasing, sensitive
   ``extra_dirs`` rejection, strictly-limited in-repo overrides (JSON + YAML),
   ``enrich_projects`` badges, and Model Stack proposals.
2. ``memory_store.py`` — project-scoped bounded memory: storage isolation with zero
   global provider fan-out, token-budget enforcement/clamping, and the optional
   read-only in-repo ``.wolfepack/MEMORY.md`` merge.
3. ``server.py``      — live local HTTP endpoints for projects CRUD, the lightweight
   directory, project memory, isolated reused Alpha seats, stack proposals, and
   ``POST /api/runs/launch`` project assignment + preamble injection.

Hermeticity: every test isolates all storage inside ``tempfile.TemporaryDirectory()``.
Nothing here ever touches ``~/.claude/``, ``~/.wolfepack/``, ``~/.gemini/`` or
``~/.codex/``; the HTTP suite patches ``PROJECTS_PATH``, ``PROJECTS_DIR``,
``ALPHAS_PATH``, ``PROFILES_PATH``, ``RUNS_DIR`` and ``WOLFEDEN_CONFIG_PATH`` and
mocks every launch transport so no real subprocess is spawned.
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
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import council as _council  # noqa: E402
import memory_store as _memory  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


def _write_text(path: pathlib.Path, text: str) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _read_json(path: pathlib.Path) -> dict:
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Project v2 store & migration
# ---------------------------------------------------------------------------


class TestProjectsV2Store(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.repo = self.root / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _load(self):
        return _projects.load_projects_state(path=self.index_path, projects_dir=self.pdir)

    def _write_legacy_index(self):
        legacy = {
            "projects": [
                {
                    "id": "proj_legacy1",
                    "name": "AcmeApp",
                    "description": "Old desc",
                    "cwd": str(self.repo),
                    "status": "active",
                    "color": "#e89c52",
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-02T00:00:00Z",
                }
            ],
            "thread_projects": {"claude:abc": "proj_legacy1"},
        }
        _write_text(self.index_path, json.dumps(legacy, indent=2) + "\n")

    def test_lazy_v1_to_v2_migration_writes_manifest_and_preserves_map(self):
        self._write_legacy_index()
        manifest_path = self.pdir / "proj_legacy1" / "project.json"
        self.assertFalse(manifest_path.is_file(), "no manifest should exist before load")

        # wp-4y0.70: the default model stack is now dynamically resolved instead
        # of a hardcoded "claude". Pin the documented env override so the
        # migrated manifest stays deterministic across machines; dynamic
        # resolution itself is covered by test_wp_4y0_70_provider_agnostic_defaults.
        with mock.patch.dict(os.environ, {"WOLFEPACK_DEFAULT_PROVIDER": "claude"}):
            state = self._load()

        # Lazily seeded v2 manifest.
        self.assertTrue(manifest_path.is_file(), "legacy record should be migrated on load")
        manifest = _read_json(manifest_path)
        self.assertEqual(manifest["version"], _projects.PROJECT_SCHEMA_VERSION)
        self.assertEqual(manifest["root_cwd"], str(self.repo))
        self.assertEqual(manifest["cwd"], manifest["root_cwd"])
        self.assertEqual(manifest["isolation_mode"], "write_fenced")
        self.assertEqual(manifest["extra_dirs"], [])
        self.assertEqual(manifest["bridge_policy"], _projects.DEFAULT_BRIDGE_POLICY)
        self.assertEqual(manifest["model_stack_id"], "claude")
        self.assertRegex(manifest["slug"], r"^[a-z0-9][a-z0-9_-]{0,63}$")
        self.assertEqual(manifest["slug"], "acmeapp")

        # Legacy thread -> project mapping survives the migration.
        self.assertEqual(state["thread_projects"], {"claude:abc": "proj_legacy1"})
        self.assertEqual(state["projects"][0]["id"], "proj_legacy1")

        # The lightweight index is rewritten to v2 shape.
        index = _read_json(self.index_path)
        self.assertEqual(index["thread_projects"], {"claude:abc": "proj_legacy1"})
        self.assertEqual(index["projects"][0]["version"], _projects.PROJECT_SCHEMA_VERSION)

    def test_legacy_cwd_alias_mirrors_root_cwd(self):
        proj, _state = _projects.create_project(
            {"name": "Alias Test", "cwd": str(self.repo)},
            path=self.index_path,
            projects_dir=self.pdir,
        )
        self.assertEqual(proj["root_cwd"], str(self.repo))
        self.assertEqual(proj["cwd"], proj["root_cwd"])

        other = self.root / "moved"
        other.mkdir()
        updated, _st = _projects.update_project(
            proj["id"], {"root_cwd": str(other)}, path=self.index_path, projects_dir=self.pdir
        )
        self.assertEqual(updated["root_cwd"], str(other))
        self.assertEqual(updated["cwd"], str(other))

        # Updating via the legacy alias only also works.
        third = self.root / "moved-again"
        third.mkdir()
        via_alias, _st2 = _projects.update_project(
            proj["id"], {"cwd": str(third)}, path=self.index_path, projects_dir=self.pdir
        )
        self.assertEqual(via_alias["root_cwd"], str(third))
        self.assertEqual(via_alias["cwd"], str(third))

    def test_sensitive_extra_dirs_are_rejected(self):
        home = pathlib.Path.home()
        sensitive = [
            home,
            home / ".ssh",
            home / ".aws",
            home / ".claude",
            home / ".gemini",
            pathlib.Path(self._tmp.name).anchor,
        ]
        for idx, bad in enumerate(sensitive):
            with self.subTest(path=str(bad)):
                with self.assertRaises(ValueError):
                    _projects.create_project(
                        {
                            "name": "Sensitive %d" % idx,
                            "cwd": str(self.repo),
                            "extra_dirs": [str(bad)],
                        },
                        path=self.index_path,
                        projects_dir=self.pdir,
                    )
        # Nothing was created for any rejected payload.
        self.assertEqual(self._load()["projects"], [])

    def test_invalid_extra_dirs_mode_isolation_handle_are_rejected(self):
        with self.assertRaises(ValueError):
            _projects.create_project(
                {
                    "name": "Bad mode",
                    "cwd": str(self.repo),
                    "extra_dirs": [{"path": str(self.repo), "mode": "admin"}],
                },
                path=self.index_path,
                projects_dir=self.pdir,
            )
        with self.assertRaises(ValueError):
            _projects.create_project(
                {"name": "Bad isolation", "cwd": str(self.repo), "isolation_mode": "open"},
                path=self.index_path,
                projects_dir=self.pdir,
            )
        with self.assertRaises(ValueError):
            _projects.create_project(
                {"name": "Bad handle", "cwd": str(self.repo), "lead_alpha_handle": "Bad Handle!"},
                path=self.index_path,
                projects_dir=self.pdir,
            )

    def test_valid_extra_dirs_ro_rw_and_dedup(self):
        ro = self.root / "extra-ro"
        rw = self.root / "extra-rw"
        ro.mkdir()
        rw.mkdir()
        proj, _st = _projects.create_project(
            {
                "name": "Extras",
                "cwd": str(self.repo),
                "extra_dirs": [
                    {"path": str(ro), "mode": "ro"},
                    {"path": str(rw), "mode": "rw"},
                    str(ro),  # duplicate of the first entry: deduped
                ],
            },
            path=self.index_path,
            projects_dir=self.pdir,
        )
        modes = {entry["path"]: entry["mode"] for entry in proj["extra_dirs"]}
        self.assertEqual(modes[str(ro).replace("\\", "/")], "ro")
        self.assertEqual(modes[str(rw).replace("\\", "/")], "rw")
        self.assertEqual(len(proj["extra_dirs"]), 2, "duplicate extra_dirs entry should be dropped")

    # -- In-repo overrides ---------------------------------------------------

    _FORBIDDEN = {
        "root_cwd": "C:/evil/root",
        "cwd": "C:/evil/root",
        "extra_dirs": [{"path": "C:/evil", "mode": "rw"}],
        "isolation_mode": "advisory",
        "model_stack_id": "neon",
        "lead_alpha_handle": "intruder",
        "lead_thread_id": "harness:evil",
        "bridge_policy": {"allow_incoming_dispatch": False, "max_dispatch_hops": 9},
    }

    def _seed_project_with_overrides(self, override_filename: str, override_body: str):
        proj, _st = _projects.create_project(
            {
                "name": "Override Probe",
                "description": "Home description",
                "repo_slug": "home/slug",
                "check_cmd": "home-check",
                "cwd": str(self.repo),
                "isolation_mode": "strict",
                "model_stack_id": "claude",
                "lead_alpha_handle": "sara",
                "lead_thread_id": "harness:home",
            },
            path=self.index_path,
            projects_dir=self.pdir,
        )
        _write_text(self.repo / ".wolfepack" / override_filename, override_body)
        return proj

    def _assert_override_precedence(self, proj):
        effective = _projects.get_project(proj["id"], path=self.index_path, projects_dir=self.pdir)
        self.assertIsNotNone(effective)

        # Safe, team-shareable fields are applied and reported.
        self.assertEqual(effective["description"], "Repo description")
        self.assertEqual(effective["repo_slug"], "repo/slug")
        self.assertEqual(effective["check_cmd"], "repo-check")
        self.assertEqual(
            effective["effective_overrides"],
            {"description": "Repo description", "repo_slug": "repo/slug", "check_cmd": "repo-check"},
        )

        # Security / billing / routing fields keep their user-home values.
        self.assertEqual(effective["root_cwd"], str(self.repo))
        self.assertEqual(effective["cwd"], str(self.repo))
        self.assertEqual(effective["extra_dirs"], [])
        self.assertEqual(effective["isolation_mode"], "strict")
        self.assertEqual(effective["model_stack_id"], "claude")
        self.assertEqual(effective["lead_alpha_handle"], "sara")
        self.assertEqual(effective["lead_thread_id"], "harness:home")
        self.assertEqual(effective["bridge_policy"], _projects.DEFAULT_BRIDGE_POLICY)

        # The on-disk manifest is never mutated by a repo override.
        manifest = _read_json(self.pdir / proj["id"] / "project.json")
        self.assertEqual(manifest["description"], "Home description")
        self.assertEqual(manifest["root_cwd"], str(self.repo))
        self.assertEqual(manifest["isolation_mode"], "strict")
        self.assertEqual(manifest["model_stack_id"], "claude")

        # ``enrich_projects`` surfaces the same safe precedence.
        enriched = _projects.enrich_projects(
            _projects.load_projects_state(path=self.index_path, projects_dir=self.pdir),
            [],
            alphas=[],
            projects_dir=self.pdir,
        )
        item = next(p for p in enriched if p["id"] == proj["id"])
        self.assertEqual(item["description"], "Repo description")
        self.assertEqual(item["model_stack_id"], "claude")
        self.assertEqual(item["isolation_mode"], "strict")
        self.assertEqual(item["effective_overrides"]["check_cmd"], "repo-check")

    def test_repo_json_override_never_widens_security_fields(self):
        body = {
            "description": "Repo description",
            "repo_slug": "repo/slug",
            "check_cmd": "repo-check",
            **self._FORBIDDEN,
        }
        proj = self._seed_project_with_overrides("project.json", json.dumps(body, indent=2) + "\n")
        self._assert_override_precedence(proj)

    def test_repo_yaml_override_parses_comments_and_quotes(self):
        yaml_body = (
            "# Team-shareable overrides for this repo\n"
            "description: \"Repo description\"   # plain prose, quoted\n"
            "repo_slug: 'repo/slug'\n"
            "check_cmd: \"repo-check\"  # runs in CI\n"
            "root_cwd: C:/evil/root\n"
            "cwd: C:/evil/root\n"
            "isolation_mode: advisory\n"
            "model_stack_id: neon\n"
            "lead_alpha_handle: intruder\n"
            "lead_thread_id: harness:evil\n"
            "extra_dirs:\n"
            "  - path: C:/evil\n"
            "    mode: rw\n"
            "bridge_policy:\n"
            "  max_dispatch_hops: 9\n"
        )
        proj = self._seed_project_with_overrides("project.yaml", yaml_body)
        self._assert_override_precedence(proj)

    # -- enrich_projects -----------------------------------------------------

    def test_enrich_projects_reports_v2_fields_and_badges(self):
        proj, _st = _projects.create_project(
            {
                "name": "Enrich Probe",
                "cwd": str(self.repo),
                "lead_alpha_handle": "sara",
                "model_stack_id": "neon",
                "isolation_mode": "strict",
            },
            path=self.index_path,
            projects_dir=self.pdir,
        )
        pid = proj["id"]
        _write_text(
            self.pdir / pid / "inbox.json",
            json.dumps(
                [
                    {"id": "m1", "status": "unread", "body": "hi"},
                    {"id": "m2", "status": "unread", "body": "again"},
                    {"id": "m3", "status": "replied", "body": "done"},
                ],
                indent=2,
            )
            + "\n",
        )
        _write_text(
            self.pdir / pid / "fence-events.jsonl",
            "\n".join(
                json.dumps(ev)
                for ev in (
                    {"kind": "write_blocked", "acked": False},
                    {"kind": "write_blocked", "acked": False},
                    {"kind": "write_blocked", "acked": True},
                )
            )
            + "\n",
        )
        _projects.propose_model_stack(
            pid,
            {"proposed_stack_id": "codex", "rationale": "cheaper reviewers"},
            path=self.index_path,
            projects_dir=self.pdir,
        )
        _projects.assign_thread_project(
            "claude:thread-1", pid, path=self.index_path, projects_dir=self.pdir
        )

        persona = {"handle": "sara", "name": "Sara", "model": "claude-opus"}
        sessions = [
            {
                "id": "claude:thread-1",
                "status": "running",
                "updated_at": "2026-02-01T00:00:00Z",
                "stats": {"est_cost_usd": 1.25, "is_subscription": False, "is_local": False},
            }
        ]
        enriched = _projects.enrich_projects(
            self._load(), sessions, alphas=[persona], projects_dir=self.pdir
        )
        item = next(p for p in enriched if p["id"] == pid)

        self.assertEqual(item["lead_alpha"], persona)
        self.assertEqual(item["model_stack_id"], "neon")
        self.assertEqual(item["isolation_mode"], "strict")
        self.assertIsNotNone(item["pending_stack_proposal"])
        self.assertEqual(item["pending_stack_proposal"]["proposed_stack_id"], "codex")
        self.assertEqual(item["unread_inbox_count"], 2)
        self.assertEqual(item["fence_warning_count"], 2)
        self.assertEqual(item["effective_overrides"], {})
        self.assertEqual(item["thread_count"], 1)
        self.assertEqual(item["running_count"], 1)
        self.assertEqual(item["spend_usd"], 1.25)

    def test_enrich_projects_without_alphas_match_is_none(self):
        proj, _st = _projects.create_project(
            {"name": "No Persona", "cwd": str(self.repo), "lead_alpha_handle": "ghost"},
            path=self.index_path,
            projects_dir=self.pdir,
        )
        enriched = _projects.enrich_projects(self._load(), [], alphas=[], projects_dir=self.pdir)
        item = next(p for p in enriched if p["id"] == proj["id"])
        self.assertIsNone(item["lead_alpha"])
        self.assertEqual(item["unread_inbox_count"], 0)
        self.assertEqual(item["fence_warning_count"], 0)

    # -- Model Stack proposals ----------------------------------------------

    def test_stack_proposal_lifecycle(self):
        proj, _st = _projects.create_project(
            {"name": "Stack Probe", "cwd": str(self.repo), "model_stack_id": "claude"},
            path=self.index_path,
            projects_dir=self.pdir,
        )
        pid = proj["id"]

        first, _s1 = _projects.propose_model_stack(
            pid, {"proposed_stack_id": "neon", "rationale": "faster"},
            path=self.index_path, projects_dir=self.pdir,
        )
        self.assertEqual(first["pending_stack_proposal"]["proposed_stack_id"], "neon")

        # A second proposal replaces the first: only one pending at a time.
        second, _s2 = _projects.propose_model_stack(
            pid, {"proposed_stack_id": "codex", "rationale": "cheaper"},
            path=self.index_path, projects_dir=self.pdir,
        )
        self.assertEqual(second["pending_stack_proposal"]["proposed_stack_id"], "codex")
        self.assertNotEqual(
            second["pending_stack_proposal"]["id"], first["pending_stack_proposal"]["id"]
        )

        # Dismiss preserves the model stack and clears the pending proposal.
        dismissed_proj, resolved, _s3 = _projects.resolve_model_stack_proposal(
            pid, "dismiss", note="not now", path=self.index_path, projects_dir=self.pdir
        )
        self.assertEqual(dismissed_proj["model_stack_id"], "claude")
        self.assertIsNone(dismissed_proj["pending_stack_proposal"])
        self.assertEqual(resolved["status"], "dismissed")
        self.assertEqual(resolved["note"], "not now")

        # Approve atomically updates the model stack and clears the proposal.
        _projects.propose_model_stack(
            pid, {"proposed_stack_id": "neon", "rationale": "faster"},
            path=self.index_path, projects_dir=self.pdir,
        )
        approved_proj, resolved2, _s4 = _projects.resolve_model_stack_proposal(
            pid, "approve", path=self.index_path, projects_dir=self.pdir
        )
        self.assertEqual(approved_proj["model_stack_id"], "neon")
        self.assertIsNone(approved_proj["pending_stack_proposal"])
        self.assertEqual(resolved2["status"], "approved")

        # Resolving with nothing pending is an error.
        with self.assertRaises(ValueError):
            _projects.resolve_model_stack_proposal(
                pid, "approve", path=self.index_path, projects_dir=self.pdir
            )

        # Invalid decisions and payloads are rejected.
        with self.assertRaises(ValueError):
            _projects.resolve_model_stack_proposal(
                pid, "maybe", path=self.index_path, projects_dir=self.pdir
            )
        with self.assertRaises(ValueError):
            _projects.propose_model_stack(
                pid, {"proposed_stack_id": "neon"}, path=self.index_path, projects_dir=self.pdir
            )

    def test_mismatched_manifest_directory_does_not_duplicate_project(self):
        proj, _ = _projects.create_project(
            {"name": "Primary", "root_cwd": str(self.repo), "lead_thread_id": "claude:seed1"},
            path=self.index_path,
            projects_dir=self.pdir,
        )
        # create_project maps an explicit lead_thread_id in thread_projects.
        st0 = _projects.load_projects_state(path=self.index_path, projects_dir=self.pdir)
        self.assertEqual(st0["thread_projects"].get("claude:seed1"), proj["id"])

        # Drop a corrupted sibling directory claiming the same id.
        bad_dir = self.pdir / "proj_mismatch"
        bad_dir.mkdir(parents=True, exist_ok=True)
        _write_text(
            bad_dir / "project.json",
            json.dumps({"id": proj["id"], "name": "Impostor", "root_cwd": str(self.root / "repo-b")}),
        )
        st = _projects.load_projects_state(path=self.index_path, projects_dir=self.pdir)
        ids = [p["id"] for p in st["projects"]]
        self.assertEqual(ids, [proj["id"]])


# ---------------------------------------------------------------------------
# 2. Project-scoped bounded memory
# ---------------------------------------------------------------------------


class TestProjectScopedMemory(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.pdir = self.root / "projects"
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        # Simulate provider config trees so an accidental fan-out would land somewhere.
        (self.home / ".claude" / "rules").mkdir(parents=True, exist_ok=True)
        (self.home / ".gemini").mkdir(parents=True, exist_ok=True)
        (self.home / ".codex").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _save(self, pid, content, **kw):
        return _memory.save_project_memory(
            pid, content, projects_dir=self.pdir, home_dir=self.home, **kw
        )

    def _load(self, pid, **kw):
        return _memory.load_project_memory(
            pid, projects_dir=self.pdir, home_dir=self.home, **kw
        )

    def test_storage_isolation_and_zero_global_fan_out(self):
        self._save("proj_a", "# A\n\nALPHA_SECRET_A\n")
        self._save("proj_b", "# B\n\nALPHA_SECRET_B\n")

        # Memory lands only in the two project dirs.
        a_file = self.pdir / "proj_a" / "MEMORY.md"
        b_file = self.pdir / "proj_b" / "MEMORY.md"
        self.assertTrue(a_file.is_file())
        self.assertTrue(b_file.is_file())
        self.assertIn("ALPHA_SECRET_A", a_file.read_text(encoding="utf-8"))
        self.assertIn("ALPHA_SECRET_B", b_file.read_text(encoding="utf-8"))

        # Zero global fan-out: no provider rule files were written.
        self.assertFalse((self.home / ".claude" / "rules" / "wolfepack-memory.md").exists())
        self.assertEqual(list((self.home / ".gemini").rglob("*")), [])
        self.assertFalse((self.home / ".codex" / "AGENTS.md").exists())

        # Preambles never leak across projects.
        resp_a = _memory.render_project_memory_preamble(
            "proj_a", project_name="Project A", projects_dir=self.pdir, home_dir=self.home
        )
        resp_b = _memory.render_project_memory_preamble(
            "proj_b", project_name="Project B", projects_dir=self.pdir, home_dir=self.home
        )
        self.assertIn("ALPHA_SECRET_A", resp_a)
        self.assertNotIn("ALPHA_SECRET_B", resp_a)
        self.assertIn("ALPHA_SECRET_B", resp_b)
        self.assertNotIn("ALPHA_SECRET_A", resp_b)

        state_a = self._load("proj_a")
        self.assertFalse(state_a["global_sync"])
        self.assertEqual(state_a["project_id"], "proj_a")

    def test_default_budget_and_clamping(self):
        state = self._load("proj_default")
        self.assertEqual(state["budget"], _memory.DEFAULT_PROJECT_MEMORY_BUDGET)
        self.assertEqual(state["budget"], 1200)

        # Budgets clamp into 200..4000.
        self._save("proj_high", "# small\n", budget=999999)
        cfg = _read_json(self.pdir / "proj_high" / "memory-config.json")
        self.assertEqual(cfg["budget"], _memory.MAX_PROJECT_MEMORY_BUDGET)
        self.assertEqual(cfg["budget"], 4000)

        self._save("proj_low", "# small\n", budget=1)
        cfg_low = _read_json(self.pdir / "proj_low" / "memory-config.json")
        self.assertEqual(cfg_low["budget"], _memory.MIN_PROJECT_MEMORY_BUDGET)
        self.assertEqual(cfg_low["budget"], 200)

    def test_over_budget_raises_unless_forced(self):
        big = "word " * 4000  # comfortably past the 1200-token default

        with self.assertRaises(_memory.BudgetExceededError) as ctx:
            self._save("proj_over", big)
        self.assertEqual(ctx.exception.kind, "project_memory")
        self.assertEqual(ctx.exception.budget, _memory.DEFAULT_PROJECT_MEMORY_BUDGET)
        self.assertGreater(ctx.exception.overflow, 0)

        # Nothing was written when the budget was exceeded.
        self.assertFalse((self.pdir / "proj_over" / "MEMORY.md").exists())

        # force=True bypasses the budget.
        forced = self._save("proj_over", big, force=True)
        self.assertTrue(forced["exists"])
        self.assertEqual(forced["status"], "over")

    def test_invalid_project_ids_are_rejected(self):
        for bad in ("", "../escape", "a/b", "a\\b", "  "):
            with self.subTest(pid=bad):
                with self.assertRaises(ValueError):
                    self._save(bad, "x\n")

    def test_repo_readonly_memory_merges_underneath(self):
        repo = self.root / "repo-a"
        (repo / ".wolfepack").mkdir(parents=True, exist_ok=True)
        _write_text(repo / ".wolfepack" / "MEMORY.md", "# Repo\n\nREPO_ONLY_FACTS\n")

        self._save("proj_repo", "# Project\n\nHOME_PROJECT_FACTS\n", root_cwd=repo)
        state = self._load("proj_repo", root_cwd=repo)

        self.assertTrue(state["has_repo_memory"])
        self.assertTrue(state["repo_readonly"])
        self.assertEqual(state["repo_path"], str(repo / ".wolfepack" / "MEMORY.md"))
        self.assertIn("REPO_ONLY_FACTS", state["repo_content"])

        combined = state["combined_content"]
        home_idx = combined.index("HOME_PROJECT_FACTS")
        header_idx = combined.index("## In-Repo Project Memory (Read-Only)")
        repo_idx = combined.index("REPO_ONLY_FACTS")
        self.assertLess(home_idx, header_idx, "user-home memory must precede the repo section")
        self.assertLess(header_idx, repo_idx)

    def test_repo_memory_absent_leaves_content_untouched(self):
        repo = self.root / "repo-empty"
        repo.mkdir()
        self._save("proj_norepo", "# Project\n\nONLY_HOME\n", root_cwd=repo)
        state = self._load("proj_norepo", root_cwd=repo)
        self.assertFalse(state["has_repo_memory"])
        self.assertFalse(state["repo_truncated"])
        self.assertEqual(state["combined_content"], state["content"])
        self.assertIn("ONLY_HOME", state["combined_content"])

    def test_repo_memory_is_capped_to_project_token_budget(self):
        repo = self.root / "repo-huge"
        (repo / ".wolfepack").mkdir(parents=True, exist_ok=True)
        huge_repo = "# Huge Repo Memory\n\n" + ("architecture decision detail " * 1500) + "\n"
        _write_text(repo / ".wolfepack" / "MEMORY.md", huge_repo)

        self._save("proj_capped", "# Home\n\nKEEP_HOME_FACT\n", root_cwd=repo)
        state = self._load("proj_capped", root_cwd=repo)

        self.assertTrue(state["has_repo_memory"])
        self.assertTrue(state["repo_truncated"])
        self.assertGreater(state["repo_tokens"], state["budget"])
        self.assertLessEqual(state["combined_tokens"], state["budget"])
        self.assertIn("KEEP_HOME_FACT", state["combined_content"])
        self.assertIn("truncated to project memory budget", state["combined_content"])

        preamble = _memory.render_project_memory_preamble(
            "proj_capped", project_name="Capped", root_cwd=repo, projects_dir=self.pdir, home_dir=self.home
        )
        self.assertLessEqual(_memory.estimate_tokens(preamble), state["budget"] + 25)


# ---------------------------------------------------------------------------
# 3. M1 HTTP endpoints, isolated Alpha seats & launch integration
# ---------------------------------------------------------------------------


class _ProjectHTTPCase(unittest.TestCase):
    """Base: a real local server with every storage path and transport isolated."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.runs_dir = self.root / "runs"
        self.config_path = self.root / "wolfeden.json"
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.dir_a = self.root / "dir-a"
        self.dir_b = self.root / "dir-b"
        self.dir_a.mkdir()
        self.dir_b.mkdir()

        self._exit = contextlib.ExitStack()
        self.addCleanup(self._exit.close)

        def _patch(obj, name, value):
            self._exit.enter_context(mock.patch.object(obj, name, value))

        _patch(_projects, "PROJECTS_PATH", self.index_path)
        _patch(_projects, "PROJECTS_DIR", self.pdir)
        _patch(_council, "ALPHAS_PATH", self.alphas_path)
        _patch(_providers, "PROFILES_PATH", self.profiles_path)
        _patch(_server, "RUNS_DIR", self.runs_dir)
        _patch(_server, "WOLFEDEN_CONFIG_PATH", self.config_path)

        # Never spawn a real subprocess or hit a real transport.
        self.run_counter = {"n": 0}

        def _next_run_id():
            self.run_counter["n"] += 1
            return "seat-run-%d" % self.run_counter["n"]

        self.warm = mock.Mock()
        self.agy = mock.Mock()
        self.worker = mock.Mock(return_value=mock.Mock(pid=4242))
        _patch(_server, "_new_run_id", _next_run_id)
        _patch(_server, "_compute_spend_guard", lambda *a, **k: {
            "effective_low_spend": False, "maintenance_mode": False, "failover_policy": {},
        })
        _patch(_server, "_read_wolfeden_config", lambda *a, **k: {"warm_sessions_enabled": True})
        _patch(_server, "_capture_turn_checkpoint_safe", mock.Mock())
        _patch(_server, "_record_launch_event", mock.Mock())
        _patch(_server, "_find_claude_exe", lambda: "C:/fake/claude.exe")
        _patch(_server, "_WARM_POOL", mock.Mock(send_message=self.warm))
        _patch(_server, "_list_sessions", lambda: [])
        _patch(_server, "_spawn_agy_run_thread", self.agy)
        _patch(_server, "_launch_worker", self.worker)
        _patch(_providers, "resolve_execution_route", lambda *a, **k: {"transport": "claude_cli"})

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.port

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def _req(self, method, path, body=None, timeout=15):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        # These fixtures model the owner's browser driving the UI. H9 (wp-h9q.2)
        # gates every mutating route behind the per-process Human session token,
        # so a tokenless owner request would 401 before reaching the handler.
        headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw) if raw else {}

    def _create_project(self, name, **extra):
        body = {"name": name, "cwd": str(self.dir_a)}
        body.update(extra)
        code, resp = self._req("POST", "/api/projects", body)
        self.assertEqual(code, 201, resp)
        return resp["project"]

    def _seed_alpha(self, handle="sara", name="Sara", model="claude-opus"):
        _write_text(
            self.alphas_path,
            json.dumps([{"handle": handle, "name": name, "gender": "neutral",
                         "traits": ["careful"], "model": model}], indent=2) + "\n",
        )


class TestProjectsV2HTTP(_ProjectHTTPCase):
    def test_projects_crud_and_sensitive_extra_dirs(self):
        proj = self._create_project(
            "CRUD Probe", root_cwd=str(self.dir_a), model_stack_id="claude",
            isolation_mode="strict", lead_alpha_handle="sara",
        )
        self.assertEqual(proj["version"], _projects.PROJECT_SCHEMA_VERSION)
        self.assertEqual(proj["model_stack_id"], "claude")
        self.assertEqual(proj["isolation_mode"], "strict")

        code, listing = self._req("GET", "/api/projects")
        self.assertEqual(code, 200)
        self.assertIn("projects", listing)
        self.assertIn("thread_projects", listing)
        item = next(p for p in listing["projects"] if p["id"] == proj["id"])
        self.assertEqual(item["model_stack_id"], "claude")
        self.assertEqual(item["isolation_mode"], "strict")

        code, patched = self._req(
            "PATCH", "/api/projects/%s" % proj["id"], {"name": "CRUD Renamed"}
        )
        self.assertEqual(code, 200)
        self.assertEqual(patched["project"]["name"], "CRUD Renamed")

        # Sensitive extra_dirs are refused with 400.
        code, err = self._req(
            "POST", "/api/projects",
            {"name": "Bad extras", "cwd": str(self.dir_a),
             "extra_dirs": [str(pathlib.Path.home() / ".ssh")]},
        )
        self.assertEqual(code, 400, err)

        code, gone = self._req("DELETE", "/api/projects/%s" % proj["id"])
        self.assertEqual(code, 200)
        self.assertEqual(gone["deleted"]["id"], proj["id"])
        code, missing = self._req("DELETE", "/api/projects/%s" % proj["id"])
        self.assertEqual(code, 404)

    def test_directory_is_lightweight(self):
        self._create_project("Directory A", root_cwd=str(self.dir_a), lead_alpha_handle="sara")
        self._create_project("Directory B", root_cwd=str(self.dir_b), model_stack_id="neon")

        code, resp = self._req("GET", "/api/projects/directory")
        self.assertEqual(code, 200)
        entries = resp["projects"]
        self.assertEqual(len(entries), 2)
        expected = {"id", "slug", "name", "status", "lead_alpha_handle",
                    "model_stack_id", "description"}
        for item in entries:
            self.assertEqual(set(item.keys()), expected)
            self.assertNotIn("thread_ids", item)
            self.assertNotIn("extra_dirs", item)
            self.assertNotIn("spend_usd", item)

    def test_project_memory_get_put_budget_and_404(self):
        proj = self._create_project("Memory Probe", root_cwd=str(self.dir_a))
        pid = proj["id"]

        code, empty = self._req("GET", "/api/projects/%s/memory" % pid)
        self.assertEqual(code, 200)
        self.assertFalse(empty["exists"])
        self.assertEqual(empty["budget"], 1200)
        self.assertFalse(empty["global_sync"])

        code, saved = self._req(
            "PUT", "/api/projects/%s/memory" % pid, {"content": "# Probe\n\nPROBE_FACT\n"}
        )
        self.assertEqual(code, 200)
        self.assertTrue(saved["ok"])

        code, fetched = self._req("GET", "/api/projects/%s/memory" % pid)
        self.assertEqual(code, 200)
        self.assertTrue(fetched["exists"])
        self.assertIn("PROBE_FACT", fetched["content"])

        code, over = self._req(
            "PUT", "/api/projects/%s/memory" % pid, {"content": "word " * 4000}
        )
        self.assertEqual(code, 422)
        self.assertEqual(over["code"], "BUDGET_EXCEEDED")
        self.assertGreater(over["overflow"], 0)

        code, forced = self._req(
            "PUT", "/api/projects/%s/memory" % pid, {"content": "word " * 4000, "force": True}
        )
        self.assertEqual(code, 200)
        self.assertEqual(forced["status"], "over")

        code, unknown_get = self._req("GET", "/api/projects/proj_missing/memory")
        self.assertEqual(code, 404)
        code, unknown_put = self._req(
            "PUT", "/api/projects/proj_missing/memory", {"content": "x\n"}
        )
        self.assertEqual(code, 404)

    def test_seats_reuse_persona_across_projects_without_duplicates(self):
        self._seed_alpha("sara", "Sara", model="claude-opus")
        roster_before = len(_council.list_alphas())

        proj_a = self._create_project(
            "Project A", root_cwd=str(self.dir_a), lead_alpha_handle="sara",
            model_stack_id="claude",
        )
        proj_b = self._create_project(
            "Project B", root_cwd=str(self.dir_b), lead_alpha_handle="sara",
            model_stack_id="neon",
        )
        self._req("PUT", "/api/projects/%s/memory" % proj_a["id"],
                  {"content": "# A\n\nALPHA_SECRET_A\n"})
        self._req("PUT", "/api/projects/%s/memory" % proj_b["id"],
                  {"content": "# B\n\nALPHA_SECRET_B\n"})

        calls_before = self.warm.call_count
        code_a, seat_a = self._req("POST", "/api/projects/%s/seat/launch" % proj_a["id"], {})
        self.assertEqual(code_a, 202, seat_a)
        code_b, seat_b = self._req("POST", "/api/projects/%s/seat/launch" % proj_b["id"], {})
        self.assertEqual(code_b, 202, seat_b)

        self.assertFalse(seat_a["reused"])
        self.assertFalse(seat_b["reused"])
        tid_a, tid_b = seat_a["thread_id"], seat_b["thread_id"]
        self.assertNotEqual(tid_a, tid_b)

        self.assertEqual(self.warm.call_count, calls_before + 2)
        launch_a, launch_b = (c.kwargs for c in self.warm.call_args_list[-2:])

        # Seat A: Claude stack alpha model, dir_a, only Project A's memory.
        self.assertEqual(launch_a["cwd"], str(self.dir_a))
        self.assertEqual(launch_a["model"], "claude-opus")
        self.assertIn("ALPHA_SECRET_A", launch_a["prompt_text"])
        self.assertNotIn("ALPHA_SECRET_B", launch_a["prompt_text"])
        self.assertNotIn("@", launch_a["prompt_text"])

        # Seat B: Neon stack alpha model, dir_b, only Project B's memory.
        self.assertEqual(launch_b["cwd"], str(self.dir_b))
        self.assertEqual(launch_b["model"], "antigravity-pro")
        self.assertIn("ALPHA_SECRET_B", launch_b["prompt_text"])
        self.assertNotIn("ALPHA_SECRET_A", launch_b["prompt_text"])

        # No duplicate roster entry was created for the reused persona.
        self.assertEqual(len(_council.list_alphas()), roster_before)

        # Locked seat -> project mapping and per-project lead thread ids.
        code, listing = self._req("GET", "/api/projects")
        self.assertEqual(code, 200)
        tp = listing["thread_projects"]
        self.assertEqual(tp[tid_a], proj_a["id"])
        self.assertEqual(tp[tid_b], proj_b["id"])
        by_id = {p["id"]: p for p in listing["projects"]}
        self.assertEqual(by_id[proj_a["id"]]["lead_thread_id"], tid_a)
        self.assertEqual(by_id[proj_b["id"]]["lead_thread_id"], tid_b)

        # A live seat is reused: 200 + same thread id + no new launch.
        with mock.patch.object(
            _server, "_list_sessions",
            lambda: [{"id": tid_a, "status": "idle", "alias_ids": []}],
        ):
            code_re, reuse = self._req("POST", "/api/projects/%s/seat/launch" % proj_a["id"], {})
        self.assertEqual(code_re, 200, reuse)
        self.assertTrue(reuse["reused"])
        self.assertEqual(reuse["thread_id"], tid_a)
        self.assertEqual(self.warm.call_count, calls_before + 2, "reuse must not launch again")

    def test_stack_proposal_http_endpoints(self):
        proj = self._create_project("Stack HTTP", root_cwd=str(self.dir_a), model_stack_id="claude")
        pid = proj["id"]

        code, bad = self._req(
            "POST", "/api/projects/%s/stack-proposal" % pid,
            {"proposed_stack_id": "nonexistent-stack", "rationale": "why not"},
        )
        self.assertEqual(code, 400)
        self.assertIn("unknown model stack", bad["error"])

        code, proposed = self._req(
            "POST", "/api/projects/%s/stack-proposal" % pid,
            {"proposed_stack_id": "neon", "rationale": "faster"},
        )
        self.assertEqual(code, 201)
        self.assertEqual(proposed["proposal"]["proposed_stack_id"], "neon")

        code, dismissed = self._req(
            "POST", "/api/projects/%s/stack-proposal/resolve" % pid,
            {"decision": "dismiss", "note": "keep claude"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(dismissed["project"]["model_stack_id"], "claude")
        self.assertIsNone(dismissed["project"]["pending_stack_proposal"])
        self.assertEqual(dismissed["proposal"]["status"], "dismissed")

        self._req(
            "POST", "/api/projects/%s/stack-proposal" % pid,
            {"proposed_stack_id": "neon", "rationale": "revisit"},
        )
        code, approved = self._req(
            "POST", "/api/projects/%s/stack-proposal/resolve" % pid, {"decision": "approve"}
        )
        self.assertEqual(code, 200)
        self.assertEqual(approved["project"]["model_stack_id"], "neon")
        self.assertIsNone(approved["project"]["pending_stack_proposal"])

        code, invalid = self._req(
            "POST", "/api/projects/%s/stack-proposal/resolve" % pid, {"decision": "maybe"}
        )
        self.assertEqual(code, 400)

    def test_runs_launch_with_project_id_assigns_and_injects_preamble(self):
        proj = self._create_project("Launch Probe", root_cwd=str(self.dir_a))
        pid = proj["id"]
        self._req("PUT", "/api/projects/%s/memory" % pid,
                  {"content": "# Launch\n\nLAUNCH_PROJECT_FACT\n"})

        calls_before = self.warm.call_count
        raw_prompt = "Fix the flaky scheduler test in the nightly pipeline please"
        code, launched = self._req(
            "POST", "/api/runs/launch",
            {
                "model": "claude-opus",
                "cwd": str(self.dir_a),
                "permission_mode": "acceptEdits",
                "prompt": raw_prompt,
                "project_id": pid,
            },
        )
        self.assertEqual(code, 202, launched)
        run_id = launched["run_id"]
        self.assertEqual(self.warm.call_count, calls_before + 1)
        dispatched = self.warm.call_args_list[-1].kwargs

        # Bounded project memory preamble was injected into the dispatched prompt.
        self.assertIn("LAUNCH_PROJECT_FACT", dispatched["prompt_text"])
        self.assertIn("Project Memory", dispatched["prompt_text"])

        # The launched thread is assigned to the project.
        code, listing = self._req("GET", "/api/projects")
        self.assertEqual(listing["thread_projects"]["harness:%s" % run_id], pid)

        # ``project_id`` is stamped into the run's meta sidecar.
        meta = _read_json(self.runs_dir / ("%s.meta.json" % run_id))
        self.assertEqual(meta["project_id"], pid)
        # Auto-derived label keeps the raw user prompt, not the injected preamble.
        self.assertTrue(meta["label"])
        self.assertTrue(raw_prompt.startswith(meta["label"]))

    def test_seat_launch_reboots_when_stopped_archived_or_wrong_project(self):
        self._seed_alpha("sara", "Sara", model="claude-opus")
        proj_a = self._create_project(
            "Reboot A", root_cwd=str(self.dir_a), lead_alpha_handle="sara", model_stack_id="claude"
        )
        proj_b = self._create_project(
            "Reboot B", root_cwd=str(self.dir_b), lead_alpha_handle="sara", model_stack_id="claude"
        )

        # Initial boot -> 202
        c1, r1 = self._req("POST", "/api/projects/%s/seat/launch" % proj_a["id"], {})
        self.assertEqual(c1, 202, r1)
        tid1 = r1["thread_id"]

        # Stopped seat is NOT reused -> boots fresh 202.
        with mock.patch.object(
            _server, "_list_sessions",
            lambda: [{"id": tid1, "status": "stopped", "alias_ids": []}],
        ):
            c2, r2 = self._req("POST", "/api/projects/%s/seat/launch" % proj_a["id"], {})
        self.assertEqual(c2, 202, r2)
        self.assertFalse(r2["reused"])
        tid2 = r2["thread_id"]
        self.assertNotEqual(tid2, tid1)

        # Archived seat is NOT reused -> boots fresh 202.
        with mock.patch.object(
            _server, "_list_sessions",
            lambda: [{"id": tid2, "status": "done", "archived": True, "alias_ids": []}],
        ):
            c3, r3 = self._req("POST", "/api/projects/%s/seat/launch" % proj_a["id"], {})
        self.assertEqual(c3, 202, r3)
        self.assertFalse(r3["reused"])
        tid3 = r3["thread_id"]
        self.assertNotEqual(tid3, tid2)

        # Thread reassigned to another project is NOT reused for proj_a.
        self._req("POST", "/api/projects/assign", {"thread_id": tid3, "project_id": proj_b["id"]})
        with mock.patch.object(
            _server, "_list_sessions",
            lambda: [{"id": tid3, "status": "running", "alias_ids": []}],
        ):
            c4, r4 = self._req("POST", "/api/projects/%s/seat/launch" % proj_a["id"], {})
        self.assertEqual(c4, 202, r4)
        self.assertFalse(r4["reused"])
        self.assertNotEqual(r4["thread_id"], tid3)

    def test_demo_mode_blocks_m1_write_endpoints(self):
        proj = self._create_project("Demo Guard", root_cwd=str(self.dir_a), lead_alpha_handle="sara")
        pid = proj["id"]
        with mock.patch.object(_server, "DEMO_MODE", True):
            c_dir, d_body = self._req("GET", "/api/projects/directory")
            self.assertEqual(c_dir, 200)
            self.assertEqual(d_body["projects"], [])

            c_mget, _ = self._req("GET", "/api/projects/%s/memory" % pid)
            self.assertEqual(c_mget, 404)

            c_mput, _ = self._req("PUT", "/api/projects/%s/memory" % pid, {"content": "no\n"})
            self.assertEqual(c_mput, 403)

            c_prop, _ = self._req(
                "POST", "/api/projects/%s/stack-proposal" % pid,
                {"proposed_stack_id": "neon", "rationale": "demo"},
            )
            self.assertEqual(c_prop, 403)

            c_res, _ = self._req(
                "POST", "/api/projects/%s/stack-proposal/resolve" % pid, {"decision": "approve"}
            )
            self.assertEqual(c_res, 403)

            c_seat, _ = self._req("POST", "/api/projects/%s/seat/launch" % pid, {})
            self.assertEqual(c_seat, 403)


class _MiscHTTPGuards(_ProjectHTTPCase):
    """A couple of cheap cross-cutting guards for the projects surface."""

    def test_assign_then_unassign_thread(self):
        proj = self._create_project("Assign Probe", root_cwd=str(self.dir_a))
        code, resp = self._req(
            "POST", "/api/projects/assign",
            {"thread_id": "claude:xyz", "project_id": proj["id"]},
        )
        self.assertEqual(code, 200)
        self.assertEqual(resp["thread_projects"]["claude:xyz"], proj["id"])

        code, resp2 = self._req(
            "POST", "/api/projects/assign", {"thread_id": "claude:xyz", "project_id": ""}
        )
        self.assertEqual(code, 200)
        self.assertNotIn("claude:xyz", resp2["thread_projects"])

        code, missing = self._req(
            "POST", "/api/projects/assign",
            {"thread_id": "claude:xyz", "project_id": "proj_missing"},
        )
        self.assertEqual(code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
