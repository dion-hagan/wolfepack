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
6. wp-bl9.3 (M3): discovery demands POSITIVE evidence on the live leaf — role
   ``alpha``, ``thread_projects`` and ``thread_packs`` attribution equal to the
   target project/Pack; a leaf missing any of the three never crosses.
7. wp-bl9.3 (S2): ``resolve_stack_alpha_model`` delegates to
   ``server._resolve_project_alpha_model`` and fails closed on a resolver or
   validator exception, a missing resolver/validator and an unattributable
   (unknown-stack) pick.
8. wp-bl9.3 (M1/M2): rotation capability is pre-validated BEFORE any spawn
   (``rotation_unsupported`` / ``rotation_meta_missing`` / mark failure never
   report a silent handoff; ``rotation_marked`` rides on every result), the
   durable per-seat ``cutover_state`` (pending/handed_off/failed) survives a
   partial cutover, ``retry_pending_seat_cutovers`` re-attempts only owed
   seats, offline seats stay retryable, an event-log failure is reported, and
   both durable retry paths (seat launch + Pulse boot resume) complete them.
9. wp-bl9.3 (S1): a seat is never rebound onto a thread already attributed to
   another project or another Pack; the rejection leaves the record untouched.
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

import bootstrap_contract as _bootstrap_contract  # noqa: E402
import bridge as _bridge  # noqa: E402
import prompt_reminders as _prompt_reminders  # noqa: E402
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

    # --- thread attribution helpers (wp-bl9.3 M3) ---------------------------

    def _fresh_proj(self, pid):
        """The live store record for ``pid`` (discovery reads thread_packs from it)."""
        return next(p for p in self._load()["projects"] if p["id"] == pid)

    def _write_thread_projects(self, tid, pid):
        """Attribute ``tid`` to ``pid`` in the index ``thread_projects`` map."""
        st = self._load()
        st["thread_projects"][tid] = pid
        _write_text(self.index_path, json.dumps(st))

    def _write_thread_packs(self, pid, tid, pack_id):
        """Attribute ``tid`` to ``pack_id`` in the project manifest ``thread_packs``."""
        manifest_path = self.pdir / pid / "project.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        tp = manifest.get("thread_packs")
        if not isinstance(tp, dict):
            tp = {}
        tp[tid] = pack_id
        manifest["thread_packs"] = tp
        _write_text(manifest_path, json.dumps(manifest))

    def _attribute_thread(self, pid, tid, pack_id):
        """Give ``tid`` both attributions the way a seat rebind would.

        Returns the fresh store record: M3 discovery reads ``thread_packs``
        from the record the caller passes, so callers must re-read after this.
        """
        self._write_thread_packs(pid, tid, pack_id)
        self._write_thread_projects(tid, pid)
        return self._fresh_proj(pid)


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
        # wp-bl9.3 (M3): a rebind attributes the rotation leaf to the project
        # and Pack — discovery demands that positive attribution on the leaf.
        proj = self._attribute_thread(proj["id"], leaf_tid, pack["id"])
        pack = _projects.get_primary_pack(proj)
        discs = self._disc(proj, pack)
        by_handle = {d["handle"]: d for d in discs}
        self.assertEqual(by_handle["sara"]["thread_id"], leaf_tid)

    def test_actual_live_role_project_and_pack_validated(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        # Registry says alpha/beta; the live threads decide — beta/pup never cross.
        self.fake_sessions = [self._sess(SARA_TID, role="beta"), self._sess(TORIN_TID, role="pup")]
        self.assertEqual(self._disc(proj, pack), [])
        # wp-bl9.3 (M3): a MISSING/EMPTY live role never crosses either — the
        # role must POSITIVELY be "alpha", not merely absent-a-mismatch.
        self.fake_sessions = [self._sess(SARA_TID, role=""), self._sess(TORIN_TID, role="alpha")]
        self.assertEqual({d["handle"] for d in self._disc(proj, pack)}, {"torin"})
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
        # wp-bl9.3 (M1): torin's handoff spawn is only allowed when the old
        # thread's rotation can be pre-validated — its harness meta must exist.
        self._write_run_meta("run-old-2")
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
        # wp-bl9.3 (M4.1): every seat ran at the checkpoint — they were
        # INTERRUPTED, so each owes its restart a resume turn.
        entries = self._collect(
            [{"id": proj["id"], "active_run_ids": [SARA_TID, TORIN_TID, ROWAN_TID, VELA_TID]}],
            active_runs=[],
        )
        tids = [e["lead_thread_id"] for e in entries]
        self.assertEqual(len(tids), len(set(tids)))  # no double resume
        self.assertEqual(set(tids), {SARA_TID, TORIN_TID, ROWAN_TID, VELA_TID})
        by_tid = {e["lead_thread_id"]: e for e in entries}
        # The default seat equals the Pack lead: one entry, legacy lead shape.
        self.assertEqual(by_tid[SARA_TID]["role"], "alpha")
        # Non-default seats ride along with their handle + project context.
        for tid, handle in ((TORIN_TID, "torin"), (VELA_TID, "vela")):
            self.assertEqual(by_tid[tid]["lead_alpha_handle"], handle)
            self.assertEqual(by_tid[tid]["project_id"], proj["id"])
            self.assertEqual(by_tid[tid]["role"], "alpha")
            self.assertTrue(by_tid[tid].get("interrupted_self"))
            self.assertEqual(by_tid[tid]["active_run_ids"], [tid])
        # rowan is the Neon Pack's default seat — its thread equals the Pack
        # lead, so it rides the legacy Pack-lead mirror (still exactly one
        # entry: the seat block never double-resumes it).
        self.assertEqual(by_tid[ROWAN_TID]["lead_alpha_handle"], "rowan")
        self.assertEqual(by_tid[ROWAN_TID]["project_id"], proj["id"])
        self.assertEqual(by_tid[ROWAN_TID]["role"], "alpha")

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
        # Legacy call shape (active_runs=None): leads + registered seats, no
        # crash. wp-bl9.3 (M4.1): torin is gathered because it was interrupted
        # at the checkpoint — an idle seat without a cutover debt is not woken.
        proj = self._create_seated_project()
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha")]
        entries = self._collect([{"id": proj["id"], "active_run_ids": [TORIN_TID]}])
        self.assertEqual({e["lead_thread_id"] for e in entries}, {SARA_TID, TORIN_TID})
        by_tid = {e["lead_thread_id"]: e for e in entries}
        self.assertTrue(by_tid[TORIN_TID].get("interrupted_self"))
        self.assertEqual(by_tid[TORIN_TID]["lead_alpha_handle"], "torin")

    def test_idle_seats_not_collected_without_cutover_debt(self):
        # wp-bl9.3 (M4.1): a live registered seat that was NOT interrupted at
        # the checkpoint and owes no cutover is not woken by a restart.
        proj = self._create_seated_project()
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha")]
        entries = self._collect([{"id": proj["id"], "active_run_ids": []}], active_runs=[])
        tids = {e["lead_thread_id"] for e in entries}
        # Only the legacy lead mirror rides along; torin stays idle.
        self.assertEqual(tids, {SARA_TID})

    def test_pending_cutover_seat_collected_even_when_idle(self):
        # wp-bl9.3 (M4.1/M2): a seat that owes a durable pending/failed cutover
        # is collected even when idle — the resume manifest carries its debt.
        proj = self._create_seated_project()
        pid = proj["id"]
        pack_id = _projects.get_primary_pack(proj)["id"]
        _projects.set_seat_cutover_state(
            pid, pack_id, "torin", "pending", stack_id="basalt",
            path=self.index_path, projects_dir=self.pdir,
        )
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha")]
        entries = self._collect([{"id": pid, "active_run_ids": []}], active_runs=[])
        by_tid = {e["lead_thread_id"]: e for e in entries}
        self.assertEqual(set(by_tid), {SARA_TID, TORIN_TID})
        self.assertEqual(by_tid[TORIN_TID]["lead_alpha_handle"], "torin")
        self.assertEqual(by_tid[TORIN_TID]["stack_cutover_state"], "pending")
        # Idle: no interrupt context rides on the entry.
        self.assertEqual(by_tid[TORIN_TID]["active_run_ids"], [])
        self.assertNotIn("interrupted_self", by_tid[TORIN_TID])

    def test_offline_seat_with_cutover_debt_collected(self):
        # wp-bl9.3 (M4.1): an OFFLINE seat that still owes a cutover is
        # collected through its registered thread id — the handoff completes
        # on the seat-launch / boot-retry path, not here.
        proj = self._create_seated_project()
        pid = proj["id"]
        pack_id = _projects.get_primary_pack(proj)["id"]
        _projects.set_seat_cutover_state(
            pid, pack_id, "torin", "failed", stack_id="basalt",
            path=self.index_path, projects_dir=self.pdir,
        )
        self.fake_sessions = [self._sess(SARA_TID)]  # torin is offline
        entries = self._collect([{"id": pid, "active_run_ids": []}], active_runs=[])
        by_tid = {e["lead_thread_id"]: e for e in entries}
        self.assertEqual(set(by_tid), {SARA_TID, TORIN_TID})
        self.assertEqual(by_tid[TORIN_TID]["lead_alpha_handle"], "torin")
        self.assertEqual(by_tid[TORIN_TID]["stack_cutover_state"], "failed")
        self.assertEqual(by_tid[TORIN_TID]["active_run_ids"], [])

    def test_interrupted_offline_seat_collected(self):
        # wp-bl9.3 (M4.1): a seat that ran at the checkpoint but whose thread
        # is no longer live is still collected (interrupted), debt or no debt.
        proj = self._create_seated_project()
        self.fake_sessions = []  # nothing live
        entries = self._collect([{"id": proj["id"], "active_run_ids": [TORIN_TID]}], active_runs=[])
        by_tid = {e["lead_thread_id"]: e for e in entries}
        self.assertIn(TORIN_TID, by_tid)
        self.assertEqual(by_tid[TORIN_TID]["lead_alpha_handle"], "torin")
        self.assertTrue(by_tid[TORIN_TID].get("interrupted_self"))
        self.assertEqual(by_tid[TORIN_TID]["active_run_ids"], [TORIN_TID])

    def test_session_snapshot_refreshed_per_project(self):
        # wp-bl9.3 (M4.2): each project's seat block gets its OWN fresh session
        # snapshot — one list cached across projects goes stale between them.
        p1 = self._create_seated_project()
        rowan_tid = "harness:run-old-9"
        leaf_tid = "harness:run-new-9"
        p2 = self._create_project(
            name="BetaApp", slug="beta-app",
            lead_alpha_handle="rowan", lead_thread_id=rowan_tid,
            packs=[{
                "name": "Claude", "slug": "claude", "model_stack_id": "claude", "state": "active",
                "priority": 1,
                "domain_alphas": [{"handle": "rowan", "thread_id": rowan_tid, "role": "alpha"}],
            }],
        )
        pack_id2 = _projects.get_primary_pack(p2)["id"]
        # p2's seat owes a pending cutover; its registered thread already
        # rotated to a leaf that ONLY the second snapshot shows.
        _projects.set_seat_cutover_state(
            p2["id"], pack_id2, "rowan", "pending", stack_id="basalt",
            path=self.index_path, projects_dir=self.pdir,
        )
        self._attribute_thread(p2["id"], leaf_tid, pack_id2)
        snapshots = [
            [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha")],
            [self._sess(rowan_tid, status="done", rotated_to=leaf_tid),
             self._sess(leaf_tid, model="claude-sonnet")],
        ]
        calls = {"n": 0}

        def _snap():
            calls["n"] += 1
            return snapshots[min(calls["n"] - 1, len(snapshots) - 1)]

        with mock.patch.object(_server, "_list_sessions", side_effect=_snap):
            entries = self._collect(
                [{"id": p1["id"], "active_run_ids": []}, {"id": p2["id"], "active_run_ids": []}],
                active_runs=[],
            )
        # One fresh snapshot per project — never one cached list.
        self.assertEqual(calls["n"], 2)
        by_tid = {e["lead_thread_id"]: e for e in entries}
        # The stale cached list would never see p2's rotated leaf: the seat is
        # discovered on the fresh snapshot and collected with its cutover debt.
        self.assertIn(leaf_tid, by_tid)
        self.assertEqual(by_tid[leaf_tid]["lead_alpha_handle"], "rowan")
        self.assertEqual(by_tid[leaf_tid]["stack_cutover_state"], "pending")


# ---------------------------------------------------------------------------
# 6. wp-bl9.3 (M3): discovery demands POSITIVE attribution on the live leaf
# ---------------------------------------------------------------------------


class TestDiscoverPositiveAttribution(_CutoverBase):
    """A rotation leaf is admitted only on positive evidence — three checks."""

    def _rotated_leaf(self, leaf_tid="harness:run-new-1"):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        self.fake_sessions = [
            self._sess(SARA_TID, status="done", rotated_to=leaf_tid),
            self._sess(leaf_tid, model="claude-sonnet"),
            self._sess(TORIN_TID, role="alpha"),
        ]
        return proj, pack, leaf_tid

    def _disc(self, proj, pack):
        return _cutover.discover_live_registered_seats(_server, proj, pack, sessions=self.fake_sessions)

    def test_leaf_missing_thread_packs_rejected(self):
        proj, pack, leaf_tid = self._rotated_leaf()
        self._write_thread_projects(leaf_tid, proj["id"])  # project yes, Pack no
        proj = self._fresh_proj(proj["id"])
        self.assertEqual({d["handle"] for d in self._disc(proj, pack)}, {"torin"})

    def test_leaf_missing_thread_projects_rejected(self):
        proj, pack, leaf_tid = self._rotated_leaf()
        self._write_thread_packs(proj["id"], leaf_tid, pack["id"])  # Pack yes, project no
        proj = self._fresh_proj(proj["id"])
        self.assertEqual({d["handle"] for d in self._disc(proj, pack)}, {"torin"})

    def test_leaf_empty_role_rejected(self):
        proj, pack, leaf_tid = self._rotated_leaf()
        self.fake_sessions[1] = self._sess(leaf_tid, role="", model="claude-sonnet")
        proj = self._attribute_thread(proj["id"], leaf_tid, pack["id"])
        self.assertEqual({d["handle"] for d in self._disc(proj, pack)}, {"torin"})

    def test_leaf_fully_attributed_discovered(self):
        proj, pack, leaf_tid = self._rotated_leaf()
        proj = self._attribute_thread(proj["id"], leaf_tid, pack["id"])
        by_handle = {d["handle"]: d for d in self._disc(proj, pack)}
        self.assertEqual(set(by_handle), {"sara", "torin"})
        self.assertEqual(by_handle["sara"]["thread_id"], leaf_tid)
        self.assertEqual(by_handle["sara"]["registered_thread_id"], SARA_TID)


# ---------------------------------------------------------------------------
# 7. wp-bl9.3 (S2): target-model resolution delegates and fails closed
# ---------------------------------------------------------------------------


class TestResolveStackAlphaModelDelegation(_CutoverBase):
    def test_delegates_to_project_alpha_model_resolver(self):
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        calls = []

        def _fake_resolver(proj, alpha_obj, requested_model=None, **kwargs):
            calls.append({"proj": proj, "alpha_obj": alpha_obj,
                          "requested_model": requested_model, **kwargs})
            return "claude-sonnet"

        with mock.patch.object(_server, "_resolve_project_alpha_model", side_effect=_fake_resolver):
            model = _cutover.resolve_stack_alpha_model(_server, "basalt")
        self.assertEqual(model, "claude-sonnet")
        self.assertEqual(len(calls), 1)
        # The cutover asks exactly what a fresh seat launch would ask.
        self.assertEqual(calls[0]["proj"], {})
        self.assertEqual(calls[0]["alpha_obj"], {})
        self.assertEqual(calls[0]["requested_model"], "")
        self.assertEqual(calls[0]["pack"], {"model_stack_id": "basalt"})

    def test_unknown_stack_resolves_to_empty(self):
        # The resolver's hardcoded fallback pick is NOT attributable to a
        # stack with no profile: fail closed instead of cutting over onto it.
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        with mock.patch.object(_server, "_resolve_project_alpha_model", return_value="claude-opus"):
            self.assertEqual(_cutover.resolve_stack_alpha_model(_server, "neon"), "")

    def test_resolved_model_not_the_stack_slot_fails_closed(self):
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        with mock.patch.object(_server, "_resolve_project_alpha_model", return_value="claude-opus"):
            self.assertEqual(_cutover.resolve_stack_alpha_model(_server, "basalt"), "")

    def test_resolver_exception_fails_closed(self):
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        with mock.patch.object(_server, "_resolve_project_alpha_model", side_effect=RuntimeError("boom")):
            self.assertEqual(_cutover.resolve_stack_alpha_model(_server, "basalt"), "")

    def test_validator_exception_fails_closed(self):
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        with mock.patch.object(_server, "_resolve_project_alpha_model", return_value="claude-sonnet"), \
             mock.patch.object(_server, "_is_valid_run_model", side_effect=RuntimeError("boom")):
            self.assertEqual(_cutover.resolve_stack_alpha_model(_server, "basalt"), "")

    def test_validator_rejection_fails_closed(self):
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        with mock.patch.object(_server, "_resolve_project_alpha_model", return_value="claude-sonnet"), \
             mock.patch.object(_server, "_is_valid_run_model", return_value=False):
            self.assertEqual(_cutover.resolve_stack_alpha_model(_server, "basalt"), "")

    def test_missing_resolver_or_validator_fails_closed(self):
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        with mock.patch.object(_server, "_resolve_project_alpha_model", None):
            self.assertEqual(_cutover.resolve_stack_alpha_model(_server, "basalt"), "")
        with mock.patch.object(_server, "_is_valid_run_model", None):
            self.assertEqual(_cutover.resolve_stack_alpha_model(_server, "basalt"), "")

    def test_empty_stack_id_resolves_to_empty(self):
        self.assertEqual(_cutover.resolve_stack_alpha_model(_server, "   "), "")


# ---------------------------------------------------------------------------
# 8. wp-bl9.3 (M1/M2): rotation pre-validation + durable per-seat cutover state
# ---------------------------------------------------------------------------


class TestCutoverDurability(_CutoverBase):
    def _approve(self, pid, stack="basalt"):
        self._propose(pid, stack)
        return self._resolve(pid, "approve")[:2]

    def _seat_states(self, pid):
        st = self._load()
        prim = _projects.get_primary_pack(next(p for p in st["projects"] if p["id"] == pid))
        return {s["handle"]: s for s in _projects._pack_seats(prim)}

    # --- M1: rotation capability pre-validated before any spawn --------------

    def test_unmarkable_threads_refuse_spawn_without_orphan_takeover(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        calls, _state = self._patch_spawn(["run-new-1", "run-new-2"])
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        leaf_tid = "claude:leaf-1"
        self.fake_sessions = [
            self._sess(SARA_TID, status="done", rotated_to=leaf_tid),
            self._sess(leaf_tid, role="alpha", model="claude-opus"),  # non-harness leaf
            self._sess(TORIN_TID, role="alpha"),  # harness thread, but NO meta file
        ]
        proj = self._attribute_thread(pid, leaf_tid, _projects.get_primary_pack(proj)["id"])
        proj_after, resolved = self._approve(pid)

        summary = _cutover.execute_approved_cutover(_server, proj_after, resolved, sessions=self.fake_sessions)
        seats = {s["handle"]: s for s in summary["seats"]}
        # sara's leaf is a non-harness id: rotation is unsupported — refused.
        self.assertEqual(seats["sara"]["action"], "spawn_failed")
        self.assertEqual(seats["sara"]["error"], "rotation_unsupported")
        self.assertFalse(seats["sara"]["rotation_marked"])
        self.assertNotIn("new_thread_id", seats["sara"])
        # torin's harness thread has no meta file: the mark would be silent.
        self.assertEqual(seats["torin"]["action"], "spawn_failed")
        self.assertEqual(seats["torin"]["error"], "rotation_meta_missing")
        self.assertFalse(seats["torin"]["rotation_marked"])
        # Nothing spawned, nothing rebound, both seats durably retryable.
        self.assertEqual(calls, [])
        self.assertFalse(summary["ok"])
        states = self._seat_states(pid)
        for handle in ("sara", "torin"):
            self.assertEqual(states[handle]["cutover_state"], "failed")
            self.assertEqual(states[handle]["cutover_stack_id"], "basalt")
            self.assertEqual(states[handle]["thread_id"],
                             SARA_TID if handle == "sara" else TORIN_TID)

    def test_mark_failure_after_spawn_reports_and_never_double_spawns(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha")]
        self._write_run_meta("run-old-1")
        self._write_run_meta("run-old-2")
        calls, _state = self._patch_spawn(["run-new-1", "run-new-2"])
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        proj_after, resolved = self._approve(pid)

        # The pre-spawn checks pass (meta files exist), but the meta WRITE
        # throws: the handoff must never report a silent success.
        with mock.patch.object(_server, "_update_harness_meta_atomic",
                               side_effect=OSError("meta write failed")):
            summary = _cutover.execute_approved_cutover(
                _server, proj_after, resolved, sessions=self.fake_sessions
            )
        seats = {s["handle"]: s for s in summary["seats"]}
        self.assertFalse(summary["ok"])
        for handle in ("sara", "torin"):
            self.assertEqual(seats[handle]["action"], "spawn_failed")
            self.assertEqual(seats[handle]["error"], "rotation_mark_failed")
            self.assertFalse(seats[handle]["rotation_marked"])
            self.assertEqual(seats[handle]["rebind"], "ok")  # the seat moved, marked or not
        states = self._seat_states(pid)
        for handle, new_run in (("sara", "run-new-1"), ("torin", "run-new-2")):
            self.assertEqual(states[handle]["cutover_state"], "failed")
            self.assertEqual(states[handle]["cutover_stack_id"], "basalt")
            self.assertEqual(states[handle]["thread_id"], "harness:%s" % new_run)

        # The durable retry path: both seats now run on the target stack, so
        # they repair to already_on_stack — a SECOND takeover never spawns.
        self.fake_sessions = [
            self._sess("harness:run-new-1", model="claude-sonnet"),
            self._sess("harness:run-new-2", model="claude-sonnet"),
        ]
        retry = _cutover.retry_pending_seat_cutovers(_server, proj_after, sessions=self.fake_sessions)
        self.assertTrue(retry["ok"])
        retry_by_handle = {s["handle"]: s for s in retry["seats"]}
        for handle in ("sara", "torin"):
            self.assertEqual(retry_by_handle[handle]["action"], "already_on_stack")
            self.assertTrue(retry_by_handle[handle]["rotation_marked"])
        self.assertEqual(len(calls), 2)  # one spawn per seat, ever
        states = self._seat_states(pid)
        for handle in ("sara", "torin"):
            self.assertEqual(states[handle]["cutover_state"], "handed_off")

    # --- M2: durable pending/handed_off/failed states + retry paths ---------

    def test_approval_persists_pending_cutover_on_every_seat(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        _proj_after, resolved = self._approve(pid)
        states = self._seat_states(pid)
        for handle in ("sara", "torin"):
            self.assertEqual(states[handle]["cutover_state"], "pending")
            self.assertEqual(states[handle]["cutover_stack_id"], "basalt")
            self.assertTrue(states[handle]["cutover_updated_at"])
        # The resolve response's cutover snapshot carries the same state.
        cut = {s["handle"]: s for s in resolved["cutover"]["seats"]}
        self.assertEqual(cut["sara"]["cutover_state"], "pending")
        self.assertEqual(cut["torin"]["cutover_stack_id"], "basalt")

    def test_retry_helper_only_touches_owed_seats(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha")]
        self._write_run_meta("run-old-1")
        self._write_run_meta("run-old-2")
        calls, spawn_state = self._patch_spawn(["run-new-1", "run-new-2"])
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        spawn_state["fail_after"] = 1
        proj_after, resolved = self._approve(pid)
        summary1 = _cutover.execute_approved_cutover(
            _server, proj_after, resolved, sessions=self.fake_sessions
        )
        self.assertEqual([s["action"] for s in summary1["seats"]], ["handed_off", "spawn_failed"])
        self.assertEqual(self._seat_states(pid)["sara"]["cutover_state"], "handed_off")
        self.assertEqual(self._seat_states(pid)["torin"]["cutover_state"], "failed")

        # The retry attempts ONLY the failed seat — sara is handed off and is
        # never re-spawned, even though she is still live on the old model.
        spawn_state["fail_after"] = None
        retry = _cutover.retry_pending_seat_cutovers(_server, proj_after, sessions=self.fake_sessions)
        self.assertEqual(retry["attempted"], 1)
        self.assertEqual([s["handle"] for s in retry["seats"]], ["torin"])
        self.assertEqual(retry["seats"][0]["action"], "handed_off")
        self.assertTrue(retry["ok"])

        # A second retry finds nothing owed: handed_off seats are left alone.
        retry2 = _cutover.retry_pending_seat_cutovers(_server, proj_after, sessions=self.fake_sessions)
        self.assertEqual(retry2.get("skipped"), "no_pending_cutovers")
        self.assertEqual(retry2["seats"], [])
        self.assertEqual(len([c for c in calls if c.get("alpha_handle") == "sara"]), 1)
        states = self._seat_states(pid)
        self.assertEqual(states["sara"]["cutover_state"], "handed_off")
        self.assertEqual(states["torin"]["cutover_state"], "handed_off")

    def test_offline_seat_stays_pending_and_completes_when_live(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self.fake_sessions = [self._sess(SARA_TID)]  # torin offline at approval
        self._write_run_meta("run-old-1")
        calls, _state = self._patch_spawn(["run-new-1", "run-new-2"])
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        proj_after, resolved = self._approve(pid)

        summary = _cutover.execute_approved_cutover(
            _server, proj_after, resolved, sessions=self.fake_sessions
        )
        self.assertTrue(summary["ok"])
        self.assertEqual([s["handle"] for s in summary["seats"]], ["sara"])
        self.assertEqual(summary["seats"][0]["action"], "handed_off")
        # The offline seat is REPORTED as owed, never silently forgotten.
        self.assertEqual(summary.get("offline_seats"), ["torin"])
        self.assertTrue(summary["event_logged"])
        states = self._seat_states(pid)
        self.assertEqual(states["torin"]["cutover_state"], "pending")
        self.assertEqual(states["torin"]["cutover_stack_id"], "basalt")

        # Retry while offline: reported offline_pending, state stays pending.
        retry1 = _cutover.retry_pending_seat_cutovers(_server, proj_after, sessions=self.fake_sessions)
        self.assertEqual(retry1["attempted"], 1)
        self.assertEqual(retry1["seats"][0]["handle"], "torin")
        self.assertEqual(retry1["seats"][0]["action"], "offline_pending")
        self.assertFalse(retry1["seats"][0]["rotation_marked"])
        self.assertEqual(self._seat_states(pid)["torin"]["cutover_state"], "pending")

        # The seat-launch / boot-retry path completes it once the thread is
        # live on the target stack: idempotent, no spawn.
        self.fake_sessions = [
            self._sess(SARA_TID, status="done", rotated_to="harness:run-new-1"),
            self._sess("harness:run-new-1", model="claude-sonnet"),
            self._sess(TORIN_TID, model="claude-sonnet"),
        ]
        retry2 = _cutover.retry_pending_seat_cutovers(_server, proj_after, sessions=self.fake_sessions)
        self.assertEqual(retry2["attempted"], 1)
        self.assertEqual(retry2["seats"][0]["action"], "already_on_stack")
        self.assertTrue(retry2["ok"])
        self.assertEqual(len(calls), 1)  # torin never spawned: already on the stack
        self.assertEqual(self._seat_states(pid)["torin"]["cutover_state"], "handed_off")

    def test_event_log_failure_surfaces_in_summary(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha")]
        self._write_run_meta("run-old-1")
        self._write_run_meta("run-old-2")
        calls, _state = self._patch_spawn(["run-new-1", "run-new-2"])
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        proj_after, resolved = self._approve(pid)

        with mock.patch.object(_projects, "append_pack_event", side_effect=OSError("disk full")):
            summary = _cutover.execute_approved_cutover(
                _server, proj_after, resolved, sessions=self.fake_sessions
            )
        # The handoff itself succeeded; the audit-write failure is REPORTED.
        self.assertTrue(summary["ok"])
        self.assertEqual([s["action"] for s in summary["seats"]], ["handed_off", "handed_off"])
        self.assertFalse(summary["event_logged"])
        self.assertIn("disk full", summary["event_log_error"])
        # And the durable seat states advanced regardless of the event write.
        states = self._seat_states(pid)
        self.assertEqual(states["sara"]["cutover_state"], "handed_off")
        self.assertEqual(states["torin"]["cutover_state"], "handed_off")

    def test_set_seat_cutover_state_validates_and_falls_back(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        pack_id = _projects.get_primary_pack(proj)["id"]
        kwargs = {"path": self.index_path, "projects_dir": self.pdir}
        with self.assertRaises(LookupError):
            _projects.set_seat_cutover_state("proj_nope", pack_id, "sara", "pending", **kwargs)
        with self.assertRaises(LookupError):
            _projects.set_seat_cutover_state(pid, "pack_nope", "sara", "pending", **kwargs)
        with self.assertRaises(LookupError):
            _projects.set_seat_cutover_state(pid, pack_id, "nobody", "pending", **kwargs)
        with self.assertRaises(ValueError):
            _projects.set_seat_cutover_state(pid, pack_id, "sara", "bogus", **kwargs)
        # stack_id falls back to the stack the seat already tracks (torin: neon).
        out, _state = _projects.set_seat_cutover_state(pid, pack_id, "torin", "failed", **kwargs)
        seats = {s["handle"]: s for s in _projects._pack_seats(_projects.get_primary_pack(out))}
        self.assertEqual(seats["torin"]["cutover_state"], "failed")
        self.assertEqual(seats["torin"]["cutover_stack_id"], "neon")
        self.assertTrue(seats["torin"]["cutover_updated_at"])

    # --- M2.3: the two durable retry paths (seat launch + Pulse boot resume) -

    def test_seat_launch_completes_pending_cutover(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self._write_run_meta("run-old-2")
        spawn_calls, _spawn_state = self._patch_spawn(["run-never"])
        self._patch_profiles({"id": "basalt", "slots": {"alpha": "claude-sonnet"}})
        proj_after, _resolved = self._approve(pid)
        new_tid = "harness:run-launch-1"
        # The launched seat's new thread is live on the target stack.
        self.fake_sessions = [self._sess(new_tid, model="claude-sonnet")]

        with mock.patch.object(_server._council, "find_alpha",
                               return_value={"handle": "sara", "name": "Sara"}), \
             mock.patch.object(_server, "_build_project_seat_preamble", return_value=""), \
             mock.patch.object(_server, "_execute_launch",
                               return_value=(202, {"id": new_tid, "model": "claude-sonnet"})):
            status, body = _server._boot_project_lead_seat(
                proj_after, payload={"lead_alpha_handle": "sara"}
            )
        self.assertEqual(status, 202)
        self.assertEqual(body["thread_id"], new_tid)
        states = self._seat_states(pid)
        # The launch moved sara onto her new thread and the boot retry
        # completed her pending cutover — no takeover needed (already on stack).
        self.assertEqual(states["sara"]["thread_id"], new_tid)
        self.assertEqual(states["sara"]["cutover_state"], "handed_off")
        # torin is still offline+pending: the launch path never strands it.
        self.assertEqual(states["torin"]["cutover_state"], "pending")
        self.assertEqual(spawn_calls, [])

    def test_boot_auto_resume_retries_pending_cutovers(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        rec = {
            "auto_resume_consumed": False,
            "auto_resume_threads": [
                {"project_id": pid, "lead_thread_id": SARA_TID, "role": "alpha"},
                {"project_id": "den", "lead_thread_id": "harness:den-1", "role": "den_lead"},
            ],
        }
        woke: list = []
        with mock.patch.object(_pulse._restart_drain, "load_pending_restart_resume", return_value=rec), \
             mock.patch.object(_pulse._restart_drain, "mark_pending_restart_resume_consumed",
                               return_value={"auto_resume_threads": rec["auto_resume_threads"]}), \
             mock.patch.object(_pulse._restart_drain, "record_pending_restart_resume_woken"), \
             mock.patch.object(_server, "_is_session_busy", return_value=False), \
             mock.patch.object(_cutover, "retry_pending_seat_cutovers",
                               return_value={"ok": True, "seats": [], "attempted": 0}) as retry_mock:
            out = _pulse.run_boot_auto_resume(
                _server,
                wake_lead_fn=lambda entry, manifest: woke.append(entry["lead_thread_id"]) or True,
            )
        self.assertTrue(out["ran"])
        self.assertEqual(out["errors"], [])
        self.assertEqual(woke, [SARA_TID, "harness:den-1"])
        # The boot resume retries each named project's owed seats once — the
        # "den" pseudo-project is never a cutover target.
        self.assertEqual(retry_mock.call_count, 1)
        self.assertEqual(retry_mock.call_args[0][1]["id"], pid)


# ---------------------------------------------------------------------------
# 9. wp-bl9.3 (S1): rebind never steals another owner's thread
# ---------------------------------------------------------------------------


class TestRebindAttributionGuard(_CutoverBase):
    def test_rebind_rejects_thread_attributed_to_another_project(self):
        p1 = self._create_seated_project()
        pack_id = _projects.get_primary_pack(p1)["id"]
        other_tid = "harness:run-old-5"
        p2 = self._create_project(name="OtherApp", slug="other-app",
                                  lead_alpha_handle="quinn", lead_thread_id=other_tid)
        st = self._load()
        self.assertEqual(st["thread_projects"].get(other_tid), p2["id"])  # the attribution exists
        with self.assertRaises(ValueError):
            _projects.rebind_domain_alpha_seat_thread(
                p1["id"], pack_id, "sara", other_tid,
                path=self.index_path, projects_dir=self.pdir,
            )
        # The record is untouched: sara still holds her own thread.
        st2 = self._load()
        prim = _projects.get_primary_pack(next(p for p in st2["projects"] if p["id"] == p1["id"]))
        seats = {s["handle"]: s for s in _projects._pack_seats(prim)}
        self.assertEqual(seats["sara"]["thread_id"], SARA_TID)
        self.assertEqual(prim["lead_thread_id"], SARA_TID)

    def test_rebind_rejects_thread_attributed_to_another_pack(self):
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
                 "domain_alphas": [{"handle": "rowan", "thread_id": ROWAN_TID, "role": "alpha"}]},
            ],
        )
        packs = {p["slug"]: p for p in proj["packs"]}
        with self.assertRaises(ValueError):
            _projects.rebind_domain_alpha_seat_thread(
                proj["id"], packs["claude"]["id"], "sara", ROWAN_TID,
                path=self.index_path, projects_dir=self.pdir,
            )
        # A legitimate rebind onto an unattributed thread still works.
        proj_out, _state = _projects.rebind_domain_alpha_seat_thread(
            proj["id"], packs["claude"]["id"], "sara", "harness:run-new-1",
            path=self.index_path, projects_dir=self.pdir,
        )
        prim = _projects.get_primary_pack(proj_out)
        self.assertEqual(_projects._pack_seats(prim)[0]["thread_id"], "harness:run-new-1")


# ---------------------------------------------------------------------------
# wp-4y0.48 PR2b B3: the cutover takeover rides the real _spawn_failover_takeover,
# so the canonical bootstrap block must lead the ACTUAL final transport prompt.
# ---------------------------------------------------------------------------


class TestCutoverTakeoverBootstrap(_CutoverBase):
    """wp-4y0.48 PR2b B3: stack-cutover seat handoffs carry the block.

    Unlike the ``_patch_spawn`` suites above, these drive the REAL
    ``_spawn_failover_takeover`` with only the transport boundaries mocked, and
    capture the prompt at the warm-pool boundary: the canonical bootstrap block
    must lead with the seat's own project identity, exactly one reminder, the
    standing rule once, and no route resolution or paid fallback.
    """

    def _run_cutover(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        self.fake_sessions = [self._sess(SARA_TID), self._sess(TORIN_TID, role="alpha")]
        self._write_run_meta("run-old-1")
        self._write_run_meta("run-old-2")
        warm_send = mock.Mock(return_value=None)
        counter = {"n": 0}

        def _next_run_id():
            counter["n"] += 1
            return "cut-run-%d" % counter["n"]

        with mock.patch.object(_server._WARM_POOL, "send_message", warm_send), \
                mock.patch.object(_server, "_new_run_id", side_effect=_next_run_id), \
                mock.patch.object(_server, "_launch_worker") as launch_worker, \
                mock.patch.object(_server, "_spawn_codex_run_thread") as codex_spawn, \
                mock.patch.object(_server, "_spawn_agy_run_thread") as agy_spawn, \
                mock.patch.object(_providers_mod, "resolve_execution_route") as route, \
                mock.patch.object(_providers_mod, "load_profiles_state",
                                  return_value={"profiles": [
                                      {"id": "basalt", "slots": {"alpha": "claude-sonnet"}}]}):
            self._propose(pid, "basalt")
            proj_after, resolved = self._resolve(pid, "approve")[:2]
            summary = _cutover.execute_approved_cutover(
                _server, proj_after, resolved, sessions=self.fake_sessions)
        return summary, warm_send, launch_worker, codex_spawn, agy_spawn, route, pid

    def test_cutover_spawn_final_prompt_carries_the_block(self):
        summary, warm_send, launch_worker, codex_spawn, agy_spawn, route, pid = self._run_cutover()
        self.assertTrue(summary["ok"], summary)
        self.assertEqual([s["action"] for s in summary["seats"]], ["handed_off", "handed_off"])
        self.assertEqual(warm_send.call_count, 2)
        launch_worker.assert_not_called()
        codex_spawn.assert_not_called()
        agy_spawn.assert_not_called()
        # The claude carve-out resolves no route: no paid fallback.
        route.assert_not_called()
        prompts = {}
        for c in warm_send.call_args_list:
            label = c.kwargs["label"]
            self.assertTrue(label.endswith(" · Stack Cutover"), label)
            prompts[label[: -len(" · Stack Cutover")]] = c.kwargs["prompt_text"]
        self.assertEqual(set(prompts), {"sara", "torin"})
        for handle, prompt in prompts.items():
            self.assertTrue(prompt.startswith(_bootstrap_contract.BLOCK_MARKER), prompt[:80])
            self.assertIn("Bootstrap contract v1 | role: alpha | project: %s" % pid, prompt)
            self.assertIn("[WolfeDen Stack Cutover]", prompt)
            self.assertIn("Alpha seat '%s'" % handle, prompt)
            self.assertEqual(prompt.count(_prompt_reminders.REMINDER_MARKER), 1)
            self.assertEqual(prompt.count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
            self.assertNotIn("[Session Context]", prompt)
            # Each successor seat fences its manifest on its OWN fresh thread:
            # nothing from the superseded seat's thread rides the new one.
            self.assertIn("Durable manifest: beads=0 commitments=0 decisions=0", prompt)


if __name__ == "__main__":
    unittest.main(verbosity=2)