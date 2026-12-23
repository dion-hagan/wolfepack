"""wp-bl9.4: server-side failover sweep, reactive hook & #ops-pulse — hermetic tests.

Covers:

  A. ``is_usage_limit_error_text``: provider usage-limit / 5h-cap detection
     (true cases + false cases that must NOT trigger a failover).
  B. ``format_failover_handoff_note``: byte-compatible base message + the
     interrupted-threads appendix (cap and "+N more").
  C. ``find_interrupted_pack_threads``: pack attribution, status filtering,
     archived/rotated exclusion.
  D. ``post_failover_ops_pulse_event`` / ``post_failover_blocked_pulse_event``:
     real #ops-pulse writes into the temp-dir project channel + dedup.
  E. ``sweep_non_primary_exhausted_projects`` / ``schedule_non_primary_platform_sweep``:
     a project fails over when ITS primary platform is exhausted even though
     the global active profile is healthy/below threshold; recovery sweep for
     non-auto projects; ``human_only`` / single-pack immutability; debounce.
  F. ``handle_harness_usage_limit_failure`` / ``schedule_reactive_usage_limit_failover``:
     failover with interrupted threads, 30s per-project debounce, blocked-event
     path when the engine refuses, gating on error text.
  G. Server wiring: module import, ``_build_pack_quota_context`` reset
     propagation, ``_wake_failover_lead_alpha`` interrupted threads,
     ``_enrich_projects_with_quotas_uncached`` delegation (failover + recovery),
     and the live-mode ``_compute_spend_guard`` sweep hook end to end.

Every disk fixture lives in a per-test ``tempfile.TemporaryDirectory`` with
``_projects.PROJECTS_PATH`` / ``PROJECTS_DIR`` patched onto it; live
``~/.wolfepack`` / ``~/.claude`` state is never read or mutated.
"""

from __future__ import annotations

import contextlib
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

# Deterministic inside agent shells (WolfeDen injects this env var).
os.environ.pop("WOLFEDEN_THREAD_ID", None)

import channels as _channels  # noqa: E402
import pack_failover as _pf  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

from tests.test_priority_pack_low_spend import (  # noqa: E402
    _PACK_CLAUDE,
    _PACK_NEON,
    _agy_quota,
    _claude_quota,
    _codex_unavailable,
    _profiles_state,
    _reset_server_caches,
    _write_json,
)
from tests.test_wp_bl9_4_failover_core import (  # noqa: E402
    FUTURE_ISO,
    NOW_ISO,
    _DiskMixin,
    _pack,
    _project,
    _quota,
)


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


class _FakeSrv:
    """Minimal stand-in for the server module surface pack_failover touches."""

    def __init__(self, *, spend_guard=None, quota_ctx=None, sessions=None):
        self.spend_guard = spend_guard if isinstance(spend_guard, dict) else {}
        self.quota_ctx = quota_ctx
        self._sessions = list(sessions or [])
        self.wake_calls: list = []
        self.invalidate_calls = 0
        self.compute_calls = 0

    def _build_pack_quota_context(self, *, spend_guard=None, allow_stale=True):
        if self.quota_ctx is not None:
            return self.quota_ctx
        sg = spend_guard if isinstance(spend_guard, dict) and spend_guard else self.spend_guard
        return {}, sg, {}

    def _wake_failover_lead_alpha(self, proj, evt, *, wake_if_offline=False, interrupted_threads=None):
        self.wake_calls.append(
            {
                "proj": proj,
                "evt": evt,
                "wake_if_offline": wake_if_offline,
                "interrupted": interrupted_threads,
            }
        )
        return True, "notified_live"

    def _list_sessions_readonly(self):
        return list(self._sessions)

    def _invalidate_spend_guard_cache(self):
        self.invalidate_calls += 1

    def _compute_spend_guard(self, **kw):
        self.compute_calls += 1
        return dict(self.spend_guard)


@contextlib.contextmanager
def _capture_spawns(run=True):
    """Patch ``_spawn_daemon``; record (target, kwargs) and optionally run inline."""
    spawns: list = []

    def fake_spawn(target, args=(), kwargs=None):
        spawns.append((target, kwargs or {}))
        if run:
            target(**(kwargs or {}))
        return None

    with mock.patch.object(_pf, "_spawn_daemon", fake_spawn):
        yield spawns


class _SrvDiskMixin(_DiskMixin):
    """Disk fixture with ``_projects`` path patching + debounce reset."""

    def setUp(self) -> None:
        super().setUp()
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir))
        _pf.reset_debounce_state()

    def tearDown(self) -> None:
        _pf.reset_debounce_state()
        super().tearDown()

    def _create_proj(self, packs, *, primary="pack_neon", mode="failover", auto_failover=True,
                     threshold=90, cooldown=None, delegation="beta_delegated") -> dict:
        policy = {
            "mode": mode,
            "auto_failover": auto_failover,
            "failover_quota_pct": threshold,
            "routing": "priority_or_label",
        }
        if cooldown is not None:
            policy["failover_cooldown_seconds"] = cooldown
        proj, _state = _projects.create_project(
            {
                "name": "Failover App",
                "slug": "failover-app",
                "model_stack_id": "neon",
                "lead_alpha_handle": "",
                "lead_thread_id": "",
                "primary_pack_id": primary,
                "pack_policy": policy,
                "packs": packs,
                "permission_delegation": {"mode": delegation},
            },
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        return proj

    def _pulse_messages(self, pid) -> list:
        res = _channels.list_messages(pid, _pf.OPS_PULSE_CHANNEL, projects_dir=self.projects_dir)
        return res.get("messages") or []


def _two_pack_claude_primary():
    """pack_claude (platform claude) active primary + pack_neon healthy standby."""
    return [
        _pack("pack_claude", "claude", "active", 1, lead="torin"),
        _pack("pack_neon", "neon", "standby", 2, lead="pup-n"),
    ]


def _evt(pid="proj_fo", *, from_pack="pack_claude", to_pack="pack_neon", to_slug="neon",
         reason="quota 5h cap hit", event_id="evt_x1"):
    return {
        "id": event_id,
        "event": "pack_failover",
        "project_id": pid,
        "from_pack_id": from_pack,
        "to_pack_id": to_pack,
        "to_pack_slug": to_slug,
        "reason": reason,
        "actor": "quota_failover_engine",
        "trigger": "auto_failover",
        "timestamp": NOW_ISO,
    }


# ---------------------------------------------------------------------------
# A. Usage-limit error detection.
# ---------------------------------------------------------------------------


class TestUsageLimitDetection(unittest.TestCase):
    def test_limit_errors_detected(self):
        for text in (
            "You've reached your usage limit",
            "Error: 5-hour limit reached",
            "5h limit hit",
            "5 hour limit exceeded",
            "weekly limit reached",
            "Rate limit reached, try again later",
            "You hit your daily limit",
            "hit your usage limit",
            "quota exceeded for this window",
            "Quota exhausted",
            "resource_exhausted",
            "429 insufficient quota",
            "limit reached — try again in 30m",
        ):
            with self.subTest(text=text):
                self.assertTrue(_pf.is_usage_limit_error_text(text))

    def test_other_errors_not_treated_as_limits(self):
        for text in (
            "",
            "   ",
            "syntax error in module foo",
            "request timed out",
            "500 internal server error",
            "auth expired, please re-login",
            "connection reset by peer",
            "429 too many requests",
        ):
            with self.subTest(text=text):
                self.assertFalse(_pf.is_usage_limit_error_text(text))

    def test_non_string_and_empty_inputs(self):
        for val in (None, 123, 45.6, ["usage limit"], {"usage limit": 1}, b"usage limit"):
            with self.subTest(val=val):
                self.assertFalse(_pf.is_usage_limit_error_text(val))


# ---------------------------------------------------------------------------
# B. Handoff note formatting.
# ---------------------------------------------------------------------------


class TestFormatHandoffNote(unittest.TestCase):
    def _proj_evt(self):
        proj = _project(
            [
                _pack("pack_neon", "neon", "draining", 1, lead="torin"),
                _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
            ]
        )
        evt = {
            "project_id": "proj_fo",
            "from_pack_id": "pack_neon",
            "to_pack_id": "pack_beta",
            "to_pack_slug": "beta",
            "reason": "quota 5h cap hit",
        }
        return proj, evt

    def test_base_message_parity_without_threads(self):
        proj, evt = self._proj_evt()
        note = _pf.format_failover_handoff_note(proj, evt)
        # wp-4y0.46: the base first line stays byte-compatible; the shared
        # session-init reminder is appended below it, never mixed in.
        self.assertTrue(
            note.startswith(
                "[Pack Failover] Project Failover Project failed over to pack beta. "
                "Reason: quota 5h cap hit"
            ),
            note,
        )
        self.assertEqual(note.count("[Session Init Reminder]"), 1, note)
        self.assertEqual(_pf.format_failover_handoff_note(proj, evt, interrupted_threads=[]), note)

    def test_interrupted_threads_appendix(self):
        proj, evt = self._proj_evt()
        note = _pf.format_failover_handoff_note(
            proj,
            evt,
            interrupted_threads=[
                {"id": "t1", "title": "Worker A", "status": "running"},
                {"id": "t2", "title": "", "status": "error"},
            ],
        )
        self.assertTrue(note.startswith("[Pack Failover] Project Failover Project failed over to pack beta."))
        self.assertIn("Interrupted child threads on drained pack 'neon'", note)
        self.assertIn("- t1 (running / Worker A)", note)
        self.assertIn("- t2 (error)", note)

    def test_thread_list_capped_with_more_suffix(self):
        proj, evt = self._proj_evt()
        threads = [{"id": "t%d" % i, "title": "", "status": "running"} for i in range(10)]
        note = _pf.format_failover_handoff_note(proj, evt, interrupted_threads=threads)
        self.assertIn("- t7 (running)", note)
        self.assertNotIn("- t8 (running)", note)
        self.assertIn("+2 more", note)


# ---------------------------------------------------------------------------
# C. Interrupted thread discovery.
# ---------------------------------------------------------------------------


class TestFindInterruptedThreads(unittest.TestCase):
    def test_attribution_and_status_filtering(self):
        sessions = [
            {"id": "t-run", "title": "A", "status": "running", "pack_id": "pack_claude"},
            {"id": "t-err", "status": "error", "pack_id": "pack_claude"},
            {"id": "t-done", "title": "D", "status": "done", "pack_id": "pack_claude"},
            {"id": "t-arch", "status": "running", "pack_id": "pack_claude", "archived": True},
            {"id": "t-rot", "status": "running", "pack_id": "pack_claude", "rotated_to": "t-new"},
            {"id": "t-other", "status": "running", "pack_id": "pack_neon"},
            {"id": "t-unattr", "title": "U", "status": "busy", "project_id": "proj_fo"},
            {"id": "t-lost", "status": "running"},
        ]
        proj = _project([
            _pack("pack_claude", "claude", "draining", 1, lead="torin"),
            _pack("pack_neon", "neon", "standby", 2, lead="pup-n"),
        ])
        found = _pf.find_interrupted_pack_threads("proj_fo", "pack_claude", sessions=sessions, proj=proj)
        self.assertEqual({t["id"] for t in found}, {"t-run", "t-err", "t-unattr"})

    def test_thread_packs_map_attribution(self):
        proj = _project([
            _pack("pack_claude", "claude", "draining", 1, lead="torin"),
            _pack("pack_neon", "neon", "standby", 2, lead="pup-n"),
        ])
        proj["thread_packs"] = {"t-map": "pack_claude", "t-map2": "pack_neon"}
        sessions = [
            {"id": "t-map", "status": "running"},
            {"id": "t-map2", "status": "running"},
        ]
        found = _pf.find_interrupted_pack_threads("proj_fo", "pack_claude", sessions=sessions, proj=proj)
        self.assertEqual([t["id"] for t in found], ["t-map"])

    def test_capped_and_missing_args(self):
        sessions = [{"id": "t%d" % i, "status": "running", "pack_id": "pack_claude"} for i in range(12)]
        found = _pf.find_interrupted_pack_threads("proj_fo", "pack_claude", sessions=sessions, proj={})
        self.assertEqual(len(found), 8)
        self.assertEqual(_pf.find_interrupted_pack_threads("", "pack_claude", sessions=sessions), [])
        self.assertEqual(_pf.find_interrupted_pack_threads("proj_fo", "", sessions=sessions), [])


# ---------------------------------------------------------------------------
# D. #ops-pulse emitters.
# ---------------------------------------------------------------------------


class TestOpsPulseEvents(_SrvDiskMixin, unittest.TestCase):
    def test_failover_event_written_to_ops_pulse(self):
        proj = self._create_proj(_two_pack_claude_primary(), primary="pack_claude")
        pid = proj["id"]
        evt = _evt(pid)
        evt["exhausted_window"] = "five_hour"
        evt["exhausted_resets_at"] = FUTURE_ISO
        res = _pf.post_failover_ops_pulse_event(
            proj,
            evt,
            interrupted_threads=[{"id": "t1", "title": "", "status": "running"}],
            source="reactive_usage_limit",
            trigger_thread_id="harness:r1",
            projects_dir=self.projects_dir,
        )
        self.assertTrue(res and res.get("ok"))
        msgs = self._pulse_messages(pid)
        self.assertEqual(len(msgs), 1)
        m = msgs[0]
        self.assertEqual(m.get("kind"), "pulse_event")
        meta = m.get("meta") or {}
        self.assertEqual(meta.get("event"), "pack_failover")
        self.assertEqual(meta.get("source"), "reactive_usage_limit")
        body = m.get("body") or ""
        self.assertIn("pack_claude -> neon", body)
        self.assertIn("5h cap", body)
        self.assertIn(FUTURE_ISO, body)
        self.assertIn("interrupted child threads to resume (1): t1", body)

    def test_blocked_event_written_and_deduped(self):
        proj = self._create_proj([_pack("pack_solo", "claude", "active", 1, lead="torin")],
                                 primary="pack_solo", mode="single")
        pid = proj["id"]
        eval_res = {"auto_failover_skip_reason": "human_only"}
        r1 = _pf.post_failover_blocked_pulse_event(
            proj, eval_res, source="reactive_usage_limit", trigger_thread_id="h:r",
            reason_text="harness usage-limit error on thread h:r", projects_dir=self.projects_dir,
        )
        r2 = _pf.post_failover_blocked_pulse_event(
            proj, eval_res, source="reactive_usage_limit", trigger_thread_id="h:r",
            reason_text="harness usage-limit error on thread h:r", projects_dir=self.projects_dir,
        )
        self.assertTrue(r1 and r1.get("ok"))
        self.assertTrue(r2.get("deduped"))
        msgs = self._pulse_messages(pid)
        self.assertEqual(len(msgs), 1)
        m = msgs[0]
        meta = m.get("meta") or {}
        self.assertEqual(meta.get("event"), "pack_failover_blocked")
        self.assertEqual(meta.get("skip_reason"), "human_only")
        self.assertIn("Pack failover blocked", m.get("body") or "")

    def test_emitters_fail_safe(self):
        # Missing project id / bad inputs never raise.
        self.assertIsNone(_pf.post_failover_ops_pulse_event({}, {}, projects_dir=self.projects_dir))
        self.assertIsNone(_pf.post_failover_blocked_pulse_event({}, None, projects_dir=self.projects_dir))


# ---------------------------------------------------------------------------
# E. Non-primary platform exhaustion sweep.
# ---------------------------------------------------------------------------


class TestNonPrimarySweep(_SrvDiskMixin, unittest.TestCase):
    def test_project_fails_over_when_its_platform_is_exhausted(self):
        proj = self._create_proj(_two_pack_claude_primary(), primary="pack_claude")
        pid = proj["id"]
        sessions = [{"id": "pup-a", "title": "A", "status": "running", "pack_id": "pack_claude"}]
        sg = {
            "exhausted_platforms": ["claude"],
            "active_profile_id": "neon",  # global profile healthy & unrelated
            "priority_chain": [{"quota_live": True}],
        }
        srv = _FakeSrv(
            spend_guard=sg,
            quota_ctx=({
                "pack_claude": _quota(peak=100.0, five=100.0, exhausted=True),
                "pack_neon": _quota(peak=20.0),
            }, sg, {}),
            sessions=sessions,
        )
        report = _pf.sweep_non_primary_exhausted_projects(
            srv, spend_guard=sg, now=NOW_ISO, projects_dir=self.projects_dir, sessions=sessions,
        )
        self.assertEqual(len(report["failovers"]), 1)
        self.assertEqual(report["failovers"][0]["project_id"], pid)
        self.assertTrue(report["failovers"][0]["event_id"])
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_neon")
        self.assertEqual(len(srv.wake_calls), 1)
        self.assertEqual([t["id"] for t in srv.wake_calls[0]["interrupted"]], ["pup-a"])
        bodies = [m.get("body") or "" for m in self._pulse_messages(pid)]
        self.assertTrue(any("pack_claude -> neon" in b for b in bodies))

    def test_sweep_independent_of_global_active_profile(self):
        # Global active profile is antigravity at 93.5% (< 95 threshold — no global
        # proactive failover), yet a claude-platform project must still fail over.
        proj = self._create_proj(_two_pack_claude_primary(), primary="pack_claude")
        pid = proj["id"]
        sg = {
            "exhausted_platforms": ["claude"],
            "active_profile_id": "neon",
            "failover_recommended": False,
        }
        srv = _FakeSrv(
            spend_guard=sg,
            quota_ctx=({
                "pack_claude": _quota(peak=100.0, five=100.0, exhausted=True),
                "pack_neon": _quota(peak=93.5),
            }, sg, {}),
        )
        report = _pf.sweep_non_primary_exhausted_projects(
            srv, spend_guard=sg, now=NOW_ISO, projects_dir=self.projects_dir, sessions=[],
        )
        self.assertEqual(len(report["failovers"]), 1)
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_neon")

    def test_recovery_sweep_for_non_auto_projects(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "quota_exhausted", 2, lead="pup-b",
                  window="five_hour", resets_at=FUTURE_ISO),
        ]
        proj = self._create_proj(packs, auto_failover=False)
        pid = proj["id"]
        sg = {"exhausted_platforms": []}
        srv = _FakeSrv(
            spend_guard=sg,
            quota_ctx=({
                "pack_neon": _quota(peak=40.0),
                "pack_beta": _quota(peak=30.0),  # 30 < 75 recovery floor -> healed
            }, sg, {}),
        )
        report = _pf.sweep_non_primary_exhausted_projects(
            srv, spend_guard=sg, now=NOW_ISO, projects_dir=self.projects_dir, sessions=[],
        )
        self.assertEqual(report["failovers"], [])
        self.assertIn("pack_beta", report["recovered"])
        self.assertEqual(self._pack_state(pid, "pack_beta")["state"], "standby")
        self.assertEqual(srv.wake_calls, [])

    def test_human_only_project_never_fails_over(self):
        proj = self._create_proj(
            _two_pack_claude_primary(), primary="pack_claude", delegation="human_only",
        )
        pid = proj["id"]
        sg = {"exhausted_platforms": ["claude"]}
        srv = _FakeSrv(
            spend_guard=sg,
            quota_ctx=({
                "pack_claude": _quota(peak=100.0, exhausted=True),
                "pack_neon": _quota(peak=20.0),
            }, sg, {}),
        )
        report = _pf.sweep_non_primary_exhausted_projects(
            srv, spend_guard=sg, now=NOW_ISO, projects_dir=self.projects_dir, sessions=[],
        )
        self.assertEqual(report["failovers"], [])
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_claude")
        self.assertEqual(self._pack_state(pid, "pack_claude")["state"], "active")
        self.assertEqual(srv.wake_calls, [])

    def test_single_pack_project_never_mutated(self):
        proj = self._create_proj(
            [_pack("pack_solo", "claude", "active", 1, lead="torin")],
            primary="pack_solo",
        )
        pid = proj["id"]
        sg = {"exhausted_platforms": ["claude"]}
        srv = _FakeSrv(
            spend_guard=sg,
            quota_ctx=({"pack_solo": _quota(peak=100.0, exhausted=True)}, sg, {}),
        )
        report = _pf.sweep_non_primary_exhausted_projects(
            srv, spend_guard=sg, now=NOW_ISO, projects_dir=self.projects_dir, sessions=[],
        )
        self.assertEqual(report["failovers"], [])
        self.assertEqual(report["recovered"], [])
        after = self._reload(pid)
        self.assertEqual(after["primary_pack_id"], "pack_solo")
        self.assertEqual(after["packs"][0]["state"], "active")
        self.assertEqual(srv.wake_calls, [])

    def test_schedule_debounce_and_conditions(self):
        srv = _FakeSrv()
        with _capture_spawns(run=True) as spawns:
            self.assertFalse(_pf.schedule_non_primary_platform_sweep(
                srv=srv, spend_guard_partial={}, projects_dir=self.projects_dir))
            self.assertTrue(_pf.schedule_non_primary_platform_sweep(
                srv=srv, spend_guard_partial={"exhausted_platforms": ["claude"]},
                projects_dir=self.projects_dir))
            # Debounced: an immediate second poll must not schedule again.
            self.assertFalse(_pf.schedule_non_primary_platform_sweep(
                srv=srv, spend_guard_partial={"exhausted_platforms": ["claude"]},
                projects_dir=self.projects_dir))
            self.assertTrue(_pf.schedule_non_primary_platform_sweep(
                srv=srv, spend_guard_partial={"exhausted_platforms": ["claude"]},
                force=True, projects_dir=self.projects_dir))
            _pf.reset_debounce_state()
            # Live quota (even with nothing exhausted) is a schedule trigger.
            self.assertTrue(_pf.schedule_non_primary_platform_sweep(
                srv=srv, spend_guard_partial={"priority_chain": [{"quota_live": True}]},
                projects_dir=self.projects_dir))
            _pf.reset_debounce_state()
            # All-stale guard: no signal, no schedule.
            self.assertFalse(_pf.schedule_non_primary_platform_sweep(
                srv=srv,
                spend_guard_partial={"priority_chain": [{"quota_live": False}]},
                projects_dir=self.projects_dir))
        self.assertEqual(len(spawns), 3)


# ---------------------------------------------------------------------------
# F. Reactive usage-limit failover hook.
# ---------------------------------------------------------------------------


class TestReactiveUsageLimitHook(_SrvDiskMixin, unittest.TestCase):
    def _srv_with_quota(self, sessions=None):
        sg = {"exhausted_platforms": []}
        return _FakeSrv(
            spend_guard=sg,
            quota_ctx=({
                "pack_claude": _quota(peak=100.0, five=100.0, exhausted=True),
                "pack_neon": _quota(peak=20.0),
            }, sg, {}),
            sessions=sessions,
        )

    def test_usage_limit_failure_fails_over_and_notifies(self):
        proj = self._create_proj(_two_pack_claude_primary(), primary="pack_claude")
        pid = proj["id"]
        sessions = [
            {"id": "harness:run-9", "title": "Trigger", "status": "error",
             "project_id": pid, "pack_id": "pack_claude"},
            {"id": "pup-busy", "title": "Worker", "status": "running", "pack_id": "pack_claude"},
            {"id": "pup-done", "title": "Done", "status": "done", "pack_id": "pack_claude"},
        ]
        srv = self._srv_with_quota(sessions)
        result = _pf.handle_harness_usage_limit_failure(
            srv=srv,
            session_key="harness:run-9",
            error_text="You've reached your usage limit for this 5-hour window.",
            projects_dir=self.projects_dir,
            sessions=sessions,
        )
        self.assertTrue(result["failover"])
        self.assertEqual(result["project_id"], pid)
        self.assertEqual(srv.invalidate_calls, 1)
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_neon")
        self.assertEqual(len(srv.wake_calls), 1)
        wake = srv.wake_calls[0]
        self.assertTrue(wake["wake_if_offline"])
        self.assertEqual(
            {t["id"] for t in wake["interrupted"]}, {"harness:run-9", "pup-busy"}
        )
        bodies = [m.get("body") or "" for m in self._pulse_messages(pid)]
        self.assertTrue(any("interrupted child threads to resume (2)" in b for b in bodies))
        self.assertTrue(any("pack_claude -> neon" in b for b in bodies))

    def test_debounce_skips_second_call_within_window(self):
        proj = self._create_proj(_two_pack_claude_primary(), primary="pack_claude")
        pid = proj["id"]
        sessions = [{"id": "harness:run-9", "status": "error", "project_id": pid}]
        srv = self._srv_with_quota(sessions)
        first = _pf.handle_harness_usage_limit_failure(
            srv=srv, session_key="harness:run-9",
            error_text="quota exceeded", projects_dir=self.projects_dir, sessions=sessions,
        )
        second = _pf.handle_harness_usage_limit_failure(
            srv=srv, session_key="harness:run-9",
            error_text="quota exceeded", projects_dir=self.projects_dir, sessions=sessions,
        )
        self.assertTrue(first["failover"])
        self.assertEqual(second["skipped"], "debounced")
        self.assertFalse(second["failover"])
        self.assertEqual(srv.compute_calls, 1)
        # force=True bypasses the debounce.
        third = _pf.handle_harness_usage_limit_failure(
            srv=srv, session_key="harness:run-9", force=True,
            error_text="quota exceeded", projects_dir=self.projects_dir, sessions=sessions,
        )
        self.assertNotEqual(third["skipped"], "debounced")

    def test_blocked_pulse_event_when_engine_refuses(self):
        proj = self._create_proj(
            _two_pack_claude_primary(), primary="pack_claude", delegation="human_only",
        )
        pid = proj["id"]
        sessions = [{"id": "harness:run-9", "status": "error", "project_id": pid}]
        srv = self._srv_with_quota(sessions)
        result = _pf.handle_harness_usage_limit_failure(
            srv=srv, session_key="harness:run-9",
            error_text="rate limit reached", projects_dir=self.projects_dir, sessions=sessions,
        )
        self.assertFalse(result["failover"])
        self.assertEqual(result["skip_reason"], "human_only")
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_claude")
        self.assertEqual(srv.wake_calls, [])
        msgs = self._pulse_messages(pid)
        self.assertEqual(len(msgs), 1)
        self.assertEqual((msgs[0].get("meta") or {}).get("event"), "pack_failover_blocked")

    def test_unresolved_project_short_circuits(self):
        srv = self._srv_with_quota([])
        result = _pf.handle_harness_usage_limit_failure(
            srv=srv, session_key="harness:run-x",
            error_text="usage limit hit", projects_dir=self.projects_dir, sessions=[],
        )
        self.assertEqual(result["skipped"], "unresolved_project")
        self.assertEqual(result["project_id"], "")
        self.assertEqual(srv.compute_calls, 0)
        self.assertEqual(srv.wake_calls, [])

    def test_non_limit_error_short_circuits(self):
        proj = self._create_proj(_two_pack_claude_primary(), primary="pack_claude")
        srv = self._srv_with_quota([])
        result = _pf.handle_harness_usage_limit_failure(
            srv=srv, session_key="harness:run-9",
            error_text="syntax error in line 4", projects_dir=self.projects_dir,
        )
        self.assertEqual(result["skipped"], "not_usage_limit")
        self.assertEqual(srv.compute_calls, 0)
        self.assertEqual(self._reload(proj["id"])["primary_pack_id"], "pack_claude")

    def test_schedule_gating_on_error_text(self):
        with _capture_spawns(run=False) as spawns:
            self.assertFalse(_pf.schedule_reactive_usage_limit_failover(
                srv=_FakeSrv(), run_id="r1", error_text="connection timed out"))
            self.assertEqual(spawns, [])
            self.assertTrue(_pf.schedule_reactive_usage_limit_failover(
                srv=_FakeSrv(), run_id="r1", error_text="429 quota exceeded"))
            self.assertEqual(len(spawns), 1)
            target, kwargs = spawns[0]
            self.assertIs(target, _pf.handle_harness_usage_limit_failure)
            self.assertEqual(kwargs["run_id"], "r1")
            self.assertEqual(kwargs["error_text"], "429 quota exceeded")

    def test_thread_id_derived_from_run_id(self):
        proj = self._create_proj(_two_pack_claude_primary(), primary="pack_claude")
        pid = proj["id"]
        sessions = [{"id": "harness:run-7", "status": "error", "project_id": pid}]
        srv = self._srv_with_quota(sessions)
        result = _pf.handle_harness_usage_limit_failure(
            srv=srv, run_id="run-7", error_text="5-hour limit hit",
            projects_dir=self.projects_dir, sessions=sessions,
        )
        self.assertTrue(result["failover"])
        self.assertEqual(result["thread_id"], "harness:run-7")


# ---------------------------------------------------------------------------
# G. Server wiring.
# ---------------------------------------------------------------------------


class TestServerWiring(unittest.TestCase):
    def test_module_wired_into_server(self):
        self.assertIs(getattr(_server, "_pack_failover", None), _pf)

    def test_quota_context_propagates_reset_timestamps(self):
        sg = {
            "priority_chain": [
                {
                    "pack_id": "pack_x",
                    "platform": "codex",
                    "quota_live": True,
                    "quota_source_label": "Codex Live (OAuth)",
                    "five_hour_pct": 95.0,
                    "five_hour_resets_at": "2026-12-22T17:00:00Z",
                    "seven_day_pct": 60.0,
                    "seven_day_resets_at": "2026-12-29T12:00:00Z",
                    "peak_pct": 95.0,
                    "has_quota_cap": True,
                    "exhausted": True,
                    "healthy": False,
                },
            ],
            "provider_quotas": {"antigravity": _agy_quota(30.0, 20.0)},
            "quota_live": True,
            "quota_source": "claude_oauth",
            "quota_source_label": "Claude Code Live (OAuth)",
            "five_hour_pct": 40.0,
            "five_hour_resets_at": "2026-12-22T08:00:00Z",
            "seven_day_pct": 30.0,
            "seven_day_resets_at": "2026-12-24T00:00:00Z",
            "daily_pct": 10.0,
            "weekly_pct": 20.0,
            "rate_limit_detected": False,
            "limit_by_pct": False,
        }
        quotas, _sg2, _p = _server._build_pack_quota_context(spend_guard=sg)
        chain = quotas["pack_x"]
        self.assertEqual(chain["five_hour_resets_at"], "2026-12-22T17:00:00Z")
        self.assertEqual(chain["seven_day_resets_at"], "2026-12-29T12:00:00Z")
        self.assertEqual(chain["platform"], "codex")
        self.assertEqual(chain["five_hour_resets_at"], quotas["codex"]["five_hour_resets_at"])
        claude = quotas["claude"]
        self.assertEqual(claude["five_hour_resets_at"], "2026-12-22T08:00:00Z")
        self.assertEqual(claude["seven_day_resets_at"], "2026-12-24T00:00:00Z")
        agy = quotas["antigravity"]
        self.assertEqual(agy["five_hour_resets_at"], "2026-12-20T07:58:17Z")

    def test_wake_includes_interrupted_threads_in_boot_message(self):
        proj = _project([
            _pack("pack_neon", "neon", "draining", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ])
        evt = _evt("proj_fo", from_pack="pack_neon", to_pack="pack_beta", to_slug="beta")
        boot_mock = mock.Mock(return_value=(200, {}))
        with mock.patch.object(_server, "_find_live_project_lead_seat", lambda *a, **kw: None), \
                mock.patch.object(_server, "_boot_project_lead_seat", boot_mock):
            notified, status = _server._wake_failover_lead_alpha(
                proj, evt, wake_if_offline=True,
                interrupted_threads=[{"id": "t1", "title": "Worker", "status": "running"}],
            )
        self.assertTrue(notified)
        self.assertEqual(status, "booted")
        msg = boot_mock.call_args.kwargs["prompt_text"]
        self.assertIn("[Pack Failover] Project Failover Project failed over to pack beta.", msg)
        self.assertIn("Interrupted child threads on drained pack 'neon'", msg)
        self.assertIn("- t1 (running / Worker)", msg)

    def test_wake_base_message_unchanged_without_threads(self):
        proj = _project([
            _pack("pack_neon", "neon", "draining", 1, lead="torin"),
            _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
        ])
        evt = _evt("proj_fo", from_pack="pack_neon", to_pack="pack_beta", to_slug="beta",
                   reason="quota 7d cap hit")
        boot_mock = mock.Mock(return_value=(200, {}))
        with mock.patch.object(_server, "_find_live_project_lead_seat", lambda *a, **kw: None), \
                mock.patch.object(_server, "_boot_project_lead_seat", boot_mock):
            _server._wake_failover_lead_alpha(proj, evt, wake_if_offline=True)
        msg = boot_mock.call_args.kwargs["prompt_text"]
        # wp-4y0.46: the base line is unchanged; the shared session-init
        # reminder is appended to the wake note.
        self.assertTrue(
            msg.startswith(
                "[Pack Failover] Project Failover Project failed over to pack beta. "
                "Reason: quota 7d cap hit"
            ),
            msg,
        )
        self.assertEqual(msg.count("[Session Init Reminder]"), 1, msg)

    def test_wake_human_only_still_skipped(self):
        proj = _project(
            [
                _pack("pack_neon", "neon", "draining", 1, lead="torin"),
                _pack("pack_beta", "claude", "standby", 2, lead="pup-b"),
            ],
            delegation="human_only",
        )
        evt = _evt("proj_fo", from_pack="pack_neon", to_pack="pack_beta", to_slug="beta")
        boot_mock = mock.Mock(return_value=(200, {}))
        with mock.patch.object(_server, "_find_live_project_lead_seat", lambda *a, **kw: None), \
                mock.patch.object(_server, "_boot_project_lead_seat", boot_mock):
            notified, status = _server._wake_failover_lead_alpha(
                proj, evt, wake_if_offline=True,
                interrupted_threads=[{"id": "t1", "status": "running"}],
            )
        self.assertFalse(notified)
        self.assertEqual(status, "human_only_skipped")
        boot_mock.assert_not_called()


class TestEnrichDelegation(_SrvDiskMixin, unittest.TestCase):
    def _run_enrich(self, st_proj, quotas, sg=None):
        sg = sg if sg is not None else {"exhausted_platforms": []}
        wake = mock.Mock(return_value=(True, "notified_live"))
        watcher = mock.Mock()
        watcher.get_project_status.return_value = None
        with mock.patch.object(_server, "_build_pack_quota_context", lambda **kw: (quotas, sg, {})), \
                mock.patch.object(_server, "_wake_failover_lead_alpha", wake), \
                mock.patch.object(_server, "_get_ready_queue_watcher", lambda: watcher):
            enriched = _server._enrich_projects_with_quotas_uncached(
                st_proj, sessions=[], auto_eval=True, spend_guard=sg,
            )
        return enriched, wake

    def test_enrich_auto_failover_wakes_lead_with_pulse(self):
        self.assertFalse(_server.DEMO_MODE)
        proj = self._create_proj(_two_pack_claude_primary(), primary="pack_claude")
        pid = proj["id"]
        st_proj = _projects.load_projects_state(
            path=self.projects_path, projects_dir=self.projects_dir
        )
        quotas = {
            "pack_claude": _quota(peak=100.0, five=100.0, exhausted=True),
            "pack_neon": _quota(peak=20.0),
        }
        enriched, wake = self._run_enrich(st_proj, quotas)
        self.assertEqual(len(enriched), 1)
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_neon")
        wake.assert_called_once()
        self.assertIn("interrupted_threads", wake.call_args.kwargs)
        bodies = [m.get("body") or "" for m in self._pulse_messages(pid)]
        self.assertTrue(any("pack_claude -> neon" in b for b in bodies))

    def test_enrich_recovers_non_auto_projects(self):
        packs = [
            _pack("pack_neon", "neon", "active", 1, lead="torin"),
            _pack("pack_beta", "claude", "quota_exhausted", 2, lead="pup-b",
                  window="five_hour", resets_at=FUTURE_ISO),
        ]
        proj = self._create_proj(packs, auto_failover=False)
        pid = proj["id"]
        st_proj = _projects.load_projects_state(
            path=self.projects_path, projects_dir=self.projects_dir
        )
        quotas = {"pack_neon": _quota(peak=40.0), "pack_beta": _quota(peak=30.0)}
        enriched, wake = self._run_enrich(st_proj, quotas)
        self.assertEqual(len(enriched), 1)
        self.assertEqual(self._pack_state(pid, "pack_beta")["state"], "standby")
        wake.assert_not_called()

    def test_enrich_without_auto_eval_is_unchanged(self):
        proj = self._create_proj(_two_pack_claude_primary(), primary="pack_claude")
        pid = proj["id"]
        st_proj = _projects.load_projects_state(
            path=self.projects_path, projects_dir=self.projects_dir
        )
        quotas = {"pack_claude": _quota(peak=100.0, exhausted=True), "pack_neon": _quota(peak=20.0)}
        watcher = mock.Mock()
        watcher.get_project_status.return_value = None
        with mock.patch.object(_server, "_build_pack_quota_context", lambda **kw: (quotas, {}, {})), \
                mock.patch.object(_server, "_get_ready_queue_watcher", lambda: watcher):
            enriched = _server._enrich_projects_with_quotas_uncached(
                st_proj, sessions=[], auto_eval=False, spend_guard={},
            )
        self.assertEqual(len(enriched), 1)
        self.assertEqual(self._reload(pid)["primary_pack_id"], "pack_claude")


class TestSpendGuardLiveModeSweep(unittest.TestCase):
    """End-to-end: a live-mode ``_compute_spend_guard`` poll schedules the sweep
    and the sweep fails a claude-platform project over while the global profile
    (antigravity, 93.5% < 95) stays quiet."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-bl94-sg-", ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.projects_path = self.root / "wolfeden-projects.json"
        self.projects_dir = self.root / "projects"
        self.config_path = self.root / "wolfeden.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir))
        self._stack.enter_context(mock.patch.object(_server, "_AGY_USAGE_SUBPROCESS_ENABLED", False))
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        self._stack.enter_context(mock.patch.object(_server, "_query_ccr_usage", lambda *a, **kw: None))
        self._stack.enter_context(
            mock.patch.object(_server, "_query_ccr_daily_usage", lambda *a, **kw: None)
        )
        if hasattr(_server, "_list_harness_sessions"):
            self._stack.enter_context(
                mock.patch.object(_server, "_list_harness_sessions", lambda *a, **kw: [])
            )
        self.claude_q = mock.Mock(return_value=_claude_quota(100.0, 100.0))
        self.agy_q = mock.Mock(return_value=_agy_quota(93.5, 24.0))
        self.codex_q = mock.Mock(return_value=_codex_unavailable())
        self._stack.enter_context(mock.patch.object(_server, "_fetch_claude_code_quota", self.claude_q))
        self._stack.enter_context(mock.patch.object(_server, "_fetch_antigravity_quota", self.agy_q))
        self._stack.enter_context(mock.patch.object(_server, "_fetch_codex_quota", self.codex_q))
        self.failover_mock = mock.Mock()
        self._stack.enter_context(mock.patch.object(_server, "_trigger_pack_failover", self.failover_mock))
        self._stack.enter_context(mock.patch.object(_server, "_FAILOVER_IN_FLIGHT", False))
        self.wake_mock = mock.Mock(return_value=(True, "notified_live"))
        self._stack.enter_context(
            mock.patch.object(_server, "_wake_failover_lead_alpha", self.wake_mock)
        )
        self._stack.enter_context(mock.patch.object(_server, "_list_sessions_readonly", lambda: []))
        _reset_server_caches()
        _pf.reset_debounce_state()

    def tearDown(self) -> None:
        _reset_server_caches()
        _pf.reset_debounce_state()
        self._tmp.cleanup()

    def test_live_poll_schedules_sweep_and_fails_over_claude_project(self):
        self.assertFalse(_server.DEMO_MODE)
        _write_json(self.profiles_path, _profiles_state("neon", [
            _PACK_NEON, _PACK_CLAUDE,
            ("codex", "Codex · GPT", "codex-gpt", False),
            ("hybrid", "OpenRouter", "glm-pro", False),
        ]))
        _write_json(self.config_path, {"low_spend_mode": False, "low_spend_auto_switch": True})
        packs = [
            _pack("pack_claude", "claude", "active", 1, lead="torin"),
            _pack("pack_neon", "neon", "standby", 2, lead="pup-n"),
        ]
        proj, _state = _projects.create_project(
            {
                "name": "Failover App",
                "slug": "failover-app",
                "model_stack_id": "neon",
                "primary_pack_id": "pack_claude",
                "pack_policy": {
                    "mode": "failover",
                    "auto_failover": True,
                    "failover_quota_pct": 90,
                    "routing": "priority_or_label",
                },
                "packs": packs,
            },
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        pid = proj["id"]

        with _capture_spawns(run=True) as spawns:
            sg = _server._compute_spend_guard(force=True)

        # Global proactive path stays quiet: antigravity active at 93.5% < 95.
        self.assertEqual(sg["exhausted_platforms"], ["claude"])
        self.assertFalse(sg["failover_recommended"])
        self.failover_mock.assert_not_called()
        # The live-mode hook scheduled exactly one sweep (run inline by the test).
        self.assertEqual(len(spawns), 1)
        self.assertIs(spawns[0][0], _pf._sweep_runner)
        # ...and the sweep failed the project's claude primary pack over on its own.
        after = _projects.get_project(pid, path=self.projects_path, projects_dir=self.projects_dir)
        self.assertEqual(after["primary_pack_id"], "pack_neon")
        self.wake_mock.assert_called_once()
        msgs = _channels.list_messages(pid, _pf.OPS_PULSE_CHANNEL, projects_dir=self.projects_dir)
        bodies = [m.get("body") or "" for m in msgs.get("messages") or []]
        self.assertTrue(any("pack_claude -> neon" in b for b in bodies))


if __name__ == "__main__":
    unittest.main()