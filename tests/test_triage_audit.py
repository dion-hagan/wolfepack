"""Hermetic tests for scripts/triage-audit.py and skills/triage/SKILL.md.

Every input is a temp file, an in-memory fixture, or a mocked loader: no live
`bd`, no live WolfeDen on :4100, no network. The skill-file checks prove the
canonical source validates under scripts/sync-skills.py (UTF-8 no BOM, LF,
frontmatter, roles, `<wolfepack-path>` placeholders).
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import types
import unittest
import urllib.error
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "triage-audit.py"
SYNC_SKILLS_PATH = REPO_ROOT / "scripts" / "sync-skills.py"
SKILL_DIR = REPO_ROOT / "skills" / "triage"
SKILL_MD = SKILL_DIR / "SKILL.md"


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


triage = _load_module("triage_audit_mod", SCRIPT_PATH)


# --- fixtures ----------------------------------------------------------------------


def _bead(bid, title=None, status="open", priority=2, **extra):
    row = {"id": bid, "title": title if title is not None else f"Bead {bid}"}
    if status is not None:
        row["status"] = status
    if priority is not None:
        row["priority"] = priority
    row.update(extra)
    return row


def _session(sid, title=None, status="running", **extra):
    label = title if title is not None else f"session {sid}"
    row = {"id": sid, "status": status, "label": label, "display_title": label}
    row.update(extra)
    return row


def _write_json(directory, name, payload):
    path = pathlib.Path(directory) / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _run_cli(argv):
    """Run ``triage.main(argv)`` capturing stdout/stderr; return (rc, out, err)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = triage.main(argv)
    return rc, out.getvalue(), err.getvalue()


class _FakeResponse:
    """Minimal context-manager HTTP response returning JSON bytes."""

    def __init__(self, payload):
        self._data = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _BrokenResponse:
    """Minimal context-manager HTTP response returning unparseable text."""

    def __init__(self, text):
        self._data = text.encode("utf-8")

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# --- (a) priority inflation ---------------------------------------------------------


class TestPriorityInflation(unittest.TestCase):
    def test_flagged_when_majority_high(self):
        beads = [_bead(f"wp-{i}", priority=0 if i < 2 else 1 if i < 4 else 2)
                 for i in range(10)]
        result = triage.detect_priority_inflation(beads)
        self.assertTrue(result["flagged"])
        self.assertEqual(result["active_count"], 10)
        self.assertEqual(result["p0_count"], 2)
        self.assertEqual(result["p1_count"], 2)
        self.assertEqual(result["p0_p1_count"], 4)
        self.assertAlmostEqual(result["ratio"], 0.4, places=3)
        self.assertEqual([b["id"] for b in result["beads"]][:2], ["wp-0", "wp-1"])

    def test_not_flagged_below_threshold(self):
        # 3/10 = 0.3 is below the 1/3 threshold (avoids the exact-float edge).
        beads = [_bead(f"wp-{i}", priority=0 if i == 0 else 1 if i < 3 else 2)
                 for i in range(10)]
        result = triage.detect_priority_inflation(beads)
        self.assertFalse(result["flagged"])

    def test_closed_beads_excluded_from_active_count(self):
        beads = [_bead(f"wp-c{i}", status="closed", priority=0) for i in range(6)]
        beads += [_bead(f"wp-o{i}", priority=2) for i in range(7)]
        result = triage.detect_priority_inflation(beads)
        self.assertEqual(result["active_count"], 7)
        self.assertFalse(result["flagged"])

    def test_string_priorities_parsed(self):
        beads = [
            _bead("wp-1", priority="P0"),
            _bead("wp-2", priority="p1"),
            _bead("wp-3", priority=2),
            _bead("wp-4", priority=3),
        ]
        result = triage.detect_priority_inflation(beads)
        self.assertEqual(result["p0_count"], 1)
        self.assertEqual(result["p1_count"], 1)
        # 2/4 = 0.5 > 1/3 -> flagged
        self.assertTrue(result["flagged"])

    def test_out_of_range_priority_ignored(self):
        beads = [_bead("wp-1", priority=9), _bead("wp-2", priority="P7")]
        result = triage.detect_priority_inflation(beads)
        self.assertEqual(result["p0_p1_count"], 0)

    def test_empty_backlog_not_flagged(self):
        result = triage.detect_priority_inflation([])
        self.assertFalse(result["flagged"])
        self.assertEqual(result["ratio"], 0.0)

    def test_epics_excluded_from_active_and_high_counts(self):
        # An epic shell at P0 must not skew task inflation: with it counted the
        # ratio would be 3/7 = 0.43 (flagged); without it, 2/6 = 1/3 (not above).
        beads = [
            _bead("wp-epic", priority=0, issue_type="epic"),
            _bead("wp-1", priority=0), _bead("wp-2", priority=0),
            _bead("wp-3", priority=2), _bead("wp-4", priority=3),
            _bead("wp-5", priority=4), _bead("wp-6", priority=4),
        ]
        result = triage.detect_priority_inflation(beads)
        self.assertEqual(result["active_count"], 6)
        self.assertEqual(result["p0_count"], 2)
        self.assertEqual(result["p0_p1_count"], 2)
        self.assertFalse(result["flagged"])


# --- (b) zombie in_progress ----------------------------------------------------------


class TestZombieInProgress(unittest.TestCase):
    def test_unassigned_in_progress_is_zombie(self):
        beads = [_bead("wp-1", status="in_progress")]  # no assignee
        findings = triage.detect_zombie_in_progress(beads, [], True)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["id"], "wp-1")
        self.assertIn("no assignee", findings[0]["reason"])

    def test_unassigned_zombie_when_sessions_offline(self):
        beads = [_bead("wp-1", status="in_progress")]
        findings = triage.detect_zombie_in_progress(beads, [], False)
        self.assertEqual(len(findings), 1)

    def test_assignee_without_live_session_is_zombie(self):
        beads = [_bead("wp-1", status="in_progress", assignee="ghost-pup")]
        sessions = [_session("s-1", title="other worker")]
        findings = triage.detect_zombie_in_progress(beads, sessions, True)
        self.assertEqual(len(findings), 1)
        self.assertIn("ghost-pup", findings[0]["reason"])

    def test_live_session_matching_assignee_exempts(self):
        beads = [_bead("wp-1", status="in_progress", assignee="worker-pup-1")]
        sessions = [_session("s-1", title="worker-pup-1")]
        self.assertEqual(triage.detect_zombie_in_progress(beads, sessions, True), [])

    def test_live_session_matching_bead_id_exempts(self):
        beads = [_bead("wp-1", status="in_progress", assignee="someone")]
        sessions = [_session("s-9", title="working wp-1 now", label="wp-1")]
        self.assertEqual(triage.detect_zombie_in_progress(beads, sessions, True), [])

    def test_stopped_session_does_not_exempt(self):
        beads = [_bead("wp-1", status="in_progress", assignee="ghost-pup")]
        sessions = [_session("s-1", title="ghost-pup", status="stopped")]
        findings = triage.detect_zombie_in_progress(beads, sessions, True)
        self.assertEqual(len(findings), 1)

    def test_live_wolfeden_thread_exempts(self):
        beads = [_bead("wp-1", status="in_progress", assignee="ghost-pup",
                      wolfeden={"threads": [{"status": "running"}]})]
        self.assertEqual(triage.detect_zombie_in_progress(beads, [], True), [])

    def test_archived_thread_does_not_exempt(self):
        beads = [_bead("wp-1", status="in_progress", assignee="ghost-pup",
                      wolfeden={"threads": [{"status": "archived"}]})]
        sessions = [_session("s-1", title="unrelated")]
        self.assertEqual(len(triage.detect_zombie_in_progress(beads, sessions, True)), 1)

    def test_offline_sessions_skip_assignee_rule(self):
        # No session data: an assigned in_progress bead cannot be judged, only
        # the unassigned claim is flagged.
        beads = [
            _bead("wp-1", status="in_progress", assignee="ghost-pup"),
            _bead("wp-2", status="in_progress"),
        ]
        findings = triage.detect_zombie_in_progress(beads, [], False)
        self.assertEqual([f["id"] for f in findings], ["wp-2"])

    def test_open_beads_not_zombies(self):
        beads = [_bead("wp-1", status="open", assignee="ghost-pup"),
                 _bead("wp-2", status="blocked", assignee="ghost-pup")]
        self.assertEqual(triage.detect_zombie_in_progress(beads, [], True), [])

    def test_bead_id_match_is_boundary_aware(self):
        # "wp-1" must not exempt via a session working "wp-12".
        beads = [_bead("wp-1", status="in_progress", assignee="someone")]
        sessions = [_session("s-2", title="working wp-12 now")]
        findings = triage.detect_zombie_in_progress(beads, sessions, True)
        self.assertEqual([f["id"] for f in findings], ["wp-1"])

    def test_assignee_match_is_boundary_aware(self):
        beads = [_bead("wp-1", status="in_progress", assignee="worker-pup-1")]
        sessions = [_session("s-3", title="worker-pup-12")]
        self.assertEqual(len(triage.detect_zombie_in_progress(beads, sessions, True)), 1)

    def test_exact_ids_still_match_at_boundaries(self):
        beads = [_bead("wp-1", status="in_progress", assignee="worker-pup-1")]
        sessions = [_session("s-4", title="idle (worker-pup-1)")]
        self.assertEqual(triage.detect_zombie_in_progress(beads, sessions, True), [])


# --- (c) broken DAG order --------------------------------------------------------------


class TestBrokenDagOrder(unittest.TestCase):
    def test_in_progress_ahead_of_open_blocker(self):
        beads = [
            _bead("wp-b", status="open", priority=1),
            _bead("wp-a", status="in_progress",
                  dependencies=[{"depends_on_id": "wp-b", "type": "blocks"}]),
        ]
        findings = triage.detect_broken_dag_order(beads)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["bead"], "wp-a")
        self.assertEqual(findings[0]["blocker"], "wp-b")
        self.assertEqual(findings[0]["blocker_status"], "open")

    def test_in_progress_ahead_of_in_progress_blocker(self):
        beads = [
            _bead("wp-b", status="in_progress", priority=1),
            _bead("wp-a", status="in_progress",
                  dependencies=[{"depends_on_id": "wp-b"}]),
        ]
        findings = triage.detect_broken_dag_order(beads)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["blocker_status"], "in_progress")

    def test_closed_blocker_is_fine(self):
        beads = [
            _bead("wp-b", status="closed"),
            _bead("wp-a", status="in_progress",
                  dependencies=[{"depends_on_id": "wp-b"}]),
        ]
        self.assertEqual(triage.detect_broken_dag_order(beads), [])

    def test_open_dependent_not_flagged(self):
        beads = [
            _bead("wp-b", status="open"),
            _bead("wp-a", status="open",
                  dependencies=[{"depends_on_id": "wp-b"}]),
        ]
        self.assertEqual(triage.detect_broken_dag_order(beads), [])

    def test_parent_child_grouping_edge_excluded(self):
        beads = [
            _bead("wp-epic", status="open", issue_type="epic"),
            _bead("wp-a", status="in_progress",
                  dependencies=[{"depends_on_id": "wp-epic", "type": "parent-child"}]),
        ]
        self.assertEqual(triage.detect_broken_dag_order(beads), [])

    def test_dependency_key_variants(self):
        beads = [
            _bead("wp-b", status="open"),
            _bead("wp-a1", status="in_progress",
                  dependencies=[{"id": "wp-b", "dependency_type": "blocks"}]),
            _bead("wp-a2", status="in_progress",
                  dependencies=[{"target": "wp-b"}]),
            _bead("wp-a3", status="in_progress", depends_on=["wp-b"]),
        ]
        findings = triage.detect_broken_dag_order(beads)
        self.assertEqual({f["bead"] for f in findings}, {"wp-a1", "wp-a2", "wp-a3"})

    def test_unknown_blocker_skipped(self):
        beads = [_bead("wp-a", status="in_progress",
                       dependencies=[{"depends_on_id": "wp-missing"}])]
        self.assertEqual(triage.detect_broken_dag_order(beads), [])

    def test_self_edge_skipped(self):
        beads = [_bead("wp-a", status="in_progress",
                       dependencies=[{"depends_on_id": "wp-a"}])]
        self.assertEqual(triage.detect_broken_dag_order(beads), [])


# --- (d) assignee typos -------------------------------------------------------------------


class TestAssigneeTypos(unittest.TestCase):
    def test_cli_flag_assignee_flagged(self):
        beads = [
            _bead("wp-1", assignee="--notes"),
            _bead("wp-2", assignee="--json"),
        ]
        findings = triage.detect_assignee_typos(beads)
        self.assertEqual([f["id"] for f in findings], ["wp-1", "wp-2"])

    def test_normal_assignee_clean(self):
        beads = [_bead("wp-1", assignee="worker-pup-1")]
        self.assertEqual(triage.detect_assignee_typos(beads), [])

    def test_whitespace_stripped_before_check(self):
        beads = [_bead("wp-1", assignee="  --notes  ")]
        self.assertEqual(len(triage.detect_assignee_typos(beads)), 1)

    def test_closed_bead_still_scanned(self):
        beads = [_bead("wp-1", status="closed", assignee="--assignee")]
        self.assertEqual(len(triage.detect_assignee_typos(beads)), 1)

    def test_missing_assignee_clean(self):
        beads = [_bead("wp-1")]
        self.assertEqual(triage.detect_assignee_typos(beads), [])


# --- (e) duplicate titles ------------------------------------------------------------------


class TestDuplicateTitles(unittest.TestCase):
    def test_exact_normalized_group(self):
        beads = [
            _bead("wp-b", title="Fix the login bug!"),
            _bead("wp-a", title="fix the login bug"),
        ]
        result = triage.detect_duplicate_titles(beads)
        self.assertEqual(len(result["groups"]), 1)
        group = result["groups"][0]
        self.assertEqual(group["normalized"], "fix the login bug")
        # beads sorted by id, keeper first
        self.assertEqual([b["id"] for b in group["beads"]], ["wp-a", "wp-b"])

    def test_near_pair_jaccard_threshold(self):
        beads = [
            _bead("wp-a", title="fix reply optimistic lock inversion"),
            _bead("wp-b", title="fix reply optimistic lock"),
        ]
        result = triage.detect_duplicate_titles(beads)
        self.assertEqual(result["groups"], [])
        self.assertEqual(len(result["near_pairs"]), 1)
        self.assertAlmostEqual(result["near_pairs"][0]["jaccard"], 0.8, places=2)

    def test_distinct_titles_clean(self):
        beads = [
            _bead("wp-a", title="fix login bug"),
            _bead("wp-b", title="add triage audit script"),
        ]
        result = triage.detect_duplicate_titles(beads)
        self.assertEqual(result["groups"], [])
        self.assertEqual(result["near_pairs"], [])

    def test_closed_beads_excluded(self):
        beads = [
            _bead("wp-a", title="ship the report card", status="closed"),
            _bead("wp-b", title="ship the report card", status="closed"),
        ]
        result = triage.detect_duplicate_titles(beads)
        self.assertEqual(result["groups"], [])
        self.assertEqual(result["near_pairs"], [])

    def test_grouped_beads_not_double_reported_as_near_pair(self):
        beads = [
            _bead("wp-a", title="fix reply optimistic lock inversion"),
            _bead("wp-b", title="fix reply optimistic lock inversion"),
            _bead("wp-c", title="fix reply optimistic lock"),
        ]
        result = triage.detect_duplicate_titles(beads)
        self.assertEqual(len(result["groups"]), 1)
        self.assertEqual(result["near_pairs"], [])

    def test_three_member_group_sorted(self):
        beads = [
            _bead("wp-c", title="Triage: audit the backlog"),
            _bead("wp-a", title="triage audit the backlog"),
            _bead("wp-b", title="TRIAGE AUDIT THE BACKLOG"),
        ]
        result = triage.detect_duplicate_titles(beads)
        self.assertEqual(len(result["groups"]), 1)
        self.assertEqual([b["id"] for b in result["groups"][0]["beads"]],
                         ["wp-a", "wp-b", "wp-c"])


# --- (f) initiative orphans ----------------------------------------------------------------


class TestInitiativeOrphans(unittest.TestCase):
    def test_open_non_epic_without_parent_flagged(self):
        beads = [_bead("wp-1", status="open")]
        findings = triage.detect_initiative_orphans(beads)
        self.assertEqual([f["id"] for f in findings], ["wp-1"])

    def test_epic_excluded(self):
        beads = [_bead("wp-epic", status="open", issue_type="epic")]
        self.assertEqual(triage.detect_initiative_orphans(beads), [])

    def test_parent_field_counts(self):
        beads = [_bead("wp-1", status="open", parent="wp-epic")]
        self.assertEqual(triage.detect_initiative_orphans(beads), [])

    def test_parent_id_field_counts(self):
        beads = [_bead("wp-1", status="in_progress", parent_id="wp-epic")]
        self.assertEqual(triage.detect_initiative_orphans(beads), [])

    def test_parent_child_dependency_counts(self):
        beads = [_bead("wp-1", status="open",
                       dependencies=[{"depends_on_id": "wp-epic",
                                      "type": "parent-child"}])]
        self.assertEqual(triage.detect_initiative_orphans(beads), [])

    def test_closed_and_blocked_excluded(self):
        beads = [
            _bead("wp-1", status="closed"),
            _bead("wp-2", status="blocked"),
        ]
        self.assertEqual(triage.detect_initiative_orphans(beads), [])

    def test_in_progress_orphan_flagged(self):
        beads = [_bead("wp-1", status="in_progress")]
        self.assertEqual(len(triage.detect_initiative_orphans(beads)), 1)


# --- loaders ---------------------------------------------------------------------------------


class TestLoadBeads(unittest.TestCase):
    def test_file_bare_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(tmp, "beads.json", [_bead("wp-1"), _bead("wp-2")])
            rows, source, warnings = triage.load_beads(beads_file=path)
        self.assertEqual([r["id"] for r in rows], ["wp-1", "wp-2"])
        self.assertEqual(source, f"file:{path}")
        self.assertEqual(warnings, [])

    def test_file_object_form(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(tmp, "beads.json", {"beads": [_bead("wp-1")]})
            rows, _, _ = triage.load_beads(beads_file=path)
        self.assertEqual([r["id"] for r in rows], ["wp-1"])

    def test_missing_file_raises_value_error(self):
        with self.assertRaises(ValueError):
            triage.load_beads(beads_file="Z:/no/such/beads-file.json")

    def test_malformed_file_raises_value_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "beads.json"
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(ValueError):
                triage.load_beads(beads_file=str(path))

    def test_bd_unavailable_degrades_gracefully(self):
        def boom(cmd, **kwargs):
            raise FileNotFoundError("bd not found")

        rows, source, warnings = triage.load_beads(runner=boom)
        self.assertEqual(rows, [])
        self.assertEqual(source, "bd:list")
        self.assertEqual(len(warnings), 1)
        self.assertIn("bd unavailable", warnings[0])

    def test_bd_nonzero_exit_degrades(self):
        proc = types.SimpleNamespace(returncode=1, stdout="")
        rows, _, warnings = triage.load_beads(runner=lambda cmd, **kw: proc)
        self.assertEqual(rows, [])
        self.assertEqual(len(warnings), 1)

    def test_bd_unparseable_stdout_degrades(self):
        proc = types.SimpleNamespace(returncode=0, stdout="not json at all")
        rows, _, warnings = triage.load_beads(runner=lambda cmd, **kw: proc)
        self.assertEqual(rows, [])
        self.assertIn("unparseable", warnings[0])

    def test_bd_success_parses_rows(self):
        proc = types.SimpleNamespace(returncode=0,
                                     stdout=json.dumps({"beads": [_bead("wp-9")]}))
        rows, source, warnings = triage.load_beads(runner=lambda cmd, **kw: proc)
        self.assertEqual([r["id"] for r in rows], ["wp-9"])
        self.assertEqual(source, "bd:list")
        self.assertEqual(warnings, [])


class TestLoadSessions(unittest.TestCase):
    def test_file_bare_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(tmp, "sessions.json", [_session("s-1")])
            rows, ok, source, warnings = triage.load_sessions(sessions_file=path)
        self.assertEqual([r["id"] for r in rows], ["s-1"])
        self.assertTrue(ok)
        self.assertEqual(source, f"file:{path}")
        self.assertEqual(warnings, [])

    def test_file_object_form(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(tmp, "sessions.json", {"sessions": [_session("s-1")]})
            rows, ok, _, _ = triage.load_sessions(sessions_file=path)
        self.assertEqual([r["id"] for r in rows], ["s-1"])
        self.assertTrue(ok)

    def test_missing_file_raises_value_error(self):
        with self.assertRaises(ValueError):
            triage.load_sessions(sessions_file="Z:/no/such/sessions-file.json")

    def test_url_offline_falls_back(self):
        err = urllib.error.URLError("connection refused")
        with mock.patch("urllib.request.urlopen", side_effect=err):
            rows, ok, source, warnings = triage.load_sessions(
                sessions_url="http://127.0.0.1:1/api/sessions")
        self.assertEqual(rows, [])
        self.assertFalse(ok)
        self.assertIn("url:", source)
        self.assertEqual(len(warnings), 1)
        self.assertIn("sessions unavailable", warnings[0])

    def test_url_success(self):
        payload = {"sessions": [_session("s-1")], "workload_guard": {}}
        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse(payload)):
            rows, ok, _, warnings = triage.load_sessions(
                sessions_url="http://127.0.0.1:4100/api/sessions")
        self.assertEqual([r["id"] for r in rows], ["s-1"])
        self.assertTrue(ok)
        self.assertEqual(warnings, [])

    def test_url_bad_json_falls_back(self):
        with mock.patch("urllib.request.urlopen", return_value=_BrokenResponse("html not json")):
            rows, ok, _, warnings = triage.load_sessions(sessions_url="http://x/api/sessions")
        self.assertFalse(ok)
        self.assertEqual(rows, [])
        self.assertEqual(len(warnings), 1)


class TestBdCommandResolution(unittest.TestCase):
    """SF-1/SF-2: the ``bd`` argv (`list --all --json`) and WOLFEPACK_BD_BIN."""

    def _capture_cmd(self, env):
        captured = {}

        def runner(cmd, **kwargs):
            captured["cmd"] = cmd
            return types.SimpleNamespace(returncode=0, stdout="[]")

        # Targeted env swap (never clear the whole environment: on Windows a
        # cleared env makes child-process startup fall back to cwd-relative
        # cache paths and litter the repo).
        with mock.patch.dict(os.environ):
            os.environ.pop("WOLFEPACK_BD_BIN", None)
            os.environ.update(env)
            triage.load_beads(runner=runner)
        return captured["cmd"]

    def test_default_argv_uses_all_flag(self):
        self.assertEqual(self._capture_cmd({}), ["bd", "list", "--all", "--json"])

    def test_env_var_binary_replaces_path_bd(self):
        cmd = self._capture_cmd({"WOLFEPACK_BD_BIN": "C:/tools/bd.exe"})
        self.assertEqual(cmd, ["C:/tools/bd.exe", "list", "--all", "--json"])

    def test_env_var_python_script_prepends_interpreter(self):
        cmd = self._capture_cmd({"WOLFEPACK_BD_BIN": "tools/my_bd.py --verbose"})
        self.assertEqual(cmd, [sys.executable, "tools/my_bd.py", "--verbose",
                               "list", "--all", "--json"])

    def test_env_var_blank_falls_back_to_path(self):
        self.assertEqual(self._capture_cmd({"WOLFEPACK_BD_BIN": "   "}),
                         ["bd", "list", "--all", "--json"])


class TestSessionAuthHeader(unittest.TestCase):
    """Polish: the WolfeDen token only rides loopback URLs, and never leaks."""

    TOKEN = "unit-test-token-never-log"

    def _capture(self, url, token=TOKEN):
        recorded = {}

        def fake_urlopen(request, **kwargs):
            recorded["request"] = request
            raise urllib.error.URLError("down")

        with mock.patch.dict(os.environ):
            os.environ.pop("WOLFEDEN_THREAD_TOKEN", None)
            if token is not None:
                os.environ["WOLFEDEN_THREAD_TOKEN"] = token
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                rows, ok, source, warnings = triage.load_sessions(sessions_url=url)
        return recorded, rows, ok, warnings

    def test_loopback_host_gets_bearer(self):
        recorded, rows, ok, _ = self._capture("http://127.0.0.1:4100/api/sessions")
        self.assertFalse(ok)
        self.assertEqual(recorded["request"].get_header("Authorization"),
                         f"Bearer {self.TOKEN}")

    def test_localhost_and_ipv6_loopback_get_bearer(self):
        for url in ("http://localhost:4100/api/sessions",
                    "http://[::1]:4100/api/sessions"):
            recorded, _, _, _ = self._capture(url)
            self.assertEqual(recorded["request"].get_header("Authorization"),
                             f"Bearer {self.TOKEN}", url)

    def test_non_loopback_host_gets_no_bearer(self):
        recorded, _, _, _ = self._capture("https://den.example.com/api/sessions")
        self.assertIsNone(recorded["request"].get_header("Authorization"))

    def test_no_token_env_no_header_even_on_loopback(self):
        recorded, _, _, _ = self._capture("http://127.0.0.1:4100/api/sessions", token=None)
        self.assertIsNone(recorded["request"].get_header("Authorization"))

    def test_token_never_leaks_in_cli_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            beads_path = _write_json(tmp, "beads.json", [_bead("wp-1")])

            def fake_urlopen(request, **kwargs):
                raise urllib.error.URLError("down")

            with mock.patch.dict(os.environ):
                os.environ["WOLFEDEN_THREAD_TOKEN"] = self.TOKEN
                with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                    rc, out, err = _run_cli(["--json", "--beads-file", beads_path,
                                             "--sessions-url",
                                             "https://den.example.com/api/sessions"])
        self.assertEqual(rc, 0)
        self.assertNotIn(self.TOKEN, out)
        self.assertNotIn(self.TOKEN, err)


# --- suggested moves ------------------------------------------------------------------------


class TestSuggestMoves(unittest.TestCase):
    def _moves_for(self, beads, sessions=(), sessions_ok=True):
        findings = {
            "priority_inflation": triage.detect_priority_inflation(beads),
            "zombie_in_progress": triage.detect_zombie_in_progress(beads, list(sessions), sessions_ok),
            "broken_dag_order": triage.detect_broken_dag_order(beads),
            "assignee_typos": triage.detect_assignee_typos(beads),
            "duplicate_titles": triage.detect_duplicate_titles(beads),
            "initiative_orphans": triage.detect_initiative_orphans(beads),
        }
        return triage.suggest_moves(beads, findings)

    def test_buckets_valid(self):
        beads = [_bead("wp-1", status="open"), _bead("wp-2", status="in_progress")]
        moves = self._moves_for(beads)
        valid = {triage.BUCKET_PROMOTE, triage.BUCKET_DEMOTE, triage.BUCKET_HYGIENE}
        self.assertTrue(moves)
        self.assertTrue({m["bucket"] for m in moves} <= valid)

    def test_open_unblocked_promotes(self):
        beads = [_bead("wp-1", status="open", priority=1)]
        moves = self._moves_for(beads)
        promote = [m for m in moves if m["bucket"] == triage.BUCKET_PROMOTE]
        self.assertEqual([m["bead_id"] for m in promote], ["wp-1"])

    def test_open_blocked_by_dependency_does_not_promote(self):
        beads = [
            _bead("wp-b", status="open"),
            _bead("wp-a", status="open", dependencies=[{"depends_on_id": "wp-b"}]),
        ]
        moves = self._moves_for(beads)
        promote_ids = {m["bead_id"] for m in moves if m["bucket"] == triage.BUCKET_PROMOTE}
        self.assertEqual(promote_ids, {"wp-b"})

    def test_zombie_release_move(self):
        beads = [_bead("wp-1", status="in_progress")]
        moves = self._moves_for(beads)
        demote = [m for m in moves if m["bucket"] == triage.BUCKET_DEMOTE]
        self.assertEqual(len(demote), 1)
        self.assertIn("release the stale claim", demote[0]["action"])

    def test_inflation_p1_demotion_move(self):
        beads = [
            _bead("wp-1", priority=0), _bead("wp-2", priority=1),
            _bead("wp-3", priority=1), _bead("wp-4", priority=2),
        ]
        moves = self._moves_for(beads)
        demote_actions = [m["action"] for m in moves
                          if m["bucket"] == triage.BUCKET_DEMOTE and m["bead_id"] in ("wp-2", "wp-3")]
        self.assertEqual(len(demote_actions), 2)
        self.assertTrue(all("review for demotion" in a for a in demote_actions))
        # P0 demotions are a CEO call: never swept automatically (wp-1 stays P0;
        # it may still appear in the promote bucket as an open bead).
        self.assertFalse(any(m["bead_id"] == "wp-1" and m["bucket"] == triage.BUCKET_DEMOTE
                             for m in moves))

    def test_hygiene_moves_cover_all_findings(self):
        beads = [
            _bead("wp-dup1", title="ship the report card"),
            _bead("wp-dup2", title="ship the report card"),
            _bead("wp-typo", assignee="--notes"),
            _bead("wp-orphan", status="open"),
            _bead("wp-dep", status="open"),
            _bead("wp-run", status="in_progress",
                  dependencies=[{"depends_on_id": "wp-dep"}]),
        ]
        moves = self._moves_for(beads)
        hygiene = {}
        for m in moves:
            if m["bucket"] == triage.BUCKET_HYGIENE:
                hygiene.setdefault(m["bead_id"], []).append(m["action"])
        hygiene = {bid: "\n".join(actions) for bid, actions in hygiene.items()}
        # wp-dup2 carries two hygiene moves: the duplicate merge and the
        # initiative-orphan re-parenting (it has no parent epic).
        self.assertIn("merge into wp-dup1 and close as duplicate", hygiene["wp-dup2"])
        self.assertIn("fix the assignee", hygiene["wp-typo"])
        self.assertIn("attach to a parent epic", hygiene["wp-orphan"])
        self.assertIn("re-sequence", hygiene["wp-run"])

    def test_epic_never_lands_in_promote_or_demote(self):
        beads = [_bead("wp-epic", status="open", priority=1, issue_type="epic")]
        moves = self._moves_for(beads)
        self.assertEqual([m for m in moves if m["bucket"] == triage.BUCKET_PROMOTE], [])
        self.assertEqual([m for m in moves if m["bucket"] == triage.BUCKET_DEMOTE], [])

    def test_demote_bucket_skips_epics_even_if_flagged(self):
        # Defensive: a hand-built findings dict carrying an epic P1 must not
        # leak it into the demote bucket.
        beads = [
            _bead("wp-epic", priority=1, issue_type="epic"),
            _bead("wp-1", priority=1), _bead("wp-2", priority=2), _bead("wp-3", priority=3),
        ]
        findings = {
            "priority_inflation": {
                "flagged": True, "ratio": 0.5, "threshold": 0.333,
                "beads": [{"id": "wp-epic", "title": "Bead wp-epic", "priority": 1}],
            },
            "zombie_in_progress": [], "broken_dag_order": [], "assignee_typos": [],
            "duplicate_titles": {"groups": [], "near_pairs": []},
            "initiative_orphans": [],
        }
        moves = triage.suggest_moves(beads, findings)
        demote_ids = [m["bead_id"] for m in moves if m["bucket"] == triage.BUCKET_DEMOTE]
        self.assertNotIn("wp-epic", demote_ids)


# --- audit assembly and rendering --------------------------------------------------------------


class TestAuditTriage(unittest.TestCase):
    def test_report_structure(self):
        beads = [_bead("wp-1", status="open", priority=1)]
        sessions = [_session("s-1")]
        report = triage.audit_triage(beads, sessions, True,
                                     sources={"beads_source": "bd:list",
                                              "sessions_source": "url:x",
                                              "sessions_ok": True})
        for key in ("generated_at", "inputs", "warnings", "counts", "findings", "moves"):
            self.assertIn(key, report)
        self.assertEqual(set(report["findings"]), {
            "priority_inflation", "zombie_in_progress", "broken_dag_order",
            "assignee_typos", "duplicate_titles", "initiative_orphans",
        })
        self.assertEqual(report["counts"]["beads_total"], 1)
        self.assertEqual(report["counts"]["open"], 1)
        self.assertEqual(report["counts"]["sessions_live"], 1)

    def test_render_text_is_ascii_and_covers_sections(self):
        beads = [_bead("wp-1", status="in_progress"), _bead("wp-2", assignee="--json")]
        report = triage.audit_triage(beads, [], False,
                                     sources={"beads_source": "bd:list",
                                              "sessions_source": "url:x",
                                              "sessions_ok": False})
        text = triage.render_text(report)
        text.encode("ascii")  # raises if any non-ASCII slipped in
        for marker in ("Triage Audit", "(a) Priority inflation", "(b) Zombie in_progress",
                       "(c) Broken DAG order", "(d) Assignee typos", "(e) Duplicate titles",
                       "(f) Initiative orphans", "Suggested moves", "UNAVAILABLE"):
            self.assertIn(marker, text)


# --- CLI ------------------------------------------------------------------------------------------


class TestCli(unittest.TestCase):
    def _run(self, argv):
        return _run_cli(argv)

    def test_json_output_with_snapshot_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            beads_path = _write_json(tmp, "beads.json", [_bead("wp-1", status="open")])
            sessions_path = _write_json(tmp, "sessions.json", [_session("s-1")])
            rc, out, _err = self._run(["--json", "--beads-file", beads_path,
                                       "--sessions-file", sessions_path])
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertTrue(report["inputs"]["sessions_ok"])
        self.assertTrue(report["inputs"]["beads_source"].startswith("file:"))
        self.assertEqual(report["counts"]["beads_total"], 1)

    def test_text_output_contains_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            beads_path = _write_json(tmp, "beads.json", [_bead("wp-1")])
            sessions_path = _write_json(tmp, "sessions.json", [])
            rc, out, _err = self._run(["--beads-file", beads_path,
                                       "--sessions-file", sessions_path])
        self.assertEqual(rc, 0)
        self.assertIn("Triage Audit", out)

    def test_offline_sessions_end_to_end(self):
        beads = [_bead("wp-1", status="in_progress", assignee="ghost-pup"),
                 _bead("wp-2", status="in_progress")]
        with tempfile.TemporaryDirectory() as tmp:
            beads_path = _write_json(tmp, "beads.json", beads)
            err_patch = urllib.error.URLError("connection refused")
            with mock.patch("urllib.request.urlopen", side_effect=err_patch):
                rc, out, err = self._run(["--json", "--beads-file", beads_path,
                                          "--sessions-url", "http://127.0.0.1:1/api/sessions"])
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertFalse(report["inputs"]["sessions_ok"])
        self.assertIn("sessions unavailable", err)
        # Offline: only the unassigned claim is a zombie.
        self.assertEqual([z["id"] for z in report["findings"]["zombie_in_progress"]], ["wp-2"])

    def test_sessions_file_wins_over_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            beads_path = _write_json(tmp, "beads.json", [_bead("wp-1")])
            sessions_path = _write_json(tmp, "sessions.json", [_session("s-1")])

            def no_network(*args, **kwargs):
                raise AssertionError("sessions-file must win; URL must not be fetched")

            with mock.patch("urllib.request.urlopen", side_effect=no_network):
                rc, out, _err = self._run(["--json", "--beads-file", beads_path,
                                           "--sessions-file", sessions_path,
                                           "--sessions-url", "http://127.0.0.1:1/x"])
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertTrue(report["inputs"]["sessions_source"].startswith("file:"))
        self.assertTrue(report["inputs"]["sessions_ok"])

    def test_missing_beads_file_exits_2(self):
        rc, _out, err = self._run(["--json", "--beads-file", "Z:/no/such/beads.json"])
        self.assertEqual(rc, 2)
        self.assertIn("triage-audit:", err)

    def test_malformed_sessions_file_exits_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            beads_path = _write_json(tmp, "beads.json", [])
            bad_path = pathlib.Path(tmp) / "sessions.json"
            bad_path.write_text("{oops", encoding="utf-8")
            rc, _out, err = self._run(["--json", "--beads-file", beads_path,
                                       "--sessions-file", str(bad_path)])
        self.assertEqual(rc, 2)
        self.assertIn("sessions file", err)

    def test_warnings_reported_on_stderr_and_in_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            beads_path = _write_json(tmp, "beads.json", [_bead("wp-1")])
            with mock.patch("urllib.request.urlopen",
                            side_effect=urllib.error.URLError("down")):
                rc, out, err = self._run(["--json", "--beads-file", beads_path,
                                          "--sessions-url", "http://127.0.0.1:1/x"])
        self.assertEqual(rc, 0)
        # Human-facing warnings go to stderr with the prog prefix...
        self.assertIn("triage-audit: sessions unavailable", err)
        # ...and travel with the machine-readable report too.
        report = json.loads(out)
        self.assertTrue(any("sessions unavailable" in w for w in report["warnings"]))


# --- the skill file itself ------------------------------------------------------------------------


class TestSkillFile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw_bytes = SKILL_MD.read_bytes()
        cls.text = cls.raw_bytes.decode("utf-8")

    def test_exists(self):
        self.assertTrue(SKILL_MD.is_file(), f"missing {SKILL_MD}")

    def test_utf8_no_bom_and_lf(self):
        self.assertFalse(self.raw_bytes.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r\n", self.raw_bytes)
        self.text.encode("utf-8")  # already decoded above; keeps the check explicit

    def test_frontmatter_name_and_roles(self):
        sync = _load_module("sync_skills_mod", SYNC_SKILLS_PATH)
        fm = sync._parse_frontmatter(self.text)
        self.assertEqual(fm.get("name"), "triage")
        self.assertTrue(fm.get("description"))
        roles = fm.get("roles", "")
        self.assertIn("den_lead", roles)
        self.assertIn("alpha", roles)

    def test_validates_under_sync_skills(self):
        sync = _load_module("sync_skills_mod", SYNC_SKILLS_PATH)
        errors = sync.validate_skill_dir(SKILL_DIR)
        self.assertEqual(errors, [])

    def test_uses_wolfepack_path_placeholder(self):
        self.assertIn("<wolfepack-path>", self.text)
        self.assertIn("<wolfepack-path>/scripts/triage-audit.py", self.text)

    def test_content_markers(self):
        for marker in ("Promote", "Demote", "Consolidate", "action-card",
                       "bridge/inbox", "recommended_option_id", "Mode 1", "Mode 2",
                       "zombie", "priority_inflation", "initiative_orphans"):
            self.assertIn(marker, self.text, f"missing marker: {marker}")


if __name__ == "__main__":
    unittest.main()