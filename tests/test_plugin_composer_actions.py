"""Hermetic tests for Composer Actions & Slash Commands discovery (Bead wp-3qi.14, Wave 2B).

Six groups:

1. ``TestDeclarativeDiscovery`` -- declarative plugins contribute prompt_template actions;
   subprocess_rpc plugins contribute rpc actions; declarative plugins cannot contribute rpc actions.
2. ``TestSlashCommandCollision`` -- cross-plugin slash-command collisions refused with first-winner
   semantics; user-over-bundled override cleanly replaces without collision error.
3. ``TestSymlinkAndCrashIsolation`` -- symlink escapes, RecursionError crash isolation,
   MANIFEST_TOO_LARGE rejection, 100-error cap, and bad plugins isolated into errors
   without breaking good ones.
4. ``TestPromptTemplateRendering`` -- render_prompt_template safe substitution: no re-expansion,
   no format injection (no {__class__}), control char stripping, length clamping.
5. ``TestSlashCommandMatching`` -- match_slash_command exact leading token matching with remainder args.
6. ``TestHttpEndpoint`` -- exact-match ``handle_get_plugin_composer_actions`` HTTP contract
   (``200`` + ``Cache-Control: no-store`` + frozen schema).

100% hermetic: ``tests._isolation.install_test_sandbox()`` runs at module load before
discovery tests use explicit temp dirs, and the env override is patched per-test.
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing the wolfeden plugin modules so
# module-level state paths are redirected away from live ~/.wolfepack state.
_isolation.install_test_sandbox()

import plugin_contracts as pc  # noqa: E402
import plugin_composer_actions as pca  # noqa: E402


# ---------------------------------------------------------------------------
# Synthetic composer-action plugin builders
# ---------------------------------------------------------------------------


def _mk_prompt_action(action_id: str = "test-action", **overrides) -> dict:
    action = {
        "id": action_id,
        "label": "Test Action",
        "kind": "prompt_template",
        "promptTemplate": "Hello {{name}}",
    }
    action.update(overrides)
    return action


def _mk_rpc_action(action_id: str = "test-rpc", **overrides) -> dict:
    action = {
        "id": action_id,
        "label": "Test RPC Action",
        "kind": "rpc",
        "action": "rpc:test.method",
    }
    action.update(overrides)
    return action


def _mk_manifest(actions: list | None = None, **overrides) -> dict:
    manifest = {
        "schema": pc.MANIFEST_SCHEMA,
        "id": "local.test-plugin",
        "name": "Test Plugin",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "local_trusted",
        "contracts": {"ui.themes": "^1.0.0"},
        "runtime": {"kind": "declarative"},
        "contributes": {"composerActions": actions if actions is not None else [_mk_prompt_action()]},
    }
    manifest.update(overrides)
    return manifest


def _write_manifest(path: pathlib.Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")


def _codes(result: dict) -> set:
    return {e["code"] for e in result.get("errors", [])}


# ---------------------------------------------------------------------------
# 1. Declarative & subprocess discovery
# ---------------------------------------------------------------------------


class TestDeclarativeDiscovery(unittest.TestCase):
    def test_declarative_prompt_template_discovery(self):
        """Declarative plugins can contribute prompt_template actions."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_dir = pathlib.Path(tmpdir) / "bundled"
            user_dir = pathlib.Path(tmpdir) / "user"
            bundled_dir.mkdir()
            user_dir.mkdir()

            # Create a declarative plugin with a prompt_template action.
            plugin_dir = bundled_dir / "local.test-plugin"
            plugin_dir.mkdir()
            manifest = _mk_manifest()
            _write_manifest(plugin_dir / "plugin.json", manifest)

            result = pca.discover_composer_actions(bundled_dir=bundled_dir, user_dir=user_dir)
            self.assertTrue(result["ok"])
            self.assertEqual(len(result["actions"]), 1)
            self.assertEqual(result["actions"][0]["kind"], "prompt_template")
            self.assertEqual(result["actions"][0]["id"], "test-action")
            self.assertEqual(result["actions"][0]["key"], "action:local.test-plugin:test-action")
            self.assertEqual(result["actions"][0]["source"], "bundled")

    def test_subprocess_rpc_action_discovery(self):
        """subprocess_rpc plugins can contribute rpc actions."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_dir = pathlib.Path(tmpdir) / "bundled"
            user_dir = pathlib.Path(tmpdir) / "user"
            bundled_dir.mkdir()
            user_dir.mkdir()

            # Create a subprocess_rpc plugin with an rpc action.
            plugin_dir = bundled_dir / "local.rpc-plugin"
            plugin_dir.mkdir()
            manifest = _mk_manifest(
                actions=[_mk_rpc_action()],
                runtime={"kind": "subprocess_rpc", "entry": "worker.py"},
            )
            _write_manifest(plugin_dir / "plugin.json", manifest)

            result = pca.discover_composer_actions(bundled_dir=bundled_dir, user_dir=user_dir)
            self.assertTrue(result["ok"])
            self.assertEqual(len(result["actions"]), 1)
            self.assertEqual(result["actions"][0]["kind"], "rpc")
            self.assertEqual(result["actions"][0]["rpcMethod"], "rpc:test.method")

    def test_declarative_rpc_action_rejected(self):
        """Declarative plugins cannot contribute rpc actions (validation error)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_dir = pathlib.Path(tmpdir) / "bundled"
            user_dir = pathlib.Path(tmpdir) / "user"
            bundled_dir.mkdir()
            user_dir.mkdir()

            # Create a declarative plugin with an rpc action (invalid).
            plugin_dir = bundled_dir / "local.invalid-plugin"
            plugin_dir.mkdir()
            manifest = _mk_manifest(actions=[_mk_rpc_action()])  # runtime.kind is declarative
            _write_manifest(plugin_dir / "plugin.json", manifest)

            result = pca.discover_composer_actions(bundled_dir=bundled_dir, user_dir=user_dir)
            self.assertTrue(result["ok"])
            # Plugin should be skipped due to validation error, not appear in actions.
            self.assertEqual(len(result["actions"]), 0)
            self.assertIn("DECLARATIVE_CONTRIBUTION_NOT_ALLOWED", _codes(result))


# ---------------------------------------------------------------------------
# 2. Slash-command collision & override
# ---------------------------------------------------------------------------


class TestSlashCommandCollision(unittest.TestCase):
    def test_cross_plugin_collision_refused(self):
        """Two different plugins claiming the same slash command: first wins, error recorded."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_dir = pathlib.Path(tmpdir) / "bundled"
            user_dir = pathlib.Path(tmpdir) / "user"
            bundled_dir.mkdir()
            user_dir.mkdir()

            # Plugin A claims /test-cmd.
            plugin_a_dir = bundled_dir / "local.plugin-a"
            plugin_a_dir.mkdir()
            manifest_a = _mk_manifest(
                actions=[_mk_prompt_action("action-a", slashCommand="/test-cmd")],
                id="local.plugin-a",
            )
            _write_manifest(plugin_a_dir / "plugin.json", manifest_a)

            # Plugin B also claims /test-cmd (collision).
            plugin_b_dir = bundled_dir / "local.plugin-b"
            plugin_b_dir.mkdir()
            manifest_b = _mk_manifest(
                actions=[_mk_prompt_action("action-b", slashCommand="/test-cmd")],
                id="local.plugin-b",
            )
            _write_manifest(plugin_b_dir / "plugin.json", manifest_b)

            result = pca.discover_composer_actions(bundled_dir=bundled_dir, user_dir=user_dir)
            self.assertTrue(result["ok"])
            # Only one action should be kept (the first winner).
            self.assertEqual(len(result["actions"]), 1)
            self.assertEqual(result["actions"][0]["id"], "action-a")
            # Error should be recorded for the collision.
            self.assertIn("DUPLICATE_SLASH_COMMAND", _codes(result))

    def test_user_overrides_bundled_clean(self):
        """User plugin with same slash command as bundled: clean override, no collision error."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_dir = pathlib.Path(tmpdir) / "bundled"
            user_dir = pathlib.Path(tmpdir) / "user"
            bundled_dir.mkdir()
            user_dir.mkdir()

            # Bundled plugin claims /test-cmd.
            bundled_plugin_dir = bundled_dir / "local.bundled-plugin"
            bundled_plugin_dir.mkdir()
            manifest_bundled = _mk_manifest(
                actions=[_mk_prompt_action("bundled-action", slashCommand="/test-cmd")],
                id="local.bundled-plugin",
            )
            _write_manifest(bundled_plugin_dir / "plugin.json", manifest_bundled)

            # User plugin with same id overrides bundled (clean replacement).
            user_plugin_dir = user_dir / "local.bundled-plugin"
            user_plugin_dir.mkdir()
            manifest_user = _mk_manifest(
                actions=[_mk_prompt_action("user-action", slashCommand="/test-cmd")],
                id="local.bundled-plugin",
            )
            _write_manifest(user_plugin_dir / "plugin.json", manifest_user)

            result = pca.discover_composer_actions(bundled_dir=bundled_dir, user_dir=user_dir)
            self.assertTrue(result["ok"])
            # User override should win.
            self.assertEqual(len(result["actions"]), 1)
            self.assertEqual(result["actions"][0]["id"], "user-action")
            self.assertEqual(result["actions"][0]["source"], "user")
            # No collision error for same-plugin override.
            self.assertNotIn("DUPLICATE_SLASH_COMMAND", _codes(result))


# ---------------------------------------------------------------------------
# 3. Symlink & crash isolation
# ---------------------------------------------------------------------------


class TestSymlinkAndCrashIsolation(unittest.TestCase):
    @unittest.skipUnless(sys.platform != "win32", "Symlinks not widely supported on Windows")
    def test_symlink_escape_refused(self):
        """Symlinked plugin directory that escapes the root is refused."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_dir = pathlib.Path(tmpdir) / "bundled"
            user_dir = pathlib.Path(tmpdir) / "user"
            bundled_dir.mkdir()
            user_dir.mkdir()

            # Create a real plugin outside the root.
            external_dir = pathlib.Path(tmpdir) / "external-plugin"
            external_dir.mkdir()
            manifest = _mk_manifest()
            _write_manifest(external_dir / "plugin.json", manifest)

            # Create a symlink in bundled_dir pointing to external_dir.
            symlink_path = bundled_dir / "symlinked-plugin"
            try:
                symlink_path.symlink_to(external_dir, target_is_directory=True)
            except OSError:
                self.skipTest("Cannot create symlinks in this environment")

            result = pca.discover_composer_actions(bundled_dir=bundled_dir, user_dir=user_dir)
            self.assertTrue(result["ok"])
            # Symlink should be skipped with error.
            self.assertEqual(len(result["actions"]), 0)
            self.assertIn("PLUGIN_SYMLINK_SKIPPED", _codes(result))

    def test_bad_plugin_isolated_without_breaking_good_ones(self):
        """A bad plugin is isolated into errors; good plugins still load."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_dir = pathlib.Path(tmpdir) / "bundled"
            user_dir = pathlib.Path(tmpdir) / "user"
            bundled_dir.mkdir()
            user_dir.mkdir()

            # Good plugin.
            good_dir = bundled_dir / "local.good-plugin"
            good_dir.mkdir()
            good_manifest = _mk_manifest(actions=[_mk_prompt_action("good-action")])
            _write_manifest(good_dir / "plugin.json", good_manifest)

            # Bad plugin (invalid manifest).
            bad_dir = bundled_dir / "local.bad-plugin"
            bad_dir.mkdir()
            bad_manifest = _mk_manifest(actions=[_mk_prompt_action("bad-action")], version="invalid")
            _write_manifest(bad_dir / "plugin.json", bad_manifest)

            result = pca.discover_composer_actions(bundled_dir=bundled_dir, user_dir=user_dir)
            self.assertTrue(result["ok"])
            # Good plugin should still be discovered.
            action_ids = [a["id"] for a in result["actions"]]
            self.assertIn("good-action", action_ids)
            # Bad plugin should be reported in errors.
            self.assertTrue(len(result["errors"]) > 0)

    def test_recursion_error_crash_isolation(self):
        """A plugin that raises RecursionError during validation is isolated; siblings still load."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_dir = pathlib.Path(tmpdir) / "bundled"
            user_dir = pathlib.Path(tmpdir) / "user"
            bundled_dir.mkdir()
            user_dir.mkdir()

            # Good plugin.
            good_dir = bundled_dir / "local.good"
            good_dir.mkdir()
            _write_manifest(good_dir / "plugin.json", _mk_manifest(actions=[_mk_prompt_action("good-action")]))

            # Crashing plugin (will raise RecursionError during validation).
            crash_dir = bundled_dir / "local.crash"
            crash_dir.mkdir()
            _write_manifest(
                crash_dir / "plugin.json",
                _mk_manifest(actions=[_mk_prompt_action("crash-action")], id="local.crash"),
            )

            orig_validate = pc.validate_manifest

            def _flaky_validate(manifest, **kwargs):
                if manifest.get("id") == "local.crash":
                    raise RecursionError("simulated deep nesting")
                return orig_validate(manifest, **kwargs)

            with mock.patch.object(pc, "validate_manifest", side_effect=_flaky_validate):
                result = pca.discover_composer_actions(bundled_dir=bundled_dir, user_dir=user_dir)

            self.assertTrue(result["ok"])
            # Good plugin should still be discovered.
            action_ids = [a["id"] for a in result["actions"]]
            self.assertIn("good-action", action_ids)
            self.assertNotIn("crash-action", action_ids)
            # Crashing plugin should be reported in errors.
            error_codes = {e["code"] for e in result["errors"]}
            self.assertIn("PLUGIN_VALIDATION_ERROR", error_codes)

    def test_manifest_too_large_rejected(self):
        """A plugin.json exceeding 1 MB is rejected with MANIFEST_TOO_LARGE."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_dir = pathlib.Path(tmpdir) / "bundled"
            user_dir = pathlib.Path(tmpdir) / "user"
            bundled_dir.mkdir()
            user_dir.mkdir()

            # Good plugin.
            good_dir = bundled_dir / "local.good"
            good_dir.mkdir()
            _write_manifest(good_dir / "plugin.json", _mk_manifest(actions=[_mk_prompt_action("good-action")]))

            # Oversized manifest (> 1 MB).
            huge_dir = bundled_dir / "local.huge"
            huge_dir.mkdir()
            huge_manifest = b"{" + (b" " * 1_000_001) + b"}"
            (huge_dir / "plugin.json").write_bytes(huge_manifest)

            result = pca.discover_composer_actions(bundled_dir=bundled_dir, user_dir=user_dir)
            self.assertTrue(result["ok"])
            # Good plugin should still load.
            action_ids = [a["id"] for a in result["actions"]]
            self.assertIn("good-action", action_ids)
            # Huge manifest should be reported.
            error_codes = {e["code"] for e in result["errors"]}
            self.assertIn("MANIFEST_TOO_LARGE", error_codes)

    def test_error_list_capped_at_100(self):
        """Error list is capped at 100 entries even when more bad plugins exist."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_dir = pathlib.Path(tmpdir) / "bundled"
            user_dir = pathlib.Path(tmpdir) / "user"
            bundled_dir.mkdir()
            user_dir.mkdir()

            # Create 115 bad plugin dirs (invalid JSON).
            for i in range(115):
                bad_dir = bundled_dir / f"local.bad-{i:03d}"
                bad_dir.mkdir()
                (bad_dir / "plugin.json").write_text("{not-json", encoding="utf-8")

            result = pca.discover_composer_actions(bundled_dir=bundled_dir, user_dir=user_dir)
            self.assertTrue(result["ok"])
            self.assertEqual(len(result["errors"]), 100)


# ---------------------------------------------------------------------------
# 4. Prompt template rendering
# ---------------------------------------------------------------------------


class TestPromptTemplateRendering(unittest.TestCase):
    def test_single_pass_no_reexpansion(self):
        """Variables are substituted once; no re-scanning for nested placeholders."""
        template = "Hello {{name}}, your id is {{id}}"
        variables = {"name": "Alice", "id": "123"}
        result = pca.render_prompt_template(template, variables)
        self.assertEqual(result, "Hello Alice, your id is 123")

    def test_no_format_injection(self):
        """Templates never evaluate Python expressions or attribute traversal."""
        # These should remain untouched, not be evaluated.
        template = "Test {obj.__class__} and {{safe}}"
        variables = {"safe": "ok"}
        result = pca.render_prompt_template(template, variables)
        # The {obj.__class__} should remain as literal text (not expanded).
        self.assertIn("{obj.__class__}", result)
        self.assertIn("ok", result)

    def test_unknown_placeholder_untouched(self):
        """Unknown placeholders remain untouched in the output."""
        template = "Hello {{name}}, your role is {{role}}"
        variables = {"name": "Bob"}
        result = pca.render_prompt_template(template, variables)
        self.assertEqual(result, "Hello Bob, your role is {{role}}")

    def test_control_chars_stripped(self):
        """NUL and control characters are stripped (except \n and \t)."""
        template = "Hello\x00\tWorld\nTest\x1f"
        result = pca.render_prompt_template(template, {})
        self.assertEqual(result, "Hello\tWorld\nTest")

    def test_length_clamping(self):
        """Output is clamped to max_len."""
        template = "A" * 10000
        result = pca.render_prompt_template(template, {}, max_len=100)
        self.assertEqual(len(result), 100)
        self.assertEqual(result, "A" * 100)

    def test_non_string_values_converted(self):
        """Non-string variable values are converted to strings."""
        template = "Count: {{count}}, Active: {{active}}"
        variables = {"count": 42, "active": True}
        result = pca.render_prompt_template(template, variables)
        self.assertEqual(result, "Count: 42, Active: True")


# ---------------------------------------------------------------------------
# 5. Slash command matching
# ---------------------------------------------------------------------------


class TestSlashCommandMatching(unittest.TestCase):
    def test_exact_match_with_remainder(self):
        """Exact leading slash command match with remainder arguments."""
        actions = [
            _mk_prompt_action("action-1", slashCommand="/ship-check"),
            _mk_prompt_action("action-2", slashCommand="/test"),
        ]
        matched, remainder = pca.match_slash_command(actions, "/ship-check --fast")
        self.assertIsNotNone(matched)
        self.assertEqual(matched["id"], "action-1")
        self.assertEqual(remainder, "--fast")

    def test_exact_match_no_remainder(self):
        """Exact slash command match with no remainder."""
        actions = [_mk_prompt_action("action-1", slashCommand="/test")]
        matched, remainder = pca.match_slash_command(actions, "/test")
        self.assertIsNotNone(matched)
        self.assertEqual(matched["id"], "action-1")
        self.assertEqual(remainder, "")

    def test_no_match_returns_none(self):
        """No matching slash command returns None."""
        actions = [_mk_prompt_action("action-1", slashCommand="/test")]
        matched, remainder = pca.match_slash_command(actions, "/unknown")
        self.assertIsNone(matched)
        self.assertEqual(remainder, "/unknown")

    def test_non_slash_input_returns_none(self):
        """Input that doesn't start with / returns None."""
        actions = [_mk_prompt_action("action-1", slashCommand="/test")]
        matched, remainder = pca.match_slash_command(actions, "hello world")
        self.assertIsNone(matched)
        self.assertEqual(remainder, "hello world")

    def test_case_sensitive_match(self):
        """Slash command matching is case-sensitive."""
        actions = [_mk_prompt_action("action-1", slashCommand="/test")]
        # Uppercase should not match.
        matched, _ = pca.match_slash_command(actions, "/TEST")
        self.assertIsNone(matched)


# ---------------------------------------------------------------------------
# 6. HTTP endpoint contract
# ---------------------------------------------------------------------------


class TestHttpEndpoint(unittest.TestCase):
    def test_route_matching(self):
        """handle_get_plugin_composer_actions matches exact route and returns True."""
        with tempfile.TemporaryDirectory() as tmpdir:
            bundled_dir = pathlib.Path(tmpdir) / "bundled"
            user_dir = pathlib.Path(tmpdir) / "user"
            bundled_dir.mkdir()
            user_dir.mkdir()

            # Create a minimal plugin so discovery doesn't crash.
            plugin_dir = bundled_dir / "local.test"
            plugin_dir.mkdir()
            manifest = _mk_manifest()
            _write_manifest(plugin_dir / "plugin.json", manifest)

            # Mock handler.
            class MockHandler:
                def __init__(self):
                    self.json_called = False
                    self.status_code = None
                    self.payload = None
                    self.extra_headers = None

                def _json(self, status, data, extra_headers=None):
                    self.json_called = True
                    self.status_code = status
                    self.payload = data
                    self.extra_headers = extra_headers

            handler = MockHandler()
            with mock.patch.object(pca, "default_bundled_plugins_dir", return_value=bundled_dir), \
                 mock.patch.object(pca, "default_user_plugins_dir", return_value=user_dir):
                result = pca.handle_get_plugin_composer_actions(handler, "/api/plugins/composer-actions")

            self.assertTrue(result)
            self.assertTrue(handler.json_called)
            self.assertEqual(handler.status_code, 200)
            self.assertEqual(handler.extra_headers, {"Cache-Control": "no-store"})
            self.assertEqual(handler.payload["schema"], "wolfeden-plugin-composer-actions.v1")
            self.assertEqual(len(handler.payload["actions"]), 1)
            self.assertEqual(handler.payload["actions"][0]["id"], "test-action")

    def test_non_matching_route_returns_false(self):
        """handle_get_plugin_composer_actions returns False for non-matching routes."""

        class MockHandler:
            pass

        handler = MockHandler()
        result = pca.handle_get_plugin_composer_actions(handler, "/api/other")
        self.assertFalse(result)


if __name__ == "__main__":
    unittest.main()