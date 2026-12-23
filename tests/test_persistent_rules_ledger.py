"""Hermetic tests for the wp-4v5 persistent standing-rules ledger.

Covers the four pieces of Bead ``wp-4v5`` end to end, with zero access to the
live ``~/.claude``, ``~/.gemini``, ``~/.codex`` or ``~/.wolfepack`` state:

1. ``memory_store`` rules-ledger CRUD: dated entries, prefix normalisation,
   dedup / in-place replacement, entry & character bounds, token budget,
   removal, and the ``USER.md`` / excerpt extraction helpers.
2. ``scripts/sync-memory.py`` CLI: pure reads, ``--add-rule`` / ``--remove-rule``
   cross-provider fan-out (Claude, Antigravity, Codex) with user content
   preserved, ``--check`` drift & budget failures, ``--no-sync``, ``--dry-run``
   refusal and ``--status``.
3. ``thread_rotation`` ``[Session Context]`` injection: graceful missing
   stores, template silence, the Standing-Rules section with dedup, hard
   character bounds, the secret-file guard, and
   ``inject_session_start_context`` idempotency.
4. The ``standing-rules`` skill + repo-global defaults: skill validation,
   zero hardcoded checkout literals, hermetic ``sync_skills`` fan-out with
   ``<wolfepack-path>`` substitution, and Rule #10 / #11 template parity.

The shared test-state sandbox is activated BEFORE any ``packages/wolfeden``
module is imported, and every subprocess gets an env scrubbed of the live-home
path overrides (``CLAUDE_HOME`` / ``GEMINI_CONFIG_DIR`` / ``CODEX_HOME`` /
``WOLFEPACK_DIR`` / ``WOLFEPACK_MEMORY_DIR``) with explicit path flags instead.
"""

from __future__ import annotations

import datetime
import importlib.util
import json
import os
import pathlib
import re
import subprocess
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

# Standalone-run bootstrap: activate the shared sandbox before backend imports.
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import memory_store  # noqa: E402  (packages/wolfeden is on sys.path via _isolation)
import prompt_reminders  # noqa: E402
import thread_rotation  # noqa: E402

SYNC_MEMORY = ROOT / "scripts" / "sync-memory.py"


def _load_sync_skills():
    spec = importlib.util.spec_from_file_location(
        "rules_ledger_sync_skills_mod", ROOT / "scripts" / "sync-skills.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


sync_skills_mod = _load_sync_skills()

# Strict guard: no shipped file may hardcode a local wolfepack checkout.
HARDCODED_CHECKOUT_RE = re.compile(rb"c:[/\\]code[/\\]wolfepack", re.IGNORECASE)

# Env vars that could redirect a child process (or an unkwarg'd library call)
# at the live home; scrubbed from every subprocess env so tests pass explicit
# path flags instead. Mirrors tests/test_oob_bootstrap_and_memory_sync.py.
_LIVE_ENV_VARS = (
    "CLAUDE_HOME",
    "GEMINI_CONFIG_DIR",
    "CODEX_HOME",
    "WOLFEPACK_DIR",
    "WOLFEPACK_MEMORY_DIR",
)


def _clean_env(**overrides) -> dict[str, str]:
    env = dict(os.environ)
    for key in _LIVE_ENV_VARS:
        env.pop(key, None)
    env.update({str(k): str(v) for k, v in overrides.items()})
    return env


def _run(cmd: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, *cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=_clean_env(),
    )


def _sync_memory(args: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess:
    return _run([str(SYNC_MEMORY), *args], timeout=timeout)


def _files_under(root: pathlib.Path) -> list[pathlib.Path]:
    if not root.exists():
        return []
    return [p for p in sorted(root.rglob("*")) if p.is_file()]


def _write(path: pathlib.Path, text: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


# ---------------------------------------------------------------------------
# 1. Rules-ledger CRUD, dedup and bounds (packages/wolfeden/memory_store.py)
# ---------------------------------------------------------------------------


class TestRulesLedgerCrudAndBounds(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.mem = self.root / "mem"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_rules(self, lines: list[str]) -> None:
        """Write RULES.md directly under the canonical template header."""
        self.mem.mkdir(parents=True, exist_ok=True)
        _write(
            self.mem / "RULES.md",
            memory_store.DEFAULT_RULES_TEMPLATE + "\n".join(lines) + "\n",
        )

    # --- pure read ----------------------------------------------------------

    def test_read_rules_ledger_missing_dir_is_pure_read(self) -> None:
        res = memory_store.read_rules_ledger(self.mem)
        self.assertFalse(res["exists"])
        self.assertEqual(res["entries"], [])
        self.assertEqual(res["user_rules_entries"], [])
        self.assertEqual(res["tokens"], 0)
        # A pure read creates neither the file nor the canonical directory.
        self.assertFalse(self.mem.exists())
        self.assertEqual(_files_under(self.root), [])

        # Same via home_dir: nothing under the fake home either.
        home = self.root / "home"
        res2 = memory_store.read_rules_ledger(home_dir=home)
        self.assertFalse(res2["exists"])
        self.assertEqual(res2["entries"], [])
        self.assertFalse(home.exists())
        self.assertEqual(_files_under(self.root), [])

    # --- add / normalize / reject -------------------------------------------

    def test_upsert_adds_dated_entry(self) -> None:
        # Start from the entry-less built-in ledger so the wp-36c.3 repo-default
        # starter bullets do not skew the entry counts below.
        self._seed_rules([])
        res = memory_store.upsert_rule_entry(
            "Always use UTC timestamps.", date="2026-12-01", mem_dir=self.mem
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "added")
        self.assertEqual(
            res["entry"],
            {
                "date": "2026-12-01",
                "rule": "Always use UTC timestamps.",
                "raw": "- [2026-12-01] Always use UTC timestamps.",
            },
        )
        self.assertEqual(len(res["entries"]), 1)
        self.assertEqual(res["trimmed_count"], 0)
        text = (self.mem / "RULES.md").read_text(encoding="utf-8")
        self.assertIn("- [2026-12-01] Always use UTC timestamps.", text)

        # No explicit date: today (UTC) is stamped.
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        res2 = memory_store.upsert_rule_entry("Second rule.", mem_dir=self.mem)
        self.assertEqual(res2["entry"]["date"], today)
        self.assertEqual(res2["action"], "added")
        self.assertEqual(len(res2["entries"]), 2)

    def test_upsert_normalizes_leading_bullet_and_date_prefix(self) -> None:
        res = memory_store.upsert_rule_entry(
            "- [2026-01-01] Always use UTC", date="2026-12-20", mem_dir=self.mem
        )
        self.assertEqual(res["entry"]["rule"], "Always use UTC")
        self.assertEqual(res["entry"]["date"], "2026-12-20")
        self.assertEqual(res["entry"]["raw"], "- [2026-12-20] Always use UTC")
        text = (self.mem / "RULES.md").read_text(encoding="utf-8")
        # No double bullet, no stale date left behind.
        self.assertNotIn("2026-01-01", text)
        self.assertNotIn("- -", text)
        self.assertNotIn("[2026-12-20] [2026", text)

        # Date prefix without a bullet and without an explicit date.
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        res2 = memory_store.upsert_rule_entry("[2026-01-01] Prefer uv over pip", mem_dir=self.mem)
        self.assertEqual(res2["entry"]["rule"], "Prefer uv over pip")
        self.assertEqual(res2["entry"]["date"], today)

        # Asterisk bullet normalizes too.
        res3 = memory_store.upsert_rule_entry("* Keep PRs small", mem_dir=self.mem)
        self.assertEqual(res3["entry"]["rule"], "Keep PRs small")

    def test_upsert_rejects_empty_rule(self) -> None:
        # Note: "- " alone collapses to the literal text "-" (whitespace is
        # squashed before bullet stripping), so it is NOT an empty rule.
        for bad in ("", "   ", "- [2026-01-01]"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                memory_store.upsert_rule_entry(bad, mem_dir=self.mem)
        # Nothing was written for any rejected rule.
        self.assertFalse((self.mem / "RULES.md").exists())

    def test_upsert_rejects_invalid_dates(self) -> None:
        for bad in ("not-a-date", "2026-02-30", "2026-13-01", "26-12-20", "2026-12-20T00:00"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                memory_store.upsert_rule_entry("Some rule.", date=bad, mem_dir=self.mem)
        self.assertFalse((self.mem / "RULES.md").exists())

    # --- dedup & in-place replacement ----------------------------------------

    def test_upsert_dedupes_normalized_text_in_place(self) -> None:
        # Entry-less built-in ledger: wp-36c.3 repo-default bullets must not skew counts.
        self._seed_rules([])
        memory_store.upsert_rule_entry(
            "Always use UTC timestamps.", date="2026-12-01", mem_dir=self.mem
        )
        # Different case, spacing and trailing punctuation: same normalized key.
        res = memory_store.upsert_rule_entry(
            "always   use utc timestamps!!", date="2026-12-25", mem_dir=self.mem
        )
        self.assertEqual(res["action"], "updated")
        self.assertEqual(len(res["entries"]), 1)
        self.assertEqual(res["entries"][0]["date"], "2026-12-25")
        self.assertEqual(res["trimmed_count"], 0)
        text = (self.mem / "RULES.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("- [2026-12-25]"), 1)
        self.assertNotIn("2026-12-01", text)

    def test_upsert_bold_tag_replaces_in_place(self) -> None:
        # Entry-less built-in ledger: wp-36c.3 repo-default bullets must not skew counts.
        self._seed_rules([])
        memory_store.upsert_rule_entry(
            "**Reports**: Default to HTML cards.", date="2026-12-01", mem_dir=self.mem
        )
        res = memory_store.upsert_rule_entry(
            "**Reports**: Default to SVG charts.", date="2026-12-21", mem_dir=self.mem
        )
        self.assertEqual(res["action"], "updated")
        self.assertEqual(len(res["entries"]), 1)
        text = (self.mem / "RULES.md").read_text(encoding="utf-8")
        self.assertIn("**Reports**: Default to SVG charts.", text)
        self.assertNotIn("HTML cards", text)

        # A different tag appends instead of replacing.
        res2 = memory_store.upsert_rule_entry("**Deploy**: CI only.", mem_dir=self.mem)
        self.assertEqual(res2["action"], "added")
        self.assertEqual(len(res2["entries"]), 2)

    def test_explicit_match_replaces_and_drops_duplicates(self) -> None:
        self._seed_rules(
            [
                "- [2026-01-01] Deploy via CI only",
                "- [2026-01-02] Never deploy on Fridays",
                "- [2026-01-03] Keep PRs small",
            ]
        )
        res = memory_store.upsert_rule_entry(
            "Deploy through the pipeline.", match="deploy", date="2026-12-20", mem_dir=self.mem
        )
        self.assertEqual(res["action"], "updated")
        # Both "deploy" duplicates are dropped and replaced by the new entry
        # at the first hit's position; the unrelated entry survives.
        self.assertEqual([e["rule"] for e in res["entries"]], ["Deploy through the pipeline.", "Keep PRs small"])
        self.assertEqual(res["trimmed_count"], 0)
        text = (self.mem / "RULES.md").read_text(encoding="utf-8")
        self.assertNotIn("Deploy via CI only", text)
        self.assertNotIn("Never deploy on Fridays", text)
        self.assertIn("Keep PRs small", text)

    # --- bounds ---------------------------------------------------------------

    def test_max_rule_chars_clips_cleanly(self) -> None:
        res = memory_store.upsert_rule_entry(
            "word " * 120, max_rule_chars=100, date="2026-12-01", mem_dir=self.mem
        )
        self.assertLessEqual(len(res["entry"]["rule"]), 100)
        self.assertTrue(res["entry"]["rule"].endswith("..."))
        # Clipped on a word boundary: 19 whole "word"s plus the ellipsis.
        self.assertEqual(res["entry"]["rule"], " ".join(["word"] * 19) + "...")

        # A rule with no spaces at all is hard-clipped to exactly the limit.
        res2 = memory_store.upsert_rule_entry("x" * 500, max_rule_chars=100, mem_dir=self.mem)
        self.assertEqual(len(res2["entry"]["rule"]), 100)
        self.assertTrue(res2["entry"]["rule"].endswith("..."))

    def test_max_entries_trims_oldest_with_exact_count(self) -> None:
        self._seed_rules(
            [
                "- [2026-01-01] Rule one",
                "- [2026-01-02] Rule two",
                "- [2026-01-03] Rule three",
                "- [2026-01-04] Rule four",
                "- [2026-01-05] Rule five",
            ]
        )
        res = memory_store.upsert_rule_entry(
            "Rule six", max_entries=2, date="2026-12-20", mem_dir=self.mem
        )
        self.assertEqual(res["action"], "added")
        self.assertEqual(res["trimmed_count"], 4)
        self.assertEqual([e["rule"] for e in res["entries"]], ["Rule five", "Rule six"])
        text = (self.mem / "RULES.md").read_text(encoding="utf-8")
        self.assertNotIn("Rule one", text)
        self.assertIn("- [2026-12-20] Rule six", text)

        # A second upsert inside the cap trims nothing.
        res2 = memory_store.upsert_rule_entry("Rule seven", max_entries=3, mem_dir=self.mem)
        self.assertEqual(res2["trimmed_count"], 0)
        self.assertEqual(len(res2["entries"]), 3)

    def test_rules_budget_enforced_unless_force(self) -> None:
        self.assertTrue(issubclass(memory_store.BudgetExceededError, ValueError))
        memory_store.ensure_initialized(self.mem)
        memory_store.update_budgets(rules_budget=100, mem_dir=self.mem)

        big = "Standing rule that is quite long. " * 20
        with self.assertRaises(memory_store.BudgetExceededError) as ctx:
            memory_store.upsert_rule_entry(big, mem_dir=self.mem)
        self.assertEqual(ctx.exception.kind, "rules")
        self.assertEqual(ctx.exception.budget, 100)
        self.assertGreater(ctx.exception.tokens, 100)
        # The rejected upsert left RULES.md untouched.
        text = (self.mem / "RULES.md").read_text(encoding="utf-8")
        self.assertNotIn("Standing rule that is quite long", text)

        # force=True goes through even over budget.
        res = memory_store.upsert_rule_entry(big, force=True, mem_dir=self.mem)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "over")
        self.assertIn("Standing rule that is quite long", (self.mem / "RULES.md").read_text(encoding="utf-8"))

    # --- removal ---------------------------------------------------------------

    def test_remove_rule_matches_tag_key_and_substring(self) -> None:
        self._seed_rules(
            [
                "- [2026-01-01] **Reports**: Default to HTML cards",
                "- [2026-01-02] Always use UTC timestamps",
                "- [2026-01-03] Keep pull requests small",
            ]
        )
        # By bold tag (case-insensitive).
        res = memory_store.remove_rule_entry("reports", mem_dir=self.mem)
        self.assertEqual(res["removed_count"], 1)
        self.assertEqual(
            [e["rule"] for e in res["entries"]],
            ["Always use UTC timestamps", "Keep pull requests small"],
        )
        # By exact normalized key (different case and spacing).
        res2 = memory_store.remove_rule_entry("ALWAYS   USE UTC TIMESTAMPS", mem_dir=self.mem)
        self.assertEqual(res2["removed_count"], 1)
        self.assertEqual([e["rule"] for e in res2["entries"]], ["Keep pull requests small"])
        # By case-insensitive substring.
        res3 = memory_store.remove_rule_entry("PULL", mem_dir=self.mem)
        self.assertEqual(res3["removed_count"], 1)
        self.assertEqual(res3["entries"], [])
        text = (self.mem / "RULES.md").read_text(encoding="utf-8")
        self.assertNotIn("pull requests", text)
        # The ledger header survives an empty ledger.
        self.assertIn("# Standing Rules Ledger", text)
        # A non-matching removal is a no-op.
        res4 = memory_store.remove_rule_entry("nothing matches this", mem_dir=self.mem)
        self.assertEqual(res4["removed_count"], 0)

    def test_remove_rule_missing_file_is_noop_and_creates_nothing(self) -> None:
        res = memory_store.remove_rule_entry("anything", mem_dir=self.mem)
        self.assertTrue(res["ok"])
        self.assertEqual(res["removed_count"], 0)
        self.assertEqual(res["entries"], [])
        # A missing RULES.md is a no-op: nothing is created, not even the dir.
        self.assertFalse(self.mem.exists())
        self.assertEqual(_files_under(self.root), [])

    def test_remove_rule_empty_match_raises(self) -> None:
        for bad in ("", "   "):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                memory_store.remove_rule_entry(bad, mem_dir=self.mem)
        self.assertFalse(self.mem.exists())

    # --- USER.md extraction & excerpts ------------------------------------------

    def test_extract_user_rules_entries_headings_fallback_and_template(self) -> None:
        # The untouched default template yields nothing.
        self.assertEqual(
            memory_store.extract_user_rules_entries(memory_store.DEFAULT_USER_TEMPLATE), []
        )
        self.assertEqual(memory_store.extract_user_rules_entries(""), [])
        self.assertEqual(memory_store.extract_user_rules_entries(None), [])

        # Dedicated "## Rules Ledger" heading: bullets and plain prose lines.
        ledgered = (
            "# User Profile (Bounded)\n\n"
            "- Owner preferences, communication style, timezone, and standing habits go here.\n"
            "\n"
            "## Rules Ledger\n\n"
            "- Prefer concise PR descriptions.\n"
            "Always keep tests hermetic.\n"
        )
        entries = memory_store.extract_user_rules_entries(ledgered)
        self.assertEqual(
            [e["rule"] for e in entries],
            ["Prefer concise PR descriptions.", "Always keep tests hermetic."],
        )

        # "## Standing Preferences" is the same dedicated section.
        prefs = "## Standing Preferences\n\n- Timezone: report in UTC.\n"
        self.assertEqual(
            [e["rule"] for e in memory_store.extract_user_rules_entries(prefs)],
            ["Timezone: report in UTC."],
        )

        # No dedicated heading: fall back to every non-template bullet.
        fallback = (
            "# User Profile (Bounded)\n\n"
            "- Owner preferences, communication style, timezone, and standing habits go here.\n"
            "- Keep concise so this file stays within its token budget and prompt-cache friendly.\n"
            "- Custom: sign every commit with a scope.\n"
        )
        self.assertEqual(
            [e["rule"] for e in memory_store.extract_user_rules_entries(fallback)],
            ["Custom: sign every commit with a scope."],
        )

    def test_extract_excerpt_dedupes_with_rules_md_winning(self) -> None:
        rules_text = "# Ledger\n\n- [2026-12-01] Always use UTC\n- [2026-12-02] Keep PRs small\n"
        user_text = "## Rules Ledger\n\n- always   use utc!\n- [2026-11-01] Ship on Fridays\n"
        out = memory_store.extract_rules_excerpt_from_texts(rules_text, user_text)
        # The RULES.md rendering wins; the lowercase USER.md duplicate is dropped.
        self.assertEqual(
            out.splitlines(),
            [
                "- [2026-12-01] Always use UTC",
                "- [2026-12-02] Keep PRs small",
                "- [2026-11-01] Ship on Fridays",
            ],
        )

    def test_extract_excerpt_empty_when_no_rules(self) -> None:
        self.assertEqual(memory_store.extract_rules_excerpt_from_texts("", ""), "")
        self.assertEqual(
            memory_store.extract_rules_excerpt_from_texts(
                memory_store.DEFAULT_RULES_TEMPLATE, memory_store.DEFAULT_USER_TEMPLATE
            ),
            "",
        )
        self.assertEqual(memory_store.extract_rules_excerpt_from_texts(None, None), "")

    def test_extract_excerpt_respects_max_chars(self) -> None:
        rules_text = "\n".join(
            f"- [2026-12-{i:02d}] Rule number {i} that runs quite long to force truncation"
            for i in range(1, 6)
        )
        out = memory_store.extract_rules_excerpt_from_texts(rules_text, "", max_chars=100)
        self.assertLessEqual(len(out), 100)
        self.assertTrue(out.endswith("..."))
        self.assertTrue(out.startswith("- [2026-12-01]"))

        # A single rule outrunning the whole excerpt budget is hard-clipped.
        out2 = memory_store.extract_rules_excerpt_from_texts("- " + "x" * 300, "", max_chars=40)
        self.assertLessEqual(len(out2), 40)
        self.assertTrue(out2.endswith("..."))

        # max_chars below the floor behaves as the floor (40).
        out3 = memory_store.extract_rules_excerpt_from_texts(rules_text, "", max_chars=10)
        self.assertLessEqual(len(out3), 40)


# ---------------------------------------------------------------------------
# 2. scripts/sync-memory.py rules-ledger CLI (subprocess, scrubbed env)
# ---------------------------------------------------------------------------


class TestSyncMemoryRulesFanOut(unittest.TestCase):
    def _sandbox(self, tmp: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
        home = tmp / "home"
        home.mkdir(parents=True, exist_ok=True)
        repo = tmp / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        return home, repo

    def _args(self, home: pathlib.Path, repo: pathlib.Path) -> list[str]:
        return ["--repo", str(repo), "--home", str(home), "--all-targets"]

    def _seed_fresh_ledger(self, home: pathlib.Path) -> None:
        """Pre-write the entry-less built-in RULES.md into the fake home so the
        CLI's ``ensure_initialized`` never seeds the wp-36c.3 repo-default
        starter bullets into this test's ledger-count assertions."""
        rules_md = home / ".wolfepack" / "memory" / "RULES.md"
        rules_md.parent.mkdir(parents=True, exist_ok=True)
        _write(rules_md, memory_store.DEFAULT_RULES_TEMPLATE)

    def _seed_provider_files(self, home: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
        """Pre-seed user-owned provider files: notes + a sibling Codex block."""
        claude_rules = home / ".claude" / "rules"
        claude_rules.mkdir(parents=True, exist_ok=True)
        _write(claude_rules / "wolfepack-memory.md", "# My Claude Notes\n\n- keep this note\n")
        agy_rules = home / ".gemini" / "config" / "plugins" / "wolfepack" / "rules"
        agy_rules.mkdir(parents=True, exist_ok=True)
        _write(agy_rules / "MEMORY.md", "- keep my agy note\n")
        codex_home = home / ".codex"
        codex_home.mkdir(parents=True, exist_ok=True)
        _write(
            codex_home / "AGENTS.md",
            "# Codex Agents\n\n- USER NOTE: keep commits small.\n\n"
            "<!-- WOLFE_STANDING_RULES_START -->\n- Standing rule fixture.\n"
            "<!-- WOLFE_STANDING_RULES_END -->\n",
        )
        return (
            claude_rules / "wolfepack-memory.md",
            agy_rules / "MEMORY.md",
            codex_home / "AGENTS.md",
        )

    def test_list_rules_on_fresh_home_is_pure_read(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            proc = _sync_memory([*self._args(home, repo), "--list-rules", "--json"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            ledger = json.loads(proc.stdout)
            self.assertFalse(ledger["exists"])
            self.assertEqual(ledger["entries"], [])
            self.assertEqual(ledger["user_rules_entries"], [])
            # Zero files written anywhere under the fake home.
            self.assertEqual(_files_under(home), [])

            # Human-readable mode is a pure read too.
            proc2 = _sync_memory([*self._args(home, repo), "--list-rules"])
            self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
            self.assertIn("missing", proc2.stdout)
            self.assertEqual(_files_under(home), [])

    def test_add_rule_fans_out_preserving_user_content(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            claude_file, agy_file, codex_file = self._seed_provider_files(home)
            self._seed_fresh_ledger(home)

            proc = _sync_memory(
                [
                    *self._args(home, repo),
                    "--add-rule", "**Reports**: Default to HTML cards",
                    "--rule-date", "2026-12-20",
                    "--json",
                ]
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["action"], "added")
            self.assertEqual(
                payload["entry"]["raw"], "- [2026-12-20] **Reports**: Default to HTML cards"
            )
            self.assertEqual(len(payload["entries"]), 1)
            self.assertEqual(
                [w["provider"] for w in payload["sync"]["written"]],
                ["claude", "antigravity", "codex"],
            )

            rules_md = home / ".wolfepack" / "memory" / "RULES.md"
            self.assertTrue(rules_md.is_file())
            self.assertIn(
                "- [2026-12-20] **Reports**: Default to HTML cards",
                rules_md.read_text(encoding="utf-8"),
            )

            claude_text = claude_file.read_text(encoding="utf-8")
            agy_text = agy_file.read_text(encoding="utf-8")
            codex_text = codex_file.read_text(encoding="utf-8")
            for name, text in (("claude", claude_text), ("antigravity", agy_text), ("codex", codex_text)):
                self.assertIn("## Standing Rules Ledger (`RULES.md`)", text, name)
                self.assertIn("- [2026-12-20] **Reports**: Default to HTML cards", text, name)
                self.assertEqual(text.count(memory_store.MARKER_START), 1, name)
                self.assertEqual(text.count(memory_store.MARKER_END), 1, name)
            # Pre-existing user notes survive in every provider file.
            self.assertIn("keep this note", claude_text)
            self.assertIn("keep my agy note", agy_text)
            self.assertIn("USER NOTE: keep commits small.", codex_text)
            # The sibling WOLFE_STANDING_RULES block in Codex is untouched.
            self.assertIn("<!-- WOLFE_STANDING_RULES_START -->", codex_text)
            self.assertIn("- Standing rule fixture.", codex_text)

            proc = _sync_memory([*self._args(home, repo), "--check", "--json"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["sync"]["in_sync"])

    def test_check_passes_fails_on_drift_and_over_budget_rules(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            proc = _sync_memory(self._args(home, repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = _sync_memory([*self._args(home, repo), "--check"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            # Provider drift fails --check...
            claude_file = home / ".claude" / "rules" / "wolfepack-memory.md"
            _write(claude_file, claude_file.read_text(encoding="utf-8") + "\ndrifted line\n")
            proc = _sync_memory([*self._args(home, repo), "--check"])
            self.assertEqual(proc.returncode, 1, "drifted sync must fail --check")
            # ...and re-syncing repairs it.
            proc = _sync_memory(self._args(home, repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = _sync_memory([*self._args(home, repo), "--check"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            # An over-budget RULES.md fails --check on the rules budget.
            rules_md = home / ".wolfepack" / "memory" / "RULES.md"
            _write(
                rules_md,
                memory_store.DEFAULT_RULES_TEMPLATE + "- [2026-12-20] " + "word " * 500,
            )
            proc = _sync_memory([*self._args(home, repo), "--check", "--json"])
            self.assertEqual(proc.returncode, 1, "over-budget RULES.md must fail --check")
            state = json.loads(proc.stdout)
            self.assertEqual(state["rules"]["status"], "over")
            self.assertGreater(state["rules"]["tokens"], state["rules"]["budget"])

            # Back within budget and re-synced: check passes again.
            _write(
                rules_md,
                memory_store.DEFAULT_RULES_TEMPLATE + "- [2026-12-20] Short rule within budget.\n",
            )
            proc = _sync_memory(self._args(home, repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = _sync_memory([*self._args(home, repo), "--check"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_add_rule_match_updates_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            self._seed_fresh_ledger(home)
            proc = _sync_memory(
                [
                    *self._args(home, repo),
                    "--add-rule", "**Reports**: Default to HTML cards",
                    "--rule-date", "2026-12-20",
                    "--json",
                ]
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["action"], "added")

            proc = _sync_memory(
                [
                    *self._args(home, repo),
                    "--add-rule", "**Reports**: Default to SVG charts",
                    "--rule-match", "Reports",
                    "--rule-date", "2026-12-21",
                    "--json",
                ]
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["action"], "updated")
            self.assertEqual(len(payload["entries"]), 1)

            rules_text = (home / ".wolfepack" / "memory" / "RULES.md").read_text(encoding="utf-8")
            self.assertIn("- [2026-12-21] **Reports**: Default to SVG charts", rules_text)
            self.assertNotIn("HTML cards", rules_text)
            claude_text = (home / ".claude" / "rules" / "wolfepack-memory.md").read_text(encoding="utf-8")
            self.assertIn("SVG charts", claude_text)
            self.assertNotIn("HTML cards", claude_text)
            proc = _sync_memory([*self._args(home, repo), "--check"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_remove_rule_updates_ledger_and_providers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            self._seed_fresh_ledger(home)
            proc = _sync_memory(
                [*self._args(home, repo), "--add-rule", "**Reports**: Default to HTML cards"]
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

            proc = _sync_memory([*self._args(home, repo), "--remove-rule", "Reports", "--json"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["removed_count"], 1)

            rules_text = (home / ".wolfepack" / "memory" / "RULES.md").read_text(encoding="utf-8")
            self.assertNotIn("**Reports**", rules_text)
            claude_text = (home / ".claude" / "rules" / "wolfepack-memory.md").read_text(encoding="utf-8")
            self.assertNotIn("Default to HTML cards", claude_text)
            proc = _sync_memory([*self._args(home, repo), "--check"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_remove_rule_missing_home_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            proc = _sync_memory([*self._args(home, repo), "--remove-rule", "Never mentioned", "--json"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["removed_count"], 0)
            # A no-op removal against a missing store writes zero files.
            self.assertEqual(_files_under(home), [])

    def test_no_sync_updates_rules_only_then_check_drifts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            proc = _sync_memory(
                [*self._args(home, repo), "--add-rule", "Ledger only rule", "--no-sync", "--json"]
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["action"], "added")
            self.assertNotIn("sync", payload)

            rules_md = home / ".wolfepack" / "memory" / "RULES.md"
            self.assertTrue(rules_md.is_file())
            self.assertIn("Ledger only rule", rules_md.read_text(encoding="utf-8"))
            # Providers were not touched at all.
            self.assertFalse((home / ".claude" / "rules" / "wolfepack-memory.md").exists())
            self.assertFalse((home / ".gemini" / "config" / "plugins" / "wolfepack" / "rules" / "MEMORY.md").exists())
            self.assertFalse((home / ".codex" / "AGENTS.md").exists())

            # --check now reports drift...
            proc = _sync_memory([*self._args(home, repo), "--check", "--json"])
            self.assertEqual(proc.returncode, 1)
            self.assertFalse(json.loads(proc.stdout)["sync"]["in_sync"])
            # ...until a real sync fans the ledger out.
            proc = _sync_memory(self._args(home, repo))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = _sync_memory([*self._args(home, repo), "--check"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_dry_run_add_rule_refuses_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            proc = _sync_memory([*self._args(home, repo), "--add-rule", "Something", "--dry-run"])
            self.assertEqual(proc.returncode, 1, "mutating rules under --dry-run must be refused")
            self.assertIn("dry-run", proc.stdout + proc.stderr)
            self.assertEqual(_files_under(home), [])

            proc = _sync_memory(
                [*self._args(home, repo), "--add-rule", "Something", "--dry-run", "--json"]
            )
            self.assertEqual(proc.returncode, 1)
            report = json.loads(proc.stdout)
            self.assertFalse(report["ok"])
            self.assertIn("dry-run", report["error"])
            self.assertEqual(_files_under(home), [])

    def test_status_prints_rules_line_and_is_pure_read(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            home, repo = self._sandbox(tmp)
            proc = _sync_memory([*self._args(home, repo), "--status"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("RULES.md", proc.stdout)
            # --status is a pure read: nothing created under the fake home.
            self.assertEqual(_files_under(home), [])

            proc = _sync_memory([*self._args(home, repo), "--add-rule", "Status probe rule", "--no-sync"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            proc = _sync_memory([*self._args(home, repo), "--status"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("RULES.md", proc.stdout)


# ---------------------------------------------------------------------------
# 3. [Session Context] standing-rules injection (thread_rotation.py)
# ---------------------------------------------------------------------------


class TestThreadRotationRulesInjection(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.cwd = self.root / "repo"
        self.cwd.mkdir(parents=True, exist_ok=True)
        self.mem = self.root / "mem"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, name: str, text: str) -> pathlib.Path:
        return _write(self.cwd / name, text)

    def _empty_cwd(self) -> pathlib.Path:
        empty = self.root / "empty"
        empty.mkdir(exist_ok=True)
        return empty

    def _populate_ledger(self, *, dedup: bool = True) -> None:
        self.mem.mkdir(parents=True, exist_ok=True)
        _write(
            self.mem / "RULES.md",
            "# Standing Rules Ledger (User-Local, Bounded)\n\n"
            "- [2026-12-01] **Reports**: Default to HTML cards\n"
            "- [2026-12-02] Keep PRs small\n",
        )
        user = "# User Profile (Bounded)\n\n## Rules Ledger\n\n"
        if dedup:
            # Same normalized key as the RULES.md entry: must appear only once.
            user += "- **reports**: default to html cards\n"
        user += "- Prefer concise commit messages\n"
        _write(self.mem / "USER.md", user)

    def _write_huge_ledger(self) -> None:
        self.mem.mkdir(parents=True, exist_ok=True)
        lines = ["- [2026-12-01] " + "R" * 240 for _ in range(4)]
        _write(self.mem / "RULES.md", "# Ledger\n\n" + "\n".join(lines) + "\n")
        filler = "\n".join(f"- User rule {i} " + "filler " * 12 for i in range(1, 31))
        _write(self.mem / "USER.md", "## Rules Ledger\n\n" + filler + "\n")

    # --- graceful / silent paths ------------------------------------------------

    def test_missing_memory_dir_is_graceful(self) -> None:
        out = thread_rotation.build_session_start_context(
            cwd=str(self._empty_cwd()), memory_dir=str(self.mem)
        )
        # wp-4y0.46: the rules ledger is empty, but the shared session-init
        # reminder still rides its own frame section.
        self.assertEqual(
            out,
            "[Session Context]\n%s\n[/Session Context]"
            % prompt_reminders.session_init_reminder(),
        )
        # With a role summary the context still builds, minus the rules section.
        self._write("role.local.md", "Beta lead for the rules ledger.")
        out2 = thread_rotation.build_session_start_context(
            cwd=str(self.cwd), memory_dir=str(self.mem)
        )
        self.assertIn("Role (role.local.md): Beta lead for the rules ledger.", out2)
        self.assertNotIn("Standing Rules", out2)
        # A missing memory dir is never created by a read.
        self.assertFalse(self.mem.exists())

    def test_builtin_fallback_templates_inject_nothing(self) -> None:
        # When templates/memory/*.md is missing from the checkout, the built-in
        # fallback templates seed the store; they carry no bullets, so a fresh
        # install from them injects nothing.
        with tempfile.TemporaryDirectory() as td:
            memory_store.ensure_initialized(self.mem, templates_dir=pathlib.Path(td))
        self.assertEqual(memory_store.render_rules_ledger_excerpt(self.mem), "")
        out = thread_rotation.build_session_start_context(
            cwd=str(self._empty_cwd()), memory_dir=str(self.mem)
        )
        # wp-4y0.46: no rules bullets, but the shared init reminder frame is
        # still built (and carries no "Standing Rules" section).
        self.assertEqual(
            out,
            "[Session Context]\n%s\n[/Session Context]"
            % prompt_reminders.session_init_reminder(),
        )
        self.assertNotIn("Standing Rules", out)
        self._write("role.local.md", "Beta lead.")
        out2 = thread_rotation.build_session_start_context(
            cwd=str(self.cwd), memory_dir=str(self.mem)
        )
        self.assertIn("Role (role.local.md): Beta lead.", out2)
        self.assertNotIn("Standing Rules (User-Local):", out2)

    def test_repo_default_templates_inject_starter_rules(self) -> None:
        # wp-36c.3: the shipped repo-default ledger carries 8 starter rules; the
        # excerpt packs whole bullets up to its 550-char cap and marks drops "...".
        memory_store.ensure_initialized(self.mem)
        excerpt = memory_store.render_rules_ledger_excerpt(self.mem)
        self.assertIn("**Action Cards**", excerpt)
        self.assertIn("Bead Previews", excerpt)
        self.assertLessEqual(len(excerpt), 553)
        out = thread_rotation.build_session_start_context(
            cwd=str(self._empty_cwd()), memory_dir=str(self.mem)
        )
        self.assertIn("Standing Rules (User-Local):", out)
        self.assertIn("Action Cards", out)

    def test_populated_ledger_injects_standing_rules_and_dedupes(self) -> None:
        self._populate_ledger(dedup=True)
        out = thread_rotation.build_session_start_context(
            cwd=str(self._empty_cwd()), memory_dir=str(self.mem)
        )
        self.assertTrue(out.startswith("[Session Context]"), out)
        self.assertTrue(out.endswith("[/Session Context]"), out)
        self.assertIn("Standing Rules (User-Local):", out)
        body = out[len("[Session Context]\n") : -len("\n[/Session Context]")]
        # The RULES.md entry survives; the USER.md duplicate is deduped away.
        html_hits = [ln for ln in body.splitlines() if "html cards" in ln.lower()]
        self.assertEqual(len(html_hits), 1, body)
        self.assertIn("Keep PRs small", body)
        self.assertIn("Prefer concise commit messages", body)

    # --- hard bounds --------------------------------------------------------------

    def test_hard_bounds_with_huge_inputs(self) -> None:
        self.assertEqual(thread_rotation.SESSION_CONTEXT_MAX_CHARS, 1500)
        self._write_huge_ledger()
        self._write("role.local.md", "\n".join("role line %d " % i + "z" * 100 for i in range(1, 201)))
        self._write("broadcast.log", "\n".join("broadcast line %d " % i + "b" * 100 for i in range(1, 201)))
        self._write("merge-queue.md", "\n".join("merge queue line %d " % i + "m" * 100 for i in range(1, 201)))
        binding = {
            "repo": "acme/widgets",
            "pr_number": 42,
            "ci_state": "fail",
            "failing_checks": ["lint", "tests"],
            "head_sha": "abc1234def",
            "auto_fix": True,
            "active": True,
        }
        out = thread_rotation.build_session_start_context(
            cwd=str(self.cwd),
            project_id="proj-" + "x" * 200,
            memory_dir=str(self.mem),
            unread_inbox_count=3,
            pr_binding=binding,
        )
        self.assertLessEqual(len(out), thread_rotation.SESSION_CONTEXT_MAX_CHARS, len(out))
        self.assertTrue(out.startswith("[Session Context]"), out[:80])
        self.assertTrue(out.endswith("[/Session Context]"), out[-80:])
        # Standing rules come first and survive the clip; the last log tails
        # (appended after the rules) are the parts that get dropped.
        self.assertIn("Standing Rules (User-Local):", out)
        self.assertNotIn("Merge queue (tail):", out)
        # The clipped body ends cleanly with an ellipsis inside the frame.
        self.assertTrue(out.endswith("...\n[/Session Context]"), out[-80:])

    def test_custom_max_chars_keeps_frame_and_rules_priority(self) -> None:
        self._write_huge_ledger()
        self._write("broadcast.log", "\n".join("broadcast line %d " % i + "b" * 100 for i in range(1, 201)))
        self._write("merge-queue.md", "\n".join("merge queue line %d " % i + "m" * 100 for i in range(1, 201)))
        # wp-4y0.46: the budget must also cover the shared session-init
        # reminder section (first, ~430 chars), so the clip point moved from
        # 300 to 900; rules still outrank the log tails.
        out = thread_rotation.build_session_start_context(
            cwd=str(self.cwd), memory_dir=str(self.mem), max_chars=900
        )
        self.assertLessEqual(len(out), 900, len(out))
        self.assertTrue(out.startswith("[Session Context]"), out[:80])
        self.assertTrue(out.endswith("[/Session Context]"), out[-80:])
        self.assertTrue(out.endswith("...\n[/Session Context]"), out[-80:])
        self.assertIn("Standing Rules (User-Local):", out)
        self.assertNotIn("Broadcast log", out)

        # max_chars below the floor behaves as the floor (120).
        out2 = thread_rotation.build_session_start_context(
            cwd=str(self.cwd), memory_dir=str(self.mem), max_chars=10
        )
        self.assertLessEqual(len(out2), 120, len(out2))
        self.assertTrue(out2.startswith("[Session Context]"), out2[:80])
        self.assertTrue(out2.endswith("[/Session Context]"), out2[-80:])

    # --- secret-file guard ----------------------------------------------------------

    def test_secret_file_guard_refuses_env_resolved_ledger(self) -> None:
        self.mem.mkdir(parents=True, exist_ok=True)
        _write(self.mem / "RULES.md", "- [2026-12-01] harmless rule")
        real_env = _write(self.mem / ".env", "API_TOKEN=leak-me-please\n")

        # Sanity: without the guard trip, the harmless ledger reads fine.
        summary = thread_rotation._read_standing_rules_summary(memory_dir=str(self.mem))
        self.assertIn("harmless rule", summary)
        self.assertNotIn("leak-me", summary)

        # RULES.md / USER.md resolving to a .env file are refused outright.
        real_resolve = pathlib.Path.resolve
        with mock.patch.object(pathlib.Path, "resolve", lambda self, *a, **k: real_env):
            self.assertFalse(thread_rotation._is_safe_context_file(self.mem / "RULES.md"))
            self.assertFalse(thread_rotation._is_safe_context_file(self.mem / "USER.md"))
            self.assertEqual(thread_rotation._read_text_bounded(self.mem / "RULES.md"), "")
            self.assertEqual(thread_rotation._read_text_bounded(self.mem / "USER.md"), "")
            guarded = thread_rotation._read_standing_rules_summary(memory_dir=str(self.mem))
        self.assertEqual(guarded, "")
        self.assertNotIn("leak-me", guarded)
        # The guard is restored outside the mock.
        self.assertTrue(thread_rotation._is_safe_context_file(self.mem / "RULES.md"))

    # --- inject_session_start_context --------------------------------------------------

    def test_inject_prefixes_once_and_is_idempotent(self) -> None:
        self._populate_ledger(dedup=False)
        self._write("role.local.md", "Beta lead.")
        kwargs = {"cwd": str(self.cwd), "memory_dir": str(self.mem)}

        out = thread_rotation.inject_session_start_context("Ship the standing-rules feature.", **kwargs)
        self.assertTrue(out.startswith("[Session Context]"), out[:80])
        self.assertTrue(out.endswith("Ship the standing-rules feature."), out[-80:])
        self.assertIn("Standing Rules (User-Local):", out)
        # Exactly one opening frame: the prefix was added once.
        self.assertEqual(out.count("[Session Context]"), 1)

        # Re-injecting an already-framed prompt is a no-op.
        again = thread_rotation.inject_session_start_context(out, **kwargs)
        self.assertEqual(again, out)

        # An empty prompt becomes the context block itself.
        only = thread_rotation.inject_session_start_context("", **kwargs)
        self.assertEqual(only, thread_rotation.build_session_start_context(**kwargs))

        # wp-4y0.46: even with no ledger and no role, the shared init reminder
        # rides the frame, so the prompt is wrapped rather than passed bare.
        wrapped = thread_rotation.inject_session_start_context(
            "hello", cwd=str(self._empty_cwd()), memory_dir=str(self.root / "missing")
        )
        self.assertTrue(wrapped.endswith("hello"))
        self.assertIn(prompt_reminders.REMINDER_MARKER, wrapped)
        self.assertEqual(wrapped.count("[Session Context]"), 1)


# ---------------------------------------------------------------------------
# 4. standing-rules skill + repo-global defaults (Rule #10 / #11)
# ---------------------------------------------------------------------------


class TestStandingRulesSkillAndRepoGlobalDefaults(unittest.TestCase):
    def _read(self, rel: str) -> str:
        path = ROOT / rel
        self.assertTrue(path.is_file(), f"missing {rel}")
        return path.read_text(encoding="utf-8")

    def test_standing_rules_skill_dir_validates(self) -> None:
        skill_dir = ROOT / "skills" / "standing-rules"
        self.assertTrue(skill_dir.is_dir())
        self.assertEqual(sync_skills_mod.validate_skill_dir(skill_dir), [])
        # Explicit hygiene: UTF-8 without BOM, LF endings, matching frontmatter.
        raw = (skill_dir / "SKILL.md").read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r\n", raw)
        text = raw.decode("utf-8")
        fm = sync_skills_mod._parse_frontmatter(text.lstrip("﻿").replace("\r\n", "\n"))
        self.assertEqual(fm.get("name"), "standing-rules")
        self.assertTrue(fm.get("description"))

    def test_no_hardcoded_checkout_literals(self) -> None:
        for rel in (
            "skills/standing-rules/SKILL.md",
            "templates/antigravity-plugin-AGENTS.md",
            "skills/wolfeden-cards-and-fleet/SKILL.md",
        ):
            with self.subTest(rel=rel):
                raw = (ROOT / rel).read_bytes()
                offenders = [
                    line.decode("utf-8", "replace").strip()
                    for line in raw.split(b"\n")
                    if HARDCODED_CHECKOUT_RE.search(line)
                ]
                self.assertEqual(offenders, [], f"hardcoded checkout path in {rel}")

    def test_hermetic_sync_installs_standing_rules_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td).resolve()
            claude_home = tmp / "claude"
            gemini_cfg = tmp / "gemini-config"
            codex_home = tmp / "codex"
            scrubbed = {k: v for k, v in os.environ.items() if k not in _LIVE_ENV_VARS}

            with mock.patch.dict(os.environ, scrubbed, clear=True):
                rep = sync_skills_mod.sync_skills(
                    repo_dir=ROOT,
                    claude_home=claude_home,
                    gemini_config=gemini_cfg,
                    codex_home=codex_home,
                    targets=["claude", "antigravity", "codex"],
                )
            self.assertTrue(rep["ok"], rep.get("validation_errors"))
            self.assertEqual(rep["validation_errors"], [])
            self.assertIn("standing-rules", rep["skills"])

            canonical_posix = pathlib.Path(rep["canonical_repo_dir"]).as_posix()
            installed = {
                "claude": claude_home / "skills" / "standing-rules" / "SKILL.md",
                "antigravity": gemini_cfg / "plugins" / "wolfepack" / "skills" / "standing-rules" / "SKILL.md",
                "codex": codex_home / "skills" / "standing-rules" / "SKILL.md",
            }
            for name, path in installed.items():
                with self.subTest(target=name):
                    self.assertTrue(path.is_file(), f"missing {path}")
                    text = path.read_text(encoding="utf-8")
                    self.assertNotIn("<wolfepack-path>", text)
                    self.assertIn(f"{canonical_posix}/scripts/sync-memory.py", text)
                    self.assertIn(f"{canonical_posix}/scripts/sync-skills.py", text)

            # --check passes immediately after the sync (exit 0).
            argv = [
                "--repo", str(ROOT),
                "--claude-home", str(claude_home),
                "--gemini-config", str(gemini_cfg),
                "--codex-home", str(codex_home),
                "--targets", "claude,antigravity,codex",
            ]
            with mock.patch.dict(os.environ, scrubbed, clear=True):
                rc = sync_skills_mod.main(argv + ["--check", "--json"])
            self.assertEqual(rc, 0)

    def test_standing_rules_skill_documents_two_scopes(self) -> None:
        text = self._read("skills/standing-rules/SKILL.md")
        for needle in (
            "~/.wolfepack/memory/RULES.md",  # user-local default location
            "User-local (DEFAULT)",
            "OPT-IN ONLY",  # repo-global is opt-in only
            "- [YYYY-MM-DD]",  # dated entry format
            "**Topic**",  # bold topic tag format
            "sync-memory.py",
            "sync-skills.py",
            "--check",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)

    def test_template_rule_10_html_cards_and_global_timezone(self) -> None:
        text = self._read("templates/antigravity-plugin-AGENTS.md")
        self.assertIn("## 10.", text)
        # HTML report-card default.
        for needle in ("```html", "dispatch-card", "--bg", "--surface", "--text"):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        # Global timezone rule.
        for needle in (
            "Never hardcode PT",
            "ISO-8601 UTC",
            "Intl.DateTimeFormat",
            "timeZoneName: 'short'",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)

    def test_template_rule_11_two_scope_ledger_and_size_cap(self) -> None:
        path = ROOT / "templates" / "antigravity-plugin-AGENTS.md"
        text = path.read_text(encoding="utf-8")
        self.assertIn("## 11.", text)
        for needle in (
            "standing-rules",
            "~/.wolfepack/memory/RULES.md",
            "- [YYYY-MM-DD]",
            "opt-in",
            "sync-memory.py",
            "sync-skills.py",
            "[Session Context]",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        size = len(path.read_bytes())
        self.assertLess(size, 24 * 1024, f"standing-rules template is {size} bytes")

    def test_cards_skill_documents_html_default_and_global_tz(self) -> None:
        text = self._read("skills/wolfeden-cards-and-fleet/SKILL.md")
        for needle in (
            "```html",
            "dispatch-card",
            "--bg",
            "--surface",
            "--text",
            "Never hardcode PT",
            "ISO-8601 UTC",
            "Intl.DateTimeFormat",
            "timeZoneName: 'short'",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
