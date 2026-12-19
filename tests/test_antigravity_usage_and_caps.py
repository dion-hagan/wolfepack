#!/usr/bin/env python3
"""Hermetic tests for Antigravity usage calibration + weekly cap config API (Bead wp-rb5).

Covers:
1. Cumulative agy_cli result-event aggregation: multi-turn same-session streams,
   compaction (sid_1 -> sid_2), in-flight turns before the first result, the
   zero-token estimation fallback, and the incremental .events.jsonl append cache
   (must equal a fresh read).
2. Zero-regression parity for per-turn transports: Claude CLI, Local Basalt
   (assistant input + result output), OpenRouter-Gemini via CCR, and Codex must
   keep summing per-turn result events; cumulative detection must never
   false-positive on them.
3. _compute_platform_cloud_usage dedup: a harness agy_cli run owns its native
   Antigravity transcripts (current + prior/compacted + local_ alias form), so the
   same conversation is never counted twice; claude-source sessions dedup the same
   way while subagents still count.
4. HTTP GET/POST/PATCH /api/config: default caps (agy 500 / codex 250), persistence
   to the isolated wolfeden.json, spend-guard + cloud_usage exposure, validation
   400s, stale-cache bypass on a direct config edit, demo-mode 403, and immediate
   /api/sessions weekly_limit_pct recalculation.

All state is sandboxed by tests._isolation.install_test_sandbox() plus per-test
TemporaryDirectories: the live ~/.claude/wolfeden.json is never read or written.
"""
from __future__ import annotations

import contextlib
import datetime
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
SERVER_PY = WOLFEDEN_DIR / "server.py"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


# Fixed clock for deterministic dedup projections: 2026-12-19T12:00:00Z.
_NOW_DT = datetime.datetime(2026, 12, 19, 12, 0, 0, tzinfo=datetime.timezone.utc)
_NOW_EPOCH = _NOW_DT.timestamp()
# Fixed event timestamp for aggregator fixtures (agy runs on 2026-12-19).
_TS = "2026-12-19T14:30:54Z"


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _write_jsonl(path: pathlib.Path, events: list) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in events)
    path.write_text(body, encoding="utf-8", newline="\n")
    return path


def _iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _u(inp=0, cw=0, cr=0, out=0) -> dict:
    """A canonical harness usage dict (the four aggregated token keys)."""
    return {
        "input_tokens": inp,
        "cache_creation_input_tokens": cw,
        "cache_read_input_tokens": cr,
        "output_tokens": out,
    }


def _agg_state(events: list, seed_cumulative: bool = False):
    """Run the real aggregator over an event list; return (state, finalized_acc).

    ``seed_cumulative`` mirrors what _enrich_harness_entry does for an agy_cli run:
    the cumulative mode is known from the transport before any line is read.
    """
    st = _server._new_harness_usage_state()
    if seed_cumulative:
        st["cumulative_results"] = True
    raw = "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in events).encode("utf-8")
    _server._accumulate_harness_usage_lines(raw, st)
    return st, _server._finalize_harness_usage_state(st)


# ---------------------------------------------------------------------------
# Event-shape builders (mirroring the real agy_cli / Claude CLI emitters)
# ---------------------------------------------------------------------------


def _agy_init(sid: str, model: str = "gemini-3-pro-high") -> dict:
    # agy emits a bare init event carrying its model: no tools, no claude_code_version.
    return {
        "type": "system", "subtype": "init", "timestamp": _TS,
        "session_id": sid, "model": model, "cwd": "C:/repo",
    }


def _agy_assistant(mid: str, sid: str, usage: dict, text: str = "done") -> dict:
    return {
        "type": "assistant", "timestamp": _TS, "session_id": sid,
        "message": {
            "id": mid, "model": "gemini-3-pro-high",
            "content": [{"type": "text", "text": text}],
            "usage": usage,
        },
    }


def _agy_tool(mid: str, sid: str, cmd: str = "ls") -> dict:
    return {
        "type": "assistant", "timestamp": _TS, "session_id": sid,
        "message": {
            "id": mid, "model": "gemini-3-pro-high",
            "content": [{"type": "tool_use", "id": "toolu_%s" % mid, "name": "run_command", "input": {"cmd": cmd}}],
            "usage": _u(0, 0, 0, 0),
        },
    }


def _agy_result(sid: str, usage: dict, duration_ms: int, num_turns: int = 1) -> dict:
    # The agy emitter marks its result events as cumulative conversation totals.
    return {
        "type": "result", "timestamp": _TS, "subtype": "success", "is_error": False,
        "session_id": sid, "duration_ms": duration_ms, "num_turns": num_turns,
        "usage": usage, "usage_cumulative": True, "result": "ok",
    }


def _msg_assistant(mid: str, sid: str, usage: dict, model: str = "claude-sonnet-4-5") -> dict:
    return {
        "type": "assistant", "timestamp": _TS, "session_id": sid,
        "message": {
            "id": mid, "model": model,
            "content": [{"type": "text", "text": "ok"}],
            "usage": usage,
        },
    }


def _plain_result(sid: str, usage: dict, duration_ms: int) -> dict:
    # Per-turn result event (Claude CLI / Basalt / CCR / Codex shape): no flag.
    return {
        "type": "result", "timestamp": _TS, "subtype": "success", "is_error": False,
        "session_id": sid, "duration_ms": duration_ms, "usage": usage, "result": "ok",
    }


# ---------------------------------------------------------------------------
# Session fixtures for the cloud-usage dedup and /api/sessions tests
# ---------------------------------------------------------------------------


def _native_agy_session(conv_id: str, est_usd: float, updated_at: str, *, is_subagent: bool = False) -> dict:
    return {
        "id": "antigravity:%s" % conv_id,
        "source": "antigravity",
        "run_id": None,
        "session_id": conv_id,
        "parent_session_id": None,
        "is_subagent": is_subagent,
        "provider_id": "antigravity",
        "model": "antigravity-pro",
        "resolved_model": "antigravity-pro",
        "billing_source": "plan",
        "billing_label": "Antigravity Plan",
        "label": "Native IDE conversation %s" % conv_id,
        "cwd": None,
        "status": "idle",
        "started_at": updated_at,
        "updated_at": updated_at,
        "has_fallback_credit": False,
        "stats": {
            "input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
            "output_tokens": 0, "total_tokens": 0,
            "est_cost_usd": est_usd, "provider": "Antigravity (IDE)",
            "is_local": False, "is_subscription": True,
        },
    }


def _native_claude_session(sid: str, est_usd: float, updated_at: str) -> dict:
    return {
        "id": "claude:%s" % sid,
        "source": "claude",
        "run_id": None,
        "session_id": sid,
        "is_subagent": False,
        "provider_id": "claude",
        "model": "claude-sonnet-4-5",
        "billing_source": "plan",
        "billing_label": "Claude Plan",
        "label": "Claude session %s" % sid,
        "cwd": None,
        "status": "idle",
        "started_at": updated_at,
        "updated_at": updated_at,
        "has_fallback_credit": False,
        "stats": {"est_cost_usd": est_usd, "is_local": False, "total_tokens": 0},
    }


def _harness_agy_run(rid: str, conv_b, priors, est_usd: float, updated_at: str, session_id: str = None) -> dict:
    """A harness run entry shaped like _list_harness_sessions output for an agy_cli run."""
    return {
        "id": "harness:%s" % rid,
        "source": "harness",
        "run_id": rid,
        "session_id": session_id or "11111111-2222-4333-8444-555555555555",
        "agy_conversation_id": conv_b,
        "prior_session_ids": list(priors or ()),
        "billing_source": "plan",
        "billing_label": "Antigravity Plan",
        "provider_id": "antigravity",
        "model": "antigravity-pro",
        "resolved_model": None,
        "actual_model": "antigravity-pro",
        "is_subagent": False,
        "has_fallback_credit": False,
        "cwd": None,
        "status": "done",
        "started_at": updated_at,
        "updated_at": updated_at,
        "stats": {"est_cost_usd": est_usd, "is_local": False, "total_tokens": 0},
    }


# ---------------------------------------------------------------------------
# 1. Cumulative agy_cli aggregation (the 4-7x inflation bug)
# ---------------------------------------------------------------------------


class TestAgyCliCumulativeAggregation(unittest.TestCase):
    # Five cumulative result events on ONE session_id: each restates the whole
    # conversation total. Summing them (the old bug) inflates 3x-5x.
    _TURNS = [
        (_u(1000, 0, 200, 50), 1000),
        (_u(2000, 0, 400, 100), 2500),
        (_u(3000, 0, 600, 150), 4000),
        (_u(4000, 0, 800, 200), 5500),
        (_u(5000, 0, 1000, 250), 7000),
    ]

    def setUp(self) -> None:
        _server._harness_usage_cache.clear()
        _server._harness_usage_inc_cache.clear()

    def tearDown(self) -> None:
        _server._harness_usage_cache.clear()
        _server._harness_usage_inc_cache.clear()

    def _stream(self, sid: str, turns: list) -> list:
        events = [_agy_init(sid)]
        for i, (usage, dur) in enumerate(turns, 1):
            events.append(_agy_tool("agy_tool_%s_%d" % (sid, i), sid))
            events.append(_agy_assistant("agy_txt_%s_%d" % (sid, i), sid, _u(300 + i, 0, 50, 40)))
            events.append(_agy_result(sid, usage, dur))
        return events

    def test_multi_turn_cumulative_same_session_not_summed(self) -> None:
        sid = "conv-multi"
        events = self._stream(sid, self._TURNS)
        for seed in (True, False):
            st, acc = _agg_state(events, seed_cumulative=seed)
            self.assertTrue(st["cumulative_results"], "seed=%s" % seed)
            # Final tokens == the LAST result event's usage, not the 5x sum.
            self.assertEqual(acc["input_tokens"], 5000)
            self.assertEqual(acc["cache_creation_input_tokens"], 0)
            self.assertEqual(acc["cache_read_input_tokens"], 1000)
            self.assertEqual(acc["output_tokens"], 250)
            self.assertNotEqual(acc["input_tokens"], 15000)  # 5x sum = the old bug
            self.assertNotEqual(acc["output_tokens"], 1250)
            timing = acc.get("_timing") or {}
            self.assertEqual(timing.get("duration_s"), 7.0)  # max cumulative, not 20.0
            self.assertEqual(timing.get("result_count"), 5)

    def test_compacted_thread_sums_per_conversation_max(self) -> None:
        # Reproduces the 20261219-143054-81b8a0 pattern: agy compaction resets the
        # conversation session_id mid-stream; each sid restates its own cumulative
        # total, so the true figure is max(sid_1) + max(sid_2).
        sid1, sid2 = "conv-81b8a0-1", "conv-81b8a0-2"
        turns1 = [(_u(500, 0, 100, 30), 1000), (_u(1200, 0, 300, 80), 2200), (_u(2000, 0, 500, 120), 3500)]
        turns2 = [(_u(800, 0, 200, 40), 1500), (_u(1600, 0, 400, 90), 2800), (_u(2400, 0, 700, 150), 4000)]
        events = self._stream(sid1, turns1)
        events += self._stream(sid2, turns2)  # second init: compaction switched sids
        st, acc = _agg_state(events, seed_cumulative=True)
        self.assertTrue(st["cumulative_results"])
        self.assertEqual(acc["input_tokens"], 2000 + 2400)          # 4400
        self.assertEqual(acc["cache_read_input_tokens"], 500 + 700)  # 1200
        self.assertEqual(acc["output_tokens"], 120 + 150)            # 270
        self.assertNotEqual(acc["input_tokens"], 8500)  # not the sum of all six results
        timing = acc.get("_timing") or {}
        self.assertEqual(timing.get("duration_s"), 7.5)  # per-sid maxes 3.5 + 4.0
        self.assertEqual(timing.get("result_count"), 6)

    def test_in_flight_turn_uses_assistant_tokens_before_first_result(self) -> None:
        sid = "conv-live"
        events = [
            _agy_init(sid),
            _agy_tool("agy_tool_live", sid),
            _agy_assistant("agy_txt_live", sid, _u(700, 0, 150, 60)),
        ]
        st, acc = _agg_state(events, seed_cumulative=True)
        self.assertTrue(st["cumulative_results"])
        self.assertEqual(acc["input_tokens"], 700)
        self.assertEqual(acc["cache_read_input_tokens"], 150)
        self.assertEqual(acc["output_tokens"], 60)
        self.assertIsNone(acc.get("_timing"))

    def test_post_compaction_in_flight_adds_onto_prior_conversation_max(self) -> None:
        sid1, sid2 = "conv-c1", "conv-c2"
        events = [
            _agy_init(sid1),
            _agy_result(sid1, _u(400, 0, 100, 20), 800),
            _agy_result(sid1, _u(900, 0, 250, 55), 1900),
            # Compaction switched conversations; sid_2's first result has not arrived.
            _agy_tool("agy_tool_c2", sid2),
            _agy_assistant("agy_txt_c2", sid2, _u(300, 0, 80, 25)),
        ]
        st, acc = _agg_state(events, seed_cumulative=True)
        self.assertEqual(acc["input_tokens"], 900 + 300)            # 1200
        self.assertEqual(acc["cache_read_input_tokens"], 250 + 80)  # 330
        self.assertEqual(acc["output_tokens"], 55 + 25)             # 80
        timing = acc.get("_timing") or {}
        self.assertAlmostEqual(timing.get("duration_s"), 1.9)  # sid_1 max only
        self.assertEqual(timing.get("result_count"), 2)

    def test_cumulative_zero_token_stream_falls_back_to_estimation(self) -> None:
        events = [
            _agy_init("conv-est"),
            {
                "type": "assistant", "timestamp": _TS, "session_id": "conv-est",
                "message": {
                    "id": "agy_txt_est", "model": "gemini-3-pro-high",
                    "content": [{"type": "text", "text": "y" * 400}],
                    "usage": _u(0, 0, 0, 0),
                },
            },
            {"type": "harness_user", "timestamp": _TS, "text": "z" * 800},
        ]
        st, acc = _agg_state(events, seed_cumulative=True)
        self.assertTrue(acc.get("_estimated"))
        self.assertEqual(acc["input_tokens"], 200)   # 800 chars // 4
        self.assertEqual(acc["output_tokens"], 100)  # 400 chars // 4

    def test_incremental_append_matches_fresh_read(self) -> None:
        sid = "conv-inc"
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "run-inc.events.jsonl"
            _write_jsonl(path, self._stream(sid, self._TURNS[:3]))
            u1 = _server._harness_live_usage(path, cumulative_results=True)
            self.assertEqual(u1["input_tokens"], 3000)
            self.assertEqual(u1["output_tokens"], 150)
            self.assertEqual((u1.get("_timing") or {}).get("duration_s"), 4.0)

            # Append the remaining turns the way a live run grows its event file.
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                for i, (usage, dur) in enumerate(self._TURNS[3:], 4):
                    for ev in (
                        _agy_tool("agy_tool_%s_%d" % (sid, i), sid),
                        _agy_assistant("agy_txt_%s_%d" % (sid, i), sid, _u(300 + i, 0, 50, 40)),
                        _agy_result(sid, usage, dur),
                    ):
                        fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
            u2 = _server._harness_live_usage(path, cumulative_results=True)
            self.assertEqual(u2["input_tokens"], 5000)
            self.assertEqual(u2["cache_read_input_tokens"], 1000)
            self.assertEqual(u2["output_tokens"], 250)
            self.assertEqual((u2.get("_timing") or {}).get("duration_s"), 7.0)

            # A fresh read with cleared caches must agree with the incremental result.
            _server._harness_usage_cache.clear()
            _server._harness_usage_inc_cache.clear()
            u3 = _server._harness_live_usage(path, cumulative_results=True)
            self.assertEqual(u2, u3)


# ---------------------------------------------------------------------------
# 2. Zero-regression parity for per-turn transports
# ---------------------------------------------------------------------------


class TestPerTurnTransportParity(unittest.TestCase):
    def test_claude_cli_per_turn_results_still_sum(self) -> None:
        sid = "claude-sess"
        events = [{
            "type": "system", "subtype": "init", "timestamp": _TS, "session_id": sid,
            "model": "claude-sonnet-4-5", "claude_code_version": "2.1.0",
            "tools": ["Read", "Grep"], "cwd": "/repo",
        }]
        per_turn = [(_u(10, 5, 100, 20), 500), (_u(20, 0, 200, 30), 700), (_u(30, 0, 300, 40), 900)]
        for i, (usage, dur) in enumerate(per_turn, 1):
            events.append(_msg_assistant("msg_01CLAUDE%d" % i, sid, _u(0, 0, 0, 0)))
            events.append(_plain_result(sid, usage, dur))
        st, acc = _agg_state(events)
        self.assertFalse(st["cumulative_results"])
        self.assertEqual(acc["input_tokens"], 60)
        self.assertEqual(acc["cache_creation_input_tokens"], 5)
        self.assertEqual(acc["cache_read_input_tokens"], 600)
        self.assertEqual(acc["output_tokens"], 90)
        timing = acc.get("_timing") or {}
        self.assertAlmostEqual(timing.get("duration_s"), 2.1)  # per-turn durations sum
        self.assertEqual(timing.get("result_count"), 3)

    def test_local_basalt_assistant_input_and_result_output_merge_per_field(self) -> None:
        sid = "basalt-sess"
        events = []
        for i, (a_in, r_out, dur) in enumerate([(500, 40, 600), (600, 60, 800)], 1):
            events.append(_msg_assistant("msg_basalt_%d" % i, sid, _u(a_in, 0, 0, 0), model="local-basalt"))
            events.append(_plain_result(sid, _u(0, 0, 0, r_out), dur))
        st, acc = _agg_state(events)
        self.assertFalse(st["cumulative_results"])
        self.assertEqual(acc["input_tokens"], 1100)  # assistant records
        self.assertEqual(acc["output_tokens"], 100)  # result events
        timing = acc.get("_timing") or {}
        self.assertAlmostEqual(timing.get("duration_s"), 1.4)

    def test_openrouter_gemini_via_ccr_still_sums_per_turn(self) -> None:
        # CCR-fronted OpenRouter Gemini runs through the Claude CLI shape: the init
        # carries tools/claude_code_version (and the model says openrouter), so it
        # must NEVER be mistaken for a cumulative agy stream.
        sid = "ccr-sess"
        events = [{
            "type": "system", "subtype": "init", "timestamp": _TS, "session_id": sid,
            "model": "OpenRouter/google/gemini-4-neon", "claude_code_version": "2.1.0",
            "tools": ["Read"], "cwd": "/repo",
        }]
        for i, (usage, dur) in enumerate([(_u(200, 0, 50, 30), 400), (_u(300, 0, 80, 45), 600)], 1):
            events.append(_msg_assistant("msg_ccr_%d" % i, sid, _u(0, 0, 0, 0), model="gemini-4-neon"))
            events.append(_plain_result(sid, usage, dur))
        st, acc = _agg_state(events)
        self.assertFalse(st["cumulative_results"])
        self.assertEqual(acc["input_tokens"], 500)
        self.assertEqual(acc["cache_read_input_tokens"], 130)
        self.assertEqual(acc["output_tokens"], 75)
        timing = acc.get("_timing") or {}
        self.assertAlmostEqual(timing.get("duration_s"), 1.0)

    def test_codex_per_turn_results_still_sum(self) -> None:
        events = [
            {"type": "result", "timestamp": _TS, "subtype": "success", "duration_ms": dur, "usage": usage}
            for usage, dur in [(_u(100, 0, 0, 10), 300), (_u(200, 0, 0, 20), 400), (_u(300, 0, 0, 30), 500)]
        ]
        st, acc = _agg_state(events)
        self.assertFalse(st["cumulative_results"])
        self.assertEqual(acc["input_tokens"], 600)
        self.assertEqual(acc["output_tokens"], 60)
        timing = acc.get("_timing") or {}
        self.assertAlmostEqual(timing.get("duration_s"), 1.2)
        self.assertEqual(timing.get("result_count"), 3)

    def test_cumulative_detection_boundaries(self) -> None:
        # Bare agy-style init (gemini model, no tools/claude_code_version) -> cumulative.
        st = _server._new_harness_usage_state()
        _server._accumulate_harness_usage_lines(
            json.dumps({"type": "system", "subtype": "init", "session_id": "c1", "model": "gemini-3-pro-high"}).encode("utf-8") + b"\n",
            st,
        )
        self.assertTrue(st["cumulative_results"])
        # Claude-CLI-style init (tools + claude_code_version present) -> never cumulative,
        # even when the model name says gemini.
        st2 = _server._new_harness_usage_state()
        _server._accumulate_harness_usage_lines(
            json.dumps({
                "type": "system", "subtype": "init", "session_id": "c2", "model": "gemini-4-neon",
                "tools": ["Read"], "claude_code_version": "2.1.0",
            }).encode("utf-8") + b"\n",
            st2,
        )
        self.assertFalse(st2["cumulative_results"])
        # OpenRouter-fronted gemini is excluded by the openrouter guard even without tools.
        st3 = _server._new_harness_usage_state()
        _server._accumulate_harness_usage_lines(
            json.dumps({"type": "system", "subtype": "init", "session_id": "c3", "model": "openrouter/google/gemini-x"}).encode("utf-8") + b"\n",
            st3,
        )
        self.assertFalse(st3["cumulative_results"])
        # An explicit usage_cumulative flag on a result flips the mode by itself.
        st4 = _server._new_harness_usage_state()
        _server._accumulate_harness_usage_lines(
            json.dumps({
                "type": "result", "session_id": "c4", "usage_cumulative": True,
                "usage": _u(5, 0, 0, 1),
            }).encode("utf-8") + b"\n",
            st4,
        )
        self.assertTrue(st4["cumulative_results"])


# ---------------------------------------------------------------------------
# 3. Cloud-usage dedup: harness-owned native sessions
# ---------------------------------------------------------------------------


class TestPlatformCloudUsageDedup(unittest.TestCase):
    def test_module_default_caps(self) -> None:
        self.assertEqual(_server.DEFAULT_ANTIGRAVITY_WEEKLY_LIMIT_USD, 500.0)
        self.assertEqual(_server.DEFAULT_CODEX_WEEKLY_LIMIT_USD, 250.0)
        # Claude caps are unchanged.
        self.assertEqual(_server.DEFAULT_CLAUDE_DAILY_LIMIT_USD, 40.0)
        self.assertEqual(_server.DEFAULT_CLAUDE_WEEKLY_LIMIT_USD, 200.0)

    def _cloud(self, extra_sessions):
        return _server._compute_platform_cloud_usage(
            None, None, None, {}, _NOW_EPOCH, extra_sessions=extra_sessions
        )

    def test_harness_owned_native_sessions_not_double_counted(self) -> None:
        updated = _iso_utc(_NOW_DT - datetime.timedelta(hours=1))
        harness = _harness_agy_run("run-dedup", "conv-b", ["conv-a"], 20.0, updated)
        extra = [
            harness,
            _native_agy_session("conv-a", 8.0, updated),    # owned prior conversation
            _native_agy_session("conv-b", 12.0, updated),   # owned current conversation
            _native_agy_session("conv-ide", 5.0, updated),  # unowned: must count
        ]
        agy = self._cloud(extra)["antigravity"]
        # Only the harness run ($20) and the unowned native ($5) count: $25, not $45.
        self.assertEqual(agy["weekly_usd"], 25.0)
        self.assertEqual(agy["daily_usd"], 25.0)
        self.assertEqual(agy["weekly_limit_usd"], 500.0)
        self.assertEqual(agy["total_weekly_pct"], 5.0)
        self.assertNotEqual(agy["weekly_usd"], 45.0)  # the old double-counted figure

    def test_local_alias_native_session_deduped(self) -> None:
        updated = _iso_utc(_NOW_DT - datetime.timedelta(hours=1))
        harness = _harness_agy_run("run-alias", "conv-b", [], 20.0, updated)
        extra = [
            harness,
            _native_agy_session("local_conv-b", 7.0, updated),  # local_ alias of owned conv-b
            _native_agy_session("conv-ide", 5.0, updated),
        ]
        agy = self._cloud(extra)["antigravity"]
        self.assertEqual(agy["weekly_usd"], 25.0)  # local_conv-b skipped via stripped form

    def test_claude_sessions_deduped_and_subagents_still_counted(self) -> None:
        updated = _iso_utc(_NOW_DT - datetime.timedelta(hours=1))
        owned_uuid = "22222222-3333-4444-8555-666666666666"
        harness = _harness_agy_run(
            "run-claude-dedup", None, [], 0.0, updated, session_id=owned_uuid
        )
        harness["agy_conversation_id"] = None  # $0: ownership only, contributes nothing
        extra = [
            harness,
            _native_claude_session(owned_uuid, 3.0, updated),   # owned -> skipped
            _native_claude_session("77777777-8888-4999-8aaa-bbbbbbbbbbbb", 3.0, updated),  # unowned -> counted
            _native_agy_session("conv-x", 1.0, updated, is_subagent=True),  # owned, but a subagent: counted
        ]
        out = self._cloud(extra)
        self.assertEqual(out["claude"]["weekly_usd"], 3.0)
        self.assertEqual(out["claude"]["weekly_limit_usd"], 200.0)
        self.assertEqual(out["antigravity"]["weekly_usd"], 1.0)


# ---------------------------------------------------------------------------
# 4. HTTP: /api/config caps exposure, validation, persistence + /api/sessions pct
# ---------------------------------------------------------------------------


class _WeeklyCapsHTTPMixin:
    """Strictly isolate all WolfeDen state inside a TemporaryDirectory.

    Same patch set as the chat-header cloud-meter mixin, except the native
    Antigravity store returns a per-test mutable list (self._agy_sessions).
    """

    def _setup_hermetic_server(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.pdir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.repo_dir = self.root / "repo_bench"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        # Native Antigravity sessions seeded per test (returned by the patched store).
        self._agy_sessions = []

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(self.alphas_path, {
            "alphas": [
                {"handle": "sara", "name": "Sara", "gender": "she/her", "traits": [], "model": "claude-opus"},
            ]
        })
        _write_json(self.profiles_path, {
            "profiles": [
                {"id": "claude", "name": "Claude Pack", "slots": {}},
                {"id": "neon", "name": "Neon Pack", "slots": {}},
            ]
        })

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(
            mock.patch.object(_server, "WOLFEDEN_TASKS_PATH", self.root / "wolfeden-tasks.json")
        )
        if hasattr(_server, "_scheduler") and hasattr(_server._scheduler, "default_schedules_path"):
            sched_path = self.root / "wolfeden-schedules.json"
            self._stack.enter_context(
                mock.patch.object(_server._scheduler, "default_schedules_path", lambda: sched_path)
            )
        if hasattr(_server, "_fetch_claude_code_quota"):
            self._stack.enter_context(
                mock.patch.object(
                    _server, "_fetch_claude_code_quota", lambda *a, **kw: {"available": False, "source": "test_stub"}
                )
            )
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        if hasattr(_council, "COUNCILS_PATH"):
            self._stack.enter_context(
                mock.patch.object(_council, "COUNCILS_PATH", self.root / "wolfeden-councils.json")
            )
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        agy_store = getattr(_server, "_agy_store", None)
        if agy_store is not None and hasattr(agy_store, "list_antigravity_sessions"):
            self._stack.enter_context(
                mock.patch.object(agy_store, "list_antigravity_sessions", lambda *a, **kw: list(self._agy_sessions))
            )
        if hasattr(_server, "_fetch_repo_prs_sync"):
            self._stack.enter_context(
                mock.patch.object(_server, "_fetch_repo_prs_sync", lambda *a, **kw: {})
            )
        # CCR ground truth: this machine may run claude-code-router with a real
        # usage.sqlite; force the hermetic path instead of reading it.
        if hasattr(_server, "_query_ccr_usage"):
            self._stack.enter_context(
                mock.patch.object(_server, "_query_ccr_usage", lambda *a, **kw: None)
            )
        if hasattr(_server, "_query_ccr_daily_usage"):
            self._stack.enter_context(
                mock.patch.object(_server, "_query_ccr_daily_usage", lambda *a, **kw: None)
            )
        self._stack.enter_context(mock.patch.dict(os.environ, {
            "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
            "WOLFEPACK_BRIDGE_LOG_PATH": str(self.log_path),
            "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
        }))

        self._clear_caches()

        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        port = self._httpd.server_address[1]
        self.base_url = "http://127.0.0.1:%d" % port
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def _clear_caches(self) -> None:
        _server._harness_usage_cache.clear()
        _server._harness_usage_inc_cache.clear()
        _server._scan_cache.clear()
        _server._CRON_SCHEDULER = None
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _server._invalidate_spend_guard_cache()
        _bridge.reset_cooldown_cache()

    def _teardown_hermetic_server(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            self._clear_caches()
            self._stack.close()
            self._tmp.cleanup()

    def _req(self, method: str, path: str, body=None):
        """Issue an HTTP request; return (status, parsed_json_body)."""
        url = self.base_url + path
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed


class TestWeeklyCapsHTTP(_WeeklyCapsHTTPMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_hermetic_server()

    def tearDown(self) -> None:
        self._teardown_hermetic_server()

    def _disk_cfg(self) -> dict:
        return json.loads(self.config_path.read_text(encoding="utf-8"))

    def test_default_config_exposes_new_caps(self) -> None:
        status, cfg = self._req("GET", "/api/config")
        self.assertEqual(status, 200)
        # Calibrated defaults for agy/codex; Claude caps unchanged.
        self.assertEqual(cfg["claude_daily_limit_usd"], 40.0)
        self.assertEqual(cfg["claude_weekly_limit_usd"], 200.0)
        self.assertEqual(cfg["antigravity_weekly_limit_usd"], 500.0)
        self.assertEqual(cfg["codex_weekly_limit_usd"], 250.0)
        sg = cfg["spend_guard"]
        self.assertEqual(sg["antigravity_weekly_limit_usd"], 500.0)
        self.assertEqual(sg["codex_weekly_limit_usd"], 250.0)
        cu = sg["cloud_usage"]
        self.assertEqual(cu["antigravity"]["weekly_limit_usd"], 500.0)
        self.assertEqual(cu["codex"]["weekly_limit_usd"], 250.0)
        self.assertEqual(cu["claude"]["weekly_limit_usd"], 200.0)
        self.assertFalse(cu["antigravity"]["weekly_limit_calibrated"])
        self.assertFalse(cu["codex"]["weekly_limit_calibrated"])

    def test_patch_config_updates_caps_persists_and_recalculates_sessions(self) -> None:
        recent = _iso_utc(datetime.datetime.now(datetime.timezone.utc))
        self._agy_sessions.append(_native_agy_session("conv-cap", 8.0, recent))

        # Before the edit: 8 / 500 = 1.6% of the weekly cap.
        status, listing = self._req("GET", "/api/sessions")
        self.assertEqual(status, 200)
        by_id = {s["id"]: s for s in listing.get("sessions", [])}
        self.assertIn("antigravity:conv-cap", by_id)
        st0 = by_id["antigravity:conv-cap"]["stats"]
        self.assertEqual(st0["plan_platform"], "antigravity")
        self.assertEqual(st0["cost_mode"], "plan")
        self.assertEqual(st0["weekly_limit_usd"], 500.0)
        self.assertAlmostEqual(st0["weekly_limit_pct"], 1.6, places=9)

        status, body = self._req("PATCH", "/api/config", {
            "antigravity_weekly_limit_usd": 800,
            "codex_weekly_limit_usd": 400,
        })
        self.assertEqual(status, 200)
        self.assertEqual(body["antigravity_weekly_limit_usd"], 800.0)
        self.assertEqual(body["codex_weekly_limit_usd"], 400.0)
        self.assertEqual(body["spend_guard"]["antigravity_weekly_limit_usd"], 800.0)
        self.assertEqual(body["spend_guard"]["codex_weekly_limit_usd"], 400.0)
        self.assertEqual(body["spend_guard"]["cloud_usage"]["antigravity"]["weekly_limit_usd"], 800.0)
        self.assertEqual(body["spend_guard"]["cloud_usage"]["codex"]["weekly_limit_usd"], 400.0)

        # Persisted to the isolated wolfeden.json.
        disk = self._disk_cfg()
        self.assertEqual(disk["antigravity_weekly_limit_usd"], 800.0)
        self.assertEqual(disk["codex_weekly_limit_usd"], 400.0)

        # /api/sessions recalculates weekly_limit_pct immediately: 8 / 800 = 1.0%.
        status, listing2 = self._req("GET", "/api/sessions")
        self.assertEqual(status, 200)
        by_id2 = {s["id"]: s for s in listing2.get("sessions", [])}
        st1 = by_id2["antigravity:conv-cap"]["stats"]
        self.assertEqual(st1["weekly_limit_usd"], 800.0)
        self.assertAlmostEqual(st1["weekly_limit_pct"], 1.0, places=9)

    def test_post_config_updates_caps_and_validates(self) -> None:
        status, body = self._req("POST", "/api/config", {
            "antigravity_weekly_limit_usd": 600,
            "codex_weekly_limit_usd": 300,
        })
        self.assertEqual(status, 200)
        self.assertEqual(body["antigravity_weekly_limit_usd"], 600.0)
        self.assertEqual(body["codex_weekly_limit_usd"], 300.0)
        disk = self._disk_cfg()
        self.assertEqual(disk["antigravity_weekly_limit_usd"], 600.0)
        self.assertEqual(disk["codex_weekly_limit_usd"], 300.0)

        # Same validation on POST: a rejected body changes nothing.
        status, _ = self._req("POST", "/api/config", {"antigravity_weekly_limit_usd": 0})
        self.assertEqual(status, 400)
        self.assertEqual(self._disk_cfg()["antigravity_weekly_limit_usd"], 600.0)

    def test_patch_config_rejects_invalid_caps(self) -> None:
        invalid = [0, -10, 100001, True, "abc"]
        for key in ("antigravity_weekly_limit_usd", "codex_weekly_limit_usd"):
            for bad in invalid:
                status, body = self._req("PATCH", "/api/config", {key: bad})
                self.assertEqual(status, 400, msg="%s=%r should be rejected" % (key, bad))
                self.assertIn("error", body)
        # Claude weekly cap: booleans and negatives rejected too.
        status, _ = self._req("PATCH", "/api/config", {"claude_weekly_limit_usd": True})
        self.assertEqual(status, 400)
        status, _ = self._req("PATCH", "/api/config", {"claude_weekly_limit_usd": -1})
        self.assertEqual(status, 400)
        # None of the rejected patches changed the persisted config.
        status, cfg = self._req("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(cfg["antigravity_weekly_limit_usd"], 500.0)
        self.assertEqual(cfg["codex_weekly_limit_usd"], 250.0)
        self.assertEqual(cfg["claude_weekly_limit_usd"], 200.0)

    def test_patch_config_invalid_json_body(self) -> None:
        req = urllib.request.Request(
            self.base_url + "/api/config",
            data=b"{not-json",
            headers={"Content-Type": "application/json"},
            method="PATCH",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.fail("expected 400 for invalid JSON, got %s" % resp.status)
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            body = json.loads(exc.read().decode("utf-8"))
            self.assertIn("invalid JSON", body.get("error", ""))

    def test_cap_change_bypasses_stale_spend_guard_cache(self) -> None:
        status, cfg = self._req("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(cfg["antigravity_weekly_limit_usd"], 500.0)
        # Write the cap straight to disk WITHOUT invalidating the in-process
        # spend-guard cache: the 15s cache-hit guard must notice the cfg change
        # and recompute instead of serving the stale 500.
        disk = self._disk_cfg()
        disk["antigravity_weekly_limit_usd"] = 900.0
        self.config_path.write_text(json.dumps(disk, indent=2), encoding="utf-8", newline="\n")
        status, cfg2 = self._req("GET", "/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(cfg2["antigravity_weekly_limit_usd"], 900.0)
        self.assertEqual(cfg2["codex_weekly_limit_usd"], 250.0)
        self.assertEqual(cfg2["spend_guard"]["antigravity_weekly_limit_usd"], 900.0)
        self.assertEqual(cfg2["spend_guard"]["cloud_usage"]["antigravity"]["weekly_limit_usd"], 900.0)

    def test_demo_mode_blocks_patch_and_serves_demo_caps(self) -> None:
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, _ = self._req("PATCH", "/api/config", {"antigravity_weekly_limit_usd": 700})
            self.assertEqual(status, 403)
            status, cfg = self._req("GET", "/api/config")
            self.assertEqual(status, 200)
            self.assertEqual(cfg["antigravity_weekly_limit_usd"], 500.0)
            self.assertEqual(cfg["codex_weekly_limit_usd"], 250.0)
            self.assertEqual(cfg["spend_guard"]["antigravity_weekly_limit_usd"], 500.0)
            self.assertEqual(cfg["spend_guard"]["codex_weekly_limit_usd"], 250.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)