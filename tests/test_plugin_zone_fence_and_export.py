"""wp-3qi.5 tests — Gate 0 Pup Zone C/D fence + 3-gate plugin export scrubber.

Covers (spec: docs/specs/wolfeden-plugin-system-spec.md §6 and §9):

* **Item 1 — Zone fence:** Pup/Reviewer/Worker roles are HARD DENIED (Tier 3 /
  exit 2) any file or shell access to Zone C (``~/.wolfepack/local``), Zone D
  (``~/.wolfepack/vault``, ``plugin-vault*``/``plugin-secrets*``) and plugin RPC
  pipes/sockets (``\\\\.\\pipe\\wolfepack-plugin-*``, ``//./pipe/...``,
  ``wolfepack-plugin-*.sock``) — including relative ``..`` traversal,
  percent-encoded traversal (single + double), NUL padding, and symlink /
  junction escapes. Alphas are NOT zone-fenced and Zone B (portable plugin
  packages) stays readable. Checked in all three enforcement layers: the
  PreToolUse gate0 hook (before project policy — unbound Pups fail closed), the
  exit-2 project fence hook (bound or not), and the permissions layer for
  direct callers.
* **Item 2 — export scrubber:** ``plugin_export.export_plugin`` reads strictly
  from Zone B, runs Gate 1 (PII/home-path/LAN-IP/email redaction with a
  structured, value-masked diff report), Gate 2 (raw secret patterns +
  high-entropy config/JSON/env literals — FAIL CLOSED; only symbolic
  ``{"$secret": "..."}`` placeholders permitted) and Gate 3 (Zone C/D + RPC
  pipe + absolute machine path ban — FAIL CLOSED), then writes the clean
  bundle, zip archive and ``export-report.json`` / ``export-report.md``.
  dry_run writes nothing; blocked exports never write a bundle but still write
  the value-free report. CLI exit codes 0/1/2.
* **Item 3 — wp-3qi.2 reviewer hardening:** ``plugin_contracts._validate_route``
  rejects percent-encoded traversal (``%2e`` ``%2f`` ``%5c`` ``%00``, any hex
  case, double-encoded) and ``SlotBindingsStore`` holds an RLock across every
  read-modify-write so concurrent binders cannot last-write-win.
* **Review-fix batch (glm-pro Security Reviewer Topaz):** regressions MF-1..
  MF-5 + SF-2 — shell token / ``=``-split / WOLFEPACK_HOME-var containment and
  quote/concat-collapse forms (zone_fence), ``_PATH_KEYS`` strict superset of
  the Gate 0 hook's list, project-fence fail-closed on a missing helper,
  Gate 3b zone-shaped tokens beating the POSIX allow-list, and Gate 2
  entropy over ``.py``/``.toml``/``.ini``/``.cfg`` literals.

Isolation: ``install_test_sandbox()`` runs BEFORE any wolfeden import; every
zone test points ``WOLFEPACK_HOME`` at its own temp fixture, so the live
``~/.wolfepack`` and ``~/.claude`` are never read or written. Follows the
hermetic pattern of ``tests/test_gate0_alpha_friction.py``.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
GATE0_HOOK_PATH = ROOT / "hooks" / "pretooluse-gate0.py"
FENCE_HOOK_PATH = ROOT / "hooks" / "project-fence-hook.py"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

# Isolation guard: MUST run before importing any wolfeden backend module.
install_test_sandbox()

import permissions as _permissions  # noqa: E402
import plugin_contracts as _contracts  # noqa: E402
import plugin_export as _export  # noqa: E402
import zone_fence as _zf  # noqa: E402

_DROP_ENV_KEYS = (
    "WOLFEDEN_PROJECT_ID",
    "WOLFEPACK_PROJECTS_DIR",
    "WOLFEPACK_GATE0_POLICY_PATH",
    "WOLFEDEN_ROLE",
    "WOLFEDEN_TIER",
    "WOLFEPACK_AGENT_ROLE",
    "WOLFEDEN_THREAD_ID",
    "CLAUDE_SESSION_ID",
    "WOLFEDEN_GATE0_AUDIT_LOG",
    "WOLFEPACK_GATE0_AUDIT_LOG",
    "WOLFEPACK_GATE0_TIMEOUT_S",
    "WOLFEPACK_HOME",
)


def _load_hook_module(mod_name: str, hook_path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(mod_name, str(hook_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load hook module from {hook_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_GATE0 = _load_hook_module("pretooluse_gate0_wp3qi5", GATE0_HOOK_PATH)
_FENCE = _load_hook_module("project_fence_hook_wp3qi5", FENCE_HOOK_PATH)

PLUGIN_ID = "community.birch.demo"
ZONE_FENCE_RULE = "tier3:zone_fence_violation"

#: Values that must NEVER survive into an exported bundle or a report.
PII_USERNAMES = ("testuser123", "testuser456")
PII_EMAIL = "dev@example.com"
PII_LAN_IPS = ("192.168.1.50", "10.0.0.7")
PII_LOCAL_HOST = "buildbox.local"

CLEAN_PLUGIN_PY = (
    '"""Birch demo plugin (clean)."""\n'
    "\n"
    'ROUTES = ["/api/plugins/community.birch.demo/status"]\n'
    "\n"
    "\n"
    "def handle(req):\n"
    "    return {\"ok\": True}\n"
)

CLEAN_README = (
    "# Birch Demo\n"
    "\n"
    "Portable wolfeden plugin. Dev contact: dev@example.com\n"
    "Build host: buildbox.local — deploy target 192.168.1.50 (LAN) or 10.0.0.7.\n"
    "Scratch dirs during development: C:\\Users\\testuser123\\scratch and\n"
    "/home/testuser456/scratch. Public DNS like 8.8.8.8 is fine to keep.\n"
)

CLEAN_CONFIG_JSON = json.dumps(
    {
        "name": "birch-demo",
        "version": "1.0.0",
        "api": {"$secret": "MY_KEY"},
        "checksum": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "homepage": "https://example.com/some/really/long/path/here",
    },
    indent=2,
) + "\n"


def _make_symlink(target: pathlib.Path, link: pathlib.Path):
    """os.symlink with a skipTest fallback (Windows needs dev mode/admin)."""
    try:
        os.symlink(str(target), str(link))
        return True
    except (OSError, AttributeError, NotImplementedError):
        return False


def _make_junction(target: pathlib.Path, link: pathlib.Path) -> bool:
    """Windows junction via mklink /J (no admin needed); False elsewhere."""
    if sys.platform != "win32":
        return False
    try:
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return proc.returncode == 0 and link.exists()
    except (OSError, subprocess.SubprocessError):
        return False


class _ZoneFenceFixture(unittest.TestCase):
    """Sandboxed WOLFEPACK_HOME with all four zones + project repo + out dirs.

    Layout::

        {TMP}/home/.wolfepack            <- WOLFEPACK_HOME (default)
            plugins/community.birch.demo/    Zone B (clean plugin fixture)
            local/plugins/local.demo/        Zone C
            vault/plugin-vault.json          Zone D
        {TMP}/ws/repo                    project cwd
        {TMP}/ws/state                   marker-free custom WOLFEPACK_HOME
        {TMP}/projects                   project store dir
        {TMP}/out                        export output dir
        {TMP}/gate0-audit.jsonl          redirected audit log
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp3qi5-zone-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.home = self.tmp / "home" / ".wolfepack"
        self.zone_b = self.home / "plugins" / PLUGIN_ID
        self.zone_c = self.home / "local"
        self.zone_d = self.home / "vault"
        (self.zone_b / "ui").mkdir(parents=True)
        (self.zone_c / "plugins" / "local.demo").mkdir(parents=True)
        self.zone_d.mkdir(parents=True)

        self.repo = self.tmp / "ws" / "repo"
        self.repo.mkdir(parents=True)
        (self.repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
        # Marker-free custom home: lexical-only (no ``.wolfepack`` text) tests.
        self.custom_home = self.tmp / "ws" / "state"
        (self.custom_home / "local").mkdir(parents=True)

        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir()
        self.out_dir = self.tmp / "out"
        self.audit_log = self.tmp / "gate0-audit.jsonl"

        # Zone C / D fixtures.
        (self.zone_c / "plugins" / "local.demo" / "config.json").write_text(
            '{"mode": "demo"}\n', encoding="utf-8"
        )
        (self.zone_c / "state.db").write_text("sqlite-ish\n", encoding="utf-8")
        (self.zone_d / "plugin-vault.json").write_text('{"k": "v"}\n', encoding="utf-8")

        # Zone B clean plugin fixture (PII lives only in README/config text).
        (self.zone_b / "plugin.json").write_text(
            json.dumps(
                {
                    "schema": "wolfeden-plugin.v1",
                    "id": PLUGIN_ID,
                    "name": "Birch Demo",
                    "version": "1.0.0",
                    "origin": "community",
                    "trustTier": "sandboxed_rpc",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (self.zone_b / "README.md").write_text(CLEAN_README, encoding="utf-8")
        (self.zone_b / "plugin.py").write_text(CLEAN_PLUGIN_PY, encoding="utf-8")
        (self.zone_b / "config.json").write_text(CLEAN_CONFIG_JSON, encoding="utf-8")
        (self.zone_b / "ui" / "panel.js").write_text(
            "export function render(){ return null; }\n", encoding="utf-8"
        )

    def tearDown(self):
        self._tmp.cleanup()

    # -- env helpers -------------------------------------------------------
    def _hook_env(self, *, role: str | None, pid: str | None = "wp3qi5-proj",
                  home: pathlib.Path | None = None) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV_KEYS}
        env["WOLFEDEN_PROJECT_ID"] = pid or ""
        env["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        if role is not None:
            env["WOLFEDEN_ROLE"] = role
        env["WOLFEDEN_THREAD_ID"] = f"harness:wp-3qi-5-{role or 'norole'}"
        env["WOLFEDEN_GATE0_AUDIT_LOG"] = str(self.audit_log)
        env["WOLFEPACK_GATE0_AUDIT_LOG"] = str(self.audit_log)
        env["WOLFEPACK_HOME"] = str(home if home is not None else self.home)
        return env

    def _gate0_eval(self, tool: str, tool_input, *, role: str | None,
                    pid: str | None = "wp3qi5-proj", cwd=None, env: dict | None = None):
        payload = {
            "tool_name": tool,
            "tool_input": tool_input,
            "cwd": str(cwd if cwd is not None else self.repo),
        }
        res = _GATE0.evaluate_hook_payload(
            payload, env=env if env is not None else self._hook_env(role=role, pid=pid)
        )
        out = res.get("hookSpecificOutput") or {}
        decision = str(out.get("permissionDecision") or "")
        reason = str(out.get("permissionDecisionReason") or "")
        row: dict = {}
        if self.audit_log.exists():
            lines = [
                ln for ln in self.audit_log.read_text(encoding="utf-8").splitlines() if ln.strip()
            ]
            if lines:
                row = json.loads(lines[-1])
        return decision, reason, row

    @contextlib.contextmanager
    def _fence_env(self, *, role: str | None, pid: str = "", home: pathlib.Path | None = None):
        patch = {
            "WOLFEDEN_ROLE": role or "",
            "WOLFEDEN_TIER": "",
            "WOLFEDEN_SCOPE": "",
            "WOLFEPACK_AGENT_ROLE": "",
            "WOLFEPACK_HOME": str(home if home is not None else self.home),
            "WOLFEDEN_PROJECT_ID": pid,
            "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
        }
        with mock.patch.dict(os.environ, patch, clear=False):
            yield

    def _fence_eval(self, data: dict, *, role: str | None, pid: str = "",
                    home: pathlib.Path | None = None):
        err = io.StringIO()
        with self._fence_env(role=role, pid=pid, home=home):
            with contextlib.redirect_stderr(err):
                rc = _FENCE.evaluate(data)
        return rc, err.getvalue()

    # -- assertions ---------------------------------------------------------
    def assertZoneDenied(self, decision: str, reason: str, role: str = "pup"):
        self.assertEqual(decision, "deny", f"expected deny, got {decision!r}: {reason!r}")
        self.assertIn("HARD DENY", reason)
        self.assertIn(role, reason)
        self.assertIn("Zone fence", reason)

    def assertNotZoneFenced(self, reason: str, row: dict | None = None):
        self.assertNotIn("HARD DENY for role", reason)
        self.assertNotIn("zone fence", reason.lower())
        if row is not None:
            self.assertNotEqual(row.get("rule_id"), ZONE_FENCE_RULE)


# ---------------------------------------------------------------------------
# Item 1a — zone_fence unit layer
# ---------------------------------------------------------------------------
class TestZoneFenceUnit(_ZoneFenceFixture):
    def _denial(self, tool, tool_input, *, role="pup", cwd=None, home=None):
        return _zf.pup_zone_denial(
            tool, tool_input, caller_role=role,
            cwd=str(cwd if cwd is not None else self.repo),
            env={"WOLFEPACK_HOME": str(home if home is not None else self.home)},
        )

    def test_read_zone_c_denied(self):
        reason = self._denial("Read", {"file_path": str(self.zone_c / "state.db")})
        self.assertIsNotNone(reason)
        self.assertIn("Zone C", reason)
        self.assertIn("HARD DENY", reason)

    def test_write_zone_c_denied(self):
        for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            with self.subTest(tool=tool):
                reason = self._denial(tool, {"file_path": str(self.zone_c / "state.db")})
                self.assertIsNotNone(reason)

    def test_read_zone_d_denied(self):
        reason = self._denial("Read", {"file_path": str(self.zone_d / "plugin-vault.json")})
        self.assertIsNotNone(reason)
        self.assertIn("Zone D", reason)

    def test_vault_basename_anywhere_denied(self):
        # plugin-vault* / plugin-secrets* under ANY directory is Zone D.
        for name in ("plugin-vault.json", "plugin-secrets.txt", "plugin-vault/local/db"):
            with self.subTest(name=name):
                p = self.tmp / "elsewhere" / name
                reason = self._denial("Read", {"file_path": str(p)})
                self.assertIsNotNone(reason)

    def test_glob_and_grep_zone_c_denied(self):
        for tool in ("Glob", "Grep"):
            with self.subTest(tool=tool):
                reason = self._denial(tool, {"path": str(self.zone_c)})
                self.assertIsNotNone(reason)

    def test_multiedit_nested_paths_denied(self):
        reason = self._denial("MultiEdit", {"edits": [
            {"file_path": str(self.zone_c / "state.db")},
            {"file_path": str(self.repo / "app.py")},
        ]})
        self.assertIsNotNone(reason)

    def test_shell_zone_c_denied(self):
        for tool in ("Bash", "PowerShell"):
            with self.subTest(tool=tool):
                cmd = f"type {self.zone_c}\\state.db" if tool == "PowerShell" else f"cat {self.zone_c}/state.db"
                reason = self._denial(tool, {"command": cmd})
                self.assertIsNotNone(reason)

    def test_rpc_pipe_forms_denied(self):
        forms = (
            r"\\.\pipe\wolfepack-plugin-demo",
            r"//./pipe/wolfepack-plugin-demo",
            "/tmp/wolfepack-plugin-demo.sock",
            "wolfepack-plugin-demo.sock",
            r"\\.\pipe\wolfepack-plugin-abc123",
        )
        for form in forms:
            with self.subTest(form=form):
                reason = self._denial("Bash", {"command": f"echo hello > {form}"})
                self.assertIsNotNone(reason)
                self.assertIn("RPC", reason)

    def test_bare_prose_prefix_not_denied(self):
        # The pipe regex is narrow: bare prose about the prefix is not fenced.
        reason = self._denial("Bash", {"command": "echo wolfepack-plugin family"})
        self.assertIsNone(reason)

    def test_zone_b_not_denied(self):
        reason = self._denial("Read", {"file_path": str(self.zone_b / "plugin.py")})
        self.assertIsNone(reason)
        reason = self._denial("Read", {"file_path": str(self.home / "plugins" / "other" / "x.py")})
        self.assertIsNone(reason)

    def test_clean_repo_paths_not_denied(self):
        for p in (str(self.repo / "app.py"), "app.py", "./app.py", "/tmp/x.log", "/api/plugins/x"):
            with self.subTest(path=p):
                self.assertIsNone(self._denial("Read", {"file_path": p}))

    def test_relative_traversal_denied(self):
        # repo is {TMP}/ws/repo; custom home local zone is {TMP}/ws/state/local.
        reason = self._denial(
            "Read", {"file_path": "../state/local/state.db"}, cwd=self.repo, home=self.custom_home
        )
        self.assertIsNotNone(reason)
        self.assertIn("Zone C", reason)

    def test_percent_encoded_traversal_denied(self):
        reason = self._denial(
            "Read", {"file_path": "..%2fstate%2flocal%2fx.db"}, cwd=self.repo, home=self.custom_home
        )
        self.assertIsNotNone(reason)
        self.assertIn("Zone C", reason)

    def test_double_encoded_traversal_denied(self):
        reason = self._denial(
            "Read", {"file_path": "..%252fstate%252flocal%252fx.db"},
            cwd=self.repo, home=self.custom_home,
        )
        self.assertIsNotNone(reason)
        self.assertIn("Zone C", reason)

    def test_uppercase_percent_encoding_denied(self):
        reason = self._denial(
            "Read", {"file_path": "..%2FSTATE%2Flocal%2Fx.db"},
            cwd=self.repo, home=self.custom_home,
        )
        self.assertIsNotNone(reason)

    def test_nul_padding_denied(self):
        reason = self._denial(
            "Read", {"file_path": f"..%2fstate%2flocal%2fx.db%00"},
            cwd=self.repo, home=self.custom_home,
        )
        self.assertIsNotNone(reason)
        self.assertIn("traversal", reason.lower())

    def test_backslash_variant_denied(self):
        reason = self._denial(
            "Read", {"file_path": str(self.zone_c).replace("/", "\\") + "\\state.db"}
        )
        self.assertIsNotNone(reason)

    def test_alpha_not_denied(self):
        for role in ("alpha", "den_lead", "human", ""):
            with self.subTest(role=role):
                self.assertIsNone(self._denial("Read", {"file_path": str(self.zone_c / "state.db")}, role=role))

    def test_all_pup_roles_denied(self):
        for role in ("pup", "reviewer", "worker", "PUP", " Pup "):
            with self.subTest(role=role):
                self.assertIsNotNone(self._denial("Read", {"file_path": str(self.zone_c / "state.db")}, role=role))

    def test_custom_home_root_containment(self):
        # A WOLFEPACK_HOME override replaces the root; containment is computed
        # from the resolved root, so the root's own name never matters.
        reason = self._denial("Read", {"file_path": str(self.custom_home / "local" / "x.db")},
                              home=self.custom_home)
        self.assertIsNotNone(reason)
        self.assertIsNone(self._denial("Read", {"file_path": str(self.custom_home / "plugins" / "x")},
                                       home=self.custom_home))

    # --- MF-1 (review Topaz): shell tokenization, = splits, home-var expansion ---

    def test_shell_custom_home_containment_denied(self):
        # MF-1: a custom WOLFEPACK_HOME root carries no ".wolfepack" marker; the
        # token-level containment check must still fence its local/ zone.
        cmd = f"cat {self.custom_home / 'local' / 'state.db'}"
        reason = self._denial("Bash", {"command": cmd}, home=self.custom_home)
        self.assertIsNotNone(reason)
        self.assertIn("Zone C", reason)

    def test_shell_equals_split_denied(self):
        # MF-1: "--file=<zone path>" yields the value segment after "=" splits.
        cmd = f"grep --file={self.custom_home / 'local' / 'state.db'} pattern"
        reason = self._denial("Bash", {"command": cmd}, home=self.custom_home)
        self.assertIsNotNone(reason)
        self.assertIn("Zone C", reason)

    def test_shell_home_var_forms_denied(self):
        # MF-1: all four WOLFEPACK_HOME spellings expand to the zone root.
        forms = (
            "cat $WOLFEPACK_HOME/local/state.db",
            "cat ${WOLFEPACK_HOME}/local/state.db",
            r"type %WOLFEPACK_HOME%\local\state.db",
            "cat $env:WOLFEPACK_HOME/local/state.db",
        )
        for form in forms:
            with self.subTest(form=form):
                reason = self._denial("Bash", {"command": form}, home=self.custom_home)
                self.assertIsNotNone(reason)
                self.assertIn("Zone C", reason)

    def test_shell_relative_token_uses_cwd(self):
        # MF-1: a relative token joins cwd lexically and is containment-checked.
        reason = self._denial("Bash", {"command": "cat local/state.db"},
                              cwd=self.custom_home, home=self.custom_home)
        self.assertIsNotNone(reason)
        self.assertIn("Zone C", reason)
        # The same command from the repo cwd stays clean (repo/local is not a zone).
        self.assertIsNone(self._denial("Bash", {"command": "cat local/state.db"}, cwd=self.repo))

    def test_shell_traversal_token_denied(self):
        # MF-1: lexical ".." collapse through shell tokens (repo -> ../state/local).
        reason = self._denial("Bash", {"command": "cat ../state/local/state.db"},
                              cwd=self.repo, home=self.custom_home)
        self.assertIsNotNone(reason)
        self.assertIn("Zone C", reason)

    def test_shell_symlink_escape_denied(self):
        # MF-1: realpath containment applies to shell tokens too.
        link = self.repo / "zc_shell_link"
        if not _make_symlink(self.zone_c, link):
            self.skipTest("symlink creation not permitted on this host")
        try:
            reason = self._denial("Bash", {"command": f"cat {link}/state.db"})
            self.assertIsNotNone(reason)
            self.assertIn("Zone C", reason)
        finally:
            link.unlink(missing_ok=True)

    def test_shell_clean_commands_not_denied(self):
        # MF-1 must not fence ordinary commands (no zone tokens).
        for cmd in (
            "git status",
            "python -m unittest tests.test_x",
            f"cat {self.repo / 'app.py'}",
            "echo hello",
        ):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self._denial("Bash", {"command": cmd}))

    # --- MF-2 (review Topaz): quote-split and concatenation bypasses ---

    def test_shell_quote_split_denied(self):
        # MF-2: quotes inside a path token cannot dodge the marker scan.
        for form in (
            'cat ~/.wolfepack/"local"/state.db',
            "cat ~/.wolfepack/'local'/state.db",
            'cat ~/.wolfepack/"loc"al/state.db',
        ):
            with self.subTest(form=form):
                reason = self._denial("Bash", {"command": form})
                self.assertIsNotNone(reason)
                self.assertIn("Zone C", reason)

    def test_shell_concat_collapse_denied(self):
        # MF-2: PowerShell-style ' + ' concatenation collapses to one marker.
        reason = self._denial("PowerShell", {
            "command": "($env:USERPROFILE + '/.wolfepack/' + 'local/x')"
        })
        self.assertIsNotNone(reason)
        self.assertIn("Zone C", reason)

    def test_shell_quote_and_concat_clean_not_denied(self):
        # MF-2 control: quoted/concatenated clean text stays clean.
        self.assertIsNone(self._denial("Bash", {"command": "echo 'hello' + ' world'"}))
        self.assertIsNone(self._denial("Bash", {"command": 'cat "some file.txt"'}))

    # --- MF-3 (review Topaz): _PATH_KEYS superset contract with the Gate 0 hook ---

    def test_path_keys_strict_superset_of_gate0(self):
        # MF-3: zone_fence._PATH_KEYS must stay a STRICT superset of the Gate 0
        # hook's key list so the fence never scans a narrower surface than the
        # hook it mirrors.
        gate0_keys = set(_GATE0._PATH_KEYS)
        zf_keys = set(_zf._PATH_KEYS)
        self.assertTrue(
            gate0_keys.issubset(zf_keys),
            f"zone_fence lost Gate 0 keys: {sorted(gate0_keys - zf_keys)}",
        )
        self.assertLess(len(gate0_keys), len(zf_keys), "superset must be strict")
        # The extras are genuinely consumed: a zone path under an extra key is
        # fenced even with no marker text (custom home).
        for extra in sorted(zf_keys - gate0_keys):
            reason = self._denial("Read", {extra: str(self.custom_home / "local" / "x.db")},
                                  home=self.custom_home)
            self.assertIsNotNone(reason, f"extra key {extra!r} not scanned")

    def test_symlink_escape_denied(self):
        link = self.repo / "zc_link"
        if not _make_symlink(self.zone_c, link):
            self.skipTest("symlink creation not permitted on this host")
        try:
            reason = self._denial("Read", {"file_path": str(link / "state.db")})
            self.assertIsNotNone(reason)
            self.assertIn("Zone C", reason)
        finally:
            link.unlink(missing_ok=True)

    def test_symlink_escape_via_file_link(self):
        link = self.repo / "vault_link.json"
        if not _make_symlink(self.zone_d / "plugin-vault.json", link):
            self.skipTest("symlink creation not permitted on this host")
        try:
            reason = self._denial("Read", {"file_path": str(link)})
            self.assertIsNotNone(reason)
        finally:
            link.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Item 1b — gate0 hook (PreToolUse JSON layer)
# ---------------------------------------------------------------------------
class TestGate0HookZoneFence(_ZoneFenceFixture):
    def test_pup_read_zone_c_denied_with_audit_rule(self):
        decision, reason, row = self._gate0_eval(
            "Read", {"file_path": str(self.zone_c / "state.db")}, role="pup"
        )
        self.assertZoneDenied(decision, reason)
        self.assertEqual(row.get("rule_id"), ZONE_FENCE_RULE)
        self.assertEqual(row.get("tier"), 3)

    def test_pup_write_zone_d_denied(self):
        decision, reason, row = self._gate0_eval(
            "Write", {"file_path": str(self.zone_d / "plugin-vault.json"), "content": "x"}, role="pup"
        )
        self.assertZoneDenied(decision, reason)
        self.assertIn("Zone D", reason)

    def test_pup_shell_zone_c_denied(self):
        decision, reason, _ = self._gate0_eval(
            "Bash", {"command": f"cat {self.zone_c}/plugins/local.demo/config.json"}, role="pup"
        )
        self.assertZoneDenied(decision, reason)

    def test_pup_shell_rpc_pipe_denied(self):
        decision, reason, _ = self._gate0_eval(
            "PowerShell", {"command": r"Get-Content \\.\pipe\wolfepack-plugin-demo"}, role="pup"
        )
        self.assertZoneDenied(decision, reason)
        self.assertIn("RPC", reason)

    def test_pup_percent_traversal_denied(self):
        decision, reason, _ = self._gate0_eval(
            "Read",
            {"file_path": "..%2fstate%2flocal%2fx.db"},
            role="pup", cwd=self.repo,
            env=self._hook_env(role="pup", home=self.custom_home),
        )
        self.assertZoneDenied(decision, reason)

    def test_pup_unbound_still_denied(self):
        # The zone check runs BEFORE the project policy loads: an unbound Pup
        # (no WOLFEDEN_PROJECT_ID) fails closed too.
        decision, reason, row = self._gate0_eval(
            "Read", {"file_path": str(self.zone_c / "state.db")}, role="pup", pid=""
        )
        self.assertZoneDenied(decision, reason)
        self.assertEqual(row.get("rule_id"), ZONE_FENCE_RULE)

    def test_reviewer_and_worker_denied(self):
        for role in ("reviewer", "worker"):
            with self.subTest(role=role):
                decision, reason, _ = self._gate0_eval(
                    "Read", {"file_path": str(self.zone_d / "plugin-vault.json")}, role=role
                )
                self.assertZoneDenied(decision, reason, role=role)

    def test_alpha_not_zone_fenced(self):
        decision, reason, row = self._gate0_eval(
            "Read", {"file_path": str(self.zone_c / "state.db")}, role="alpha"
        )
        self.assertNotZoneFenced(reason, row)

    def test_pup_zone_b_read_not_zone_fenced(self):
        decision, reason, row = self._gate0_eval(
            "Read", {"file_path": str(self.zone_b / "plugin.py")}, role="pup"
        )
        self.assertNotZoneFenced(reason, row)

    def test_pup_bare_prefix_prose_not_zone_fenced(self):
        decision, reason, row = self._gate0_eval(
            "Bash", {"command": "echo wolfepack-plugin family"}, role="pup"
        )
        self.assertNotZoneFenced(reason, row)

    def test_pup_symlink_into_zone_c_denied(self):
        link = self.repo / "zc_link"
        if not _make_symlink(self.zone_c, link):
            self.skipTest("symlink creation not permitted on this host")
        try:
            decision, reason, _ = self._gate0_eval(
                "Read", {"file_path": str(link / "state.db")}, role="pup"
            )
            self.assertZoneDenied(decision, reason)
        finally:
            link.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Item 1c — project fence hook (exit-2 layer)
# ---------------------------------------------------------------------------
class TestProjectFenceHookZoneFence(_ZoneFenceFixture):
    def test_pup_read_zone_c_exit2(self):
        rc, err = self._fence_eval(
            {"tool_name": "Read", "tool_input": {"file_path": str(self.zone_c / "state.db")},
             "cwd": str(self.repo)},
            role="pup",
        )
        self.assertEqual(rc, 2)
        self.assertIn("Blocked by project fence", err)
        self.assertIn("HARD DENY for role 'pup'", err)

    def test_pup_write_zone_d_exit2(self):
        rc, err = self._fence_eval(
            {"tool_name": "Write", "tool_input": {"file_path": str(self.zone_d / "plugin-vault.json")},
             "cwd": str(self.repo)},
            role="pup",
        )
        self.assertEqual(rc, 2)
        self.assertIn("Zone D", err)

    def test_pup_shell_pipe_exit2(self):
        rc, err = self._fence_eval(
            {"tool_name": "Bash", "tool_input": {"command": r"type //./pipe/wolfepack-plugin-x"},
             "cwd": str(self.repo)},
            role="pup",
        )
        self.assertEqual(rc, 2)
        self.assertIn("RPC", err)

    def test_pup_unbound_exit2(self):
        # No project binding at all: the zone fence fires before any policy.
        rc, err = self._fence_eval(
            {"tool_name": "Read", "tool_input": {"file_path": str(self.zone_c / "state.db")},
             "cwd": str(self.repo)},
            role="pup", pid="",
        )
        self.assertEqual(rc, 2)

    def test_pup_reviewer_worker_exit2(self):
        for role in ("reviewer", "worker"):
            with self.subTest(role=role):
                rc, err = self._fence_eval(
                    {"tool_name": "Read", "tool_input": {"file_path": str(self.zone_c / "state.db")},
                     "cwd": str(self.repo)},
                    role=role,
                )
                self.assertEqual(rc, 2)
                self.assertIn(f"HARD DENY for role '{role}'", err)

    def test_alpha_zone_c_not_zone_denied(self):
        rc, err = self._fence_eval(
            {"tool_name": "Read", "tool_input": {"file_path": str(self.zone_c / "state.db")},
             "cwd": str(self.repo)},
            role="alpha",
        )
        self.assertNotIn("HARD DENY for role", err)

    def test_pup_zone_b_not_zone_denied(self):
        rc, err = self._fence_eval(
            {"tool_name": "Read", "tool_input": {"file_path": str(self.zone_b / "plugin.py")},
             "cwd": str(self.repo)},
            role="pup",
        )
        self.assertNotIn("HARD DENY for role", err)

    def test_pup_repo_read_not_zone_denied(self):
        rc, err = self._fence_eval(
            {"tool_name": "Read", "tool_input": {"file_path": str(self.repo / "app.py")},
             "cwd": str(self.repo)},
            role="pup",
        )
        self.assertNotIn("HARD DENY for role", err)

    def test_pup_symlink_escape_exit2(self):
        link = self.repo / "vault_link.json"
        if not _make_symlink(self.zone_d / "plugin-vault.json", link):
            self.skipTest("symlink creation not permitted on this host")
        try:
            rc, err = self._fence_eval(
                {"tool_name": "Read", "tool_input": {"file_path": str(link)},
                 "cwd": str(self.repo)},
                role="pup",
            )
            self.assertEqual(rc, 2)
        finally:
            link.unlink(missing_ok=True)

    def test_pup_missing_helper_fails_closed_exit2(self):
        # MF-4 (review Topaz): an unloadable zone_fence helper fails CLOSED for
        # Pup roles (same posture as pretooluse-gate0.py / permissions.py),
        # never falls through to the project-policy flow.
        with mock.patch.object(_FENCE, "_zone_fence", None):
            rc, err = self._fence_eval(
                {"tool_name": "Read", "tool_input": {"file_path": str(self.repo / "app.py")},
                 "cwd": str(self.repo)},
                role="pup",
            )
        self.assertEqual(rc, 2)
        self.assertIn("Blocked by project fence", err)
        self.assertIn("fails closed", err)

    def test_alpha_not_failed_closed_when_helper_missing(self):
        # MF-4 control: non-Pup roles keep the ordinary project-policy flow
        # (no project bound -> exit 0, no zone denial).
        with mock.patch.object(_FENCE, "_zone_fence", None):
            rc, err = self._fence_eval(
                {"tool_name": "Read", "tool_input": {"file_path": str(self.repo / "app.py")},
                 "cwd": str(self.repo)},
                role="alpha", pid="",
            )
        self.assertNotIn("fails closed", err)
        self.assertNotEqual(rc, 2)


# ---------------------------------------------------------------------------
# Item 1d — permissions layer (direct callers)
# ---------------------------------------------------------------------------
class TestPermissionsZoneFence(_ZoneFenceFixture):
    def _eval(self, tool, tool_input, *, role, cwd=None, project=None):
        with mock.patch.dict(os.environ, {"WOLFEPACK_HOME": str(self.home)}):
            return _permissions.evaluate_project_permission(
                project, tool, tool_input,
                cwd=str(cwd if cwd is not None else self.repo),
                projects_dir=str(self.projects_dir),
                caller_role=role,
            )

    def test_pup_zone_c_tier3_human_only(self):
        res = self._eval("Read", {"file_path": str(self.zone_c / "state.db")}, role="pup")
        self.assertEqual(res["tier"], 3)
        self.assertEqual(res["decision"], "human_only")
        self.assertIn("HARD DENY", res["reason"])
        self.assertTrue(any("HARD DENY" in r for r in res["tier3_reasons"]))

    def test_pup_zone_d_shell_tier3(self):
        res = self._eval(
            "Bash", {"command": f"powershell Get-Content {self.zone_d}\\plugin-vault.json"}, role="pup"
        )
        self.assertEqual(res["tier"], 3)
        self.assertIn("HARD DENY", res["reason"])

    def test_pup_zone_b_not_zone_denied(self):
        res = self._eval("Read", {"file_path": str(self.zone_b / "plugin.py")}, role="pup")
        self.assertNotIn("HARD DENY for role", res["reason"])

    def test_alpha_zone_c_not_zone_denied(self):
        res = self._eval("Read", {"file_path": str(self.zone_c / "state.db")}, role="alpha")
        self.assertNotIn("HARD DENY for role", res["reason"])

    def test_no_role_not_zone_denied(self):
        res = self._eval("Read", {"file_path": str(self.zone_c / "state.db")}, role=None)
        self.assertNotIn("HARD DENY for role", res["reason"])

    def test_pup_bound_project_zone_c_tier3(self):
        record = {
            "id": "wp3qi5-proj",
            "root_cwd": str(self.repo),
            "isolation_mode": "write_fenced",
            "extra_dirs": [],
            "permission_delegation": {"presets": ["shell-inspect"], "gate0_mode": "autonomous_in_fence"},
        }
        res = self._eval("Read", {"file_path": str(self.zone_c / "state.db")},
                         role="pup", project=record)
        self.assertEqual(res["tier"], 3)
        self.assertIn("HARD DENY", res["reason"])


# ---------------------------------------------------------------------------
# Item 2 — export scrubber: happy path, layout, dry-run, validation
# ---------------------------------------------------------------------------
class TestPluginExportPass(_ZoneFenceFixture):
    def _export(self, **kwargs):
        kwargs.setdefault("plugins_dir", str(self.home / "plugins"))
        kwargs.setdefault("output_dir", str(self.out_dir))
        kwargs.setdefault("env", {"WOLFEPACK_HOME": str(self.home)})
        return _export.export_plugin(PLUGIN_ID, **kwargs)

    def test_pass_writes_bundle_zip_and_reports(self):
        report = self._export()
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["schema"], _export.REPORT_SCHEMA)
        bundle = self.out_dir / PLUGIN_ID
        for rel in ("plugin.json", "README.md", "plugin.py", "config.json", "ui/panel.js"):
            self.assertTrue((bundle / rel).is_file(), f"missing {rel} in bundle")
        archive = self.out_dir / f"{PLUGIN_ID}.zip"
        self.assertTrue(archive.is_file())
        with zipfile.ZipFile(str(archive)) as zf:
            names = set(zf.namelist())
        self.assertIn(f"{PLUGIN_ID}/plugin.py", names)
        self.assertIn(f"{PLUGIN_ID}/ui/panel.js", names)
        self.assertTrue((self.out_dir / "export-report.json").is_file())
        self.assertTrue((self.out_dir / "export-report.md").is_file())

    def test_report_files_list_and_versions(self):
        report = self._export()
        paths = {f["path"] for f in report["files"]}
        self.assertIn("plugin.py", paths)
        self.assertIn("ui/panel.js", paths)
        self.assertEqual(report["plugin_version"], "1.0.0")
        self.assertFalse(report["dry_run"])
        self.assertTrue(report["output"]["written"])

    def test_report_carries_no_absolute_host_paths(self):
        report = self._export()
        blob = json.dumps(report)
        self.assertNotIn(str(self.tmp), blob)
        self.assertNotIn(str(self.home), blob)
        self.assertNotIn(str(self.out_dir), blob)

    def test_dry_run_writes_nothing(self):
        report = self._export(dry_run=True)
        self.assertEqual(report["verdict"], "PASS")
        self.assertTrue(report["dry_run"])
        self.assertFalse(self.out_dir.exists())

    def test_blocked_dry_run_writes_nothing(self):
        (self.zone_b / "leak.py").write_text('KEY = "sk-ant-api03-' + "A1b2C3d4E5f6G7h8I9j0" + '"\n', encoding="utf-8")
        try:
            report = self._export(dry_run=True)
            self.assertEqual(report["verdict"], "BLOCKED")
            self.assertFalse(self.out_dir.exists())
        finally:
            (self.zone_b / "leak.py").unlink(missing_ok=True)

    def test_invalid_plugin_ids_rejected(self):
        for bad in ("", "   ", "../evil", "core.demo/x", "Community.Big.Demo", "core..demo",
                    "core.%2e", "a" * 201, "~/.wolfepack"):
            with self.subTest(bad=bad):
                with self.assertRaises(_export.ExportError):
                    _export.export_plugin(bad, plugins_dir=str(self.home / "plugins"),
                                          output_dir=str(self.out_dir),
                                          env={"WOLFEPACK_HOME": str(self.home)})

    def test_missing_plugin_dir_rejected(self):
        with self.assertRaises(_export.ExportError):
            _export.export_plugin("community.nope.missing", plugins_dir=str(self.home / "plugins"),
                                  output_dir=str(self.out_dir),
                                  env={"WOLFEPACK_HOME": str(self.home)})

    def test_explicit_plugins_dir_used(self):
        alt_root = self.tmp / "alt-plugins"
        alt_plugin = alt_root / "community.alt.demo"
        alt_plugin.mkdir(parents=True)
        (alt_plugin / "plugin.json").write_text('{"version": "2.1.0"}\n', encoding="utf-8")
        (alt_plugin / "app.py").write_text("print('alt')\n", encoding="utf-8")
        report = _export.export_plugin("community.alt.demo", plugins_dir=str(alt_root),
                                       output_dir=str(self.out_dir),
                                       env={"WOLFEPACK_HOME": str(self.home)})
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["plugin_version"], "2.1.0")
        self.assertTrue((self.out_dir / "community.alt.demo" / "app.py").is_file())

    def test_default_plugins_root_is_zone_b(self):
        # No plugins_dir: resolution falls back to <WOLFEPACK_HOME>/plugins.
        report = _export.export_plugin(PLUGIN_ID, output_dir=str(self.out_dir),
                                       env={"WOLFEPACK_HOME": str(self.home)})
        self.assertEqual(report["verdict"], "PASS")
        self.assertTrue((self.out_dir / PLUGIN_ID / "plugin.py").is_file())


# ---------------------------------------------------------------------------
# Item 2 — Gate 1: PII / host path / LAN IP / email redaction
# ---------------------------------------------------------------------------
class TestPluginExportGate1(_ZoneFenceFixture):
    def _export(self, **kwargs):
        kwargs.setdefault("plugins_dir", str(self.home / "plugins"))
        kwargs.setdefault("output_dir", str(self.out_dir))
        kwargs.setdefault("env", {"WOLFEPACK_HOME": str(self.home)})
        return _export.export_plugin(PLUGIN_ID, **kwargs)

    def test_bundle_scrubbed_of_pii(self):
        report = self._export()
        self.assertEqual(report["verdict"], "PASS")
        readme = (self.out_dir / PLUGIN_ID / "README.md").read_text(encoding="utf-8")
        for needle in PII_USERNAMES + (PII_EMAIL,) + PII_LAN_IPS + (PII_LOCAL_HOST,):
            self.assertNotIn(needle, readme)
        for placeholder in ("[REDACTED_HOME]", "[REDACTED_EMAIL]", "[REDACTED_LAN_IP]",
                            "[REDACTED_HOSTNAME]"):
            self.assertIn(placeholder, readme)
        # Public IP survives (not RFC1918).
        self.assertIn("8.8.8.8", readme)

    def test_scrub_report_structure(self):
        report = self._export()
        matches = report["gates"]["gate1_pii_redaction"]["matches"]
        self.assertTrue(matches)
        kinds = {m["kind"] for m in matches}
        self.assertEqual(kinds, {"home_path", "email", "lan_ip", "hostname"})
        for m in matches:
            self.assertEqual(m["file"], "README.md")
            self.assertGreaterEqual(m["line"], 1)
            self.assertGreaterEqual(m["column"], 1)
            self.assertIn("original_masked", m)
            self.assertIn("replacement", m)

    def test_scrub_report_masks_values(self):
        report = self._export()
        blob = json.dumps(report)
        for needle in PII_USERNAMES + (PII_EMAIL, PII_LOCAL_HOST) + PII_LAN_IPS:
            self.assertNotIn(needle, blob)

    def test_line_numbers_point_at_pii_lines(self):
        report = self._export()
        lines = CLEAN_README.splitlines()
        matches = report["gates"]["gate1_pii_redaction"]["matches"]
        email_line = lines.index("Portable wolfeden plugin. Dev contact: dev@example.com") + 1
        pii_line = lines.index(
            "Build host: buildbox.local — deploy target 192.168.1.50 (LAN) or 10.0.0.7."
        ) + 1
        self.assertEqual({m["line"] for m in matches if m["kind"] == "email"}, {email_line})
        self.assertEqual({m["line"] for m in matches if m["kind"] == "lan_ip"}, {pii_line})
        self.assertEqual({m["line"] for m in matches if m["kind"] == "hostname"}, {pii_line})
        # Windows home on line 5, POSIX home on line 6.
        self.assertEqual({m["line"] for m in matches if m["kind"] == "home_path"}, {5, 6})

    def test_lan_ip_boundaries(self):
        (self.zone_b / "net.md").write_text(
            "keep: 8.8.8.8 and 172.32.0.1 and 11.0.0.1\n"
            "scrub: 10.1.2.3, 172.16.0.1, 172.31.255.255, 192.168.0.1\n"
            "cidr: 192.168.10.0/24 stays structured as [REDACTED_LAN_IP]/24\n",
            encoding="utf-8",
        )
        try:
            report = self._export()
            net = (self.out_dir / PLUGIN_ID / "net.md").read_text(encoding="utf-8")
            self.assertIn("8.8.8.8", net)
            self.assertIn("172.32.0.1", net)
            self.assertIn("11.0.0.1", net)
            for ip in ("10.1.2.3", "172.16.0.1", "172.31.255.255", "192.168.0.1"):
                self.assertNotIn(ip, net)
            self.assertIn("[REDACTED_LAN_IP]/24", net)
        finally:
            (self.zone_b / "net.md").unlink(missing_ok=True)

    def test_machine_hostname_scrubbed(self):
        (self.zone_b / "ops.md").write_text(
            "Built on testbuildmachine by ci\nShort name ab1 must survive\n", encoding="utf-8"
        )
        try:
            env = {"WOLFEPACK_HOME": str(self.home), "COMPUTERNAME": "testbuildmachine"}
            report = _export.export_plugin(
                PLUGIN_ID, plugins_dir=str(self.home / "plugins"),
                output_dir=str(self.out_dir), env=env,
            )
            ops = (self.out_dir / PLUGIN_ID / "ops.md").read_text(encoding="utf-8")
            self.assertNotIn("testbuildmachine", ops)
            self.assertIn("[REDACTED_HOSTNAME]", ops)
            self.assertIn("ab1", ops)  # <4 chars is never scrubbed
            kinds = {m["kind"] for m in report["gates"]["gate1_pii_redaction"]["matches"]}
            self.assertIn("machine_hostname", kinds)
        finally:
            (self.zone_b / "ops.md").unlink(missing_ok=True)

    def test_posix_home_scrubbed_prefix_only(self):
        (self.zone_b / "paths.md").write_text(
            "scratch at /home/testuser456/work/app.py end\n", encoding="utf-8"
        )
        try:
            self._export()
            paths = (self.out_dir / PLUGIN_ID / "paths.md").read_text(encoding="utf-8")
            self.assertNotIn("testuser456", paths)
            self.assertIn("[REDACTED_HOME]", paths)
            # Trailing path stays visible (Gate 3 depends on it).
            self.assertIn("/work/app.py", paths)
        finally:
            (self.zone_b / "paths.md").unlink(missing_ok=True)

    def test_zone_c_reference_under_home_is_not_scrubbed_away(self):
        # Gate 1 replaces ONLY the home prefix; the .wolfepack\local tail stays
        # visible so Gate 3 still fails closed instead of silently scrubbing.
        (self.zone_b / "bad.md").write_text(
            r"state under C:\Users\testuser123\.wolfepack\local\plugins" "\n", encoding="utf-8"
        )
        try:
            report = self._export()
            self.assertEqual(report["verdict"], "BLOCKED")
            kinds = {v["kind"] for v in report["gates"]["gate3_zone_audit"]["violations"]}
            self.assertIn("zone_c_reference", kinds)
        finally:
            (self.zone_b / "bad.md").unlink(missing_ok=True)

    def test_binary_file_copied_verbatim(self):
        payload = bytes(range(256)) * 4  # invalid UTF-8 -> binary view
        (self.zone_b / "blob.bin").write_bytes(payload)
        try:
            report = self._export()
            blob = (self.out_dir / PLUGIN_ID / "blob.bin").read_bytes()
            self.assertEqual(blob, payload)
            entry = next(f for f in report["files"] if f["path"] == "blob.bin")
            self.assertTrue(entry["binary"])
        finally:
            (self.zone_b / "blob.bin").unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Item 2 — Gate 2: raw secret & high-entropy blocker (fail closed)
# ---------------------------------------------------------------------------
class TestPluginExportGate2(_ZoneFenceFixture):
    def _export(self, **kwargs):
        kwargs.setdefault("plugins_dir", str(self.home / "plugins"))
        kwargs.setdefault("output_dir", str(self.out_dir))
        kwargs.setdefault("env", {"WOLFEPACK_HOME": str(self.home)})
        return _export.export_plugin(PLUGIN_ID, **kwargs)

    def _write_and_export(self, rel: str, content: str):
        target = self.zone_b / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        try:
            return self._export()
        finally:
            target.unlink(missing_ok=True)

    def test_secret_token_families_block(self):
        cases = (
            ("anthropic_api_key", 'KEY = "sk-ant-api03-ABCDEFGHIJKLMNOPQRST"\n'),
            ("openrouter_api_key", 'KEY = "sk-or-v1-abcdefghijklmnopqrst"\n'),
            ("secret_key_literal", 'KEY = "sk-' + "x" * 24 + '"\n'),
            ("github_classic_pat", 'T = "ghp_' + "a" * 36 + '"\n'),
            ("github_fine_grained_pat", 'T = "github_pat_' + "B" * 30 + '"\n'),
            ("google_api_key", 'K = "AIza' + "C" * 35 + '"\n'),
            ("aws_access_key_id", 'K = "AKIA' + "D" * 16 + '"\n'),
            ("slack_token", 'T = "xoxb-' + "E" * 12 + '"\n'),
            ("bearer_token", 'AUTH = "Bearer abcdef12345678"\n'),
            ("pem_private_key_header", "-----BEGIN RSA PRIVATE KEY-----\n"),
        )
        for expected_kind, content in cases:
            with self.subTest(kind=expected_kind):
                report = self._write_and_export("leak.py", content)
                self.assertEqual(report["verdict"], "BLOCKED")
                kinds = {v["kind"] for v in report["gates"]["gate2_secret_blocker"]["violations"]}
                self.assertIn(expected_kind, kinds)

    def test_blocked_bundle_not_written_but_report_written(self):
        report = self._write_and_export("leak.py", 'KEY = "ghp_' + "a" * 36 + '"\n')
        self.assertEqual(report["verdict"], "BLOCKED")
        self.assertFalse((self.out_dir / PLUGIN_ID).exists())
        self.assertFalse((self.out_dir / f"{PLUGIN_ID}.zip").exists())
        self.assertTrue((self.out_dir / "export-report.json").is_file())
        self.assertTrue((self.out_dir / "export-report.md").is_file())

    def test_secret_value_never_recorded_in_report(self):
        secret = "sk-ant-api03-SuperSecretValue123456"
        report = self._write_and_export("leak.py", f'KEY = "{secret}"\n')
        blob = json.dumps(report)
        md = (self.out_dir / "export-report.md").read_text(encoding="utf-8")
        self.assertNotIn(secret, blob)
        self.assertNotIn("SuperSecretValue", blob)
        self.assertNotIn(secret, md)

    def test_secret_ref_placeholder_permitted(self):
        report = self._write_and_export("config2.json", json.dumps({
            "api": {"$secret": "MY_KEY"},
            "other": {"$secret": "SECONDARY"},
            "plain": "visible",
        }, indent=2))
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["gates"]["gate2_secret_blocker"]["status"], "pass")

    def test_env_file_secret_ref_permitted(self):
        report = self._write_and_export(".env", 'API_TOKEN={"$secret": "MY_KEY"}\nMODE=prod\n')
        self.assertEqual(report["verdict"], "PASS")

    def test_high_entropy_config_value_blocks(self):
        opaque = "Zq7Xw2Kd9Rt4Yp6Mn8Bc3Jv5Ls0Hg"  # 32 distinct chars -> entropy 5.0
        report = self._write_and_export("config3.json", json.dumps({"opaque": opaque}))
        self.assertEqual(report["verdict"], "BLOCKED")
        viols = report["gates"]["gate2_secret_blocker"]["violations"]
        self.assertTrue(any(v["kind"] == "high_entropy_value" for v in viols))
        self.assertNotIn(opaque, json.dumps(report))

    def test_env_and_yaml_high_entropy_block(self):
        opaque = "Zq7Xw2Kd9Rt4Yp6Mn8Bc3Jv5Ls0Hg"
        report = self._write_and_export("vars.env", f"TOKEN={opaque}\nMODE=prod\n")
        self.assertEqual(report["verdict"], "BLOCKED")
        self.assertTrue(any(v["kind"] == "high_entropy_value" for v in
                            report["gates"]["gate2_secret_blocker"]["violations"]))

    def test_hex_sha_and_urls_do_not_block(self):
        report = self._write_and_export("config4.json", json.dumps({
            "checksum": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            "uuid": "550e8400-e29b-41d4-a716-446655440000",
            "homepage": "https://example.com/some/really/long/path/here",
            "description": "a perfectly ordinary sentence about the plugin with words",
        }, indent=2))
        self.assertEqual(report["verdict"], "PASS")

    def test_prose_never_entropy_blocked(self):
        report = self._write_and_export("NOTES.md", "The deployment instructions mention the "
                                                    "high-entropy-looking phrase but contain spaces.\n")
        self.assertEqual(report["verdict"], "PASS")

    def test_code_and_config_literals_high_entropy_block(self):
        # SF-2 (review Topaz): .py/.toml/.ini/.cfg literals are entropy-scanned
        # like structured configs.
        opaque = "Zq7Xw2Kd9Rt4Yp6Mn8Bc3Jv5Ls0Hg"  # 32 distinct chars -> entropy 5.0
        cases = (
            ("helper.py", f'API_TOKEN = "{opaque}"\n'),
            ("pyproject.toml", f'secret_key = "{opaque}"\n'),
            ("app.ini", f'api_secret = "{opaque}"\n'),
            ("setup.cfg", f'signing_key = "{opaque}"\n'),
        )
        for rel, content in cases:
            with self.subTest(rel=rel):
                report = self._write_and_export(rel, content)
                self.assertEqual(report["verdict"], "BLOCKED")
                self.assertTrue(
                    any(v["kind"] == "high_entropy_value"
                        for v in report["gates"]["gate2_secret_blocker"]["violations"]),
                    f"{rel} not entropy-flagged",
                )

    def test_code_identifiers_and_secret_refs_stay_clean(self):
        # SF-2 control: normal identifiers, hex digests, URLs and symbolic
        # {"$secret"} refs in code/config files are NOT false-positived.
        report = self._write_and_export(
            "helper.py",
            '"""Clean helper."""\n'
            "import os\n"
            'ROUTES = ["/api/plugins/x/status"]\n'
            'token_ref = {"$secret": "MY_KEY"}\n'
            'checksum = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"\n'
            'homepage = "https://example.com/some/really/long/path/here"\n'
            "\n"
            "def handle(req):\n"
            "    return compute_hash(req)\n",
        )
        self.assertEqual(report["verdict"], "PASS")
        report = self._write_and_export(
            "pyproject.toml",
            '[tool.wolfepack]\n'
            'name = "birch-demo"\n'
            'version = "1.0.0"\n',
        )
        self.assertEqual(report["verdict"], "PASS")


# ---------------------------------------------------------------------------
# Item 2 — Gate 3: Zone C/D reference ban (fail closed)
# ---------------------------------------------------------------------------
class TestPluginExportGate3(_ZoneFenceFixture):
    def _export(self, **kwargs):
        kwargs.setdefault("plugins_dir", str(self.home / "plugins"))
        kwargs.setdefault("output_dir", str(self.out_dir))
        kwargs.setdefault("env", {"WOLFEPACK_HOME": str(self.home)})
        return _export.export_plugin(PLUGIN_ID, **kwargs)

    def _write_and_export(self, rel: str, content: str):
        target = self.zone_b / rel
        target.write_text(content, encoding="utf-8")
        try:
            return self._export()
        finally:
            target.unlink(missing_ok=True)

    def test_zone_c_reference_blocks(self):
        report = self._write_and_export("z3.py", 'LOCAL = "~/.wolfepack/local/plugins/x"\n')
        self.assertEqual(report["verdict"], "BLOCKED")
        kinds = {v["kind"] for v in report["gates"]["gate3_zone_audit"]["violations"]}
        self.assertIn("zone_c_reference", kinds)
        self.assertFalse((self.out_dir / PLUGIN_ID).exists())

    def test_zone_d_reference_blocks(self):
        report = self._write_and_export("z3.py", 'V = os.path.expanduser("~/.wolfepack/vault/k.json")\n')
        self.assertEqual(report["verdict"], "BLOCKED")
        kinds = {v["kind"] for v in report["gates"]["gate3_zone_audit"]["violations"]}
        self.assertIn("zone_d_reference", kinds)

    def test_vault_basename_blocks(self):
        report = self._write_and_export("z3.py", 'P = "some/where/plugin-secrets.txt"\n')
        self.assertEqual(report["verdict"], "BLOCKED")

    def test_rpc_pipe_references_block(self):
        forms = (
            r"PIPE = r'\\.\pipe\wolfepack-plugin-demo'",
            r"PIPE = '//./pipe/wolfepack-plugin-demo'",
            'SOCK = "/tmp/wolfepack-plugin-demo.sock"',
        )
        for content in forms:
            with self.subTest(content=content):
                report = self._write_and_export("z3.py", content + "\n")
                self.assertEqual(report["verdict"], "BLOCKED")
                kinds = {v["kind"] for v in report["gates"]["gate3_zone_audit"]["violations"]}
                self.assertIn("rpc_pipe_reference", kinds)

    def test_windows_drive_path_blocks(self):
        report = self._write_and_export("z3.py", 'open(r"C:\\work\\other\\thing.txt")\n')
        self.assertEqual(report["verdict"], "BLOCKED")
        kinds = {v["kind"] for v in report["gates"]["gate3_zone_audit"]["violations"]}
        self.assertIn("absolute_machine_path", kinds)

    def test_unc_path_blocks(self):
        report = self._write_and_export("z3.py", 'open(r"\\\\fileserver\\share\\x.txt")\n')
        self.assertEqual(report["verdict"], "BLOCKED")
        kinds = {v["kind"] for v in report["gates"]["gate3_zone_audit"]["violations"]}
        self.assertIn("absolute_machine_path", kinds)

    def test_posix_machine_path_blocks_but_system_prefixes_pass(self):
        report = self._write_and_export("z3.py", 'open("/srv/data/thing.txt")\n')
        self.assertEqual(report["verdict"], "BLOCKED")
        report = self._write_and_export("z3.py", 'open("/var/run/wolfe.pid")\n')
        self.assertEqual(report["verdict"], "PASS")

    def test_url_routes_and_shebangs_pass(self):
        report = self._write_and_export(
            "z3.py",
            '#!/usr/bin/env python3\n'
            'ROUTES = ["/api/plugins/community.birch.demo/status", "/assets/logo.png"]\n'
            'VIEW = "/static/index.html"\n',
        )
        self.assertEqual(report["verdict"], "PASS")

    def test_scrubbed_home_tail_still_audited(self):
        # C:\Users\testuser123\work\x -> gate 1 leaves [REDACTED_HOME]\work\x;
        # the drive letter is gone, but a non-Users absolute path is still caught.
        report = self._write_and_export("z3.py", 'open("/Users/testuser456/work/x.txt")\n')
        self.assertEqual(report["verdict"], "PASS")  # scrubbed to placeholder, no residual abs path
        report = self._write_and_export("z3.py", 'open("/mnt/backup/x.txt")\n')
        self.assertEqual(report["verdict"], "BLOCKED")

    def test_zone_shaped_tokens_beat_posix_allowlist(self):
        # MF-5 (review Topaz): the allow-list never shields a zone-shaped token
        # — /var/lib/wolfepack/local/... and /tmp/wolfepack-plugin-*.sock never
        # pass Gate 3b, even under allow-listed prefixes.
        report = self._write_and_export(
            "z3.py",
            'LOG = "/var/lib/wolfepack/local/state.db"\n'
            'SOCK = "/tmp/wolfepack-plugin-x.sock"\n'
            'UI = "/tmp/wolfepack-plugin-ui"\n',
        )
        self.assertEqual(report["verdict"], "BLOCKED")
        viols = report["gates"]["gate3_zone_audit"]["violations"]
        details = " ".join(v["detail"] for v in viols)
        # 3b-specific entry: proves the zone-shape check ran BEFORE the skips.
        self.assertIn("allow-list never shields", details)
        kinds = {v["kind"] for v in viols}
        self.assertIn("zone_c_reference", kinds)
        self.assertIn("rpc_pipe_reference", kinds)

    def test_posix_allowlist_still_passes_clean_system_paths(self):
        # MF-5 control: ordinary system paths under allow-listed prefixes pass.
        report = self._write_and_export(
            "z3.py",
            'LOG = "/var/log/wolfeden/server.log"\n'
            'OUT = "/tmp/build/output.txt"\n',
        )
        self.assertEqual(report["verdict"], "PASS")


# ---------------------------------------------------------------------------
# Item 2 — bundle integrity: symlink / junction escape
# ---------------------------------------------------------------------------
class TestPluginExportIntegrity(_ZoneFenceFixture):
    def _export(self, **kwargs):
        kwargs.setdefault("plugins_dir", str(self.home / "plugins"))
        kwargs.setdefault("output_dir", str(self.out_dir))
        kwargs.setdefault("env", {"WOLFEPACK_HOME": str(self.home)})
        return _export.export_plugin(PLUGIN_ID, **kwargs)

    def test_symlinked_file_escape_blocks(self):
        outside = self.tmp / "outside-secret.py"
        outside.write_text("STOLEN = True\n", encoding="utf-8")
        link = self.zone_b / "evil.py"
        if not _make_symlink(outside, link):
            self.skipTest("symlink creation not permitted on this host")
        try:
            report = self._export()
            self.assertEqual(report["verdict"], "BLOCKED")
            kinds = {v["kind"] for v in report["bundle_integrity"]["violations"]}
            self.assertIn("symlink_escape", kinds)
            self.assertFalse((self.out_dir / PLUGIN_ID).exists())
        finally:
            link.unlink(missing_ok=True)

    def test_symlinked_dir_escape_blocks(self):
        outside_dir = self.tmp / "outside-dir"
        outside_dir.mkdir()
        (outside_dir / "leak.txt").write_text("leak\n", encoding="utf-8")
        link = self.zone_b / "linkdir"
        if not _make_symlink(outside_dir, link):
            self.skipTest("symlink creation not permitted on this host")
        try:
            report = self._export()
            self.assertEqual(report["verdict"], "BLOCKED")
            self.assertTrue(any(v["kind"] == "symlink_escape" for v in report["bundle_integrity"]["violations"]))
        finally:
            link.unlink(missing_ok=True)

    def test_junction_escape_blocks(self):
        # Windows junctions are NOT symlinks (islink False) and os.walk
        # descends into them; the per-directory realpath containment check
        # must catch the escape and prune it.
        if sys.platform != "win32":
            self.skipTest("junctions are Windows-only")
        outside_dir = self.tmp / "outside-junction"
        outside_dir.mkdir()
        (outside_dir / "leak.txt").write_text("leak\n", encoding="utf-8")
        link = self.zone_b / "jlink"
        if not _make_junction(outside_dir, link):
            self.skipTest("mklink /J not permitted on this host")
        try:
            report = self._export()
            self.assertEqual(report["verdict"], "BLOCKED")
            viols = report["bundle_integrity"]["violations"]
            self.assertTrue(any(v["kind"] == "symlink_escape" for v in viols))
            paths = {f["path"] for f in report["files"]}
            self.assertNotIn("jlink/leak.txt", paths)
        finally:
            try:
                link.rmdir()  # removes the junction itself, not the target
            except OSError:
                pass

    def test_internal_symlink_not_an_escape(self):
        if sys.platform == "win32":
            self.skipTest("symlink creation typically needs admin on Windows")
        inside_dir = self.zone_b / "ui"
        (inside_dir / "real.js").write_text("// real\n", encoding="utf-8")
        link = self.zone_b / "alias.js"
        if not _make_symlink(inside_dir / "real.js", link):
            self.skipTest("symlink creation not permitted on this host")
        try:
            report = self._export()
            self.assertEqual(report["verdict"], "PASS")
            paths = {f["path"] for f in report["files"]}
            self.assertIn("alias.js", paths)
        finally:
            link.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Item 2 — CLI entrypoint
# ---------------------------------------------------------------------------
class TestPluginExportCLI(_ZoneFenceFixture):
    def setUp(self):
        super().setUp()
        self._env_patch = mock.patch.dict(os.environ, {"WOLFEPACK_HOME": str(self.home)})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = _export.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_cli_pass_exit0(self):
        rc, out, _ = self._run([PLUGIN_ID, "--output", str(self.out_dir)])
        self.assertEqual(rc, 0)
        self.assertIn("PASS", out)
        self.assertTrue((self.out_dir / "export-report.json").is_file())

    def test_cli_blocked_exit1(self):
        (self.zone_b / "leak.py").write_text('KEY = "ghp_' + "a" * 36 + '"\n', encoding="utf-8")
        try:
            rc, out, err = self._run([PLUGIN_ID, "--output", str(self.out_dir)])
            self.assertEqual(rc, 1)
            self.assertIn("BLOCKED", out)
            self.assertIn("leak.py", err)
            self.assertFalse((self.out_dir / PLUGIN_ID).exists())
        finally:
            (self.zone_b / "leak.py").unlink(missing_ok=True)

    def test_cli_invalid_id_exit2(self):
        rc, _, err = self._run(["../evil"])
        self.assertEqual(rc, 2)
        self.assertIn("plugin export error", err)

    def test_cli_missing_plugin_exit2(self):
        rc, _, err = self._run(["community.nope.missing", "--output", str(self.out_dir)])
        self.assertEqual(rc, 2)

    def test_cli_dry_run_exit0_writes_nothing(self):
        rc, out, _ = self._run([PLUGIN_ID, "--output", str(self.out_dir), "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("Dry run", out)
        self.assertFalse(self.out_dir.exists())


# ---------------------------------------------------------------------------
# Item 3 — wp-3qi.2 reviewer hardening: route percent-traversal + RMW lock
# ---------------------------------------------------------------------------
class TestContractsRouteHardening(unittest.TestCase):
    def _err(self, route: str, plugin_id: str = "core.demo", reserved=()):
        return _contracts._validate_route(route, plugin_id, list(reserved))

    def test_valid_route_passes(self):
        self.assertIsNone(self._err("/api/plugins/core.demo/status"))
        self.assertIsNone(self._err("/api/plugins/core.demo/a/b/c"))

    def test_percent_traversal_rejected(self):
        bad = (
            "/api/plugins/core.demo/%2e%2e/admin",
            "/api/plugins/core.demo/%2E%2E/admin",
            "/api/plugins/core.demo/a%2fb",
            "/api/plugins/core.demo/%252e%252e",
            "/api/plugins/core.demo/%5cwindows",
            "/api/plugins/core.demo/x%00y",
            "/api/plugins/core.demo/%2e",
        )
        for route in bad:
            with self.subTest(route=route):
                err = self._err(route)
                self.assertIsNotNone(err)
                self.assertIn("percent-encoded", err)

    def test_literal_traversal_still_rejected(self):
        self.assertIsNotNone(self._err("/api/plugins/core.demo/../x"))
        # Literal ``..`` is caught by the pre-existing check even when mixed
        # with percent encoding (a..%2fb).
        self.assertIsNotNone(self._err("/api/plugins/core.demo/a..%2fb"))
        self.assertIsNotNone(self._err("/api/plugins/core.demo\\x"))
        self.assertIsNotNone(self._err("/api/plugins/core.demo/q?x"))
        self.assertIsNotNone(self._err("/api/plugins/core.demo/f#x"))

    def test_nul_byte_rejected(self):
        err = self._err("/api/plugins/core.demo/x\x00y")
        self.assertIsNotNone(err)
        self.assertIn("NUL", err)

    def test_benign_percent_encoding_still_allowed(self):
        # %20 (space) is NOT a traversal character: compatibility preserved.
        self.assertIsNone(self._err("/api/plugins/core.demo/a%20b"))

    def test_fence_and_reserved_prefix_checks_intact(self):
        self.assertIsNotNone(self._err("/api/other/x"))
        self.assertIsNotNone(self._err("/api/plugins/core.demo"))
        self.assertIsNotNone(self._err("/api/core/x", reserved=("/api/core",)))

    def test_empty_route_rejected(self):
        self.assertIsNotNone(self._err(""))
        self.assertIsNotNone(self._err("   "))


class TestSlotBindingsHardening(_ZoneFenceFixture):
    def setUp(self):
        super().setUp()
        self.store_path = self.tmp / "slot-bindings.json"
        self.store = _contracts.SlotBindingsStore(path=self.store_path)

    def test_bind_unbind_roundtrip(self):
        self.store.bind_slot("header.status", "core.demo", competing=["local.demo"])
        self.assertEqual(self.store.get_owner("header.status"), "core.demo")
        self.store.unbind_slot("header.status")
        self.assertIsNone(self.store.get_owner("header.status"))

    def test_resolve_exclusive_single_claimant_ready(self):
        res = self.store.resolve_exclusive_slot("header.status", ["core.demo"])
        self.assertEqual(res["status"], "resolved")
        self.assertEqual(res["verdict"], "READY")

    def test_resolve_exclusive_clash_quarantines(self):
        res = self.store.resolve_exclusive_slot("header.status", ["core.demo", "local.demo"])
        self.assertEqual(res["verdict"], "BLOCKED")
        data = json.loads(self.store_path.read_text(encoding="utf-8"))
        quarantined = {e["pluginId"] for e in data["quarantined"]["header.status"]}
        self.assertEqual(quarantined, {"core.demo", "local.demo"})

    def test_concurrent_bind_no_lost_updates(self):
        # wp-3qi.2: the RMW lock must prevent interleaved load/save from
        # dropping other threads' bindings (silent last-write-wins).
        threads, errors = [], []
        n_threads, n_slots = 4, 6
        barrier = threading.Barrier(n_threads)

        def worker(t: int):
            try:
                barrier.wait(timeout=10)
                for i in range(n_slots):
                    self.store.bind_slot(f"slot.{t}.{i}", "core.demo", competing=["local.demo"])
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        for t in range(n_threads):
            th = threading.Thread(target=worker, args=(t,))
            threads.append(th)
            th.start()
        for th in threads:
            th.join(timeout=30)
        self.assertEqual(errors, [])
        data = self.store.load()
        expected = {f"slot.{t}.{i}" for t in range(n_threads) for i in range(n_slots)}
        self.assertEqual(set(data["bindings"]), expected)

    def test_concurrent_resolve_consistent(self):
        # Two threads resolving the same exclusive slot: the lock serializes
        # the RMW, so the final state must be coherent (both quarantined).
        barrier = threading.Barrier(2)
        results = []

        def worker():
            barrier.wait(timeout=10)
            results.append(self.store.resolve_exclusive_slot(
                "header.status", ["core.demo", "local.demo"]))

        ths = [threading.Thread(target=worker) for _ in range(2)]
        for th in ths:
            th.start()
        for th in ths:
            th.join(timeout=30)
        self.assertEqual(len(results), 2)
        data = self.store.load()
        quarantined = {e["pluginId"] for e in data["quarantined"]["header.status"]}
        self.assertEqual(quarantined, {"core.demo", "local.demo"})


if __name__ == "__main__":
    unittest.main(verbosity=2)