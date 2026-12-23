#!/usr/bin/env python3
"""wp-89m: the Den Lead seat keeps its custom title through failover & rotation.

Incident ``brg_106935b6d1``: the first Neon -> Codex Den Lead model-stack
failover replaced the human rename ``"Sara · Den Lead"`` with ``"Wolfe"``. The
successor thread was spawned with the fixed label ``"Den Lead · Failover
Rotation"`` and never inherited ``display_title`` / ``is_renamed`` / the
``custom_titles`` override, so the derived title fell through to
``server._alpha_identity``'s hardcoded default Alpha name.

These tests are hermetic (sandboxed ``~/.wolfepack`` + ``~/.claude``, temp run
dirs, no CLI spawned) and cover:

1. ``den_lead_identity`` unit behaviour: title precedence, generic-scaffolding
   detection, and that a hardcoded ``"Wolfe"`` is never produced.
2. Neon <-> Codex failover (``server._rotate_den_lead_on_failover``) preserving
   the custom title, the ``is_renamed`` marker, the ``custom_titles`` override
   and the pin onto the successor — in both directions, with a persona-name
   fallback when the seat was never renamed, and with a rotation-lead (alias)
   seat.
3. Fresh-shift rotation (``thread_rotation.rotate_harness_thread``) for a Den
   Lead seat, including the ``/clear`` in-place path, never deriving ``"Wolfe"``.
4. The derived title a real failover successor would show
   (``server._smart_title``) is the preserved custom title.

Run: python -m pytest tests/test_den_lead_title_preservation.py -q
"""

import contextlib
import itertools
import json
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

import council as _council  # noqa: E402
import den_lead_identity as _identity  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402
import session_ops as _session_ops  # noqa: E402
import thread_rotation as _tr  # noqa: E402

SARA = "Sara"
SARA_TITLE = "Sara · Den Lead"
SARA_CUSTOM = "🦊 Sara · Den Lead"


def _write_json(path, data):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


class _IdentityBase(unittest.TestCase):
    """Hermetic base: temp runs dir, wolfeden.json, den-lead.json and roster."""

    NEXT_PACK = {"id": "pack-codex", "name": "Codex", "slots": {"alpha": "codex-gpt"}}
    PREV_PACK = {"id": "pack-neon", "name": "Neon", "slots": {"alpha": "antigravity-pro"}}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd = self.root / "work"
        self.cwd.mkdir(parents=True, exist_ok=True)
        self.pdir = self.root / "projects"
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.den_lead_path = self.root / "den-lead.json"
        self.tokens_path = self.root / "runtime-tokens.json"
        _write_json(self.config_path, {"archived_ids": [], "pinned_ids": [], "custom_titles": {}})
        _write_json(self.alphas_path, {
            "alphas": [
                {"handle": "sara", "name": SARA, "model": "claude-opus", "pack_id": "claude"},
                {"handle": "wolfe", "name": "Wolfe", "model": "claude-opus", "pack_id": "claude"},
            ]
        })

        self._run_counter = itertools.count(1)
        self._stack = contextlib.ExitStack()
        stack = self._stack.enter_context
        stack(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        stack(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        stack(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        stack(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        stack(mock.patch.object(_server, "DEMO_MODE", False))
        stack(mock.patch.object(_server, "_get_default_cwd", return_value=str(self.cwd)))
        stack(mock.patch.object(_server, "_git_branch_for", return_value=(None, "")))
        stack(mock.patch.object(_server, "_new_run_id",
                                side_effect=lambda: "new-run-%d" % next(self._run_counter)))
        stack(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        stack(mock.patch.object(_projects, "PROJECTS_PATH", self.root / "wolfeden-projects.json"))
        stack(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        stack(mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path))
        # No real process may ever be spawned by these paths.
        stack(mock.patch.object(_server._WARM_POOL, "send_message"))
        stack(mock.patch.object(_server._WARM_POOL, "stop", return_value=None))
        stack(mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False))
        stack(mock.patch.object(_server, "_launch_worker", return_value=mock.Mock(pid=777)))
        stack(mock.patch.object(_server, "_spawn_codex_run_thread"))
        stack(mock.patch.object(_server, "_spawn_agy_run_thread"))
        stack(mock.patch.object(_providers, "resolve_execution_route"))
        self.route = _providers.resolve_execution_route
        self.route.side_effect = lambda model, **kw: {}
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

    def tearDown(self):
        self._stack.close()
        _server._reset_runtime_tokens_cache()
        self._tmp.cleanup()

    # ------------------------------------------------------------- helpers

    def _seed_den_lead(self, *, stack="pack-neon", thread="harness:den-old",
                       handle="sara", title=None, label=None, renamed=False,
                       pin=False, display_title=None):
        """Seed den-lead.json plus the outgoing seat's run meta and prefs."""
        meta = {
            "run_id": thread.split(":", 1)[1],
            "label": label or (title or "Den Lead"),
            "role": "den_lead",
            "model": "antigravity-pro",
            "cwd": str(self.cwd),
            "permission_mode": "acceptEdits",
            "status": "running",
            "session_id": "11111111-1111-4111-8111-111111111111",
            "started_at": "2026-12-23T02:10:31.901Z",
            "updated_at": "2026-12-23T02:10:31.901Z",
        }
        if display_title or title:
            meta["display_title"] = display_title or title
        if renamed:
            meta["is_renamed"] = True
        _write_json(self.runs_dir / ("%s.meta.json" % meta["run_id"]), meta)
        (self.runs_dir / ("%s.events.jsonl" % meta["run_id"])).write_text("", encoding="utf-8")
        _projects.update_den_lead({"alpha_handle": handle, "thread_id": thread, "model_stack_id": stack})
        cfg = _read_json(self.config_path)
        if title:
            cfg.setdefault("custom_titles", {})[thread] = title
        if pin:
            cfg.setdefault("pinned_ids", []).append(thread)
        _write_json(self.config_path, cfg)
        return thread, meta

    def _failover(self, *, cur_id="pack-neon", cur_platform="neon", next_pack=None,
                  reason="Neon quota reached 95%"):
        """Run the failover rotation with a fake takeover that seeds a real meta.

        ``_spawn_failover_takeover`` is the process-spawning boundary, so it is
        stubbed; it still seeds the successor's run meta the way the real
        transport seed does, which is what the identity carry-over reads.
        """
        def _fake_takeover(target_model, cwd, label, prompt_body, **kwargs):
            run_id = _server._new_run_id()
            self.successor_run_id = run_id
            _write_json(self.runs_dir / ("%s.meta.json" % run_id), {
                "run_id": run_id,
                "label": label,
                "role": kwargs.get("role") or "alpha",
                "model": target_model,
                "cwd": cwd,
                "permission_mode": "acceptEdits",
                "status": "running",
                "started_at": "2026-12-23T03:37:45.880Z",
                "updated_at": "2026-12-23T03:37:45.880Z",
            })
            (self.runs_dir / ("%s.events.jsonl" % run_id)).write_text("", encoding="utf-8")
            return run_id

        with mock.patch.object(_server, "_spawn_failover_takeover",
                               side_effect=_fake_takeover) as m_spawn:
            rec = _server._rotate_den_lead_on_failover(
                cur_id=cur_id, cur_platform=cur_platform,
                next_pack=next_pack or self.NEXT_PACK,
                reason=reason, brief_text="GLOBAL BRIEF",
            )
        return rec, m_spawn

    def _spawned_label(self, m_spawn):
        """The label the successor thread was spawned with (3rd positional arg)."""
        return m_spawn.call_args.args[2]

    def _new_meta(self, thread_id=None):
        """Run meta of a successor thread id (``harness:<run_id>``)."""
        target = thread_id or self.successor_run_id
        run_id = target.split(":", 1)[1] if str(target).startswith("harness:") else target
        return _read_json(self.runs_dir / ("%s.meta.json" % run_id))


# ---------------------------------------------------------------------------
# 1. Identity resolution unit behaviour.
# ---------------------------------------------------------------------------

class TestDenLeadTitleResolution(_IdentityBase):

    def test_generic_scaffolding_is_recognised(self):
        for generic in ("", "Den Lead", "den lead", "Den Lead · Failover Rotation",
                        "Den Lead · Stack Cutover", "Meta-Alpha"):
            self.assertTrue(_identity.is_generic_den_lead_title(generic), generic)
        for real in (SARA_TITLE, "🦊 Sara", "Bram · Den Lead", "Sara"):
            self.assertFalse(_identity.is_generic_den_lead_title(real), real)

    def test_persona_title_uses_the_configured_alpha(self):
        self.assertEqual(_identity.persona_den_lead_title("sara", srv=_server), SARA_TITLE)
        self.assertEqual(_identity.persona_den_lead_title("@SARA", srv=_server), SARA_TITLE)
        self.assertEqual(_identity.persona_den_lead_title("", srv=_server), "")

    def test_unknown_persona_never_returns_a_hardcoded_alpha_name(self):
        resolved = _identity.resolve_den_lead_successor_title(
            _server, "harness:den-old", den_lead={"alpha_handle": "nobody"}
        )
        self.assertEqual(resolved["title"], "Nobody · Den Lead")
        self.assertNotEqual(resolved["title"], "Wolfe")

    def test_custom_title_wins_over_the_generic_spawn_label(self):
        _write_json(self.config_path, {"custom_titles": {"harness:den-old": SARA_CUSTOM}})
        resolved = _identity.resolve_den_lead_successor_title(
            _server, "harness:den-old",
            meta={"label": "Den Lead · Failover Rotation"},
            den_lead={"alpha_handle": "sara"},
        )
        self.assertEqual(resolved["title"], SARA_CUSTOM)
        self.assertTrue(resolved["renamed"])
        self.assertEqual(resolved["source"], "custom_title")

    def test_generic_label_falls_back_to_the_persona_not_wolfe(self):
        resolved = _identity.resolve_den_lead_successor_title(
            _server, "harness:den-old",
            meta={"label": "Den Lead · Failover Rotation", "display_title": "Den Lead · Failover Rotation"},
            den_lead={"alpha_handle": "sara"},
        )
        self.assertEqual(resolved["title"], SARA_TITLE)
        self.assertEqual(resolved["source"], "persona")
        self.assertFalse(resolved["renamed"])

    def test_renamed_display_title_is_carried_with_its_marker(self):
        resolved = _identity.resolve_den_lead_successor_title(
            _server, "harness:den-old",
            meta={"display_title": SARA_TITLE, "is_renamed": True},
            den_lead={"alpha_handle": "sara"},
        )
        self.assertEqual(resolved["title"], SARA_TITLE)
        self.assertTrue(resolved["renamed"])
        self.assertEqual(resolved["source"], "display_title")

    def test_override_beats_everything(self):
        _write_json(self.config_path, {"custom_titles": {"harness:den-old": SARA_CUSTOM}})
        resolved = _identity.resolve_den_lead_successor_title(
            _server, "harness:den-old", override="Sara · Night Shift",
            den_lead={"alpha_handle": "sara"},
        )
        self.assertEqual(resolved["title"], "Sara · Night Shift")
        self.assertEqual(resolved["source"], "override")

    def test_fallback_title_prefers_a_persona_shaped_derived_title(self):
        title = _identity.den_lead_fallback_title(
            _server, "harness:den-old", derived=SARA_TITLE,
            den_lead={"alpha_handle": "sara"},
        )
        self.assertEqual(title, SARA_TITLE)

    def test_fallback_title_rejects_the_derived_wolfe(self):
        title = _identity.den_lead_fallback_title(
            _server, "harness:den-old", derived="Wolfe",
            den_lead={"alpha_handle": "sara"},
        )
        self.assertEqual(title, SARA_TITLE)

    def test_fallback_title_rejects_generic_scaffolding(self):
        title = _identity.den_lead_fallback_title(
            _server, "harness:den-old", derived="Den Lead · Failover Rotation",
            den_lead={"alpha_handle": "sara"},
        )
        self.assertEqual(title, SARA_TITLE)

    def test_is_den_lead_seat_matches_canonical_and_alias_ids(self):
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": "harness:den-old"})
        self.assertTrue(_identity.is_den_lead_seat(_server, {"harness:den-old"}))
        self.assertFalse(_identity.is_den_lead_seat(_server, {"harness:other"}))


# ---------------------------------------------------------------------------
# 2. Model-stack failover: Neon <-> Codex identity preservation.
# ---------------------------------------------------------------------------

class TestDenLeadFailoverTitlePreservation(_IdentityBase):

    def test_neon_to_codex_preserves_the_custom_title_and_renamed_marker(self):
        """The exact incident: "Sara · Den Lead" must survive Neon -> Codex."""
        self._seed_den_lead(title=SARA_TITLE, renamed=True, pin=True)
        rec, m_spawn = self._failover()

        self.assertIsNotNone(rec)
        self.assertEqual(rec["to_model_stack_id"], "pack-codex")
        self.assertEqual(rec["target_model"], "codex-gpt")
        # The successor is spawned with the seat identity, not scaffolding.
        self.assertEqual(self._spawned_label(m_spawn), SARA_TITLE)

        meta = self._new_meta()
        self.assertEqual(meta["label"], SARA_TITLE)
        self.assertEqual(meta["display_title"], SARA_TITLE)
        self.assertEqual(meta["auto_title"], SARA_TITLE)
        self.assertTrue(meta["is_renamed"])
        self.assertEqual(meta["role"], "den_lead")

        cfg = _read_json(self.config_path)
        self.assertEqual(cfg["custom_titles"][rec["handoff_session_id"]], SARA_TITLE)
        self.assertIn(rec["handoff_session_id"], cfg["pinned_ids"])

        # den-lead.json re-bound, old thread marked rotated.
        dl = _projects.load_den_lead()
        self.assertEqual(dl["thread_id"], rec["handoff_session_id"])
        self.assertEqual(dl["model_stack_id"], "pack-codex")
        old = _read_json(self.runs_dir / "den-old.meta.json")
        self.assertEqual(old["rotated_to"], rec["handoff_session_id"])
        self.assertEqual(old["rotation_reason"], "den_lead_failover")

        # The title the sidebar would derive for the successor is the custom one,
        # never the hardcoded Alpha fallback.
        derived = _server._smart_title(
            cfg["custom_titles"][rec["handoff_session_id"]], meta["label"], "alpha"
        )
        self.assertEqual(derived, SARA_TITLE)
        self.assertNotEqual(derived, "Wolfe")

    def test_codex_to_neon_preserves_the_custom_title(self):
        """The rotation is symmetric: the seat keeps its identity back to Neon."""
        self._seed_den_lead(stack="pack-codex", title=SARA_CUSTOM, renamed=True)
        rec, m_spawn = self._failover(
            cur_id="pack-codex", cur_platform="codex", next_pack=self.PREV_PACK
        )
        self.assertIsNotNone(rec)
        self.assertEqual(rec["to_model_stack_id"], "pack-neon")
        self.assertEqual(rec["target_model"], "antigravity-pro")
        self.assertEqual(self._spawned_label(m_spawn), SARA_CUSTOM)
        meta = self._new_meta()
        self.assertEqual(meta["display_title"], SARA_CUSTOM)
        self.assertTrue(meta["is_renamed"])

    def test_unrenamed_seat_falls_back_to_the_persona_not_wolfe(self):
        """A never-renamed Den Lead still keeps a Den Lead title, never "Wolfe"."""
        self._seed_den_lead(title=None, label="Den Lead · Failover Rotation")
        rec, m_spawn = self._failover()
        self.assertIsNotNone(rec)
        self.assertEqual(self._spawned_label(m_spawn), SARA_TITLE)
        meta = self._new_meta()
        self.assertEqual(meta["display_title"], SARA_TITLE)
        self.assertEqual(meta["label"], SARA_TITLE)
        self.assertNotIn("Wolfe", json.dumps(meta))
        self.assertFalse(meta.get("is_renamed", False))

    def test_rotation_leaf_alias_carries_the_custom_title(self):
        """A seat renamed on an earlier shift (alias id) still carries over."""
        thread, meta = self._seed_den_lead(renamed=False)
        meta["alias_ids"] = ["claude:aaaaaaaa-1111-4111-8111-111111111111"]
        _write_json(self.runs_dir / "den-old.meta.json", meta)
        cfg = _read_json(self.config_path)
        cfg["custom_titles"]["claude:aaaaaaaa-1111-4111-8111-111111111111"] = SARA_CUSTOM
        _write_json(self.config_path, cfg)

        rec, m_spawn = self._failover()
        self.assertIsNotNone(rec)
        self.assertEqual(self._spawned_label(m_spawn), SARA_CUSTOM)
        self.assertEqual(self._new_meta()["display_title"], SARA_CUSTOM)

    def test_persona_name_follows_an_alpha_rename(self):
        """The fallback title tracks the roster persona, not a stored literal."""
        roster = _read_json(self.alphas_path)
        for alpha in roster["alphas"]:
            if alpha["handle"] == "sara":
                alpha["name"] = "Rook"
        _write_json(self.alphas_path, roster)
        self._seed_den_lead(label="Den Lead")
        rec, m_spawn = self._failover()
        self.assertIsNotNone(rec)
        self.assertEqual(self._spawned_label(m_spawn), "Rook · Den Lead")
        self.assertEqual(self._new_meta()["display_title"], "Rook · Den Lead")

    def test_failed_spawn_leaves_identity_and_binding_untouched(self):
        self._seed_den_lead(title=SARA_TITLE, renamed=True)
        with mock.patch.object(_server, "_spawn_failover_takeover",
                               side_effect=RuntimeError("route blocked")):
            rec = _server._rotate_den_lead_on_failover(
                cur_id="pack-neon", cur_platform="neon", next_pack=self.NEXT_PACK,
                reason="quota",
            )
        self.assertIsNone(rec)
        cfg = _read_json(self.config_path)
        self.assertEqual(cfg["custom_titles"], {"harness:den-old": SARA_TITLE})
        self.assertEqual(_projects.load_den_lead()["thread_id"], "harness:den-old")

    def test_identity_carry_over_never_raises_on_a_missing_successor(self):
        self._seed_den_lead(title=SARA_TITLE)
        result = _identity.carry_den_lead_identity(
            _server, "harness:den-old", "harness:ghost-run", title=SARA_TITLE
        )
        self.assertEqual(result["title"], SARA_TITLE)
        self.assertTrue(result["custom_title_moved"])
        self.assertFalse(result["meta_updated"])

    def test_repeated_failover_keeps_the_title_across_a_round_trip(self):
        """Neon -> Codex -> Neon -> Codex: the rename survives every hop."""
        self._seed_den_lead(title=SARA_TITLE, renamed=True, pin=True)
        rec1, spawn1 = self._failover()
        self.assertEqual(self._spawned_label(spawn1), SARA_TITLE)
        successor = rec1["handoff_session_id"]
        self.assertEqual(_read_json(self.config_path)["custom_titles"][successor], SARA_TITLE)

        # The successor now becomes the outgoing seat for the next rotation.
        rec2, spawn2 = self._failover(
            cur_id="pack-codex", cur_platform="codex", next_pack=self.PREV_PACK
        )
        self.assertEqual(self._spawned_label(spawn2), SARA_TITLE)
        self.assertEqual(rec2["to_model_stack_id"], "pack-neon")
        final_meta = self._new_meta(rec2["handoff_session_id"])
        self.assertEqual(final_meta["display_title"], SARA_TITLE)
        self.assertTrue(final_meta["is_renamed"])

    def test_sidebar_derives_the_preserved_title_for_the_successor(self):
        """End to end through the real enrichment: the seat never reads "Wolfe"."""
        self._seed_den_lead(title=SARA_TITLE, renamed=True)
        rec, _spawn = self._failover()
        successor = rec["handoff_session_id"]

        entry = _server._enrich_harness_entry(self._new_meta(successor), successor.split(":", 1)[1])
        self.assertEqual(entry["role"], "alpha")  # den_lead normalizes to alpha
        self.assertEqual(entry["label"], SARA_TITLE)
        # The prefs override is what the sidebar shows; it carries the rename.
        cfg = _read_json(self.config_path)
        override = cfg["custom_titles"][successor]
        self.assertEqual(_server._smart_title(override, entry["label"], entry["role"]), SARA_TITLE)

    def test_non_den_lead_failover_handoff_is_unaffected(self):
        """A project Lead Alpha takeover keeps its own derived title."""
        proj = {"id": "proj-x", "name": "AcmeApp", "root_cwd": str(self.cwd),
                "lead_alpha_handle": "sara"}
        evt = {"to_pack_id": "pack-codex", "from_pack_id": "pack-neon",
               "to_lead_alpha_handle": "sara"}
        with mock.patch.object(_server, "_spawn_failover_takeover",
                               return_value="alpha-run-1") as m_spawn:
            handoff, model = _server._spawn_project_failover_handoff(
                proj, evt, reason="quota", brief_text="BRIEF", fallback_cwd=str(self.cwd)
            )
        self.assertEqual(handoff, "harness:alpha-run-1")
        self.assertEqual(m_spawn.call_args.kwargs["role"], "alpha")
        self.assertIn("Project Failover Takeover", m_spawn.call_args.args[2])

    def test_incident_replay_brg_106935b6d1(self):
        """Replay the recorded incident state verbatim.

        The outgoing Neon seat carried ``label`` and ``display_title``
        ``"Sara · Den Lead"`` but no ``is_renamed`` marker and no
        ``custom_titles`` entry, and the successor was spawned with the
        scaffolding label and no title of its own — so the sidebar derived
        ``"Wolfe"``. It must now derive ``"Sara · Den Lead"``.
        """
        thread = "harness:20261223-021031-b5b95e"
        run_id = "20261223-021031-b5b95e"
        _write_json(self.runs_dir / ("%s.meta.json" % run_id), {
            "run_id": run_id,
            "label": SARA_TITLE,
            "role": "den_lead",
            "model": "antigravity-pro",
            "resolved_model": "gemini-4-neon-high",
            "transport": "agy_cli",
            "pack_id": "neon",
            "cwd": str(self.cwd),
            "permission_mode": "acceptEdits",
            "status": "done",
            "display_title": SARA_TITLE,
            "auto_title": SARA_TITLE,
            "session_id": "8945c8a6-a51e-4812-9ac0-85929ef75927",
            "shift_number": 16,
            "compaction_count": 2,
            "started_at": "2026-12-23T02:10:31.901Z",
            "updated_at": "2026-12-23T03:37:45.997Z",
        })
        (self.runs_dir / ("%s.events.jsonl" % run_id)).write_text("", encoding="utf-8")
        _projects.update_den_lead({
            "alpha_handle": "sara", "thread_id": thread, "model_stack_id": "neon",
        })

        rec, m_spawn = self._failover(reason="Neon quota reached 95% (threshold 95%)")
        self.assertIsNotNone(rec)
        successor = rec["handoff_session_id"]
        self.assertEqual(rec["to_model_stack_id"], "pack-codex")
        self.assertEqual(self._spawned_label(m_spawn), SARA_TITLE)

        meta = self._new_meta(successor)
        self.assertEqual(meta["display_title"], SARA_TITLE)
        self.assertEqual(meta["label"], SARA_TITLE)
        cfg = _read_json(self.config_path)
        override = cfg["custom_titles"][successor]
        self.assertEqual(
            _server._smart_title(override, meta["label"], "alpha"), SARA_TITLE
        )
        self.assertNotIn("Wolfe", json.dumps(meta))


# ---------------------------------------------------------------------------
# 3. Shift rotation & /clear for a Den Lead seat.
# ---------------------------------------------------------------------------

class TestDenLeadRotationTitlePreservation(_IdentityBase):

    def _sessions(self, thread, meta, display_title=None, is_renamed=False):
        return [{
            "id": thread,
            "source": "harness",
            "run_id": thread.split(":", 1)[1],
            "role": "den_lead",
            "status": "done",
            "display_title": display_title or meta.get("display_title") or meta.get("label"),
            "auto_title": meta.get("label"),
            "is_renamed": is_renamed,
        }]

    def _rotate(self, thread, meta, **kwargs):
        return _tr.rotate_harness_thread(
            thread.split(":", 1)[1],
            srv=_server,
            reason="compaction_limit",
            sessions=self._sessions(thread, meta, **kwargs),
            trigger_recall=False,
        )

    def test_rotation_keeps_the_custom_title(self):
        thread, meta = self._seed_den_lead(title=SARA_TITLE, renamed=True)
        res = self._rotate(thread, meta, display_title=SARA_TITLE, is_renamed=True)
        self.assertTrue(res["rotated"])
        self.assertEqual(res["display_title"], SARA_TITLE)
        cfg = _read_json(self.config_path)
        self.assertEqual(cfg["custom_titles"][res["new_id"]], SARA_TITLE)

    def test_rotation_without_a_custom_title_never_derives_wolfe(self):
        """The seat's persona replaces the derived Alpha fallback."""
        thread, meta = self._seed_den_lead(title=None, label="Den Lead")
        res = self._rotate(thread, meta, display_title="Wolfe")
        self.assertTrue(res["rotated"])
        self.assertEqual(res["display_title"], SARA_TITLE)
        cfg = _read_json(self.config_path)
        self.assertEqual(cfg["custom_titles"][res["new_id"]], SARA_TITLE)
        self.assertNotEqual(res["display_title"], "Wolfe")

    def test_rotation_prefers_a_persona_shaped_derived_title(self):
        thread, meta = self._seed_den_lead(title=None, label=SARA_TITLE)
        res = self._rotate(thread, meta, display_title=SARA_TITLE)
        self.assertEqual(res["display_title"], SARA_TITLE)

    def test_non_den_lead_rotation_is_unchanged(self):
        """A Beta rotation keeps the existing derived-title behaviour."""
        meta = {
            "run_id": "beta-old", "label": "Bram · Hearthworks", "role": "beta",
            "cwd": str(self.cwd), "status": "done",
            "session_id": "22222222-2222-4222-8222-222222222222",
        }
        _write_json(self.runs_dir / "beta-old.meta.json", meta)
        (self.runs_dir / "beta-old.events.jsonl").write_text("", encoding="utf-8")
        res = _tr.rotate_harness_thread(
            "beta-old", srv=_server, reason="compaction_limit",
            sessions=[{"id": "harness:beta-old", "source": "harness", "run_id": "beta-old",
                       "role": "beta", "status": "done", "display_title": "Bram · Hearthworks"}],
            trigger_recall=False,
        )
        self.assertTrue(res["rotated"])
        self.assertEqual(res["display_title"], "Bram · Hearthworks")

    def test_clear_in_place_keeps_the_den_lead_title(self):
        """`/clear` with mode=in_place must not blank the seat's identity."""
        thread, meta = self._seed_den_lead(title=SARA_TITLE, renamed=True)
        status, body = _session_ops.clear_session(
            thread,
            {"mode": "in_place"},
            caller={"kind": "human", "tier": "human", "authenticated": True},
            srv=_server,
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["mode"], "in_place_reset")
        cleared = _read_json(self.runs_dir / "den-old.meta.json")
        self.assertEqual(cleared["display_title"], SARA_TITLE)
        self.assertEqual(cleared["auto_title"], SARA_TITLE)
        self.assertTrue(cleared["is_renamed"])
        self.assertEqual(_read_json(self.config_path)["custom_titles"][thread], SARA_TITLE)

    def test_clear_in_place_without_a_custom_title_uses_the_persona(self):
        thread, meta = self._seed_den_lead(title=None, label="Den Lead")
        status, body = _session_ops.clear_session(
            thread,
            {"mode": "in_place"},
            caller={"kind": "human", "tier": "human", "authenticated": True},
            srv=_server,
        )
        self.assertEqual(status, 200, body)
        cleared = _read_json(self.runs_dir / "den-old.meta.json")
        self.assertEqual(cleared["display_title"], SARA_TITLE)
        self.assertNotEqual(cleared["display_title"], "Wolfe")

    def test_clear_in_place_honours_an_explicit_override(self):
        thread, meta = self._seed_den_lead(title=SARA_TITLE, renamed=True)
        status, body = _session_ops.clear_session(
            thread,
            {"mode": "in_place", "display_title": "Sara · Night Shift"},
            caller={"kind": "human", "tier": "human", "authenticated": True},
            srv=_server,
        )
        self.assertEqual(status, 200, body)
        cleared = _read_json(self.runs_dir / "den-old.meta.json")
        self.assertEqual(cleared["display_title"], "Sara · Night Shift")
        self.assertTrue(cleared["is_renamed"])


if __name__ == "__main__":
    unittest.main()
