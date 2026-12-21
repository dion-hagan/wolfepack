"""Unit tests for seamless in-place auto-compaction, manual compact endpoint, and handoff/role preservation."""

import base64
import io
import json
import os
import pathlib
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
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


class _FakeHandler(_server.WolfeDenHandler):
    def __init__(self, path="", body_bytes=b"", headers=None):
        self.path = path
        if headers is not None:
            self.headers = dict(headers)
        else:
            self.headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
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


def _assistant_event(msg_id, input_tokens, output_tokens=500, timestamp=None, text="Working on it.", model="claude-opus"):
    ev = {
        "type": "assistant",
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
    if timestamp is not None:
        ev["timestamp"] = timestamp
    return ev


class ConfigAutoCompactTests(unittest.TestCase):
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
                 mock.patch.object(_providers, "load_profiles_state", return_value={"profiles": []}):

                ui_default = _server._get_ui_config()
                self.assertTrue(ui_default["auto_compact_enabled"])
                self.assertEqual(ui_default["auto_compact_threshold_pct"], 65)

                cfg_path.write_text(json.dumps({"auto_compact_threshold_pct": 10}), encoding="utf-8")
                self.assertEqual(_server._get_ui_config()["auto_compact_threshold_pct"], 50)

                cfg_path.write_text(json.dumps({"auto_compact_threshold_pct": 99}), encoding="utf-8")
                self.assertEqual(_server._get_ui_config()["auto_compact_threshold_pct"], 95)

                cfg_path.write_text(json.dumps({"auto_compact_threshold_pct": "bad"}), encoding="utf-8")
                self.assertEqual(_server._get_ui_config()["auto_compact_threshold_pct"], 65)

                cfg_path.write_text(json.dumps({"auto_compact_threshold_pct": True}), encoding="utf-8")
                self.assertEqual(_server._get_ui_config()["auto_compact_threshold_pct"], 65)

                for bad_payload in (
                    {"auto_compact_enabled": "yes"},
                    {"auto_compact_threshold_pct": True},
                    {"auto_compact_threshold_pct": "abc"},
                    {"auto_compact_threshold_pct": 49},
                    {"auto_compact_threshold_pct": 96},
                ):
                    h = _FakeHandler()
                    h._post_config(bad_payload)
                    self.assertEqual(h.responses[-1][0], 400, msg=f"expected 400 for {bad_payload}")

                h_ok = _FakeHandler()
                h_ok._post_config({"auto_compact_enabled": False, "auto_compact_threshold_pct": 80})
                self.assertEqual(h_ok.responses[-1][0], 200)
                saved = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertFalse(saved["auto_compact_enabled"])
                self.assertEqual(saved["auto_compact_threshold_pct"], 80)

                ui_after = _server._get_ui_config()
                self.assertFalse(ui_after["auto_compact_enabled"])
                self.assertEqual(ui_after["auto_compact_threshold_pct"], 80)

    def test_config_sse_publish_auto_compact_and_low_spend_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            published = []

            def _record_publish(event_type, payload):
                published.append((event_type, dict(payload)))

            with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_list_sessions_readonly", return_value=[]), \
                 mock.patch.object(_server, "_get_ui_config_spend_guard", return_value={"daily_limit_usd": 40.0, "weekly_limit_usd": 200.0, "effective_low_spend": True}), \
                 mock.patch.object(_server, "_compute_workload_guard", return_value={}), \
                 mock.patch.object(_server, "_get_ngrok_status", return_value={"state": "stopped"}), \
                 mock.patch.object(_projects, "load_projects_state", return_value={"projects": [], "thread_projects": {}}), \
                 mock.patch.object(_projects, "enrich_projects", return_value=[]), \
                 mock.patch.object(_providers, "load_profiles_state", return_value={"profiles": []}), \
                 mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish", side_effect=_record_publish):

                # 1. Updating auto_compact_threshold_pct must not emit low_spend_mode (avoids clobbering auto-switch).
                h1 = _FakeHandler()
                h1._post_config({"auto_compact_threshold_pct": 70})
                self.assertEqual(h1.responses[-1][0], 200)
                cfg_events = [p for et, p in published if et == "config"]
                self.assertEqual(len(cfg_events), 1)
                self.assertEqual(cfg_events[-1]["auto_compact_threshold_pct"], 70)
                self.assertNotIn("low_spend_mode", cfg_events[-1])

                # 2. Corrupt threshold on disk still publishes safely via _auto_compact_config fallback (65).
                cfg_path.write_text(json.dumps({"auto_compact_threshold_pct": "corrupt"}), encoding="utf-8")
                h2 = _FakeHandler()
                h2._post_config({"auto_decide_cards": True})
                self.assertEqual(h2.responses[-1][0], 200)
                cfg_events = [p for et, p in published if et == "config"]
                self.assertEqual(len(cfg_events), 2)
                self.assertEqual(cfg_events[-1]["auto_compact_threshold_pct"], 65)
                self.assertTrue(cfg_events[-1]["auto_decide_cards"])

                # 3. Updating low_spend_mode publishes effective_low_spend (True from spend guard), not raw False.
                h3 = _FakeHandler()
                h3._post_config({"low_spend_mode": False})
                self.assertEqual(h3.responses[-1][0], 200)
                cfg_events = [p for et, p in published if et == "config"]
                self.assertEqual(len(cfg_events), 3)
                self.assertTrue(cfg_events[-1]["low_spend_mode"])


class ContextResetAndNormalizationTests(unittest.TestCase):
    def test_harness_context_tokens_and_enrich_reset_after_compaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-ctx-001"
            meta = {
                "run_id": run_id,
                "label": "Long thread",
                "model": "claude-opus",
                "cwd": tmp,
                "status": "done",
                "usage": {
                    "usage": {
                        "input_tokens": 420_000,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "output_tokens": 10_000,
                    },
                    "total_cost_usd": 3.5,
                },
            }
            events = [
                _assistant_event("m-agy", 160_000, 1_000, timestamp="2026-12-18T06:00:00Z", model="gemini-4-neon"),
                {"type": "harness_compaction", "timestamp": "2026-12-18T06:05:00Z", "trigger": "manual", "summary": "brief"},
            ]
            _, events_path = _write_harness_session(runs_dir, run_id, meta, events)

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")):
                self.assertIsNone(_server._harness_context_tokens(runs_dir / "missing.events.jsonl"))
                self.assertEqual(_server._harness_context_tokens(events_path), 0)

                enriched = _server._enrich_harness_entry(meta, run_id)
                self.assertEqual(enriched["stats"]["context_used_tokens"], 0)
                self.assertEqual(enriched["stats"]["context_pct"], 0.0)

                with events_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(_assistant_event("m-claude", 11_500, 500, timestamp=None, model="claude-opus")) + "\n")
                self.assertEqual(_server._harness_context_tokens(events_path), 12_000)

                enriched_after = _server._enrich_harness_entry(meta, run_id)
                self.assertEqual(enriched_after["stats"]["context_used_tokens"], 12_000)
                self.assertEqual(enriched_after["stats"]["context_pct"], 6.0)

                meta_pending = dict(meta, pending_compaction_summary="# Compacted Context\nFresh")
                enriched_pending = _server._enrich_harness_entry(meta_pending, run_id)
                self.assertTrue(enriched_pending["has_pending_compaction"])
                self.assertEqual(enriched_pending["stats"]["context_used_tokens"], 0)
                self.assertEqual(enriched_pending["stats"]["context_pct"], 0.0)

    def test_normalization_of_harness_and_native_claude_compaction(self):
        harness_items = _server._normalize_harness_event({
            "type": "harness_compaction",
            "timestamp": "2026-12-18T06:10:00Z",
            "trigger": "auto",
            "prev_session_id": "11111111-1111-1111-1111-111111111111",
            "prev_context_pct": 78.4,
            "prev_tokens": 156_800,
            "prev_window": 200_000,
            "compaction_count": 2,
            "summary": "# Compacted Context\nKeep fixing tests",
        })
        self.assertEqual(len(harness_items), 1)
        item = harness_items[0]
        self.assertEqual(item["kind"], "compaction")
        self.assertEqual(item["trigger"], "auto")
        self.assertEqual(item["prev_tokens"], 156_800)
        self.assertEqual(item["prev_window"], 200_000)
        self.assertEqual(item["prev_context_pct"], 78.4)
        self.assertEqual(item["prev_session_id"], "11111111-1111-1111-1111-111111111111")
        self.assertEqual(item["compaction_count"], 2)
        self.assertIn("Keep fixing tests", item["summary"])

        native_items = _server._normalize_claude_line({
            "type": "system",
            "subtype": "compact_boundary",
            "timestamp": "2026-12-18T06:11:00Z",
            "sessionId": "22222222-2222-2222-2222-222222222222",
            "content": "Conversation compacted",
        })
        self.assertEqual(len(native_items), 1)
        self.assertEqual(native_items[0]["kind"], "compaction")
        self.assertEqual(native_items[0]["trigger"], "native")
        self.assertEqual(native_items[0]["prev_session_id"], "22222222-2222-2222-2222-222222222222")
        self.assertEqual(native_items[0]["summary"], "Conversation compacted")

        native_default = _server._normalize_claude_line({
            "type": "system",
            "subtype": "compact_boundary",
            "timestamp": "2026-12-18T06:12:00Z",
        })
        self.assertEqual(native_default[0]["kind"], "compaction")
        self.assertIn("Claude Code compacted", native_default[0]["summary"])

    def test_mixed_timestamped_and_untimestamped_uses_file_order_and_large_post_compaction_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-order-001"
            meta = {
                "run_id": run_id,
                "label": "Mixed Transports",
                "model": "claude-opus",
                "cwd": tmp,
                "status": "done",
                "compaction_count": 1,
                "usage": {
                    "usage": {
                        "input_tokens": 600_000,
                        "cache_creation_input_tokens": 0,
                        "cache_read_input_tokens": 0,
                        "output_tokens": 20_000,
                    },
                },
            }
            # Timestamped agy_cli turn followed by untimestamped Claude CLI turn in the SAME window
            events = [
                _assistant_event("m-agy", 140_000, 1_000, timestamp="2026-12-18T06:00:00Z", model="gemini-4-neon"),
                _assistant_event("m-claude", 15_000, 500, timestamp=None, model="claude-opus"),
            ]
            _, events_path = _write_harness_session(runs_dir, run_id, meta, events)
            self.assertEqual(_server._harness_context_tokens(events_path), 15_500)

            # Now append a compaction boundary followed by >600 KB of tool output (exceeds 64 KB and 512 KB tails)
            with events_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps({"type": "harness_compaction", "timestamp": "2026-12-18T06:05:00Z", "trigger": "manual", "summary": "brief"}) + "\n")
                big_chunk = "x" * 20_000
                for i in range(32):
                    fh.write(json.dumps({"type": "harness_stderr", "timestamp": "2026-12-18T06:06:00Z", "text": f"log-{i}:{big_chunk}"}) + "\n")

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")):
                self.assertIsNone(_server._harness_context_tokens(events_path))
                enriched = _server._enrich_harness_entry(meta, run_id)
                # Must NOT fall back to cumulative 620k raw_u when compaction_count > 0!
                self.assertEqual(enriched["stats"]["context_used_tokens"], 0)
                self.assertEqual(enriched["stats"]["context_pct"], 0.0)

    def test_native_claude_scan_resets_context_pct_on_compact_boundary_and_exposes_uniform_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = pathlib.Path(tmp) / "proj-a"
            proj_dir.mkdir(parents=True, exist_ok=True)
            tpath = proj_dir / "44444444-4444-4444-8444-444444444444.jsonl"
            lines = [
                {"type": "user", "sessionId": "44444444-4444-4444-8444-444444444444", "cwd": tmp, "timestamp": "2026-12-18T06:00:00Z", "message": {"role": "user", "content": "Hello"}},
                _assistant_event("m-pre", 150_000, 1_000, timestamp="2026-12-18T06:01:00Z", model="claude-opus-4-6"),
                {"type": "system", "subtype": "compact_boundary", "sessionId": "44444444-4444-4444-8444-444444444444", "timestamp": "2026-12-18T06:02:00Z", "content": "Compacted"},
            ]
            tpath.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8", newline="\n")

            with mock.patch.object(_server, "_scan_cache", {}), \
                 mock.patch.object(_server, "_transcript_rel", return_value=("proj-a/44444444-4444-4444-8444-444444444444.jsonl", "primary")), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")):
                entry, usage_events = _server._scan_claude_file_with_events(tpath)
                self.assertIsNotNone(entry)
                self.assertEqual(entry["compaction_count"], 1)
                self.assertEqual(entry["last_compacted_at"], "2026-12-18T06:02:00.000Z")
                self.assertFalse(entry["has_pending_compaction"])
                self.assertEqual(entry["stats"]["context_used_tokens"], 0)
                self.assertEqual(entry["stats"]["context_pct"], 0.0)
                # Lifetime usage preserved for /api/usage
                self.assertEqual(len(usage_events), 1)

                # Subsequent post-compaction assistant turn tracks fresh context
                with tpath.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(_assistant_event("m-post", 9_500, 500, timestamp="2026-12-18T06:03:00Z", model="claude-opus-4-6")) + "\n")
                entry2, usage_events2 = _server._scan_claude_file_with_events(tpath)
                self.assertEqual(entry2["stats"]["context_used_tokens"], 10_000)
                self.assertEqual(entry2["stats"]["context_pct"], 5.0)
                self.assertEqual(len(usage_events2), 2)

            # Antigravity entry also exposes uniform compaction fields
            agy_stat = tpath.stat()
            agy_entry = _agy_store._build_session_dict(
                {"conv_id": "conv-1", "model": "antigravity-pro", "label": "Neon", "last_status": "done", "started_at": "2026-12-18T06:00:00Z", "updated_at": "2026-12-18T06:01:00Z", "cwd": tmp, "stats": {}},
                agy_stat,
            )
            self.assertEqual(agy_entry["compaction_count"], 0)
            self.assertIsNone(agy_entry["last_compacted_at"])
            self.assertFalse(agy_entry["has_pending_compaction"])


class CompactHarnessSessionTests(unittest.TestCase):
    def test_in_place_compact_preserves_identity_scrollback_and_multi_compaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-kestrel-01"
            sid1 = "11111111-1111-4111-8111-111111111111"
            agy1 = "22222222-2222-4222-8222-222222222222"
            sid2 = "33333333-3333-4333-8333-333333333333"
            meta = {
                "run_id": run_id,
                "label": "Kestrel · Hearthworks",
                "role": "alpha",
                "model": "claude-opus",
                "cwd": tmp,
                "parent_id": None,
                "parent_session_id": None,
                "pack_id": "claude",
                "status": "done",
                "session_id": sid1,
                "agy_conversation_id": agy1,
            }
            events = [
                {"type": "harness_user", "timestamp": "2026-12-18T06:00:00Z", "sender": "user", "text": "Fix the auto-compact flow."},
                _assistant_event("m1", 159_500, 500, timestamp="2026-12-18T06:01:00Z", text="Investigated server.py and found the context reset trap."),
            ]
            meta_path, events_path = _write_harness_session(runs_dir, run_id, meta, events)

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "bram/auto-compact")), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                 mock.patch.object(_server._WARM_POOL, "stop") as m_stop:
                res1 = _server._compact_harness_session(run_id, trigger="manual", note="Keep server.py clean")

                self.assertTrue(res1["ok"])
                self.assertEqual(res1["id"], "harness:" + run_id)
                self.assertEqual(res1["mode"], "in_place")
                self.assertEqual(res1["compaction_count"], 1)
                self.assertEqual(res1["prev_tokens"], 160_000)
                self.assertEqual(res1["prev_context_pct"], 80.0)
                self.assertTrue(res1["meta"]["has_pending_compaction"])
                self.assertEqual(res1["meta"]["stats"]["context_used_tokens"], 0)
                m_stop.assert_called_once_with("harness:" + run_id)

                disk1 = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertEqual(disk1["run_id"], run_id)
                self.assertEqual(disk1["role"], "alpha")
                self.assertEqual(disk1["label"], "Kestrel · Hearthworks")
                self.assertEqual(disk1["pack_id"], "claude")
                self.assertIsNone(disk1["session_id"])
                self.assertIsNone(disk1["agy_conversation_id"])
                self.assertEqual(disk1["prior_session_ids"], [sid1, agy1])
                self.assertEqual(disk1["compaction_count"], 1)
                self.assertTrue(disk1["last_compacted_at"])
                self.assertIn("Keep server.py clean", disk1["pending_compaction_summary"])
                self.assertIn("Fix the auto-compact flow.", disk1["pending_compaction_summary"])

                # Scrollback preserved + compaction event appended
                raw_lines = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(raw_lines), 3)
                self.assertEqual(raw_lines[0]["type"], "harness_user")
                self.assertEqual(raw_lines[2]["type"], "harness_compaction")
                self.assertEqual(raw_lines[2]["prev_tokens"], 160_000)

                # Simulate a second session turn then second compaction (multi-compaction carryover)
                disk1["session_id"] = sid2
                disk1["pending_compaction_summary"] = None
                meta_path.write_text(json.dumps(disk1, indent=2) + "\n", encoding="utf-8")
                with events_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps({"type": "harness_user", "timestamp": "2026-12-18T06:06:00Z", "sender": "user", "text": "Now add unit tests."}) + "\n")
                    fh.write(json.dumps(_assistant_event("m2", 149_500, 500, timestamp="2026-12-18T06:07:00Z", text="Added comprehensive tests.")) + "\n")

                res2 = _server._compact_harness_session(run_id, trigger="auto")
                self.assertEqual(res2["compaction_count"], 2)
                self.assertIn("## Prior Compaction Summary", res2["summary"])
                self.assertIn("Now add unit tests.", res2["summary"])
                self.assertIn("Added comprehensive tests.", res2["summary"])
                disk2 = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertEqual(disk2["prior_session_ids"], [sid1, agy1, sid2])

    def test_rejects_mid_turn_compaction_when_busy_or_running_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-busy-01"
            meta = {"run_id": run_id, "label": "Busy", "model": "claude-opus", "cwd": tmp, "status": "running", "pid": 99999}
            _write_harness_session(runs_dir, run_id, meta, [])

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []):
                with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
                    with self.assertRaises(RuntimeError):
                        _server._compact_harness_session(run_id)

                with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                     mock.patch.object(_server, "_pid_alive", return_value=True):
                    with self.assertRaises(RuntimeError):
                        _server._compact_harness_session(run_id)

                # Stale process (pid dead) should be compactable cleanly
                with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                     mock.patch.object(_server, "_pid_alive", return_value=False), \
                     mock.patch.object(_server._WARM_POOL, "stop"):
                    res = _server._compact_harness_session(run_id)
                    self.assertTrue(res["ok"])


class PostReplyAutoCompactTests(unittest.TestCase):
    def _make_route(self, transport="claude_cli", model="claude-opus", blocked=False, requires_confirmation=False):
        return {
            "effective_model": model,
            "resolved_route": model,
            "transport": transport,
            "billing_source": "subscription",
            "billing_label": "Plan",
            "fallback_level": 0,
            "warning": "",
            "blocked": blocked,
            "reason": "Blocked by policy" if blocked else "",
            "requires_confirmation": requires_confirmation,
        }

    def test_auto_compacts_at_threshold_sends_display_text_and_clears_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-auto-01"
            old_sid = "11111111-1111-4111-8111-111111111111"
            meta = {
                "run_id": run_id,
                "label": "Auto Thread",
                "role": "alpha",
                "model": "claude-opus",
                "cwd": tmp,
                "status": "done",
                "session_id": old_sid,
            }
            events = [
                {"type": "harness_user", "timestamp": "2026-12-18T06:00:00Z", "sender": "user", "text": "Initial prompt"},
                _assistant_event("m1", 159_500, 500, timestamp="2026-12-18T06:01:00Z", text="80% context used now."),
            ]
            meta_path, _ = _write_harness_session(runs_dir, run_id, meta, events)
            handler = _FakeHandler()

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_read_wolfeden_config", return_value={"auto_compact_enabled": True, "auto_compact_threshold_pct": 75, "warm_sessions_enabled": True}), \
                 mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value=self._make_route()), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                 mock.patch.object(_server._WARM_POOL, "stop") as m_stop, \
                 mock.patch.object(_server._WARM_POOL, "send_message") as m_send, \
                 mock.patch.object(_server, "_launch_worker") as m_launch:
                handler._post_reply("harness:" + run_id, {"message": "Keep going!"})

                status, body = handler.responses[-1]
                self.assertEqual(status, 202)
                self.assertTrue(body["auto_compacted"])
                self.assertTrue(body["warm"])
                m_launch.assert_not_called()
                self.assertGreaterEqual(m_stop.call_count, 1)
                m_send.assert_called_once()
                kw = m_send.call_args.kwargs
                self.assertTrue(kw["new_session"])
                self.assertNotEqual(kw["session_id"], old_sid)
                self.assertEqual(kw["display_text"], "Keep going!")
                self.assertIn("compacted in place", kw["prompt_text"])
                self.assertIn("Initial prompt", kw["prompt_text"])
                self.assertIn("User message:\nKeep going!", kw["prompt_text"])

                disk = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertIsNone(disk["pending_compaction_summary"])
                self.assertEqual(disk["compaction_count"], 1)
                self.assertIn(old_sid, disk["prior_session_ids"])

    def test_does_not_auto_compact_when_disabled_or_below_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-noauto-01"
            old_sid = "11111111-1111-4111-8111-111111111111"
            meta = {"run_id": run_id, "label": "T", "model": "claude-opus", "cwd": tmp, "status": "done", "session_id": old_sid}
            events = [_assistant_event("m1", 159_500, 500, timestamp="2026-12-18T06:01:00Z")]
            _write_harness_session(runs_dir, run_id, meta, events)

            for cfg_override in (
                {"auto_compact_enabled": False, "auto_compact_threshold_pct": 75, "warm_sessions_enabled": True},
                {"auto_compact_enabled": True, "auto_compact_threshold_pct": 90, "warm_sessions_enabled": True},
            ):
                handler = _FakeHandler()
                with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                     mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                     mock.patch.object(_server, "_read_wolfeden_config", return_value=cfg_override), \
                     mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                     mock.patch.object(_providers, "resolve_execution_route", return_value=self._make_route()), \
                     mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                     mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                     mock.patch.object(_server._WARM_POOL, "send_message") as m_send:
                    handler._post_reply("harness:" + run_id, {"message": "Normal reply"})
                    status, body = handler.responses[-1]
                    self.assertEqual(status, 202)
                    self.assertFalse(body["auto_compacted"])
                    kw = m_send.call_args.kwargs
                    self.assertFalse(kw["new_session"])
                    self.assertEqual(kw["session_id"], old_sid)
                    self.assertEqual(kw["prompt_text"], "Normal reply")

    def test_cold_path_safety_and_preserves_brief_on_dispatch_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-cold-01"
            meta = {
                "run_id": run_id,
                "label": "Cold Rotated",
                "model": "claude-opus",
                "cwd": tmp,
                "status": "done",
                "session_id": None,
                "prior_session_ids": ["11111111-1111-4111-8111-111111111111"],
                "pending_compaction_summary": "# Compacted Context\nKeep this brief!",
            }
            meta_path, _ = _write_harness_session(runs_dir, run_id, meta, [])

            # When warm_sessions_enabled is False, MUST still use _WARM_POOL (never _launch_worker with empty resume!)
            h1 = _FakeHandler()
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": False}), \
                 mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value=self._make_route()), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                 mock.patch.object(_server._WARM_POOL, "stop"), \
                 mock.patch.object(_server._WARM_POOL, "send_message", side_effect=OSError("spawn failed")) as m_send, \
                 mock.patch.object(_server, "_launch_worker") as m_launch:
                h1._post_reply("harness:" + run_id, {"message": "Retry me"})
                self.assertEqual(h1.responses[-1][0], 500)
                m_send.assert_called_once()
                m_launch.assert_not_called()
                # Pending brief MUST still be intact on disk after failed dispatch!
                disk = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertEqual(disk["pending_compaction_summary"], "# Compacted Context\nKeep this brief!")

            # Now succeed with warm_sessions_enabled=False -> still uses _WARM_POOL cleanly and clears brief
            h2 = _FakeHandler()
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": False}), \
                 mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value=self._make_route()), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                 mock.patch.object(_server._WARM_POOL, "stop"), \
                 mock.patch.object(_server._WARM_POOL, "send_message") as m_send2, \
                 mock.patch.object(_server, "_launch_worker") as m_launch2:
                h2._post_reply("harness:" + run_id, {"message": "Retry succeeded"})
                self.assertEqual(h2.responses[-1][0], 202)
                self.assertFalse(h2.responses[-1][1]["warm"])
                m_launch2.assert_not_called()
                self.assertTrue(m_send2.call_args.kwargs["new_session"])
                self.assertTrue(m_send2.call_args.kwargs["auto_close_after_turn"])
                self.assertTrue(m_send2.call_args.kwargs["clear_pending_compaction"])
                self.assertEqual(m_send2.call_args.kwargs["display_text"], "Retry succeeded")
                disk2 = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertIsNone(disk2["pending_compaction_summary"])

            # Subsequent cold reply with an existing valid session_id stops any lingering worker before _launch_worker
            disk_existing = json.loads(meta_path.read_text(encoding="utf-8"))
            disk_existing["session_id"] = "99999999-9999-4999-8999-999999999999"
            meta_path.write_text(json.dumps(disk_existing, indent=2) + "\n", encoding="utf-8")
            created_tmp_files = []
            real_write_temp = _server._write_temp_text

            def _track_temp(text):
                p = real_write_temp(text)
                created_tmp_files.append(p)
                return p

            h3 = _FakeHandler()
            try:
                with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                     mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                     mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": False}), \
                     mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                     mock.patch.object(_providers, "resolve_execution_route", return_value=self._make_route()), \
                     mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                     mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                     mock.patch.object(_server._WARM_POOL, "stop") as m_stop3, \
                     mock.patch.object(_server, "_write_temp_text", side_effect=_track_temp), \
                     mock.patch.object(_server, "_launch_worker") as m_launch3:
                    h3._post_reply("harness:" + run_id, {"message": "Second cold reply"})
                    self.assertEqual(h3.responses[-1][0], 202)
                    m_stop3.assert_called_once_with("harness:" + run_id)
                    m_launch3.assert_called_once()
                    self.assertEqual(m_launch3.call_args.kwargs["resume_session_id"], "99999999-9999-4999-8999-999999999999")
            finally:
                for p in created_tmp_files:
                    try:
                        os.unlink(p)
                    except OSError:
                        pass

    def test_agy_cli_auto_compact_and_error_preserves_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-agy-01"
            old_cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
            meta = {
                "run_id": run_id,
                "label": "Neon Alpha",
                "model": "antigravity-pro",
                "cwd": tmp,
                "status": "done",
                "agy_conversation_id": old_cid,
            }
            events = [_assistant_event("m1", 160_000, 0, timestamp="2026-12-18T06:00:00Z", model="gemini-4-neon")]
            meta_path, _ = _write_harness_session(runs_dir, run_id, meta, events)
            agy_route = self._make_route(transport="agy_cli", model="antigravity-pro")

            h_fail = _FakeHandler()
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_read_wolfeden_config", return_value={"auto_compact_enabled": True, "auto_compact_threshold_pct": 75}), \
                 mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value=agy_route), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                 mock.patch.object(_server._WARM_POOL, "stop"), \
                 mock.patch.object(_server, "_spawn_agy_run_thread", side_effect=OSError("agy missing")):
                h_fail._post_reply("harness:" + run_id, {"message": "Go Neon"})
                self.assertEqual(h_fail.responses[-1][0], 500)
                disk = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertTrue(disk["pending_compaction_summary"])
                self.assertIn(old_cid, disk["prior_session_ids"])

            h_ok = _FakeHandler()
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_read_wolfeden_config", return_value={"auto_compact_enabled": True, "auto_compact_threshold_pct": 75}), \
                 mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value=agy_route), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                 mock.patch.object(_server._WARM_POOL, "stop"), \
                 mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy:
                h_ok._post_reply("harness:" + run_id, {"message": "Go Neon"})
                self.assertEqual(h_ok.responses[-1][0], 202)
                kw = m_agy.call_args.kwargs
                self.assertIsNone(kw["existing_conversation_id"])
                self.assertEqual(kw["display_text"], "Go Neon")
                self.assertIn("compacted in place", kw["prompt_text"])
                disk2 = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertIsNone(disk2["pending_compaction_summary"])

    def test_preflight_409_blocks_before_auto_compaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-preflight-01"
            old_sid = "11111111-1111-4111-8111-111111111111"
            meta = {"run_id": run_id, "label": "Blocked", "model": "claude-opus", "cwd": tmp, "status": "done", "session_id": old_sid}
            events = [_assistant_event("m1", 170_000, 500, timestamp="2026-12-18T06:00:00Z")]
            meta_path, events_path = _write_harness_session(runs_dir, run_id, meta, events)
            orig_meta = meta_path.read_text(encoding="utf-8")
            orig_events = events_path.read_text(encoding="utf-8")

            cases = [
                # 1) failover_blocked
                ({"failover_policy": {"active_failover": {"from_profile_id": "claude", "to_profile_name": "Neon", "exhausted": False}}}, self._make_route()),
                # 2) ROUTING_BLOCKED
                ({}, self._make_route(blocked=True)),
                # 3) API_FALLBACK_CONFIRM_REQUIRED
                ({}, self._make_route(requires_confirmation=True)),
            ]
            for sg, route in cases:
                h = _FakeHandler()
                with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                     mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                     mock.patch.object(_server, "_read_wolfeden_config", return_value={"auto_compact_enabled": True, "auto_compact_threshold_pct": 75}), \
                     mock.patch.object(_server, "_compute_spend_guard", return_value=sg), \
                     mock.patch.object(_providers, "resolve_execution_route", return_value=route), \
                     mock.patch.object(_server, "_git_branch_for", return_value=(None, "")):
                    h._post_reply("harness:" + run_id, {"message": "Try blocked reply"})
                    self.assertEqual(h.responses[-1][0], 409)
                    self.assertEqual(meta_path.read_text(encoding="utf-8"), orig_meta)
                    self.assertEqual(events_path.read_text(encoding="utf-8"), orig_events)


class WarmWorkerSafetyTests(unittest.TestCase):
    def test_update_harness_meta_preserves_prior_session_ids_and_send_turn_display_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-warm-01"
            sid1 = "11111111-1111-4111-8111-111111111111"
            sid2 = "22222222-2222-4222-8222-222222222222"
            meta_path, events_path = _write_harness_session(
                runs_dir,
                run_id,
                {"run_id": run_id, "session_id": sid1, "prior_session_ids": []},
                [],
            )

            with mock.patch.object(_server, "RUNS_DIR", runs_dir):
                worker = _server._WarmWorker(
                    session_key="harness:" + run_id,
                    source="harness",
                    session_id=sid2,
                    cwd=tmp,
                    model="claude-opus",
                    run_id=run_id,
                    new_session=True,
                )
                worker._update_harness_meta({"session_id": sid2})
                # Calling again with same sid2 must not duplicate
                worker._update_harness_meta({"session_id": sid2})
                disk = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertEqual(disk["session_id"], sid2)
                self.assertEqual(disk["prior_session_ids"], [sid1])

                fake_stdin = io.StringIO()
                fake_proc = mock.Mock()
                fake_proc.poll.return_value = None
                fake_proc.pid = 4242
                fake_proc.stdin = fake_stdin
                worker.proc = fake_proc

                worker.send_turn(
                    "Compacted summary...\n\nUser message:\nFix bug",
                    display_text="Fix bug",
                    clear_pending_compaction=True,
                )
                sent_line = json.loads(fake_stdin.getvalue().strip())
                self.assertIn("Compacted summary...", sent_line["message"]["content"])

                ev_lines = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(ev_lines[-1]["type"], "harness_user")
                self.assertEqual(ev_lines[-1]["text"], "Fix bug")

    def test_auto_close_after_turn_evicts_worker_and_closes_stdin_on_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-autoclose-01"
            _write_harness_session(runs_dir, run_id, {"run_id": run_id, "session_id": None, "pending_compaction_summary": "brief"}, [])

            pool = _server._WarmSessionPool()
            fake_stdin = mock.Mock()
            result_line = json.dumps({"type": "result", "is_error": False, "usage": {"input_tokens": 100}}) + "\n"
            fake_proc = mock.Mock()
            fake_proc.poll.return_value = 0
            fake_proc.pid = 5151
            fake_proc.stdin = fake_stdin
            fake_proc.stdout = [result_line]

            with mock.patch.object(_server, "RUNS_DIR", runs_dir):
                worker = _server._WarmWorker(
                    session_key="harness:" + run_id,
                    source="harness",
                    session_id="77777777-7777-4777-8777-777777777777",
                    cwd=tmp,
                    model="claude-opus",
                    run_id=run_id,
                    new_session=True,
                    auto_close_after_turn=True,
                    on_evict=lambda w: pool._evict_worker("harness:" + run_id, w),
                )
                worker.proc = fake_proc
                pool._workers["harness:" + run_id] = worker
                worker.busy = True
                worker._reader_loop()

                self.assertNotIn("harness:" + run_id, pool._workers)
                self.assertFalse(worker.busy)
                self.assertTrue(fake_stdin.close.called)

    def test_concurrent_atomic_meta_updates_preserve_all_keys_without_temp_leaks(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-concurrent-01"
            meta_path, _ = _write_harness_session(runs_dir, run_id, {"run_id": run_id, "counter": 0}, [])
            errors = []

            def _writer(idx):
                try:
                    for step in range(10):
                        _server._update_harness_meta_atomic(
                            meta_path,
                            lambda cur, i=idx, s=step: {"counter": int(cur.get("counter") or 0) + 1, f"k_{i}": s},
                            run_id=run_id,
                        )
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_writer, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            final = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(final["counter"], 60)
            for i in range(6):
                self.assertEqual(final[f"k_{i}"], 9)
            self.assertEqual(list(runs_dir.glob("*.tmp")), [])


class CompactEndpointTests(unittest.TestCase):
    def test_post_compact_routes_empty_body_harness_claude_antigravity_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            run_id = "run-ep-01"
            _write_harness_session(
                runs_dir,
                run_id,
                {"run_id": run_id, "label": "EP", "model": "claude-opus", "cwd": tmp, "status": "done", "session_id": "11111111-1111-4111-8111-111111111111"},
                [_assistant_event("m1", 100_000, 0, timestamp="2026-12-18T06:00:00Z")],
            )

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                 mock.patch.object(_server._WARM_POOL, "stop"):
                # Empty POST body works cleanly
                h_empty = _FakeHandler(
                    path="/api/sessions/harness:" + run_id + "/compact",
                    body_bytes=b"",
                    headers={
                        "Content-Length": "0",
                        _server.HUMAN_SESSION_HEADER: _server.get_human_session_token(),
                    },
                )
                h_empty._handle_post()
                self.assertEqual(h_empty.responses[-1][0], 200)
                self.assertEqual(h_empty.responses[-1][1]["mode"], "in_place")
                self.assertTrue(h_empty.responses[-1][1]["meta"]["has_pending_compaction"])

                # focus / summary aliases accepted
                h_focus = _FakeHandler(
                    path="/api/sessions/harness:" + run_id + "/compact",
                    body_bytes=json.dumps({"focus": "keep auth fix"}).encode("utf-8"),
                )
                h_focus._handle_post()
                self.assertEqual(h_focus.responses[-1][0], 200)
                self.assertIn("keep auth fix", h_focus.responses[-1][1]["summary"])

                h_sum = _FakeHandler(
                    path="/api/sessions/harness:" + run_id + "/compact",
                    body_bytes=json.dumps({"summary": "keep router fix"}).encode("utf-8"),
                )
                h_sum._handle_post()
                self.assertEqual(h_sum.responses[-1][0], 200)
                self.assertIn("keep router fix", h_sum.responses[-1][1]["summary"])

                # Over-long note rejected with 400
                h_long = _FakeHandler(
                    path="/api/sessions/harness:" + run_id + "/compact",
                    body_bytes=json.dumps({"note": "x" * 2001}).encode("utf-8"),
                )
                h_long._handle_post()
                self.assertEqual(h_long.responses[-1][0], 400)

                # Missing harness session -> 404
                h_404 = _FakeHandler(path="/api/sessions/harness:does-not-exist/compact")
                h_404._handle_post()
                self.assertEqual(h_404.responses[-1][0], 404)

            # Busy harness session -> 409
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
                h_busy = _FakeHandler(path="/api/sessions/harness:" + run_id + "/compact")
                h_busy._handle_post()
                self.assertEqual(h_busy.responses[-1][0], 409)

            # Antigravity -> 409
            h_agy = _FakeHandler(path="/api/sessions/antigravity:conv-123/compact")
            h_agy._handle_post()
            self.assertEqual(h_agy.responses[-1][0], 409)

            # Native Claude session -> 202 native_slash_compact (warm and cold fallback)
            claude_sid = "44444444-4444-4444-8444-444444444444"
            claude_enc = "claude:" + base64.urlsafe_b64encode(("proj/%s.jsonl" % claude_sid).encode("utf-8")).decode("ascii").rstrip("=")
            claude_meta = {"id": claude_enc, "source": "claude", "session_id": claude_sid, "cwd": tmp, "status": "idle"}
            with mock.patch.object(_server, "_session_items", return_value=(claude_meta, [], 0)), \
                 mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": True}), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                 mock.patch.object(_server._WARM_POOL, "send_message") as m_send:
                h_cl = _FakeHandler(
                    path="/api/sessions/" + claude_enc + "/compact",
                    body_bytes=json.dumps({"note": "focus on auth"}).encode("utf-8"),
                )
                h_cl._handle_post()
                self.assertEqual(h_cl.responses[-1][0], 202)
                self.assertEqual(h_cl.responses[-1][1]["mode"], "native_slash_compact")
                self.assertEqual(m_send.call_args.kwargs["prompt_text"], "/compact focus on auth")

            # Native Claude cold fallback when warm disabled (isolate _ACTIVE_CLAUDE_PROCS and clean temp file)
            fake_proc = mock.Mock(pid=8888)
            created_files = []
            real_write_temp = _server._write_temp_text

            def _track_claude_temp(text):
                p = real_write_temp(text)
                created_files.append(p)
                return p

            try:
                with mock.patch.object(_server, "_session_items", return_value=(claude_meta, [], 0)), \
                     mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": False}), \
                     mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                     mock.patch.dict(_server._ACTIVE_CLAUDE_PROCS, {}, clear=True), \
                     mock.patch.object(_server, "_write_temp_text", side_effect=_track_claude_temp), \
                     mock.patch.object(_server, "_spawn_claude_reply", return_value=fake_proc) as m_spawn:
                    h_cl_cold = _FakeHandler(path="/api/sessions/" + claude_enc + "/compact")
                    h_cl_cold._handle_post()
                    self.assertEqual(h_cl_cold.responses[-1][0], 202)
                    self.assertEqual(h_cl_cold.responses[-1][1]["mode"], "native_slash_compact")
                    m_spawn.assert_called_once()
                    self.assertEqual(_server._ACTIVE_CLAUDE_PROCS[claude_enc], 8888)
            finally:
                for p in created_files:
                    try:
                        os.unlink(p)
                    except OSError:
                        pass

            # Native Claude busy -> 409
            claude_running = dict(claude_meta, status="running")
            with mock.patch.object(_server, "_session_items", return_value=(claude_running, [], 0)), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False):
                h_cl_busy = _FakeHandler(path="/api/sessions/" + claude_enc + "/compact")
                h_cl_busy._handle_post()
                self.assertEqual(h_cl_busy.responses[-1][0], 409)


class HandoffAndRoleRegressionTests(unittest.TestCase):
    def test_detect_role_and_alpha_title_recognize_roster_alphas_including_cont_suffix(self):
        roster = {"wolfe": "Wolfe", "neon": "Neon", "kestrel": "Kestrel", "sara": "Sara"}
        with mock.patch.object(_server, "_alpha_roster_names", return_value=roster):
            self.assertEqual(_server._detect_role("harness", "Kestrel · Hearthworks"), "alpha")
            self.assertEqual(_server._detect_role("claude", "🐺 Kestrel"), "alpha")
            self.assertEqual(_server._detect_role("claude", "Kestrel"), "alpha")
            self.assertEqual(_server._detect_role("harness", "Kestrel (cont.)"), "alpha")
            self.assertEqual(_server._detect_role("harness", "Sara · Strategy"), "alpha")
            self.assertEqual(_server._detect_role("harness", "Bram · Hearthworks"), "beta")
            self.assertEqual(_server._smart_title("", "Kestrel (cont.)", "alpha"), "Kestrel")
            self.assertEqual(_server._smart_title("", "🐺 Kestrel (cont.) (cont.)", "alpha"), "Kestrel")

    def test_execute_handoff_claude_opus_alpha_creates_managed_harness_thread_and_preserves_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            src_id = "harness:run-kestrel-orig"
            cfg_path.write_text(json.dumps({
                "warm_sessions_enabled": False,
                "custom_titles": {src_id: "🐺 Kestrel"},
                "pinned_ids": [src_id],
                "archived_ids": [],
            }), encoding="utf-8")

            src_meta = {
                "id": src_id,
                "source": "harness",
                "run_id": "run-kestrel-orig",
                "label": "Kestrel (cont.)",
                "display_title": "Kestrel (cont.)",
                "role": "alpha",
                "model": "claude-opus",
                "effort": "high",
                "cwd": tmp,
                "permission_mode": "acceptEdits",
                "parent_id": None,
                "parent_session_id": None,
                "pack_id": "claude",
                "session_id": "55555555-5555-4555-8555-555555555555",
            }
            fake_proc = mock.Mock(pid=7777)
            created_files = []
            real_write_temp = _server._write_temp_text

            def _track_handoff_temp(text):
                p = real_write_temp(text)
                created_files.append(p)
                return p

            try:
                with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                     mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                     mock.patch.object(_server, "_session_items", return_value=(src_meta, [], 0)), \
                     mock.patch.object(_server, "_new_run_id", return_value="run-kestrel-new"), \
                     mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                     mock.patch.object(_server, "_write_temp_text", side_effect=_track_handoff_temp), \
                     mock.patch.object(_server, "_launch_worker", return_value=fake_proc) as m_launch, \
                     mock.patch.object(_projects, "load_projects_state", return_value={"projects": [{"id": "proj-1"}], "thread_projects": {src_id: "proj-1"}}), \
                     mock.patch.object(_projects, "assign_thread_project") as m_assign:
                    res = _server._execute_handoff("harness", "run-kestrel-orig", {
                        "target_model": "claude-opus",
                        "summary": "Continue strategy work",
                        "archive_old": False,
                    })

                    self.assertTrue(res["ok"])
                    self.assertEqual(res["id"], "harness:run-kestrel-new")
                    self.assertEqual(res["run_id"], "run-kestrel-new")

                    new_meta = json.loads((runs_dir / "run-kestrel-new.meta.json").read_text(encoding="utf-8"))
                    self.assertEqual(new_meta["label"], "Kestrel (cont.)")
                    self.assertEqual(new_meta["role"], "alpha")
                    self.assertEqual(new_meta["model"], "claude-opus")
                    self.assertEqual(new_meta["effort"], "high")
                    self.assertEqual(new_meta["pack_id"], "claude")
                    self.assertIsNone(new_meta["parent_id"])
                    self.assertIsNone(new_meta["parent_session_id"])

                    # Cold fallback passed effort and role
                    m_launch.assert_called_once()
                    self.assertEqual(m_launch.call_args.kwargs["effort"], "high")
                    self.assertEqual(m_launch.call_args.kwargs["role"], "alpha")

                    # Copied custom_titles, pinned_ids, and thread_projects
                    saved_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertEqual(saved_cfg["custom_titles"]["harness:run-kestrel-new"], "🐺 Kestrel")
                    self.assertIn("harness:run-kestrel-new", saved_cfg["pinned_ids"])
                    m_assign.assert_called_once_with("harness:run-kestrel-new", "proj-1")

                # Cross-provider handoff (claude-opus -> antigravity-pro) updates pack_id to neon
                with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                     mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                     mock.patch.object(_server, "_session_items", return_value=(src_meta, [], 0)), \
                     mock.patch.object(_server, "_new_run_id", return_value="run-kestrel-neon"), \
                     mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                     mock.patch.object(_server, "_spawn_provider_run_thread") as m_prov, \
                     mock.patch.object(_projects, "load_projects_state", return_value={"projects": [], "thread_projects": {}}):
                    res_cross = _server._execute_handoff("harness", "run-kestrel-orig", {
                        "target_model": "antigravity-pro",
                        "summary": "Move to Neon",
                    })
                    self.assertEqual(res_cross["id"], "harness:run-kestrel-neon")
                    neon_meta = json.loads((runs_dir / "run-kestrel-neon.meta.json").read_text(encoding="utf-8"))
                    self.assertEqual(neon_meta["pack_id"], "neon")
                    m_prov.assert_called_once()
                    self.assertEqual(m_prov.call_args.kwargs["meta_updates"]["pack_id"], "neon")
            finally:
                for p in created_files:
                    try:
                        os.unlink(p)
                    except OSError:
                        pass


if __name__ == "__main__":
    unittest.main()
