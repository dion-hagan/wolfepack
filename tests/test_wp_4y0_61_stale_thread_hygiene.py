"""Hermetic tests for wp-4y0.61: Den Lead retire-on-rotation + stale-thread hygiene.

Covers the three root causes of the P1 Bead:

1. ``TestRetireSupersededDenLeadThreadHelper`` — the pure helper in
   ``den_lead_identity``: rotation lineage (``rotated_to`` / ``rotated_from`` /
   ``retired_reason`` / ``rotation_reason`` / ``archived``), the config archive
   step, its guards and its never-raise promise.
2. ``TestRetireSupersededDenLeadPaths`` — the three real call sites on the
   hermetic server: force-new seat launch, manual PATCH rebind, and the
   model-stack failover.
3. ``TestJanitorLiveSeatNarrowing`` — configured seats (Den Lead, project
   lead, pack lead, Domain Alphas) and running/warm alphas stay protected,
   while a stale terminal NON-seat alpha is archived as ``stale_non_seat_alpha``.
4. ``TestJanitorStaleBlockedWorkers`` — the 24h floor: fresh blocked
   pup/cron workers are kept, stale ones are archived as ``stale_blocked_pup``.
5. ``TestJanitorOrphanedBetaRules`` — the 48h floor: fresh or live-parented
   done Betas are kept; >=48h Betas whose parent seat is missing / archived /
   superseded / terminal-non-seat are archived as ``stale_orphaned_beta`` even
   while their Bead is still open.

Every test runs inside ``tests._isolation.install_test_sandbox()`` (installed at
import below) plus its own temp root; no live home state is read or mutated.
"""

import json
import pathlib
import shutil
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

import den_lead_identity as _dli  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402
from tests.test_den_lead import _HermeticDenLeadMixin  # noqa: E402  (installs the sandbox)
from tests.test_janitor_cron import _JanitorTestBase, _write_json, HOUR  # noqa: E402


# ---------------------------------------------------------------------------
# 1. The retire helper itself (pure unit: fake server, no HTTP).
# ---------------------------------------------------------------------------


class _FakeRetireSrv:
    """Minimal stand-in for the server module: meta store + archive recorder.

    Deliberately has no ``_iso`` / ``_utcnow`` so the helper's stdlib datetime
    fallback is exercised, and no locking so the update recorder is trivial.
    """

    def __init__(self, tmp: pathlib.Path) -> None:
        self.tmp = pathlib.Path(tmp)
        self.archived_calls = []
        self.invalidate_calls = 0
        self.update_meta_raises = False

    def meta_path(self, run_id):
        return self.tmp / ("%s.meta.json" % run_id)

    def seed_meta(self, run_id, **fields):
        data = {"run_id": run_id}
        data.update(fields)
        p = self.meta_path(run_id)
        _write_json(p, data)
        return p

    def read_meta(self, run_id):
        p = self.meta_path(run_id)
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def _find_harness_files(self, run_id):
        p = self.meta_path(run_id)
        if not p.is_file():
            return (None, None)
        return (str(p), None)

    def _update_harness_meta_atomic(self, meta_path, updates, run_id=None):
        if self.update_meta_raises:
            raise RuntimeError("meta store boom")
        p = pathlib.Path(meta_path)
        data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
        data.update(updates or {})
        _write_json(p, data)
        return data

    def _set_thread_archived(self, thread_id, archived, alias_ids=None, cascade=True, **kwargs):
        self.archived_calls.append((thread_id, bool(archived), bool(cascade)))
        return {"id": thread_id, "archived": archived}

    def _invalidate_sessions_cache(self, keep_stale=False):
        self.invalidate_calls += 1


class TestRetireSupersededDenLeadThreadHelper(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="wolfepack-wp4y061-retire-")
        self.addCleanup(shutil.rmtree, self._tmpdir, ignore_errors=True)
        self.tmp = pathlib.Path(self._tmpdir)
        self.srv = _FakeRetireSrv(self.tmp)

    def test_stamps_lineage_on_both_seats_and_archives_the_old_one(self):
        self.srv.seed_meta("den-old", status="running")
        self.srv.seed_meta("den-new", status="done")
        res = _dli.retire_superseded_den_lead_thread(
            self.srv, "harness:den-old", "harness:den-new",
            reason="shift_rotation", detail="human /clear rotation",
        )
        old = self.srv.read_meta("den-old")
        self.assertEqual(old["rotated_to"], "harness:den-new")
        self.assertEqual(old["retired_reason"], "shift_rotation")
        self.assertEqual(old["rotation_reason"], "shift_rotation")
        self.assertEqual(old["rotation_reason_text"], "human /clear rotation")
        self.assertIs(old["archived"], True)
        self.assertTrue(str(old.get("rotated_at") or ""))
        self.assertTrue(str(old.get("updated_at") or ""))
        self.assertEqual(old["status"], "running")  # the status is never touched
        new = self.srv.read_meta("den-new")
        self.assertEqual(new["rotated_from"], "harness:den-old")
        self.assertTrue(res["retired"])
        self.assertTrue(res["stamped_old"])
        self.assertTrue(res["stamped_new"])
        self.assertTrue(res["archived"])
        self.assertEqual(self.srv.archived_calls, [("harness:den-old", True, False)])
        self.assertEqual(self.srv.invalidate_calls, 1)

    def test_default_reason_is_superseded_den_lead_and_no_detail_writes_no_text(self):
        self.srv.seed_meta("den-old", status="running")
        res = _dli.retire_superseded_den_lead_thread(self.srv, "harness:den-old", "harness:den-new")
        old = self.srv.read_meta("den-old")
        self.assertEqual(old["retired_reason"], "superseded_den_lead")
        self.assertEqual(old["rotation_reason"], "superseded_den_lead")
        self.assertNotIn("rotation_reason_text", old)
        self.assertTrue(res["retired"])

    def test_rotated_from_on_an_existing_successor_is_not_overwritten(self):
        self.srv.seed_meta("den-new", rotated_from="harness:earlier-shift")
        res = _dli.retire_superseded_den_lead_thread(self.srv, "harness:den-old", "harness:den-new")
        self.assertFalse(res["stamped_new"])
        self.assertEqual(self.srv.read_meta("den-new")["rotated_from"], "harness:earlier-shift")
        self.assertTrue(res["archived"])
        self.assertTrue(res["retired"])

    def test_same_or_empty_thread_ids_are_a_noop(self):
        self.srv.seed_meta("den-x", status="running")
        for old_tid, new_tid in (
            ("harness:den-x", "harness:den-x"),
            ("", "harness:den-x"),
            ("harness:den-x", None),
            (None, None),
            ("harness:den-x", "   "),
        ):
            res = _dli.retire_superseded_den_lead_thread(self.srv, old_tid, new_tid)
            self.assertFalse(res["retired"], (old_tid, new_tid))
        self.assertEqual(self.srv.archived_calls, [])
        self.assertEqual(self.srv.invalidate_calls, 0)
        self.assertIsNone(self.srv.read_meta("den-x").get("rotated_to"))

    def test_missing_server_is_a_noop(self):
        res = _dli.retire_superseded_den_lead_thread(None, "harness:a", "harness:b")
        self.assertFalse(res["retired"])

    def test_non_harness_old_thread_archives_without_stamping(self):
        res = _dli.retire_superseded_den_lead_thread(self.srv, "codex-session-1", "harness:den-new")
        self.assertFalse(res["stamped_old"])
        self.assertFalse(res["stamped_new"])
        self.assertTrue(res["archived"])
        self.assertTrue(res["retired"])
        self.assertEqual(self.srv.archived_calls, [("codex-session-1", True, False)])

    def test_missing_metas_never_raise_and_still_archive(self):
        res = _dli.retire_superseded_den_lead_thread(self.srv, "harness:ghost", "harness:also-ghost")
        self.assertFalse(res["stamped_old"])
        self.assertFalse(res["stamped_new"])
        self.assertTrue(res["archived"])
        self.assertTrue(res["retired"])
        self.assertEqual(self.srv.archived_calls, [("harness:ghost", True, False)])

    def test_updater_failure_is_swallowed_but_the_archive_step_runs(self):
        self.srv.seed_meta("den-old", status="running")
        self.srv.update_meta_raises = True
        res = _dli.retire_superseded_den_lead_thread(self.srv, "harness:den-old", "harness:den-new")
        self.assertFalse(res["stamped_old"])
        self.assertTrue(res["archived"])
        self.assertTrue(res["retired"])


# ---------------------------------------------------------------------------
# 2. The three real call sites (hermetic server, redirected config + runs dir).
# ---------------------------------------------------------------------------


class TestRetireSupersededDenLeadPaths(_HermeticDenLeadMixin, unittest.TestCase):
    def _read_config(self):
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def _meta(self, tid):
        run_id = tid.split(":", 1)[1] if ":" in tid else tid
        p = self.runs_dir / ("%s.meta.json" % run_id)
        if not p.is_file():
            return None
        return json.loads(p.read_text(encoding="utf-8"))

    def _seed_meta(self, run_id, **fields):
        data = {"run_id": run_id}
        data.update(fields)
        _write_json(self.runs_dir / ("%s.meta.json" % run_id), data)

    def _bind_seat(self):
        st, body = self._req("PATCH", "/api/den-lead", {"alpha_handle": "sara", "model_stack_id": "claude"})
        self.assertEqual(st, 200, body)
        st, body = self._req("POST", "/api/den-lead/launch", {})
        self.assertEqual(st, 202, body)
        return body["thread_id"]

    def test_force_new_launch_retires_and_archives_the_old_seat(self):
        old_tid = self._bind_seat()
        # The fake launcher wrote "done"; make the seat look mid-turn.
        run_id = old_tid.split(":", 1)[1]
        meta_p = self.runs_dir / ("%s.meta.json" % run_id)
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        meta["status"] = "running"
        meta_p.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

        st, body = self._req("POST", "/api/den-lead/launch", {"force_new": True})
        self.assertEqual(st, 202, body)
        new_tid = body["thread_id"]
        self.assertNotEqual(new_tid, old_tid)

        old = self._meta(old_tid)
        self.assertEqual(old["status"], "running")  # rotation never kills the old seat
        self.assertEqual(old["rotated_to"], new_tid)
        self.assertEqual(old["retired_reason"], "superseded_den_lead")
        self.assertEqual(old["rotation_reason"], "superseded_den_lead")
        self.assertIs(old["archived"], True)
        new = self._meta(new_tid)
        self.assertEqual(new["rotated_from"], old_tid)
        self.assertIn(old_tid, self._read_config().get("archived_ids", []))

    def test_manual_rebind_via_patch_retires_the_old_thread(self):
        old_tid = self._bind_seat()
        self._seed_harness("den-succ", role="den_lead", status="done")
        st, body = self._req("PATCH", "/api/den-lead", {"thread_id": "harness:den-succ"})
        self.assertEqual(st, 200, body)
        old = self._meta(old_tid)
        self.assertEqual(old["rotated_to"], "harness:den-succ")
        self.assertEqual(old["retired_reason"], "superseded_den_lead")
        self.assertIs(old["archived"], True)
        new = self._meta("harness:den-succ")
        self.assertEqual(new["rotated_from"], old_tid)
        self.assertIn(old_tid, self._read_config().get("archived_ids", []))

    def test_metadata_only_save_is_not_a_rotation(self):
        old_tid = self._bind_seat()
        st, body = self._req("PATCH", "/api/den-lead", {"model_stack_id": "neon"})
        self.assertEqual(st, 200, body)
        old = self._meta(old_tid)
        # Same thread in, same thread out: nothing was retired or archived.
        self.assertNotIn("rotated_to", old)
        self.assertNotIn(old_tid, self._read_config().get("archived_ids", []))

    def test_failover_rotation_stamps_lineage_and_archives_the_outgoing_seat(self):
        _projects.update_den_lead({
            "alpha_handle": "@sara", "thread_id": "harness:den-old",
            "model_stack_id": "pack-neon",
        })
        self._seed_meta("den-old", label="Den Lead", status="running",
                        cwd=str(self.runs_dir), session_id="harness:den-old")
        next_pack = {"id": "pack-codex", "name": "Codex", "slots": {"alpha": "codex-gpt"}}

        def _fake_spawn(model, cwd, title, prompt, **kwargs):
            self._seed_meta("den-run-9", label=title, status="running", cwd=str(cwd))
            return "den-run-9"

        with mock.patch.object(_server, "_spawn_failover_takeover", side_effect=_fake_spawn):
            rec = _server._rotate_den_lead_on_failover(
                cur_id="pack-neon", cur_platform="neon",
                next_pack=next_pack, reason="quota",
            )
        self.assertIsNotNone(rec)
        self.assertEqual(rec["handoff_session_id"], "harness:den-run-9")
        old = self._meta("harness:den-old")
        self.assertEqual(old["rotated_to"], "harness:den-run-9")
        self.assertEqual(old["rotation_reason"], "den_lead_failover")
        self.assertEqual(old["retired_reason"], "den_lead_failover")
        self.assertIn("pack-codex", str(old.get("rotation_reason_text") or ""))
        self.assertIs(old["archived"], True)
        new = self._meta("harness:den-run-9")
        self.assertEqual(new["rotated_from"], "harness:den-old")
        self.assertIn("harness:den-old", self._read_config().get("archived_ids", []))
        dl = _projects.load_den_lead()
        self.assertEqual(dl["thread_id"], "harness:den-run-9")
        self.assertEqual(dl["model_stack_id"], "pack-codex")


# ---------------------------------------------------------------------------
# 3. Janitor: the lead_alpha protection narrows to configured live seats.
# ---------------------------------------------------------------------------


class TestJanitorLiveSeatNarrowing(_JanitorTestBase):
    def test_configured_seats_stay_protected_stale_non_seat_alphas_go(self):
        root = self.tmp / "projroot"
        root.mkdir()
        svc = self.make_service(
            sessions=[
                # Configured seats (eligible roles so their protection skip is observable).
                {"id": "den-seat", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "proj-lead", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "pack-lead", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "dom-alpha", "role": "pup", "status": "done", "last_activity": self.old},
                {"id": "pack-dom", "role": "pup", "status": "done", "last_activity": self.old},
                # Non-seat alphas: running / warm stay, stale terminal ones go.
                {"id": "run-alpha", "role": "alpha", "status": "running", "last_activity": self.old},
                {"id": "warm-alpha", "role": "alpha", "status": "idle", "last_activity": self.old},
                {"id": "stale-alpha", "role": "alpha", "status": "done", "last_activity": self.old},
                {"id": "stale-manager", "role": "manager", "status": "failed", "last_activity": self.old},
                # Control: the pre-existing stale pup rule still fires.
                {"id": "ctrl-pup", "role": "pup", "status": "done", "last_activity": self.old},
            ],
            projects={"proj-1": {
                "root_cwd": str(root),
                "lead_thread_id": "proj-lead",
                "domain_alphas": [{"thread_id": "dom-alpha"}],
                "packs": [{"id": "pack-1", "slug": "core", "lead_thread_id": "pack-lead",
                           "domain_alphas": ["pack-dom"]}],
            }},
            den_lead={"thread_id": "den-seat", "cwd": str(root)},
            warm_busy=lambda sid: sid == "warm-alpha",
        )
        res = self.tick(svc)
        pairs = self.skip_pairs(res)
        # Every configured seat keeps its guard.
        self.assertIn(("den-seat", "den_lead"), pairs)
        for sid in ("proj-lead", "pack-lead", "dom-alpha", "pack-dom"):
            self.assertIn((sid, "lead_alpha"), pairs)
        archived = {a["thread_id"]: a["archive_reason"]
                    for a in self.actions_for(res, "archived_thread")}
        # Non-seat alphas that are merely stale become archive-eligible...
        self.assertEqual(archived.get("stale-alpha"), "stale_non_seat_alpha")
        self.assertEqual(archived.get("stale-manager"), "stale_non_seat_alpha")
        self.assertEqual(archived.get("ctrl-pup"), "stale_pup_reviewer")
        # ...but running / warm / pending seats are still untouched.
        for sid in ("den-seat", "proj-lead", "pack-lead", "dom-alpha", "pack-dom",
                    "run-alpha", "warm-alpha"):
            self.assertNotIn(sid, archived, sid)
        self.assertNotIn("warm-alpha", self.wolfeden_conf["archived_ids"])


# ---------------------------------------------------------------------------
# 4. Janitor: the 24h floor for blocked pup/reviewer/cron workers.
# ---------------------------------------------------------------------------


class TestJanitorStaleBlockedWorkers(_JanitorTestBase):
    def test_blocked_workers_wait_for_the_24h_floor(self):
        svc = self.make_service(
            sessions=[
                {"id": "blocked-fresh-pup", "role": "pup", "status": "blocked",
                 "last_activity": self.now - (2.0 * HOUR)},
                {"id": "blocked-stale-pup", "role": "pup", "status": "blocked",
                 "last_activity": self.now - (25.0 * HOUR)},
                {"id": "blocked-stale-cron", "role": "cron", "status": "blocked",
                 "last_activity": self.now - (25.0 * HOUR)},
                # Control: the floor is blocked-only; a plain done pup at 2h still
                # goes once the configured min_idle (lowered to 1h) is met.
                {"id": "done-2h-pup", "role": "pup", "status": "done",
                 "last_activity": self.now - (2.0 * HOUR)},
            ],
        )
        res = self.tick(svc, overrides={"min_idle_hours": 1.0})
        pairs = self.skip_pairs(res)
        self.assertIn(("blocked-fresh-pup", "below_idle_threshold"), pairs)
        archived = {a["thread_id"]: a["archive_reason"]
                    for a in self.actions_for(res, "archived_thread")}
        self.assertEqual(archived.get("blocked-stale-pup"), "stale_blocked_pup")
        self.assertEqual(archived.get("blocked-stale-cron"), "stale_blocked_pup")
        self.assertEqual(archived.get("done-2h-pup"), "stale_pup_reviewer")
        self.assertNotIn("blocked-fresh-pup", archived)


# ---------------------------------------------------------------------------
# 5. Janitor: the 48h floor for Betas whose lead seat is gone.
# ---------------------------------------------------------------------------


class TestJanitorOrphanedBetaRules(_JanitorTestBase):
    def test_orphaned_betas_wait_48h_and_ignore_the_open_bead_guard(self):
        root = self.tmp / "projroot"
        root.mkdir()
        projects_dir = self.tmp / "projects"
        (projects_dir / "proj-1").mkdir(parents=True)
        _write_json(
            projects_dir / "proj-1" / "beads-links.json",
            {
                "project_id": "proj-1",
                "links": {"bead-open": {"thread_ids": ["beta-orphaned-bead"]}},
            },
        )
        stale = self.now - (50.0 * HOUR)  # past the 48h orphaned-Beta floor
        fresh = self.now - (1.0 * HOUR)   # below every floor
        sessions = [
            # Parent-seat variants.
            {"id": "lead-live", "role": "alpha", "status": "running", "last_activity": self.now},
            {"id": "lead-dead", "role": "alpha", "status": "done", "last_activity": stale},
            {"id": "lead-archived", "role": "alpha", "status": "done", "archived": True,
             "last_activity": stale},
            {"id": "lead-superseded", "role": "alpha", "status": "done",
             "rotated_to": "harness:newer", "last_activity": stale},
            {"id": "den-fin", "role": "alpha", "status": "done", "last_activity": stale},
            # The Betas under test.
            {"id": "beta-live-parent", "role": "beta", "status": "done",
             "parent_id": "lead-live", "last_activity": stale},
            {"id": "beta-dead-parent", "role": "beta", "status": "done",
             "parent_id": "lead-dead", "last_activity": stale},
            {"id": "beta-archived-parent", "role": "beta", "status": "done",
             "parent_id": "lead-archived", "last_activity": stale},
            {"id": "beta-superseded-parent", "role": "beta", "status": "done",
             "parent_id": "lead-superseded", "last_activity": stale},
            {"id": "beta-live-seat-parent", "role": "beta", "status": "done",
             "parent_id": "den-fin", "last_activity": stale},
            {"id": "beta-missing-parent", "role": "beta", "status": "done",
             "last_activity": stale},
            {"id": "beta-fresh", "role": "beta", "status": "done",
             "parent_id": "lead-dead", "last_activity": fresh},
            {"id": "beta-orphaned-bead", "role": "beta", "status": "done",
             "parent_id": "lead-gone", "last_activity": stale},
        ]
        svc = self.make_service(
            sessions=sessions,
            projects={"proj-1": {"root_cwd": str(root)}},
            projects_dir=projects_dir,
            beads=[{"id": "bead-open", "status": "open"}],
            den_lead={"thread_id": "den-fin", "cwd": str(root)},
        )
        res = self.tick(svc)
        archived = {a["thread_id"]: a["archive_reason"]
                    for a in self.actions_for(res, "archived_thread")}
        # Kept: live parent, terminal-but-still-a-seat parent, fresh (<48h).
        for sid in ("beta-live-parent", "beta-live-seat-parent", "beta-fresh"):
            self.assertNotIn(sid, archived, sid)
        self.assertIn(("beta-fresh", "below_idle_threshold"), self.skip_pairs(res))
        # Archived: every dead-parent variant, even with an open bead linked.
        for sid in ("beta-dead-parent", "beta-archived-parent", "beta-superseded-parent",
                    "beta-missing-parent", "beta-orphaned-bead"):
            self.assertEqual(archived.get(sid), "stale_orphaned_beta", sid)
        # The seat parents themselves: the non-seat/stale ones are cleaned,
        # the running and the Den Lead seats are not.
        self.assertEqual(archived.get("lead-dead"), "stale_non_seat_alpha")
        self.assertEqual(archived.get("lead-superseded"), "superseded_rotated")
        for sid in ("lead-live", "den-fin"):
            self.assertNotIn(sid, archived, sid)


if __name__ == "__main__":
    unittest.main()