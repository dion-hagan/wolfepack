"""wp-4y0.32: Neon -> Codex failover hardening.

Covers the five hardening scenarios from the Bead:

1. ``_spawn_failover_takeover`` routes codex/antigravity models onto their
   native CLI spawns and never onto the cold OpenRouter worker.
2. A blocked / confirmation-required / unresolvable route for a native-CLI
   model FAILS CLOSED (RuntimeError), a missing native binary fails closed
   with no ghost meta, while non-native cloud fallback models keep the legacy
   worker path (documented carve-out).
3. ``_trigger_pack_failover`` sweeps every eligible project
   (``pack_policy.mode == "failover"`` + ``auto_failover``, honouring the
   ``human_only`` guard), rotates the primary pack and spawns a zero-token
   handoff thread per affected Project Lead Alpha; records ride on the
   failover record as ``project_failovers``.
4. Den Lead rotation: a Den Lead bound to the exhausted stack is rotated onto
   the promoted pack, ``den-lead.json`` is re-bound atomically and the old
   thread is marked ``rotated_to``.
5. Provider defaults: the codex profile reviewer slot is ``local-basalt`` and
   ``resolve_safe_api_fallback_model`` never loops back onto an exhausted
   platform (antigravity exhausted -> qwen4).
6. wp-4y0.48 PR2b B3: the canonical bootstrap block rides the ACTUAL final
   transport prompt of every takeover/failover/failback route (native codex,
   warm claude, cold worker), bound to the successor seat's own trusted
   identity: projectless Den Lead rotation fails closed, the wp-4y0.46
   project-handoff reminder dedupes to exactly one copy, and a foreign
   thread's or project's decisions never ride the successor.

Everything is hermetic: no real CLI is spawned, no route is resolved against
the host, and every WolfeDen/Bridge/Council/Projects path lives in a
TemporaryDirectory. Run: python -m pytest tests/test_failover_codex_hardening.py -q
"""

import contextlib
import itertools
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

import bootstrap_contract as _bootstrap_contract  # noqa: E402
import prompt_reminders as _prompt_reminders  # noqa: E402
import server as _server  # noqa: E402
import providers as _providers  # noqa: E402
import projects as _projects  # noqa: E402
import task_ledger as _task_ledger  # noqa: E402
import thread_rotation as _tr  # noqa: E402


def _write_json(path, data):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


class _FailoverTestBase(unittest.TestCase):
    """Hermetic base: every collaborator the failover engine touches is mocked."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd = self.root / "work"
        self.cwd.mkdir(parents=True, exist_ok=True)
        self.pdir = self.root / "projects"
        self.index_path = self.root / "wolfeden-projects.json"
        self.den_lead_path = self.root / "den-lead.json"

        self._run_counter = itertools.count(1)
        self._stack = contextlib.ExitStack()
        stack = self._stack.enter_context
        # Server paths & helpers.
        stack(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        stack(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        stack(mock.patch.object(_server, "PROJECTS_DIR", self.root / "claude-projects"))
        stack(mock.patch.object(_server, "_LAST_HANDOFF_PATH", self.root / "last-handoff.md"))
        stack(mock.patch.object(_server, "_get_default_cwd", return_value=str(self.cwd)))
        stack(mock.patch.object(_server, "_read_wolfeden_config", return_value={}))
        stack(mock.patch.object(_server, "_compute_spend_guard", return_value={}))
        stack(mock.patch.object(_server, "_compute_spend_guard_stale", return_value={}))
        stack(mock.patch.object(_server, "_git_branch_for", return_value=(None, "")))
        stack(mock.patch.object(_server, "_clear_spend_guard_cache", return_value=None))
        stack(mock.patch.object(
            _server, "_new_run_id",
            side_effect=lambda: "fo-run-%d" % next(self._run_counter),
        ))
        # Spawn points: none of these may ever run a real process.
        stack(mock.patch.object(_server._WARM_POOL, "send_message"))
        stack(mock.patch.object(_server, "_launch_worker", return_value=mock.Mock(pid=777)))
        stack(mock.patch.object(_server, "_spawn_codex_run_thread"))
        stack(mock.patch.object(_server, "_spawn_agy_run_thread"))
        # Routing is fully mocked: no host probes, no real CLI status.
        stack(mock.patch.object(_providers, "resolve_execution_route"))
        # Projects / Den Lead state lives in temp files.
        stack(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        stack(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        stack(mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path))

        self.warm_send = _server._WARM_POOL.send_message
        self.launch_worker = _server._launch_worker
        self.spawn_codex = _server._spawn_codex_run_thread
        self.spawn_agy = _server._spawn_agy_run_thread
        self.route = _providers.resolve_execution_route

    def tearDown(self):
        self._stack.close()
        self._tmp.cleanup()

    # ------------------------------------------------------------------ helpers

    def _set_routes(self, mapping, default=None):
        """Make resolve_execution_route return mapping[model] (or default)."""
        def _side_effect(model, **kwargs):
            if model in mapping:
                return dict(mapping[model])
            if default is not None:
                return dict(default)
            return {}
        self.route.side_effect = _side_effect

    def _seed_project(self, name, *, root_cwd=None, human_only=False,
                      standby_lead="wolfe", standby_stack="claude",
                      auto_failover=True, mode="failover"):
        """Create a failover-mode project: exhausted neon primary + standby pack."""
        payload = {
            "name": name,
            "slug": name.lower().replace(" ", "-"),
            "root_cwd": str(root_cwd or self.cwd),
            "model_stack_id": "neon",
            "lead_alpha_handle": "torin",
        }
        if human_only:
            payload["permission_delegation"] = {"mode": "human_only"}
        proj, _ = _projects.create_project(payload)
        pid = proj["id"]
        packs = proj.get("packs") or []
        primary_id = proj.get("primary_pack_id") or (packs[0]["id"] if packs else None)
        _projects.add_project_pack(pid, {
            "id": "pack_claude", "name": "Claude", "slug": "claude",
            "model_stack_id": standby_stack, "lead_alpha_handle": standby_lead,
            "state": "standby", "priority": 2,
        })
        _projects.update_project(pid, {
            "pack_policy": {
                "mode": mode, "auto_failover": auto_failover,
                "failover_quota_pct": 90, "routing": "priority_or_label",
            },
        })
        if primary_id and mode == "failover":
            # Deterministic trigger: the primary pack is marked exhausted.
            _projects.update_project_pack(pid, primary_id, {"state": "quota_exhausted"})
        return pid, primary_id

    def _meta(self, run_id):
        return json.loads((self.runs_dir / ("%s.meta.json" % run_id)).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Native-CLI routing: codex / agy transports spawn natively, never CCR.
# ---------------------------------------------------------------------------

class TestFailoverTakeoverNativeRouting(_FailoverTestBase):

    def test_codex_route_spawns_native_codex_and_never_the_cold_worker(self):
        self._set_routes({"codex-gpt": {
            "transport": "codex_cli", "billing_source": "plan",
            "billing_label": "Codex Plan",
        }})
        run_id = _server._spawn_failover_takeover(
            "codex-gpt", str(self.cwd), "Takeover", "Resume the work", effort="high",
        )
        self.assertEqual(run_id, "fo-run-1")
        self.spawn_codex.assert_called_once()
        self.launch_worker.assert_not_called()
        self.warm_send.assert_not_called()
        kw = self.spawn_codex.call_args.kwargs
        self.assertEqual(kw["run_id"], "fo-run-1")
        self.assertEqual(kw["model"], "codex-gpt")
        self.assertEqual(kw["cwd"], str(self.cwd))
        self.assertEqual(kw["effort"], "high")
        self.assertEqual(kw["permission_mode"], "acceptEdits")
        self.assertIn("Resume the work", kw["prompt_text"])
        # wp-4y0.48 PR2b B3: the canonical bootstrap block leads the final
        # prompt; the Alpha standing rule rides exactly once beneath it.
        self.assertTrue(kw["prompt_text"].startswith(_bootstrap_contract.BLOCK_MARKER))
        self.assertEqual(kw["prompt_text"].count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
        self.assertEqual(kw["meta_updates"].get("transport"), "codex_cli")
        self.assertEqual(kw["meta_updates"].get("billing_label"), "Codex Plan")
        # The seed meta exists and records the native transport.
        meta = self._meta("fo-run-1")
        self.assertEqual(meta["transport"], "codex_cli")
        self.assertEqual(meta["billing_source"], "plan")
        self.assertEqual(meta["status"], "running")
        self.assertEqual(meta["role"], "alpha")

    def test_agy_route_spawns_native_agy_and_never_the_cold_worker(self):
        self._set_routes({"antigravity-pro": {"transport": "agy_cli"}})
        run_id = _server._spawn_failover_takeover(
            "antigravity-pro", str(self.cwd), "Takeover", "Resume the work",
        )
        self.spawn_agy.assert_called_once()
        self.spawn_codex.assert_not_called()
        self.launch_worker.assert_not_called()
        self.warm_send.assert_not_called()
        kw = self.spawn_agy.call_args.kwargs
        self.assertEqual(kw["model"], "antigravity-pro")
        self.assertEqual(kw["meta_updates"].get("transport"), "agy_cli")
        self.assertEqual(self._meta(run_id)["transport"], "agy_cli")

    def test_takeover_seeds_project_and_den_lead_meta(self):
        self._set_routes({"codex-gpt": {"transport": "codex_cli"}})
        _server._spawn_failover_takeover(
            "codex-gpt", str(self.cwd), "Den Lead · Failover Rotation", "Continue the Den",
            role="den_lead", alpha_handle="@den-lead", project_id="proj-x",
        )
        meta = self._meta("fo-run-1")
        self.assertEqual(meta["role"], "den_lead")
        self.assertEqual(meta["project_id"], "proj-x")
        self.assertEqual(meta["alpha_handle"], "@den-lead")
        kw = self.spawn_codex.call_args.kwargs
        # wp-4y0.48 PR2b B3: the block leads with the seat's own trusted
        # identity (den_lead role, proj-x project), standing rule once.
        self.assertTrue(kw["prompt_text"].startswith(_bootstrap_contract.BLOCK_MARKER))
        self.assertIn("Bootstrap contract v1 | role: den_lead | project: proj-x", kw["prompt_text"])
        self.assertEqual(kw["prompt_text"].count(_server._ALPHA_STANDING_RULE_NOTICE), 1)

    def test_claude_takeover_keeps_the_warm_pool_without_route_resolution(self):
        run_id = _server._spawn_failover_takeover(
            "claude-opus", str(self.cwd), "Takeover", "Resume the work", effort="high",
        )
        self.warm_send.assert_called_once()
        kw = self.warm_send.call_args.kwargs
        self.assertEqual(kw["session_key"], "harness:%s" % run_id)
        self.assertEqual(kw["model"], "claude-opus")
        self.assertEqual(kw["effort"], "high")
        self.assertTrue(kw["new_session"])
        # wp-4y0.48 PR2b B3: the block leads; projectless header says (none).
        self.assertTrue(kw["prompt_text"].startswith(_bootstrap_contract.BLOCK_MARKER))
        self.assertIn("Bootstrap contract v1 | role: alpha | project: (none)", kw["prompt_text"])
        self.assertEqual(kw["prompt_text"].count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
        self.assertIn("Resume the work", kw["prompt_text"])
        # The claude carve-out must not resolve a route nor spawn anything else.
        self.route.assert_not_called()
        self.spawn_codex.assert_not_called()
        self.spawn_agy.assert_not_called()
        self.launch_worker.assert_not_called()
        meta = self._meta(run_id)
        self.assertTrue(str(meta.get("session_id") or "").strip())


# ---------------------------------------------------------------------------
# 2. Fail-closed behaviour: blocked / gated / unresolvable routes and missing
#    native binaries must never fall through to OpenRouter billing.
# ---------------------------------------------------------------------------

class TestFailoverTakeoverFailsClosed(_FailoverTestBase):

    def test_blocked_native_route_raises_and_spawns_nothing(self):
        self._set_routes({"codex-gpt": {
            "transport": "openrouter_ccr", "blocked": True,
            "reason": "codex CLI is not authenticated",
        }})
        with self.assertRaises(RuntimeError) as ctx:
            _server._spawn_failover_takeover(
                "codex-gpt", str(self.cwd), "Takeover", "Resume the work",
            )
        self.assertIn("codex CLI is not authenticated", str(ctx.exception))
        self.spawn_codex.assert_not_called()
        self.spawn_agy.assert_not_called()
        self.launch_worker.assert_not_called()
        self.warm_send.assert_not_called()
        # No ghost "running" meta is left behind.
        self.assertEqual(list(self.runs_dir.glob("*.meta.json")), [])

    def test_confirmation_required_route_fails_closed(self):
        self._set_routes({"antigravity-pro": {
            "transport": "agy_cli", "requires_confirmation": True,
            "warning": "agy needs interactive approval first",
        }})
        with self.assertRaises(RuntimeError) as ctx:
            _server._spawn_failover_takeover(
                "antigravity-pro", str(self.cwd), "Takeover", "Resume the work",
            )
        self.assertIn("agy needs interactive approval first", str(ctx.exception))
        self.spawn_agy.assert_not_called()
        self.launch_worker.assert_not_called()
        self.warm_send.assert_not_called()

    def test_unresolvable_route_for_native_model_raises(self):
        self._set_routes({})
        with self.assertRaises(RuntimeError) as ctx:
            _server._spawn_failover_takeover(
                "codex-gpt", str(self.cwd), "Takeover", "Resume the work",
            )
        self.assertIn("no safe execution route", str(ctx.exception))
        self.launch_worker.assert_not_called()
        self.warm_send.assert_not_called()

    def test_missing_codex_binary_fails_closed_and_leaves_no_ghost_meta(self):
        self._set_routes({"codex-gpt": {"transport": "codex_cli"}})
        self.spawn_codex.side_effect = OSError("codex CLI is not installed")
        with self.assertRaises(OSError):
            _server._spawn_failover_takeover(
                "codex-gpt", str(self.cwd), "Takeover", "Resume the work",
            )
        self.launch_worker.assert_not_called()
        self.warm_send.assert_not_called()
        self.assertEqual(list(self.runs_dir.glob("*.meta.json")), [])

    def test_missing_agy_binary_fails_closed_and_leaves_no_ghost_meta(self):
        self._set_routes({"antigravity-pro": {"transport": "agy_cli"}})
        self.spawn_agy.side_effect = OSError("agy CLI is not installed")
        with self.assertRaises(OSError):
            _server._spawn_failover_takeover(
                "antigravity-pro", str(self.cwd), "Takeover", "Resume the work",
            )
        self.launch_worker.assert_not_called()
        self.warm_send.assert_not_called()
        self.assertEqual(list(self.runs_dir.glob("*.meta.json")), [])

    def test_blocked_non_native_cloud_model_keeps_the_legacy_worker(self):
        # Documented carve-out: the openrouter family (glm/deepseek) is a
        # genuine cloud fallback, not a native-CLI model, so a momentarily
        # blocked route keeps the legacy cold worker instead of hard-failing.
        self._set_routes({"glm": {
            "transport": "openrouter_ccr", "blocked": True, "reason": "CCR gateway down",
        }})
        run_id = _server._spawn_failover_takeover(
            "glm", str(self.cwd), "Takeover", "Resume the work",
        )
        self.launch_worker.assert_called_once()
        args = self.launch_worker.call_args.args
        self.assertEqual(args[0], "glm")
        self.assertEqual(args[3], run_id)
        task_text = pathlib.Path(args[5]).read_text(encoding="utf-8")
        # wp-4y0.48 PR2b B3: the cold-worker task file carries the block too.
        self.assertTrue(task_text.startswith(_bootstrap_contract.BLOCK_MARKER))
        self.assertEqual(task_text.count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
        self.assertIn("Resume the work", task_text)
        self.spawn_codex.assert_not_called()
        self.spawn_agy.assert_not_called()
        self.warm_send.assert_not_called()

    def test_explicit_openrouter_route_for_codex_family_uses_the_legacy_worker(self):
        # warn_and_openrouter-style policy: an explicitly sanctioned
        # openrouter_ccr route for a codex-family model rides the worker.
        self._set_routes({"codex-gpt": {"transport": "openrouter_ccr"}})
        _server._spawn_failover_takeover(
            "codex-gpt", str(self.cwd), "Takeover", "Resume the work",
        )
        self.launch_worker.assert_called_once()
        self.assertEqual(self.launch_worker.call_args.args[0], "codex-gpt")
        self.spawn_codex.assert_not_called()

    def test_local_http_route_uses_the_legacy_worker(self):
        self._set_routes({"local-basalt": {"transport": "local_http"}})
        _server._spawn_failover_takeover(
            "local-basalt", str(self.cwd), "Takeover", "Resume the work",
        )
        self.launch_worker.assert_called_once()
        self.spawn_codex.assert_not_called()
        self.spawn_agy.assert_not_called()


# ---------------------------------------------------------------------------
# 3. Multi-project auto-failover sweep + _trigger_pack_failover wiring.
# ---------------------------------------------------------------------------

class TestProjectFailoverSweep(_FailoverTestBase):

    def test_sweep_rotates_eligible_projects_and_hands_off_their_lead_alphas(self):
        pid_a, primary_a = self._seed_project("EligibleApp")
        pid_b, _ = self._seed_project("VaultApp", human_only=True)
        pid_c, _ = self._seed_project("SingleApp", mode="single")
        self._set_routes({"codex-gpt": {"transport": "codex_cli"}})
        with mock.patch.object(_server, "_resolve_project_alpha_model", return_value="codex-gpt"), \
             mock.patch.object(_server._council, "find_alpha",
                               return_value={"handle": "wolfe", "name": "Wolfe"}):
            records = _server._sweep_project_failovers(
                reason="Neon 7d at 96%", brief_text="GLOBAL BRIEF",
                fallback_cwd=str(self.cwd),
            )

        # Exactly one project rotated: the eligible one.
        recs = [r for r in records if r.get("project_id") == pid_a]
        self.assertEqual(len(recs), 1, records)
        rec = recs[0]
        self.assertEqual(rec["from_pack_id"], primary_a)
        self.assertEqual(rec["to_pack_id"], "pack_claude")
        self.assertTrue(str(rec["handoff_session_id"] or "").startswith("harness:"))
        self.assertEqual(rec["handoff_model"], "codex-gpt")
        self.assertNotIn(rec["project_id"], [pid_b, pid_c])
        self.assertFalse([r for r in records if r.get("project_id") in (pid_b, pid_c)])

        # The rotation persisted: standby promoted, old primary drained.
        state = _projects.load_projects_state()
        proj_a = next(p for p in state["projects"] if p["id"] == pid_a)
        self.assertEqual(proj_a["primary_pack_id"], "pack_claude")
        pack_a = next(p for p in proj_a["packs"] if p["id"] == "pack_claude")
        self.assertEqual(pack_a["state"], "active")
        # human_only and single-mode projects were untouched.
        proj_b = next(p for p in state["projects"] if p["id"] == pid_b)
        self.assertEqual(proj_b["primary_pack_id"] != "pack_claude" or
                         next(p for p in proj_b["packs"] if p["id"] == "pack_claude")["state"] != "active",
                         True)
        # Audit event written by the engine.
        audit = self.pdir / pid_a / "pack-events.jsonl"
        self.assertTrue(audit.is_file())
        events = [json.loads(line) for line in
                  audit.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(events[-1]["trigger"], "auto_failover")
        self.assertEqual(events[-1]["actor"], "quota_failover_engine")
        self.assertEqual(events[-1]["to_pack_id"], "pack_claude")

        # The handoff thread spawned on the codex native transport with the
        # project context seeded into its meta.
        self.spawn_codex.assert_called_once()
        kw = self.spawn_codex.call_args.kwargs
        self.assertEqual(kw["model"], "codex-gpt")
        self.assertEqual(kw["cwd"], str(self.cwd))
        self.assertIn("[WolfeDen Project Failover Handoff]", kw["prompt_text"])
        self.assertIn("GLOBAL BRIEF", kw["prompt_text"])
        handoff_run = rec["handoff_session_id"].split(":", 1)[1]
        meta = self._meta(handoff_run)
        self.assertEqual(meta["project_id"], pid_a)
        self.assertEqual(meta["alpha_handle"], "wolfe")
        self.assertEqual(meta["transport"], "codex_cli")
        self.launch_worker.assert_not_called()

    def test_sweep_isolates_per_project_failures(self):
        pid_a, _ = self._seed_project("EligibleApp")
        pid_bad, _ = self._seed_project("BadApp")
        self._set_routes({"codex-gpt": {"transport": "codex_cli"}})
        calls = {"n": 0}
        real_maybe = _projects.maybe_auto_failover_project

        def _flaky(pid, **kwargs):
            calls["n"] += 1
            if pid == pid_bad:
                # Simulate an engine failure for one project only.
                raise RuntimeError("projects state corrupt")
            return real_maybe(pid, **kwargs)

        with mock.patch.object(_projects, "maybe_auto_failover_project", side_effect=_flaky), \
             mock.patch.object(_server, "_resolve_project_alpha_model", return_value="codex-gpt"), \
             mock.patch.object(_server._council, "find_alpha",
                               return_value={"handle": "wolfe", "name": "Wolfe"}):
            records = _server._sweep_project_failovers(
                reason="quota", brief_text="BRIEF", fallback_cwd=str(self.cwd),
            )
        rec_a = [r for r in records if r.get("project_id") == pid_a]
        rec_bad = [r for r in records if r.get("project_id") == pid_bad]
        self.assertEqual(len(rec_a), 1)
        self.assertEqual(len(rec_bad), 1)
        self.assertIn("projects state corrupt", rec_bad[0].get("error", ""))
        self.assertTrue(str(rec_a[0]["handoff_session_id"] or "").startswith("harness:"))


class TestTriggerPackFailoverWiring(_FailoverTestBase):
    """``_trigger_pack_failover`` records project + Den Lead failovers."""

    def _profiles_state(self, policy=None, active="pack-neon"):
        return {
            "profiles": [
                {"id": "pack-neon", "name": "Neon",
                 "slots": {"alpha": "antigravity-pro"}},
                {"id": "pack-codex", "name": "Codex",
                 "slots": {"alpha": "codex-gpt"}},
            ],
            "active_profile_id": active,
            "failover_policy": dict(policy or {}),
        }

    def _next_pack(self):
        return {"id": "pack-codex", "name": "Codex", "slots": {"alpha": "codex-gpt"}}

    def _trigger(self, profiles_state, next_pack, *, sg=None, sweep=None,
                 den_lead=None):
        sweep_rec = sweep if sweep is not None else []
        with mock.patch.object(_providers, "load_profiles_state",
                               return_value=profiles_state), \
             mock.patch.object(_providers, "next_failover_pack", return_value=next_pack), \
             mock.patch.object(_providers, "set_active_profile") as m_active, \
             mock.patch.object(_providers, "update_failover_policy",
                               side_effect=lambda payload: dict(payload or {})) as m_pol, \
             mock.patch.object(_server, "_build_pack_quota_context",
                               return_value=({}, sg or {}, {})), \
             mock.patch.object(_server, "_find_best_source_session",
                               return_value=(None, None, None)), \
             mock.patch.object(_server, "_resolve_target_alpha",
                               return_value={"name": "Codex Alpha", "handle": "codex-lead"}), \
             mock.patch.object(_server, "_spawn_failover_takeover",
                               return_value="fo-run-1") as m_spawn, \
             mock.patch.object(_server, "_sweep_project_failovers",
                               return_value=sweep_rec) as m_sweep:
            res = _server._trigger_pack_failover(reason="Neon 7d at 96%")
        return res, {"active": m_active, "pol": m_pol, "spawn": m_spawn,
                     "sweep": m_sweep}

    def test_next_pack_records_project_failovers_and_den_lead_rotation(self):
        _write_json(self.runs_dir / "den-old.meta.json", {
            "run_id": "den-old", "label": "Den Lead", "status": "running",
            "cwd": str(self.cwd), "session_id": "harness:den-old",
        })
        sg = {"priority_chain": [{"pack_id": "pack-neon", "platform": "neon"}]}
        sweep_rec = [{"project_id": "proj-a", "to_pack_id": "pack_claude",
                      "handoff_session_id": "harness:fo-run-1"}]
        with mock.patch.object(_projects, "load_den_lead", return_value={
                "alpha_handle": "@den-lead", "thread_id": "harness:den-old",
                "model_stack_id": "pack-neon"}), \
             mock.patch.object(_projects, "update_den_lead") as m_den:
            res, mocks = self._trigger(
                self._profiles_state(), self._next_pack(), sg=sg,
                sweep=sweep_rec,
            )
        self.assertEqual(mocks["sweep"].call_count, 1)
        self.assertEqual(mocks["spawn"].call_count, 2)  # pack Alpha + Den Lead
        # Second spawn is the Den Lead rotation.
        den_kw = mocks["spawn"].call_args_list[1].kwargs
        self.assertEqual(mocks["spawn"].call_args_list[1].args[0], "codex-gpt")
        self.assertEqual(den_kw.get("role"), "den_lead")
        self.assertEqual(den_kw.get("alpha_handle"), "den-lead")
        # den-lead.json re-bound atomically.
        m_den.assert_called_once()
        self.assertEqual(m_den.call_args.args[0], {
            "model_stack_id": "pack-codex", "thread_id": "harness:fo-run-1",
        })
        # Old Den Lead thread marked rotated.
        old_meta = self._meta("den-old")
        self.assertEqual(old_meta["rotated_to"], "harness:fo-run-1")
        self.assertEqual(old_meta["rotation_reason"], "den_lead_failover")
        # Active profile switched.
        mocks["active"].assert_called_once_with(profile_id="pack-codex")
        # The failover record carries both sweeps.
        rec = mocks["pol"].call_args.args[0]["active_failover"]
        self.assertEqual(rec["action"], "next_pack")
        self.assertEqual(rec["to_profile_id"], "pack-codex")
        self.assertEqual(rec["project_failovers"], sweep_rec)
        self.assertEqual(rec["den_lead_failover"]["to_model_stack_id"], "pack-codex")
        self.assertEqual(rec["den_lead_failover"]["target_model"], "codex-gpt")
        self.assertEqual(res["handoff_session_id"], "harness:fo-run-1")

    def test_continue_api_fallback_never_reuses_an_exhausted_platform(self):
        sg = {"priority_chain": [{"pack_id": "pack-neon", "platform": "antigravity"}]}
        policy = {"exhaustion_action": "continue_api",
                  "api_fallback_model": "antigravity-pro"}
        res, mocks = self._trigger(
            self._profiles_state(policy), None, sg=sg,
        )
        # antigravity is exhausted, so the safe resolver must pick qwen4.
        mocks["spawn"].assert_called_once()
        self.assertEqual(mocks["spawn"].call_args.args[0], "qwen4")
        rec = mocks["pol"].call_args.args[0]["active_failover"]
        self.assertEqual(rec["action"], "continue_api")
        self.assertEqual(rec["target_model"], "qwen4")
        self.assertEqual(rec["to_profile_name"], "Cloud API (qwen4)")
        self.assertEqual(rec["project_failovers"], [])
        self.assertNotIn("den_lead_failover", rec)
        self.assertTrue(res.get("ok"))

    def test_handoff_and_stop_records_the_pause_without_spawning(self):
        res, mocks = self._trigger(self._profiles_state(), None)
        mocks["spawn"].assert_not_called()
        self.assertTrue(res.get("paused"))
        rec = mocks["pol"].call_args.args[0]["active_failover"]
        self.assertEqual(rec["action"], "handoff_and_stop")
        self.assertTrue(rec["exhausted"])
        self.assertEqual(rec["project_failovers"], [])


# ---------------------------------------------------------------------------
# 4. Den Lead rotation unit behaviour.
# ---------------------------------------------------------------------------

class TestDenLeadRotation(_FailoverTestBase):

    NEXT = {"id": "pack-codex", "name": "Codex", "slots": {"alpha": "codex-gpt"}}

    def _seed_den_lead(self, stack="pack-neon", thread="harness:den-old"):
        _projects.update_den_lead({
            "alpha_handle": "@den-lead", "thread_id": thread,
            "model_stack_id": stack,
        })
        if thread.startswith("harness:"):
            _write_json(self.runs_dir / ("%s.meta.json" % thread.split(":", 1)[1]), {
                "run_id": thread.split(":", 1)[1], "label": "Den Lead",
                "status": "running", "cwd": str(self.cwd),
                "session_id": thread,
            })

    def test_rotation_rebinds_den_lead_and_marks_the_old_thread(self):
        self._seed_den_lead()
        with mock.patch.object(_server, "_spawn_failover_takeover",
                               return_value="den-run-9") as m_spawn:
            rec = _server._rotate_den_lead_on_failover(
                cur_id="pack-neon", cur_platform="neon", next_pack=self.NEXT,
                reason="Neon 7d at 96%", brief_text="GLOBAL BRIEF",
            )
        self.assertIsNotNone(rec)
        self.assertEqual(rec["from_model_stack_id"], "pack-neon")
        self.assertEqual(rec["to_model_stack_id"], "pack-codex")
        self.assertEqual(rec["target_model"], "codex-gpt")
        self.assertEqual(rec["handoff_session_id"], "harness:den-run-9")
        self.assertEqual(rec["alpha_handle"], "den-lead")
        m_spawn.assert_called_once()
        self.assertEqual(m_spawn.call_args.args[0], "codex-gpt")
        self.assertEqual(m_spawn.call_args.args[1], str(self.cwd))
        self.assertIn("[WolfeDen Den Lead Failover Rotation]", m_spawn.call_args.args[3])
        self.assertEqual(m_spawn.call_args.kwargs["role"], "den_lead")
        # den-lead.json re-bound atomically to the new thread + stack.
        dl = _projects.load_den_lead()
        self.assertEqual(dl["model_stack_id"], "pack-codex")
        self.assertEqual(dl["thread_id"], "harness:den-run-9")
        # Old thread marked rotated.
        old = self._meta("den-old")
        self.assertEqual(old["rotated_to"], "harness:den-run-9")
        self.assertEqual(old["rotation_reason"], "den_lead_failover")

    def test_rotation_skips_when_no_den_lead_is_configured(self):
        with mock.patch.object(_server, "_spawn_failover_takeover") as m_spawn:
            rec = _server._rotate_den_lead_on_failover(
                cur_id="pack-neon", cur_platform="neon", next_pack=self.NEXT,
                reason="quota",
            )
        self.assertIsNone(rec)
        m_spawn.assert_not_called()

    def test_rotation_skips_a_den_lead_on_a_different_stack(self):
        self._seed_den_lead(stack="pack-claude")
        with mock.patch.object(_server, "_spawn_failover_takeover") as m_spawn:
            rec = _server._rotate_den_lead_on_failover(
                cur_id="pack-neon", cur_platform="neon", next_pack=self.NEXT,
                reason="quota",
            )
        self.assertIsNone(rec)
        m_spawn.assert_not_called()
        dl = _projects.load_den_lead()
        self.assertEqual(dl["model_stack_id"], "pack-claude")

    def test_rotation_skips_when_the_den_lead_already_runs_the_next_stack(self):
        self._seed_den_lead(stack="pack-codex")
        with mock.patch.object(_server, "_spawn_failover_takeover") as m_spawn:
            rec = _server._rotate_den_lead_on_failover(
                cur_id="pack-neon", cur_platform="neon", next_pack=self.NEXT,
                reason="quota",
            )
        self.assertIsNone(rec)
        m_spawn.assert_not_called()

    def test_rotation_swallows_a_spawn_failure(self):
        self._seed_den_lead()
        with mock.patch.object(_server, "_spawn_failover_takeover",
                               side_effect=RuntimeError("route blocked")):
            rec = _server._rotate_den_lead_on_failover(
                cur_id="pack-neon", cur_platform="neon", next_pack=self.NEXT,
                reason="quota",
            )
        self.assertIsNone(rec)
        # The binding is left untouched when the takeover could not spawn.
        dl = _projects.load_den_lead()
        self.assertEqual(dl["model_stack_id"], "pack-neon")
        self.assertEqual(dl["thread_id"], "harness:den-old")

    def test_rotation_falls_back_to_the_global_brief_for_an_unknown_thread(self):
        self._seed_den_lead(thread="not-a-session")
        with mock.patch.object(_server, "_spawn_failover_takeover",
                               return_value="den-run-9"):
            rec = _server._rotate_den_lead_on_failover(
                cur_id="pack-neon", cur_platform="neon", next_pack=self.NEXT,
                reason="quota", brief_text="GLOBAL BRIEF",
            )
        self.assertIsNotNone(rec)
        dl = _projects.load_den_lead()
        self.assertEqual(dl["thread_id"], "harness:den-run-9")


# ---------------------------------------------------------------------------
# 4b. wp-4y0.48 PR2b B3: the canonical bootstrap block rides the ACTUAL final
#     transport prompt of every takeover/failover/failback route.
# ---------------------------------------------------------------------------


class TestFailoverTakeoverBootstrap(_FailoverTestBase):
    """wp-4y0.48 PR2b B3: the takeover/failover/failback prompt integration.

    Each test drives the real ``_spawn_failover_takeover`` (or a real call
    site above it) and captures the prompt at the provider boundary -- warm-pool
    send, native codex spawn kwargs or the cold-worker task file -- then asserts
    the block leads with the successor seat's OWN role/project header, carries
    exactly one session-init reminder, keeps the handoff text verbatim
    underneath, resolves the route exactly once (no paid fallback) and wakes no
    other transport. Every state path stays inside the harness sandbox.
    """

    def _assert_takeover_prompt(self, prompt, *, role, project="", tail=None):
        self.assertTrue(prompt.startswith(_bootstrap_contract.BLOCK_MARKER), prompt[:80])
        self.assertIn(
            "Bootstrap contract v1 | role: %s | project: %s" % (role, project or "(none)"),
            prompt,
        )
        self.assertIn("Durable manifest: beads=", prompt)
        self.assertIn("Critical checklist (role: %s):" % role, prompt)
        self.assertEqual(prompt.count(_prompt_reminders.REMINDER_MARKER), 1)
        self.assertEqual(prompt.count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
        self.assertNotIn("[Session Context]", prompt)
        if tail is not None:
            self.assertTrue(prompt.endswith(tail), prompt[-80:])

    def test_codex_takeover_final_prompt_carries_the_block(self):
        self._set_routes({"codex-gpt": {"transport": "codex_cli", "billing_source": "plan"}})
        run_id = _server._spawn_failover_takeover(
            "codex-gpt", str(self.cwd), "Takeover", "Resume the work", project_id="proj-x",
        )
        self.spawn_codex.assert_called_once()
        self.launch_worker.assert_not_called()
        self.warm_send.assert_not_called()
        self.spawn_agy.assert_not_called()
        # One route resolution only: the bootstrap never re-resolves a route
        # or spills over to a paid fallback.
        self.route.assert_called_once()
        prompt = self.spawn_codex.call_args.kwargs["prompt_text"]
        self._assert_takeover_prompt(prompt, role="alpha", project="proj-x",
                                     tail="Resume the work")
        # The successor seat's fresh thread id fences the durable manifest:
        # no decision ever rides from another thread or project.
        self.assertIn("Durable manifest: beads=0 commitments=0 decisions=0", prompt)
        self.assertEqual(self._meta(run_id)["project_id"], "proj-x")

    def test_claude_warm_takeover_final_prompt_carries_the_block(self):
        run_id = _server._spawn_failover_takeover(
            "claude-opus", str(self.cwd), "Takeover", "Resume the work",
        )
        self.warm_send.assert_called_once()
        self.launch_worker.assert_not_called()
        self.spawn_codex.assert_not_called()
        self.spawn_agy.assert_not_called()
        # The claude carve-out resolves no route at all.
        self.route.assert_not_called()
        self._assert_takeover_prompt(
            self.warm_send.call_args.kwargs["prompt_text"], role="alpha",
            tail="Resume the work",
        )
        self.assertEqual(self.warm_send.call_args.kwargs["session_key"], "harness:%s" % run_id)

    def test_cold_worker_takeover_task_file_carries_the_block(self):
        self._set_routes({"glm": {"transport": "openrouter_ccr"}})
        run_id = _server._spawn_failover_takeover(
            "glm", str(self.cwd), "Takeover", "Resume the work",
        )
        self.launch_worker.assert_called_once()
        self.spawn_codex.assert_not_called()
        self.spawn_agy.assert_not_called()
        self.warm_send.assert_not_called()
        args = self.launch_worker.call_args.args
        self.assertEqual(args[0], "glm")
        self.assertEqual(args[3], run_id)
        task_text = pathlib.Path(args[5]).read_text(encoding="utf-8")
        self._assert_takeover_prompt(task_text, role="alpha", tail="Resume the work")

    def test_project_failover_handoff_reminder_dedupes_under_the_block(self):
        # wp-4y0.46 appends the shared session-init reminder to the handoff
        # prompt; the B3 block must not duplicate it -- exactly one complete
        # reminder survives, and the handoff text rides verbatim underneath.
        self._set_routes({"codex-gpt": {"transport": "codex_cli"}})
        proj = {
            "id": "proj-ho", "name": "Hearthworks", "root_cwd": str(self.cwd),
            "lead_alpha_handle": "wolfe",
            "packs": [{"id": "pack_claude", "name": "Claude", "slug": "claude",
                       "lead_alpha_handle": "wolfe", "model_stack_id": "claude"}],
        }
        evt = {"to_pack_id": "pack_claude", "from_pack_id": "pack_neon",
               "to_lead_alpha_handle": "wolfe"}
        with mock.patch.object(_server._council, "find_alpha",
                               return_value={"handle": "wolfe", "name": "Wolfe"}), \
             mock.patch.object(_server, "_resolve_project_alpha_model", return_value="codex-gpt"):
            sid, model = _server._spawn_project_failover_handoff(
                proj, evt, reason="quota 7d cap", brief_text="GLOBAL BRIEF",
                fallback_cwd=str(self.cwd),
            )
        self.assertEqual(model, "codex-gpt")
        self.assertTrue(str(sid).startswith("harness:fo-run-"))
        self.spawn_codex.assert_called_once()
        self.launch_worker.assert_not_called()
        prompt = self.spawn_codex.call_args.kwargs["prompt_text"]
        self.assertTrue(prompt.startswith(_bootstrap_contract.BLOCK_MARKER), prompt[:80])
        self.assertIn("Bootstrap contract v1 | role: alpha | project: proj-ho", prompt)
        self.assertIn("[WolfeDen Project Failover Handoff]", prompt)
        self.assertIn("Reason: quota 7d cap", prompt)
        self.assertIn("GLOBAL BRIEF", prompt)
        self.assertEqual(prompt.count(_prompt_reminders.REMINDER_MARKER), 1)
        full = _bootstrap_contract.session_init_reminder().strip()
        self.assertEqual(prompt.count(full), 1)
        self.assertEqual(prompt.count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
        self.assertNotIn("[Session Context]", prompt)

    def test_den_lead_rotation_prompt_is_projectless_and_fenced(self):
        _projects.update_den_lead({
            "alpha_handle": "@den-lead", "thread_id": "harness:den-old",
            "model_stack_id": "pack-neon",
        })
        _write_json(self.runs_dir / "den-old.meta.json", {
            "run_id": "den-old", "label": "Den Lead", "status": "running",
            "cwd": str(self.cwd), "session_id": "harness:den-old",
        })
        self._set_routes({"codex-gpt": {"transport": "codex_cli"}})
        # No drafted brief to overlay, so the rotation prompt carries the
        # caller's brief_text verbatim underneath the bootstrap block.
        with mock.patch.object(_server, "_draft_handoff_brief", return_value={}):
            rec = _server._rotate_den_lead_on_failover(
                cur_id="pack-neon", cur_platform="neon",
                next_pack={"id": "pack-codex", "name": "Codex", "slots": {"alpha": "codex-gpt"}},
                reason="Neon 7d at 96%", brief_text="GLOBAL BRIEF",
            )
        self.assertIsNotNone(rec)
        self.spawn_codex.assert_called_once()
        prompt = self.spawn_codex.call_args.kwargs["prompt_text"]
        self.assertTrue(prompt.startswith(_bootstrap_contract.BLOCK_MARKER), prompt[:80])
        # A projectless seat fails closed on every project-derived id.
        self.assertIn("Bootstrap contract v1 | role: den_lead | project: (none)", prompt)
        self.assertIn("Durable manifest: beads=0 commitments=0 decisions=0", prompt)
        self.assertIn("[WolfeDen Den Lead Failover Rotation]", prompt)
        self.assertIn("GLOBAL BRIEF", prompt)
        self.assertEqual(prompt.count(_prompt_reminders.REMINDER_MARKER), 1)
        self.assertEqual(prompt.count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
        # The rotation itself still completed: binding + old-thread mark.
        dl = _projects.load_den_lead()
        self.assertEqual(dl["model_stack_id"], "pack-codex")
        self.assertEqual(self._meta("den-old")["rotated_to"], "harness:fo-run-1")

    def test_failback_return_handoff_prompt_carries_the_block(self):
        profiles_state = {
            "profiles": [{"id": "pack-neon", "name": "Neon",
                          "slots": {"alpha": "antigravity-pro"}}],
            "active_profile_id": "pack-neon",
            "failover_policy": {"active_failover": {
                "handoff_session_id": "harness:fo-run-1",
            }},
        }
        with mock.patch.object(_providers, "load_profiles_state", return_value=profiles_state), \
             mock.patch.object(_providers, "first_enabled_pack",
                               return_value={"id": "pack-claude", "name": "Claude",
                                             "slots": {"alpha": "claude-opus"}}), \
             mock.patch.object(_providers, "set_active_profile"), \
             mock.patch.object(_providers, "update_failover_policy",
                               side_effect=lambda payload: dict(payload or {})), \
             mock.patch.object(_server, "_draft_handoff_brief",
                               return_value={"cwd": str(self.cwd),
                                             "draft_text": "Quota reset draft"}):
            res = _server._return_from_failover(handoff_back=True)
        self.assertTrue(str(res.get("handoff_session_id") or "").startswith("harness:fo-run-"))
        self.warm_send.assert_called_once()
        self.launch_worker.assert_not_called()
        self.spawn_codex.assert_not_called()
        self.spawn_agy.assert_not_called()
        prompt = self.warm_send.call_args.kwargs["prompt_text"]
        self._assert_takeover_prompt(prompt, role="alpha", tail="Quota reset draft")
        self.assertIn("[WolfeDen Return Handoff]", prompt)

    def test_pack_failover_next_pack_prompt_carries_the_block(self):
        profiles_state = {
            "profiles": [
                {"id": "pack-neon", "name": "Neon", "slots": {"alpha": "antigravity-pro"}},
                {"id": "pack-codex", "name": "Codex", "slots": {"alpha": "codex-gpt"}},
            ],
            "active_profile_id": "pack-neon",
            "failover_policy": {},
        }
        sg = {"priority_chain": [{"pack_id": "pack-neon", "platform": "neon"}]}
        self._set_routes({"codex-gpt": {"transport": "codex_cli"}})
        with mock.patch.object(_providers, "load_profiles_state", return_value=profiles_state), \
             mock.patch.object(_providers, "next_failover_pack",
                               return_value={"id": "pack-codex", "name": "Codex",
                                             "slots": {"alpha": "codex-gpt"}}), \
             mock.patch.object(_providers, "set_active_profile"), \
             mock.patch.object(_providers, "update_failover_policy",
                               side_effect=lambda payload: dict(payload or {})), \
             mock.patch.object(_server, "_build_pack_quota_context", return_value=({}, sg, {})), \
             mock.patch.object(_server, "_find_best_source_session",
                               return_value=(None, None, None)), \
             mock.patch.object(_server, "_resolve_target_alpha",
                               return_value={"name": "Codex Alpha", "handle": "codex-lead"}), \
             mock.patch.object(_server, "_sweep_project_failovers", return_value=[]):
            res = _server._trigger_pack_failover(reason="Neon 7d at 96%")
        self.assertTrue(res.get("ok"), res)
        self.spawn_codex.assert_called_once()
        prompt = self.spawn_codex.call_args.kwargs["prompt_text"]
        self.assertTrue(prompt.startswith(_bootstrap_contract.BLOCK_MARKER), prompt[:80])
        self.assertIn("Bootstrap contract v1 | role: alpha | project: (none)", prompt)
        self.assertIn("[WolfeDen Auto-Failover Takeover]", prompt)
        self.assertIn("Durable manifest: beads=0 commitments=0 decisions=0", prompt)
        self.assertEqual(prompt.count(_prompt_reminders.REMINDER_MARKER), 1)
        self.assertEqual(prompt.count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
        self.route.assert_called_once()

    def test_successor_never_inherits_foreign_thread_or_project_decisions(self):
        # The producer's exact project+thread+role fence, proven at the FINAL
        # transport prompt: the deterministic run id makes the successor's own
        # thread "harness:fo-run-1", so its own decision rides while a
        # sibling-thread and a foreign-project decision never do.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            ledger_path = pathlib.Path(tmp) / "ledger.jsonl"
            elsewhere = _task_ledger.record_commitment(
                title="Sibling thread decision", kind="decision_card",
                project_id="proj-x", thread_id="harness:sibling-shift",
                scope="routine", roles=["alpha"],
                card_key="sib:thread-decision", card_key_explicit=True,
                path=str(ledger_path),
            )
            other_project = _task_ledger.record_commitment(
                title="Other project decision", kind="decision_card",
                project_id="proj-other", thread_id="harness:fo-run-1",
                scope="routine", roles=["alpha"],
                card_key="x:project-decision", card_key_explicit=True,
                path=str(ledger_path),
            )
            own = _task_ledger.record_commitment(
                title="Own thread decision", kind="decision_card",
                project_id="proj-x", thread_id="harness:fo-run-1",
                scope="routine", roles=["alpha"],
                card_key="own:thread-decision", card_key_explicit=True,
                path=str(ledger_path),
            )
            rid = str(elsewhere.get("id") or "")
            oid = str(other_project.get("id") or "")
            own_id = str(own.get("id") or "")
            self.assertTrue(rid and oid and own_id, (rid, oid, own_id))
            with mock.patch.dict(os.environ,
                                 {"WOLFEPACK_TASK_LEDGER_PATH": str(ledger_path)}):
                _server._spawn_failover_takeover(
                    "claude-opus", str(self.cwd), "Takeover", "Resume the work",
                    project_id="proj-x", role="alpha",
                )
            self.warm_send.assert_called_once()
            prompt = self.warm_send.call_args.kwargs["prompt_text"]
            self.assertIn(own_id, prompt)
            self.assertIn("own:thread-decision", prompt)
            self.assertNotIn(rid, prompt)
            self.assertNotIn("sib:thread-decision", prompt)
            self.assertNotIn("Sibling thread decision", prompt)
            self.assertNotIn(oid, prompt)
            self.assertNotIn("x:project-decision", prompt)
            self.assertNotIn("Other project decision", prompt)
            self.assertIn("Durable manifest: beads=0 commitments=0 decisions=1", prompt)

    def test_production_hook_build_failure_keeps_delivery_and_reports_it(self):
        # wp-4y0.48 PR2b B3 owner correction: the production hook passes no
        # diagnostics list inside the server line budget, so an ACTUAL
        # build/render failure must still leave a bounded, content-free,
        # observable trace -- without ever changing the ordinary handoff.
        _tr._failover_bootstrap_events_emitted = 0
        with mock.patch.object(_tr, "build_launch_bootstrap_payload",
                               side_effect=RuntimeError("boom")):
            run_id = _server._spawn_failover_takeover(
                "claude-opus", str(self.cwd), "Takeover", "Resume the work",
            )
        self.assertTrue(run_id)
        # 1. Unchanged ordinary handoff delivery: the warm-pool prompt is
        #    byte-for-byte the pre-B3 shape -- standing rule + task, no block.
        self.warm_send.assert_called_once()
        prompt = self.warm_send.call_args.kwargs["prompt_text"]
        self.assertEqual(prompt, _server._ALPHA_STANDING_RULE_NOTICE + "\n\nResume the work")
        self.assertNotIn(_bootstrap_contract.BLOCK_MARKER, prompt)
        # 2. Observable failure: one bounded diagnostic event in the
        #    successor's own run log, with no prompt or identity content.
        events_path = self.runs_dir / ("%s.events.jsonl" % run_id)
        self.assertTrue(events_path.exists())
        raw = events_path.read_text(encoding="utf-8")
        lines = [x for x in raw.splitlines() if x.strip()]
        self.assertEqual(len(lines), 1)
        event = json.loads(lines[0])
        self.assertEqual(event["type"], "harness_failover_bootstrap")
        self.assertEqual(event["direction"], "diagnostic")
        self.assertEqual(event["reason"], "block_render_failed")
        self.assertEqual(event["error_type"], "RuntimeError")
        self.assertTrue(event["prompt_delivered_unchanged"])
        self.assertNotIn("Resume the work", raw)
        self.assertNotIn("harness:", raw)
        # No extra transport boundaries crossed: no paid fallback, no worker.
        self.route.assert_not_called()
        self.launch_worker.assert_not_called()
        self.spawn_codex.assert_not_called()
        self.spawn_agy.assert_not_called()

    def test_production_hook_reporting_failure_never_blocks_delivery(self):
        # Even when the reporting itself fails (run log unwritable), the
        # delivery is unchanged and nothing raises out of the hook.
        _tr._failover_bootstrap_events_emitted = 0
        with mock.patch.object(_tr, "build_launch_bootstrap_payload",
                               side_effect=RuntimeError("boom")), \
             mock.patch.object(_tr, "_append_event", side_effect=OSError("disk gone")):
            _server._spawn_failover_takeover(
                "claude-opus", str(self.cwd), "Takeover", "Resume the work",
            )
        self.warm_send.assert_called_once()
        prompt = self.warm_send.call_args.kwargs["prompt_text"]
        self.assertEqual(prompt, _server._ALPHA_STANDING_RULE_NOTICE + "\n\nResume the work")
        self.assertNotIn(_bootstrap_contract.BLOCK_MARKER, prompt)

    def test_config_disable_keeps_the_ordinary_handoff_prompt(self):
        # wp-4y0.48 PR2b B3 safe opt-out: config False leaves the takeover
        # prompt byte-for-byte the safe ordinary handoff -- no block, and no
        # legacy [Session Context] frame either (failover prompts never
        # carried one, so there is nothing to fall back to).
        with mock.patch.object(_server, "_read_wolfeden_config",
                               return_value={"session_context_injection_enabled": False}):
            _server._spawn_failover_takeover(
                "claude-opus", str(self.cwd), "Takeover", "Resume the work",
            )
        self.warm_send.assert_called_once()
        prompt = self.warm_send.call_args.kwargs["prompt_text"]
        self.assertEqual(prompt, _server._ALPHA_STANDING_RULE_NOTICE + "\n\nResume the work")
        self.assertNotIn(_bootstrap_contract.BLOCK_MARKER, prompt)
        self.assertNotIn("[Session Context]", prompt)


# ---------------------------------------------------------------------------
# 5. Provider defaults: codex reviewer slot + safe API fallback resolution.
# ---------------------------------------------------------------------------

class TestProvidersFailoverDefaults(unittest.TestCase):

    def test_codex_profile_reviewer_slot_is_local_basalt(self):
        codex_profile = next(
            p for p in _providers.DEFAULT_PROFILES if p.get("id") == "codex"
        )
        self.assertEqual(codex_profile["slots"]["reviewer"], "local-basalt")

    def test_default_api_fallback_model_is_qwen4(self):
        pol = _providers._normalize_failover_policy({})
        self.assertEqual(pol["api_fallback_model"], "qwen4")

    def test_resolve_safe_api_fallback_model_returns_the_default_when_safe(self):
        self.assertEqual(
            _providers.resolve_safe_api_fallback_model({}), "qwen4")
        self.assertEqual(
            _providers.resolve_safe_api_fallback_model(None), "qwen4")
        self.assertEqual(
            _providers.resolve_safe_api_fallback_model(
                {"api_fallback_model": "glm"}, exhausted_platforms=["antigravity"]),
            "glm",
        )

    def test_resolve_safe_api_fallback_model_never_loops_to_an_exhausted_platform(self):
        # antigravity exhausted: the configured antigravity-pro fallback would
        # loop straight back onto the drained platform -> first healthy chain
        # entry (qwen4) instead.
        self.assertEqual(
            _providers.resolve_safe_api_fallback_model(
                {"api_fallback_model": "antigravity-pro"},
                exhausted_platforms=["antigravity"],
            ),
            "qwen4",
        )
        # A codex-configured fallback with codex exhausted -> first healthy
        # chain entry (qwen4, openrouter family).
        self.assertEqual(
            _providers.resolve_safe_api_fallback_model(
                {"api_fallback_model": "codex-gpt"}, exhausted_platforms=["codex"]),
            "qwen4",
        )
        # The whole chain shares the openrouter family: when openrouter is
        # exhausted no chain entry is healthy, so the candidate stays the last
        # resort (no crash, no loop).
        self.assertEqual(
            _providers.resolve_safe_api_fallback_model(
                {}, exhausted_platforms=["openrouter"]),
            "qwen4",
        )
        # Everything exhausted: the candidate is the last resort, no crash.
        self.assertEqual(
            _providers.resolve_safe_api_fallback_model(
                {"api_fallback_model": "antigravity-pro"},
                exhausted_platforms=["antigravity", "local-vllm", "openrouter"],
            ),
            "antigravity-pro",
        )
        # Case/whitespace-insensitive platform matching.
        self.assertEqual(
            _providers.resolve_safe_api_fallback_model(
                {"api_fallback_model": "antigravity-pro"},
                exhausted_platforms=[" Antigravity "],
            ),
            "qwen4",
        )


class TestFailoverExhaustedPlatforms(_FailoverTestBase):

    def test_walks_profiles_in_priority_order_up_to_the_active_pack(self):
        state = {"profiles": [
            {"id": "pack-neon", "slots": {"alpha": "antigravity-pro"}},
            {"id": "pack-codex", "slots": {"alpha": "codex-gpt"}},
            {"id": "pack-claude", "slots": {"alpha": "claude-opus"}},
        ]}
        self.assertEqual(
            _server._failover_exhausted_platforms("pack-neon", state), ["antigravity"])
        self.assertEqual(
            _server._failover_exhausted_platforms("pack-codex", state),
            ["antigravity", "codex"])
        # Unknown active id: every configured pack counts as drained.
        self.assertEqual(
            _server._failover_exhausted_platforms("pack-missing", state),
            ["antigravity", "codex", "claude"])

    def test_empty_inputs(self):
        self.assertEqual(_server._failover_exhausted_platforms(None, {}), [])
        self.assertEqual(_server._failover_exhausted_platforms("x", {"profiles": []}), [])


if __name__ == "__main__":
    unittest.main()