"""Hermetic tests for the wp-4y0.53 headless background-task guard.

The guard module (``packages/wolfeden/headless_bg_guard.py``) is pure
coordination: stdlib only, every path caller-supplied, no home-state
reads. These tests seed temporary ``.events.jsonl`` / ``.meta.json``
fixtures in a throwaway dir and cover:

A. Detection (``detect_unmatched_background_tasks``): the two stranding
   shapes (unmatched ``task_started`` with ``is_backgrounded``, unmatched
   background ``Bash`` ``tool_use``), notification closing by ``task_id``
   / ``tool_use_id``, the latest-turn scan window, first-seen ordering,
   malformed-line tolerance and fail-open behaviour on missing/empty
   files.
B. Flag-and-nudge (``maybe_flag_and_nudge_stranded_bg_run``): the
   ``status == "done"`` + eligible-role gates (pups/reviewers never
   qualify), the meta record fields, the strict per-``turn_seq`` nudge
   cap (never loops), the ``max_nudges`` knob, delivery-failure rollback
   and exception swallowing, and meta merge (never replace) semantics.
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import headless_bg_guard as hbg  # noqa: E402

RUN_ID = "run_wp4y053"


# --- event builders -----------------------------------------------------------


def _task_started(task_id, backgrounded=True):
    ev = {"type": "system", "subtype": "task_started"}
    if backgrounded is not None:
        ev["is_backgrounded"] = backgrounded
    if task_id:
        ev["task_id"] = task_id
    return ev


def _task_notification(task_id=None, tool_use_id=None):
    ev = {"type": "system", "subtype": "task_notification"}
    if task_id:
        ev["task_id"] = task_id
    if tool_use_id:
        ev["tool_use_id"] = tool_use_id
    return ev


def _assistant_bash(tool_use_id, run_in_background=None, name="Bash"):
    inp = {"command": "sleep 30"}
    if run_in_background is not None:
        inp["run_in_background"] = run_in_background
    return {
        "type": "assistant",
        "message": {"content": [
            {"type": "tool_use", "id": tool_use_id, "name": name, "input": inp},
        ]},
    }


def _harness_user(text="turn opener"):
    return {"type": "harness_user", "text": text}


def _result_event():
    return {"type": "result", "subtype": "success"}


def _harness_system_noise():
    return {"type": "harness_system", "subtype": "callback_blocked", "text": "noise"}


class _GuardTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp4y053-")
        self.addCleanup(self._tmp.cleanup)
        self.dir = pathlib.Path(self._tmp.name)

    def write_events(self, lines, name="%s.events.jsonl" % RUN_ID):
        path = self.dir / name
        body = "\n".join(
            line if isinstance(line, str) else json.dumps(line) for line in lines
        )
        path.write_text(body + "\n", encoding="utf-8", newline="\n")
        return path

    def write_meta(self, name="%s.meta.json" % RUN_ID, **overrides):
        meta = {
            "run_id": RUN_ID,
            "status": "done",
            "role": "alpha",
            "turn_seq": 1,
            "label": "KEEP-ME",
        }
        meta.update(overrides)
        path = self.dir / name
        path.write_text(json.dumps(meta, indent=2), encoding="utf-8", newline="\n")
        return path

    def read_meta(self, path):
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def recorder(deliver_result=(True, "")):
        calls = []

        def fn(text):
            calls.append(text)
            if isinstance(deliver_result, Exception):
                raise deliver_result
            return deliver_result

        return calls, fn


# ---------------------------------------------------------------------------
# A. Detection.
# ---------------------------------------------------------------------------


class DetectionTests(_GuardTestCase):
    def test_missing_file_fails_open(self):
        result = hbg.detect_unmatched_background_tasks(self.dir / "nope.events.jsonl")
        self.assertFalse(result["stranded"])
        self.assertEqual(result["reason"], "events_file_unreadable")
        self.assertEqual(result["open_task_ids"], [])
        self.assertEqual(result["open_commands"], [])

    def test_empty_file_reports_no_events(self):
        path = self.write_events([])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertFalse(result["stranded"])
        self.assertEqual(result["reason"], "no_events")

    def test_matched_backgrounded_task_is_not_stranded(self):
        path = self.write_events([
            _harness_user(),
            _task_started("btask_1"),
            _task_notification(task_id="btask_1"),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertFalse(result["stranded"])
        self.assertEqual(result["open_task_ids"], [])
        self.assertEqual(result["reason"], "no_background_activity")

    def test_unmatched_backgrounded_task_started_strands(self):
        path = self.write_events([
            _harness_user(),
            _task_started("btask_1"),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertTrue(result["stranded"])
        self.assertEqual(result["open_task_ids"], ["btask_1"])
        self.assertEqual(result["open_commands"], [])
        self.assertEqual(result["reason"], "unmatched_task_started")

    def test_unmatched_background_bash_tool_use_strands(self):
        path = self.write_events([
            _harness_user(),
            _assistant_bash("toolu_bg1", run_in_background=True),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertTrue(result["stranded"])
        self.assertEqual(result["open_commands"], ["toolu_bg1"])
        self.assertEqual(result["open_task_ids"], [])
        self.assertEqual(result["reason"], "unmatched_bash_tool_use")

    def test_bash_closed_by_tool_use_id_notification(self):
        path = self.write_events([
            _harness_user(),
            _assistant_bash("toolu_bg1", run_in_background=True),
            _task_notification(tool_use_id="toolu_bg1"),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertFalse(result["stranded"])

    def test_both_shapes_strand_with_combined_reason(self):
        path = self.write_events([
            _harness_user(),
            _task_started("btask_1"),
            _assistant_bash("toolu_bg1", run_in_background=True),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertTrue(result["stranded"])
        self.assertEqual(result["reason"], "unmatched_task_started_and_bash_tool_use")
        self.assertEqual(result["open_task_ids"], ["btask_1"])
        self.assertEqual(result["open_commands"], ["toolu_bg1"])

    def test_foreground_bash_tool_use_is_ignored(self):
        path = self.write_events([
            _harness_user(),
            _assistant_bash("toolu_fg", run_in_background=False),
            _assistant_bash("toolu_missing"),
            _assistant_bash("toolu_other", run_in_background=True, name="Read"),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertFalse(result["stranded"])
        self.assertEqual(result["open_commands"], [])

    def test_string_false_run_in_background_is_ignored(self):
        path = self.write_events([
            _harness_user(),
            _assistant_bash("toolu_bg", run_in_background="false"),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertFalse(result["stranded"])

    def test_string_true_run_in_background_counts(self):
        path = self.write_events([
            _harness_user(),
            _assistant_bash("toolu_bg", run_in_background="true"),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertTrue(result["stranded"])
        self.assertEqual(result["open_commands"], ["toolu_bg"])

    def test_non_backgrounded_task_started_is_ignored(self):
        path = self.write_events([
            _harness_user(),
            _task_started("btask_fg", backgrounded=False),
            _task_started(None),  # no is_backgrounded flag, no id
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertFalse(result["stranded"])

    def test_task_started_without_task_id_is_skipped(self):
        path = self.write_events([
            _harness_user(),
            _task_started(None),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertFalse(result["stranded"])
        self.assertEqual(result["reason"], "no_background_activity")

    def test_only_the_latest_turn_is_scanned(self):
        path = self.write_events([
            _harness_user("turn 1"),
            _task_started("btask_old"),
            _assistant_bash("toolu_old", run_in_background=True),
            _result_event(),
            _harness_user("turn 2"),
            _task_started("btask_new"),
            _task_notification(task_id="btask_new"),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertFalse(result["stranded"], "prior-turn stranding must not flag the latest turn")

    def test_latest_turn_strands_after_a_clean_prior_turn(self):
        path = self.write_events([
            _harness_user("turn 1"),
            _result_event(),
            _harness_user("turn 2"),
            _task_started("btask_2"),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertTrue(result["stranded"])
        self.assertEqual(result["open_task_ids"], ["btask_2"])

    def test_single_turn_file_without_opener_scans_whole_file(self):
        path = self.write_events([
            _task_started("btask_1"),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertTrue(result["stranded"])
        self.assertEqual(result["open_task_ids"], ["btask_1"])

    def test_malformed_lines_are_skipped_not_fatal(self):
        path = self.write_events([
            "{not json",
            "[1, 2, 3]",
            _harness_user(),
            _task_started("btask_1"),
            "",
            "   ",
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertTrue(result["stranded"])
        self.assertEqual(result["open_task_ids"], ["btask_1"])

    def test_result_event_does_not_close_unmatched_work(self):
        path = self.write_events([
            _harness_user(),
            _assistant_bash("toolu_bg", run_in_background=True),
            _result_event(),
            _harness_system_noise(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertTrue(result["stranded"])
        self.assertEqual(result["open_commands"], ["toolu_bg"])

    def test_open_ids_keep_first_seen_order(self):
        path = self.write_events([
            _harness_user(),
            _task_started("btask_z"),
            _task_started("btask_a"),
            _assistant_bash("toolu_2", run_in_background=True),
            _assistant_bash("toolu_1", run_in_background=True),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertEqual(result["open_task_ids"], ["btask_z", "btask_a"])
        self.assertEqual(result["open_commands"], ["toolu_2", "toolu_1"])

    def test_notification_without_ids_closes_nothing(self):
        path = self.write_events([
            _harness_user(),
            _task_started("btask_1"),
            _task_notification(),
            _result_event(),
        ])
        result = hbg.detect_unmatched_background_tasks(path)
        self.assertTrue(result["stranded"])
        self.assertEqual(result["open_task_ids"], ["btask_1"])

    def test_detection_is_deterministic(self):
        lines = [
            _harness_user(),
            _task_started("btask_z"),
            _task_started("btask_a"),
            _assistant_bash("toolu_bg", run_in_background=True),
            _task_notification(task_id="btask_a"),
            _result_event(),
        ]
        path = self.write_events(lines)
        first = hbg.detect_unmatched_background_tasks(path)
        second = hbg.detect_unmatched_background_tasks(path)
        self.assertEqual(first, second)
        self.assertEqual(first["open_task_ids"], ["btask_z"])
        self.assertEqual(first["open_commands"], ["toolu_bg"])


# ---------------------------------------------------------------------------
# B. Flag-and-nudge coordination.
# ---------------------------------------------------------------------------


class FlagAndNudgeTests(_GuardTestCase):
    def _stranded_events(self):
        return self.write_events([
            _harness_user(),
            _task_started("btask_1"),
            _assistant_bash("toolu_bg", run_in_background=True),
            _result_event(),
        ])

    def test_nudges_a_done_eligible_seat_and_records_meta(self):
        meta_path = self.write_meta()
        events_path = self._stranded_events()
        calls, deliver = self.recorder()
        result = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
        self.assertTrue(result["nudged"])
        self.assertTrue(result["delivered"])
        self.assertEqual(result["reason"], "nudged")
        self.assertEqual(len(calls), 1)
        text = calls[0]
        self.assertTrue(text.startswith(hbg.GUARD_MARKER))
        self.assertIn("/api/tasks/start", text)
        self.assertIn("run_in_background", text)
        self.assertIn("btask_1", text)
        self.assertIn("toolu_bg", text)
        meta = self.read_meta(meta_path)
        self.assertTrue(meta[hbg.META_DETECTED_AT])
        self.assertEqual(meta[hbg.META_TASK_IDS], ["btask_1", "toolu_bg"])
        self.assertEqual(meta[hbg.META_NUDGE_COUNT], 1)
        self.assertEqual(meta[hbg.META_NUDGED_TURN_SEQ], 1)
        # Merge, never replace: unrelated meta survives.
        self.assertEqual(meta["label"], "KEEP-ME")
        self.assertEqual(meta["status"], "done")

    def test_second_nudge_in_the_same_turn_is_capped(self):
        meta_path = self.write_meta()
        events_path = self._stranded_events()
        calls, deliver = self.recorder()
        first = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
        second = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
        self.assertTrue(first["nudged"])
        self.assertFalse(second["nudged"])
        self.assertEqual(second["reason"], "nudge_cap_reached")
        self.assertEqual(len(calls), 1, "the cap must hold: exactly one nudge per turn_seq")
        meta = self.read_meta(meta_path)
        self.assertEqual(meta[hbg.META_NUDGE_COUNT], 1)

    def test_cap_resets_when_turn_seq_advances(self):
        meta_path = self.write_meta()
        events_path = self._stranded_events()
        calls, deliver = self.recorder()
        hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
        meta = self.read_meta(meta_path)
        meta["turn_seq"] = 2
        meta_path.write_text(json.dumps(meta), encoding="utf-8", newline="\n")
        second = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
        self.assertTrue(second["nudged"])
        self.assertEqual(len(calls), 2)
        meta = self.read_meta(meta_path)
        self.assertEqual(meta[hbg.META_NUDGE_COUNT], 1)
        self.assertEqual(meta[hbg.META_NUDGED_TURN_SEQ], 2)

    def test_max_nudges_two_allows_two_then_caps(self):
        meta_path = self.write_meta()
        events_path = self._stranded_events()
        calls, deliver = self.recorder()
        outcomes = [
            hbg.maybe_flag_and_nudge_stranded_bg_run(
                RUN_ID, meta_path=meta_path, events_path=events_path,
                deliver_fn=deliver, max_nudges=2)
            for _ in range(3)
        ]
        self.assertTrue(outcomes[0]["nudged"])
        self.assertTrue(outcomes[1]["nudged"])
        self.assertFalse(outcomes[2]["nudged"])
        self.assertEqual(outcomes[2]["reason"], "nudge_cap_reached")
        self.assertEqual(len(calls), 2)

    def test_worker_seats_never_qualify(self):
        events_path = self._stranded_events()
        for role in ("pup", "reviewer", "worker", "janitor"):
            with self.subTest(role=role):
                meta_path = self.write_meta(name="%s.meta.json" % role, role=role)
                before = self.read_meta(meta_path)
                calls, deliver = self.recorder()
                result = hbg.maybe_flag_and_nudge_stranded_bg_run(
                    RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
                self.assertFalse(result["nudged"])
                self.assertEqual(result["reason"], "role_not_eligible")
                self.assertEqual(calls, [])
                self.assertEqual(self.read_meta(meta_path), before)

    def test_all_eligible_heads_of_state_qualify(self):
        events_path = self._stranded_events()
        for role in ("alpha", "beta", "den_lead", "manager", "wolfe", "Wolfe", "Den Lead"):
            with self.subTest(role=role):
                meta_path = self.write_meta(name="meta-%s.json" % role.replace(" ", "_"), role=role)
                calls, deliver = self.recorder()
                result = hbg.maybe_flag_and_nudge_stranded_bg_run(
                    RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
                self.assertTrue(result["nudged"], role)
                self.assertEqual(len(calls), 1, role)

    def test_non_done_status_never_fires(self):
        events_path = self._stranded_events()
        for status in ("running", "error", "failed", ""):
            with self.subTest(status=status):
                meta_path = self.write_meta(name="meta-%s.json" % (status or "blank"), status=status)
                calls, deliver = self.recorder()
                result = hbg.maybe_flag_and_nudge_stranded_bg_run(
                    RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
                self.assertFalse(result["nudged"])
                self.assertEqual(result["reason"], "not_done")
                self.assertEqual(calls, [])

    def test_missing_meta_paths_are_structural_noops(self):
        events_path = self._stranded_events()
        calls, deliver = self.recorder()
        result = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=self.dir / "absent.meta.json",
            events_path=events_path, deliver_fn=deliver)
        self.assertFalse(result["nudged"])
        self.assertEqual(result["reason"], "missing_meta")
        result2 = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=None, events_path=events_path, deliver_fn=deliver)
        self.assertEqual(result2["reason"], "missing_meta")
        self.assertEqual(calls, [])

    def test_unreadable_meta_is_a_structural_noop(self):
        meta_path = self.dir / "broken.meta.json"
        meta_path.write_text("{not json", encoding="utf-8", newline="\n")
        events_path = self._stranded_events()
        calls, deliver = self.recorder()
        result = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
        self.assertFalse(result["nudged"])
        self.assertEqual(result["reason"], "meta_unreadable")
        self.assertEqual(calls, [])

    def test_clean_events_leave_meta_untouched(self):
        meta_path = self.write_meta()
        events_path = self.write_events([
            _harness_user(),
            _task_started("btask_1"),
            _task_notification(task_id="btask_1"),
            _result_event(),
        ])
        before = self.read_meta(meta_path)
        calls, deliver = self.recorder()
        result = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
        self.assertFalse(result["nudged"])
        self.assertEqual(result["reason"], "no_background_activity")
        self.assertFalse(result["recorded"])
        self.assertEqual(calls, [])
        self.assertEqual(self.read_meta(meta_path), before)

    def test_delivery_failure_rolls_the_count_back_and_allows_retry(self):
        meta_path = self.write_meta()
        events_path = self._stranded_events()
        calls_fail, deliver_fail = self.recorder((False, "parent_busy"))
        first = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver_fail)
        self.assertFalse(first["nudged"])
        self.assertFalse(first["delivered"])
        self.assertEqual(first["reason"], "delivery_failed")
        self.assertEqual(first["delivery_error"], "parent_busy")
        self.assertTrue(first["recorded"])
        meta = self.read_meta(meta_path)
        self.assertEqual(meta[hbg.META_NUDGE_COUNT], 0, "a failed delivery must not spend the cap")
        self.assertTrue(meta[hbg.META_DETECTED_AT], "the detection evidence stays")
        # A later settle in the same turn can retry and succeed.
        calls_ok, deliver_ok = self.recorder()
        second = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver_ok)
        self.assertTrue(second["nudged"])
        self.assertEqual(self.read_meta(meta_path)[hbg.META_NUDGE_COUNT], 1)
        self.assertEqual(len(calls_fail), 1)
        self.assertEqual(len(calls_ok), 1)

    def test_delivery_exception_is_swallowed_and_rolls_back(self):
        meta_path = self.write_meta()
        events_path = self._stranded_events()
        _calls, deliver = self.recorder(RuntimeError("parent session is busy"))
        result = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
        self.assertFalse(result["nudged"])
        self.assertEqual(result["reason"], "delivery_failed")
        self.assertIn("busy", result["delivery_error"])
        self.assertEqual(self.read_meta(meta_path)[hbg.META_NUDGE_COUNT], 0)

    def test_meta_lock_is_accepted(self):
        meta_path = self.write_meta()
        events_path = self._stranded_events()
        calls, deliver = self.recorder()
        result = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path,
            deliver_fn=deliver, meta_lock=threading.RLock())
        self.assertTrue(result["nudged"])
        self.assertEqual(self.read_meta(meta_path)[hbg.META_NUDGE_COUNT], 1)

    def test_nudge_text_stays_bounded_with_many_open_ids(self):
        meta_path = self.write_meta()
        lines = [_harness_user()]
        for i in range(9):
            lines.append(_task_started("btask_%02d" % i))
        lines.append(_result_event())
        events_path = self.write_events(lines)
        calls, deliver = self.recorder()
        result = hbg.maybe_flag_and_nudge_stranded_bg_run(
            RUN_ID, meta_path=meta_path, events_path=events_path, deliver_fn=deliver)
        self.assertTrue(result["nudged"])
        text = calls[0]
        self.assertIn("+3 more", text)
        self.assertLess(len(text), 1200)


if __name__ == "__main__":
    unittest.main(verbosity=2)