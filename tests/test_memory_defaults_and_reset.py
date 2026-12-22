"""Hermetic tests for wp-36c.3 Phase 1: the repo-default ``templates/memory/*``
starter templates, the ``memory_store`` reset/defaults helpers
(``get_repo_default`` / ``get_clear_template`` / ``reset_memory_doc`` /
``get_defaults_bundle`` / template-based seeding in ``ensure_initialized``),
and the ``scripts/sync-memory.py`` ``--reset-defaults`` / ``--clear`` CLI flags.

Every test runs inside a ``tempfile.TemporaryDirectory()`` sandbox: the live
``~/.claude``, ``~/.gemini``, ``~/.codex`` and ``~/.wolfepack`` directories are
never read or written, and child processes get an env scrubbed of every path
override (``CLAUDE_HOME`` / ``GEMINI_CONFIG_DIR`` / ``CODEX_HOME`` /
``WOLFEPACK_DIR`` / ``WOLFEPACK_MEMORY_DIR``) with explicit path flags passed
instead. The only repo-side access is read-only (the shipped templates).

The shared test-state sandbox is activated BEFORE any ``packages/wolfeden``
module is imported, so module-level constants are already redirected when
``memory_store`` loads.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Activate the shared sandbox BEFORE importing any packages/wolfeden module.
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import memory_store  # noqa: E402  (packages/wolfeden is on sys.path via _isolation)

SYNC_MEMORY = REPO_ROOT / "scripts" / "sync-memory.py"
TEMPLATES_DIR = REPO_ROOT / "templates" / "memory"

# Strict guard: repo-default templates ship to every install and must carry no
# personal names, private repo/product names, local drive paths, GPU models or
# timezone specifics (case-insensitive substring match).
FORBIDDEN_TEMPLATE_STRINGS = (
    "dion",
    "beatstash",
    "dual-video-wall",
    "rtx 5090",
    "5090",
    "c:\\",
    "e:\\",
    "america/los_angeles",
    " pt",
    "pacific",
    "halo",
)

# Env vars that could redirect a child process at the live home; scrubbed from
# every subprocess env so tests pass explicit path flags instead.
_LIVE_ENV_VARS = (
    "CLAUDE_HOME",
    "GEMINI_CONFIG_DIR",
    "CODEX_HOME",
    "WOLFEPACK_DIR",
    "WOLFEPACK_MEMORY_DIR",
)


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in _LIVE_ENV_VARS:
        env.pop(key, None)
    return env


def _run_sync_memory(args: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SYNC_MEMORY), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=_clean_env(),
    )


def _files_under(root: pathlib.Path) -> list[pathlib.Path]:
    if not root.exists():
        return []
    return [p for p in sorted(root.rglob("*")) if p.is_file()]


def _write(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------------
# Shipped templates
# ---------------------------------------------------------------------------


class TestRepoDefaultTemplates(unittest.TestCase):
    """templates/memory/* ship sanitized, budget-fitting starter docs."""

    def test_templates_fit_default_budgets(self) -> None:
        budgets = {
            "RULES.md": memory_store.DEFAULT_RULES_BUDGET,
            "USER.md": memory_store.DEFAULT_USER_BUDGET,
            "MEMORY.md": memory_store.DEFAULT_MEMORY_BUDGET,
        }
        for name, budget in budgets.items():
            with self.subTest(name):
                raw = (TEMPLATES_DIR / name).read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{name} has a BOM")
                self.assertNotIn(b"\r\n", raw, f"{name} has CRLF line endings")
                text = raw.decode("utf-8")
                tokens = memory_store.estimate_tokens(memory_store._normalize_text(text))
                self.assertLessEqual(tokens, budget, f"{name}: {tokens} > {budget} tokens")

    def test_templates_are_sanitized(self) -> None:
        for name in ("RULES.md", "USER.md", "MEMORY.md"):
            with self.subTest(name):
                text = (TEMPLATES_DIR / name).read_text(encoding="utf-8").lower()
                for bad in FORBIDDEN_TEMPLATE_STRINGS:
                    self.assertNotIn(bad, text, f"{name} contains forbidden string {bad!r}")

    def test_get_repo_default_reads_templates_and_falls_back(self) -> None:
        for kind, name in (("rules", "RULES.md"), ("user", "USER.md"), ("memory", "MEMORY.md")):
            with self.subTest(kind):
                expected = memory_store._normalize_text(
                    (TEMPLATES_DIR / name).read_text(encoding="utf-8")
                )
                self.assertEqual(memory_store.get_repo_default(kind), expected)
        # Missing template file -> built-in fallback constant.
        with tempfile.TemporaryDirectory() as td:
            empty = pathlib.Path(td)
            self.assertEqual(
                memory_store.get_repo_default("rules", templates_dir=empty),
                memory_store._normalize_text(memory_store.DEFAULT_RULES_TEMPLATE),
            )
        with self.assertRaises(ValueError):
            memory_store.get_repo_default("bogus")

    def test_rules_template_parses_as_dated_ledger_entries(self) -> None:
        entries = memory_store.parse_rules_entries(
            (TEMPLATES_DIR / "RULES.md").read_text(encoding="utf-8")
        )
        self.assertGreaterEqual(len(entries), 1)
        for entry in entries:
            # ``raw`` renders as ``- [date] rule``.
            self.assertRegex(entry["raw"], r"^- \[\d{4}-\d{2}-\d{2}\]")
            self.assertTrue(entry["date"])

    def test_get_clear_template_stubs(self) -> None:
        for kind in ("rules", "user", "memory"):
            with self.subTest(kind):
                stub = memory_store.get_clear_template(kind)
                self.assertTrue(stub.startswith("#"), "stub must be a valid Markdown header")
                self.assertTrue(stub.strip(), "stub must never be empty (0-byte file)")
                # Comment-only body: the rules ledger parser reads it as zero entries.
                self.assertEqual(memory_store.parse_rules_entries(stub), [])
                self.assertLessEqual(
                    memory_store.estimate_tokens(stub), memory_store.DEFAULT_RULES_BUDGET
                )
        with self.assertRaises(ValueError):
            memory_store.get_clear_template("bogus")


# ---------------------------------------------------------------------------
# ensure_initialized seeds from the repo templates
# ---------------------------------------------------------------------------


class TestEnsureInitializedSeeding(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.mem = self.root / "mem"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_fresh_init_seeds_from_repo_templates(self) -> None:
        memory_store.ensure_initialized(self.mem)
        budgets = {"rules": memory_store.DEFAULT_RULES_BUDGET,
                   "user": memory_store.DEFAULT_USER_BUDGET,
                   "memory": memory_store.DEFAULT_MEMORY_BUDGET}
        for kind, name in (("rules", "RULES.md"), ("user", "USER.md"), ("memory", "MEMORY.md")):
            with self.subTest(kind):
                seeded = (self.mem / name).read_text(encoding="utf-8")
                self.assertEqual(seeded, memory_store.get_repo_default(kind))
                self.assertLessEqual(
                    memory_store.estimate_tokens(seeded), budgets[kind],
                    f"{name} seed exceeds its {budgets[kind]}-token budget",
                )
        self.assertTrue((self.mem / "config.json").is_file())

    def test_existing_docs_never_overwritten(self) -> None:
        self.mem.mkdir(parents=True)
        custom_rules = "# My Ledger\n\n- [2026-01-01] Local override stays\n"
        _write(self.mem / "RULES.md", custom_rules)
        _write(self.mem / "USER.md", "# My User\n")
        memory_store.ensure_initialized(self.mem)
        # Overrides survive untouched; the one missing doc is still seeded.
        self.assertEqual((self.mem / "RULES.md").read_text(encoding="utf-8"), custom_rules)
        self.assertEqual((self.mem / "USER.md").read_text(encoding="utf-8"), "# My User\n")
        self.assertEqual(
            (self.mem / "MEMORY.md").read_text(encoding="utf-8"),
            memory_store.get_repo_default("memory"),
        )

    def test_templates_dir_override_with_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdir = pathlib.Path(td) / "templates"
            tdir.mkdir()
            _write(tdir / "RULES.md", "# Custom Rules\n\n- custom\n")
            memory_store.ensure_initialized(self.mem, templates_dir=tdir)
            # RULES.md comes from the override dir; USER.md falls back to the
            # built-in constant because the override dir has no USER.md.
            self.assertEqual(
                (self.mem / "RULES.md").read_text(encoding="utf-8"),
                "# Custom Rules\n\n- custom\n",
            )
            self.assertEqual(
                (self.mem / "USER.md").read_text(encoding="utf-8"),
                memory_store._normalize_text(memory_store.DEFAULT_USER_TEMPLATE),
            )


# ---------------------------------------------------------------------------
# reset_memory_doc
# ---------------------------------------------------------------------------


class TestResetMemoryDoc(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.mem = self.root / "mem"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_custom(self) -> None:
        self.mem.mkdir(parents=True, exist_ok=True)
        _write(self.mem / "RULES.md", "# My Ledger\n\n- [2026-01-01] My custom rule\n")

    def test_reset_default_single_doc_backs_up_and_replaces(self) -> None:
        self._seed_custom()
        result = memory_store.reset_memory_doc("rules", memory_dir=self.mem)
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "default")
        self.assertEqual([r["kind"] for r in result["reset"]], ["rules"])
        # Backup snapshot holds the pre-reset content, timestamped by name.
        self.assertEqual(list(result["backups"]), ["rules"])
        backup_path = pathlib.Path(result["backups"]["rules"])
        self.assertTrue(backup_path.is_file())
        self.assertRegex(backup_path.name, r"^RULES-\d{8}T\d{6}Z\.md$")
        self.assertIn("My custom rule", backup_path.read_text(encoding="utf-8"))
        # The doc now carries the repo default; untouched siblings stay absent.
        self.assertEqual(
            (self.mem / "RULES.md").read_text(encoding="utf-8"),
            memory_store.get_repo_default("rules"),
        )
        self.assertFalse((self.mem / "USER.md").exists())
        self.assertFalse((self.mem / "MEMORY.md").exists())

    def test_reset_clear_writes_stub_with_backup(self) -> None:
        self._seed_custom()
        result = memory_store.reset_memory_doc("rules", mode="clear", memory_dir=self.mem)
        self.assertEqual(result["mode"], "clear")
        self.assertEqual(
            (self.mem / "RULES.md").read_text(encoding="utf-8"),
            memory_store.get_clear_template("rules"),
        )
        backup_path = pathlib.Path(result["backups"]["rules"])
        self.assertTrue(backup_path.is_file())
        self.assertIn("My custom rule", backup_path.read_text(encoding="utf-8"))

    def test_reset_all_resets_three_docs_with_backups(self) -> None:
        memory_store.ensure_initialized(self.mem)  # seed all three from repo defaults
        _write(self.mem / "USER.md", "# Mine\n")  # personalize one doc
        result = memory_store.reset_memory_doc("all", memory_dir=self.mem)
        self.assertEqual([r["kind"] for r in result["reset"]], ["user", "memory", "rules"])
        self.assertEqual(set(result["backups"]), {"user", "memory", "rules"})
        for kind, name in (("user", "USER.md"), ("memory", "MEMORY.md"), ("rules", "RULES.md")):
            with self.subTest(kind):
                self.assertEqual(
                    (self.mem / name).read_text(encoding="utf-8"),
                    memory_store.get_repo_default(kind),
                )

    def test_reset_missing_docs_creates_them_without_backup(self) -> None:
        # Fresh (nonexistent) memory dir: reset writes the doc, no backup taken.
        deep = self.root / "deep" / "mem"
        result = memory_store.reset_memory_doc("rules", memory_dir=deep)
        self.assertTrue(result["ok"])
        self.assertEqual(result["backups"], {})
        self.assertFalse(result["reset"][0]["backed_up"])
        self.assertTrue((deep / "RULES.md").is_file())

    def test_reset_empty_doc_skips_backup(self) -> None:
        self.mem.mkdir(parents=True)
        _write(self.mem / "RULES.md", "")  # 0-byte doc: nothing worth backing up
        result = memory_store.reset_memory_doc("rules", memory_dir=self.mem)
        self.assertEqual(result["backups"], {})
        self.assertFalse(result["reset"][0]["backed_up"])
        self.assertTrue((self.mem / "RULES.md").is_file())

    def test_reset_budget_validation_raises_before_writing(self) -> None:
        self._seed_custom()
        _write(self.mem / "config.json", json.dumps({"rules_budget": 100}))
        with self.assertRaises(memory_store.BudgetExceededError):
            memory_store.reset_memory_doc("rules", memory_dir=self.mem)
        # Nothing was written: the custom doc and the absence of a backup survive.
        self.assertIn("My custom rule", (self.mem / "RULES.md").read_text(encoding="utf-8"))
        self.assertFalse((self.mem / "backups").exists())

    def test_reset_rejects_bad_kind_and_mode(self) -> None:
        with self.assertRaises(ValueError):
            memory_store.reset_memory_doc("bogus", memory_dir=self.mem)
        with self.assertRaises(ValueError):
            memory_store.reset_memory_doc("rules", mode="wipe", memory_dir=self.mem)

    def test_reset_auto_sync_fans_out_in_isolated_home(self) -> None:
        home = self.root / "home"
        home.mkdir()
        result = memory_store.reset_memory_doc("rules", memory_dir=self.mem, auto_sync=True, home=home)
        self.assertIsNotNone(result["sync"])
        claude_rules = home / ".claude" / "rules" / "wolfepack-memory.md"
        self.assertTrue(claude_rules.is_file())
        text = claude_rules.read_text(encoding="utf-8")
        self.assertIn("Standing Rules Ledger", text)
        # The synced render carries the reset repo-default rules.
        self.assertIn("Action Cards", text)

    def test_reset_does_not_create_sibling_docs(self) -> None:
        # Resetting one kind never initializes the other two (no ensure_initialized).
        result = memory_store.reset_memory_doc("rules", memory_dir=self.mem)
        self.assertEqual([r["kind"] for r in result["reset"]], ["rules"])
        self.assertFalse((self.mem / "USER.md").exists())
        self.assertFalse((self.mem / "MEMORY.md").exists())
        self.assertFalse((self.mem / "config.json").exists())


# ---------------------------------------------------------------------------
# get_defaults_bundle
# ---------------------------------------------------------------------------


class TestGetDefaultsBundle(unittest.TestCase):
    def test_bundle_shape_and_matches_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mem = pathlib.Path(td) / "mem"
            # Pure read on a missing store: defaults present, current empty,
            # and nothing is created on disk.
            bundle = memory_store.get_defaults_bundle(memory_dir=mem)
            self.assertEqual(set(bundle), {"user", "memory", "rules"})
            self.assertFalse(mem.exists())
            for kind, entry in bundle.items():
                with self.subTest(kind):
                    self.assertEqual(entry["current_content"], "")
                    self.assertEqual(entry["current_tokens"], 0)
                    self.assertFalse(entry["matches_default"])
                    self.assertTrue(entry["default_content"].strip())
                    self.assertEqual(
                        entry["default_tokens"],
                        memory_store.estimate_tokens(entry["default_content"]),
                    )

            # After a reset to defaults, every kind matches.
            memory_store.reset_memory_doc("all", memory_dir=mem)
            bundle2 = memory_store.get_defaults_bundle(memory_dir=mem)
            for kind in ("user", "memory", "rules"):
                with self.subTest(kind):
                    self.assertTrue(bundle2[kind]["matches_default"], kind)

    def test_bundle_reports_override_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mem = pathlib.Path(td) / "mem"
            memory_store.ensure_initialized(mem)
            _write(mem / "RULES.md", "# Mine\n\n- [2026-01-01] Custom\n")
            bundle = memory_store.get_defaults_bundle(memory_dir=mem)
            self.assertFalse(bundle["rules"]["matches_default"])
            self.assertIn("Custom", bundle["rules"]["current_content"])
            self.assertTrue(bundle["user"]["matches_default"])
            self.assertTrue(bundle["memory"]["matches_default"])


# ---------------------------------------------------------------------------
# scripts/sync-memory.py CLI: --reset-defaults / --clear
# ---------------------------------------------------------------------------


class TestSyncMemoryResetCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reset_defaults_cli_writes_repo_default_with_backup(self) -> None:
        mem = self.home / ".wolfepack" / "memory"
        _write(mem / "RULES.md", "# Mine\n\n- [2026-01-01] Custom\n")
        proc = _run_sync_memory(["--reset-defaults", "rules", "--home", str(self.home), "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["mode"], "default")
        self.assertEqual([r["kind"] for r in report["reset"]], ["rules"])
        self.assertTrue(pathlib.Path(report["backups"]["rules"]).is_file())
        self.assertEqual(
            (mem / "RULES.md").read_text(encoding="utf-8"),
            memory_store.get_repo_default("rules"),
        )

    def test_clear_cli_writes_stub(self) -> None:
        mem = self.home / ".wolfepack" / "memory"
        proc = _run_sync_memory(["--clear", "memory", "--home", str(self.home), "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["mode"], "clear")
        self.assertEqual([r["kind"] for r in report["reset"]], ["memory"])
        self.assertEqual(
            (mem / "MEMORY.md").read_text(encoding="utf-8"),
            memory_store.get_clear_template("memory"),
        )

    def test_bare_flag_means_all(self) -> None:
        proc = _run_sync_memory(["--reset-defaults", "--home", str(self.home), "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual([r["kind"] for r in report["reset"]], ["user", "memory", "rules"])
        mem = self.home / ".wolfepack" / "memory"
        for name in ("USER.md", "MEMORY.md", "RULES.md"):
            self.assertTrue((mem / name).is_file(), name)

    def test_dry_run_refused_and_writes_nothing(self) -> None:
        proc = _run_sync_memory(
            ["--dry-run", "--reset-defaults", "rules", "--home", str(self.home), "--json"]
        )
        self.assertEqual(proc.returncode, 1)
        report = json.loads(proc.stdout)
        self.assertFalse(report["ok"])
        self.assertIn("--dry-run", report["error"])
        # Zero files under the fake home: the refusal happened before any write.
        self.assertEqual(_files_under(self.home), [])

    def test_clear_dry_run_also_refused(self) -> None:
        proc = _run_sync_memory(["--dry-run", "--clear", "--home", str(self.home), "--json"])
        self.assertEqual(proc.returncode, 1)
        report = json.loads(proc.stdout)
        self.assertIn("--dry-run", report["error"])

    def test_reset_and_clear_mutually_exclusive(self) -> None:
        proc = _run_sync_memory(
            ["--reset-defaults", "rules", "--clear", "rules", "--home", str(self.home)]
        )
        self.assertEqual(proc.returncode, 2)  # argparse usage error

    def test_reset_cannot_combine_with_rules_or_status(self) -> None:
        for extra in (["--list-rules"], ["--status"], ["--check"], ["--add-rule", "x"]):
            with self.subTest(extra=extra):
                proc = _run_sync_memory(["--reset-defaults", "rules", *extra, "--home", str(self.home)])
                self.assertEqual(proc.returncode, 1)
                self.assertIn("cannot be combined", proc.stderr)

    def test_no_sync_skips_fanout(self) -> None:
        proc = _run_sync_memory(["--clear", "--no-sync", "--home", str(self.home), "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertIsNone(report["sync"])
        self.assertFalse((self.home / ".claude").exists())
        mem = self.home / ".wolfepack" / "memory"
        for name in ("USER.md", "MEMORY.md", "RULES.md"):
            self.assertEqual((mem / name).read_text(encoding="utf-8"), memory_store.get_clear_template(name.split(".")[0]))

    def test_text_output_reports_reset_and_backups(self) -> None:
        mem = self.home / ".wolfepack" / "memory"
        _write(mem / "RULES.md", "# Mine\n\n- [2026-01-01] Custom\n")
        proc = _run_sync_memory(["--reset-defaults", "rules", "--home", str(self.home), "--no-sync"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Reset 1 memory doc(s) (default):", proc.stdout)
        self.assertIn("(backed up)", proc.stdout)
        self.assertIn("backup: rules ->", proc.stdout)
        self.assertIn("--no-sync", proc.stdout)

    def test_reset_defaults_respects_provider_target_and_path_overrides(self) -> None:
        isolated_claude = self.root / "custom-claude-home"
        isolated_claude.mkdir()
        proc = _run_sync_memory(
            [
                "--reset-defaults",
                "rules",
                "--home",
                str(self.home),
                "--claude-home",
                str(isolated_claude),
                "--targets",
                "claude",
                "--json",
            ]
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        written = payload["sync"]["written"]
        self.assertTrue(written)
        for item in written:
            self.assertEqual(item["provider"], "claude")
            self.assertTrue(
                str(pathlib.Path(item["path"]).resolve()).startswith(
                    str(isolated_claude.resolve())
                ),
                f"expected isolated claude home, got {item['path']}",
            )
        self.assertFalse((self.home / ".claude").exists())


if __name__ == "__main__":
    unittest.main()