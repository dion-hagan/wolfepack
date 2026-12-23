"""Hermetic tests for wp-4y0.46 (+ the brg_441cbfedb4 addendum).

Covers:

A. The shared concise session-init reminder module (``prompt_reminders``):
   one bounded wording (never a full rule dump), idempotent append, and the
   portable canonical indexer command rendered from the live checkout.
B. Every prompt builder carries the identical reminder exactly once: the
   Pulse auto-resume wake, the session-start / shift-rotation context, the
   Pack failover wake note (first-line byte parity kept) and the project
   failover takeover prompt — across provider model flavors (Claude,
   Antigravity, Codex).
C. Gate 0 cross-project portability: the canonical installed-repo
   ``source-index.py`` invocation reaches Tier 1 from a NON-WolfePack
   project fence (default autonomous_in_fence mode AND the strict_allowlist
   python-dev preset), while out-of-fence targets, protected secrets
   (``.env``), look-alike script paths, unlisted flags and chains all fail
   closed — no broad fence exception anywhere.
D. Skill provisioning: both updated SKILL.md files validate cleanly
   (frontmatter, LF, UTF-8, no BOM), render without leftover placeholders
   through ``sync-skills.py``, and the bundled ``source-index.py``
   provisioning copy lands in every synced target tree with a second
   check-only run reporting no drift.
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
HOOK_PATH = ROOT / "hooks" / "pretooluse-gate0.py"
GUARD_PATH = ROOT / "hooks" / "read_bloat_guard.py"
SYNC_PATH = ROOT / "scripts" / "sync-skills.py"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

# Deterministic inside agent shells (WolfeDen injects this env var).
os.environ.pop("WOLFEDEN_THREAD_ID", None)

import permissions as _permissions  # noqa: E402
import prompt_reminders as _prompt_reminders  # noqa: E402
import thread_rotation as _thread_rotation  # noqa: E402
import pack_failover as _pack_failover  # noqa: E402
import server as _server  # noqa: E402

_MARKER = _prompt_reminders.REMINDER_MARKER
# The canonical indexer path the evaluator allow-lists (this checkout's own
# scripts/source-index.py), rendered with forward slashes like real commands.
_CANON = _permissions._canonical_source_index_script().as_posix()


def _load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load module from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# A. The shared reminder module.
# ---------------------------------------------------------------------------


class SharedReminderModuleTests(unittest.TestCase):
    def test_reminder_is_concise_and_mentions_both_rules(self):
        text = _prompt_reminders.SESSION_INIT_REMINDER
        lines = text.splitlines()
        self.assertEqual(lines[0], _MARKER)
        # One bounded wording: marker + two concise bullets, never a rule dump.
        self.assertEqual(len(lines), 3, lines)
        for needle in ("source-index", "--section", "--filter", "400", "AGENTS.md",
                       "RULES.md", "MEMORY.md", "init", "rotation", "failover", "Pulse"):
            self.assertIn(needle, text, needle)

    def test_rendered_indexer_command_points_at_a_real_script(self):
        cmd = _prompt_reminders.source_index_command()
        self.assertTrue(cmd.startswith("python "), cmd)
        script = cmd.split()[1]
        self.assertTrue(script.endswith("scripts/source-index.py"), script)
        self.assertTrue(pathlib.Path(script).is_file(), script)
        self.assertIn(cmd, _prompt_reminders.SESSION_INIT_REMINDER)

    def test_with_reminder_is_idempotent_and_handles_empty(self):
        rem = _prompt_reminders.session_init_reminder()
        self.assertEqual(_prompt_reminders.with_session_init_reminder(None), rem)
        self.assertEqual(_prompt_reminders.with_session_init_reminder(""), rem)
        self.assertEqual(_prompt_reminders.with_session_init_reminder("   "), rem)
        once = _prompt_reminders.with_session_init_reminder("Base prompt.")
        self.assertEqual(once, "Base prompt.\n\n" + rem)
        # Already carrying the marker: unchanged (no second copy).
        self.assertEqual(_prompt_reminders.with_session_init_reminder(once), once)
        self.assertEqual(once.count(_MARKER), 1)


# ---------------------------------------------------------------------------
# B. Prompt builders across the fleet events and provider flavors.
# ---------------------------------------------------------------------------


class _EmptyDirMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.empty_cwd = self.tmp_path / "empty-cwd"
        self.empty_cwd.mkdir()
        self.mem_dir = self.tmp_path / "missing-memory"

    def tearDown(self):
        self._tmp.cleanup()


class SessionStartContextReminderTests(_EmptyDirMixin, unittest.TestCase):
    """Shift rotation / fresh init context: the reminder rides first."""

    def test_reminder_is_the_first_section_and_survives(self):
        out = _thread_rotation.build_session_start_context(
            cwd=str(self.empty_cwd), memory_dir=str(self.mem_dir)
        )
        self.assertTrue(out.startswith("[Session Context]\n"), out[:80])
        self.assertTrue(out.endswith("\n[/Session Context]"), out[-80:])
        body = out[len("[Session Context]\n"):-len("\n[/Session Context]")]
        self.assertEqual(body.splitlines()[0], _MARKER)
        self.assertEqual(body.count(_MARKER), 1)
        self.assertIn("source-index", body)

    def test_include_init_reminder_false_omits_it(self):
        out = _thread_rotation.build_session_start_context(
            cwd=str(self.empty_cwd), memory_dir=str(self.mem_dir),
            include_init_reminder=False,
        )
        self.assertEqual(out, "")
        self.assertNotIn(_MARKER, out)

    def test_disabled_stays_off(self):
        out = _thread_rotation.build_session_start_context(
            cwd=str(self.empty_cwd), memory_dir=str(self.mem_dir), enabled=False,
        )
        self.assertEqual(out, "")

    def test_inject_adds_once_and_respects_an_existing_reminder(self):
        out = _thread_rotation.inject_session_start_context(
            "Ship the reminder feature.", cwd=str(self.empty_cwd), memory_dir=str(self.mem_dir)
        )
        self.assertEqual(out.count(_MARKER), 1, out)
        self.assertTrue(out.endswith("Ship the reminder feature."), out[-80:])
        # Re-injection is a no-op.
        self.assertEqual(
            _thread_rotation.inject_session_start_context(out, cwd=str(self.empty_cwd)), out
        )
        # A prompt that already carries the reminder (the failover wake note
        # does) gets the context block WITHOUT a second reminder copy. The
        # offline failover boot injects alongside real context (a role
        # summary), so seed one here.
        (self.empty_cwd / "role.local.md").write_text("Beta lead.", encoding="utf-8")
        note = _pack_failover.format_failover_handoff_note(
            {"name": "Halo"}, {"to_pack_slug": "beta", "reason": "quota"}
        )
        framed = _thread_rotation.inject_session_start_context(
            note, cwd=str(self.empty_cwd), memory_dir=str(self.mem_dir)
        )
        self.assertEqual(framed.count(_MARKER), 1, framed)
        self.assertIn("[Session Context]", framed)
        self.assertIn("Beta lead.", framed)
        self.assertTrue(framed.endswith(note))


class PulseAutoResumeReminderTests(_EmptyDirMixin, unittest.TestCase):
    """Pulse auto-resume wake carries the shared reminder exactly once."""

    ENTRY = {
        "lead_thread_id": "harness:lead-1",
        "project_name": "Halo Project",
    }
    MANIFEST = {
        "pulse_window": "2026-12-22T00:00:00Z",
        "drift_commits": 2,
        "source": "pulse",
    }

    def _wake(self, entry, manifest):
        with mock.patch.object(_server, "_enqueue_parent_callback",
                               return_value={"drained": True}) as enq:
            ok = _server._wake_pulse_auto_resume_thread(entry, manifest)
        self.assertTrue(ok)
        return enq.call_args[0][1]["message"]

    def test_pulse_wake_carries_the_reminder_once(self):
        msg = self._wake(self.ENTRY, self.MANIFEST)
        self.assertIn("[Pulse Auto-Resume | window: 2026-12-22T00:00:00Z | drift: 2]", msg)
        self.assertIn("Project: Halo Project.", msg)
        self.assertEqual(msg.count(_MARKER), 1, msg)
        self.assertIn("source-index", msg)

    def test_pulse_wake_with_interrupted_self_keeps_one_reminder(self):
        entry = dict(self.ENTRY, interrupted_self=True)
        msg = self._wake(entry, self.MANIFEST)
        self.assertIn("Your turn was interrupted by the Pulse restart", msg)
        self.assertEqual(msg.count(_MARKER), 1, msg)


class FailoverReminderTests(unittest.TestCase):
    """Pack failover wake note + takeover prompt carry the reminder once."""

    PROJ = {"id": "halo-proj", "name": "Halo Project", "root_cwd": "",
            "lead_alpha_handle": "testalpha"}
    EVT = {"project_id": "halo-proj", "from_pack_id": "pack_neon",
           "to_pack_id": "pack_beta", "to_pack_slug": "beta",
           "reason": "quota 5h cap hit"}

    def test_wake_note_keeps_first_line_parity_and_adds_reminder(self):
        note = _pack_failover.format_failover_handoff_note(self.PROJ, self.EVT)
        base = ("[Pack Failover] Project Halo Project failed over to pack beta. "
                "Reason: quota 5h cap hit")
        self.assertTrue(note.startswith(base), note)
        self.assertEqual(note.count(_MARKER), 1, note)
        # The empty-threads variant is byte-identical to the default.
        self.assertEqual(
            _pack_failover.format_failover_handoff_note(self.PROJ, self.EVT, interrupted_threads=[]),
            note,
        )

    def test_wake_note_with_interrupted_threads_adds_reminder_last(self):
        note = _pack_failover.format_failover_handoff_note(
            self.PROJ, self.EVT,
            interrupted_threads=[{"id": "t1", "title": "Worker A", "status": "running"}],
        )
        self.assertTrue(note.startswith("[Pack Failover] Project Halo Project"))
        self.assertIn("- t1 (running / Worker A)", note)
        self.assertEqual(note.count(_MARKER), 1, note)
        self.assertIn(_MARKER, note.splitlines()[-3])

    def test_takeover_prompt_carries_the_reminder_for_every_provider(self):
        with tempfile.TemporaryDirectory() as td:
            cwd = pathlib.Path(td)
            proj = dict(self.PROJ, root_cwd=str(cwd))
            for family, model in (
                ("claude", "claude-sonnet-5"),
                ("antigravity", "antigravity-gemini-3-pro"),
                ("codex", "codex-gpt-5"),
            ):
                with self.subTest(provider=family):
                    captured = {}

                    def _fake_spawn(_model, _cwd, _label, prompt, **_kw):
                        captured["prompt"] = prompt
                        return "run-123"

                    with mock.patch.object(_server, "_spawn_failover_takeover",
                                           side_effect=_fake_spawn), \
                         mock.patch.object(_server._council, "find_alpha",
                                           return_value={"handle": "testalpha", "name": "Test Alpha"}), \
                         mock.patch.object(_server, "_resolve_project_alpha_model",
                                           return_value=model):
                        sid, resolved = _server._spawn_project_failover_handoff(
                            proj, self.EVT, reason="quota 5h cap hit",
                            brief_text="[Handoff] zero-token brief.",
                            fallback_cwd=str(cwd),
                        )
                    self.assertEqual(sid, "harness:run-123")
                    self.assertEqual(resolved, model)
                    prompt = captured["prompt"]
                    self.assertIn("[WolfeDen Project Failover Handoff]", prompt)
                    self.assertIn("[Handoff] zero-token brief.", prompt)
                    self.assertEqual(prompt.count(_MARKER), 1, prompt)


# ---------------------------------------------------------------------------
# C. Gate 0 cross-project portability (brg_441cbfedb4).
# ---------------------------------------------------------------------------


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("pretooluse_gate0_wp4y046", str(HOOK_PATH))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load hook module from {HOOK_PATH}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_HOOK = _load_hook_module()


def _decision(res: dict) -> tuple[str, str]:
    out = res["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    return out["permissionDecision"], out["permissionDecisionReason"]


class CrossProjectGate0Tests(unittest.TestCase):
    """A Pup inside a NON-WolfePack fence runs the canonical indexer safely."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        # The Halo-style project fence: no wolfepack files inside it at all.
        self.proj_root = self.tmp_path / "halo-project"
        (self.proj_root / "src").mkdir(parents=True)
        (self.proj_root / "app.py").write_text("print('app')\n", encoding="utf-8")
        (self.proj_root / "src" / "main.py").write_text("print('main')\n", encoding="utf-8")
        (self.proj_root / ".env").write_text("SECRET=1\n", encoding="utf-8")
        # A planted look-alike copy of the indexer OUTSIDE the canonical repo.
        self.lookalike = self.tmp_path / "fake-repo" / "scripts" / "source-index.py"
        self.lookalike.parent.mkdir(parents=True)
        self.lookalike.write_text("print('fake')\n", encoding="utf-8")
        # A real file outside the fence.
        self.outside = self.tmp_path / "outside.py"
        self.outside.write_text("print('nope')\n", encoding="utf-8")
        self.projects_dir = self.tmp_path / "projects"
        (self.projects_dir / "halo-proj").mkdir(parents=True)
        self.project_id = "halo-proj"
        self._write_project(strict=False)
        self.env = {
            "WOLFEDEN_PROJECT_ID": self.project_id,
            "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
            "WOLFEDEN_ROLE": "pup",
            "WOLFEDEN_GATE0_AUDIT_LOG": str(self.tmp_path / "gate0-audit.jsonl"),
            "WOLFEPACK_GATE0_AUDIT_LOG": str(self.tmp_path / "gate0-audit.jsonl"),
        }

    def tearDown(self):
        self._tmp.cleanup()

    def _write_project(self, *, strict: bool):
        proj = {
            "id": self.project_id,
            "root_cwd": str(self.proj_root),
            "isolation_mode": "write_fenced",
            "extra_dirs": [],
        }
        if strict:
            # wp-h9q.7 opt-in legacy preset gating.
            proj["permission_delegation"] = {
                "presets": ["python-dev"], "gate0_mode": "strict_allowlist",
            }
        else:
            # Default since wp-h9q.7: autonomous_in_fence, no key needed.
            proj["permission_delegation"] = {"presets": []}
        (self.projects_dir / self.project_id / "project.json").write_text(
            json.dumps(proj, indent=2) + "\n", encoding="utf-8"
        )
        self.project = proj

    def _eval(self, command: str, *, strict: bool = False, presets=None):
        if strict:
            self._write_project(strict=True)
            if presets is not None:
                self.project["permission_delegation"]["presets"] = list(presets)
                (self.projects_dir / self.project_id / "project.json").write_text(
                    json.dumps(self.project, indent=2) + "\n", encoding="utf-8"
                )
        proj = json.loads(json.dumps(self.project))
        return _permissions.evaluate_project_permission(
            proj, "Bash", {"command": command},
            cwd=str(self.proj_root),
            projects_dir=str(self.projects_dir),
            caller_role="pup",
        )

    def _hook(self, command: str) -> tuple[str, str]:
        res = _HOOK.evaluate_hook_payload(
            {"tool_name": "Bash", "tool_input": {"command": command},
             "cwd": str(self.proj_root)},
            env=self.env,
        )
        return _decision(res)

    # --- ALLOW: the canonical portable invocation, from a foreign fence ------

    ALLOW_CASES = [
        "python {_c} app.py",
        "python -B {_c} src/main.py",
        "python {_c} app.py --section functions",
        "python {_c} --filter print app.py",
        "python {_c} --max-lines 80 src/main.py --lang python",
    ]

    def _cmd(self, template: str) -> str:
        return template.format(_c=_CANON)

    def test_canonical_invocation_reaches_tier1_autonomous(self):
        for template in self.ALLOW_CASES:
            with self.subTest(command=template):
                res = self._eval(self._cmd(template))
                self.assertEqual(res["tier"], 1, res)
                self.assertEqual(res["decision"], "auto_approve", res)

    def test_canonical_invocation_passes_gate0_hook_autonomous(self):
        for template in self.ALLOW_CASES:
            with self.subTest(command=template):
                dec, reason = self._hook(self._cmd(template))
                self.assertEqual(dec, "allow", reason)

    def test_canonical_invocation_reaches_tier1_strict_with_python_dev(self):
        for template in self.ALLOW_CASES:
            with self.subTest(command=template):
                res = self._eval(self._cmd(template), strict=True)
                self.assertEqual(res["tier"], 1, res)
                self.assertEqual(res["matched_preset"], "python-dev", res)

    def test_canonical_invocation_strict_without_python_dev_denies(self):
        res = self._eval(self._cmd("python {_c} app.py"), strict=True, presets=("git-readonly",))
        self.assertNotEqual(res["tier"], 1, res)

    # --- DENY: every escape hatch fails closed -------------------------------

    def test_out_of_fence_and_secret_targets_fail_closed(self):
        deny_templates = [
            # Target outside the caller's fence.
            "python {_c} {outside}",
            "python {_c} ../halo-project-sibling/app.py",
            # Protected secret as target or flag value.
            "python {_c} .env",
            "python {_c} --filter=.env app.py",
            # Look-alike script paths (planted copy / other checkout).
            "python {lookalike} app.py",
            "python {_c}/../fake-repo/scripts/source-index.py app.py",
            # Unlisted interpreter/flag shapes.
            "python {_c} --nope app.py",
            "python {_c} -I app.py",
            "python -m {_c}",
            "node {_c} app.py",
            # Chains: one bad segment denies the whole command.
            "python {_c} app.py && python {_c} .env",
        ]
        for template in deny_templates:
            with self.subTest(command=template):
                command = template.format(_c=_CANON, outside=str(self.outside),
                                          lookalike=self.lookalike.as_posix())
                res = self._eval(command)
                self.assertNotEqual(res["tier"], 1, res)
                self.assertNotEqual(res["decision"], "auto_approve", res)
                res_strict = self._eval(command, strict=True)
                self.assertNotEqual(res_strict["tier"], 1, res_strict)

    def test_deny_commands_hit_gate0_hook(self):
        for template in (
            "python {_c} {outside}",
            "python {_c} .env",
            "python {lookalike} app.py",
            "python {_c} --nope app.py",
        ):
            with self.subTest(command=template):
                command = template.format(_c=_CANON, outside=str(self.outside),
                                          lookalike=self.lookalike.as_posix())
                dec, reason = self._hook(command)
                self.assertEqual(dec, "deny", reason)

    def test_relative_form_behaviour_is_unchanged_inside_a_foreign_fence(self):
        # The pre-existing lexical relative form still behaves as before: the
        # token stays inside the fence lexically (no broad exception added or
        # removed by wp-4y0.46); the strict python-dev preset accepts it.
        res = self._eval("python scripts/source-index.py app.py")
        self.assertEqual(res["tier"], 1, res)
        res_strict = self._eval("python scripts/source-index.py app.py", strict=True)
        self.assertEqual(res_strict["tier"], 1, res_strict)
        self.assertEqual(res_strict["matched_preset"], "python-dev", res_strict)

    # --- Unit level: the helpers themselves fail closed ----------------------

    def test_helper_unit_fail_closed(self):
        self.assertFalse(_permissions._is_safe_source_index_call(
            ["python", _CANON, "app.py"], proj=None
        ))
        self.assertFalse(_permissions._source_index_script_token_is_canonical(""))
        # From OUTSIDE the wolfepack checkout the relative form is not the
        # canonical script (inside the checkout it would resolve to it, which
        # is exactly the lexical relative branch's own behaviour).
        old_cwd = os.getcwd()
        try:
            os.chdir(str(self.tmp_path))
            self.assertFalse(
                _permissions._source_index_script_token_is_canonical("scripts/source-index.py")
            )
        finally:
            os.chdir(old_cwd)
        self.assertFalse(_permissions._source_index_script_token_is_canonical(_CANON + "x"))
        self.assertTrue(_permissions._source_index_script_token_is_canonical(_CANON))
        self.assertFalse(_permissions._is_safe_source_index_call(
            ["python", self.lookalike.as_posix(), "app.py"],
            proj={"id": "x", "root_cwd": str(self.proj_root)}, cwd=str(self.proj_root),
        ))


# ---------------------------------------------------------------------------
# D. Skill provisioning + sync-skills bundling.
# ---------------------------------------------------------------------------


class SkillProvisioningTests(unittest.TestCase):
    def setUp(self):
        self.sync_mod = _load_module("sync_skills_wp4y046", SYNC_PATH)
        self.si_dir = ROOT / "skills" / "source-index"
        self.co_dir = ROOT / "skills" / "cascade-order"

    def test_both_updated_skills_validate_cleanly(self):
        self.assertEqual(self.sync_mod.validate_skill_dir(self.si_dir), [])
        self.assertEqual(self.sync_mod.validate_skill_dir(self.co_dir), [])

    def test_skill_md_files_are_lf_utf8_no_bom(self):
        for d in (self.si_dir, self.co_dir):
            raw = (d / "SKILL.md").read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), d)
            self.assertNotIn(b"\r\n", raw, d)
            raw.decode("utf-8")  # raises on invalid UTF-8

    def test_cascade_order_example_uses_the_portable_path(self):
        text = (self.co_dir / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("<wolfepack-path>/scripts/source-index.py", text)
        # The misleading bare relative invocation is gone from the example.
        self.assertNotIn("skill and scripts/source-index.py", text)

    def test_source_index_skill_documents_cross_project_use(self):
        text = (self.si_dir / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Cross-project use", text)
        self.assertIn("_is_safe_source_index_call", text)
        self.assertIn("sync-skills.py", text)

    def test_render_cleanly_without_leftover_placeholders(self):
        for d in (self.si_dir, self.co_dir):
            rendered = self.sync_mod.render_skill_files(
                d, ROOT, render_repo_dir=ROOT
            )
            md = rendered["SKILL.md"].decode("utf-8")
            self.assertNotIn("<wolfepack-path>", md, d)
            self.assertIn("scripts/source-index.py", md)

    def test_bundle_lands_in_synced_tree_and_check_passes_after_sync(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            claude_home = tmp / "claude"
            gemini_cfg = tmp / "gemini-config"
            codex_home = tmp / "codex"
            codex_home.mkdir()
            kwargs = dict(
                repo_dir=ROOT,
                claude_home=claude_home,
                gemini_config=gemini_cfg,
                codex_home=codex_home,
                targets=["claude"],
                skill_filter="source-index",
            )
            # Dry run creates nothing.
            dry = self.sync_mod.sync_skills(dry_run=True, **kwargs)
            self.assertTrue(dry["ok"], dry)
            self.assertFalse((claude_home / "skills" / "source-index").exists())

            # Real sync: SKILL.md + the bundled provisioning copy.
            rep = self.sync_mod.sync_skills(**kwargs)
            self.assertTrue(rep["ok"], rep)
            skill_dir = claude_home / "skills" / "source-index"
            self.assertTrue((skill_dir / "SKILL.md").is_file())
            bundled = skill_dir / "source-index.py"
            self.assertTrue(bundled.is_file(), "bundled helper missing")
            raw = bundled.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", raw)
            text = raw.decode("utf-8")
            self.assertIn("argparse", text)
            self.assertNotIn("<wolfepack-path>", text)
            md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("Cross-project use", md)

            # A second check-only run reports no drift.
            chk = self.sync_mod.sync_skills(check_only=True, **kwargs)
            self.assertTrue(chk["ok"], chk)
            status = chk["results"]["claude"]["skills"]["source-index"]["status"]
            self.assertNotIn(status, ("missing", "drifted"), chk)


class ReadBloatNudgePortabilityTests(unittest.TestCase):
    def setUp(self):
        self.guard = _load_module("read_bloat_guard_wp4y046", GUARD_PATH)

    def test_nudge_names_the_canonical_portable_script_path(self):
        expected = "python %s" % (ROOT / "scripts" / "source-index.py").as_posix()
        self.assertEqual(self.guard._SOURCE_INDEX_RUN, expected)

    def test_target_extraction_handles_the_canonical_absolute_form(self):
        cmd = "python %s src/big.py --section functions" % _CANON
        self.assertEqual(self.guard._extract_index_targets(cmd), ["src/big.py"])
        # The relative form keeps working too.
        self.assertEqual(
            self.guard._extract_index_targets("python scripts/source-index.py src/big.py"),
            ["src/big.py"],
        )


if __name__ == "__main__":
    unittest.main()