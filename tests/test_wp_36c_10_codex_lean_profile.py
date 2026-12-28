#!/usr/bin/env python3
"""Hermetic tests for wp-36c.10: lean headless Codex plugin profile.

Covers, all against throwaway tempdir config.toml files (no live state, no
server import, strict ``tests._isolation`` sandbox):

* ``detect_desktop_bloat``: name-driven detection of every desktop bloat
  family the bead names (CUA / computer-use, Office, ``node_repl``,
  browser / desktop automation) inside ``mcp_servers``; trusted servers
  pass through; already-disabled entries are skipped; a bloat-looking key
  outside a plugin table (``[notify] desktop = true``) is NOT detected;
  malformed TOML fails safe to ``[]``; and
  ``EXPLICIT_HEADLESS_DISABLES`` stays empty until a human verifies the
  installed codex CLI schema -- no fabricated keys may ever reach
  ``codex exec`` (Gate0 Tier-3 blocks Pup CLI verification; the same
  blocker wp-36c.9 recorded).
* ``codex_lean_profile_args``: exact ``-c <table>.<name>.enabled=false``
  argv fragments (the proven wp-4y0.28 ``-c key=value`` mechanism), stable
  config order, deterministic, quoted key segments when a name needs them,
  and ``[]`` (never a guessed key) when no bloat exists.
* ``render_lean_profile_block``: marker-delimited ``[profiles.wolfeden]``
  block, standalone-valid TOML (``tomllib.loads`` round-trip), empty when
  there is nothing to disable.
* ``lean_profile_merge_plan`` / ``merge_lean_profile_block``: append /
  replace / unchanged idempotence, stale-region removal (never drift, the
  wp-36c.9 pattern), user-defined ``profiles.wolfeden`` tables (bare,
  quoted, sub-table, array form) as explicit overrides that skip the file,
  corrupt marker regions handed off untouched, and original bytes /
  comments / LF / CRLF preserved.
* ``write_lean_headless_profile``: change-once idempotence, dry-run,
  missing-file skip (never creates config.toml), read-error report, and
  zero live ``~/.codex`` mutation: every touched path is asserted outside
  the live home, a top-level live ``config.toml`` canary is unchanged, and
  the writer structurally requires an explicit path.
* End-to-end: a realistic interactive config comes out of the writer with
  every top-level key, trusted MCP server, comment, user profile and the
  bloat entries' own top-level values preserved -- the disables live only
  in the managed headless profile, never in the interactive config.
"""
from __future__ import annotations

import inspect
import pathlib
import sys
import tempfile
import tomllib
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import (  # noqa: E402
    REAL_CODEX_DIR,
    install_test_sandbox,
    is_under_live_home_state,
)

install_test_sandbox()

import codex_lean_profile as lean  # noqa: E402

# --- fixtures (deterministic; no private names or paths) -----------------------

USER_CONFIG = """\
# Dion's interactive codex config -- headless runs must not lose any of it.
model = "gpt-6.2-sol"
approval_policy = "on-request"
sandbox_mode = "workspace-write"
model_reasoning_effort = "medium"
project_doc_fallback_filenames = ["CLAUDE.md"]
project_doc_max_bytes = 131072

[notify]
# interactive desktop notifications stay mine
desktop = true

[mcp_servers.computer-use]
command = "cua-desktop"
args = ["--display", "auto"]

[mcp_servers.node_repl]
command = "node"

[mcp_servers.ms-office]
command = "office-mcp"
enabled = true

[mcp_servers.github]
command = "gh-mcp"

[mcp_servers.filesystem]
command = "fs-mcp"

[profiles.dev]
model = "gpt-6.2-astra"
"""

CLEAN_CONFIG = """\
model = "gpt-6.2-sol"

[mcp_servers.github]
command = "gh-mcp"
"""

EXPECTED_ARGS = [
    "-c", "mcp_servers.computer-use.enabled=false",
    "-c", "mcp_servers.node_repl.enabled=false",
    "-c", "mcp_servers.ms-office.enabled=false",
]


def _write_text(path: pathlib.Path, text: str) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def _read_text(path: pathlib.Path) -> str:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return handle.read()


def _codex_config_canary():
    """(size, mtime_ns) of the live ``~/.codex/config.toml``, or None."""
    try:
        st = (REAL_CODEX_DIR / "config.toml").stat()
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns)


class TestDetectDesktopBloat(unittest.TestCase):
    def test_detects_every_bloat_family(self):
        config = "\n".join(
            '[mcp_servers.%s]\ncommand = "x"\n' % name
            for name in (
                "cua", "computer-use", "computer_use_agent", "office",
                "office365", "ms-office-mcp", "node_repl", "node-repl",
                "browser-tools", "playwright", "puppeteer", "desktop-control",
                "screen-capture", "ui_automation", "screenshot-tool",
                "chrome-devtools",
            )
        )
        detected = {entry.name for entry in lean.detect_desktop_bloat(config)}
        self.assertEqual(detected, {
            "cua", "computer-use", "computer_use_agent", "office",
            "office365", "ms-office-mcp", "node_repl", "node-repl",
            "browser-tools", "playwright", "puppeteer", "desktop-control",
            "screen-capture", "ui_automation", "screenshot-tool",
            "chrome-devtools",
        })

    def test_trusted_servers_pass_through(self):
        config = "\n".join(
            '[mcp_servers.%s]\ncommand = "x"\n' % name
            for name in ("github", "filesystem", "memory", "slack",
                         "postgres", "sequential-thinking", "context7", "time")
        )
        self.assertEqual(lean.detect_desktop_bloat(config), [])

    def test_case_insensitive_names(self):
        config = '[mcp_servers.Office]\n[mcp_servers.NODE_REPL]\n[mcp_servers.CUA]\n'
        detected = {entry.name for entry in lean.detect_desktop_bloat(config)}
        self.assertEqual(detected, {"Office", "NODE_REPL", "CUA"})

    def test_already_disabled_entries_are_skipped(self):
        config = (
            '[mcp_servers.computer-use]\ncommand = "x"\nenabled = false\n'
            '[mcp_servers.office]\ncommand = "y"\n'
        )
        entries = lean.detect_desktop_bloat(config)
        self.assertEqual([entry.name for entry in entries], ["office"])

    def test_explicit_enabled_true_is_still_detected(self):
        # The headless surface overrides an interactive ``true`` while
        # preserving the operator's file untouched (USER_CONFIG's ms-office).
        config = '[mcp_servers.ms-office]\ncommand = "x"\nenabled = true\n'
        self.assertEqual(
            lean.codex_lean_profile_args(config),
            ["-c", "mcp_servers.ms-office.enabled=false"],
        )

    def test_bloat_key_outside_a_plugin_table_is_not_detected(self):
        # ``desktop`` here is a notify setting, not a plugin entry.
        self.assertEqual(lean.detect_desktop_bloat(USER_CONFIG.split("[mcp")[0]), [])
        config = "[notify]\ndesktop = true\n[statusline]\nbrowser = true\n"
        self.assertEqual(lean.detect_desktop_bloat(config), [])

    def test_malformed_toml_fails_safe(self):
        self.assertEqual(lean.detect_desktop_bloat("model = [unclosed"), [])
        self.assertEqual(lean.codex_lean_profile_args("model = [unclosed"), [])

    def test_non_dict_section_and_empty_config_tolerated(self):
        self.assertEqual(lean.detect_desktop_bloat("mcp_servers = 5\n"), [])
        self.assertEqual(lean.detect_desktop_bloat(""), [])
        self.assertEqual(lean.detect_desktop_bloat("   \n"), [])

    def test_no_fabricated_keys_until_human_verification(self):
        # Gate0 Tier-3 blocks Pup codex-CLI verification (wp-36c.9's blocker):
        # the explicit built-in list must stay empty so no guessed key can
        # ever make `codex exec` reject the profile.
        self.assertEqual(lean.EXPLICIT_HEADLESS_DISABLES, ())
        self.assertIn("mcp_servers", lean.PLUGIN_TABLES)


class TestLeanProfileArgs(unittest.TestCase):
    def test_exact_argv_fragments_in_config_order(self):
        self.assertEqual(lean.codex_lean_profile_args(USER_CONFIG), EXPECTED_ARGS)

    def test_deterministic(self):
        self.assertEqual(
            lean.codex_lean_profile_args(USER_CONFIG),
            lean.codex_lean_profile_args(USER_CONFIG),
        )

    def test_only_dash_c_pairs_never_positional_or_exec_flags(self):
        args = lean.codex_lean_profile_args(USER_CONFIG)
        self.assertEqual(len(args) % 2, 0)
        for i in range(0, len(args), 2):
            self.assertEqual(args[i], "-c")
            self.assertFalse(args[i + 1].startswith("-"))
            self.assertIn(".enabled=false", args[i + 1])

    def test_quoted_key_segment_when_the_name_needs_it(self):
        config = '[mcp_servers."my.office tools"]\ncommand = "x"\n'
        self.assertEqual(
            lean.codex_lean_profile_args(config),
            ["-c", 'mcp_servers."my.office tools".enabled=false'],
        )

    def test_no_bloat_no_args(self):
        self.assertEqual(lean.codex_lean_profile_args(CLEAN_CONFIG), [])
        self.assertEqual(lean.codex_lean_profile_args(""), [])


class TestProfileBlockRender(unittest.TestCase):
    def test_block_shape_and_toml_validity(self):
        block = lean.render_lean_profile_block(USER_CONFIG)
        self.assertIn(lean.MARKER_START, block)
        self.assertIn(lean.MARKER_END, block)
        parsed = tomllib.loads(block)
        wolfeden = parsed["profiles"]["wolfeden"]
        self.assertFalse(wolfeden["mcp_servers"]["computer-use"]["enabled"])
        self.assertFalse(wolfeden["mcp_servers"]["node_repl"]["enabled"])
        self.assertFalse(wolfeden["mcp_servers"]["ms-office"]["enabled"])
        # The block disables exactly what the argv surface disables.
        self.assertEqual(
            len(lean.codex_lean_profile_args(USER_CONFIG)) // 2,
            len(wolfeden["mcp_servers"]),
        )

    def test_empty_block_when_nothing_to_disable(self):
        self.assertEqual(lean.render_lean_profile_block(CLEAN_CONFIG), "")
        self.assertEqual(lean.render_lean_profile_block(""), "")

    def test_custom_profile_name(self):
        block = lean.render_lean_profile_block(USER_CONFIG, profile_name="lean")
        self.assertIn("[profiles.lean]", block)
        parsed = tomllib.loads(block)
        self.assertFalse(parsed["profiles"]["lean"]["mcp_servers"]["node_repl"]["enabled"])

    def test_deterministic(self):
        self.assertEqual(
            lean.render_lean_profile_block(USER_CONFIG),
            lean.render_lean_profile_block(USER_CONFIG),
        )


class TestMergeIdempotenceAndPreservation(unittest.TestCase):
    def setUp(self):
        self.block = lean.render_lean_profile_block(USER_CONFIG)

    def test_append_then_stable_idempotence(self):
        merged, reason = lean.lean_profile_merge_plan(USER_CONFIG, self.block)
        self.assertEqual(reason, "appended")
        self.assertEqual(merged, USER_CONFIG + self.block)
        again, reason2 = lean.lean_profile_merge_plan(merged, self.block)
        self.assertEqual(reason2, "unchanged")
        self.assertEqual(again, merged)

    def test_original_bytes_preserved_as_prefix(self):
        merged, _ = lean.lean_profile_merge_plan(USER_CONFIG, self.block)
        self.assertTrue(merged.startswith(USER_CONFIG))
        self.assertIn("# Dion's interactive codex config", merged)

    def test_missing_trailing_newline_gets_one_separator(self):
        text = 'model = "x"\n[mcp_servers.office]\ncommand = "y"'
        merged, reason = lean.lean_profile_merge_plan(text, self.block)
        self.assertEqual(reason, "appended")
        self.assertTrue(merged.startswith(text + "\n"))

    def test_empty_config_gets_the_block_alone(self):
        merged, reason = lean.lean_profile_merge_plan("", self.block)
        self.assertEqual(reason, "appended")
        self.assertEqual(merged, self.block)

    def test_crlf_style_preserved_and_block_normalized(self):
        crlf = USER_CONFIG.replace("\n", "\r\n")
        merged, _ = lean.lean_profile_merge_plan(crlf, self.block)
        self.assertEqual(merged.count("\n"), merged.count("\r\n"))
        self.assertTrue(merged.startswith(crlf))

    def test_replace_restores_a_mutated_managed_region(self):
        merged, _ = lean.lean_profile_merge_plan(USER_CONFIG, self.block)
        mutated = merged.replace(
            "# Managed by wolfepack (wp-36c.10)", "# stale edit", 1
        )
        self.assertNotEqual(mutated, merged)
        restored, reason = lean.lean_profile_merge_plan(mutated, self.block)
        self.assertEqual(reason, "replaced")
        self.assertEqual(restored, merged)

    def test_stale_region_removed_when_bloat_gone(self):
        # Never drift: the operator uninstalled the bloat plugins; the next
        # pass must drop the managed region, not keep disabling dead names.
        stale = CLEAN_CONFIG + "\n" + self.block
        merged, reason = lean.lean_profile_merge_plan(stale, "")
        self.assertEqual(reason, "removed")
        self.assertNotIn(lean.MARKER_START, merged)
        self.assertNotIn(lean.MARKER_END, merged)
        self.assertEqual(merged, CLEAN_CONFIG + "\n")

    def test_stale_region_kept_when_config_unparseable(self):
        # Detection fails closed on malformed TOML: removal would risk
        # deleting a healthy block, so the file is never touched.
        stale = "model = [unclosed\n" + self.block
        merged, reason = lean.lean_profile_merge_plan(stale, "")
        self.assertEqual(reason, "empty_block")
        self.assertEqual(merged, stale)

    def test_no_markers_no_bloat_is_untouched(self):
        merged, reason = lean.lean_profile_merge_plan(CLEAN_CONFIG, "")
        self.assertEqual(reason, "empty_block")
        self.assertEqual(merged, CLEAN_CONFIG)

    def _assert_user_override(self, config):
        merged, reason = lean.lean_profile_merge_plan(config, self.block)
        self.assertEqual(reason, "user_override")
        self.assertEqual(merged, config)

    def test_user_profile_table_is_an_explicit_override(self):
        # wp-36c.9 semantics: a user-defined [profiles.wolfeden] table wins;
        # the file is skipped, never drifted, never duplicated.
        self._assert_user_override(
            CLEAN_CONFIG + '\n[profiles.wolfeden]\nmodel = "mine"\n'
        )

    def test_quoted_and_subtable_and_array_user_forms_override(self):
        self._assert_user_override(CLEAN_CONFIG + '\n[profiles."wolfeden"]\n')
        self._assert_user_override(CLEAN_CONFIG + "\n[profiles.wolfeden.env]\nX = 1\n")
        self._assert_user_override(CLEAN_CONFIG + "\n[[profiles.wolfeden]]\n")

    def test_user_table_outside_managed_markers_still_wins(self):
        merged, _ = lean.lean_profile_merge_plan(USER_CONFIG, self.block)
        both = merged + '\n[profiles.wolfeden]\nmodel = "mine"\n'
        self._assert_user_override(both)

    def test_corrupt_marker_region_is_handed_off_untouched(self):
        text = CLEAN_CONFIG + "\n" + lean.MARKER_START + "\n"
        merged, reason = lean.lean_profile_merge_plan(text, self.block)
        self.assertEqual(reason, "corrupt_block")
        self.assertEqual(merged, text)

    def test_merge_wrapper_returns_text_only(self):
        merged = lean.merge_lean_profile_block(USER_CONFIG, self.block)
        self.assertEqual(merged, USER_CONFIG + self.block)


class TestWriterZeroLiveMutation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir()
        self.config_path = self.codex_home / "config.toml"
        _write_text(self.config_path, USER_CONFIG)

    def tearDown(self):
        self._tmp.cleanup()

    def test_append_once_then_idempotent(self):
        first = lean.write_lean_headless_profile(self.config_path)
        self.assertTrue(first["ok"])
        self.assertTrue(first["changed"])
        self.assertTrue(first["wrote"])
        self.assertEqual(first["reason"], "appended")
        written = _read_text(self.config_path)
        self.assertEqual(written.count(lean.MARKER_START), 1)
        self.assertEqual(written.count(lean.MARKER_END), 1)
        second = lean.write_lean_headless_profile(self.config_path)
        self.assertFalse(second["changed"])
        self.assertFalse(second["wrote"])
        self.assertEqual(second["reason"], "unchanged")
        self.assertEqual(_read_text(self.config_path), written)

    def test_dry_run_writes_nothing(self):
        before = _read_text(self.config_path)
        report = lean.write_lean_headless_profile(self.config_path, dry_run=True)
        self.assertTrue(report["changed"])
        self.assertFalse(report["wrote"])
        self.assertEqual(_read_text(self.config_path), before)

    def test_missing_file_is_never_created(self):
        self.config_path.unlink()
        report = lean.write_lean_headless_profile(self.config_path)
        self.assertTrue(report["ok"])
        self.assertFalse(report["changed"])
        self.assertEqual(report["reason"], "missing_file")
        self.assertFalse(self.config_path.exists())

    def test_unreadable_path_reports_read_error(self):
        report = lean.write_lean_headless_profile(self.codex_home)
        self.assertFalse(report["ok"])
        self.assertEqual(report["reason"], "read_error")
        self.assertIn("error", report)

    def test_report_shape(self):
        report = lean.write_lean_headless_profile(self.config_path)
        self.assertEqual(
            set(report), {"ok", "path", "changed", "wrote", "reason"}
        )

    def test_zero_live_codex_mutation(self):
        before = _codex_config_canary()
        # Exercise every writer path against tempdir configs only.
        lean.write_lean_headless_profile(self.config_path)
        lean.write_lean_headless_profile(self.config_path, dry_run=True)
        _write_text(self.config_path, CLEAN_CONFIG + "\n" + lean.render_lean_profile_block(USER_CONFIG))
        lean.write_lean_headless_profile(self.config_path)
        lean.write_lean_headless_profile(self.root / "missing" / "config.toml")
        self.assertFalse(is_under_live_home_state(self.config_path))
        self.assertFalse(is_under_live_home_state(self.root))
        self.assertEqual(_codex_config_canary(), before)


class TestEndToEndInteractivePreservation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.config_path = self.root / "config.toml"
        _write_text(self.config_path, USER_CONFIG)

    def tearDown(self):
        self._tmp.cleanup()

    def test_interactive_config_survives_byte_for_byte(self):
        lean.write_lean_headless_profile(self.config_path)
        merged = _read_text(self.config_path)
        # Append path: the operator's file is a byte-exact prefix; the
        # disables live only in the managed block below it.
        self.assertTrue(merged.startswith(USER_CONFIG))
        parsed = tomllib.loads(merged)
        self.assertEqual(parsed["model"], "gpt-6.2-sol")
        self.assertEqual(parsed["approval_policy"], "on-request")
        self.assertEqual(parsed["sandbox_mode"], "workspace-write")
        self.assertEqual(parsed["model_reasoning_effort"], "medium")
        self.assertEqual(parsed["project_doc_fallback_filenames"], ["CLAUDE.md"])
        self.assertEqual(parsed["project_doc_max_bytes"], 131072)
        self.assertTrue(parsed["notify"]["desktop"])
        self.assertEqual(parsed["mcp_servers"]["github"]["command"], "gh-mcp")
        self.assertEqual(parsed["mcp_servers"]["filesystem"]["command"], "fs-mcp")
        # The bloat entries keep their own interactive values at top level.
        self.assertEqual(parsed["mcp_servers"]["computer-use"]["command"], "cua-desktop")
        self.assertNotIn("enabled", parsed["mcp_servers"]["computer-use"])
        self.assertTrue(parsed["mcp_servers"]["ms-office"]["enabled"])
        self.assertEqual(parsed["profiles"]["dev"]["model"], "gpt-6.2-astra")
        # The headless profile disables exactly the detected bloat.
        wolfeden = parsed["profiles"]["wolfeden"]
        self.assertEqual(set(wolfeden["mcp_servers"]),
                         {"computer-use", "node_repl", "ms-office"})
        for entry in wolfeden["mcp_servers"].values():
            self.assertIs(entry["enabled"], False)

    def test_args_and_block_agree_end_to_end(self):
        lean.write_lean_headless_profile(self.config_path)
        merged = _read_text(self.config_path)
        args = lean.codex_lean_profile_args(merged)
        self.assertTrue(args)
        self.assertEqual(args[0], "-c")
        parsed_block = tomllib.loads(
            merged[merged.index(lean.MARKER_START):merged.index(lean.MARKER_END) + len(lean.MARKER_END)]
        )
        disabled = set(parsed_block["profiles"]["wolfeden"]["mcp_servers"])
        arg_names = {arg.split(".")[1] for arg in lean.codex_lean_profile_args(merged)[1::2]}
        self.assertEqual(arg_names, disabled)


class TestModuleContract(unittest.TestCase):
    def test_writer_requires_an_explicit_path(self):
        sig = inspect.signature(lean.write_lean_headless_profile)
        self.assertIs(
            sig.parameters["config_path"].default, inspect.Parameter.empty
        )

    def test_module_never_resolves_the_live_home(self):
        src = pathlib.Path(lean.__file__).read_text(encoding="utf-8")
        self.assertNotIn(".home()", src)
        self.assertNotIn("expanduser", src)

    def test_module_never_imports_the_frozen_monolith(self):
        src = pathlib.Path(lean.__file__).read_text(encoding="utf-8")
        self.assertNotIn("import server", src)
        self.assertNotIn("import providers", src)


if __name__ == "__main__":
    unittest.main()