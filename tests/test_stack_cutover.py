"""Hermetic tests for the wp-bl9.3 approved stack cutover + Pulse seat auto-resume.

Coverage (all store-side and module-level; no live HTTP, no real spawns):

1. Store side: a human-approved proposal switches the primary Pack's stack and
   every registered seat's ``model_stack_id`` atomically inside the existing
   lock and attaches the cutover snapshot; a dismissal changes nothing;
   non-target Packs and legacy behavior are preserved.
2. :func:`projects.rebind_domain_alpha_seat_thread`: the default-seat lead
   mirror follows the rebind, non-default seats do not touch it, and the
   rebind is idempotent and validated.
3. ``stack_cutover.discover_live_registered_seats``: live validation
   (archived/dead/rotated exclusions, actual live role/project/pack), runtime
   alias dedup, legacy Packs yield nothing.
4. ``stack_cutover.execute_approved_cutover``: durable handoff onto the target
   stack, old threads marked ``rotated_to``, the ``stack_cutover`` pack event,
   retry idempotency (no duplicate spawns/wakes), unresolved-stack and
   demo-mode guards.
5. ``pulse.collect_auto_resume_threads``: live registered seats (including
   non-default, across Packs) join the manifest beside the unchanged legacy
   lead / interrupted-run / Den Lead entries, with no double resume.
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
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers_mod  # noqa: E402
import pulse as _pulse  # noqa: E402
import server as _server  # noqa: E402
import stack_cutover as _cutover  # noqa: E402

SARA_TID = "harness:run-old-1"
TORIN_TID = "harness:run-old-2"
ROWAN_TID = "harness:run-old-3"
VELA_TID = "harness:run-old-4"


def _write_text(path: pathlib.Path, text: str) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


class _CutoverBase(unittest.TestCase):
    """Tempfile-backed store + module patches; every helper passes explicit paths."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.repo = self.root / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)
        self.cfg_path = self.root / "wolfeden.json"
        self.den_lead_path = self.root / "den-lead.json"
        self.bridge_log = self.root / "bridge-log.jsonl"
        self.fake_sessions: list[dict] = []

        self._patches = [
            mock.patch.object(_projects, "PROJECTS_PATH", self.index_path),
            mock.patch.object(_projects, "PROJECTS_DIR", self.pdir),
            mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path),
            mock.patch.object(_server, "RUNS_DIR", self.runs_dir),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path),
            mock.patch.object(_server, "DEMO_MODE", False),
            mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.bridge_log),
            mock.patch.object(_server, "_list_sessions", side_effect=lambda *_a, **_kw: list(self.fake_sessions)),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    # --- store helpers ------------------------------------------------------

    def _load(self):
        return _projects.load_projects_state(path=self.index_path, projects_dir=self.pdir)

    def _create_project(self, **payload):
        payload.setdefault("name", "AcmeApp")
        payload.setdefault("slug", "acme-app")
        payload.setdefault("root_cwd", str(self.repo))
        payload.setdefault("model_stack_id", "claude")
        proj, _state = _projects.create_project(payload, path=self.index_path, projects_dir=self.pdir)
        return proj

    def _create_seated_project(self):
        """Primary Pack registers sara (default) + torin; both bound to live threads."""
        return self._create_project(
            lead_alpha_handle="sara",
            lead_thread_id=SARA_TID,
            packs=[
                {
                    "name": "Claude",
                    "slug": "claude",
                    "model_stack_id": "claude",
                    "state": "active",
                    "priority": 1,
                    "domain_alphas": [
                        {"handle": "sara", "domain": "web", "thread_id": SARA_TID, "role": "alpha"},
                        {"handle": "torin", "thread_id": TORIN_TID, "model_stack_id": "neon", "role": "beta"},
                    ],
                }
            ],
        )

    def _propose(self, pid, stack="basalt"):
        _projects.propose_model_stack(
            pid, {"proposed_stack_id": stack, "rationale": "cheaper fit"},
            path=self.index_path, projects_dir=self.pdir,
        )

    def _resolve(self, pid, decision):
        return _projects.resolve_model_stack_proposal(
            pid, decision, path=self.index_path, projects_dir=self.pdir
        )

    # --- session / meta / spawn helpers -------------------------------------

    def _sess(self, tid, *, role="alpha", model="claude-opus", status="running", **extra):
        d = {
            "id": tid,
            "source": "harness",
            "role": role,
            "model": model,
            "status": status,
            "cwd": str(self.repo),
            "label": tid.split(":", 1)[-1],
            "session_id": "sess-" + tid.split(":", 1)[-1],
        }
        d.update(extra)
        return d

    def _write_run_meta(self, run_id, **extra):
        meta = {
            "run_id": run_id,
            "label": run_id,
            "role": "alpha",
            "model": "claude-opus",
            "cwd": str(self.repo),
            "status": "running",
            "session_id": "sess-" + run_id,
        }
        meta.update(extra)
        return _write_text(self.runs_dir / ("%s.meta.json" % run_id), json.dumps(meta, indent=2))

    def _patch_spawn(self, run_ids):
        """Record ``_spawn_failover_takeover`` calls.

        ``state["fail_after"]`` (None by default) raises on the Nth spawn once N
        successes happened, so a test can fail one seat's spawn and clear the
        flag before the retry pass.
        """
        calls: list[dict] = []
        state: dict = {"n": 0, "fail_after": None}

        def _spawn(target_model, cwd, label, prompt_body, effort="", **kwargs):
            calls.append({"model": target_model, "cwd": cwd, "label": label,
                          "prompt": prompt_body, **kwargs})
            if state["fail_after"] is not None and state["n"] >= state["fail_after"]:
                raise RuntimeError("spawn boom")
            run_id = run_ids[state["n"] % len(run_ids)]
            state["n"] += 1
            return run_id

        patcher = mock.patch.object(_server, "_spawn_failover_takeover", side_effect=_spawn)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls, state

    def _patch_profiles(self, *profiles):
        state = {"profiles": [dict(p) for p in profiles]}
        patcher = mock.patch.object(_providers_mod, "load_profiles_state", side_effect=lambda *a, **k: state)
        patcher.start()
        self.addCleanup(patcher.stop)
        return state

    def _pack_events(self, pid):
        log = self.pdir / pid / "pack-events.jsonl"
        if not log.is_file():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _seed_den_lead(self, tid="harness:den-1", handle="wolfe"):
        _write_text(self.den_lead_path, json.dumps({"thread_id": tid, "alpha_handle": handle}))


# ---------------------------------------------------------------------------
# 1. Store side: approved proposal switches Pack + seats atomically
# ---------------------------------------------------------------------------


class TestResolveProposalStoreSide(_CutoverBase):
    def test_approve_switches_pack_and_seat_stacks_atomically(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self._propose(pid, "basalt")
        proj_out, resolved, _state = self._resolve(pid, "approve")

        self.assertEqual(proj_out["model_stack_id"], "basalt")
        primary = _projects.get_primary_pack(proj_out)
        self.assertEqual(primary["model_stack_id"], "basalt")
        seats = {s["handle"]: s for s in _projects._pack_seats(primary)}
        # Every registered seat inherits the approved Pack stack in the same write.
        self.assertEqual(seats["sara"]["model_stack_id"], "basalt")
        self.assertEqual(seats["torin"]["model_stack_id"], "basalt")
        # The mirrors follow the primary Pack; the binding is preserved.
        self.assertEqual(proj_out["lead_thread_id"], SARA_TID)
        self.assertEqual(proj_out["lead_alpha_handle"], "sara")
        self.assertIsNone(proj_out["pending_stack_proposal"])

        # Persisted atomically: a fresh load sees the switched record.
        st = self._load()
        prim2 = _projects.get_primary_pack(next(p for p in st["projects"] if p["id"] == pid))
        self.assertEqual([s["model_stack_id"] for s in _projects._pack_seats(prim2)], ["basalt", "basalt"])

        # The cutover snapshot drives the thread-side handoff.
        cut = resolved["cutover"]
        self.assertEqual(cut["pack_id"], primary["id"])
        self.assertEqual(cut["approved_stack_id"], "basalt")
        by_handle = {s["handle"]: s for s in cut["seats"]}
        self.assertTrue(by_handle["sara"]["is_default"])
        self.assertFalse(by_handle["torin"]["is_default"])
        self.assertEqual(by_handle["sara"]["thread_id"], SARA_TID)
        self.assertEqual(by_handle["torin"]["thread_id"], TORIN_TID)

    def test_dismiss_changes_nothing(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self._propose(pid, "basalt")
        proj_out, resolved, _state = self._resolve(pid, "dismiss")

        self.assertEqual(resolved["status"], "dismissed")
        self.assertEqual(proj_out["model_stack_id"], "claude")
        self.assertNotIn("cutover", resolved)
        primary = _projects.get_primary_pack(proj_out)
        self.assertEqual(primary["model_stack_id"], "claude")
        seats = {s["handle"]: s for s in _projects._pack_seats(primary)}
        self.assertEqual(seats["sara"]["model_stack_id"], "claude")
        self.assertEqual(seats["torin"]["model_stack_id"], "neon")  # own stack kept
        self.assertIsNone(proj_out["pending_stack_proposal"])

        # And the executor is a no-op for a dismissed resolution: no wakes.
        calls, _state = self._patch_spawn(["run-new-1"])
        summary = _cutover.execute_approved_cutover(_server, proj_out, resolved, sessions=[])
        self.assertTrue(summary["ok"])
        self.assertEqual(summary.get("skipped"), "not_approved")
        self.assertEqual(calls, [])

    def test_approve_leaves_independent_non_target_pack_untouched(self):
        proj = self._create_project(
            lead_alpha_handle="sara",
            lead_thread_id=SARA_TID,
            pack_policy={"mode": "simultaneous", "auto_failover": False},
            packs=[
                {"name": "Claude", "slug": "claude", "model_stack_id": "claude", "state": "active",
                 "priority": 1,
                 "domain_alphas": [{"handle": "sara", "thread_id": SARA_TID, "role": "alpha"}]},
                {"name": "Neon", "slug": "neon", "model_stack_id": "neon", "state": "active",
                 "priority": 2,
                 "domain_alphas": [{"handle": "torin", "thread_id": TORIN_TID, "role": "alpha"}]},
            ],
        )
        pid = proj["id"]
        primary_id = _projects.get_primary_pack(proj)["id"]
        self._propose(pid, "basalt")
        proj_out, resolved, _state = self._resolve(pid, "approve")

        packs = {str(p.get("slug")): p for p in proj_out["packs"]}
        self.assertEqual(packs["claude"]["model_stack_id"], "basalt")
        self.assertEqual(_projects._pack_seats(packs["claude"])[0]["model_stack_id"], "basalt")
        # The explicitly independent non-target Pack keeps its own stack and seats.
        self.assertEqual(packs["neon"]["model_stack_id"], "neon")
        self.assertEqual(_projects._pack_seats(packs["neon"])[0]["model_stack_id"], "neon")
        self.assertEqual(_projects.get_primary_pack(proj_out)["id"], primary_id)
        self.assertEqual(resolved["cutover"]["pack_id"], primary_id)

    def test_legacy_project_keeps_legacy_behavior(self):
        proj = self._create_project(lead_alpha_handle="sara", lead_thread_id=SARA_TID)
        pid = proj["id"]
        self._propose(pid, "basalt")
        proj_out, resolved, _state = self._resolve(pid, "approve")

        self.assertEqual(proj_out["model_stack_id"], "basalt")
        # No registered seats -> no cutover snapshot, no thread-side action.
        self.assertNotIn("cutover", resolved)
        calls, _state = self._patch_spawn(["run-new-1"])
        summary = _cutover.execute_approved_cutover(_server, proj_out, resolved, sessions=[])
        self.assertTrue(summary["ok"])
        self.assertEqual(summary.get("skipped"), "no_registered_seats")
        self.assertEqual(calls, [])


# ---------------------------------------------------------------------------
# 2. Seat thread rebind helper
# ---------------------------------------------------------------------------


class TestRebindSeatThread(_CutoverBase):
    def _seated(self):
        proj = self._create_seated_project()
        return proj, _projects.get_primary_pack(proj)["id"]

    def test_rebind_default_seat_moves_lead_mirror(self):
        proj, pack_id = self._seated()
        new_tid = "harness:run-new-1"
        proj_out, state = _projects.rebind_domain_alpha_seat_thread(
            proj["id"], pack_id, "sara", new_tid, path=self.index_path, projects_dir=self.pdir
        )
        primary = _projects.get_primary_pack(proj_out)
        seats = {s["handle"]: s for s in _projects._pack_seats(primary)}
        self.assertEqual(seats["sara"]["thread_id"], new_tid)
        # Default seat: the Pack lead mirror and the project mirror follow.
        self.assertEqual(primary["lead_thread_id"], new_tid)
        self.assertEqual(proj_out["lead_thread_id"], new_tid)
        self.assertEqual(state["thread_projects"].get(new_tid), proj["id"])
        self.assertEqual(proj_out["thread_packs"].get(new_tid), pack_id)
        # The non-default seat is untouched.
        self.assertEqual(seats["torin"]["thread_id"], TORIN_TID)
        # Persisted.
        st = self._load()
        prim2 = _projects.get_primary_pack(next(p for p in st["projects"] if p["id"] == proj["id"]))
        self.assertEqual(prim2["lead_thread_id"], new_tid)

    def test_rebind_non_default_keeps_lead(self):
        proj, pack_id = self._seated()
        new_tid = "harness:run-new-2"
        proj_out, state = _projects.rebind_domain_alpha_seat_thread(
            proj["id"], pack_id, "torin", new_tid, path=self.index_path, projects_dir=self.pdir
        )
        primary = _projects.get_primary_pack(proj_out)
        self.assertEqual(primary["lead_thread_id"], SARA_TID)
        self.assertEqual(proj_out["lead_thread_id"], SARA_TID)
        self.assertEqual(proj_out["thread_packs"].get(new_tid), pack_id)
        self.assertEqual(state["thread_projects"].get(new_tid), proj["id"])

    def test_rebind_idempotent_and_validated(self):
        proj, pack_id = self._seated()
        # Rebinding to the seat's current thread is a no-op that still returns.
        proj_out, _state = _projects.rebind_domain_alpha_seat_thread(
            proj["id"], pack_id, "sara", SARA_TID, path=self.index_path, projects_dir=self.pdir
        )
        self.assertEqual(_projects.get_primary_pack(proj_out)["lead_thread_id"], SARA_TID)
        with self.assertRaises(LookupError):
            _projects.rebind_domain_alpha_seat_thread(proj["id"], pack_id, "nobody", "harness:x",
                                                      path=self.index_path, projects_dir=self.pdir)
        with self.assertRaises(LookupError):
            _projects.rebind_domain_alpha_seat_thread(proj["id"], "pack_nope", "sara", "harness:x",
                                                      path=self.index_path, projects_dir=self.pdir)
        with self.assertRaises(ValueError):
            _projects.rebind_domain_alpha_seat_thread(proj["id"], pack_id, "sara", "  ",
                                                      path=self.index_path, projects_dir=self.pdir)
        with self.assertRaises(ValueError):
            _projects.rebind_domain_alpha_seat_thread(proj["id"], "", "sara", "harness:x",
                                                      path=self.index_path, projects_dir=self.pdir)


# ---------------------------------------------------------------------------
# 3. Discovery: live validation, alias dedup, exclusions
# ---------------------------------------------------------------------------


class TestDiscoverLiveSeats(_CutoverBase):
    def _disc(self, proj, pack):
        return _cutover.discover_live_registered_seats(_server, proj, pack, sessions=self.fake_sessions)

    def test_live_alpha_seats_discovered(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        self.fake_sessions = [
            self._sess(SARA_TID),
            self._sess(TORIN_TID, role="alpha"),
        ]
        discs = self._disc(proj, pack)
        by_handle = {d["handle"]: d for d in discs}
        self.assertEqual(set(by_handle), {"sara", "torin"})
        self.assertTrue(by_handle["sara"]["is_default"])
        self.assertFalse(by_handle["torin"]["is_default"])
        self.assertEqual(by_handle["sara"]["registered_thread_id"], SARA_TID)
        self.assertEqual(by_handle["sara"]["thread_id"], SARA_TID)

    def test_archived_dead_and_unbound_excluded(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        self.fake_sessions = [
            self._sess(SARA_TID, archived=True),
            self._sess(TORIN_TID, status="stopped"),
        ]
        self.assertEqual(self._disc(proj, pack), [])

    def test_rotated_seat_resolves_to_live_leaf(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        leaf_tid = "harness:run-new-1"
        self.fake_sessions = [
            self._sess(SARA_TID, status="done", rotated_to=leaf_tid),
            self._sess(leaf_tid, model="claude-sonnet"),
            self._sess(TORIN_TID, role="alpha"),
        ]
        discs = self._disc(proj, pack)
        by_handle = {d["handle"]: d for d in discs}
        self.assertEqual(by_handle["sara"]["thread_id"], leaf_tid)

    def test_actual_live_role_project_and_pack_validated(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        # Registry says alpha/beta; the live threads decide — beta/pup never cross.
        self.fake_sessions = [self._sess(SARA_TID, role="beta"), self._sess(TORIN_TID, role="pup")]
        self.assertEqual(self._disc(proj, pack), [])
        # An undetectable role still passes the binding/liveness validation.
        self.fake_sessions = [self._sess(SARA_TID, role=""), self._sess(TORIN_TID, role="alpha")]
        self.assertEqual({d["handle"] for d in self._disc(proj, pack)}, {"sara", "torin"})
        # A session attributed to ANOTHER REAL project never crosses. (An
        # unknown pid is pruned from ``thread_projects`` on load, so the other
        # project must exist for the attribution to stick.)
        other = self._create_project(name="OtherApp", slug="other-app")
        st = self._load()
        st["thread_projects"][TORIN_TID] = other["id"]
        _write_text(self.index_path, json.dumps(st))
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID)]
        self.assertEqual({d["handle"] for d in self._disc(proj, pack)}, {"sara"})

    def test_runtime_alias_dedup(self):
        proj = self._create_project(
            lead_alpha_handle="sara",
            lead_thread_id=SARA_TID,
            packs=[{
                "name": "Claude", "slug": "claude", "model_stack_id": "claude", "state": "active",
                "priority": 1,
                "domain_alphas": [
                    {"handle": "sara", "thread_id": SARA_TID, "role": "alpha"},
                    {"handle": "vela", "thread_id": "harness:run-old-1-alias", "role": "alpha"},
                ],
            }],
        )
        pack = _projects.get_primary_pack(proj)
        self.fake_sessions = [self._sess(SARA_TID, alias_ids=["harness:run-old-1-alias"])]
        discs = self._disc(proj, pack)
        self.assertEqual(len(discs), 1)
        self.assertEqual(discs[0]["handle"], "sara")
        self.assertEqual(discs[0]["thread_id"], SARA_TID)

    def test_legacy_pack_without_seats_yields_nothing(self):
        proj = self._create_project(lead_alpha_handle="sara", lead_thread_id=SARA_TID)
        pack = _projects.get_primary_pack(proj) or {}
        self.fake_sessions = [self._sess(SARA_TID)]
        self.assertEqual(self._disc(proj, pack), [])


# ---------------------------------------------------------------------------
# 4. execute_approved_cutover: durable handoff + retry idempotency
# ---------------------------------------------------------------------------


class TestExecuteApprovedCutover(_CutoverBase):
    def _approve(self, pid, stack="basalt"):
        self._propose(pid, stack)
        return self._resolve(pid, "approve")[:2]

    def _live_seats(self):
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha")]
        self._write_run_meta("run-old-1")
        self._write_run_meta("run-old-2")

    def _assert_seats_rebound(self, pid, sara_tid, torin_tid):
        st = self._load()
        prim = _projects.get_primary_pack(next(p for p in st["projects"] if p["id"] == pid))
        seats = {s["handle"]: s for s in _projects._pack_seats(prim)}
        self.assertEqual(seats["sara"]["thread_id"], sara_tid)
        self.assertEqual(seats["torin"]["thread_id"], torin_tid)
        self.assertEqual(prim["lead_thread_id"], sara_tid)  # default-seat mirror follows

    def test_handoff_spawns_on_target_model_and_rebinds(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self._live_seats()
        calls, _state = self._patch_spawn(["run-new-1", "run-new-2"])
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        proj_after, resolved = self._approve(pid)

        summary = _cutover.execute_approved_cutover(_server, proj_after, resolved, sessions=self.fake_sessions)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["target_model"], "claude-sonnet")
        self.assertEqual([s["action"] for s in summary["seats"]], ["handed_off", "handed_off"])
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call["model"], "claude-sonnet")
            self.assertEqual(call["cwd"], str(self.repo))
            self.assertEqual(call["role"], "alpha")
            self.assertEqual(call["project_id"], pid)
            self.assertIn("[WolfeDen Stack Cutover]", call["prompt"])
        self.assertEqual({c["alpha_handle"] for c in calls}, {"sara", "torin"})
        self.assertTrue(all("Stack Cutover" in c["label"] for c in calls))

        # Bindings preserved on the new threads; default-seat mirror follows.
        self._assert_seats_rebound(pid, "harness:run-new-1", "harness:run-new-2")
        # Old threads marked rotated (Den-Lead failover pattern).
        for old_run, new_run in (("run-old-1", "run-new-1"), ("run-old-2", "run-new-2")):
            meta = json.loads((self.runs_dir / ("%s.meta.json" % old_run)).read_text(encoding="utf-8"))
            self.assertEqual(meta["rotated_to"], "harness:%s" % new_run)
            self.assertEqual(meta["rotation_reason"], "stack_cutover")
        # Durable audit event with the per-seat results.
        cutovers = [e for e in self._pack_events(pid) if e.get("event") == "stack_cutover"]
        self.assertEqual(len(cutovers), 1)
        self.assertEqual(cutovers[0]["approved_stack_id"], "basalt")
        self.assertEqual([s["action"] for s in cutovers[0]["seats"]], ["handed_off", "handed_off"])

    def test_retry_after_partial_error_does_not_double_spawn(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self._live_seats()
        # First pass: sara hands off, torin's spawn fails.
        calls, spawn_state = self._patch_spawn(["run-new-1", "run-new-2"])
        spawn_state["fail_after"] = 1
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        _proj_after, resolved = self._approve(pid)
        summary1 = _cutover.execute_approved_cutover(_server, _proj_after, resolved, sessions=self.fake_sessions)
        self.assertFalse(summary1["ok"])
        self.assertEqual([s["action"] for s in summary1["seats"]], ["handed_off", "spawn_failed"])
        self.assertEqual(len([c for c in calls if c.get("alpha_handle") == "sara"]), 1)

        # Retry: sara's new thread is live on the target model; torin still on the old one.
        spawn_state["fail_after"] = None
        self.fake_sessions = [
            self._sess("harness:run-new-1", model="claude-sonnet"),
            self._sess(SARA_TID, status="done", rotated_to="harness:run-new-1"),
            self._sess(TORIN_TID, role="alpha"),
        ]
        summary2 = _cutover.execute_approved_cutover(_server, _proj_after, resolved, sessions=self.fake_sessions)
        self.assertTrue(summary2["ok"])
        actions = {s["handle"]: s["action"] for s in summary2["seats"]}
        self.assertEqual(actions["sara"], "already_on_stack")  # never re-spawned
        self.assertEqual(actions["torin"], "handed_off")
        self.assertEqual(len([c for c in calls if c.get("alpha_handle") == "sara"]), 1)
        self._assert_seats_rebound(pid, "harness:run-new-1", "harness:run-new-2")

    def test_seat_already_on_target_stack_never_spawns(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self.fake_sessions = [self._sess(SARA_TID, model="claude-sonnet"), self._sess(TORIN_TID, role="alpha")]
        calls, _state = self._patch_spawn(["run-new-1"])
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        _proj_after, resolved = self._approve(pid)
        summary = _cutover.execute_approved_cutover(_server, _proj_after, resolved, sessions=self.fake_sessions)
        actions = {s["handle"]: s["action"] for s in summary["seats"]}
        self.assertEqual(actions["sara"], "already_on_stack")
        self.assertEqual(actions["torin"], "handed_off")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["alpha_handle"], "torin")

    def test_unresolved_stack_model_refuses_to_spawn(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self._live_seats()
        calls, _state = self._patch_spawn(["run-new-1"])
        self._patch_profiles()  # no basalt profile
        _proj_after, resolved = self._approve(pid)
        summary = _cutover.execute_approved_cutover(_server, _proj_after, resolved, sessions=self.fake_sessions)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary.get("reason"), "stack_model_unresolved")
        self.assertEqual(calls, [])
        self.assertEqual(self._pack_events(pid), [])

    def test_demo_mode_is_read_only(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self._live_seats()
        calls, _state = self._patch_spawn(["run-new-1"])
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        _proj_after, resolved = self._approve(pid)
        with mock.patch.object(_server, "DEMO_MODE", True):
            summary = _cutover.execute_approved_cutover(_server, _proj_after, resolved, sessions=self.fake_sessions)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary.get("skipped"), "demo_mode")
        self.assertEqual(calls, [])


# ---------------------------------------------------------------------------
# 5. Pulse collect: registered seats join the manifest without double resume
# ---------------------------------------------------------------------------


class TestPulseSeatCollection(_CutoverBase):
    def _collect(self, affected, active_runs=None):
        return _pulse.collect_auto_resume_threads(_server, affected, active_runs=active_runs)

    def test_non_default_seats_collected_across_packs(self):
        proj = self._create_project(
            lead_alpha_handle="sara",
            lead_thread_id=SARA_TID,
            pack_policy={"mode": "simultaneous", "auto_failover": False},
            packs=[
                {"name": "Claude", "slug": "claude", "model_stack_id": "claude", "state": "active",
                 "priority": 1,
                 "domain_alphas": [
                     {"handle": "sara", "thread_id": SARA_TID, "role": "alpha"},
                     {"handle": "torin", "thread_id": TORIN_TID, "role": "alpha"},
                 ]},
                {"name": "Neon", "slug": "neon", "model_stack_id": "neon", "state": "active",
                 "priority": 2,
                 "domain_alphas": [
                     {"handle": "rowan", "thread_id": ROWAN_TID, "role": "alpha"},
                     {"handle": "vela", "thread_id": VELA_TID, "role": "alpha"},
                 ]},
            ],
        )
        self.fake_sessions = [
            self._sess(SARA_TID), self._sess(TORIN_TID),
            self._sess(ROWAN_TID), self._sess(VELA_TID),
        ]
        entries = self._collect([{"id": proj["id"], "active_run_ids": []}], active_runs=[])
        tids = [e["lead_thread_id"] for e in entries]
        self.assertEqual(len(tids), len(set(tids)))  # no double resume
        self.assertEqual(set(tids), {SARA_TID, TORIN_TID, ROWAN_TID, VELA_TID})
        by_tid = {e["lead_thread_id"]: e for e in entries}
        # The default seat equals the Pack lead: one entry, legacy lead shape.
        self.assertEqual(by_tid[SARA_TID]["role"], "alpha")
        # Non-default seats ride along with their handle + project context.
        for tid, handle in ((TORIN_TID, "torin"), (ROWAN_TID, "rowan"), (VELA_TID, "vela")):
            self.assertEqual(by_tid[tid]["lead_alpha_handle"], handle)
            self.assertEqual(by_tid[tid]["project_id"], proj["id"])
            self.assertEqual(by_tid[tid]["role"], "alpha")

    def test_legacy_project_entries_unchanged(self):
        proj = self._create_project(lead_alpha_handle="sara", lead_thread_id=SARA_TID)
        self.fake_sessions = [self._sess(SARA_TID)]
        entries = self._collect([{"id": proj["id"], "active_run_ids": []}], active_runs=[])
        self.assertEqual([e["lead_thread_id"] for e in entries], [SARA_TID])
        self.assertEqual(entries[0]["role"], "alpha")
        self.assertEqual(entries[0]["lead_alpha_handle"], "sara")

    def test_archived_and_dead_seats_not_collected(self):
        proj = self._create_seated_project()
        self.fake_sessions = [self._sess(SARA_TID, archived=True), self._sess(TORIN_TID, status="failed")]
        entries = self._collect([{"id": proj["id"], "active_run_ids": []}], active_runs=[])
        # The legacy lead loop keeps its (liveness-free) mirror entry; seats that
        # are not live never join through the new seat collection.
        self.assertEqual([e["lead_thread_id"] for e in entries], [SARA_TID])

    def test_running_seat_threads_keep_legacy_interrupted_shape(self):
        proj = self._create_seated_project()
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha")]
        runs = [
            {"id": SARA_TID, "project_id": proj["id"], "role": "alpha", "label": "sara"},
            {"id": TORIN_TID, "project_id": proj["id"], "role": "beta", "label": "torin"},
        ]
        entries = self._collect([{"id": proj["id"], "active_run_ids": [SARA_TID, TORIN_TID]}], active_runs=runs)
        tids = [e["lead_thread_id"] for e in entries]
        self.assertEqual(len(tids), len(set(tids)))
        by_tid = {e["lead_thread_id"]: e for e in entries}
        # Legacy semantics preserved: the interrupted loop claims running seats
        # first; the seat collection never duplicates them.
        self.assertTrue(by_tid[TORIN_TID].get("interrupted_self"))
        self.assertEqual(by_tid[TORIN_TID]["role"], "beta")
        self.assertEqual(by_tid[SARA_TID]["role"], "alpha")

    def test_den_lead_entry_preserved_beside_seats(self):
        proj = self._create_seated_project()
        self._seed_den_lead(tid="harness:den-1")
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha"),
                              self._sess("harness:den-1", role="den_lead")]
        entries = self._collect([{"id": proj["id"], "active_run_ids": []}], active_runs=[])
        den = [e for e in entries if e.get("role") == "den_lead"]
        self.assertEqual(len(den), 1)
        self.assertEqual(den[0]["lead_thread_id"], "harness:den-1")
        self.assertEqual(den[0]["project_id"], "den")
        tids = [e["lead_thread_id"] for e in entries]
        self.assertEqual(len(tids), len(set(tids)))

    def test_collect_without_active_runs_still_gathers_seats(self):
        # Legacy call shape (active_runs=None): leads + registered seats, no crash.
        proj = self._create_seated_project()
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha")]
        entries = self._collect([{"id": proj["id"], "active_run_ids": []}])
        self.assertEqual({e["lead_thread_id"] for e in entries}, {SARA_TID, TORIN_TID})


if __name__ == "__main__":
    unittest.main(verbosity=2)