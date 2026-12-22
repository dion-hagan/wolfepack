"""Hermetic tests for the wp-bl9.3 Ready-Queue watcher domain-routing phase.

Covers the bounded watcher phase (CEO brg_00663fd37f):

1. Den-alert suppression — a seatless opted-in project stays silent when it
   has no ``.beads`` store, an uninitialized store, or zero matching ready
   Beads; it alerts only when ready work actually exists to route.
2. Codex/harness seat resolution — a seat thread naming a runtime
   ``session_id``, prior-session id or alias resolves to the live record and
   wakes its canonical session id.
3. Domain/label affinity routing — label and domain-token matches pick the
   seat, no match falls back to the default seat, ties prefer the default
   seat then registration order, and busy seats are excluded.
4. Legacy single-Alpha continuity — a legacy Pack lead binding and a
   pack-less project mirror wake exactly the seat the pre-wp-bl9.3 watcher
   woke (``single_seat``).
5. No duplicate dispatch — the signature dedupe and wake cooldown are
   retained across routing.

Everything is hermetic: fake clock/sessions/beads injection, per-test temp
workspaces, no server, no bridge, no live WolfeDen or Beads state.
"""
from __future__ import annotations

import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import ready_queue_watcher as _rqw  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

UI_BEAD = {"id": "wp-ui-1", "priority": 1, "title": "Polish the toolbar", "issue_type": "task", "labels": ["ui", "bug"]}
API_BEAD = {"id": "wp-api-1", "priority": 1, "title": "Harden the endpoint", "issue_type": "task", "labels": ["api"]}
OPS_BEAD = {"id": "wp-ops-1", "priority": 2, "title": "Rotate the certs", "issue_type": "task", "labels": ["ops"]}


def _make_project(workspace: str, **overrides) -> dict:
    """Opted-in project whose primary Pack registers three domain seats.

    The ``wolfpack`` seat is the default (the Pack's ``lead_alpha_handle``
    names it); ``frontend`` and ``backend`` claim label affinities.
    """
    base = {
        "id": "proj_demo",
        "slug": "demo-proj",
        "name": "Demo Project",
        "status": "active",
        "root_cwd": workspace,
        "lead_alpha_handle": "wolfpack",
        "lead_thread_id": "harness:lead-1",
        "model_stack_id": "claude",
        "auto_drain_ready": True,
        "auto_drain_min_priority": "all",
        "auto_drain_cooldown_sec": 120,
        "pack_policy": {
            "mode": "single",
            "auto_failover": False,
            "failover_quota_pct": 90,
            "routing": "priority_or_label",
        },
        "primary_pack_id": "pack_claude",
        "packs": [
            {
                "id": "pack_claude",
                "slug": "claude",
                "name": "Claude",
                "model_stack_id": "claude",
                "lead_alpha_handle": "wolfpack",
                "lead_thread_id": "harness:lead-1",
                "state": "active",
                "priority": 1,
                "concurrency_cap": 4,
                "domain_alphas": [
                    {
                        "handle": "frontend",
                        "domain": "frontend",
                        "label_affinity": ["ui", "frontend"],
                        "thread_id": "harness:fe-1",
                        "role": "beta",
                    },
                    {
                        "handle": "backend",
                        "domain": "backend",
                        "label_affinity": ["api", "db"],
                        "thread_id": "harness:be-1",
                        "role": "beta",
                    },
                    {
                        "handle": "wolfpack",
                        "domain": "",
                        "label_affinity": [],
                        "thread_id": "harness:lead-1",
                        "role": "lead",
                    },
                ],
            }
        ],
    }
    base.update(overrides)
    return base


def _seat_sessions() -> list[dict]:
    return [
        {"id": "harness:lead-1", "source": "harness", "role": "alpha", "status": "done", "archived": False},
        {"id": "harness:fe-1", "source": "harness", "role": "beta", "status": "done", "archived": False},
        {"id": "harness:be-1", "source": "harness", "role": "beta", "status": "done", "archived": False},
    ]


class _FakeWorld:
    """Deterministic fake environment (same shape as the wp-bl9.1 fixtures)."""

    def __init__(self, *, project, sessions=None, beads=None, thread_projects=None, t0=1766200000.0):
        self.now = float(t0)
        self.project = project
        pid = str(project.get("id") or "proj_demo")
        self.thread_projects = (
            dict(thread_projects)
            if thread_projects is not None
            else {"harness:lead-1": pid, "harness:fe-1": pid, "harness:be-1": pid}
        )
        self.sessions = list(sessions) if sessions is not None else _seat_sessions()
        if beads is None:
            self.beads_result: dict = {"ok": True, "beads": [dict(UI_BEAD)]}
        elif isinstance(beads, dict):
            self.beads_result = beads
        else:
            self.beads_result = {"ok": True, "beads": [dict(b) for b in beads]}
        self.spend_guard: dict = {
            "maintenance_mode": False,
            "effective_low_spend": False,
            "limit_reached": False,
            "chain_exhausted": False,
            "primary_exhausted": False,
            "peak_pct": 25.0,
            "failover_threshold_pct": 95.0,
        }
        self.fleet_policy: dict = {"max_total_active_agents": 10}
        self.pulse_status: dict = {"phase": "sprint", "drift_commits": 0}
        self.draining = False
        self.busy_ids: set[str] = set()
        self.wakes: list[tuple[str, str, dict]] = []
        self.events: list[tuple[str, dict]] = []
        self.ready_calls: int = 0
        self.wake_return: object = {"queued": 0, "drained": 1}
        self.den_alerts: list[dict] = []

    def make_watcher(self, **kwargs) -> _rqw.ReadyQueueWatcher:
        def _ready(proj):
            self.ready_calls += 1
            return self.beads_result

        def _wake(tid, msg, meta):
            self.wakes.append((tid, msg, meta))
            return self.wake_return

        def _event(ev, payload):
            self.events.append((ev, payload))

        def _den_alert(payload):
            self.den_alerts.append(payload)

        defaults = dict(
            clock=lambda: self.now,
            wake_fn=_wake,
            ready_beads_fn=_ready,
            sessions_fn=lambda: list(self.sessions),
            projects_state_fn=lambda: {
                "projects": [self.project],
                "thread_projects": dict(self.thread_projects),
            },
            spend_guard_fn=lambda: dict(self.spend_guard),
            fleet_policy_fn=lambda: dict(self.fleet_policy),
            pulse_status_fn=lambda: dict(self.pulse_status) if self.pulse_status is not None else None,
            is_draining_fn=lambda: self.draining,
            is_busy_fn=lambda sid: sid in self.busy_ids,
            den_alert_fn=_den_alert,
            on_event=_event,
        )
        defaults.update(kwargs)
        return _rqw.ReadyQueueWatcher(**defaults)


class _DomainRoutingTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rqw-domain-routing-")
        self.addCleanup(self._tmp.cleanup)
        self.workspace = self._tmp.name

    def make_store(self) -> str:
        """Create the temp workspace's ``.beads`` marker and return the cwd."""
        (pathlib.Path(self.workspace) / ".beads").mkdir(parents=True, exist_ok=True)
        return self.workspace

    def project(self, **overrides) -> dict:
        return _make_project(self.workspace, **overrides)


# ---------------------------------------------------------------------------
# 1. CEO brg_00663fd37f: Den-alert suppression for storeless/empty projects
# ---------------------------------------------------------------------------


class TestDenAlertSuppression(_DomainRoutingTestBase):
    def test_missing_beads_store_skips_without_query_or_alert(self) -> None:
        # No .beads in the workspace: nothing can ever drain, so Den Lead
        # stays silent and the (injected) beads query never runs.
        world = _FakeWorld(project=self.project(), sessions=[])
        res = world.make_watcher().check_project("proj_demo")
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "no_beads_store")
        self.assertEqual(world.ready_calls, 0)
        self.assertEqual(world.den_alerts, [])
        self.assertEqual(world.wakes, [])

    def test_uninitialized_store_skips_without_alert(self) -> None:
        self.make_store()
        world = _FakeWorld(
            project=self.project(),
            sessions=[],
            beads={"ok": True, "beads": [], "count": 0, "ready_only": True, "beads_initialized": False},
        )
        res = world.make_watcher().check_project("proj_demo")
        self.assertEqual(res["skip_reason"], "no_beads_store")
        self.assertEqual(world.den_alerts, [])

    def test_zero_ready_beads_suppresses_alert(self) -> None:
        self.make_store()
        world = _FakeWorld(project=self.project(), sessions=[], beads={"ok": True, "beads": []})
        res = world.make_watcher().check_project("proj_demo")
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "queue_empty")
        self.assertEqual(res["status"]["last_ready_count"], 0)
        self.assertEqual(world.den_alerts, [])

    def test_priority_filter_zero_ready_suppresses_alert(self) -> None:
        # The project filters P0-P1; only a P2 Bead is ready -> nothing
        # matches -> silent, no alert.
        self.make_store()
        proj = self.project(auto_drain_min_priority="p0_p1")
        world = _FakeWorld(project=proj, sessions=[], beads={"ok": True, "beads": [OPS_BEAD]})
        res = world.make_watcher().check_project("proj_demo")
        self.assertEqual(res["skip_reason"], "queue_empty")
        self.assertEqual(world.den_alerts, [])

    def test_ready_beads_without_live_seat_alerts_once_per_cooldown(self) -> None:
        self.make_store()
        world = _FakeWorld(project=self.project(), sessions=[])
        w = world.make_watcher()
        res = w.check_project("proj_demo")
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "no_live_lead_alpha")
        self.assertEqual(res["status"]["last_ready_count"], 1)
        self.assertEqual(len(world.den_alerts), 1)
        self.assertEqual(world.den_alerts[0]["reason"], "no_live_lead_alpha")

        # Duplicate skips inside the cooldown window are suppressed.
        w.check_project("proj_demo")
        self.assertEqual(len(world.den_alerts), 1)

        # At the boundary the alert fires again.
        world.now += _rqw.NO_LEAD_ALERT_COOLDOWN_SEC
        w.check_project("proj_demo")
        self.assertEqual(len(world.den_alerts), 2)


# ---------------------------------------------------------------------------
# 2. Codex/harness seat threads resolve against the runtime session registry
# ---------------------------------------------------------------------------


class TestCodexHarnessSeatResolution(_DomainRoutingTestBase):
    def test_seat_bound_to_codex_session_id_is_live(self) -> None:
        self.make_store()
        proj = self.project()
        # The default seat names its Codex conversation id, not the record id.
        proj["packs"][0]["domain_alphas"][2]["thread_id"] = "codex-session-777"
        world = _FakeWorld(
            project=proj,
            sessions=[
                {
                    "id": "harness:run-9",
                    "source": "harness",
                    "role": "alpha",
                    "status": "done",
                    "session_id": "codex-session-777",
                }
            ],
            thread_projects={"harness:run-9": "proj_demo"},
        )
        res = world.make_watcher().check_project("proj_demo")
        self.assertTrue(res["woke"], res)
        # The wake targets the canonical record id, not the raw session id.
        self.assertEqual(world.wakes[0][0], "harness:run-9")
        self.assertEqual(res["lead_thread_id"], "harness:run-9")
        self.assertEqual(res["alpha_routing"]["alpha_handle"], "wolfpack")

    def test_seat_bound_to_prior_session_or_alias_is_live(self) -> None:
        self.make_store()
        proj = self.project()
        seats = proj["packs"][0]["domain_alphas"]
        seats[0]["thread_id"] = "codex-old-555"  # frontend
        seats[1]["thread_id"] = "claude-alias-42"  # backend
        world = _FakeWorld(
            project=proj,
            sessions=[
                {"id": "harness:run-8", "source": "harness", "role": "alpha", "status": "done",
                 "prior_session_ids": ["codex-old-555"]},
                {"id": "harness:run-7", "source": "harness", "role": "beta", "status": "done",
                 "alias_ids": ["claude-alias-42"]},
                {"id": "harness:lead-1", "source": "harness", "role": "alpha", "status": "done"},
            ],
            thread_projects={
                "harness:run-8": "proj_demo",
                "harness:run-7": "proj_demo",
                "harness:lead-1": "proj_demo",
            },
        )
        # A UI bead routes to the frontend seat via its prior Codex session id.
        res = world.make_watcher().check_project("proj_demo")
        self.assertTrue(res["woke"], res)
        self.assertEqual(world.wakes[0][0], "harness:run-8")
        self.assertEqual(res["alpha_routing"]["alpha_handle"], "frontend")

    def test_dead_codex_seat_is_not_live(self) -> None:
        self.make_store()
        proj = self.project()
        proj["packs"][0]["domain_alphas"][2]["thread_id"] = "codex-session-dead"
        world = _FakeWorld(
            project=proj,
            sessions=[
                {
                    "id": "harness:run-6",
                    "source": "harness",
                    "role": "alpha",
                    "status": "killed",
                    "session_id": "codex-session-dead",
                }
            ],
            thread_projects={"harness:run-6": "proj_demo"},
            beads={"ok": True, "beads": [UI_BEAD]},
        )
        res = world.make_watcher().check_project("proj_demo")
        # Ready work exists but the only seat is dead -> alert, no wake.
        self.assertEqual(res["skip_reason"], "no_live_lead_alpha")
        self.assertEqual(len(world.wakes), 0)
        self.assertEqual(len(world.den_alerts), 1)


# ---------------------------------------------------------------------------
# 3. Domain/label affinity routing with deterministic tie-breaks
# ---------------------------------------------------------------------------


class TestDomainRouting(_DomainRoutingTestBase):
    def test_label_affinity_routes_to_domain_seat(self) -> None:
        world = _FakeWorld(project=self.project(), beads=[UI_BEAD])
        res = world.make_watcher().check_project("proj_demo")
        self.assertTrue(res["woke"], res)
        tid, _msg, meta = world.wakes[0]
        self.assertEqual(tid, "harness:fe-1")
        routing = meta["alpha_routing"]
        self.assertEqual(routing["match_reason"], "label_affinity")
        self.assertEqual(routing["alpha_handle"], "frontend")
        self.assertEqual(routing["domain"], "frontend")
        self.assertIn("ui", routing["matched_labels"])
        self.assertFalse(routing["is_default"])

    def test_domain_token_label_routes_to_domain_seat(self) -> None:
        # The Bead carries the domain token itself (no label_affinity hit).
        bead = {"id": "wp-be-9", "priority": 1, "title": "DB migration", "issue_type": "task", "labels": ["backend"]}
        world = _FakeWorld(project=self.project(), beads=[bead])
        res = world.make_watcher().check_project("proj_demo")
        self.assertTrue(res["woke"], res)
        tid, _msg, meta = world.wakes[0]
        self.assertEqual(tid, "harness:be-1")
        self.assertEqual(meta["alpha_routing"]["matched_labels"], ["backend"])

    def test_no_match_falls_back_to_default_seat(self) -> None:
        world = _FakeWorld(project=self.project(), beads=[OPS_BEAD])
        res = world.make_watcher().check_project("proj_demo")
        self.assertTrue(res["woke"], res)
        tid, _msg, meta = world.wakes[0]
        self.assertEqual(tid, "harness:lead-1")
        routing = meta["alpha_routing"]
        self.assertEqual(routing["match_reason"], "default_fallback")
        self.assertEqual(routing["alpha_handle"], "wolfpack")
        self.assertTrue(routing["is_default"])

    def test_tie_break_prefers_default_seat(self) -> None:
        # frontend and the default seat each take one hit -> the default wins.
        proj = self.project()
        proj["packs"][0]["domain_alphas"][2]["label_affinity"] = ["general"]
        bead = {"id": "wp-mix-1", "priority": 1, "title": "Mixed", "issue_type": "task",
                "labels": ["general", "ui"]}
        world = _FakeWorld(project=proj, beads=[bead])
        res = world.make_watcher().check_project("proj_demo")
        self.assertTrue(res["woke"], res)
        self.assertEqual(world.wakes[0][0], "harness:lead-1")
        self.assertEqual(res["alpha_routing"]["match_reason"], "label_affinity")

    def test_tie_break_uses_registration_order_without_default(self) -> None:
        # frontend and backend each take one hit; neither is default ->
        # the first seat in registration order wins, deterministically.
        bead = {"id": "wp-mix-2", "priority": 1, "title": "Mixed", "issue_type": "task",
                "labels": ["ui", "api"]}
        world = _FakeWorld(project=self.project(), beads=[bead])
        res = world.make_watcher().check_project("proj_demo")
        self.assertTrue(res["woke"], res)
        self.assertEqual(world.wakes[0][0], "harness:fe-1")

    def test_busy_seat_is_excluded_from_routing(self) -> None:
        sessions = _seat_sessions()
        sessions[1]["status"] = "running"  # frontend busy
        bead = {"id": "wp-mix-3", "priority": 1, "title": "Mixed", "issue_type": "task",
                "labels": ["ui", "api"]}
        world = _FakeWorld(project=self.project(), sessions=sessions, beads=[bead])
        res = world.make_watcher().check_project("proj_demo")
        self.assertTrue(res["woke"], res)
        # frontend (affinity-best but busy) is skipped; backend takes the queue.
        self.assertEqual(world.wakes[0][0], "harness:be-1")
        self.assertEqual(res["alpha_routing"]["alpha_handle"], "backend")

    def test_all_live_seats_busy_skips_before_beads_query(self) -> None:
        sessions = _seat_sessions()
        for s in sessions:
            s["status"] = "running"
        world = _FakeWorld(project=self.project(), sessions=sessions)
        res = world.make_watcher().check_project("proj_demo")
        self.assertFalse(res["woke"])
        self.assertEqual(res["skip_reason"], "lead_alpha_busy")
        self.assertEqual(world.ready_calls, 0)


# ---------------------------------------------------------------------------
# 4. Legacy single-Alpha continuity
# ---------------------------------------------------------------------------


class TestLegacyContinuity(_DomainRoutingTestBase):
    def test_legacy_pack_keeps_single_lead_seat(self) -> None:
        self.make_store()
        proj = self.project()
        proj["packs"][0].pop("domain_alphas")
        world = _FakeWorld(
            project=proj,
            sessions=[_seat_sessions()[0]],
            beads=[UI_BEAD],
        )
        res = world.make_watcher().check_project("proj_demo")
        self.assertTrue(res["woke"], res)
        self.assertEqual(world.wakes[0][0], "harness:lead-1")
        routing = res["alpha_routing"]
        self.assertEqual(routing["match_reason"], "single_seat")
        self.assertTrue(routing["is_default"])
        self.assertEqual(routing["alpha_handle"], "wolfpack")

    def test_packless_project_mirror_continuity(self) -> None:
        self.make_store()
        proj = self.project(packs=[], primary_pack_id=None)
        world = _FakeWorld(project=proj, sessions=[_seat_sessions()[0]], beads=[UI_BEAD])
        res = world.make_watcher().check_project("proj_demo")
        self.assertTrue(res["woke"], res)
        self.assertEqual(world.wakes[0][0], "harness:lead-1")
        self.assertEqual(res["alpha_routing"]["match_reason"], "single_seat")

    def test_default_seat_without_thread_rides_pack_lead_mirror(self) -> None:
        # A registered default seat without its own thread falls back to the
        # Pack's lead mirror thread (the Bridge stamping rule).
        self.make_store()
        proj = self.project()
        proj["packs"][0]["domain_alphas"][2]["thread_id"] = None
        proj["packs"][0]["domain_alphas"][2].pop("thread_id")
        world = _FakeWorld(
            project=proj,
            sessions=[_seat_sessions()[0]],
            beads=[OPS_BEAD],
        )
        res = world.make_watcher().check_project("proj_demo")
        self.assertTrue(res["woke"], res)
        self.assertEqual(world.wakes[0][0], "harness:lead-1")


# ---------------------------------------------------------------------------
# 5. No duplicate dispatch: signature dedupe + cooldown retained
# ---------------------------------------------------------------------------


class TestNoDuplicateDispatch(_DomainRoutingTestBase):
    def test_cooldown_and_signature_dedupe_survive_routing(self) -> None:
        self.make_store()
        world = _FakeWorld(project=self.project(), beads=[UI_BEAD])
        w = world.make_watcher()

        res1 = w.check_project("proj_demo")
        self.assertTrue(res1["woke"])
        self.assertEqual(len(world.wakes), 1)

        # Immediate re-check: the wake cooldown blocks a duplicate dispatch.
        res2 = w.check_project("proj_demo")
        self.assertEqual(res2["skip_reason"], "cooldown_active")
        self.assertEqual(len(world.wakes), 1)

        # After cooldown with an unchanged queue: signature dedupe, no wake.
        world.now += 121
        res3 = w.check_project("proj_demo")
        self.assertEqual(res3["skip_reason"], "queue_unchanged")
        self.assertEqual(len(world.wakes), 1)

        # A new ready Bead after cooldown routes and wakes again.
        world.beads_result = {"ok": True, "beads": [UI_BEAD, API_BEAD]}
        res4 = w.check_project("proj_demo")
        self.assertTrue(res4["woke"], res4)
        self.assertEqual(len(world.wakes), 2)
        # UI + API tie -> registration order picks frontend again.
        self.assertEqual(world.wakes[1][0], "harness:fe-1")


if __name__ == "__main__":
    unittest.main()