#!/usr/bin/env python3
"""Hermetic tests for the wp-p47 Bead Show Page & PACK-SITREP dossier.

Five coverage groups, mirroring the bead's Done-when list:

1. ``TestBeadDependentsRollup`` -- ``beads_store.compute_bead_dependents``:
   the downstream scan (open + closed rows), parent-child epic exclusion,
   the merge of bd's own ``dependents`` payload (strings and dicts, with bd's
   display fields winning), the closed-last/priority/id sort, epic title
   fill-in and purity (inputs are never mutated).
2. ``TestBeadLogstatRollup`` -- ``beads_store.compute_bead_logstat``:
   transitive thread-family expansion (id/alias/parent refs, cycle-safe),
   exact token/cost/cache/local-vs-cloud math, Pup status counters, Basalt
   slot accounting, cycle-time fallbacks pinned to a fixed clock, Z-only
   ISO-8601 timestamps, and the ``TaskLinkStore.enrich_beads`` opt-ins.
3. ``TestBeadShowHttpRoute`` -- ``GET /api/beads/<id>`` against a real
   in-process WolfeDen server on an ephemeral loopback port: dependents +
   logstat in the response, dependency display-field stamping (never
   clobbering bd's own keys), graceful degradation when ``bd list`` fails,
   and 404 for an unknown bead.
4. ``TestPackSitrepPureJs`` -- the pure JS fence sliced out of
   ``index.html`` and run under Node.js: parsePackSitrep,
   toggleSitrepCheckbox, insertSitrepTemplateText, formatBeadLocalTimestamp
   (viewer-timezone rule brg_e1ee2d4907 -- no hardcoded zone),
   formatBeadDuration, buildSitrepCopyText and parseBeadHash.
5. ``TestBeadShowUiCssRoutingXssAndSkill`` -- static gates over the shipped
   files: LF/no-BOM hygiene, ``node --check`` on every inline script block,
   CSS marker/order/content, DOM ids, view routing + hash deep links, the
   drag-grace click guard, checkbox PATCH + rollback, esc() XSS escaping,
   and the beads-tasks SKILL.md documentation.

Hermeticity: the ``tests._isolation`` sandbox is installed at module import;
every temp dir, fake ``bd`` script, project manifest, link store, token file
and Node runner lives under a ``TemporaryDirectory`` or the git-ignored
``.wolfepack-tmp/`` (runners are removed in ``finally:`` blocks); module
globals are patched per test and restored; the network is never touched
beyond the loopback test server.
"""
from __future__ import annotations

import copy
import datetime
import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
SKILL_MD = ROOT / "skills" / "beads-tasks" / "SKILL.md"
TMP_DIR = ROOT / ".wolfepack-tmp"

JS_FENCE_START = "// --- Bead Show Page & PACK-SITREP pure helpers (wp-p47) ---"
JS_FENCE_END = "// --- End Bead Show Page & PACK-SITREP pure helpers (wp-p47) ---"
CSS_START = "/* Bead Show Page & PACK-SITREP Dossier (wp-p47) */"
CSS_END = "/* End Bead Show Page & PACK-SITREP Dossier (wp-p47) */"
WP7OH_CSS = "/* Tasks & Beads Cockpit Redesign (wp-7oh + wp-dr3) */"
WP7OH_CSS_END = "/* End Tasks & Beads Cockpit Redesign (wp-7oh + wp-dr3) */"
FLEET_CSS = "/* Fleet Capacity Phase 2 UI (wp-4yc.3) */"
FLEET_CSS_END = "/* End Fleet Capacity Phase 2 UI (wp-4yc.3) */"

Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
NOW = datetime.datetime(2026, 12, 20, 12, 0, 0, tzinfo=datetime.timezone.utc)

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing any wolfeden backend module so
# module-level state paths are redirected away from live ~/.wolfepack state.
_isolation.install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402

from tests.test_beads_store import _FAKE_BD_TEMPLATE, _fake_bead, _sess  # noqa: E402


# ---------------------------------------------------------------------------
# Shared extraction / execution helpers (house patterns)
# ---------------------------------------------------------------------------


def _extract_between(html: str, start_marker: str, end_marker: str) -> str:
    """The verbatim slice from ``start_marker`` through ``end_marker`` inclusive.

    Both markers must occur exactly once so a drift fails loudly.
    """
    assert html.count(start_marker) == 1, "marker not unique: %r" % start_marker
    assert html.count(end_marker) == 1, "marker not unique: %r" % end_marker
    start = html.index(start_marker)
    end = html.index(end_marker, start) + len(end_marker)
    return html[start:end]


def _extract_function(html: str, name: str) -> str:
    """Verbatim source of ``function <name>(...) { ... }`` via brace matching.

    Safe for every helper touched here: none of their string literals contain
    unbalanced braces.
    """
    marker = "function " + name + "("
    start = html.find(marker)
    if start == -1:
        raise AssertionError("%s not found in index.html" % marker)
    open_pos = html.find("{", start)
    if open_pos == -1:
        raise AssertionError("no opening brace for %s" % name)
    depth = 0
    for i in range(open_pos, len(html)):
        ch = html[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html[start:i + 1]
    raise AssertionError("unbalanced braces while extracting %s" % name)


def _div_block(html: str, start_marker: str) -> str:
    """The markup of the ``<div>`` starting at ``start_marker``, div-balanced."""
    start = html.index(start_marker)
    depth = 0
    for match in re.finditer(r"<div\b|</div>", html[start:]):
        if match.group(0) == "</div>":
            depth -= 1
            if depth == 0:
                return html[start:start + match.end()]
        else:
            depth += 1
    raise AssertionError("unbalanced <div> after %r" % start_marker)


def _run_node(js_source: str, runner_name: str) -> str:
    """Run ``js_source`` with Node.js and return stdout.

    The runner is written to the git-ignored ``.wolfepack-tmp/`` scratch dir
    and unconditionally removed afterwards. Skips when node is unavailable.
    """
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is not installed; JS runtime gate skipped")
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    path = TMP_DIR / runner_name
    path.write_text(js_source, encoding="utf-8", newline="\n")
    try:
        proc = subprocess.run(
            [node, str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=90,
        )
    finally:
        path.unlink(missing_ok=True)
    if proc.returncode != 0:
        raise AssertionError(
            "node run failed (%s):\nstdout:\n%s\nstderr:\n%s"
            % (runner_name, proc.stdout, proc.stderr))
    return proc.stdout


# ---------------------------------------------------------------------------
# 1. compute_bead_dependents
# ---------------------------------------------------------------------------


class TestBeadDependentsRollup(unittest.TestCase):
    """compute_bead_dependents: scan, merge, sort, epic fill, purity."""

    def _rows(self):
        return [
            _fake_bead("wp-p47"),
            _fake_bead("wp-a1", depends_on=["wp-p47"]),
            _fake_bead("wp-b2", status="closed",
                       dependencies=[{"type": "blocks", "depends_on_id": "wp-p47"}]),
            _fake_bead("wp-c3", depends_on=["wp-p47"]),
            _fake_bead("wp-k1",
                       dependencies=[{"type": "parent-child", "depends_on_id": "wp-p47"}]),
            _fake_bead("wp-un", depends_on=["wp-zz"]),
        ]

    def test_scan_finds_blocking_dependents_closed_last(self):
        out = _beads_store.compute_bead_dependents("wp-p47", self._rows())
        self.assertEqual([e["id"] for e in out], ["wp-a1", "wp-c3", "wp-b2"])
        first = out[0]
        self.assertEqual(first["status"], "open")
        self.assertEqual(first["dependency_type"], "blocks")
        self.assertEqual(first["short_uuid"], "a1")
        self.assertEqual(
            first["display_name"],
            "Task wp-a1 " + _beads_store.MIDDLE_DOT + " a1",
        )
        self.assertEqual(out[2]["status"], "closed")
        ids = [e["id"] for e in out]
        # A pure parent-child epic link never counts as a dependent.
        self.assertNotIn("wp-k1", ids)
        # A bead depending on something else is not downstream of the target.
        self.assertNotIn("wp-un", ids)

    def test_epic_fill_and_parent_child_exclusion(self):
        rows = [
            _fake_bead("wp-p47"),
            _fake_bead("wp-kchild", depends_on=["wp-p47"],
                       dependencies=[{"type": "parent-child", "depends_on_id": "wp-epic9"}]),
            _fake_bead("wp-pc",
                       dependencies=[{"type": "parent-child", "depends_on_id": "wp-p47"}]),
        ]
        out = _beads_store.compute_bead_dependents(
            "wp-p47", rows, epic_titles={"wp-epic9": "Initiative: Fleet Polish"},
        )
        self.assertEqual([e["id"] for e in out], ["wp-kchild"])
        entry = out[0]
        self.assertEqual(entry["epic_id"], "wp-epic9")
        self.assertEqual(entry["epic_name"], "Fleet Polish")
        self.assertEqual(
            entry["display_name"],
            "Fleet Polish / Task wp-kchild " + _beads_store.MIDDLE_DOT + " kchild",
        )
        # A pure parent-child link to the target is hierarchy, never a dependent.
        self.assertNotIn("wp-pc", [e["id"] for e in out])

    def test_existing_merge_bd_fields_win(self):
        rows = [
            _fake_bead("wp-p47"),
            _fake_bead("wp-a1", depends_on=["wp-p47"]),
        ]
        existing = [
            "wp-a1",  # duplicate of the scan hit: skipped
            "wp-x9",  # synthetic entry from a bare string id
            {"id": "wp-y8", "title": "From bd", "status": "closed",
             "priority": "1",
             "display_name": "BD Y8 " + _beads_store.MIDDLE_DOT + " y8"},
            "wp-p47",  # the target itself: skipped
            "",  # empty: skipped
        ]
        out = _beads_store.compute_bead_dependents("wp-p47", rows, existing=existing)
        self.assertEqual([e["id"] for e in out], ["wp-a1", "wp-x9", "wp-y8"])
        by_id = {e["id"]: e for e in out}
        self.assertEqual(by_id["wp-x9"]["status"], "open")
        self.assertIsNone(by_id["wp-x9"]["priority"])
        self.assertEqual(by_id["wp-x9"]["short_uuid"], "x9")
        self.assertEqual(by_id["wp-x9"]["display_name"], "x9")
        self.assertEqual(by_id["wp-y8"]["title"], "From bd")
        self.assertEqual(by_id["wp-y8"]["status"], "closed")
        self.assertEqual(by_id["wp-y8"]["priority"], "1")
        self.assertEqual(
            by_id["wp-y8"]["display_name"],
            "BD Y8 " + _beads_store.MIDDLE_DOT + " y8",
        )

    def test_sort_closed_last_then_priority_then_id(self):
        rows = [
            _fake_bead("wp-p47"),
            _fake_bead("wp-z1", depends_on=["wp-p47"], priority="3"),
            _fake_bead("wp-a9", depends_on=["wp-p47"], priority="1"),
            _fake_bead("wp-m5", depends_on=["wp-p47"]),  # default priority "2"
            _fake_bead("wp-c1", depends_on=["wp-p47"], priority="1", status="closed"),
            _fake_bead("wp-b0", depends_on=["wp-p47"], priority=None),
        ]
        out = _beads_store.compute_bead_dependents("wp-p47", rows)
        self.assertEqual(
            [e["id"] for e in out],
            ["wp-a9", "wp-m5", "wp-z1", "wp-b0", "wp-c1"],
        )

    def test_purity_and_degenerate_inputs(self):
        rows = self._rows()
        rows_snapshot = copy.deepcopy(rows)
        existing = ["wp-x9"]
        existing_snapshot = list(existing)
        out = _beads_store.compute_bead_dependents("wp-p47", rows, existing=existing)
        self.assertEqual(rows, rows_snapshot)
        self.assertEqual(existing, existing_snapshot)
        # x9 sorts after the open "2"-priority rows (None -> "9") and before
        # the closed b2.
        self.assertEqual([e["id"] for e in out], ["wp-a1", "wp-c3", "wp-x9", "wp-b2"])
        # Degenerate targets and inputs.
        self.assertEqual(_beads_store.compute_bead_dependents("", rows), [])
        self.assertEqual(_beads_store.compute_bead_dependents(None, rows), [])
        self.assertEqual(_beads_store.compute_bead_dependents("wp-p47", None), [])
        self.assertEqual(_beads_store.compute_bead_dependents("wp-p47", []), [])
        # Non-dict rows are ignored, not crashed on.
        junk = [None, "junk", 42, _fake_bead("wp-a1", depends_on=["wp-p47"])]
        self.assertEqual(
            [e["id"] for e in _beads_store.compute_bead_dependents("wp-p47", junk)],
            ["wp-a1"],
        )
        # A non-list existing payload is ignored.
        self.assertEqual(
            [e["id"] for e in
             _beads_store.compute_bead_dependents("wp-p47", rows, existing="nope")],
            ["wp-a1", "wp-c3", "wp-b2"],
        )


# ---------------------------------------------------------------------------
# 2. compute_bead_logstat + enrich_beads opt-ins
# ---------------------------------------------------------------------------


class TestBeadLogstatRollup(unittest.TestCase):
    """compute_bead_logstat: family expansion, exact math, cycle time, purity."""

    def _family(self):
        """11 matched threads (s-beta + 10 descendants) plus 3 decoys."""
        sessions = [
            _sess("s-beta", role="beta",
                  stats={"input_tokens": 1000, "output_tokens": 200,
                         "cache_read_tokens": 500, "cache_write_tokens": 50,
                         "est_cost_usd": 0.5}),
            _sess("s-pup1", parent_id="s-beta", started_at="2026-12-20T10:00:00Z",
                  stats={"input_tokens": 500, "output_tokens": 100,
                         "total_tokens": 700, "est_cost_usd": 0.25}),
            _sess("s-pup2", status="done", parent_session_id="s-beta",
                  started_at="2026-12-20T09:00:00Z",
                  finished_at="2026-12-20T09:30:00Z",
                  stats={"input_tokens": 100, "output_tokens": 50,
                         "est_cost_usd": 0.125}),
            _sess("s-pup3", parent_id="s-pup1",
                  blocker_summary="waiting on review",
                  stats={"input_tokens": 10, "output_tokens": 5,
                         "est_cost_usd": 0.0625}),
            _sess("s-rev", role="reviewer", parent_id="s-beta",
                  stats={"est_cost_usd": 0.0}),
            _sess("s-pup4", parent_id="s-beta", provider_id="local-basalt",
                  alias_ids=["s-pup4-alias"],
                  stats={"input_tokens": 20, "output_tokens": 5,
                         "cache_read_tokens": 5, "est_cost_usd": 0.0}),
            _sess("s-pup5", status="error", parent_id="s-beta",
                  stats={"est_cost_usd": 0.0}),
            _sess("s-junk", status="", parent_id="s-beta",
                  stats={"est_cost_usd": "abc", "input_tokens": -50,
                         "output_tokens": True, "total_tokens": "nan"}),
            _sess("s-cyc1", status="idle", parent_id="s-beta"),
            _sess("s-cyc2", role="scout", status="active", parent_id="s-cyc1"),
            _sess("s-aliaschild", parent_id="s-pup4-alias"),
            # Decoys: never reachable from the seed, and a cycle of their own.
            _sess("s-m1", parent_id="s-m2"),
            _sess("s-m2", parent_id="s-m1"),
            _sess("s-out", parent_id="s-someone-else"),
        ]
        bead = {"id": "wp-p47", "status": "in_progress",
                "started_at": "2026-12-20T10:00:00Z"}
        link = {"thread_ids": ["s-beta"]}
        return bead, link, sessions

    def test_family_rollup_exact_math(self):
        bead, link, sessions = self._family()
        ls = _beads_store.compute_bead_logstat(bead, link, sessions, now=NOW)
        self.assertEqual(ls["threads_count"], 11)
        self.assertEqual(ls["tokens"], {
            "input": 1630, "output": 360, "cached": 505,
            "cache_write": 50, "total": 2645,
        })
        self.assertEqual(ls["total_cost_usd"], 0.9375)
        self.assertEqual(ls["cache_hit_pct"], 23.7)
        self.assertEqual(ls["local_vs_cloud_pct"], {
            "local_pct": 1.1, "cloud_pct": 98.9,
            "local_tokens": 30, "cloud_tokens": 2615,
            "local_threads": 1, "cloud_threads": 10,
        })
        self.assertEqual(ls["pups_total"], 10)
        self.assertEqual(ls["pups_running"], 5)
        self.assertEqual(ls["pups_completed"], 1)
        self.assertEqual(ls["pups_blocked"], 1)
        self.assertEqual(ls["pups_error"], 1)
        self.assertEqual(ls["basalt_slots_used"], 1)
        self.assertEqual(ls["basalt_slot_cap"], 4)
        self.assertIsNone(ls["est_vs_actual"])

    def test_child_threads_order_and_fields(self):
        bead, link, sessions = self._family()
        ls = _beads_store.compute_bead_logstat(bead, link, sessions, now=NOW)
        children = ls["child_threads"]
        # Sorted by (parsed started_at, id): timed threads first, then id order.
        self.assertEqual(
            [c["id"] for c in children],
            ["s-pup2", "s-pup1", "s-aliaschild", "s-cyc1", "s-cyc2",
             "s-junk", "s-pup3", "s-pup4", "s-pup5", "s-rev"],
        )
        by_id = {c["id"]: c for c in children}
        self.assertEqual(by_id["s-pup2"]["parent_id"], "s-beta")
        self.assertEqual(by_id["s-pup2"]["started_at"], "2026-12-20T09:00:00Z")
        self.assertEqual(by_id["s-pup2"]["finished_at"], "2026-12-20T09:30:00Z")
        self.assertEqual(by_id["s-pup2"]["total_tokens"], 150)
        self.assertEqual(by_id["s-pup2"]["est_cost_usd"], 0.125)
        self.assertEqual(by_id["s-pup1"]["parent_id"], "s-beta")
        self.assertEqual(by_id["s-pup1"]["started_at"], "2026-12-20T10:00:00Z")
        self.assertEqual(by_id["s-pup1"]["finished_at"], "")
        self.assertEqual(by_id["s-pup1"]["total_tokens"], 700)
        self.assertEqual(by_id["s-pup3"]["parent_id"], "s-pup1")
        self.assertEqual(by_id["s-pup3"]["total_tokens"], 15)
        self.assertEqual(by_id["s-pup3"]["est_cost_usd"], 0.0625)
        self.assertEqual(by_id["s-pup4"]["parent_id"], "s-beta")
        self.assertIs(by_id["s-pup4"]["is_local"], True)
        self.assertIs(by_id["s-pup4"]["is_basalt"], True)
        self.assertEqual(by_id["s-aliaschild"]["parent_id"], "s-pup4-alias")
        self.assertEqual(by_id["s-cyc2"]["parent_id"], "s-cyc1")
        self.assertEqual(by_id["s-junk"]["total_tokens"], 0)
        self.assertEqual(by_id["s-junk"]["est_cost_usd"], 0.0)
        self.assertEqual(by_id["s-rev"]["role"], "reviewer")
        self.assertEqual(by_id["s-rev"]["status"], "running")
        self.assertEqual(by_id["s-junk"]["status"], "idle")

    def test_zulu_timestamps_only(self):
        bead, link, sessions = self._family()
        ls = _beads_store.compute_bead_logstat(bead, link, sessions, now=NOW)
        for key in ("started_at", "ended_at", "computed_at"):
            self.assertRegex(ls[key], Z_RE)
        self.assertEqual(ls["started_at"], "2026-12-20T10:00:00Z")
        self.assertEqual(ls["ended_at"], "2026-12-20T12:00:00Z")
        self.assertEqual(ls["computed_at"], "2026-12-20T12:00:00Z")
        self.assertEqual(ls["cycle_time_sec"], 7200)
        for child in ls["child_threads"]:
            for key in ("started_at", "finished_at"):
                self.assertTrue(
                    child[key] == "" or Z_RE.match(child[key]),
                    "bad %s: %r" % (key, child[key]),
                )

    def test_basalt_slot_cap_override(self):
        bead, link, sessions = self._family()
        ls = _beads_store.compute_bead_logstat(bead, link, sessions, now=NOW,
                                               basalt_slot_cap=6)
        self.assertEqual(ls["basalt_slot_cap"], 6)
        ls_abc = _beads_store.compute_bead_logstat(bead, link, sessions, now=NOW,
                                                   basalt_slot_cap="abc")
        self.assertEqual(ls_abc["basalt_slot_cap"], 4)
        ls_neg = _beads_store.compute_bead_logstat(bead, link, sessions, now=NOW,
                                                   basalt_slot_cap=-2)
        self.assertEqual(ls_neg["basalt_slot_cap"], 0)

    def test_cycle_time_fallbacks(self):
        # Open bead with no starts anywhere: no cycle, no ended_at.
        bead = {"id": "wp-p47", "status": "open",
                "created_at": "2026-12-20T08:00:00Z"}
        ls = _beads_store.compute_bead_logstat(bead, None, [], now=NOW)
        self.assertIsNone(ls["cycle_time_sec"])
        self.assertIsNone(ls["started_at"])
        self.assertIsNone(ls["ended_at"])

        # In-progress with an explicit start: ends at the pinned clock.
        bead = {"id": "wp-p47", "status": "in_progress",
                "started_at": "2026-12-20T10:00:00Z"}
        ls = _beads_store.compute_bead_logstat(bead, None, [], now=NOW)
        self.assertEqual(ls["cycle_time_sec"], 7200)
        self.assertEqual(ls["ended_at"], "2026-12-20T12:00:00Z")

        # Closed with closed_at: exact span.
        bead = {"id": "wp-p47", "status": "closed",
                "started_at": "2026-12-20T09:00:00Z",
                "closed_at": "2026-12-20T11:30:00Z"}
        ls = _beads_store.compute_bead_logstat(bead, None, [], now=NOW)
        self.assertEqual(ls["cycle_time_sec"], 9000)
        self.assertEqual(ls["ended_at"], "2026-12-20T11:30:00Z")

        # Session-start fallback for an open bead with a running session.
        sessions = [_sess("s-run", started_at="2026-12-20T09:00:00Z")]
        ls = _beads_store.compute_bead_logstat(
            {"id": "wp-p47", "status": "open"}, {"thread_ids": ["s-run"]},
            sessions, now=NOW)
        self.assertEqual(ls["cycle_time_sec"], 10800)

        # Closed without closed_at: latest session activity ends the cycle.
        sessions = [_sess("s-done", status="done",
                          finished_at="2026-12-20T09:30:00Z")]
        ls = _beads_store.compute_bead_logstat(
            {"id": "wp-p47", "status": "closed",
             "started_at": "2026-12-20T09:00:00Z"},
            {"thread_ids": ["s-done"]}, sessions, now=NOW)
        self.assertEqual(ls["cycle_time_sec"], 1800)
        self.assertEqual(ls["ended_at"], "2026-12-20T09:30:00Z")

        # created_at fallback only for non-open beads without session starts.
        bead = {"id": "wp-p47", "status": "in_progress",
                "created_at": "2026-12-20T08:00:00Z"}
        ls = _beads_store.compute_bead_logstat(bead, None, [], now=NOW)
        self.assertEqual(ls["cycle_time_sec"], 14400)

        # Offset timestamps normalize to UTC.
        bead = {"id": "wp-p47", "status": "in_progress",
                "started_at": "2026-12-20T15:30:00+05:30"}
        ls = _beads_store.compute_bead_logstat(bead, None, [], now=NOW)
        self.assertEqual(ls["started_at"], "2026-12-20T10:00:00Z")
        self.assertEqual(ls["cycle_time_sec"], 7200)

        # Sub-second precision is dropped from output; the cycle still rounds.
        bead = {"id": "wp-p47", "status": "in_progress",
                "started_at": "2026-12-20T10:00:00.250000Z"}
        ls = _beads_store.compute_bead_logstat(bead, None, [], now=NOW)
        self.assertEqual(ls["started_at"], "2026-12-20T10:00:00Z")
        self.assertEqual(ls["cycle_time_sec"], 7200)

        # A naive ``now`` is read as UTC.
        naive = datetime.datetime(2026, 12, 20, 12, 0, 0)
        bead = {"id": "wp-p47", "status": "in_progress",
                "started_at": "2026-12-20T10:00:00Z"}
        ls = _beads_store.compute_bead_logstat(bead, None, [], now=naive)
        self.assertEqual(ls["cycle_time_sec"], 7200)

    def test_zero_thread_rollup_is_all_zeros(self):
        ls = _beads_store.compute_bead_logstat(
            {"id": "wp-p47", "status": "open"}, None, [], now=NOW)
        self.assertEqual(ls["threads_count"], 0)
        self.assertEqual(ls["total_cost_usd"], 0.0)
        self.assertEqual(ls["tokens"]["total"], 0)
        self.assertEqual(ls["cache_hit_pct"], 0.0)
        self.assertEqual(ls["local_vs_cloud_pct"]["local_pct"], 0.0)
        self.assertEqual(ls["local_vs_cloud_pct"]["cloud_pct"], 0.0)
        self.assertEqual(ls["pups_total"], 0)
        self.assertEqual(ls["basalt_slots_used"], 0)
        self.assertIsNone(ls["cycle_time_sec"])
        self.assertEqual(ls["child_threads"], [])
        self.assertRegex(ls["computed_at"], Z_RE)

    def test_thread_count_fallback_split(self):
        sessions = [
            _sess("s-loc", provider_id="local-vllm"),
            _sess("s-cloud"),
        ]
        ls = _beads_store.compute_bead_logstat(
            {"id": "wp-p47", "status": "open"},
            {"thread_ids": ["s-loc", "s-cloud"]}, sessions, now=NOW)
        self.assertEqual(ls["tokens"]["total"], 0)
        self.assertEqual(ls["local_vs_cloud_pct"]["local_pct"], 50.0)
        self.assertEqual(ls["local_vs_cloud_pct"]["cloud_pct"], 50.0)
        self.assertEqual(ls["local_vs_cloud_pct"]["local_threads"], 1)
        self.assertEqual(ls["local_vs_cloud_pct"]["cloud_threads"], 1)

    def test_output_only_tokens_have_no_cache_hit(self):
        sessions = [_sess("s-out-only",
                          stats={"output_tokens": 100, "est_cost_usd": 0.01})]
        ls = _beads_store.compute_bead_logstat(
            {"id": "wp-p47", "status": "open"},
            {"thread_ids": ["s-out-only"]}, sessions, now=NOW)
        self.assertEqual(ls["cache_hit_pct"], 0.0)
        self.assertEqual(ls["tokens"]["input"], 0)
        self.assertEqual(ls["tokens"]["output"], 100)

    def test_local_vllm_is_local_but_not_basalt(self):
        # Seeds never appear in child_threads, so hang the local session off
        # a beta seed instead of seeding it directly.
        sessions = [
            _sess("s-parent", role="beta"),
            _sess("s-vllm", parent_id="s-parent", provider_id="local-vllm"),
        ]
        ls = _beads_store.compute_bead_logstat(
            {"id": "wp-p47", "status": "open"},
            {"thread_ids": ["s-parent"]}, sessions, now=NOW)
        self.assertEqual(ls["basalt_slots_used"], 0)
        # No tokens anywhere: the thread-count fallback splits 1 local / 1 cloud.
        self.assertEqual(ls["local_vs_cloud_pct"]["local_pct"], 50.0)
        self.assertEqual(ls["local_vs_cloud_pct"]["cloud_pct"], 50.0)
        child = ls["child_threads"][0]
        self.assertEqual(child["id"], "s-vllm")
        self.assertIs(child["is_local"], True)
        self.assertIs(child["is_basalt"], False)

    def test_nvfp4_model_counts_as_basalt(self):
        sessions = [
            _sess("s-parent", role="beta"),
            _sess("s-nv", parent_id="s-parent", model="llama-70b-nvfp4"),
        ]
        ls = _beads_store.compute_bead_logstat(
            {"id": "wp-p47", "status": "open"},
            {"thread_ids": ["s-parent"]}, sessions, now=NOW)
        self.assertEqual(ls["basalt_slots_used"], 1)
        child = ls["child_threads"][0]
        self.assertEqual(child["id"], "s-nv")
        self.assertIs(child["is_basalt"], True)

    def test_rollup_is_pure(self):
        bead, link, sessions = self._family()
        bead_snapshot = copy.deepcopy(bead)
        link_snapshot = copy.deepcopy(link)
        sessions_snapshot = copy.deepcopy(sessions)
        _beads_store.compute_bead_logstat(bead, link, sessions, now=NOW)
        self.assertEqual(bead, bead_snapshot)
        self.assertEqual(link, link_snapshot)
        self.assertEqual(sessions, sessions_snapshot)

    def test_enrich_beads_opt_in_compat(self):
        with tempfile.TemporaryDirectory(prefix="wpp47-enrich-") as tmp:
            store = _beads_store.TaskLinkStore(
                "proj_x", store_path=pathlib.Path(tmp) / "links.json")
            store.link_thread("wp-p47", "s-beta", role="beta")
            beads = [_fake_bead("wp-p47")]
            beads_snapshot = copy.deepcopy(beads)
            sessions = [_sess("s-beta", role="beta",
                              stats={"input_tokens": 10, "est_cost_usd": 0.01})]
            # Default: no logstat, no dependents.
            out = store.enrich_beads(beads, sessions=sessions)
            self.assertIn("wolfeden", out[0])
            self.assertNotIn("logstat", out[0]["wolfeden"])
            self.assertNotIn("dependents", out[0])
            # Opt-ins: logstat + dependents on copies only.
            all_beads = [_fake_bead("wp-p47"),
                         _fake_bead("wp-next", depends_on=["wp-p47"])]
            out2 = store.enrich_beads(beads, sessions=sessions,
                                      include_logstat=True, all_beads=all_beads)
            self.assertIn("logstat", out2[0]["wolfeden"])
            self.assertEqual(out2[0]["wolfeden"]["logstat"]["threads_count"], 1)
            self.assertEqual([d["id"] for d in out2[0]["dependents"]], ["wp-next"])
            # The input beads are never mutated.
            self.assertEqual(beads, beads_snapshot)
            self.assertNotIn("wolfeden", beads[0])
            self.assertNotIn("dependents", beads[0])


# ---------------------------------------------------------------------------
# 3. GET /api/beads/<id> over a real in-process HTTP server
# ---------------------------------------------------------------------------


class _FakePrMonitor:
    """In-test stand-in for the module-level PR monitor singleton."""

    def __init__(self):
        self.bindings = []

    def list_bindings(self, *, active_only=False):
        out = [dict(b) for b in self.bindings]
        if active_only:
            out = [b for b in out if b.get("active")]
        return out


class _FakeApprovals:
    """Empty approvals registry so the cockpit never reads live state."""

    def list_for_project(self, project_id):
        return []

    def list_all(self, *, project_id=None):
        return []


# A fake bd stub whose `list` always fails while `show` keeps working: used
# to prove the sibling list on the single-bead GET is best-effort.
_BD_LIST_FAIL_TEMPLATE = r'''#!/usr/bin/env python3
"""Fake bd stub whose `list` always fails while `show` keeps working."""
import json
import sys

DB_PATH = __DB_PATH__
VERSION_LINE = "bd version 0.42.0-fake"


def _load():
    try:
        with open(DB_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def main():
    argv = sys.argv[1:]
    if not argv:
        sys.stderr.write("fake bd: usage\n")
        return 1
    command = argv[0]
    if command in ("--version", "version"):
        sys.stdout.write(VERSION_LINE + "\n")
        return 0
    if command == "list":
        sys.stderr.write("fake bd: simulated list failure\n")
        return 1
    if command == "show":
        bead_id = argv[1] if len(argv) > 1 else ""
        for bead in _load():
            if str(bead.get("id")) == bead_id:
                sys.stdout.write(json.dumps(bead, indent=2) + "\n")
                return 0
        sys.stdout.write("[]\n")
        return 0
    sys.stderr.write("fake bd: unsupported command: " + command + "\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
'''


class _BeadShowHttpHarness(unittest.TestCase):
    """Shared scaffolding: temp dirs, fake bd, patched module state, and a
    real in-process WolfeDen server on an ephemeral loopback port.

    Nothing outside the temp dir is read or written; ``:4100`` and
    ``~/.wolfepack`` are never touched.
    """

    ENV_KEYS = (
        "WOLFEPACK_BD_BIN",
        "WOLFEPACK_PROJECTS_DIR",
        "WOLFEPACK_DEN_LEAD_PATH",
        "WOLFEPACK_PR_BINDINGS_FILE",
        "WOLFEPACK_RUNTIME_TOKENS_PATH",
        "WOLFEPACK_TASKS_LOG_DIR",
        "FAKE_BD_MODE",
    )

    def setUp(self):
        self._saved_env = {key: os.environ.get(key) for key in self.ENV_KEYS}
        tmp = tempfile.TemporaryDirectory(prefix="bead-show-http-test-")
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()

        self.repo = self.tmp / "repo"
        (self.repo / ".git").mkdir(parents=True)

        # Fake cross-platform bd CLI (a .py target runs under sys.executable).
        self.bd_db_path = self.tmp / "fake-bd-db.json"
        self.bd_script = self.tmp / "fake_bd.py"
        self.bd_script.write_text(
            _FAKE_BD_TEMPLATE.replace("__DB_PATH__", json.dumps(str(self.bd_db_path))),
            encoding="utf-8",
            newline="\n",
        )

        projects_dir = self.tmp / "projects"
        projects_dir.mkdir()
        task_logs = self.tmp / "task-logs"
        task_logs.mkdir()
        os.environ["WOLFEPACK_BD_BIN"] = str(self.bd_script)
        os.environ.pop("FAKE_BD_MODE", None)
        os.environ["WOLFEPACK_PROJECTS_DIR"] = str(projects_dir)
        os.environ["WOLFEPACK_DEN_LEAD_PATH"] = str(projects_dir / "den-lead.json")
        os.environ["WOLFEPACK_PR_BINDINGS_FILE"] = str(
            self.tmp / "absent-bindings.json")
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(
            self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_TASKS_LOG_DIR"] = str(task_logs)
        self.addCleanup(self._restore_env)

        self._patchers = []

        def _patch(target, attr, **kwargs):
            patcher = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(patcher)
            return patcher.start()

        _patch(_server, "WOLFEDEN_CONFIG_PATH", new=self.tmp / "wolfeden.json")
        _patch(_server, "RUNTIME_TOKENS_PATH",
               new=self.tmp / "runtime-tokens-global.json")
        _patch(_server, "WOLFEDEN_TASKS_PATH", new=self.tmp / "tasks.json")
        _patch(_server, "DEMO_MODE", new=False)
        _patch(_projects, "PROJECTS_PATH", new=projects_dir / "projects.json")
        _patch(_projects, "PROJECTS_DIR", new=projects_dir)
        _patch(_projects, "DEN_LEAD_PATH", new=projects_dir / "den-lead.json")
        _patch(_server, "_compute_spend_guard", return_value={})
        _patch(_server, "_APPROVALS", new=_FakeApprovals())
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)
        self._sessions_mock = _patch(_server, "_list_sessions", return_value=[])
        self.pr_fake = _FakePrMonitor()
        _patch(_server, "_get_pr_monitor", return_value=self.pr_fake)

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _server._RECENT_LAUNCH_TS[:] = []

        payload = {"name": "Repo A", "slug": "repo-a", "root_cwd": str(self.repo)}
        project, _state = _projects.create_project(payload)
        self.pid = str(project["id"])

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self._server_thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()
        self.addCleanup(self._teardown_harness)

    def _teardown_harness(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        self._server_thread.join(timeout=5)
        for patcher in reversed(self._patchers):
            try:
                patcher.stop()
            except Exception:
                pass
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _q(self, **params):
        return urllib.parse.urlencode(
            {k: str(v) for k, v in params.items() if v is not None})

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.httpd.server_address[1], timeout=15)
        try:
            hdrs = dict(headers or {})
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
                hdrs["Content-Length"] = str(len(data))
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        finally:
            conn.close()
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = {"_raw": raw.decode("utf-8", "replace")}
        return status, parsed

    def _seed_beads(self, rows):
        self.bd_db_path.write_text(
            json.dumps(list(rows), indent=2) + "\n", encoding="utf-8", newline="\n")

    def _set_sessions(self, sessions):
        self._sessions_mock.return_value = [dict(s) for s in sessions]

    def _get_bead(self, bead_id):
        path = "/api/beads/" + urllib.parse.quote(bead_id, safe="") + "?" + \
            self._q(project_id=self.pid)
        return self._req("GET", path)


class TestBeadShowHttpRoute(_BeadShowHttpHarness):
    """GET /api/beads/<id>: dependents + logstat + dep stamping, hermetic."""

    def test_single_bead_get_returns_dependents_logstat_and_stamped_deps(self):
        sitrep = (
            "### 1. MISSION\nShow the bead.\n\n"
            "### 2. ACCEPTANCE\n- [ ] Done when tested.\n"
        )
        self._seed_beads([
            _fake_bead("wp-p47", status="in_progress", description=sitrep,
                       dependencies=[
                           {"type": "blocks", "depends_on_id": "wp-zz"},
                           {"type": "blocks", "depends_on_id": "wp-keep",
                            "short_uuid": "custom",
                            "display_name": "Keep Me · keep"},
                       ],
                       dependents=["wp-legacy1"]),
            _fake_bead("wp-zz", title="Blocker Zed"),
            _fake_bead("wp-keep"),
            _fake_bead("wp-legacy1", depends_on=["wp-p47"]),
            _fake_bead("wp-a1", depends_on=["wp-p47"]),
            _fake_bead("wp-b2", status="closed",
                       dependencies=[{"type": "blocks", "depends_on_id": "wp-p47"}]),
            _fake_bead("wp-epicchild",
                       dependencies=[{"type": "parent-child",
                                      "depends_on_id": "wp-p47"}]),
            _fake_bead("wp-unrelated", depends_on=["wp-zz"]),
        ])
        # Link only the beta: the pup joins via parent expansion, so it is a
        # child thread rather than a second seed.
        link_store = _beads_store.TaskLinkStore(self.pid)
        link_store.link_thread("wp-p47", "http-beta", role="beta")
        self._set_sessions([
            _sess("http-beta", role="beta",
                  stats={"input_tokens": 100, "output_tokens": 10,
                         "est_cost_usd": 0.5}),
            _sess("http-pup", parent_id="http-beta",
                  stats={"input_tokens": 50, "output_tokens": 5,
                         "est_cost_usd": 0.25}),
        ])
        status, data = self._get_bead("wp-p47")
        self.assertEqual(status, 200, data)
        bead = data["bead"]
        # Dependents: scan hits + bd's own legacy entry, closed last.
        self.assertEqual([d["id"] for d in bead["dependents"]],
                         ["wp-a1", "wp-legacy1", "wp-b2"])
        dep_ids = [d["id"] for d in bead["dependents"]]
        self.assertNotIn("wp-epicchild", dep_ids)
        self.assertNotIn("wp-unrelated", dep_ids)
        a1 = [d for d in bead["dependents"] if d["id"] == "wp-a1"][0]
        self.assertEqual(a1["short_uuid"], "a1")
        self.assertEqual(
            a1["display_name"], "Task wp-a1 " + _beads_store.MIDDLE_DOT + " a1")
        # Dependency stamping: bd-supplied keys are never clobbered.
        deps_by_id = {str(item.get("depends_on_id")): item
                      for item in bead["dependencies"]}
        zz = deps_by_id["wp-zz"]
        self.assertEqual(zz["short_uuid"], "zz")
        self.assertEqual(
            zz["display_name"], "Blocker Zed " + _beads_store.MIDDLE_DOT + " zz")
        keep = deps_by_id["wp-keep"]
        self.assertEqual(keep["short_uuid"], "custom")
        self.assertEqual(keep["display_name"], "Keep Me · keep")
        # Logstat over the linked family.
        ls = bead["wolfeden"]["logstat"]
        self.assertIsNone(ls["est_vs_actual"])
        self.assertEqual(ls["threads_count"], 2)
        self.assertEqual(ls["total_cost_usd"], 0.75)
        self.assertEqual(ls["tokens"]["total"], 165)
        self.assertEqual([c["id"] for c in ls["child_threads"]], ["http-pup"])
        self.assertEqual(ls["child_threads"][0]["parent_id"], "http-beta")
        self.assertEqual(ls["child_threads"][0]["total_tokens"], 55)
        self.assertEqual(ls["child_threads"][0]["est_cost_usd"], 0.25)
        # The link record round-trips.
        self.assertEqual(sorted(bead["wolfeden"]["link"]["thread_ids"]),
                         ["http-beta"])

    def test_get_survives_bd_list_failure(self):
        # A wrapper whose `list` always fails while `show` keeps working: the
        # sibling list is best-effort, so the GET still answers 200 with an
        # empty dependents rollup and a working logstat.
        wrapper = self.tmp / "fake_bd_list_fail.py"
        wrapper.write_text(
            _BD_LIST_FAIL_TEMPLATE.replace(
                "__DB_PATH__", json.dumps(str(self.bd_db_path))),
            encoding="utf-8",
            newline="\n",
        )
        os.environ["WOLFEPACK_BD_BIN"] = str(wrapper)
        self._seed_beads([
            _fake_bead("wp-p47", status="in_progress"),
            _fake_bead("wp-a1", depends_on=["wp-p47"]),
        ])
        link_store = _beads_store.TaskLinkStore(self.pid)
        link_store.link_thread("wp-p47", "http-beta", role="beta")
        self._set_sessions([
            _sess("http-beta", role="beta",
                  stats={"input_tokens": 7, "est_cost_usd": 0.125}),
        ])
        status, data = self._get_bead("wp-p47")
        self.assertEqual(status, 200, data)
        bead = data["bead"]
        self.assertEqual(bead["dependents"], [])
        ls = bead["wolfeden"]["logstat"]
        self.assertEqual(ls["threads_count"], 1)
        self.assertEqual(ls["total_cost_usd"], 0.125)

    def test_unknown_bead_is_404(self):
        self._seed_beads([_fake_bead("wp-p47")])
        status, data = self._get_bead("wp-nope")
        self.assertEqual(status, 404)
        self.assertEqual(data.get("code"), "not_found")


# ---------------------------------------------------------------------------
# 4. The pure JS fence, run under Node.js
# ---------------------------------------------------------------------------


class TestPackSitrepPureJs(unittest.TestCase):
    """The wp-p47 pure-helper fence sliced out of index.html, run in Node."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.slice_src = _extract_between(cls.html, JS_FENCE_START, JS_FENCE_END)

    def _run(self, harness_js, runner_name):
        return json.loads(_run_node(self.slice_src + "\n" + harness_js, runner_name))

    # -- parsePackSitrep ----------------------------------------------------

    def test_parse_pack_sitrep_structured(self):
        desc = (
            "Preamble line\n"
            "### 1. MISSION\n"
            "Deliver the show page.\n"
            "### 2. ACCEPTANCE\n"
            "- [ ] First thing\n"
            "- [x] Second thing\n"
            "  - [ ] indented third\n"
            "### 3. FLEET & SCOPE\n"
            "Agent: Wolfe. Files: a, b.\n"
            "### 4. RISKS & BLOCKERS\n"
            "None."
        )
        harness = (
            "var out = parsePackSitrep(" + json.dumps(desc) + ");\n"
            "console.log(JSON.stringify(out));\n"
        )
        res = self._run(harness, "wpp47_parse_structured.js")
        self.assertTrue(res["structured"])
        self.assertEqual(res["preamble"], "Preamble line")
        self.assertEqual(res["sections"]["mission"], "Deliver the show page.")
        self.assertEqual(
            res["sections"]["acceptance"],
            "- [ ] First thing\n- [x] Second thing\n  - [ ] indented third")
        self.assertEqual(res["sections"]["fleet"], "Agent: Wolfe. Files: a, b.")
        self.assertEqual(res["sections"]["risks"], "None.")
        self.assertEqual(res["checklist"], [
            {"index": 1, "lineIndex": 4, "checked": False, "text": "First thing"},
            {"index": 2, "lineIndex": 5, "checked": True, "text": "Second thing"},
            {"index": 3, "lineIndex": 6, "checked": False, "text": "indented third"},
        ])
        self.assertEqual(res["checklistTotal"], 3)
        self.assertEqual(res["checklistDone"], 1)
        self.assertEqual(res["checklistPct"], 33)
        self.assertEqual(res["raw"], desc)

    def test_parse_pack_sitrep_legacy_fallback(self):
        desc = "Just free text\n- [ ] loose todo\n* [X] done thing\n"
        harness = (
            "var out = parsePackSitrep(" + json.dumps(desc) + ");\n"
            "console.log(JSON.stringify(out));\n"
        )
        res = self._run(harness, "wpp47_parse_legacy.js")
        self.assertFalse(res["structured"])
        self.assertEqual(
            res["preamble"],
            "Just free text\n- [ ] loose todo\n* [X] done thing")
        self.assertEqual(res["checklist"], [
            {"index": 1, "lineIndex": 1, "checked": False, "text": "loose todo"},
            {"index": 2, "lineIndex": 2, "checked": True, "text": "done thing"},
        ])
        self.assertEqual(res["checklistTotal"], 2)
        self.assertEqual(res["checklistDone"], 1)
        self.assertEqual(res["checklistPct"], 50)
        self.assertEqual(res["raw"], desc)

    def test_parse_pack_sitrep_empty_and_unstructured_gates(self):
        harness = (
            "var out = [\n"
            "  parsePackSitrep(''),\n"
            "  parsePackSitrep(null),\n"
            "  parsePackSitrep(undefined),\n"
            "  parsePackSitrep('### 1. MISSION\\n- [ ] not acceptance\\n"
            "### 2. ACCEPTANCE\\n- [ ] real one\\n'),\n"
            "];\n"
            "console.log(JSON.stringify(out.map(function (r) {\n"
            "  return {structured: r.structured, checklist: r.checklist.length,\n"
            "          total: r.checklistTotal, done: r.checklistDone,\n"
            "          pct: r.checklistPct, raw: r.raw};\n"
            '})));'
        )
        res = self._run(harness, "wpp47_parse_gates.js")
        for row in res[:3]:
            self.assertFalse(row["structured"])
            self.assertEqual(row["checklist"], 0)
            self.assertEqual(row["total"], 0)
            self.assertEqual(row["done"], 0)
            self.assertEqual(row["pct"], 0)
            self.assertEqual(row["raw"], "")
        row = res[3]
        self.assertTrue(row["structured"])
        # Only the acceptance-section item is counted; "- [ ]" is still open.
        self.assertEqual(row["checklist"], 1)
        self.assertEqual(row["total"], 1)
        self.assertEqual(row["done"], 0)
        self.assertEqual(row["pct"], 0)

    def test_sitrep_heading_variants(self):
        harness = (
            "var heads = ['## 2. ACCEPTANCE', '### 3. FLEET', '### 4. RISKS',\n"
            "             '### 4. RISKS AND BLOCKERS', '### 1 MISSION',\n"
            "             '### 1. mission', '#### 1. MISSION'];\n"
            "var out = heads.map(function (h) {\n"
            "  return parsePackSitrep(h + '\\nbody\\n').structured;\n"
            "});\n"
            "console.log(JSON.stringify(out));\n"
        )
        res = self._run(harness, "wpp47_heading_variants.js")
        self.assertEqual(res, [True, True, True, True, True, True, False])

    # -- toggleSitrepCheckbox / insertSitrepTemplateText --------------------

    def test_toggle_sitrep_checkbox(self):
        harness = r"""
var lines = ["### 2. ACCEPTANCE", "- [ ] first", "* [X] second",
             "  - [ ] indented", "plain line", "- [ ] keep brackets [x] inside"];
var desc = lines.join("\n");
var out = {
  l1: toggleSitrepCheckbox(desc, 1, true),
  l2: toggleSitrepCheckbox(desc, 2, false),
  l3: toggleSitrepCheckbox(desc, 3, true),
  l5: toggleSitrepCheckbox(desc, 5, true),
  bad: [-1, 999, 1.5, "abc", undefined].map(function (i) {
    return toggleSitrepCheckbox(desc, i, true) === desc;
  }),
  plain0: toggleSitrepCheckbox(desc, 0, true) === desc,
  plain4: toggleSitrepCheckbox(desc, 4, true) === desc,
};
var d2 = "### 2. ACCEPTANCE\n- [ ] a\n- [ ] b\n";
var t = toggleSitrepCheckbox(d2, 1, true);
t = toggleSitrepCheckbox(t, 2, true);
out.roundTripPct = parsePackSitrep(t).checklistPct;
console.log(JSON.stringify(out));
"""
        res = self._run(harness, "wpp47_toggle.js")
        self.assertEqual(res["l1"].split("\n")[1], "- [x] first")
        self.assertEqual(res["l2"].split("\n")[2], "* [ ] second")
        self.assertEqual(res["l3"].split("\n")[3], "  - [x] indented")
        self.assertEqual(
            res["l5"].split("\n")[5], "- [x] keep brackets [x] inside")
        self.assertTrue(all(res["bad"]))
        self.assertTrue(res["plain0"])
        self.assertTrue(res["plain4"])
        self.assertEqual(res["roundTripPct"], 100)

    def test_insert_sitrep_template_text(self):
        harness = r"""
var out = {
  empty: insertSitrepTemplateText(""),
  blank: insertSitrepTemplateText("   \n  "),
  appended: insertSitrepTemplateText("Existing notes"),
  trailWs: insertSitrepTemplateText("Notes   \n\n"),
  idem1: insertSitrepTemplateText("### 1. MISSION\nstuff"),
  idem2: insertSitrepTemplateText("###1. MISSION x"),
  idem3: insertSitrepTemplateText("blah ### 1. mission blah"),
  template: BEAD_SITREP_TEMPLATE,
};
console.log(JSON.stringify(out));
"""
        res = self._run(harness, "wpp47_insert_template.js")
        template = res["template"]
        for heading in ("### 1. MISSION", "### 2. ACCEPTANCE",
                        "### 3. FLEET & SCOPE", "### 4. RISKS & BLOCKERS"):
            self.assertIn(heading, template)
        self.assertEqual(res["empty"], template)
        self.assertEqual(res["blank"], template)
        self.assertEqual(res["appended"], "Existing notes\n\n" + template)
        self.assertEqual(res["trailWs"], "Notes\n\n" + template)
        self.assertEqual(res["idem1"], "### 1. MISSION\nstuff")
        self.assertEqual(res["idem2"], "###1. MISSION x")
        self.assertEqual(res["idem3"], "blah ### 1. mission blah")

    # -- formatting ----------------------------------------------------------

    def test_format_bead_local_timestamp_viewer_tz(self):
        harness = r"""
var iso = "2026-07-15T12:30:00Z";
var out = {
  empty: formatBeadLocalTimestamp(""),
  nul: formatBeadLocalTimestamp(null),
  undef: formatBeadLocalTimestamp(undefined),
  junk1: formatBeadLocalTimestamp("not-a-date"),
  junk2: formatBeadLocalTimestamp("abc!!"),
  utc: formatBeadLocalTimestamp(iso, {locale: "en-US", timeZone: "UTC"}),
  tokyo: formatBeadLocalTimestamp(iso, {locale: "en-US", timeZone: "Asia/Tokyo"}),
  london: formatBeadLocalTimestamp(iso, {locale: "en-US", timeZone: "Europe/London"}),
  localDefault: formatBeadLocalTimestamp(iso),
  badZone: formatBeadLocalTimestamp(iso, {locale: "en-US", timeZone: "Mars/Olympus"}),
  emDash: BEAD_SITREP_EM_DASH,
};
console.log(JSON.stringify(out));
"""
        res = self._run(harness, "wpp47_timestamps.js")
        em = res["emDash"]
        for key in ("empty", "nul", "undef", "junk1", "junk2"):
            self.assertEqual(res[key], em)
        self.assertIn("Jul 15, 2026", res["utc"])
        self.assertIn("12:30 PM", res["utc"])
        self.assertIn("9:30 PM", res["tokyo"])
        self.assertIn("Jul 15, 2026", res["london"])
        self.assertNotEqual(res["london"], res["utc"])
        self.assertNotEqual(res["london"], res["tokyo"])
        self.assertNotEqual(res["utc"], res["tokyo"])
        self.assertTrue(res["localDefault"])
        self.assertNotEqual(res["localDefault"], em)
        # An invalid zone falls back to the ISO string, never a crash.
        self.assertTrue(res["badZone"].startswith("2026-07-15T12:30:00"))
        self.assertTrue(res["badZone"].endswith("Z"))

    def test_no_hardcoded_timezone_in_slice(self):
        # Rule brg_e1ee2d4907: the viewer's own timezone renders the stamp.
        self.assertNotIn("America/Los_Angeles", self.slice_src)
        self.assertNotIn("PST", self.slice_src)
        self.assertNotIn("PDT", self.slice_src)
        self.assertIsNone(re.search(r"\bPT\b", self.slice_src))
        self.assertIn("Intl.DateTimeFormat", self.slice_src)
        self.assertIn('timeZoneName: "short"', self.slice_src)

    def test_format_bead_duration(self):
        harness = r"""
var cases = [0, 42, 59, 60, 300, 312, 3599, 3600, 7200, 8040, 86399, 86400,
             90000, 97200, 172800];
var out = {
  vals: cases.map(function (s) { return formatBeadDuration(s); }),
  bad: [null, undefined, "", NaN, -5, Infinity].map(function (s) {
    return formatBeadDuration(s) === BEAD_SITREP_EM_DASH;
  }),
};
console.log(JSON.stringify(out));
"""
        res = self._run(harness, "wpp47_duration.js")
        self.assertEqual(res["vals"], [
            "0s", "42s", "59s", "1m", "5m", "5m 12s", "59m 59s",
            "1h", "2h", "2h 14m", "23h 59m", "1d", "1d 1h", "1d 3h", "2d",
        ])
        self.assertTrue(all(res["bad"]))

    # -- deep links ----------------------------------------------------------

    def test_parse_bead_hash(self):
        harness = r"""
var good = ["#bead=wp-p47", "#bead=wp%2Dp47", "#bead=bd-0001",
            "#bead=wp_p47"];
var bad = ["#bead=", "", null, undefined, "#tasks", "#bead", "#BEAD=wp-p47",
           "#bead=<script>alert(1)</script>", "#bead=../etc/passwd",
           "#bead=%2e%2e%2fsecret", "#bead=%zz",
           "#bead=wp p47", "#bead=wp-p47 "];
var out = {
  good: good.map(function (h) { return parseBeadHash(h); }),
  bad: bad.map(function (h) { return parseBeadHash(h); }),
  boundary: [parseBeadHash("#bead=" + "a".repeat(128)),
             parseBeadHash("#bead=" + "a".repeat(129))],
};
console.log(JSON.stringify(out));
"""
        res = self._run(harness, "wpp47_hash.js")
        # The id charset is [A-Za-z0-9._-], so underscores are legal ids.
        self.assertEqual(res["good"],
                         ["wp-p47", "wp-p47", "bd-0001", "wp_p47"])
        self.assertTrue(all(b == "" for b in res["bad"]))
        self.assertEqual(res["boundary"][0], "a" * 128)
        self.assertEqual(res["boundary"][1], "")

    # -- buildSitrepCopyText ---------------------------------------------------

    def test_build_sitrep_copy_text(self):
        harness = r"""
var bead = {
  id: "wp-p47", title: "Show page", status: "in_progress", priority: "1",
  assignee: "Wolfe",
  created_at: "2026-12-19T00:00:00Z", updated_at: "2026-12-20T00:00:00Z",
  description: "### 1. MISSION\nDo it.\n",
  dependencies: [{type: "blocks", depends_on_id: "wp-a"},
                 {type: "parent-child", depends_on_id: "wp-epic"}],
  deps: ["wp-b"], blocked_by: ["wp-a"], dependents: ["wp-c"],
  wolfeden: {logstat: {
    total_cost_usd: 1.5,
    tokens: {total: 12345},
    cache_hit_pct: 62.5,
    local_vs_cloud_pct: {local_pct: 30.0, cloud_pct: 70.0},
    cycle_time_sec: 3725,
  }},
};
var byId = {
  "wp-a": {display_name: "Blocker A · a"},
  "wp-b": {title: "Blocker B"},
  "wp-c": {display_name: "Child C · c"},
  "wp-epic": {title: "Epic Parent"},
};
var text = buildSitrepCopyText(bead, byId);
var lines = text.split("\n");
var logstatLine = lines.filter(function (l) { return l.indexOf("LOGSTAT:") === 0; });
console.log(JSON.stringify({
  first: lines[0],
  logstat: logstatLine,
  hasTitle: text.indexOf("Show page") !== -1,
  hasStatus: text.indexOf("in_progress") !== -1,
  hasDesc: text.indexOf("### 1. MISSION") !== -1 && text.indexOf("Do it.") !== -1,
  hasBlocked: text.indexOf("Blocker A · a") !== -1 && text.indexOf("Blocker B") !== -1,
  noEpic: text.indexOf("Epic Parent") === -1,
  hasUnblocks: text.indexOf("Child C · c") !== -1,
}));
"""
        res = self._run(harness, "wpp47_copy_text.js")
        md = _beads_store.MIDDLE_DOT
        self.assertEqual(res["first"], "PACK-SITREP " + md + " wp-p47")
        self.assertEqual(res["logstat"], [
            "LOGSTAT: spend $1.50 " + md + " 12345 tokens " + md
            + " 62.5% cache " + md + " 30% local / 70% cloud " + md
            + " cycle 1h 2m"])
        for key in ("hasTitle", "hasStatus", "hasDesc", "hasBlocked",
                    "hasUnblocks", "noEpic"):
            self.assertTrue(res[key], key)

    def test_build_sitrep_copy_text_flat_logstat_and_minimal_bead(self):
        harness = r"""
var bead = {
  id: "wp-m1",
  wolfeden: {logstat: {
    total_cost: 2.0, total_tokens: 999,
    local_pct: 10, cloud_pct: 90, cycle_seconds: 60,
  }},
};
var byId = {"wp-x": {display_name: "Xray · x", deps: ["wp-m1"]}};
var text = buildSitrepCopyText(bead, byId);
var lines = text.split("\n");
var logstatLine = lines.filter(function (l) { return l.indexOf("LOGSTAT:") === 0; });
var bead2 = {id: "wp-solo", title: "Solo", status: "open",
             created_at: "2026-12-19T00:00:00Z", updated_at: "2026-12-20T00:00:00Z"};
var text2 = buildSitrepCopyText(bead2, {});
console.log(JSON.stringify({
  first: lines[0],
  logstat: logstatLine,
  untitled: text.indexOf("(untitled)") !== -1,
  unassigned: text.indexOf("Unassigned") !== -1,
  hasFallbackUnblock: text.indexOf("Xray · x") !== -1,
  soloFirst: text2.split("\n")[0],
  soloEmDashCount: (text2.match(/—/g) || []).length,
}));
"""
        res = self._run(harness, "wpp47_copy_text_flat.js")
        md = _beads_store.MIDDLE_DOT
        self.assertEqual(res["first"], "PACK-SITREP " + md + " wp-m1")
        self.assertEqual(res["logstat"], [
            "LOGSTAT: spend $2.00 " + md + " 999 tokens " + md
            + " 10% local / 90% cloud " + md + " cycle 1m"])
        self.assertTrue(res["untitled"])
        self.assertTrue(res["unassigned"])
        self.assertTrue(res["hasFallbackUnblock"])
        self.assertEqual(res["soloFirst"], "PACK-SITREP " + md + " wp-solo")
        # No dependencies anywhere: both fallback lines render the em dash.
        self.assertEqual(res["soloEmDashCount"], 2)


# ---------------------------------------------------------------------------
# 5. Static gates: hygiene, CSS, routing, XSS escaping, SKILL.md
# ---------------------------------------------------------------------------


class TestBeadShowUiCssRoutingXssAndSkill(unittest.TestCase):
    """Static gates over the shipped files (no server, no browser)."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def test_shipped_files_are_lf_no_bom(self):
        paths = [
            INDEX_HTML,
            WOLFEDEN_DIR / "beads_store.py",
            WOLFEDEN_DIR / "server.py",
            SKILL_MD,
            pathlib.Path(__file__).resolve(),
        ]
        for path in paths:
            data = path.read_bytes()
            self.assertNotIn(b"\r", data, "%s has CR bytes" % path.name)
            self.assertFalse(
                data.startswith(b"\xef\xbb\xbf"),
                "%s starts with a BOM" % path.name,
            )

    def test_inline_scripts_pass_node_syntax_check(self):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node is not installed; syntax gate skipped")
        blocks = []
        for m in re.finditer(
                r"<script\b([^>]*)>(.*?)</script>", self.html,
                re.DOTALL | re.IGNORECASE):
            attrs, body = m.group(1), m.group(2)
            if re.search(r"\bsrc\s*=", attrs, re.IGNORECASE):
                continue
            type_m = re.search(r"\btype\s*=\s*[\"']([^\"']+)[\"']", attrs,
                               re.IGNORECASE)
            script_type = (type_m.group(1) if type_m else "").lower()
            if script_type and script_type not in ("module", "text/javascript",
                                                   "application/javascript"):
                # importmap / JSON-LD / data blocks are not JS.
                continue
            if body.strip():
                blocks.append((script_type, body))
        self.assertTrue(blocks, "no inline script blocks found")
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        for i, (script_type, body) in enumerate(blocks):
            ext = ".mjs" if script_type == "module" else ".js"
            path = TMP_DIR / ("wpp47_syntax_%d%s" % (i, ext))
            path.write_text(body, encoding="utf-8", newline="\n")
            try:
                proc = subprocess.run(
                    [node, "--check", str(path)],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=90,
                )
            finally:
                path.unlink(missing_ok=True)
            self.assertEqual(
                proc.returncode, 0,
                "script block %d failed node --check:\n%s" % (i, proc.stderr))

    def test_css_slice_markers_and_order(self):
        html = self.html
        css = _extract_between(html, CSS_START, CSS_END)
        # Markers are unique (asserted inside _extract_between) and the
        # neighbouring redesign blocks are intact.
        self.assertEqual(html.count(WP7OH_CSS), 1)
        self.assertEqual(html.count(WP7OH_CSS_END), 1)
        self.assertEqual(html.count(FLEET_CSS), 1)
        # The wp-p47 dossier block sits after the wp-7oh redesign block.
        self.assertLess(html.index(WP7OH_CSS_END), html.index(CSS_START))
        self.assertLess(html.index(CSS_START), html.index(CSS_END))
        # The fleet-capacity block follows the dossier block in the sheet.
        self.assertGreater(html.index(FLEET_CSS), html.index(CSS_END))
        # The block styles the dossier, not unrelated chrome.
        self.assertRegex(css, r"#beadShow|\.bead-show|bead-sitrep")
        self.assertGreater(len(css), 400)

    def test_dom_ids_and_controls_present(self):
        html = self.html
        self.assertIn('id="beadShowView"', html)
        self.assertIn("data-sitrep-line", html)
        self.assertIn("newBeadDesc", html)

    def test_view_routing_and_hash_deep_links(self):
        html = self.html
        self.assertIn('switchView("bead-show")', html)
        self.assertIn('const isBeadShow = view === "bead-show";', html)
        self.assertIn('el.beadShowView.classList.toggle("open", isBeadShow)', html)
        # Hash deep links: #bead=<id> opens the show page.
        self.assertIn('h.indexOf("#bead=") === 0', html)
        self.assertIn(
            'window.addEventListener("hashchange", '
            'function () { syncBeadShowFromHash(); });', html)
        sync = _extract_function(html, "syncBeadShowFromHash")
        self.assertIn("parseBeadHash(h)", sync)
        self.assertIn("openBeadShowPage(beadId, { skipHash: true })", sync)
        open_fn = _extract_function(html, "openBeadShowPage")
        self.assertIn('"/api/beads/" + encodeURIComponent(bid) + qs', open_fn)
        self.assertIn('"#bead=" + encodeURIComponent(bid)', open_fn)
        close_fn = _extract_function(html, "closeBeadShowPage")
        self.assertIn("replaceState", close_fn)
        # Escape closes the dossier when no other overlay is open.
        self.assertIn('ev.key !== "Escape"', html)
        self.assertIn(
            'if (!hadOpenUi && state.view === "bead-show") closeBeadShowPage();',
            html)
        # Board cards open the show page for their bead.
        self.assertIn(
            "openBeadShowPage(showBeadId, { projectId: projectIdForBead(bead) })",
            html)

    def test_drag_grace_click_guard(self):
        wire = _extract_function(self.html, "wireBeadElementEvents")
        self.assertIn("cockpit.dragBeadId", wire)
        self.assertIn(
            "cockpit.dragEndedAt && Date.now() - cockpit.dragEndedAt < 180", wire)
        self.assertIn(
            "tgt.closest('button, a, select, input, textarea, label", wire)
        self.assertIn('cockpit.dragEndedAt = Date.now();', self.html)

    def test_checkbox_patch_and_rollback(self):
        ctrl = _extract_function(self.html, "wireBeadShowPageControls")
        self.assertIn("data-sitrep-line", ctrl)
        self.assertIn("toggleSitrepCheckbox(desc, lineIndex, nextChecked)", ctrl)
        # A no-op toggle snaps the box back without a PATCH.
        self.assertIn(
            "if (nextDesc === desc) { box.checked = !nextChecked; return; }", ctrl)
        self.assertIn('method: "PATCH"', ctrl)
        self.assertIn("description: nextDesc", ctrl)
        # Rollback path: restore the previous description and the box state.
        self.assertIn("bead.description = prevDesc", ctrl)
        self.assertGreaterEqual(ctrl.count("box.checked = !nextChecked;"), 2)
        # The new-bead composer seeds the SITREP template.
        self.assertIn(
            'newBeadDesc.value = insertSitrepTemplateText('
            'String(newBeadDesc.value || ""));', self.html)

    def test_esc_helper_and_render_escaping(self):
        esc = _extract_function(self.html, "esc")
        for entity in ("&amp;", "&lt;", "&gt;", "&quot;", "&#39;"):
            self.assertIn(entity, esc)
        render = _extract_function(self.html, "renderBeadShowPage")
        self.assertIn("esc(title)", render)
        # Only http(s) PR links become anchors, and they open safely.
        self.assertIn("/^https?:\\/\\//i.test(prUrl)", render)
        self.assertIn('rel="noopener noreferrer"', render)
        self.assertIn('target="_blank"', render)
        # The checklist rows escape their line index and their text.
        block = _extract_function(self.html, "beadShowSectionBlock")
        self.assertIn("esc(String(c.lineIndex))", block)
        self.assertIn('data-sitrep-line="', block)
        self.assertIn("esc(c.text)", block)

    def test_beads_tasks_skill_documents_dossier(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        for needle in (
            "### 1. MISSION",
            "### 2. ACCEPTANCE",
            "### 3. FLEET & SCOPE",
            "### 4. RISKS & BLOCKERS",
            "Insert SITREP Template",
            "dependents[]",
            "wolfeden.logstat",
            "#beadShowView",
            "PATCH /api/beads/",
        ):
            self.assertIn(needle, text)
        # No machine-local paths leak into the shared skill doc.
        self.assertNotIn("C:/code/wolfepack", text)
        self.assertNotIn("C:\\code\\wolfepack", text)


if __name__ == "__main__":
    unittest.main()