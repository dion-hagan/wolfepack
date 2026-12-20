"""Unit and integration tests for automated "Fresh Shift" thread rotation."""

import io
import json
import pathlib
import queue
import sys
import tempfile
import threading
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

import antigravity_store as _agy_store  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402
import thread_rotation as _tr  # noqa: E402


class _FakeHandler(_server.WolfeDenHandler):
    def __init__(self, path="", body_bytes=b"", headers=None):
        self.path = path
        self.headers = dict(headers or {})
        if body_bytes and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body_bytes))
        self.rfile = io.BytesIO(body_bytes)
        self.responses = []

    def _json(self, status, payload):
        self.responses.append((status, payload))


def _write_harness_session(runs_dir, run_id, meta, events=None):
    runs_dir = pathlib.Path(runs_dir)
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta_path = runs_dir / ("%s.meta.json" % run_id)
    events_path = runs_dir / ("%s.events.jsonl" % run_id)
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    lines = [json.dumps(ev, ensure_ascii=False) for ev in (events or [])]
    events_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n")
    return meta_path, events_path


def _assistant_event(msg_id, input_tokens, output_tokens=500, timestamp="2026-12-18T10:00:00Z", text="Done.", model="claude-opus"):
    return {
        "type": "assistant",
        "timestamp": timestamp,
        "message": {
            "id": msg_id,
            "model": model,
            "content": [{"type": "text", "text": text}],
            "usage": {
                "input_tokens": input_tokens,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "output_tokens": output_tokens,
            },
        },
    }


def _make_child(idx, parent_id, status="done"):
    return {
        "id": "harness:pup-%02d" % idx,
        "source": "harness",
        "run_id": "pup-%02d" % idx,
        "role": "pup",
        "status": status,
        "parent_id": parent_id,
        "alias_ids": ["claude:pup-alias-%02d" % idx],
    }


def _fake_warm_pool(busy_ids=None):
    busy_set = set(busy_ids or ())
    pool = mock.MagicMock()
    pool.is_busy.side_effect = lambda sid: sid in busy_set
    pool.info.return_value = None
    pool.stop.return_value = False
    pool.send_message.return_value = None
    return pool


class ConfigAutoRotateTests(unittest.TestCase):
    def test_defaults_clamping_validation_and_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_list_sessions", return_value=[]), \
                 mock.patch.object(_server, "_compute_spend_guard", return_value={"daily_limit_usd": 40.0, "weekly_limit_usd": 200.0, "effective_low_spend": False}), \
                 mock.patch.object(_server, "_compute_workload_guard", return_value={}), \
                 mock.patch.object(_server, "_get_ngrok_status", return_value={"state": "stopped"}), \
                 mock.patch.object(_projects, "load_projects_state", return_value={"projects": [], "thread_projects": {}}), \
                 mock.patch.object(_projects, "enrich_projects", return_value=[]), \
                 mock.patch.object(_providers, "load_profiles_state", return_value={"profiles": []}), \
                 mock.patch.object(_council, "list_alphas", return_value=[]):

                ui_default = _server._get_ui_config()
                self.assertTrue(ui_default["auto_rotate_enabled"])
                self.assertEqual(ui_default["auto_rotate_max_compactions"], 2)
                self.assertEqual(ui_default["auto_rotate_max_children"], 12)

                # Clamping & invalid type resilience when reading wolfeden.json directly
                cfg_path.write_text(json.dumps({
                    "auto_rotate_max_compactions": 0,
                    "auto_rotate_max_children": 1,
                }), encoding="utf-8")
                ui_low = _server._get_ui_config()
                self.assertEqual(ui_low["auto_rotate_max_compactions"], 1)
                self.assertEqual(ui_low["auto_rotate_max_children"], 4)

                cfg_path.write_text(json.dumps({
                    "auto_rotate_max_compactions": 99,
                    "auto_rotate_max_children": 999,
                }), encoding="utf-8")
                ui_high = _server._get_ui_config()
                self.assertEqual(ui_high["auto_rotate_max_compactions"], 10)
                self.assertEqual(ui_high["auto_rotate_max_children"], 50)

                cfg_path.write_text(json.dumps({
                    "auto_rotate_max_compactions": True,
                    "auto_rotate_max_children": False,
                }), encoding="utf-8")
                ui_bools = _server._get_ui_config()
                self.assertEqual(ui_bools["auto_rotate_max_compactions"], 2)
                self.assertEqual(ui_bools["auto_rotate_max_children"], 12)

                cfg_path.write_text(json.dumps({
                    "auto_rotate_max_compactions": "bad",
                    "auto_rotate_max_children": "nope",
                }), encoding="utf-8")
                ui_bad = _server._get_ui_config()
                self.assertEqual(ui_bad["auto_rotate_max_compactions"], 2)
                self.assertEqual(ui_bad["auto_rotate_max_children"], 12)

                # Validation rejects invalid POST /api/config payloads with 400
                for bad_payload in (
                    {"auto_rotate_enabled": "yes"},
                    {"auto_rotate_enabled": 1},
                    {"auto_rotate_max_compactions": True},
                    {"auto_rotate_max_compactions": "3"},
                    {"auto_rotate_max_compactions": 0},
                    {"auto_rotate_max_compactions": 11},
                    {"auto_rotate_max_children": False},
                    {"auto_rotate_max_children": "10"},
                    {"auto_rotate_max_children": 3},
                    {"auto_rotate_max_children": 51},
                ):
                    h = _FakeHandler()
                    h._post_config(bad_payload)
                    self.assertEqual(h.responses[-1][0], 400, msg=f"expected 400 for {bad_payload}")

                # Valid update persists and reads back
                h_ok = _FakeHandler()
                h_ok._post_config({
                    "auto_rotate_enabled": False,
                    "auto_rotate_max_compactions": 4,
                    "auto_rotate_max_children": 20,
                })
                self.assertEqual(h_ok.responses[-1][0], 200)
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertFalse(saved["auto_rotate_enabled"])
                self.assertEqual(saved["auto_rotate_max_compactions"], 4)
                self.assertEqual(saved["auto_rotate_max_children"], 20)

                ui_after = _server._get_ui_config()
                self.assertFalse(ui_after["auto_rotate_enabled"])
                self.assertEqual(ui_after["auto_rotate_max_compactions"], 4)
                self.assertEqual(ui_after["auto_rotate_max_children"], 20)


class EligibilityAndGuardsTests(unittest.TestCase):
    def test_role_and_source_guards(self):
        for role in ("pup", "reviewer", "worker", "PUP", "Reviewer"):
            self.assertFalse(_tr.is_rotatable_role({"role": role}))
        self.assertFalse(_tr.is_rotatable_role({"role": "beta", "is_subagent": True}))
        self.assertFalse(_tr.is_rotatable_role({"role": "", "is_subagent": True}))

        for role in ("alpha", "beta", "wolfe", "manager", "", None):
            self.assertTrue(_tr.is_rotatable_role({"role": role, "is_subagent": False}))

        # Pups never rotate even with 5 compactions and 20 children
        pup_meta = {"id": "harness:p1", "source": "harness", "role": "pup", "status": "done", "compaction_count": 5}
        kids = [_make_child(i, "harness:p1") for i in range(20)]
        self.assertEqual(_tr.should_auto_rotate(pup_meta, sessions=kids, trigger="pre_reply")[0], False)

        # Non-harness sources never rotate
        for src in ("claude", "antigravity"):
            meta = {"id": f"{src}:x1", "source": src, "role": "alpha", "status": "done", "compaction_count": 5}
            self.assertFalse(_tr.should_auto_rotate(meta, trigger="pre_reply")[0])

    def test_demo_disabled_busy_running_children_and_idempotency_guards(self):
        base = {
            "id": "harness:beta-1",
            "source": "harness",
            "role": "beta",
            "status": "done",
            "compaction_count": 3,
        }
        # Eligible baseline
        elig, code, reason = _tr.should_auto_rotate(base, trigger="pre_reply")
        self.assertTrue(elig)
        self.assertEqual(code, "compaction_limit")
        self.assertIn("3 compactions", reason)

        # DEMO_MODE blocks
        self.assertFalse(_tr.should_auto_rotate(base, demo_mode=True, trigger="pre_reply")[0])
        # Disabled in config blocks
        self.assertFalse(_tr.should_auto_rotate(base, cfg={"auto_rotate_enabled": False}, trigger="pre_reply")[0])
        # Running / busy blocks
        self.assertFalse(_tr.should_auto_rotate(base, is_busy=True, trigger="pre_reply")[0])
        self.assertFalse(_tr.should_auto_rotate(dict(base, status="running"), trigger="pre_reply")[0])
        self.assertFalse(_tr.should_auto_rotate(base, raw_meta_disk={"status": "running"}, pid_alive=True, trigger="pre_reply")[0])
        # Already rotated blocks (idempotency)
        self.assertFalse(_tr.should_auto_rotate(dict(base, rotated_to="harness:beta-2"), trigger="pre_reply")[0])
        self.assertFalse(_tr.should_auto_rotate(base, raw_meta_disk={"rotated_to": "harness:beta-2"}, trigger="pre_reply")[0])

        # Running direct child blocks even with 15 finished children and 5 compactions
        kids_with_running = [_make_child(i, "harness:beta-1", status="done") for i in range(15)]
        kids_with_running.append(_make_child(99, "harness:beta-1", status="running"))
        self.assertFalse(_tr.should_auto_rotate(base, sessions=kids_with_running, trigger="pre_reply")[0])

        # Warm-pool busy child also blocks
        kids_all_done = [_make_child(i, "harness:beta-1", status="done") for i in range(15)]
        self.assertFalse(
            _tr.should_auto_rotate(
                base,
                sessions=kids_all_done,
                is_child_busy_fn=lambda cid: cid == "harness:pup-03",
                trigger="pre_reply",
            )[0]
        )

    def test_compaction_and_child_thresholds_across_triggers(self):
        meta_1 = {"id": "harness:a1", "source": "harness", "role": "alpha", "status": "done", "compaction_count": 1}
        meta_2 = {"id": "harness:a1", "source": "harness", "role": "alpha", "status": "done", "compaction_count": 2}

        # Compaction 1 never triggers
        for trig in ("pre_reply", "auto_compact", "post_turn"):
            self.assertFalse(_tr.should_auto_rotate(meta_1, context_pct=90.0, trigger=trig)[0])

        # Compaction 2 triggers on pre_reply, auto_compact, and post_turn when context >= threshold
        self.assertEqual(_tr.should_auto_rotate(meta_2, trigger="pre_reply")[:2], (True, "compaction_limit"))
        self.assertEqual(_tr.should_auto_rotate(meta_2, trigger="auto_compact")[:2], (True, "compaction_limit"))
        self.assertFalse(_tr.should_auto_rotate(meta_2, context_pct=50.0, auto_compact_threshold_pct=75, trigger="post_turn")[0])
        self.assertEqual(
            _tr.should_auto_rotate(meta_2, context_pct=78.0, auto_compact_threshold_pct=75, trigger="post_turn")[:2],
            (True, "compaction_limit"),
        )

        # Child threshold: 11 no, 12 yes (mix of done/failed/stopped/partial/idle)
        meta_clean = {"id": "harness:b1", "source": "harness", "role": "beta", "status": "done", "compaction_count": 0}
        statuses = ["done", "failed", "stopped", "partial", "idle"]
        kids_11 = [_make_child(i, "harness:b1", status=statuses[i % len(statuses)]) for i in range(11)]
        kids_12 = [_make_child(i, "harness:b1", status=statuses[i % len(statuses)]) for i in range(12)]
        self.assertFalse(_tr.should_auto_rotate(meta_clean, sessions=kids_11, trigger="post_turn")[0])
        self.assertFalse(_tr.should_auto_rotate(meta_clean, sessions=kids_11, trigger="pre_reply")[0])
        self.assertEqual(_tr.should_auto_rotate(meta_clean, sessions=kids_12, trigger="post_turn")[:2], (True, "child_limit"))
        self.assertEqual(_tr.should_auto_rotate(meta_clean, sessions=kids_12, trigger="pre_reply")[:2], (True, "child_limit"))
        # auto_compact ignores child count
        self.assertFalse(_tr.should_auto_rotate(meta_clean, sessions=kids_12, trigger="auto_compact")[0])


class RotationExecutionTests(unittest.TestCase):
    def test_full_atomic_rotation_cascade_archive_roster_and_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            alphas_path = pathlib.Path(tmp) / "wolfeden-alphas.json"
            proj_path = pathlib.Path(tmp) / "wolfeden-projects.json"

            old_run = "20261218-100000-old001"
            old_id = f"harness:{old_run}"
            new_run = "20261218-100500-new002"
            new_id = f"harness:{new_run}"

            old_meta = {
                "run_id": old_run,
                "label": "Bram · Hearthworks",
                "role": "beta",
                "pack_id": "claude",
                "alpha_id": "sara",
                "parent_id": "harness:sara-root",
                "parent_session_id": "sara-root",
                "model": "claude-opus",
                "effort": "high",
                "cwd": tmp,
                "project_id": "proj-wolfepack",
                "permission_mode": "acceptEdits",
                "sender": "alpha",
                "status": "done",
                "compaction_count": 2,
                "session_id": "11111111-1111-4111-8111-111111111111",
                "agy_conversation_id": "22222222-2222-4222-8222-222222222222",
                "alias_ids": ["claude:11111111-1111-4111-8111-111111111111"],
            }
            old_events = [
                {"type": "harness_user", "timestamp": "2026-12-18T10:00:00Z", "sender": "user", "text": "Finish rotation"},
                _assistant_event("m1", 160_000, 1_000, text="Almost done with rotation tests."),
            ]
            old_meta_path, old_events_path = _write_harness_session(runs_dir, old_run, old_meta, old_events)

            # Seed wolfeden.json with custom title + pin on old thread
            cfg_path.write_text(json.dumps({
                "pinned_ids": [old_id],
                "archived_ids": [],
                "custom_titles": {old_id: "Bram · Hearthworks Custom"},
            }), encoding="utf-8")

            # Seed alphas roster referencing old_id
            alphas_path.write_text(json.dumps([
                {"handle": "sara", "name": "Sara", "thread_id": old_id},
                {"handle": "wolfe", "name": "Wolfe", "thread_id": "harness:other"},
            ]), encoding="utf-8")

            # Seed projects file
            proj_path.write_text(json.dumps({
                "projects": [{"id": "proj-wolfepack", "name": "WolfePack", "path": tmp}],
                "thread_projects": {old_id: "proj-wolfepack"},
            }), encoding="utf-8")

            # Direct children covering done, failed, stopped, partial, idle
            child_statuses = ["done", "failed", "stopped", "partial", "idle"]
            children = [_make_child(i, old_id, status=child_statuses[i]) for i in range(5)]
            all_sessions = [
                {
                    "id": old_id,
                    "source": "harness",
                    "run_id": old_run,
                    "role": "beta",
                    "status": "done",
                    "display_title": "Bram · Hearthworks Custom",
                    "auto_title": "Bram · Hearthworks",
                    "is_renamed": True,
                    "alias_ids": ["claude:11111111-1111-4111-8111-111111111111"],
                },
                *children,
            ]

            warm_pool = _fake_warm_pool()
            sub_q = _server._SIDEBAR_SSE_HUB.subscribe()
            try:
                with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                     mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                     mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                     mock.patch.object(_server, "DEMO_MODE", False), \
                     mock.patch.object(_server, "_WARM_POOL", warm_pool), \
                     mock.patch.object(_server, "_new_run_id", return_value=new_run), \
                     mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                     mock.patch.object(_council, "ALPHAS_PATH", alphas_path), \
                     mock.patch.object(_projects, "PROJECTS_PATH", proj_path):

                    res = _server._rotate_harness_thread(
                        old_run,
                        reason="compaction_limit",
                        sessions=all_sessions,
                        trigger_recall=False,
                    )

                    self.assertTrue(res["ok"])
                    self.assertTrue(res["rotated"])
                    self.assertFalse(res["already_rotated"])
                    self.assertEqual(res["old_id"], old_id)
                    self.assertEqual(res["new_id"], new_id)
                    self.assertEqual(res["shift_number"], 2)
                    self.assertEqual(res["archived_children_count"], 5)
                    self.assertEqual(res["display_title"], "Bram · Hearthworks Custom")
                    warm_pool.stop.assert_called_once_with(old_id)

                    # Verify new meta.json on disk
                    new_meta_path = runs_dir / f"{new_run}.meta.json"
                    new_events_path = runs_dir / f"{new_run}.events.jsonl"
                    self.assertTrue(new_meta_path.is_file())
                    self.assertTrue(new_events_path.is_file())
                    new_disk = json.loads(new_meta_path.read_text(encoding="utf-8"))
                    self.assertEqual(new_disk["status"], "done")
                    self.assertEqual(new_disk["shift_number"], 2)
                    self.assertEqual(new_disk["rotated_from"], old_id)
                    self.assertEqual(new_disk["compaction_count"], 0)
                    self.assertIsNone(new_disk["session_id"])
                    self.assertIsNone(new_disk["agy_conversation_id"])
                    self.assertIn(old_id, new_disk["pending_compaction_summary"])
                    self.assertIn("Recall", new_disk["pending_compaction_summary"])
                    for field in ("label", "role", "pack_id", "alpha_id", "parent_id", "parent_session_id",
                                  "model", "effort", "cwd", "project_id", "permission_mode", "sender"):
                        self.assertEqual(new_disk[field], old_meta[field], msg=f"mismatch on {field}")

                    # Verify harness_rotation events in BOTH threads
                    new_ev_lines = [json.loads(ln) for ln in new_events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    self.assertEqual(len(new_ev_lines), 1)
                    self.assertEqual(new_ev_lines[0]["type"], "harness_rotation")
                    self.assertEqual(new_ev_lines[0]["direction"], "started")
                    self.assertEqual(new_ev_lines[0]["from_id"], old_id)
                    self.assertEqual(new_ev_lines[0]["to_id"], new_id)
                    self.assertEqual(new_ev_lines[0]["shift_number"], 2)
                    self.assertEqual(new_ev_lines[0]["archived_children_count"], 5)
                    self.assertIn("summary", new_ev_lines[0])

                    old_ev_lines = [json.loads(ln) for ln in old_events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    retired_ev = old_ev_lines[-1]
                    self.assertEqual(retired_ev["type"], "harness_rotation")
                    self.assertEqual(retired_ev["direction"], "retired")
                    self.assertEqual(retired_ev["from_id"], old_id)
                    self.assertEqual(retired_ev["to_id"], new_id)
                    self.assertEqual(retired_ev["archived_children_count"], 5)

                    # Verify old meta updated atomically
                    old_disk = json.loads(old_meta_path.read_text(encoding="utf-8"))
                    self.assertEqual(old_disk["rotated_to"], new_id)
                    self.assertEqual(old_disk["rotation_reason"], "compaction_limit")
                    self.assertTrue(old_disk["rotated_at"])

                    # Verify cascade archive + pin + custom title transfer in wolfeden.json
                    saved_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    archived = set(saved_cfg["archived_ids"])
                    self.assertIn(old_id, archived)
                    self.assertIn("claude:11111111-1111-4111-8111-111111111111", archived)
                    for child in children:
                        self.assertIn(child["id"], archived)
                        self.assertIn(child["alias_ids"][0], archived)
                    self.assertNotIn(old_id, saved_cfg["pinned_ids"])
                    self.assertIn(new_id, saved_cfg["pinned_ids"])
                    self.assertEqual(saved_cfg["custom_titles"][new_id], "Bram · Hearthworks Custom")

                    # Verify Alpha roster updated
                    saved_alphas = json.loads(alphas_path.read_text(encoding="utf-8"))
                    self.assertEqual(saved_alphas[0]["thread_id"], new_id)
                    self.assertEqual(saved_alphas[1]["thread_id"], "harness:other")

                    # Verify SSE events published ("prefs" and "thread_rotated")
                    events_seen = []
                    while True:
                        try:
                            events_seen.append(sub_q.get_nowait())
                        except queue.Empty:
                            break
                    ev_names = [e[0] for e in events_seen]
                    self.assertIn("prefs", ev_names)
                    self.assertIn("thread_rotated", ev_names)
                    rot_ev = [e[1] for e in events_seen if e[0] == "thread_rotated"][-1]
                    self.assertEqual(rot_ev["old_id"], old_id)
                    self.assertEqual(rot_ev["new_id"], new_id)
                    self.assertEqual(rot_ev["display_title"], "Bram · Hearthworks Custom")
                    self.assertEqual(rot_ev["shift_number"], 2)
                    self.assertEqual(rot_ev["archived_children_count"], 5)

                    # Idempotency: 2nd rotation call is a safe no-op with zero new files / SSE events
                    res2 = _server._rotate_harness_thread(
                        old_run,
                        reason="compaction_limit",
                        sessions=all_sessions,
                        trigger_recall=False,
                    )
                    self.assertTrue(res2["ok"])
                    self.assertFalse(res2["rotated"])
                    self.assertTrue(res2["already_rotated"])
                    self.assertEqual(res2["new_id"], new_id)
                    self.assertEqual(len(list(runs_dir.glob("*.meta.json"))), 2)
                    with self.assertRaises(queue.Empty):
                        sub_q.get_nowait()
            finally:
                _server._SIDEBAR_SSE_HUB.unsubscribe(sub_q)

    def test_rotation_skips_for_demo_running_running_child_and_pup(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            run_id = "run-skip-01"
            _write_harness_session(runs_dir, run_id, {
                "run_id": run_id, "label": "Beta", "role": "beta", "status": "done", "cwd": tmp, "compaction_count": 3,
            })
            pup_id = "run-pup-01"
            _write_harness_session(runs_dir, pup_id, {
                "run_id": pup_id, "label": "Pup", "role": "pup", "status": "done", "cwd": tmp, "compaction_count": 3,
            })

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")):

                with mock.patch.object(_server, "DEMO_MODE", True):
                    self.assertEqual(_server._rotate_harness_thread(run_id, sessions=[], trigger_recall=False)["skipped"], "demo_mode")

                with mock.patch.object(_server, "DEMO_MODE", False):
                    with mock.patch.object(_server, "_WARM_POOL", _fake_warm_pool(busy_ids={f"harness:{run_id}"})):
                        self.assertEqual(_server._rotate_harness_thread(run_id, sessions=[], trigger_recall=False)["skipped"], "running")

                    with mock.patch.object(_server, "_WARM_POOL", _fake_warm_pool()):
                        self.assertEqual(_server._rotate_harness_thread(pup_id, sessions=[], trigger_recall=False)["skipped"], "ineligible_role")
                        running_kids = [_make_child(1, f"harness:{run_id}", status="running")]
                        self.assertEqual(
                            _server._rotate_harness_thread(run_id, sessions=running_kids, trigger_recall=False)["skipped"],
                            "running_children",
                        )

    def test_recall_indexing_triggered_in_background(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            run_id = "run-recall-01"
            _write_harness_session(runs_dir, run_id, {
                "run_id": run_id, "label": "Beta Recall", "role": "beta", "status": "done", "cwd": tmp, "compaction_count": 2,
            }, [_assistant_event("m1", 10_000, 100, text="Important finding")])

            indexed_ev = threading.Event()
            indexed_ids = []
            fake_idx = mock.MagicMock()

            def _record_index(meta, items, force=False):
                indexed_ids.append(meta.get("id"))
                indexed_ev.set()
                return True

            fake_idx.index_session.side_effect = _record_index

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "DEMO_MODE", False), \
                 mock.patch.object(_server, "_WARM_POOL", _fake_warm_pool()), \
                 mock.patch.object(_server, "_new_run_id", return_value="run-recall-02"), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                 mock.patch.object(_server, "_get_recall_index", return_value=fake_idx), \
                 mock.patch.object(_projects, "load_projects_state", return_value={"projects": [], "thread_projects": {}}):

                res = _server._rotate_harness_thread(run_id, sessions=[], trigger_recall=True)
                self.assertTrue(res["rotated"])
                self.assertTrue(indexed_ev.wait(timeout=3.0), "Recall indexer background thread did not run")
                self.assertIn(f"harness:{run_id}", indexed_ids)

    def test_unparented_fallback_nested_sibling_not_counted_or_archived(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            alpha_run = "run-alpha-01"
            alpha_id = f"harness:{alpha_run}"
            real_child_run = "run-real-pup-01"
            unparented_run = "run-sibling-beta-01"

            _write_harness_session(runs_dir, alpha_run, {
                "run_id": alpha_run, "label": "Sara", "role": "alpha",
                "model": "claude-opus", "cwd": tmp, "status": "done", "compaction_count": 2,
            })
            _write_harness_session(runs_dir, real_child_run, {
                "run_id": real_child_run, "label": "Explicit Pup", "role": "pup",
                "model": "deepseek", "cwd": tmp, "status": "done",
                "parent_id": alpha_id,
            })
            # Unparented Beta on disk: _list_sessions() will fallback-nest it under alpha_id for display
            _write_harness_session(runs_dir, unparented_run, {
                "run_id": unparented_run, "label": "Unrelated · Beta", "role": "beta",
                "model": "claude-opus", "cwd": tmp, "status": "done",
                "parent_id": None, "parent_session_id": None,
            })

            warm_pool = _fake_warm_pool()
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "DEMO_MODE", False), \
                 mock.patch.object(_server, "_WARM_POOL", warm_pool), \
                 mock.patch.object(_server, "_new_run_id", return_value="run-alpha-02"), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                 mock.patch.object(_server, "_list_claude_sessions", return_value=[]), \
                 mock.patch.object(_agy_store, "list_antigravity_sessions", return_value=[]), \
                 mock.patch.object(_council, "list_alphas", return_value=[]), \
                 mock.patch.object(_projects, "load_projects_state", return_value={"projects": [], "thread_projects": {}}):

                sessions = _server._list_sessions()
                by_id = {s["id"]: s for s in sessions}
                # Confirm _list_sessions() did fallback-nest the unparented sibling under alpha_id
                self.assertEqual(by_id[f"harness:{unparented_run}"]["parent_id"], alpha_id)
                self.assertTrue(by_id[f"harness:{unparented_run}"].get("parent_is_fallback"))

                # inspect_direct_children must count ONLY the explicit child Pup
                running, non_running = _tr.inspect_direct_children(alpha_id, sessions, srv=_server)
                self.assertEqual(running, [])
                self.assertEqual([c["id"] for c in non_running], [f"harness:{real_child_run}"])

                # Rotating alpha must archive alpha + explicit Pup, and NEVER the unparented sibling
                res = _server._rotate_harness_thread(alpha_run, reason="compaction_limit", trigger_recall=False)
                self.assertTrue(res["rotated"])
                self.assertEqual(res["archived_children_count"], 1)
                saved_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                archived = set(saved_cfg["archived_ids"])
                self.assertIn(alpha_id, archived)
                self.assertIn(f"harness:{real_child_run}", archived)
                self.assertNotIn(f"harness:{unparented_run}", archived)


class ReplyForwardingAndEscalationTests(unittest.TestCase):
    def _reply_patches(self, runs_dir, cfg_path, warm_pool):
        route_ok = {
            "transport": "claude_cli",
            "effective_model": "claude-opus",
            "resolved_route": "claude-opus",
            "billing_source": "claude_sub",
            "billing_label": "Claude Pro/Max",
            "fallback_level": 0,
            "warning": "",
            "blocked": False,
            "requires_confirmation": False,
        }
        return [
            mock.patch.object(_server, "RUNS_DIR", runs_dir),
            mock.patch.object(_server, "EXTRA_RUNS_DIRS", []),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path),
            mock.patch.object(_server, "DEMO_MODE", False),
            mock.patch.object(_server, "_WARM_POOL", warm_pool),
            mock.patch.object(_server, "_git_branch_for", return_value=(None, "")),
            mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None),
            mock.patch.object(_server, "_compute_spend_guard", return_value={"effective_low_spend": False, "maintenance_mode": False, "failover_policy": {}}),
            mock.patch.object(_providers, "resolve_execution_route", return_value=route_ok),
            mock.patch.object(_server, "_list_claude_sessions", return_value=[]),
            mock.patch.object(_agy_store, "list_antigravity_sessions", return_value=[]),
            mock.patch.object(_council, "list_alphas", return_value=[]),
            mock.patch.object(_projects, "load_projects_state", return_value={"projects": [], "thread_projects": {}}),
            mock.patch.object(_tr, "_trigger_recall_index", return_value=None),
        ]

    def test_pre_reply_rotates_on_compaction_limit_and_returns_rotated_to(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            old_run = "run-rep-01"
            new_run = "run-rep-02"
            _write_harness_session(runs_dir, old_run, {
                "run_id": old_run, "label": "Bram · Hearthworks", "role": "beta",
                "model": "claude-opus", "cwd": tmp, "status": "done", "compaction_count": 2,
            }, [_assistant_event("m1", 80_000, 500, text="Ready for next task.")])

            warm_pool = _fake_warm_pool()
            patches = self._reply_patches(runs_dir, cfg_path, warm_pool) + [
                mock.patch.object(_server, "_new_run_id", return_value=new_run),
            ]
            for p in patches:
                p.start()
            try:
                h = _FakeHandler()
                h._post_reply(f"harness:{old_run}", {"message": "Ship the feature!"})
                status, body = h.responses[-1]
                self.assertEqual(status, 202)
                self.assertEqual(body["id"], f"harness:{new_run}")
                self.assertEqual(body["run_id"], new_run)
                self.assertEqual(body["rotated_from"], f"harness:{old_run}")
                self.assertEqual(body["rotated_to"], f"harness:{new_run}")
                self.assertIn("2 compactions", body["rotation_reason"])

                warm_pool.send_message.assert_called_once()
                call_kw = warm_pool.send_message.call_args.kwargs
                self.assertEqual(call_kw["run_id"], new_run)
                self.assertIn("fresh shift automatically rotated", call_kw["prompt_text"])
                self.assertIn("Ship the feature!", call_kw["prompt_text"])
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_pre_reply_forwards_already_rotated_chain_and_guards_cycles(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            _write_harness_session(runs_dir, "shift-a", {
                "run_id": "shift-a", "label": "Sara", "role": "alpha", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:shift-b", "rotation_reason_text": "2 compactions reached",
            })
            _write_harness_session(runs_dir, "shift-b", {
                "run_id": "shift-b", "label": "Sara", "role": "alpha", "model": "claude-opus",
                "cwd": tmp, "status": "done", "rotated_to": "harness:shift-c", "rotation_reason_text": "12 child threads accumulated",
            })
            _write_harness_session(runs_dir, "shift-c", {
                "run_id": "shift-c", "label": "Sara", "role": "alpha", "model": "claude-opus",
                "cwd": tmp, "status": "done", "compaction_count": 0, "shift_number": 3,
            })

            warm_pool = _fake_warm_pool()
            patches = self._reply_patches(runs_dir, cfg_path, warm_pool)
            for p in patches:
                p.start()
            try:
                h = _FakeHandler()
                # Default direct reply to an already-rotated shift must reject with 409 shift_rotated
                h._post_reply("harness:shift-a", {"message": "Blocked default reply"})
                status_rej, body_rej = h.responses[-1]
                self.assertEqual(status_rej, 409)
                self.assertFalse(body_rej["ok"])
                self.assertEqual(body_rej["code"], "shift_rotated")
                self.assertEqual(body_rej["rotated_to"], "harness:shift-b")
                self.assertEqual(body_rej["live_target_id"], "harness:shift-c")
                warm_pool.send_message.assert_not_called()

                # Explicit opt-in follow_rotation=True transparently forwards to the live leaf
                h._post_reply("harness:shift-a", {"message": "Follow the chain", "follow_rotation": True})
                status, body = h.responses[-1]
                self.assertEqual(status, 202)
                self.assertEqual(body["id"], "harness:shift-c")
                self.assertEqual(body["rotated_from"], "harness:shift-a")
                self.assertEqual(body["rotated_to"], "harness:shift-c")
                self.assertEqual(warm_pool.send_message.call_args.kwargs["run_id"], "shift-c")

                # Cycle safety on resolve_active_shift_target
                _write_harness_session(runs_dir, "cyc-1", {"run_id": "cyc-1", "rotated_to": "harness:cyc-2"})
                _write_harness_session(runs_dir, "cyc-2", {"run_id": "cyc-2", "rotated_to": "harness:cyc-1"})
                target, _, _ = _tr.resolve_active_shift_target("cyc-1", srv=_server)
                self.assertEqual(target, "cyc-2")
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_pre_reply_rotates_on_child_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            old_run = "run-kids-01"
            new_run = "run-kids-02"
            _write_harness_session(runs_dir, old_run, {
                "run_id": old_run, "label": "Rowan · Hearthworks", "role": "beta",
                "model": "claude-opus", "cwd": tmp, "status": "done", "compaction_count": 0,
            })
            for i in range(12):
                _write_harness_session(runs_dir, f"kid-{i:02d}", {
                    "run_id": f"kid-{i:02d}", "label": f"Pup {i}", "role": "pup",
                    "model": "deepseek", "cwd": tmp, "status": "done" if i % 2 == 0 else "failed",
                    "parent_id": f"harness:{old_run}",
                })

            warm_pool = _fake_warm_pool()
            patches = self._reply_patches(runs_dir, cfg_path, warm_pool) + [
                mock.patch.object(_server, "_new_run_id", return_value=new_run),
            ]
            for p in patches:
                p.start()
            try:
                h = _FakeHandler()
                h._post_reply(f"harness:{old_run}", {"message": "Next task"})
                status, body = h.responses[-1]
                self.assertEqual(status, 202)
                self.assertEqual(body["rotated_to"], f"harness:{new_run}")
                self.assertIn("12 child threads", body["rotation_reason"])
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_auto_compact_escalates_to_rotation_instead_of_compacting_third_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            old_run = "run-esc-01"
            new_run = "run-esc-02"
            _write_harness_session(runs_dir, old_run, {
                "run_id": old_run, "label": "Kestrel · Hearthworks", "role": "alpha",
                "model": "claude-opus", "cwd": tmp, "status": "done", "compaction_count": 2,
            }, [_assistant_event("m-hi", 170_000, 2_000, text="Very full context")])

            warm_pool = _fake_warm_pool()
            m_compact = mock.MagicMock()
            patches = self._reply_patches(runs_dir, cfg_path, warm_pool) + [
                mock.patch.object(_server, "_new_run_id", return_value=new_run),
                # Bypass prepare_reply_rotation to specifically test the auto-compact escalation branch
                mock.patch.object(_tr, "prepare_reply_rotation", return_value=(old_run, None)),
                mock.patch.object(_server, "_compact_harness_session", m_compact),
            ]
            for p in patches:
                p.start()
            try:
                h = _FakeHandler()
                h._post_reply(f"harness:{old_run}", {"message": "Continue"})
                status, body = h.responses[-1]
                self.assertEqual(status, 202)
                m_compact.assert_not_called()
                self.assertFalse(body["auto_compacted"])
                self.assertEqual(body["rotated_to"], f"harness:{new_run}")
                self.assertEqual(body["id"], f"harness:{new_run}")
            finally:
                for p in reversed(patches):
                    p.stop()

    def test_post_turn_auto_rotate_on_child_limit_and_running_child_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            parent_run = "run-pt-01"
            new_run = "run-pt-02"
            _write_harness_session(runs_dir, parent_run, {
                "run_id": parent_run, "label": "Maren · Hearthworks", "role": "beta",
                "model": "claude-opus", "cwd": tmp, "status": "done", "compaction_count": 0,
            })
            for i in range(12):
                _write_harness_session(runs_dir, f"pt-kid-{i:02d}", {
                    "run_id": f"pt-kid-{i:02d}", "label": f"Pup {i}", "role": "pup",
                    "model": "deepseek", "cwd": tmp, "status": "done",
                    "parent_id": f"harness:{parent_run}",
                })

            warm_pool = _fake_warm_pool()
            patches = self._reply_patches(runs_dir, cfg_path, warm_pool) + [
                mock.patch.object(_server, "_new_run_id", return_value=new_run),
            ]
            for p in patches:
                p.start()
            try:
                # Add a running child first -> must NOT rotate
                _write_harness_session(runs_dir, "pt-kid-live", {
                    "run_id": "pt-kid-live", "label": "Live Pup", "role": "pup",
                    "model": "deepseek", "cwd": tmp, "status": "running", "pid": 999999,
                    "parent_id": f"harness:{parent_run}",
                })
                with mock.patch.object(_server, "_pid_alive", return_value=True):
                    self.assertIsNone(_tr.maybe_post_turn_auto_rotate(parent_run, srv=_server))

                # Mark the running child done -> now post-turn rotates cleanly
                _write_harness_session(runs_dir, "pt-kid-live", {
                    "run_id": "pt-kid-live", "label": "Live Pup", "role": "pup",
                    "model": "deepseek", "cwd": tmp, "status": "done",
                    "parent_id": f"harness:{parent_run}",
                })
                res = _tr.maybe_post_turn_auto_rotate(parent_run, srv=_server)
                self.assertIsNotNone(res)
                self.assertTrue(res["rotated"])
                self.assertEqual(res["reason"], "child_limit")
                self.assertEqual(res["new_id"], f"harness:{new_run}")
                self.assertEqual(res["archived_children_count"], 13)
            finally:
                for p in reversed(patches):
                    p.stop()


class EventNormalizationSseAndUiHygieneTests(unittest.TestCase):
    def test_rotation_event_normalization_and_context_reset(self):
        started_items = _server._normalize_harness_event({
            "type": "harness_rotation",
            "direction": "started",
            "timestamp": "2026-12-18T11:00:00Z",
            "from_id": "harness:old-1",
            "to_id": "harness:new-2",
            "shift_number": 2,
            "reason": "compaction_limit",
            "reason_text": "2 compactions reached",
            "archived_children_count": 7,
            "summary": "# Compacted Context\nHandoff",
        })
        self.assertEqual(len(started_items), 1)
        it = started_items[0]
        self.assertEqual(it["kind"], "rotation")
        self.assertEqual(it["direction"], "started")
        self.assertEqual(it["from_id"], "harness:old-1")
        self.assertEqual(it["to_id"], "harness:new-2")
        self.assertEqual(it["shift_number"], 2)
        self.assertEqual(it["reason"], "compaction_limit")
        self.assertEqual(it["reason_text"], "2 compactions reached")
        self.assertEqual(it["archived_children_count"], 7)
        self.assertIn("Handoff", it["summary"])

        retired_items = _server._normalize_harness_event({
            "type": "harness_rotation",
            "direction": "retired",
            "timestamp": "2026-12-18T11:00:00Z",
            "from_id": "harness:old-1",
            "to_id": "harness:new-2",
            "shift_number": 2,
            "reason": "child_limit",
            "reason_text": "12 child threads accumulated",
            "archived_children_count": 12,
        })
        self.assertEqual(retired_items[0]["kind"], "rotation")
        self.assertEqual(retired_items[0]["direction"], "retired")

        # Context token counter resets on harness_rotation started
        with tempfile.TemporaryDirectory() as tmp:
            ev_path = pathlib.Path(tmp) / "r.events.jsonl"
            lines = [
                json.dumps(_assistant_event("m1", 150_000, 1_000)),
                json.dumps({"type": "harness_rotation", "direction": "started", "timestamp": "2026-12-18T11:00:00Z"}),
            ]
            ev_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            self.assertEqual(_server._harness_context_tokens(ev_path), 0)

    def test_index_html_communicates_rotation_with_zero_manual_button(self):
        html_path = WOLFEDEN_DIR / "index.html"
        txt = html_path.read_text(encoding="utf-8")
        self.assertIn('item.kind === "rotation"', txt)
        self.assertIn('addEventListener("thread_rotated"', txt)
        self.assertIn("data.rotated_to", txt)
        self.assertIn("View archived shift", txt)
        self.assertIn("Open active shift", txt)
        # Zero manual rotate / fresh-shift button or session-rotate endpoint anywhere in UI
        # (without false-positiving on unrelated routes such as /api/lan-hub/rotate-token)
        self.assertNotIn("rotateThread", txt)
        self.assertNotIn("freshShiftBtn", txt)
        self.assertNotRegex(txt, r"/sessions/[^\"'\s]*/rotate\b")
        self.assertNotRegex(txt, r"/rotate(?![a-zA-Z0-9_-])")


if __name__ == "__main__":
    unittest.main()
