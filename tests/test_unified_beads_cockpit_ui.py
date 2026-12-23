#!/usr/bin/env python3
"""Tests for the unified Beads cockpit (wp-qcu Phase 2).

Covers the three layers the Phase 2 implementation touches:

1. ``TestCanonicalDisplayNamingUnit`` — pure-function coverage of the
   canonical display naming surface in ``beads_store``:
   ``extract_short_uuid``, ``clean_epic_title``, ``format_bead_display_name``
   (the separator is ``chr(0x00B7)``), and ``TaskLinkStore.enrich_beads`` /
   ``enrich_epic_hierarchy`` (epic child via an in-list parent, the
   ``epic_titles`` fallback map, the embedded parent-child dependency title
   fallback, the ancestor walk, the initiative-label fallback, epic and
   standalone roots, child rollups, input non-mutation, non-list input).
2. ``TestBeadsPrAutoLinking`` / ``TestBeadsPrAutoLinkingHTTP`` — PR
   auto-linking: ``extract_bead_ids_from_pr`` (``Bead: <id>`` citations,
   case-insensitivity, punctuation trimming, word-boundary known-id matches,
   invalid tokens, type guards) and ``sync_prs_to_beads`` (OPEN & MERGED
   linked, CLOSED skipped, ``owner/repo`` from the PR url, CI normalization,
   invalid PR fields tolerated), plus the hermetic HTTP surface over the
   in-process WolfeDen server + fake ``bd`` CLI reused from
   ``tests/test_beads_routes_and_cockpit.py``: ``GET /api/beads?enriched=1``
   display fields, ``ready=1`` epic-name resolution when the parent epic row
   is filtered out, single-bead GET enrichment, and ``POST
   /api/beads/sync-prs`` (both ``gh``-backed PR feeds patched out, PR-monitor
   bindings merged, pup / den-lead mutations refused).
3. ``TestUnifiedBeadsCockpitUI`` — read-only text assertions against
   ``packages/wolfeden/index.html``: the split-mode ids are retired, the
   unified toolbar / three layouts / initiative strip / modal ids exist, the
   controller wiring (optimistic drag-drop + rollback, click-to-copy,
   blocked-by focus, auto-derived In Review, standard Kanban column order
   (wp-dr3), pack/owner resolution, ``__all__`` support, sync-prs button),
   a ``node --check`` syntax gate over every inline ``<script>`` block, a
   Node runtime pass over the extracted pure JS helpers, and the
   ``skills/beads-tasks/SKILL.md`` documentation of the canonical naming
   fields and the sync-prs route.

Hermeticity: this module invokes ``tests._isolation.install_test_sandbox()``
directly before any wolfeden backend module loads; the
HTTP tests run the server on an ephemeral port (``:0``) with every path,
session source and PR binding redirected into a ``tempfile.TemporaryDirectory``
and both ``gh``-backed PR feeds patched; unit tests keep their
``TaskLinkStore`` in a temp dir; scratch ``.js`` files live in
``.wolfepack-tmp/`` and are removed in ``finally``. No live state is touched
and the network is never used beyond the loopback test server.
"""
from __future__ import annotations

import copy
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

# Reuse the hermetic HTTP harness from the routes test module.
from tests.test_beads_routes_and_cockpit import _BeadsRoutesHarness  # noqa: E402

import beads_store as _beads_store  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402
from tests.test_beads_store import _fake_bead  # noqa: E402

MID = _beads_store.MIDDLE_DOT  # chr(0x00B7): the canonical display separator


def _display(title, bead_id, epic_name=""):
    """Python-side canonical display name, for cross-language parity checks."""
    return _beads_store.format_bead_display_name(title, bead_id, epic_name)


# --- 1. canonical display naming ------------------------------------------------


class TestCanonicalDisplayNamingUnit(unittest.TestCase):
    """Pure-function coverage of the naming + hierarchy surface in beads_store."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="unified-beads-unit-")
        self.addCleanup(tmp.cleanup)
        self.state_dir = pathlib.Path(tmp.name).resolve()
        self.store = _beads_store.TaskLinkStore("proj_x", state_dir=self.state_dir)

    def _epic_row(self, bead_id="bd-0100", title="Auth Epic", status="open"):
        return _fake_bead(bead_id, status=status, issue_type="epic", title=title)

    def _child_row(self, bead_id="bd-0001", title="Login form", parent_id="bd-0100"):
        return _fake_bead(bead_id, title=title, parent_id=parent_id)

    def test_middle_dot_separator_is_canonical(self):
        self.assertEqual(MID, chr(0x00B7))

    def test_extract_short_uuid_variants(self):
        self.assertEqual(_beads_store.extract_short_uuid("wp-3mv"), "3mv")
        self.assertEqual(_beads_store.extract_short_uuid("wp-7q0.1"), "7q0.1")
        self.assertEqual(_beads_store.extract_short_uuid("bd-0001"), "0001")
        # the part after the FIRST hyphen survives, hyphens included
        self.assertEqual(_beads_store.extract_short_uuid("my-proj-abc"), "proj-abc")
        # no hyphen: the stripped text itself keeps its place
        self.assertEqual(_beads_store.extract_short_uuid("standalone"), "standalone")
        self.assertEqual(_beads_store.extract_short_uuid("nodash"), "nodash")
        self.assertEqual(_beads_store.extract_short_uuid(""), "")
        self.assertEqual(_beads_store.extract_short_uuid("   "), "")
        self.assertEqual(_beads_store.extract_short_uuid(None), "")
        self.assertEqual(_beads_store.extract_short_uuid("  wp-3mv  "), "3mv")

    def test_clean_epic_title_strips_initiative_prefix(self):
        self.assertEqual(_beads_store.clean_epic_title("Initiative: Auth"), "Auth")
        self.assertEqual(_beads_store.clean_epic_title("initiative:  auth "), "auth")
        self.assertEqual(_beads_store.clean_epic_title("INITIATIVE: Alpha"), "Alpha")
        self.assertEqual(_beads_store.clean_epic_title("  Initiative:\tAlpha  "), "Alpha")
        # no colon after the word, or the word not at the start: untouched
        self.assertEqual(_beads_store.clean_epic_title("Initiative Alpha"), "Initiative Alpha")
        self.assertEqual(_beads_store.clean_epic_title("Mid Initiative: word"), "Mid Initiative: word")
        self.assertEqual(_beads_store.clean_epic_title("Plain Epic"), "Plain Epic")
        self.assertEqual(_beads_store.clean_epic_title(""), "")
        self.assertEqual(_beads_store.clean_epic_title("   "), "")
        self.assertEqual(_beads_store.clean_epic_title(None), "")

    def test_format_bead_display_name_canonical(self):
        self.assertEqual(_display("Login form", "wp-qcu-1"),
                         "Login form " + MID + " qcu-1")
        self.assertEqual(_display("Login form", "wp-qcu-1", "Auth Epic"),
                         "Auth Epic / Login form " + MID + " qcu-1")
        # an epic_name that still carries the prefix is cleaned on the way in
        self.assertEqual(_display("Login", "bd-1", "Initiative: Auth"),
                         "Auth / Login " + MID + " 1")
        # empty parts drop out of the canonical form
        self.assertEqual(_display("", "", ""), "")
        self.assertEqual(_display("Task", "", "Alpha"), "Alpha / Task")
        self.assertEqual(_display("", "wp-1", "Alpha"), "Alpha " + MID + " 1")
        self.assertEqual(_display("Task", "wp-1", ""), "Task " + MID + " 1")
        self.assertEqual(_display("", "bd-1", ""), "1")

    def test_enrich_epic_hierarchy_display_fields(self):
        rows = [self._epic_row(), self._child_row(),
                _fake_bead("bd-0002", title="Standalone task")]
        snapshot = copy.deepcopy(rows)
        out = _beads_store.enrich_epic_hierarchy(rows)
        # never mutates the input rows
        self.assertEqual(rows, snapshot)
        self.assertNotIn("short_uuid", rows[1])
        # ids stay the canonical machine identifiers, order preserved
        self.assertEqual([b["id"] for b in out], ["bd-0100", "bd-0001", "bd-0002"])
        by = {b["id"]: b for b in out}
        epic, child, solo = by["bd-0100"], by["bd-0001"], by["bd-0002"]
        self.assertEqual(child["issue_type"], "task")
        self.assertEqual(child["parent_id"], "bd-0100")
        self.assertEqual(child["epic_id"], "bd-0100")
        self.assertEqual(child["short_uuid"], "0001")
        self.assertEqual(child["epic_name"], "Auth Epic")
        self.assertEqual(child["display_name"],
                         "Auth Epic / Login form " + MID + " 0001")
        # the epic itself is its own root
        self.assertEqual(epic["epic_id"], None)
        self.assertEqual(epic["epic_name"], "")
        self.assertEqual(epic["display_name"], "Auth Epic " + MID + " 0100")
        self.assertEqual(epic["children_total"], 1)
        # a standalone bead carries no epic
        self.assertEqual(solo["epic_id"], None)
        self.assertEqual(solo["epic_name"], "")
        self.assertEqual(solo["display_name"],
                         "Standalone task " + MID + " 0002")

    def test_epic_titles_and_embedded_dep_fallbacks(self):
        # parent epic missing from the filtered list: epic_titles resolves it
        out = _beads_store.enrich_epic_hierarchy(
            [self._child_row()], epic_titles={"bd-0100": "Initiative: Auth Epic"})
        child = out[0]
        self.assertEqual(child["epic_id"], "bd-0100")
        self.assertEqual(child["epic_name"], "Auth Epic")
        self.assertEqual(child["display_name"],
                         "Auth Epic / Login form " + MID + " 0001")
        # last fallback: a titled parent-child dependency embedded in the bead
        child2 = _fake_bead(
            "bd-0001", title="Login form",
            dependencies=[{"type": "parent-child", "depends_on_id": "bd-0100",
                           "title": "Initiative: Deep"}])
        out2 = _beads_store.enrich_epic_hierarchy([child2])
        child2 = out2[0]
        self.assertEqual(child2["parent_id"], "bd-0100")
        self.assertEqual(child2["epic_id"], "bd-0100")
        self.assertEqual(child2["epic_name"], "Deep")
        self.assertEqual(child2["display_name"], "Deep / Login form " + MID + " 0001")

    def test_enrich_epic_hierarchy_walks_ancestor_chain(self):
        epic = self._epic_row("bd-0100", title="Initiative: Alpha")
        mid = _fake_bead("bd-0200", title="Middle", parent_id="bd-0100")
        leaf = _fake_bead("bd-0300", title="Leaf", parent_id="bd-0200")
        out = _beads_store.enrich_epic_hierarchy([epic, mid, leaf])
        by = {b["id"]: b for b in out}
        # the epic itself is its own root
        self.assertIsNone(by["bd-0100"]["epic_id"])
        # both descendants resolve to the top epic through the chain
        self.assertEqual(by["bd-0200"]["epic_id"], "bd-0100")
        self.assertEqual(by["bd-0300"]["epic_id"], "bd-0100")
        self.assertEqual(by["bd-0300"]["epic_name"], "Alpha")
        self.assertEqual(by["bd-0300"]["display_name"],
                         "Alpha / Leaf " + MID + " 0300")

    def test_enrich_epic_hierarchy_initiative_label_fallback(self):
        epic = _fake_bead("bd-0100", issue_type="epic", title="Initiative: Alpha",
                          labels=["initiative:alpha"])
        child = _fake_bead("bd-0001", title="Login form",
                           labels=["initiative:alpha"])
        out = _beads_store.enrich_epic_hierarchy([epic, child])
        by = {b["id"]: b for b in out}
        # no parent edge: the shared initiative:<slug> label binds the child
        self.assertEqual(by["bd-0001"]["epic_id"], "bd-0100")
        self.assertEqual(by["bd-0001"]["epic_name"], "Alpha")
        self.assertEqual(_beads_store.extract_initiative_label(by["bd-0001"]),
                         "alpha")
        self.assertIsNone(by["bd-0100"]["epic_id"])

    def test_enrich_beads_wolfeden_block_and_hierarchy(self):
        rows = [self._epic_row(), self._child_row()]
        snapshot = copy.deepcopy(rows)
        out = self.store.enrich_beads(rows, sessions=[], pr_states=[])
        self.assertEqual(rows, snapshot)
        by = {b["id"]: b for b in out}
        child = by["bd-0001"]
        we = child["wolfeden"]
        self.assertEqual(set(we), {"link", "threads", "active_beta", "pr",
                                   "pack_id", "epic_rollup", "eta"})
        self.assertEqual(we["threads"], [])
        self.assertIsNone(we["active_beta"])
        self.assertIsNone(we["pr"])
        self.assertEqual(we["link"]["thread_ids"], [])
        self.assertEqual(child["display_name"],
                         "Auth Epic / Login form " + MID + " 0001")
        # linked threads flow into the block on the next pass
        self.store.link_thread("bd-0001", "th-pup-1")
        out2 = self.store.enrich_beads(rows)
        we2 = {b["id"]: b for b in out2}["bd-0001"]["wolfeden"]
        self.assertEqual(we2["link"]["thread_ids"], ["th-pup-1"])

    def test_enrich_helpers_reject_non_list_input(self):
        self.assertEqual(self.store.enrich_beads(None), [])
        self.assertEqual(self.store.enrich_beads("nope"), [])
        self.assertEqual(_beads_store.enrich_epic_hierarchy(None), [])
        self.assertEqual(_beads_store.enrich_epic_hierarchy(42), [])
        # non-dict rows are skipped; the real row survives
        out = _beads_store.enrich_epic_hierarchy([self._child_row(), "junk", None])
        self.assertEqual([b.get("id") for b in out], ["bd-0001"])


# --- 2a. PR auto-linking unit tests ---------------------------------------------


class TestBeadsPrAutoLinking(unittest.TestCase):
    """Pure-function coverage of extract_bead_ids_from_pr + sync_prs_to_beads."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="unified-beads-prsync-")
        self.addCleanup(tmp.cleanup)
        self.state_dir = pathlib.Path(tmp.name).resolve()
        self.store = _beads_store.TaskLinkStore("proj_x", state_dir=self.state_dir)

    def test_extract_ignores_bad_inputs(self):
        self.assertEqual(_beads_store.extract_bead_ids_from_pr("nope"), [])
        self.assertEqual(_beads_store.extract_bead_ids_from_pr(None), [])

    def test_extract_cites_bead_lines_in_body_and_title(self):
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"body": "Ships it. Bead: bd-0001", "title": "x"}),
            ["bd-0001"])
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"body": "", "title": "Bead: bd-0002 fix"}),
            ["bd-0002"])
        # the keyword is case-insensitive and whitespace-flexible
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"body": "BEAD:   wp-qcu", "title": ""}),
            ["wp-qcu"])
        # trailing punctuation is trimmed; ")" never enters the capture
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"body": "Bead: wp-qcu.", "title": ""}),
            ["wp-qcu"])
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"body": "", "title": "Bead: wp-2)"}),
            ["wp-2"])
        # deduped in first-seen order
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"body": "Bead: bd-0001 and Bead: wp-qcu-1\nBead: bd-0001.",
                 "title": ""}),
            ["bd-0001", "wp-qcu-1"])

    def test_extract_rejects_invalid_tokens(self):
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"body": "Bead: a..b", "title": ""}),
            [])
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"body": "Bead: wp..bad and Bead: -leading", "title": ""}),
            [])

    def test_extract_known_ids_need_word_boundaries(self):
        # matched in the head ref and the title
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"head_ref": "rowan/wp-qcu-thing", "body": "", "title": ""},
                known_ids=["wp-qcu"]),
            ["wp-qcu"])
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"title": "Fix wp-qcu now", "body": ""},
                known_ids=["wp-qcu"]),
            ["wp-qcu"])
        # matches are reported in known_ids' own casing
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"body": "fix wp-qcu bug", "title": ""},
                known_ids=["WP-QCU"]),
            ["WP-QCU"])
        # alphanumeric neighbours on either side disqualify the match
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"title": "xwp-3mv and wp-3mvx and wp-3mv2", "body": ""},
                known_ids=["wp-3mv"]),
            [])

    def test_extract_known_ids_type_guards(self):
        # a bare string for known_ids is ignored, not iterated character-wise
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"head_ref": "rowan/bd-0002-x", "body": "Bead: bd-0001",
                 "title": ""},
                known_ids="bd-0002"),
            ["bd-0001"])
        # known_ids=None: citations only, branch text alone links nothing
        self.assertEqual(
            _beads_store.extract_bead_ids_from_pr(
                {"head_ref": "rowan/wp-9", "title": "ship wp-9", "body": ""}),
            [])

    def test_sync_prs_to_beads_links_open_and_merged_skips_closed(self):
        prs = [
            {"number": 9, "title": "Login form", "body": "Bead: bd-0001",
             "state": "OPEN", "url": "https://github.com/wolfe/wolfepack/pull/9",
             "head_ref": "rowan/login", "ci": "PASS"},
            {"number": 10, "title": "Second", "body": "Bead: bd-0002",
             "state": "MERGED", "url": "https://github.com/o/r/pull/10",
             "head_ref": "rowan/second"},
            {"number": 11, "title": "Old", "body": "Bead: bd-0003",
             "state": "CLOSED", "url": "https://github.com/o/r/pull/11",
             "head_ref": "rowan/old"},
            "junk",
        ]
        summary = _beads_store.sync_prs_to_beads(
            self.store, prs, known_ids=["bd-0001", "bd-0002", "bd-0003"])
        # CLOSED and non-dict entries are skipped before the scan count
        self.assertEqual(summary["prs_scanned"], 2)
        self.assertEqual(summary["linked_count"], 2)
        self.assertEqual([l["bead_id"] for l in summary["links"]],
                         ["bd-0001", "bd-0002"])
        first = summary["links"][0]
        self.assertEqual(first["pr_number"], 9)
        self.assertEqual(first["pr_url"], "https://github.com/wolfe/wolfepack/pull/9")
        self.assertEqual(first["branch"], "rowan/login")
        self.assertEqual(first["ci_status"], "pass")
        # owner/repo extracted from the PR url when the payload omits it
        rec = self.store.get_link("bd-0001")
        self.assertEqual(rec["pr_number"], 9)
        self.assertEqual(rec["pr_repo"], "wolfe/wolfepack")
        self.assertEqual(rec["ci_status"], "pass")
        # the CLOSED pr's bead was never linked
        rec3 = self.store.get_link("bd-0003")
        self.assertFalse((rec3 or {}).get("pr_number"))

    def test_sync_prs_normalizes_ci_and_tolerates_bad_pr_fields(self):
        prs = [
            {"number": 21, "title": "Odd ci", "body": "Bead: bd-0021",
             "state": "OPEN", "url": "https://github.com/o/r/pull/21",
             "head_ref": "rowan/wp-21", "ci": "not-a-ci-status"},
            {"title": "No number", "body": "Bead: bd-0022", "state": "OPEN",
             "url": "", "head_ref": "rowan/wp-22", "ci": "PENDING"},
        ]
        summary = _beads_store.sync_prs_to_beads(
            self.store, prs, known_ids=["bd-0021", "bd-0022"])
        self.assertEqual(summary["prs_scanned"], 2)
        self.assertEqual(summary["linked_count"], 2)
        by_bead = {l["bead_id"]: l for l in summary["links"]}
        # an unrecognised ci value normalizes to "" in echo and store alike
        self.assertEqual(by_bead["bd-0021"]["ci_status"], "")
        # a PR without a number still links, echoing pr_number None
        self.assertIsNone(by_bead["bd-0022"]["pr_number"])
        self.assertEqual(by_bead["bd-0022"]["branch"], "rowan/wp-22")
        rec21 = self.store.get_link("bd-0021")
        self.assertEqual(rec21["ci_status"], "")
        rec22 = self.store.get_link("bd-0022")
        self.assertIsNone(rec22["pr_number"])
        self.assertIsNone(rec22["pr_url"])
        self.assertEqual(rec22["ci_status"], "pending")


# --- 2b. unified cockpit HTTP surface --------------------------------------------


class TestBeadsPrAutoLinkingHTTP(_BeadsRoutesHarness):
    """Phase 2 HTTP surface over the isolated server: enriched display naming,
    ready-view epic fallback, single-bead enrichment, and the /api/beads/sync-prs
    auto-link sweep (both gh feeds patched out; PR-monitor bindings merged; pup
    and den-lead mutations refused)."""

    def _bead_by_id(self, body, bead_id):
        for b in body.get("beads") or []:
            if b.get("id") == bead_id:
                return b
        self.fail("bead %s missing from %r"
                  % (bead_id, [b.get("id") for b in body.get("beads") or []]))

    def _epic_like_row(self):
        return _fake_bead("bd-0100", status="open", issue_type="epic",
                          title="Auth Epic")

    def _link_store(self):
        pid = self._pid(self.proj_a)
        return _beads_store.TaskLinkStore(
            pid, state_dir=_projects._resolve_projects_dir())

    def test_enriched_list_stamps_canonical_display_fields(self):
        pid = self._pid(self.proj_a)
        self._seed_beads([
            self._epic_like_row(),
            _fake_bead("bd-0001", title="Login form", parent_id="bd-0100"),
            _fake_bead("bd-0002", title="Standalone task"),
        ])
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid, enriched="1"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["count"], 3)
        self.assertEqual(body["project_id"], pid)

        child = self._bead_by_id(body, "bd-0001")
        self.assertEqual(child["issue_type"], "task")
        self.assertEqual(child["parent_id"], "bd-0100")
        self.assertEqual(child["epic_id"], "bd-0100")
        self.assertEqual(child["short_uuid"], "0001")
        self.assertEqual(child["epic_name"], "Auth Epic")
        self.assertEqual(child["display_name"],
                         "Auth Epic / Login form " + MID + " 0001")
        self.assertEqual(set(child["wolfeden"]),
                         {"link", "threads", "active_beta", "pr",
                          "pack_id", "epic_rollup", "eta",
                          "attachment_count"})
        # the list path stamps an int count only (no attachments list or
        # story); no attachments are seeded, so every bead counts zero
        self.assertEqual(child["wolfeden"]["attachment_count"], 0)

        epic = self._bead_by_id(body, "bd-0100")
        self.assertIsNone(epic["epic_id"])
        self.assertEqual(epic["display_name"], "Auth Epic " + MID + " 0100")
        self.assertEqual(epic["children_total"], 1)
        self.assertEqual(epic["wolfeden"]["epic_rollup"]["children_total"], 1)

        solo = self._bead_by_id(body, "bd-0002")
        self.assertIsNone(solo["epic_id"])
        self.assertEqual(solo["epic_name"], "")
        self.assertEqual(solo["display_name"],
                         "Standalone task " + MID + " 0002")

    def test_ready_view_falls_back_to_epic_titles_when_bd_omits_parent(self):
        pid = self._pid(self.proj_a)
        # the epic is in_progress, so `bd ready` (open beads only) omits it
        self._seed_beads([
            _fake_bead("bd-0100", status="in_progress", issue_type="epic",
                       title="Auth Epic"),
            _fake_bead("bd-0001", title="Login form", parent_id="bd-0100"),
        ])
        status, body = self._req(
            "GET", "/api/beads?" + self._q(project_id=pid, ready="1", enriched="1"))
        self.assertEqual(status, 200, body)
        self.assertEqual([b["id"] for b in body["beads"]], ["bd-0001"])
        child = body["beads"][0]
        # the server resolved the missing parent from the full bead list
        self.assertEqual(child["epic_id"], "bd-0100")
        self.assertEqual(child["epic_name"], "Auth Epic")
        self.assertEqual(child["display_name"],
                         "Auth Epic / Login form " + MID + " 0001")

    def test_single_bead_get_is_enriched_with_display_fields(self):
        pid = self._pid(self.proj_a)
        self._seed_beads([
            _fake_bead("bd-0001", title="Login form",
                       dependencies=[{"type": "parent-child",
                                      "depends_on_id": "bd-0100",
                                      "title": "Initiative: Auth Epic"}]),
        ])
        status, body = self._req(
            "GET", "/api/beads/bd-0001?" + self._q(project_id=pid, enriched="1"))
        self.assertEqual(status, 200, body)
        bead = body["bead"]
        # the id stays the canonical machine identifier
        self.assertEqual(bead["id"], "bd-0001")
        self.assertEqual(bead["short_uuid"], "0001")
        # the epic row is absent: the embedded parent-child dependency title
        # resolves the epic name on its own
        self.assertEqual(bead["parent_id"], "bd-0100")
        self.assertEqual(bead["epic_id"], "bd-0100")
        self.assertEqual(bead["epic_name"], "Auth Epic")
        self.assertEqual(bead["display_name"],
                         "Auth Epic / Login form " + MID + " 0001")

    def test_sync_prs_route_links_cited_bead_and_exposes_pill(self):
        pid = self._pid(self.proj_a)
        self._seed_beads([
            _fake_bead("bd-0001", title="Login form"),
            _fake_bead("bd-0002", title="Second task"),
        ])
        prs = {
            "rowan/login-form": {
                "number": 7, "title": "Login form work",
                "body": "Bead: bd-0001\n\nShips the form.",
                "state": "OPEN", "url": "https://github.com/o/r/pull/7",
                "head_ref": "rowan/login-form", "repo": "o/r", "ci": "pass",
            },
            "rowan/old": {
                "number": 8, "title": "Old experiment",
                "body": "Bead: bd-0002",
                "state": "CLOSED", "url": "https://github.com/o/r/pull/8",
                "head_ref": "rowan/old", "repo": "o/r", "ci": "fail",
            },
        }
        with mock.patch.object(_server, "_fetch_repo_prs_sync", return_value=prs), \
             mock.patch.object(_server, "_collect_all_cached_prs", return_value=[]):
            status, body = self._req("POST", "/api/beads/sync-prs",
                                     {"project_id": pid})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["project_id"], pid)
        self.assertEqual(body["prs_scanned"], 1)  # the CLOSED pr is never scanned
        self.assertEqual(body["linked_count"], 1)
        self.assertEqual(body["links"], [{
            "bead_id": "bd-0001",
            "pr_number": 7,
            "pr_url": "https://github.com/o/r/pull/7",
            "branch": "rowan/login-form",
            "ci_status": "pass",
        }])

        # the next enriched list exposes the linked PR pill on the bead
        status, body = self._req("GET", "/api/beads?" + self._q(project_id=pid, enriched="1"))
        self.assertEqual(status, 200, body)
        b1 = self._bead_by_id(body, "bd-0001")
        pill = b1["wolfeden"]["pr"]
        self.assertIsNotNone(pill)
        self.assertEqual(pill["pr_number"], 7)
        self.assertEqual(pill["ci_status"], "pass")
        self.assertEqual(pill["repo"], "o/r")
        self.assertEqual(b1["wolfeden"]["link"]["pr_number"], 7)
        # the CLOSED pr's bead stayed unlinked
        b2 = self._bead_by_id(body, "bd-0002")
        self.assertIsNone(b2["wolfeden"]["pr"])

    def test_sync_prs_route_merges_pr_monitor_bindings(self):
        pid = self._pid(self.proj_a)
        self._seed_beads([_fake_bead("wp-7", title="Hotfix target")])
        # both gh feeds are empty: the PR-monitor binding is the only PR source
        self.pr_fake.bindings = [{
            "thread_id": "harness:pup-x", "repo": "o/r", "pr_number": 7,
            "pr_title": "Hotfix for wp-7", "pr_state": "OPEN",
            "ci_state": "pass", "url": "https://github.com/o/r/pull/7",
            "head_ref": "rowan/wp-7", "active": True, "failing_checks": [],
        }]
        with mock.patch.object(_server, "_fetch_repo_prs_sync", return_value={}), \
             mock.patch.object(_server, "_collect_all_cached_prs", return_value=[]):
            status, body = self._req("POST", "/api/beads/sync-prs",
                                     {"project_id": pid})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["prs_scanned"], 1)
        self.assertEqual(body["linked_count"], 1)
        self.assertEqual(body["links"][0]["bead_id"], "wp-7")
        self.assertEqual(body["links"][0]["pr_number"], 7)
        self.assertEqual(body["links"][0]["ci_status"], "pass")
        rec = self._link_store().get_link("wp-7")
        self.assertEqual(rec["pr_number"], 7)
        self.assertEqual(rec["pr_repo"], "o/r")
        self.assertEqual(rec["branch"], "rowan/wp-7")

    def test_sync_prs_route_refuses_pup_and_den_lead(self):
        pid = self._pid(self.proj_a)
        self._seed_beads([_fake_bead("bd-0001")])
        pup = self._auth(self._token("harness:pup-a", project_id=pid, tier="pup"))
        with mock.patch.object(_server, "_fetch_repo_prs_sync", return_value={}), \
             mock.patch.object(_server, "_collect_all_cached_prs", return_value=[]):
            status, body = self._req("POST", "/api/beads/sync-prs",
                                     {"project_id": pid}, headers=pup)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "pup_forbidden")

        _projects.update_den_lead({"alpha_handle": "sara",
                                   "thread_id": "harness:den-seat"})
        den = self._auth(self._token("harness:den-seat", project_id="",
                                     tier="den_lead", alpha_handle="sara"))
        with mock.patch.object(_server, "_fetch_repo_prs_sync", return_value={}), \
             mock.patch.object(_server, "_collect_all_cached_prs", return_value=[]):
            status, body = self._req("POST", "/api/beads/sync-prs",
                                     {"project_id": pid}, headers=den)
        self.assertEqual(status, 403, body)
        self.assertEqual(body["code"], "den_lead_read_only")

        # neither refused caller linked anything
        rec = self._link_store().get_link("bd-0001")
        self.assertFalse((rec or {}).get("pr_number"))


# --- 3. unified cockpit DOM / controller / JS runtime ----------------------------


class TestUnifiedBeadsCockpitUI(unittest.TestCase):
    """Static DOM/wiring assertions + Node runtime checks for index.html."""

    JS_HELPERS = (
        "beadShortUuid",
        "stripInitiativePrefix",
        "beadCleanEpicName",
        "beadDisplayName",
        "beadBlockingDeps",
        "isBeadInReview",
        "classifyBeadColumn",
    )

    @classmethod
    def setUpClass(cls):
        cls.html_path = WOLFEDEN_DIR / "index.html"
        cls.html = cls.html_path.read_text(encoding="utf-8")
        cls.skill_path = ROOT / "skills" / "beads-tasks" / "SKILL.md"
        cls.skill = cls.skill_path.read_text(encoding="utf-8")

    def _assert_present(self, needles):
        for needle in needles:
            with self.subTest(needle=needle[:80]):
                self.assertIn(needle, self.html)

    def _assert_absent(self, needles):
        for needle in needles:
            with self.subTest(needle=needle[:80]):
                self.assertNotIn(needle, self.html)

    def _extract_function(self, name):
        marker = "function " + name + "("
        start = self.html.find(marker)
        self.assertNotEqual(start, -1, "%s not found in index.html" % marker)
        open_pos = self.html.find("{", start)
        self.assertNotEqual(open_pos, -1)
        depth = 0
        for i in range(open_pos, len(self.html)):
            ch = self.html[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return self.html[start:i + 1]
        self.fail("unbalanced braces while extracting %s" % name)

    def _extract_mid_dot_const(self):
        match = re.search(r"const BEADS_MID_DOT[^;\n]*;", self.html)
        self.assertIsNotNone(match, "const BEADS_MID_DOT not found in index.html")
        return match.group(0).strip()

    def test_split_mode_ids_retired(self):
        # The split tasks/kanban shell is fully retired: one unified Beads
        # cockpit replaces the mode tabs, the second kanban board, the beads
        # filter tabs and the legacy task-board controls.
        self._assert_absent([
            'id="tasksModeTabs"',
            'data-tasks-mode="beads"',
            'data-tasks-mode="kanban"',
            'id="openTaskModalBtn"',
            'id="kanbanBoard"',
            'id="tasksArchivedList"',
            'id="beadsFilterTabs"',
            'id="beadsCardList"',
            'id="syncTasksBtn"',
            'id="taskArchiveBtn"',
            ".tasks-view.beads-mode",
            "cockpit.tasksMode",
            'classList.toggle("beads-mode"',
        ])

    def test_unified_beads_dom_ids_present(self):
        self._assert_present([
            'id="beadsBoardPanel"',
            'id="beadsToolbar"',
            'id="beadsLayoutTabs"',
            'id="beadsProjectSelect"',
            'id="beadsSearchInput"',
            'id="beadsBoardNotice"',
            'id="beadsViewport"',
            'id="beadsKanbanBoard"',
            'id="beadsAgentLanes"',
            'id="beadsDagList"',
            'id="syncBeadsPrsBtn"',
            'id="refreshBeadsBtn"',
            'id="openNewBeadModalBtn"',
        ])

    def test_layout_modes_initiative_and_filters_present(self):
        self._assert_present([
            # three layout modes on the layout tabs
            'data-beads-layout="board"',
            'data-beads-layout="agents"',
            'data-beads-layout="dag"',
            'BEADS_ALL_PROJECTS = "__all__"',
            # filters + group-by + search
            'id="beadsPackFilter"',
            'id="beadsAgentFilter"',
            'id="beadsPriorityFilter"',
            'id="beadsGroupByInitBtn"',
            # initiative filter / rollup bar
            'id="beadsInitiativeBar"',
            'id="beadsInitPills"',
            'id="beadsActiveInitSummary"',
            'id="openNewInitiativeBtn"',
        ])

    def test_bead_modal_and_assign_fields_present(self):
        self._assert_present([
            'id="newBeadModal"',
            'id="newBeadType"',
            'id="newBeadParent"',
            'id="newBeadPack"',
            'id="newBeadAssignee"',
            'id="assignBeadModal"',
            'id="linkBeadPrModal"',
        ])


    def test_controller_hook_strings_present(self):
        self._assert_present([
            '"/api/beads/sync-prs"',
            "dispatchBeadToBeta",
            "canonicalLabel",
            "beadDisplayName",
            "beadShortUuid",
            "beadCleanEpicName",
            "window._renderLegacyTasksBanner = renderLegacyTasksBanner;",
            'if (state.view === "tasks" && window._fetchBeadsList) window._fetchBeadsList();',
        ])

    def test_drag_drop_copy_and_rollback_wired(self):
        self._assert_present([
            "dataset.dropStatus",
            "moveBeadStatusOptimistic",
            "Status update rolled back",
            "data-copy-bead-id",
            "copyBeadId",
            "data-focus-bead",
            "focusBeadById",
            'cockpit.dragBeadId = String(bead.id || "");',
            'colEl.addEventListener("drop"',
            "moveBeadStatusOptimistic(bid, colMeta.dropStatus)",
            'ev.dataTransfer.getData("text/plain")',
            "drag-over",
        ])
        # the optimistic move: status set at once, PATCHed, rolled back on error
        move = self._extract_function("moveBeadStatusOptimistic")
        self.assertIn("bead.status = nextStatus", move)
        self.assertIn('method: "PATCH"', move)
        self.assertIn("bead.status = prevStatus", move)
        self.assertIn("renderUnifiedBeadsCockpit()", move)
        self.assertIn("fetchBeadsList()", move)
        # click-to-copy uses the clipboard with the legacy fallback
        copyfn = self._extract_function("copyBeadId")
        self.assertIn("writeText", copyfn)
        self.assertIn('"Copied"', copyfn)
        self.assertIn("fallbackCopyText", copyfn)

    def test_in_review_column_is_auto_derived(self):
        self._assert_present([
            'key: "in_review", label: "In Review"',
            "Auto-derived from active PRs / reviewers",
            "function isBeadInReview(bead)",
            "function classifyBeadColumn(bead, byId)",
        ])
        review = self._extract_function("isBeadInReview")
        self.assertIn("pr_number", review)
        self.assertIn("MERGED", review)
        self.assertIn("CLOSED", review)
        self.assertIn("reviewer", review)
        classify = self._extract_function("classifyBeadColumn")
        self.assertIn('isBeadInReview(bead) ? "in_review" : "in_progress"',
                      classify)
        self.assertIn("blocked", classify)

    def test_kanban_column_order_is_standard_flow(self):
        # wp-dr3: the board columns follow the standard flow
        # Ready -> In Progress -> In Review -> Blocked -> Closed (Recent),
        # and buildKanbanColumnsElement buckets beads in that same order.
        match = re.search(r"const BEAD_KANBAN_COLS = \[(.*?)\];", self.html, re.DOTALL)
        self.assertIsNotNone(match, "const BEAD_KANBAN_COLS not found in index.html")
        cols_src = match.group(1)
        keys = re.findall(r'key:\s*"([^"]+)"', cols_src)
        labels = re.findall(r'label:\s*"([^"]+)"', cols_src)
        self.assertEqual(keys, ["ready", "in_progress", "in_review", "blocked", "closed"])
        self.assertEqual(labels, ["Ready", "In Progress", "In Review", "Blocked", "Closed (Recent)"])
        # Ready leads the flow; Blocked sits directly right of In Review.
        self.assertEqual(keys.index("ready"), 0)
        self.assertEqual(keys.index("blocked"), keys.index("in_review") + 1)
        # Drop targets per column; only the closed column is collapsible.
        drops = re.findall(r'dropStatus:\s*(null|"[a-z_]+")', cols_src)
        self.assertEqual(drops, ['"open"', '"in_progress"', "null", '"blocked"', '"closed"'])
        self.assertEqual(cols_src.count("collapsible: true"), 1)
        self.assertIn('key: "closed", label: "Closed (Recent)", dropStatus: "closed", collapsible: true',
                      cols_src)
        # The column renderer buckets in the same order and renders the
        # columns in BEAD_KANBAN_COLS order, each sorted by the bead sort engine.
        kanban = self._extract_function("buildKanbanColumnsElement")
        self.assertIn(
            "const buckets = { ready: [], in_progress: [], in_review: [], blocked: [], closed: [] };",
            kanban)
        self.assertIn("for (const colMeta of BEAD_KANBAN_COLS)", kanban)
        self.assertIn("sortCockpitBeads(buckets[colMeta.key] || [], cockpit.sort, byId)", kanban)

    def test_blocked_by_chips_focus_and_dispatch(self):
        self._assert_present([
            "function focusBeadById(depId)",
            "bead-dep-chip",
            'data-focus-bead="',
            ">Dispatch</button>",
            'data-beads-action="dispatch"',
            "dispatchBeadToBeta",
        ])
        focus = self._extract_function("focusBeadById")
        self.assertIn("[data-bead-id]", focus)
        self.assertIn("bead-highlight-flash", focus)
        self.assertIn("scrollIntoView", focus)
        dispatch = self._extract_function("dispatchBeadToBeta")
        self.assertIn("beadDisplayName(bead, byId).slice(0, 120)", dispatch)

    def test_pack_and_owner_resolution_present(self):
        pack = self._extract_function("resolveBeadPack")
        self.assertIn("thread_packs", pack)
        self.assertIn("primary_pack_id", pack)
        self.assertIn("pack_id", pack)
        owner = self._extract_function("resolveBeadOwner")
        self.assertIn("active_beta", owner)
        self.assertIn("claimed_by_assignee", owner)
        self.assertIn("pup", owner)

    def test_sync_prs_button_wiring(self):
        self._assert_present([
            '"/api/beads/sync-prs"',
            'const syncPrsBtn = $cid("syncBeadsPrsBtn");',
        ])
        body = self._extract_function("syncBeadsPrs")
        for needle in ("linked_count", "prs_scanned", "BEADS_ALL_PROJECTS",
                       "btn.disabled = false", "Sync PRs"):
            self.assertIn(needle, body)

    def test_unified_render_switches_layouts(self):
        self._assert_present([
            "function renderUnifiedBeadsCockpit()",
            'const layoutTabs = $cid("beadsLayoutTabs");',
            'btn.getAttribute("data-beads-layout")',
            'style.display = effectiveLayout === "board" ? "" : "none";',
            'style.display = effectiveLayout === "agents" ? "" : "none";',
            'style.display = effectiveLayout === "dag" ? "" : "none";',
            "renderInitiativeBar(items)",
        ])
        body = self._extract_function("renderUnifiedBeadsCockpit")
        for needle in ("renderKanbanLayout(", "renderAgentLanesLayout(",
                       "renderDagListLayout(", "renderLegacyTasksBanner()"):
            self.assertIn(needle, body)

    def test_all_projects_support(self):
        self.assertIn('const BEADS_ALL_PROJECTS = "__all__";', self.html)
        self.assertIn('const BEADS_MID_DOT = "\\u00b7";', self.html)
        resolve = self._extract_function("resolveBeadsProjectId")
        self.assertIn("return BEADS_ALL_PROJECTS;", resolve)
        lst = self._extract_function("fetchBeadsList")
        self.assertIn("BEADS_ALL_PROJECTS", lst)
        self.assertIn("Promise.all", lst)
        self.assertIn('params.set("enriched", "1")', lst)
        sel = self._extract_function("syncBeadsProjectSelect")
        self.assertIn("All Projects", sel)

    def test_legacy_tasks_import_drawer_present(self):
        self._assert_present([
            'id="legacyTasksBanner"',
            'id="importLegacyTasksBtn"',
            'id="archiveLegacyTasksBtn"',
            "importLegacyTaskToBead",
            "function renderLegacyTasksBanner()",
            "function importLegacyTaskToBead(task)",
            "data-import-legacy-one",
            "data-archive-legacy-one",
            "data-toggle-legacy-list",
            'if (tgt.closest("#importLegacyTasksBtn"))',
            'if (tgt.closest("#archiveLegacyTasksBtn"))',
            "renderLegacyTasksBanner();",
        ])


    def test_inline_scripts_pass_node_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; JS syntax gate skipped")
        blocks = re.findall(r"<script>(.*?)</script>", self.html, re.DOTALL)
        self.assertTrue(blocks, "no inline <script> blocks found in index.html")
        tmp_dir = ROOT / ".wolfepack-tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        for idx, block in enumerate(blocks):
            path = tmp_dir / ("unified_cockpit_block_%d.js" % idx)
            path.write_text(block, encoding="utf-8", newline="\n")
            try:
                proc = subprocess.run(
                    [node, "--check", str(path)],
                    capture_output=True, text=True, errors="replace", timeout=120,
                )
                self.assertEqual(
                    proc.returncode, 0,
                    "node --check failed on inline <script> block %d:\n%s"
                    % (idx, proc.stderr),
                )
            finally:
                path.unlink(missing_ok=True)

    def test_js_helpers_runtime_logic(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed; JS runtime gate skipped")
        sources = [self._extract_mid_dot_const()]
        sources.extend(self._extract_function(name) for name in self.JS_HELPERS)
        script = "\n".join(sources) + "\n" + r"""
const results = {};
results.mid = BEADS_MID_DOT;
results.short_obj = beadShortUuid({ id: "wp-qcu-1" });
results.short_str = beadShortUuid("bd-0001");
results.short_prefilled = beadShortUuid({ short_uuid: "9z-x", id: "wp-ignored" });

const byId = {
  "wp-qcu-0": { id: "wp-qcu-0", title: "Initiative: Auth Epic", status: "in_progress" },
  "wp-qcu-9": { id: "wp-qcu-9", status: "open" },
  "wp-qcu-8": { id: "wp-qcu-8", status: "closed" },
};
results.display_epic_child = beadDisplayName(
  { id: "wp-qcu-1", title: "Login form", epic_id: "wp-qcu-0" }, byId);
results.display_standalone = beadDisplayName({ id: "wp-qcu-1", title: "Login form" }, byId);
results.display_prefilled = beadDisplayName(
  { id: "wp-qcu-1", title: "T", display_name: "Prefilled " + BEADS_MID_DOT + " x" }, byId);
results.epic_embedded = beadCleanEpicName({
  id: "wp-qcu-1", title: "T", parent_id: "wp-qcu-5",
  dependencies: [{ type: "parent-child", depends_on_id: "wp-qcu-5", title: "Initiative: Deep" }],
}, {});

// column classification matrix
results.col_parent_child = classifyBeadColumn({
  id: "wp-c", status: "open", parent_id: "wp-p",
  dependencies: [{ type: "parent-child", depends_on_id: "wp-p", status: "open" }],
}, { "wp-p": { id: "wp-p", status: "open" } });
results.col_open_dep = classifyBeadColumn(
  { id: "wp-c2", status: "open", dependencies: [{ depends_on_id: "wp-qcu-9", status: "open" }] }, byId);
results.col_closed_dep = classifyBeadColumn(
  { id: "wp-c3", status: "open", dependencies: [{ depends_on_id: "wp-qcu-8", status: "closed" }] }, byId);
results.col_string_dep_open = classifyBeadColumn(
  { id: "wp-c4", status: "open", dependencies: ["wp-qcu-9"] }, byId);
results.col_ip_open_pr = classifyBeadColumn({
  id: "wp-r1", status: "in_progress",
  wolfeden: { pr: { pr_number: 5, pr_state: "OPEN" }, threads: [] },
}, byId);
results.col_ip_merged_pr = classifyBeadColumn({
  id: "wp-r2", status: "in_progress",
  wolfeden: { pr: { pr_number: 6, pr_state: "MERGED" }, threads: [] },
}, byId);
results.col_ip_reviewer = classifyBeadColumn({
  id: "wp-r3", status: "in_progress",
  wolfeden: { pr: null, threads: [{ role: "reviewer", status: "running" }] },
}, byId);
results.col_ip_reviewer_done = classifyBeadColumn({
  id: "wp-r4", status: "in_progress",
  wolfeden: { threads: [{ role: "reviewer", status: "done" }] },
}, byId);
results.col_closed = classifyBeadColumn({ id: "wp-x", status: "closed" }, byId);
results.col_ready = classifyBeadColumn({ id: "wp-y", status: "open" }, byId);

console.log(JSON.stringify(results));
"""
        tmp_dir = ROOT / ".wolfepack-tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        path = tmp_dir / "unified_beads_helpers.js"
        path.write_text(script, encoding="utf-8", newline="\n")
        try:
            proc = subprocess.run(
                [node, str(path)],
                capture_output=True, text=True, errors="replace", timeout=60,
            )
            self.assertEqual(proc.returncode, 0,
                             "node run failed:\n%s" % proc.stderr)
        finally:
            path.unlink(missing_ok=True)
        results = json.loads(proc.stdout)

        self.assertEqual(results["mid"], chr(0x00B7))
        self.assertEqual(results["short_obj"], "qcu-1")
        self.assertEqual(results["short_str"], "0001")
        self.assertEqual(results["short_prefilled"], "9z-x")

        # the JS formatter and the Python canonical formatter agree exactly
        self.assertEqual(results["display_epic_child"],
                         _display("Login form", "wp-qcu-1", "Auth Epic"))
        self.assertEqual(results["display_standalone"],
                         _display("Login form", "wp-qcu-1", ""))
        self.assertEqual(results["display_epic_child"],
                         "Auth Epic / Login form " + MID + " qcu-1")
        self.assertEqual(results["display_standalone"],
                         "Login form " + MID + " qcu-1")
        self.assertEqual(results["display_prefilled"],
                         "Prefilled " + chr(0x00B7) + " x")
        self.assertEqual(results["epic_embedded"], "Deep")

        # a parent-child dependency never blocks its child
        self.assertEqual(results["col_parent_child"], "ready")
        self.assertEqual(results["col_open_dep"], "blocked")
        self.assertEqual(results["col_closed_dep"], "ready")
        self.assertEqual(results["col_string_dep_open"], "blocked")
        # in_review: an open PR or a live reviewer thread, never a merged PR
        self.assertEqual(results["col_ip_open_pr"], "in_review")
        self.assertEqual(results["col_ip_merged_pr"], "in_progress")
        self.assertEqual(results["col_ip_reviewer"], "in_review")
        self.assertEqual(results["col_ip_reviewer_done"], "in_progress")
        self.assertEqual(results["col_closed"], "closed")
        self.assertEqual(results["col_ready"], "ready")

    def test_skill_documents_canonical_naming_and_sync_prs(self):
        for needle in ("Canonical Bead Display Naming", "display_name",
                       "short_uuid", "epic_id", "epic_name",
                       "/api/beads/sync-prs", "wp-3mv", "wp-7q0.1",
                       "Bead: <id>"):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.skill)


if __name__ == "__main__":
    unittest.main(verbosity=2)