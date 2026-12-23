#!/usr/bin/env python3
"""Hermetic tests for the initiative rollup module and the ``?view=initiative`` route (wp-06a.29).

Covers:

1. ``beads_initiatives.compute_initiative_rollup`` -- completion classification
   (closed epic, every child closed, partial, empty family), ``last_updated_at``
   (newest stamp across epic + children, offsets normalized to strict ``Z``,
   None when nothing is stamped), telemetry aggregation (distinct pup runs over
   shared threads, descendant expansion, tokens/cost, local zero-cost runs,
   participating agents that never name a model, packs, deduped PRs, attachment
   sums, cycle time), child ordering/fields, purity (deep-equality on every
   input) and malformed-input degradation.
2. ``attach_initiative_sort_keys`` -- stamps epics in place, leaves tasks
   untouched, returns the same list, degrades on non-list input.
3. ``with_link_records`` -- stamps copies, never mutates its inputs.
4. HTTP against a real in-process WolfeDen server + fake ``bd`` stub:
   ``GET /api/beads/<id>?view=initiative`` answers 200 with the full rollup for
   a Human, 404 for an unknown id, 401 without/with-bad auth, 403 for a
   cross-project pup token (in-fence reads stay 200), den-lead cross-project
   reads and Human resolution without ``project_id``; ``GET /api/beads`` lists
   carry ``wolfeden.last_updated_at`` / ``wolfeden.is_completed`` on epics only.

Hermeticity: the ``tests._isolation`` sandbox is installed at module import;
every temp dir, fake ``bd`` script, project manifest, link store, attachment
manifest and token file lives in a ``tempfile.TemporaryDirectory`` via
``_BeadsRoutesHarness``; ``WOLFEPACK_*`` env vars are saved and restored; the
network is never touched beyond the loopback test server.
"""
from __future__ import annotations

import copy
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing any wolfeden backend module so module-level
# state paths are redirected away from live ~/.wolfepack.
_isolation.install_test_sandbox()

# wp-9be Gate0 guard: when sys.executable names a dead path (sandboxed
# HOME/LOCALAPPDATA), fake-bd .py spawns must run under a working interpreter
# or /api/beads answers 503 bd_not_found. Idempotent, and a no-op on healthy
# machines; install_test_sandbox() already installs this shim on first call,
# so the explicit call only documents this suite's Gate0 reliance.
_isolation.install_fake_bd_python_shim()

import beads_attachments as _ba  # noqa: E402
import beads_initiatives as _bi  # noqa: E402
import beads_store as _beads_store  # noqa: E402
import projects as _projects  # noqa: E402

from tests.test_beads_routes_and_cockpit import _BeadsRoutesHarness  # noqa: E402
from tests.test_beads_store import _fake_bead  # noqa: E402

EPIC_ID = "wp-epic"


# --- local fixtures -------------------------------------------------------------------


def _epic(**extra):
    row = {
        "id": EPIC_ID,
        "title": "Initiative: Rollup the initiatives",
        "status": "open",
        "priority": "1",
        "labels": ["initiative:rollup", "epic"],
        "description": "Mission: one detail page per initiative.",
        "issue_type": "epic",
        "assignee": None,
        "created_at": "2026-12-01T00:00:00Z",
        "updated_at": "2026-12-10T00:00:00Z",
    }
    row.update(extra)
    return row


def _child(bead_id, parent=EPIC_ID, status="open", priority="2", **extra):
    row = {
        "id": bead_id,
        "title": "Child " + bead_id,
        "status": status,
        "priority": priority,
        "labels": [],
        "assignee": None,
        "description": "",
        "issue_type": "task",
        "created_at": "2026-12-02T00:00:00Z",
        "updated_at": "2026-12-05T00:00:00Z",
        "parent": parent,
    }
    row.update(extra)
    return row


def _link_rec(**extra):
    rec = {
        "thread_ids": [],
        "active_beta_id": None,
        "pack_id": None,
        "claimed_by_assignee": None,
        "pr_repo": None,
        "pr_number": None,
        "pr_url": None,
        "branch": None,
        "ci_status": "",
    }
    rec.update(extra)
    return rec


def _stamped(row, link_rec):
    out = dict(row)
    out["wolfeden"] = {"link": dict(link_rec)}
    return out


def _sess(thread_id, role="pup", status="done", display_title=None, parent_id=None,
          total_tokens=0, cost=0.0, **extra):
    row = {
        "id": thread_id,
        "role": role,
        "status": status,
        "project_id": "proj_x",
        "stats": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "total_tokens": total_tokens,
            "est_cost_usd": cost,
        },
    }
    if display_title:
        row["display_title"] = display_title
    if parent_id:
        row["parent_id"] = parent_id
    row.update(extra)
    return row


# --- 1. completion classification -----------------------------------------------------


class TestCompletionClassification(unittest.TestCase):
    def test_closed_epic_is_completed_without_children(self):
        rollup = _bi.compute_initiative_rollup(_epic(status="closed"), [])
        self.assertTrue(rollup["is_completed"])

    def test_all_children_closed_completes_an_open_epic(self):
        rows = [
            _child("wp-c1", status="closed"),
            _child("wp-c2", status="closed"),
            _child("wp-c3", status="closed"),
        ]
        rollup = _bi.compute_initiative_rollup(_epic(), rows)
        self.assertTrue(rollup["is_completed"])
        self.assertEqual(rollup["progress"]["pct"], 100)

    def test_partially_closed_epic_is_not_completed(self):
        rows = [
            _child("wp-c1", status="closed"),
            _child("wp-c2", status="in_progress"),
            _child("wp-c3"),
        ]
        rollup = _bi.compute_initiative_rollup(_epic(), rows)
        self.assertFalse(rollup["is_completed"])
        self.assertEqual(rollup["progress"], {
            "total": 3, "closed": 1, "in_progress": 1, "blocked": 0, "open": 1, "pct": 33,
        })

    def test_open_epic_without_children_is_not_completed(self):
        rollup = _bi.compute_initiative_rollup(_epic(), [])
        self.assertFalse(rollup["is_completed"])
        self.assertEqual(rollup["progress"]["total"], 0)
        self.assertEqual(rollup["progress"]["pct"], 0)


# --- 2. last_updated_at ----------------------------------------------------------------


class TestLastUpdatedSortKey(unittest.TestCase):
    def test_newest_across_epic_and_children_wins_in_strict_z(self):
        rows = [
            # +05:30 offset lands at 2026-12-21T22:00:00Z -- older than wp-c2's stamp.
            _child("wp-c1", closed_at="2026-12-22T03:30:00+05:30"),
            _child("wp-c2", updated_at="2026-12-22T00:00:00Z"),
            _child("wp-c3", created_at="2026-12-19T00:00:00Z", updated_at="2026-12-05T00:00:00Z"),
        ]
        rollup = _bi.compute_initiative_rollup(_epic(updated_at="2026-12-10T00:00:00Z"), rows)
        self.assertEqual(rollup["last_updated_at"], "2026-12-22T00:00:00Z")

    def test_epic_closed_at_participates(self):
        rows = [_child("wp-c1", updated_at="2026-12-11T00:00:00Z")]
        rollup = _bi.compute_initiative_rollup(
            _epic(status="closed", closed_at="2026-12-30T00:00:00Z",
                  updated_at="2026-12-29T00:00:00Z"),
            rows,
        )
        self.assertEqual(rollup["last_updated_at"], "2026-12-30T00:00:00Z")

    def test_offset_timestamps_normalize_to_utc_z(self):
        # 05:00 at -05:00 is 10:00 UTC -- one second past the epic's own stamp.
        rows = [_child("wp-c1", updated_at="2026-12-21T05:00:00-05:00")]
        rollup = _bi.compute_initiative_rollup(
            _epic(updated_at="2026-12-21T09:59:59Z"), rows)
        self.assertEqual(rollup["last_updated_at"], "2026-12-21T10:00:00Z")

    def test_no_timestamps_is_none(self):
        rollup = _bi.compute_initiative_rollup({"id": "wp-epic", "status": "open"}, [])
        self.assertIsNone(rollup["last_updated_at"])


# --- 3. metrics aggregation ------------------------------------------------------------


class TestMetricsAggregation(unittest.TestCase):
    def _scenario(self):
        epic = _stamped(
            _epic(assignee="den-o"),
            _link_rec(thread_ids=["t-beta"], active_beta_id="t-beta"),
        )
        c1 = _stamped(
            _child("wp-c1", status="closed", closed_at="2026-12-15T00:00:00Z"),
            _link_rec(thread_ids=["t-pup-1"], pack_id="pack-a",
                      pr_url="https://github.com/o/r/pull/7"),
        )
        c2 = _stamped(
            _child("wp-c2", status="in_progress", assignee="sable"),
            _link_rec(thread_ids=["t-pup-1", "t-pup-2"], pack_id="pack-a",
                      pr_repo="o/r", pr_number=8),
        )
        c3 = _stamped(_child("wp-c3"), _link_rec(pack_id="pack-b"))
        # c4 shares t-pup-1 but stores no PR fields: its pill comes from the
        # PRMonitor binding on that thread.
        c4 = _stamped(_child("wp-c4"), _link_rec(thread_ids=["t-pup-1"]))
        rows = [epic, c1, c2, c3, c4]
        sessions = [
            _sess("t-beta", role="beta", display_title="Beta Bee",
                  total_tokens=2000, cost=0.5),
            _sess("t-pup-1", display_title="Pup One", total_tokens=1600, cost=0.02),
            _sess("t-pup-2", display_title="Pup Two", total_tokens=800, cost=0.0,
                  provider_id="local-basalt"),
            _sess("t-sub", display_title="Sub Pup", total_tokens=100, cost=0.01,
                  parent_id="t-pup-2"),
        ]
        pr_states = [{
            "thread_id": "t-pup-1", "repo": "o/r", "pr_number": 9,
            "url": "https://github.com/o/r/pull/9", "head_ref": "pup/1",
            "ci_state": "pass",
        }]
        return rows, sessions, pr_states

    def test_aggregates_sessions_prs_packs_agents(self):
        rows, sessions, pr_states = self._scenario()
        rollup = _bi.compute_initiative_rollup(
            rows[0], rows[1:], sessions=sessions, pr_states=pr_states)
        metrics = rollup["metrics"]
        # t-pup-1 is shared by c1/c2/c4 and t-sub is a descendant of t-pup-2:
        # every session counts exactly once and the beta adds no pup run.
        self.assertEqual(metrics["pup_runs"], 3)
        self.assertEqual(metrics["total_tokens"], 4500)
        self.assertEqual(metrics["total_cost_usd"], 0.53)
        self.assertEqual(metrics["local_zero_cost_runs"], 1)
        self.assertEqual(metrics["participating_agents"],
                         ["Beta Bee", "den-o", "Pup One", "Pup Two", "sable", "Sub Pup"])
        self.assertEqual(metrics["packs"], ["pack-a", "pack-b"])
        self.assertEqual(len(metrics["linked_prs"]), 3)
        self.assertEqual(metrics["linked_prs"][0]["url"], "https://github.com/o/r/pull/7")
        self.assertEqual(metrics["linked_prs"][1]["pr_number"], 8)
        self.assertEqual(metrics["linked_prs"][2]["pr_number"], 9)

    def test_rollup_is_pure_and_sums_attachments(self):
        rows, sessions, pr_states = self._scenario()
        attachments = {"wp-epic": 2, "wp-c1": 1, "wp-c9": 5}  # wp-c9 is not family
        epic_snapshot = copy.deepcopy(rows[0])
        rows_snapshot = copy.deepcopy(rows)
        sessions_snapshot = copy.deepcopy(sessions)
        pr_snapshot = copy.deepcopy(pr_states)
        att_snapshot = copy.deepcopy(attachments)
        rollup = _bi.compute_initiative_rollup(
            rows[0], rows[1:], sessions=sessions, pr_states=pr_states,
            attachments_counts=attachments)
        self.assertEqual(rows[0], epic_snapshot)
        self.assertEqual(rows, rows_snapshot)
        self.assertEqual(sessions, sessions_snapshot)
        self.assertEqual(pr_states, pr_snapshot)
        self.assertEqual(attachments, att_snapshot)
        # Only family members sum: epic 2 + c1 1 + the rest 0; wp-c9 is ignored.
        self.assertEqual(rollup["metrics"]["attachment_count"], 3)
        by_id = {child["id"]: child for child in rollup["children"]}
        self.assertEqual(by_id["wp-c1"]["attachment_count"], 1)
        self.assertEqual(by_id["wp-c2"]["attachment_count"], 0)
        self.assertEqual(by_id["wp-c4"]["attachment_count"], 0)

    def test_attachments_absent_yields_none(self):
        rollup = _bi.compute_initiative_rollup(_epic(), [_child("wp-c1")])
        self.assertIsNone(rollup["metrics"]["attachment_count"])
        self.assertIsNone(rollup["children"][0]["attachment_count"])

    def test_malformed_inputs_degrade(self):
        rollup = _bi.compute_initiative_rollup(None, "not-a-list")
        self.assertEqual(rollup["epic_id"], "")
        self.assertEqual(rollup["children"], [])
        self.assertFalse(rollup["is_completed"])
        self.assertIsNone(rollup["last_updated_at"])
        self.assertEqual(rollup["metrics"]["pup_runs"], 0)
        self.assertIsNone(rollup["metrics"]["attachment_count"])


# --- 4. cycle time ---------------------------------------------------------------------


class TestCycleTime(unittest.TestCase):
    def test_closed_epic_uses_closed_at(self):
        # A newer child stamp (12-25) must NOT extend a closed epic's cycle:
        # created 12-01 -> closed_at 12-20 is 19 days.
        rows = [_child("wp-c1", updated_at="2026-12-25T00:00:00Z")]
        rollup = _bi.compute_initiative_rollup(
            _epic(status="closed", closed_at="2026-12-20T00:00:00Z"), rows)
        self.assertEqual(rollup["metrics"]["cycle_time_s"], 19 * 86400)

    def test_open_epic_uses_last_activity(self):
        rows = [_child("wp-c1", updated_at="2026-12-15T00:00:00Z")]
        rollup = _bi.compute_initiative_rollup(_epic(), rows)
        self.assertEqual(rollup["metrics"]["cycle_time_s"], 14 * 86400)

    def test_no_created_at_is_none(self):
        rollup = _bi.compute_initiative_rollup({"id": "wp-epic", "status": "open"}, [])
        self.assertIsNone(rollup["metrics"]["cycle_time_s"])


# --- 5. epic identity & child summaries -------------------------------------------------


class TestEpicIdentity(unittest.TestCase):
    def test_identity_fields(self):
        rollup = _bi.compute_initiative_rollup(_epic(), [])
        self.assertEqual(rollup["epic_id"], "wp-epic")
        self.assertEqual(rollup["title"], "Initiative: Rollup the initiatives")
        self.assertEqual(rollup["display_title"], "Rollup the initiatives")
        self.assertEqual(rollup["description"], "Mission: one detail page per initiative.")
        self.assertEqual(rollup["status"], "open")
        self.assertEqual(rollup["priority"], "1")
        self.assertEqual(rollup["labels"], ["initiative:rollup", "epic"])
        self.assertEqual(rollup["created_at"], "2026-12-01T00:00:00Z")
        self.assertIsNone(rollup["closed_at"])
        self.assertIsNone(rollup["close_reason"])


class TestChildSummaries(unittest.TestCase):
    def test_children_sorted_active_first_then_priority_then_id(self):
        rows = [
            _child("wp-c-open", priority="2"),
            _child("wp-c-closed", status="closed", priority="0"),
            _child("wp-c-inprog", status="in_progress", priority="1"),
            _child("wp-other", parent="wp-someone-else"),
        ]
        rollup = _bi.compute_initiative_rollup(_epic(), rows)
        self.assertEqual([child["id"] for child in rollup["children"]],
                         ["wp-c-inprog", "wp-c-open", "wp-c-closed"])

    def test_child_summary_fields_and_close_reason_fallback(self):
        rows = [_child("wp-c1", status="closed", closed_at="2026-12-11T00:00:00Z",
                       assignee="pup-one", closed_reason="merged and verified")]
        rollup = _bi.compute_initiative_rollup(_epic(), rows)
        child = rollup["children"][0]
        self.assertEqual(set(child), {
            "id", "title", "status", "priority", "issue_type", "updated_at",
            "closed_at", "close_reason", "assignee", "pr", "attachment_count",
        })
        self.assertEqual(child["close_reason"], "merged and verified")
        self.assertEqual(child["issue_type"], "task")
        self.assertEqual(child["assignee"], "pup-one")
        self.assertEqual(child["closed_at"], "2026-12-11T00:00:00Z")
        self.assertIsNone(child["pr"])


# --- 6. list sort keys & link stamping ---------------------------------------------------


class TestAttachSortKeys(unittest.TestCase):
    def test_epics_stamped_tasks_untouched(self):
        rows = [
            _epic(),
            _child("wp-c1", status="closed", closed_at="2026-12-22T00:00:00Z"),
            _child("wp-c2", updated_at="2026-12-12T00:00:00Z"),
            _epic(id="wp-epic2", status="closed", closed_at="2026-12-20T00:00:00Z",
                  updated_at="2026-12-19T00:00:00Z"),
            {"id": "wp-task", "title": "plain", "status": "open", "issue_type": "task",
             "updated_at": "2026-12-21T00:00:00Z"},
        ]
        out = _bi.attach_initiative_sort_keys(rows)
        self.assertIs(out, rows)
        epic1 = rows[0]["wolfeden"]
        self.assertFalse(epic1["is_completed"])  # 1 of 2 children closed
        self.assertEqual(epic1["last_updated_at"], "2026-12-22T00:00:00Z")
        epic2 = rows[3]["wolfeden"]
        self.assertTrue(epic2["is_completed"])  # closed epic, no children in list
        self.assertEqual(epic2["last_updated_at"], "2026-12-20T00:00:00Z")
        self.assertNotIn("last_updated_at", rows[4].get("wolfeden", {}))
        self.assertNotIn("wolfeden", rows[4])

    def test_epic_without_children_in_list(self):
        out = _bi.attach_initiative_sort_keys([_epic()])
        wolf = out[0]["wolfeden"]
        self.assertFalse(wolf["is_completed"])  # open epic, zero children
        self.assertEqual(wolf["last_updated_at"], "2026-12-10T00:00:00Z")

    def test_non_list_degrades(self):
        self.assertIsNone(_bi.attach_initiative_sort_keys(None))
        self.assertEqual(_bi.attach_initiative_sort_keys([]), [])


class TestWithLinkRecords(unittest.TestCase):
    def test_stamps_copies_and_leaves_inputs_alone(self):
        epic = _epic()
        c1 = _child("wp-c1")
        c2 = _child("wp-c2")
        link_map = {"wp-c1": {"thread_ids": ["t-1"], "pack_id": "pack-a"}}
        epic_out, rows_out = _bi.with_link_records(epic, [epic, c1, c2], link_map)
        self.assertIs(epic_out, epic)  # no link record -> pass-through
        self.assertEqual(rows_out[0], epic)
        self.assertIsNot(rows_out[1], c1)
        self.assertEqual(rows_out[1]["wolfeden"]["link"]["thread_ids"], ["t-1"])
        self.assertEqual(rows_out[1]["wolfeden"]["link"]["pack_id"], "pack-a")
        self.assertNotIn("wolfeden", c1)
        self.assertNotIn("wolfeden", epic)
        self.assertIs(rows_out[2], c2)


# --- 7. HTTP: GET /api/beads/<id>?view=initiative ---------------------------------------


class TestInitiativeViewHttp(_BeadsRoutesHarness):
    def _seed_initiative(self):
        self._seed_beads([
            _fake_bead(
                "wp-epic", status="open", issue_type="epic",
                title="Initiative: Rollup the initiatives",
                description="Mission: one detail page per initiative.",
                priority="1", labels=["initiative:rollup"],
                created_at="2026-12-01T00:00:00Z", updated_at="2026-12-10T00:00:00Z",
            ),
            _fake_bead(
                "wp-c1", status="closed", parent="wp-epic", assignee="pup-one",
                created_at="2026-12-02T00:00:00Z", updated_at="2026-12-11T00:00:00Z",
                closed_at="2026-12-11T00:00:00Z", closed_reason="merged",
            ),
            _fake_bead(
                "wp-c2", status="in_progress", parent="wp-epic", assignee="pup-two",
                created_at="2026-12-03T00:00:00Z", updated_at="2026-12-12T00:00:00Z",
            ),
            _fake_bead(
                "wp-c3", status="open", parent="wp-epic",
                created_at="2026-12-04T00:00:00Z", updated_at="2026-12-05T00:00:00Z",
            ),
        ])
        pid_a = self._pid(self.proj_a)
        store = _beads_store.TaskLinkStore(pid_a)
        store.link_thread("wp-c2", "harness:pup-two", role="pup", pack_id="pack-x")
        store.link_pr("wp-c2", pr_number=42, pr_url="https://github.com/o/r/pull/42",
                      pr_repo="o/r", branch="pup/wp-c2")
        self._set_sessions([
            _sess("harness:pup-two", display_title="Pup Two", total_tokens=800,
                  cost=0.0, provider_id="local-basalt", status="running"),
        ])
        return pid_a

    def test_human_gets_full_rollup(self):
        pid_a = self._seed_initiative()
        q = self._q(project_id=pid_a, view="initiative")
        status, body = self._req("GET", "/api/beads/wp-epic?" + q)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["view"], "initiative")
        self.assertEqual(body["project_id"], pid_a)
        init = body["initiative"]
        self.assertEqual(init["epic_id"], "wp-epic")
        self.assertEqual(init["title"], "Initiative: Rollup the initiatives")
        self.assertEqual(init["display_title"], "Rollup the initiatives")
        self.assertEqual(init["status"], "open")
        self.assertEqual(init["priority"], "1")
        self.assertFalse(init["is_completed"])
        self.assertEqual(init["progress"], {
            "total": 3, "closed": 1, "in_progress": 1, "blocked": 0, "open": 1, "pct": 33,
        })
        self.assertEqual(init["last_updated_at"], "2026-12-12T00:00:00Z")
        self.assertEqual([child["id"] for child in init["children"]],
                         ["wp-c2", "wp-c3", "wp-c1"])
        metrics = init["metrics"]
        self.assertEqual(metrics["pup_runs"], 1)
        self.assertEqual(metrics["total_tokens"], 800)
        self.assertEqual(metrics["total_cost_usd"], 0.0)
        self.assertEqual(metrics["local_zero_cost_runs"], 1)
        self.assertEqual(metrics["cycle_time_s"], 11 * 86400)
        self.assertEqual(metrics["packs"], ["pack-x"])
        self.assertCountEqual(metrics["participating_agents"],
                              ["Pup Two", "pup-one", "pup-two"])
        self.assertNotIn("local-basalt", metrics["participating_agents"])
        self.assertEqual(len(metrics["linked_prs"]), 1)
        self.assertEqual(metrics["linked_prs"][0]["pr_number"], 42)
        self.assertEqual(metrics["linked_prs"][0]["url"], "https://github.com/o/r/pull/42")
        # The closed child carries its link-derived pill fields and close reason.
        by_id = {child["id"]: child for child in init["children"]}
        self.assertEqual(by_id["wp-c2"]["pr"]["pr_number"], 42)
        self.assertEqual(by_id["wp-c1"]["close_reason"], "merged")
        self.assertEqual(by_id["wp-c1"]["pr"], None)
        # Attachments land in the sidecar store; the rollup sums the family.
        _ba.add_attachment(pid_a, "wp-epic", title="Charter", content="mission\n")
        _ba.add_attachment(pid_a, "wp-c1", title="Shot one", content="bytes")
        _ba.add_attachment(pid_a, "wp-c1", title="Shot two", content="bytes2")
        status, body = self._req("GET", "/api/beads/wp-epic?" + q)
        self.assertEqual(status, 200, body)
        init = body["initiative"]
        self.assertEqual(init["metrics"]["attachment_count"], 3)
        by_id = {child["id"]: child for child in init["children"]}
        self.assertEqual(by_id["wp-c1"]["attachment_count"], 2)
        self.assertEqual(by_id["wp-c2"]["attachment_count"], 0)
        self.assertEqual(by_id["wp-c3"]["attachment_count"], 0)

    def test_unknown_bead_is_404(self):
        pid_a = self._seed_initiative()
        q = self._q(project_id=pid_a, view="initiative")
        status, body = self._req("GET", "/api/beads/wp-nope?" + q)
        self.assertEqual(status, 404, body)
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "not_found")
        self.assertEqual(body["bead_id"], "wp-nope")

    def test_missing_or_invalid_auth_is_401(self):
        pid_a = self._seed_initiative()
        q = self._q(project_id=pid_a, view="initiative")
        status, body = self._req("GET", "/api/beads/wp-epic?" + q, headers={})
        self.assertEqual(status, 401, body)
        self.assertEqual(body["code"], "human_auth_required")
        status, body = self._req(
            "GET", "/api/beads/wp-epic?" + q,
            headers={"Authorization": "Bearer not-a-real-token"})
        self.assertEqual(status, 401, body)
        self.assertEqual(body["code"], "invalid_thread_token")

    def test_pup_token_reads_own_project_but_is_fenced(self):
        pid_a = self._seed_initiative()
        pid_b = self._pid(self.proj_b)
        hdrs = self._auth(self._token("harness:pup-a", project_id=pid_a, tier="pup"))
        status, body = self._req(
            "GET", "/api/beads/wp-epic?" + self._q(project_id=pid_a, view="initiative"),
            headers=hdrs)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["initiative"]["epic_id"], "wp-epic")
        status, body = self._req(
            "GET", "/api/beads/wp-epic?" + self._q(project_id=pid_b, view="initiative"),
            headers=hdrs)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "cross_project_denied")

    def test_den_lead_reads_initiative_in_another_project(self):
        self._seed_initiative()
        pid_b = self._pid(self.proj_b)
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": "harness:den-seat"})
        hdrs = self._auth(self._token("harness:den-seat", project_id="", tier="den_lead",
                                      alpha_handle="sara"))
        status, body = self._req(
            "GET", "/api/beads/wp-epic?" + self._q(project_id=pid_b, view="initiative"),
            headers=hdrs)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["project_id"], pid_b)
        self.assertEqual(body["initiative"]["epic_id"], "wp-epic")
        self.assertEqual(body["initiative"]["progress"]["total"], 3)

    def test_human_resolves_initiative_without_project_id(self):
        self._seed_initiative()
        pid_a = self._pid(self.proj_a)
        pid_b = self._pid(self.proj_b)
        status, body = self._req("GET", "/api/beads/wp-epic?" + self._q(view="initiative"))
        self.assertEqual(status, 200, body)
        self.assertIn(body["project_id"], (pid_a, pid_b))
        self.assertEqual(body["initiative"]["epic_id"], "wp-epic")
        self.assertEqual(body["initiative"]["children"][0]["id"], "wp-c2")


# --- 8. HTTP: the plain list carries the sort keys ---------------------------------------


class TestListSortKeysHttp(_BeadsRoutesHarness):
    def test_list_carries_initiative_sort_keys(self):
        self._seed_beads([
            _fake_bead("wp-epic", status="open", issue_type="epic",
                       created_at="2026-12-01T00:00:00Z", updated_at="2026-12-10T00:00:00Z"),
            _fake_bead("wp-c1", status="closed", parent="wp-epic",
                       created_at="2026-12-02T00:00:00Z", updated_at="2026-12-11T00:00:00Z",
                       closed_at="2026-12-11T00:00:00Z"),
            _fake_bead("wp-c2", status="in_progress", parent="wp-epic",
                       created_at="2026-12-03T00:00:00Z", updated_at="2026-12-12T00:00:00Z"),
            _fake_bead("wp-epic2", status="closed", issue_type="epic",
                       created_at="2026-12-05T00:00:00Z", updated_at="2026-12-19T00:00:00Z",
                       closed_at="2026-12-20T00:00:00Z"),
            _fake_bead("wp-task", status="open",
                       created_at="2026-12-06T00:00:00Z", updated_at="2026-12-21T00:00:00Z"),
        ])
        pid_a = self._pid(self.proj_a)
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid_a))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["count"], 5)
        by_id = {row["id"]: row for row in body["beads"]}
        epic = by_id["wp-epic"]
        self.assertEqual(epic["wolfeden"]["last_updated_at"], "2026-12-12T00:00:00Z")
        self.assertFalse(epic["wolfeden"]["is_completed"])
        epic2 = by_id["wp-epic2"]
        self.assertEqual(epic2["wolfeden"]["last_updated_at"], "2026-12-20T00:00:00Z")
        self.assertTrue(epic2["wolfeden"]["is_completed"])
        for task_id in ("wp-c1", "wp-c2", "wp-task"):
            self.assertNotIn("last_updated_at", by_id[task_id].get("wolfeden", {}))


if __name__ == "__main__":
    unittest.main(verbosity=2)