"""Hermetic tests for scripts/retro-audit.py.

Every test builds synthetic ``.meta.json`` / ``.events.jsonl`` pairs inside a
``tempfile.TemporaryDirectory``; the real ``packages/packrun/runs`` directory is
never read. Covers: true turn/token/cost recovery from multi-result events,
local-vs-API cost attribution, edit retry and read bloat friction, cohort
comparison, filtering, malformed input tolerance, and both output formats.
"""

from __future__ import annotations

import contextlib
import datetime
import importlib.util
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "retro-audit.py"


def _load_retro_audit():
    spec = importlib.util.spec_from_file_location("retro_audit_mod", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


retro = _load_retro_audit()

_UTC = datetime.timezone.utc
_NOW = datetime.datetime.now(_UTC)

# 400 lines of source-like text: over the 300-line read-bloat threshold.
_BIG_TEXT = "\n".join(f"{i}\tline of source code number {i}" for i in range(1, 401))


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def _write_run(runs_dir, run_id, meta, events=None, raw_events=None):
    """Write a meta/events pair; ``raw_events`` bypasses JSON encoding."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / f"{run_id}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if raw_events is not None:
        (runs_dir / f"{run_id}.events.jsonl").write_text(raw_events, encoding="utf-8")
    elif events is not None:
        text = "".join(json.dumps(event) + "\n" for event in events)
        (runs_dir / f"{run_id}.events.jsonl").write_text(text, encoding="utf-8")


def _meta(run_id, **overrides):
    base = {
        "run_id": run_id,
        "label": f"label-{run_id}",
        "auto_title": f"title-{run_id}",
        "model": "local-basalt",
        "resolved_model": "basalt/Qwen4-35B-A3B-NVFP4",
        "cwd": "C:/code/example",
        "role": "pup",
        "effort": "medium",
        "parent_session_id": "harness:beta-lead-1",
        "status": "done",
        "started_at": _iso(_NOW - datetime.timedelta(hours=2)),
        "updated_at": _iso(_NOW - datetime.timedelta(hours=1)),
        "finished_at": _iso(_NOW - datetime.timedelta(hours=1)),
        "duration_s": 200.0,
        "usage": None,
    }
    base.update(overrides)
    return base


def _usage(input_tokens=0, cache_read=0, cache_creation=0, output_tokens=0, thinking=None):
    usage = {
        "input_tokens": input_tokens,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_creation,
        "output_tokens": output_tokens,
    }
    if thinking is not None:
        usage["output_tokens_details"] = {"thinking_tokens": thinking}
    return usage


def _assistant(msg_id, usage=None, blocks=None):
    message = {"id": msg_id, "content": blocks if blocks is not None else []}
    if usage is not None:
        message["usage"] = usage
    return {"type": "assistant", "message": message}


def _assistant_tool(msg_id, tid, name, tool_input=None, usage=None):
    block = {"type": "tool_use", "id": tid, "name": name, "input": tool_input or {}}
    return _assistant(msg_id, usage=usage, blocks=[block])


def _tool_result(tid, text="", is_error=False):
    return {
        "type": "user",
        "message": {"content": [{
            "type": "tool_result", "tool_use_id": tid,
            "is_error": is_error, "content": text,
        }]},
    }


def _tool_result_blocks(tid, text="", is_error=False):
    return {
        "type": "user",
        "message": {"content": [{
            "type": "tool_result", "tool_use_id": tid,
            "is_error": is_error, "content": [{"type": "text", "text": text}],
        }]},
    }


def _result(subtype="success", num_turns=5, duration_ms=10000, cost=0.01, usage=None, is_error=False):
    return {
        "type": "result",
        "subtype": subtype,
        "num_turns": num_turns,
        "duration_ms": duration_ms,
        "total_cost_usd": cost,
        "is_error": is_error,
        "usage": usage if usage is not None else {},
    }


def _audit(runs_dir, **kwargs):
    kwargs.setdefault("now", _NOW)
    return retro.audit_runs(runs_dir=runs_dir, **kwargs)


def _run_by_id(report, run_id):
    for run in report["runs"]:
        if run["run_id"] == run_id:
            return run
    raise AssertionError(f"run {run_id!r} missing from report")


class TestCleanLocalRun(unittest.TestCase):
    """A clean done local-basalt Pup: free locally, real numbers recovered."""

    def test_clean_local_run_metrics(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            targeted_text = "\n".join(f"{i}: code line" for i in range(1, 81))
            events = [
                _assistant("m1", usage=_usage(15000, 100000, 5000, 2200),
                           blocks=[{"type": "text", "text": "planning"}]),
                _assistant_tool("m2", "t1", "Bash", {"command": "git status --short"}),
                _tool_result("t1", " M scripts/retro-audit.py"),
                _assistant_tool("m3", "t2", "Read",
                                {"file_path": "scripts/retro-audit.py", "offset": 10, "limit": 80}),
                _tool_result_blocks("t2", targeted_text),
                _assistant("m4", usage=_usage(14000, 101000, 5000, 2600)),
                _result(num_turns=12, duration_ms=200000, cost=1.85,
                        usage=_usage(15000, 100000, 5000, 9000)),
            ]
            _write_run(runs_dir, "clean-pup", _meta("clean-pup"), events)
            report = _audit(runs_dir)
            run = _run_by_id(report, "clean-pup")

            self.assertEqual(run["status"], "done")
            # Local model: zero actual spend, the raw cost is what was avoided.
            self.assertEqual(run["actual_cost_usd"], 0.0)
            self.assertEqual(run["avoided_api_usd"], 1.85)
            self.assertEqual(run["true_turns"], 12)
            self.assertEqual(run["output_tokens"], 9000)
            self.assertEqual(run["max_context_tokens"], 120000)
            self.assertEqual(run["context_window"], 262144)
            self.assertAlmostEqual(run["max_context_pct"], 45.8, places=1)
            self.assertEqual(run["effective_tok_s"], 45.0)
            self.assertEqual(run["duration_s"], 200.0)
            self.assertEqual(run["candidate_buckets"], [])
            self.assertEqual(run["read_bloat_count"], 0)
            self.assertFalse(any(r["run_id"] == "clean-pup" for r in report["flagged_runs"]))


class TestMultiResultRun(unittest.TestCase):
    """error_max_turns + wrap-up + resume results beat a historical buggy meta
    (num_turns 1, double-counted input_tokens) by reading the events file."""

    def test_events_override_buggy_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            events = [
                _assistant("m1", usage=_usage(40000, 120000, 10000, 3000),
                           blocks=[{"type": "text", "text": "working"}]),
                _assistant_tool("m2", "t1", "Bash", {"command": "python -m pytest tests/"}),
                _tool_result("t1", "ok"),
                _assistant("m3", usage=_usage(41000, 121000, 10000, 2500)),
                _assistant("m4", usage=_usage(42000, 122000, 10000, 2800)),
                _assistant("m5", usage=_usage(43000, 123000, 10000, 2000)),
                _assistant("m6", usage=_usage(44000, 124000, 10000, 3200)),
                _result(subtype="error_max_turns", num_turns=46, duration_ms=199390, cost=4.55,
                        usage=_usage(100000, 3000000, 50000, 20000)),
                _result(subtype="success", num_turns=1, duration_ms=5000, cost=4.90,
                        usage=_usage(5000, 100000, 0, 2000)),
                _result(subtype="success", num_turns=31, duration_ms=150000, cost=7.28,
                        usage=_usage(30000, 749075, 0, 34014)),
            ]
            buggy_meta = _meta(
                "multi-result", status="partial", hit_max_turns=False, duration_s=199.39,
                usage={
                    "num_turns": 1,
                    "usage": {
                        "input_tokens": 4120192,
                        "cache_read_input_tokens": 3849075,
                        "cache_creation_input_tokens": 221117,
                        "output_tokens": 56014,
                    },
                    "total_cost_usd": 4.55,
                },
            )
            _write_run(runs_dir, "multi-result", buggy_meta, events)
            report = _audit(runs_dir)
            run = _run_by_id(report, "multi-result")

            self.assertEqual(run["result_count"], 3)
            self.assertEqual(run["true_turns"], 78)  # 46 + 1 + 31, not the meta's 1
            # Summed per-invocation counters; the meta's inflated 4120192 is ignored.
            self.assertEqual(run["input_tokens"], 135000)
            self.assertEqual(run["cache_read_tokens"], 3849075)
            self.assertEqual(run["output_tokens"], 56014)
            self.assertTrue(run["hit_max_turns"])
            # Summed result durations (354.39s) beat the stale meta duration.
            self.assertEqual(run["duration_s"], 354.39)
            self.assertAlmostEqual(run["effective_tok_s"], 158.1, places=1)
            # Cumulative resume cost 4.55 -> 4.90 -> 7.28 is avoided API spend.
            self.assertEqual(run["actual_cost_usd"], 0.0)
            self.assertEqual(run["avoided_api_usd"], 7.28)


class TestBlockedRun(unittest.TestCase):
    """A blocked Pup with permission-denied Bash errors and a blocker summary."""

    def test_blocked_run_tags_test_loop_friction(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            events = [
                _assistant_tool("m1", "b1", "Bash", {"command": "python -m pytest tests/test_x.py -q"}),
                _tool_result("b1",
                             "Permission for this bash command was denied.\n"
                             "Command: python -m pytest tests/test_x.py -q\n"
                             "Add an allow rule or rerun with approval.",
                             is_error=True),
                _assistant_tool("m2", "b2", "Bash", {"command": "pytest tests/test_x.py -q"}),
                _tool_result("b2",
                             "Permission for this bash command was denied.\n"
                             "Command: pytest tests/test_x.py -q",
                             is_error=True),
                _assistant("m3", usage=_usage(20000, 80000, 0, 800),
                           blocks=[{"type": "text", "text": "Blocked; reporting."}]),
                _result(num_turns=8, duration_ms=60000, cost=0.9,
                        usage=_usage(20000, 80000, 0, 800)),
            ]
            meta = _meta(
                "blocked-run", status="blocked",
                blocker_summary="STATUS: BLOCKED - pytest run denied by the permission guard; "
                                "needs an allow rule to run tests.",
            )
            _write_run(runs_dir, "blocked-run", meta, events)
            report = _audit(runs_dir)
            run = _run_by_id(report, "blocked-run")

            self.assertEqual(run["status"], "blocked")
            self.assertEqual(run["tool_errors_total"], 2)
            self.assertIn("test_loop_friction", run["candidate_buckets"])
            # test_loop_friction already fired, so brief_or_capability stays off.
            self.assertNotIn("brief_or_capability", run["candidate_buckets"])
            signatures = run["top_error_signatures"]
            self.assertEqual(len(signatures), 1)
            self.assertIn("Permission", signatures[0]["signature"])
            self.assertEqual(signatures[0]["count"], 2)
            self.assertTrue(any(r["run_id"] == "blocked-run" for r in report["flagged_runs"]))


class TestEditRetryLoop(unittest.TestCase):
    """Consecutive failed Edits on the same file are counted as retries."""

    def test_edit_retries_and_friction(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            edit_input = {"file_path": "src/app.py", "old_string": "x = 1", "new_string": "x = 2"}
            events = [
                _assistant_tool("m1", "e1", "Edit", edit_input),
                _tool_result("e1", "File has not been read yet. Read it first before editing it.",
                             is_error=True),
                _assistant_tool("m2", "e2", "Edit", edit_input),
                _tool_result_blocks("e2", "String to replace not found in file.", is_error=True),
                _assistant_tool("m3", "e3", "Edit", edit_input),
                _tool_result("e3", "String to replace not found in file.", is_error=True),
                _assistant_tool("m4", "e4", "Edit", edit_input),
                _tool_result("e4", "The file src/app.py has been updated successfully."),
                _result(num_turns=10, duration_ms=80000, cost=0.5,
                        usage=_usage(30000, 90000, 0, 1200)),
            ]
            _write_run(runs_dir, "edit-loop", _meta("edit-loop", status="partial"), events)
            report = _audit(runs_dir)
            run = _run_by_id(report, "edit-loop")

            # e1 fails -> e2, e3, e4 each retry the same file; e4 succeeds and clears.
            self.assertEqual(run["edit_retries"], 3)
            self.assertIn("edit_friction", run["candidate_buckets"])
            self.assertEqual(run["tool_errors_by_name"].get("Edit"), 3)


class TestCohorts(unittest.TestCase):
    """Read bloat without source-index vs a targeted-read post-source-index run."""

    def test_cohort_comparison(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            # Pre-cohort run: six full-file large Reads, no source-index.
            pre_events = []
            for i in range(1, 7):
                pre_events.append(
                    _assistant_tool(f"m{i}", f"rd{i}", "Read", {"file_path": f"src/module_{i}.py"})
                )
                pre_events.append(_tool_result(f"rd{i}", _BIG_TEXT))
            pre_events.append(_assistant("m7", usage=_usage(18000, 90000, 0, 1500)))
            pre_events.append(
                _result(num_turns=15, duration_ms=300000, cost=2.1,
                        usage=_usage(20000, 95000, 0, 2000))
            )
            _write_run(runs_dir, "bloat-pup", _meta("bloat-pup", duration_s=300.0), pre_events)

            # Post-cohort run: source-index + codeexec + targeted reads.
            post_events = [
                _assistant_tool("m1", "b1", "Bash",
                                {"command": "python scripts/source-index.py src/app.py"}),
                _tool_result("b1", "src/app.py:42 class Widget:\nsrc/app.py:87 def render():"),
                _assistant_tool("m2", "b2", "Bash",
                                {"command": "codeexec run .wolfepack-tmp/verify_batch.py"}),
                _tool_result("b2", "all checks passed"),
                _assistant_tool("m3", "rd1", "Read",
                                {"file_path": "src/app.py", "offset": 40, "limit": 60}),
                _tool_result("rd1", _BIG_TEXT),
                _assistant("m4", usage=_usage(22000, 95000, 0, 1800)),
                _result(num_turns=14, duration_ms=280000, cost=1.95,
                        usage=_usage(22000, 96000, 0, 2200)),
            ]
            _write_run(runs_dir, "clean-post", _meta("clean-post", duration_s=280.0), post_events)

            report = _audit(runs_dir)
            pre = _run_by_id(report, "bloat-pup")
            post = _run_by_id(report, "clean-post")

            self.assertEqual(pre["cohort"], "pre-source-index")
            self.assertEqual(pre["read_bloat_count"], 6)
            self.assertFalse(pre["used_source_index"])
            self.assertIn("context_bloat", pre["candidate_buckets"])

            self.assertEqual(post["cohort"], "post-source-index")
            self.assertEqual(post["read_bloat_count"], 0)
            self.assertTrue(post["used_source_index"])
            self.assertTrue(post["used_codeexec"])
            self.assertEqual(post["source_index_calls"], 1)
            self.assertEqual(post["codeexec_calls"], 1)
            self.assertEqual(post["candidate_buckets"], [])

            self.assertIn("pre-source-index", report["by_cohort"])
            self.assertIn("post-source-index", report["by_cohort"])
            self.assertEqual(report["by_cohort"]["pre-source-index"]["counts"]["total"], 1)
            self.assertEqual(report["by_cohort"]["post-source-index"]["counts"]["total"], 1)

            markdown = retro.render_markdown(report)
            self.assertIn("## Cohort comparison", markdown)
            self.assertIn("pre-source-index", markdown)
            self.assertIn("post-source-index", markdown)


class TestCloudCost(unittest.TestCase):
    """OpenRouter models price from token usage + rate table; native cloud keeps CLI cost."""

    def test_openrouter_glm_flash_uses_token_rate_table_not_anthropic_raw_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            model = "OpenRouter/z-ai/glm-5.3-flash"
            events = [
                _assistant("m1", usage=_usage(12000, 40000, 0, 900),
                           blocks=[{"type": "text", "text": "reviewing"}]),
                _result(num_turns=6, duration_ms=45000, cost=0.42,
                        usage=_usage(12000, 40000, 0, 900)),
            ]
            _write_run(runs_dir, "cloud-run",
                       _meta("cloud-run", model=model, resolved_model=model), events)
            report = _audit(runs_dir)
            run = _run_by_id(report, "cloud-run")

            # (12000*0.074 + 40000*0.02 + 900*0.24) / 1e6 = 0.001904 -> 0.0019
            self.assertFalse(run["is_local"])
            self.assertTrue(run["is_openrouter"])
            self.assertEqual(run["pricing_source"], "openrouter_table")
            self.assertEqual(run["openrouter_pricing_key"], "glm")
            self.assertEqual(run["raw_cost_usd"], 0.42)
            self.assertEqual(run["actual_openrouter_usd"], 0.0019)
            self.assertEqual(run["actual_cost_usd"], 0.0019)
            self.assertEqual(run["avoided_claude_equiv_usd"], 0.4181)
            self.assertEqual(run["avoided_api_usd"], 0.4181)
            self.assertEqual(run["context_window"], 200000)
            self.assertEqual(report["overall"]["actual_cost_usd_total"], 0.0019)
            self.assertEqual(report["overall"]["actual_openrouter_usd_total"], 0.0019)
            self.assertEqual(report["overall"]["avoided_claude_equiv_usd_total"], 0.4181)
            self.assertEqual(report["overall"]["raw_claude_equiv_usd_total"], 0.42)

    def test_all_five_openrouter_models_vs_local_and_native_claude(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            # Identical token shape across all models so relative OpenRouter
            # rates vs Anthropic raw_cost_usd ($3.50) are easy to verify:
            # 100k input, 1M cache_read, 50k cache_write, 20k output.
            toks = _usage(100_000, 1_000_000, 50_000, 20_000)
            cases = [
                ("or-qwen4", "qwen4", "OpenRouter/qwen/qwen4-35b-a3b", "qwen4", 0.008),
                ("or-deepseek", "deepseek", "OpenRouter/deepseek/deepseek-v4.1-flash[1m]", "deepseek", 0.0351),
                ("or-deepseek-pro", "deepseek-v4-pro", "OpenRouter/deepseek/deepseek-v4-pro", "deepseek-v4-pro", 0.134),
                ("or-glm", "glm", "OpenRouter/z-ai/glm-5.3-flash[1m]", "glm", 0.0359),
                ("or-glm-pro", "glm-pro", "OpenRouter/z-ai/glm-5.4", "glm-pro", 0.558),
            ]
            for rid, model, resolved, _, _ in cases:
                _write_run(
                    runs_dir,
                    rid,
                    _meta(rid, model=model, resolved_model=resolved),
                    [_result(num_turns=10, duration_ms=60000, cost=3.50, usage=toks)],
                )

            # Local bare NVFP4 quant must stay $0 local (never matched as OpenRouter qwen4).
            _write_run(
                runs_dir,
                "local-nvfp4",
                _meta("local-nvfp4", model="Qwen4-35B-A3B-NVFP4", resolved_model="basalt/Qwen4-35B-A3B-NVFP4"),
                [_result(num_turns=10, duration_ms=60000, cost=3.50, usage=toks)],
            )
            # Native Claude cloud run keeps CLI-reported Anthropic cost (not OpenRouter).
            _write_run(
                runs_dir,
                "native-claude",
                _meta("native-claude", model="claude-sonnet", resolved_model="Anthropic/claude-sonnet"),
                [_result(num_turns=10, duration_ms=60000, cost=2.25, usage=toks)],
            )

            report = _audit(runs_dir)
            for rid, _, _, expected_key, expected_or in cases:
                run = _run_by_id(report, rid)
                self.assertTrue(run["is_openrouter"], rid)
                self.assertFalse(run["is_local"], rid)
                self.assertEqual(run["pricing_source"], "openrouter_table", rid)
                self.assertEqual(run["openrouter_pricing_key"], expected_key, rid)
                self.assertAlmostEqual(run["actual_openrouter_usd"], expected_or, places=4, msg=rid)
                self.assertAlmostEqual(run["actual_cost_usd"], expected_or, places=4, msg=rid)
                self.assertEqual(run["raw_cost_usd"], 3.50, rid)
                self.assertAlmostEqual(
                    run["avoided_claude_equiv_usd"], round(3.50 - expected_or, 4), places=4, msg=rid
                )
                # Actual OpenRouter cash spend is substantially below Claude CLI's raw Anthropic cost.
                self.assertLess(run["actual_openrouter_usd"], run["raw_cost_usd"] * 0.25, rid)

            # Verify Markdown model table header, separator, and data rows have matching column counts.
            model_lines = retro._render_model_table(report["by_model"])
            header_cols = model_lines[0].count("|") - 1
            sep_cols = model_lines[1].count("|") - 1
            row_cols = model_lines[2].count("|") - 1
            self.assertEqual(header_cols, 13)
            self.assertEqual(sep_cols, header_cols)
            self.assertEqual(row_cols, header_cols)

            loc = _run_by_id(report, "local-nvfp4")
            self.assertTrue(loc["is_local"])
            self.assertFalse(loc["is_openrouter"])
            self.assertEqual(loc["actual_cost_usd"], 0.0)
            self.assertEqual(loc["actual_openrouter_usd"], 0.0)
            self.assertEqual(loc["avoided_claude_equiv_usd"], 3.50)

            claude = _run_by_id(report, "native-claude")
            self.assertFalse(claude["is_local"])
            self.assertFalse(claude["is_openrouter"])
            self.assertEqual(claude["pricing_source"], "cli_reported")
            self.assertEqual(claude["actual_openrouter_usd"], 0.0)
            self.assertEqual(claude["actual_cost_usd"], 2.25)
            self.assertEqual(claude["avoided_claude_equiv_usd"], 0.0)

            expected_or_total = round(sum(c[4] for c in cases), 4)
            self.assertAlmostEqual(report["overall"]["actual_openrouter_usd_total"], expected_or_total, places=4)
            self.assertAlmostEqual(report["overall"]["actual_cost_usd_total"], round(expected_or_total + 2.25, 4), places=4)

            md = retro.render_markdown(report)
            self.assertIn("Actual OpenRouter spend ($)", md)
            self.assertIn("Avoided Claude-equiv spend ($)", md)
            self.assertIn("Actual OR $", md)
            self.assertIn("Avoided Claude-equiv $", md)

    def test_bare_openrouter_aliases_and_frontier_routing_boundary(self):
        # Bare OpenRouter aliases without resolved_model still use OpenRouter rates.
        for alias, expected_key in (
            ("qwen4", "qwen4"),
            ("deepseek", "deepseek"),
            ("deepseek-v4-pro", "deepseek-v4-pro"),
            ("glm", "glm"),
            ("glm-pro", "glm-pro"),
        ):
            rates, key = retro._openrouter_rate_for_model(alias, "")
            self.assertIsNotNone(rates, alias)
            self.assertEqual(key, expected_key, alias)

        # Native Antigravity/Codex runs without OpenRouter/ prefix stay non-OpenRouter,
        # while OpenRouter-routed frontier runs use OPENROUTER_FRONTIER_RATES.
        self.assertEqual(retro._openrouter_rate_for_model("antigravity-pro", ""), (None, None))
        or_rates, or_key = retro._openrouter_rate_for_model(
            "antigravity-pro", "OpenRouter/google/gemini-4-neon"
        )
        self.assertIsNotNone(or_rates)
        self.assertEqual(or_key, "antigravity-pro")

        # Local models never match OpenRouter rates even if "qwen4" is in the name.
        self.assertEqual(
            retro._openrouter_rate_for_model("local-basalt", "basalt/qwen4-35b-a3b"),
            (None, None),
        )
        self.assertEqual(
            retro._openrouter_rate_for_model("local-vllm", "vLLM/qwen4-35b-a3b"),
            (None, None),
        )


class TestDeniedCommandPrefixes(unittest.TestCase):
    """Extract and rank exact denied command prefixes behind approval errors."""

    def test_extracts_and_ranks_denied_prefixes_across_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            # Run 1: three python -c denials, one git -C status, one normal non-approval test failure.
            r1_events = [
                _assistant_tool("m1", "t1", "Bash", {"command": 'python -c "import sys; print(1)"'}),
                _tool_result("t1", "This command requires approval", is_error=True),
                _assistant_tool("m2", "t2", "Bash", {"command": 'python3 -c "import pathlib; print(2)"'}),
                _tool_result("t2", "This command requires approval", is_error=True),
                _assistant_tool("m3", "t3", "Bash", {"command": 'python -B -c "raw = 1"'}),
                _tool_result("t3", "This command requires approval", is_error=True),
                _assistant_tool("m4", "t4", "Bash", {"command": 'git -C "C:/code/wt-one" status --short'}),
                _tool_result("t4", "This command requires approval", is_error=True),
                _assistant_tool("m5", "t5", "Bash", {"command": "python -m pytest tests/test_x.py"}),
                _tool_result("t5", "FAILED tests/test_x.py::test_boom - AssertionError", is_error=True),
                _result(num_turns=6, duration_ms=30000, cost=0.5, usage=_usage(5000, 10000, 0, 500)),
            ]
            # Run 2: one python -c, one git -C status (different path -> same bucket),
            # one cd compound, one go -C test, one python -B -m py_compile.
            r2_events = [
                _assistant_tool("m1", "u1", "Bash", {"command": 'python -c "data = 42"'}),
                _tool_result("u1", "This command requires approval", is_error=True),
                _assistant_tool("m2", "u2", "Bash", {"command": 'git -C "C:/code/wt-two" status'}),
                _tool_result("u2", "This command requires approval", is_error=True),
                _assistant_tool("m3", "u3", "Bash", {"command": 'cd "C:/code/wt-two" && python -m pytest'}),
                _tool_result("u3", "This command requires approval", is_error=True),
                _assistant_tool("m4", "u4", "Bash", {"command": 'go -C "C:/code/wt-two/packages/howl" test ./...'}),
                _tool_result("u4", "This command requires approval", is_error=True),
                _assistant_tool("m5", "u5", "Bash", {"command": "python -B -m py_compile scripts/retro-audit.py"}),
                _tool_result("u5", "This command requires approval", is_error=True),
                _result(num_turns=7, duration_ms=40000, cost=0.6, usage=_usage(6000, 12000, 0, 600)),
            ]
            _write_run(runs_dir, "denial-1", _meta("denial-1", status="partial"), r1_events)
            _write_run(runs_dir, "denial-2", _meta("denial-2", status="blocked"), r2_events)

            report = _audit(runs_dir)
            r1 = _run_by_id(report, "denial-1")
            r2 = _run_by_id(report, "denial-2")

            # Normal pytest failure in r1 must NOT be counted as an approval denial.
            self.assertEqual(r1["tool_errors_total"], 5)
            self.assertEqual(r1["approval_denials_total"], 4)
            self.assertEqual(
                r1["denied_command_prefixes"],
                [
                    {"prefix": "python -c", "count": 3},
                    {"prefix": "git -C <dir> status", "count": 1},
                ],
            )
            self.assertEqual(r2["approval_denials_total"], 5)

            self.assertEqual(report["overall"]["approval_denials_total"], 9)
            self.assertEqual(report["overall"]["approval_denials_per_run"], 4.5)

            top = report["top_denied_prefixes"]
            self.assertEqual(top, report["overall"]["top_denied_prefixes"])
            self.assertEqual(top[0], {"prefix": "python -c", "count": 4, "runs": 2})
            self.assertEqual(top[1], {"prefix": "git -C <dir> status", "count": 2, "runs": 2})
            remaining = {item["prefix"]: (item["count"], item["runs"]) for item in top[2:]}
            self.assertEqual(remaining["cd <dir> && python"], (1, 1))
            self.assertEqual(remaining["go -C <dir> test"], (1, 1))
            self.assertEqual(remaining["python -B -m py_compile"], (1, 1))

            md = retro.render_markdown(report)
            self.assertIn("## Top denied command prefixes", md)
            self.assertIn("`python -c`", md)
            self.assertIn("`git -C <dir> status`", md)
            self.assertIn("`cd <dir> && python`", md)
            self.assertIn("Approval denials", md)

    def test_denied_command_prefix_edge_cases(self):
        cases = [
            ("Bash", {"command": "python - <<'EOF'\nprint(1)\nEOF"}, "python - <<"),
            ("Bash", {"command": 'git -C "C:/code/wt" branch --list "rowan/*"'}, "git -C <dir> branch --list"),
            ("Bash", {"command": "git --no-pager diff --stat"}, "git --no-pager diff"),
            ("Bash", {"command": "python -B scripts/sync-skills.py --check"}, "python -B scripts/sync-skills.py"),
            ("Bash", {"command": "python .wolfepack-tmp/verify_foo.py"}, "python .wolfepack-tmp/*"),
            ("PowerShell", {"command": 'cd "C:\\code\\wt"; pytest -q'}, "cd <dir> ; pytest"),
            ("Bash", {"command": "python .wolfepack-tmp/verify.py && echo ok"}, "python .wolfepack-tmp/* (compound)"),
            ("Bash", {"command": "python scripts/source-index.py foo.py | head -n 40"}, "python scripts/source-index.py (compound)"),
            ("Bash", {"command": "git status\npytest -q"}, "git status (compound)"),
            ("Bash", {"command": "awk 'NR>=10&&NR<=20' packages/wolfeden/index.html"}, "awk"),
            ("Edit", {"file_path": "foo.py"}, "[Edit]"),
        ]
        for tool_name, tool_input, expected in cases:
            self.assertEqual(
                retro._denied_command_prefix(tool_name, tool_input),
                expected,
                f"{tool_name} {tool_input}",
            )

    def test_os_permission_error_is_not_counted_as_approval_denial(self):
        self.assertTrue(retro._is_approval_denial("This command requires approval"))
        self.assertTrue(retro._is_approval_denial("Permission for this bash command was denied."))
        self.assertTrue(retro._is_approval_denial("Claude requested permissions to use Bash, but you haven't granted it yet."))
        self.assertFalse(retro._is_approval_denial("PermissionError: [Errno 13] Permission denied: '/etc/shadow'"))
        self.assertFalse(retro._is_approval_denial("OSError: [WinError 5] Access is denied (permission check failed)"))
        self.assertFalse(retro._is_approval_denial("EACCES: permission denied, open '/root/secret'"))


class TestFilters(unittest.TestCase):
    """--model / --role / --parent / --since / --until filtering."""

    def _build(self, runs_dir):
        _write_run(runs_dir, "f1", _meta(
            "f1",
            started_at=_iso(_NOW - datetime.timedelta(hours=1)),
            updated_at=_iso(_NOW - datetime.timedelta(minutes=30)),
        ))
        _write_run(runs_dir, "f2", _meta(
            "f2",
            model="OpenRouter/z-ai/glm-5.3-flash",
            resolved_model="OpenRouter/z-ai/glm-5.3-flash",
            role="reviewer",
            parent_session_id="beta-2",
            started_at=_iso(_NOW - datetime.timedelta(hours=48)),
        ))
        _write_run(runs_dir, "f3", _meta(
            "f3",
            model="local-vllm/qwen4-35b",
            resolved_model="vllm/qwen4-35b",
            parent_session_id=None,
            started_at=_iso(_NOW - datetime.timedelta(hours=2)),
        ))

    def _ids(self, report):
        return sorted(run["run_id"] for run in report["runs"])

    def test_since_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            self._build(runs_dir)
            report = _audit(runs_dir)  # default 24h window
            self.assertEqual(self._ids(report), ["f1", "f3"])
            report = _audit(runs_dir, since="72h")
            self.assertEqual(self._ids(report), ["f1", "f2", "f3"])

    def test_until_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            self._build(runs_dir)
            # f1 started 60m ago (after the 90m cut), f3 started 120m ago (before it).
            report = _audit(runs_dir, since="24h", until="90m")
            self.assertEqual(self._ids(report), ["f3"])

    def test_model_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            self._build(runs_dir)
            report = _audit(runs_dir, since="72h", model="glm")
            self.assertEqual(self._ids(report), ["f2"])
            report = _audit(runs_dir, since="72h", model="GLM")
            self.assertEqual(self._ids(report), ["f2"])
            report = _audit(runs_dir, since="72h", model="basalt")
            self.assertEqual(self._ids(report), ["f1"])

    def test_role_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            self._build(runs_dir)
            report = _audit(runs_dir, since="72h", role="reviewer")
            self.assertEqual(self._ids(report), ["f2"])
            report = _audit(runs_dir, since="72h", role="pup")
            self.assertEqual(self._ids(report), ["f1", "f3"])
            report = _audit(runs_dir, since="72h", role="all")
            self.assertEqual(self._ids(report), ["f1", "f2", "f3"])

    def test_parent_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            self._build(runs_dir)
            # With and without the harness: prefix, plus substring matching.
            report = _audit(runs_dir, since="72h", parent="harness:beta-lead-1")
            self.assertEqual(self._ids(report), ["f1"])
            report = _audit(runs_dir, since="72h", parent="beta-2")
            self.assertEqual(self._ids(report), ["f2"])
            report = _audit(runs_dir, since="72h", parent="beta")
            self.assertEqual(self._ids(report), ["f1", "f2"])


class TestMtimePrefilter(unittest.TestCase):
    """wp-8zf.4: the --since mtime pre-filter skips old runs without reading them.

    Invariant under test: every write to a run's files happens at or after
    started_at, so newest(mtime) < since - slack proves the run is outside the
    window and neither .meta.json nor .events.jsonl needs to be opened. The
    --until upper bound is never mtime-skippable: files can be touched after
    the run finished.
    """

    @staticmethod
    def _age(path, seconds):
        """Backdate ``path``'s mtime by ``seconds`` relative to module _NOW."""
        ts = _NOW.timestamp() - seconds
        os.utime(path, (ts, ts))

    def test_old_run_skipped_without_opening_or_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            _write_run(runs_dir, "fresh", _meta("fresh"), [_result()])
            # 10-day-old run, backdated on disk. Its meta is deliberately
            # unparseable: if the pre-filter ever reads it, the run surfaces
            # with empty identity fields and the spy assertions below fail.
            (runs_dir / "ancient.meta.json").write_text("{ oops not json", encoding="utf-8")
            (runs_dir / "ancient.events.jsonl").write_text(
                json.dumps(_result()) + "\n", encoding="utf-8"
            )
            self._age(runs_dir / "ancient.meta.json", 10 * 86400)
            self._age(runs_dir / "ancient.events.jsonl", 10 * 86400)

            loaded, parsed = [], []
            real_load, real_parse = retro._load_meta, retro.parse_events

            def spy_load(path):
                loaded.append(path)
                return real_load(path)

            def spy_parse(path):
                parsed.append(path)
                return real_parse(path)

            with mock.patch.object(retro, "_load_meta", spy_load), \
                    mock.patch.object(retro, "parse_events", spy_parse):
                report = _audit(runs_dir)  # default 24h window

            self.assertEqual(sorted(r["run_id"] for r in report["runs"]), ["fresh"])
            self.assertEqual(report["files_scanned"], 2)
            self.assertEqual(report["files_mtime_skipped"], 1)
            # The ancient run's files were never opened or parsed.
            self.assertEqual([p.name for p in loaded], ["fresh.meta.json"])
            self.assertEqual([p.name for p in parsed], ["fresh.events.jsonl"])

    def test_boundary_run_within_slack_is_inspected_not_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            # started_at 30m before the 24h window start: inside the 1h slack,
            # so the pre-filter must NOT skip it; _run_timestamp decides.
            edge_started = _iso(_NOW - datetime.timedelta(hours=24, minutes=30))
            _write_run(runs_dir, "edge", _meta(
                "edge", started_at=edge_started, updated_at=edge_started,
                finished_at=edge_started,
            ), raw_events="")
            self._age(runs_dir / "edge.meta.json", 24 * 3600 + 30 * 60)
            self._age(runs_dir / "edge.events.jsonl", 24 * 3600 + 30 * 60)
            # started_at 30m inside the window: included, mtime fresh.
            in_started = _iso(_NOW - datetime.timedelta(hours=23, minutes=30))
            _write_run(runs_dir, "in-window", _meta(
                "in-window", started_at=in_started, updated_at=in_started,
                finished_at=in_started,
            ))
            # started_at 90m before the window start: outside the slack, skipped.
            out_started = _iso(_NOW - datetime.timedelta(hours=25, minutes=30))
            _write_run(runs_dir, "out", _meta(
                "out", started_at=out_started, updated_at=out_started,
                finished_at=out_started,
            ), raw_events="")
            self._age(runs_dir / "out.meta.json", 25 * 3600 + 30 * 60)
            self._age(runs_dir / "out.events.jsonl", 25 * 3600 + 30 * 60)

            loaded = []
            real_load = retro._load_meta

            def spy_load(path):
                loaded.append(path)
                return real_load(path)

            with mock.patch.object(retro, "_load_meta", spy_load):
                report = _audit(runs_dir)

            # "edge" (started 30m before since) is excluded by _run_timestamp,
            # but only after its meta was actually read; "out" never was.
            self.assertEqual([r["run_id"] for r in report["runs"]], ["in-window"])
            self.assertEqual(report["files_scanned"], 3)
            self.assertEqual(report["files_mtime_skipped"], 1)
            self.assertEqual(
                sorted(p.name for p in loaded),
                ["edge.meta.json", "in-window.meta.json"],
            )

    def test_recent_mtime_old_start_is_filtered_before_events_parse(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            # Started 10 days ago but touched just now (e.g. a blocker note
            # appended post-run): recent mtime keeps it past the pre-filter,
            # and _run_timestamp must exclude it before parse_events runs.
            _write_run(runs_dir, "touched", _meta(
                "touched",
                started_at=_iso(_NOW - datetime.timedelta(days=10)),
                updated_at=_iso(_NOW),
            ), [_result()])
            # File mtimes stay "now" (default): newer than the cutoff.

            parsed = []
            real_parse = retro.parse_events

            def spy_parse(path):
                parsed.append(path)
                return real_parse(path)

            with mock.patch.object(retro, "parse_events", spy_parse):
                report = _audit(runs_dir)

            self.assertEqual(report["runs"], [])
            self.assertEqual(report["files_scanned"], 1)
            self.assertEqual(report["files_mtime_skipped"], 0)
            # The events file was never opened: the window filter precedes it.
            self.assertEqual(parsed, [])

    def test_until_bound_never_skips_on_newer_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            # Started 18h ago (inside [24h, 12h]) but touched after `until`
            # (post-run annotation): mtime > until must NOT skip it -- only
            # the --since lower bound is mtime-skippable.
            _write_run(runs_dir, "annotated", _meta(
                "annotated",
                started_at=_iso(_NOW - datetime.timedelta(hours=18)),
                updated_at=_iso(_NOW - datetime.timedelta(hours=17)),
                finished_at=_iso(_NOW - datetime.timedelta(hours=17)),
            ), [_result()])
            # File mtimes stay "now", newer than until.

            report = _audit(runs_dir, since="24h", until="12h")

            self.assertEqual([r["run_id"] for r in report["runs"]], ["annotated"])
            self.assertEqual(report["files_scanned"], 1)
            self.assertEqual(report["files_mtime_skipped"], 0)

    def test_absent_since_disables_mtime_skipping(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            _write_run(runs_dir, "ancient", _meta(
                "ancient",
                started_at=_iso(_NOW - datetime.timedelta(days=10)),
            ), raw_events="")
            self._age(runs_dir / "ancient.meta.json", 10 * 86400)
            self._age(runs_dir / "ancient.events.jsonl", 10 * 86400)

            # since="" parses to None: no lower bound, so nothing is skipped.
            report = _audit(runs_dir, since="")
            self.assertEqual([r["run_id"] for r in report["runs"]], ["ancient"])
            self.assertEqual(report["files_scanned"], 1)
            self.assertEqual(report["files_mtime_skipped"], 0)

    def test_slack_param_is_configurable(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            # mtime 30m before the window start: inside the default 1h slack.
            _write_run(runs_dir, "edge", _meta(
                "edge",
                started_at=_iso(_NOW - datetime.timedelta(hours=24, minutes=30)),
            ), raw_events="")
            self._age(runs_dir / "edge.meta.json", 24 * 3600 + 30 * 60)
            self._age(runs_dir / "edge.events.jsonl", 24 * 3600 + 30 * 60)

            self.assertEqual(_audit(runs_dir)["files_mtime_skipped"], 0)
            # Zero slack moves the cutoff to exactly `since`: now skipped.
            self.assertEqual(_audit(runs_dir, mtime_slack_sec=0)["files_mtime_skipped"], 1)


class TestMalformedInputs(unittest.TestCase):
    """Corrupt, empty or missing events/meta files never crash the audit."""

    def test_degraded_runs_do_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            # Empty events file: fall back to the meta's own usage numbers.
            _write_run(
                runs_dir, "r-empty",
                _meta("r-empty", usage={
                    "num_turns": 5,
                    "usage": {
                        "input_tokens": 1000,
                        "cache_read_input_tokens": 2000,
                        "cache_creation_input_tokens": 0,
                        "output_tokens": 500,
                    },
                    "total_cost_usd": 0.2,
                }),
                raw_events="",
            )
            # Garbage lines mixed with one valid result line.
            raw = (
                "not json at all\n"
                '{"type": "assistant", "message": {"id": "m1", "content": []}\n'
                "\n"
                '{"type": "result", "subtype": "success", "num_turns": 3, '
                '"duration_ms": 1000, "total_cost_usd": 0.1, '
                '"usage": {"input_tokens": 100, "cache_read_input_tokens": 0, '
                '"cache_creation_input_tokens": 0, "output_tokens": 50}}\n'
            )
            _write_run(runs_dir, "r-garbage", _meta("r-garbage"), raw_events=raw)
            # No events file at all.
            _write_run(runs_dir, "r-missing", _meta("r-missing"))
            # Corrupt meta file: the run still appears, keyed by its filename.
            runs_dir.mkdir(parents=True, exist_ok=True)
            (runs_dir / "r-bad-meta.meta.json").write_text("{ oops not json", encoding="utf-8")

            # role="all": the corrupt meta carries no role, and the default
            # pup/reviewer filter would (correctly) drop it.
            report = _audit(runs_dir, role="all")
            self.assertEqual(
                sorted(r["run_id"] for r in report["runs"]),
                ["r-bad-meta", "r-empty", "r-garbage", "r-missing"],
            )

            empty = _run_by_id(report, "r-empty")
            self.assertEqual(empty["result_count"], 0)
            self.assertEqual(empty["true_turns"], 5)
            self.assertEqual(empty["output_tokens"], 500)
            self.assertEqual(empty["input_tokens"], 1000)
            self.assertEqual(empty["avoided_api_usd"], 0.2)

            garbage = _run_by_id(report, "r-garbage")
            self.assertEqual(garbage["result_count"], 1)
            self.assertEqual(garbage["true_turns"], 3)

            bad_meta = _run_by_id(report, "r-bad-meta")
            self.assertEqual(bad_meta["status"], "")
            self.assertEqual(bad_meta["true_turns"], 0)

    def test_cli_exits_zero_on_bad_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            _write_run(runs_dir, "r-empty", _meta("r-empty"), raw_events="")
            (runs_dir / "r-bad-meta.meta.json").write_text("{ oops", encoding="utf-8")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = retro.main(["--runs-dir", str(runs_dir), "--role", "all", "--markdown"])
            self.assertEqual(code, 0)
            self.assertIn("# Pup / Reviewer Retro Audit", buf.getvalue())

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = retro.main(["--runs-dir", str(runs_dir), "--role", "all", "--json"])
            self.assertEqual(code, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["overall"]["counts"]["total"], 2)

    def test_cli_empty_and_missing_runs_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            empty_dir = root / "empty"
            empty_dir.mkdir()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = retro.main(["--runs-dir", str(empty_dir), "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(buf.getvalue())["overall"]["counts"]["total"], 0)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = retro.main(["--runs-dir", str(root / "nope"), "--json"])
            self.assertEqual(code, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["overall"]["counts"]["total"], 0)
            self.assertTrue(data["warnings"])


class TestTurnBudgetExhaustion(unittest.TestCase):
    """hit_max_turns with a low error rate means the brief was too broad."""

    def test_turn_budget_bucket(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            events = [
                _assistant_tool("m1", "r1", "Read",
                                {"file_path": "src/app.py", "offset": 10, "limit": 50}),
                _tool_result("r1", "File has not been read yet.", is_error=True),
                _assistant("m2", usage=_usage(30000, 100000, 0, 1500)),
                _result(subtype="error_max_turns", num_turns=30, duration_ms=300000, cost=2.0,
                        usage=_usage(30000, 100000, 0, 1500)),
                _result(subtype="success", num_turns=5, duration_ms=20000, cost=2.4,
                        usage=_usage(5000, 20000, 0, 300)),
            ]
            _write_run(runs_dir, "maxturns",
                       _meta("maxturns", status="partial", hit_max_turns=False), events)
            report = _audit(runs_dir)
            run = _run_by_id(report, "maxturns")

            self.assertTrue(run["hit_max_turns"])
            self.assertEqual(run["tool_errors_total"], 1)
            self.assertEqual(run["candidate_buckets"], ["turn_budget_exhaustion"])
            self.assertEqual(run["true_turns"], 35)  # 30 + 5 summed across results
            self.assertEqual(run["duration_s"], 320.0)
            self.assertEqual(run["avoided_api_usd"], 2.4)


class TestHelpers(unittest.TestCase):
    """Unit-level checks for the parsing and aggregation helpers."""

    def test_cumulative_cost_rules(self):
        # runner.go rule: a growing cost replaces, a shrinking cost sums.
        self.assertEqual(
            retro._cumulative_cost([
                {"total_cost_usd": 4.55}, {"total_cost_usd": 4.90}, {"total_cost_usd": 7.28},
            ]),
            7.28,
        )
        self.assertEqual(
            retro._cumulative_cost([{"total_cost_usd": 5.0}, {"total_cost_usd": 2.0}]),
            7.0,
        )
        self.assertEqual(retro._cumulative_cost([]), 0.0)
        self.assertEqual(retro._cumulative_cost([{"nope": True}]), 0.0)

    def test_context_windows(self):
        self.assertEqual(retro._context_window("local-basalt"), 262144)
        self.assertEqual(retro._context_window("basalt/Qwen4-35B"), 262144)
        self.assertEqual(retro._context_window("local-vllm/qwen"), 65536)
        self.assertEqual(retro._context_window("vllm/qwen"), 65536)
        self.assertEqual(retro._context_window("OpenRouter/foo[1m]"), 1000000)
        self.assertEqual(retro._context_window("glm-5.3"), 200000)

    def test_parse_time_spec(self):
        self.assertEqual(retro.parse_time_spec("6h", now=_NOW),
                         _NOW - datetime.timedelta(hours=6))
        self.assertEqual(retro.parse_time_spec("30m", now=_NOW),
                         _NOW - datetime.timedelta(minutes=30))
        self.assertEqual(retro.parse_time_spec("7d", now=_NOW),
                         _NOW - datetime.timedelta(days=7))
        self.assertEqual(retro.parse_time_spec("2026-12-18T20:00:00Z"),
                         datetime.datetime(2026, 12, 18, 20, 0, tzinfo=_UTC))
        self.assertIsNone(retro.parse_time_spec(None))
        with self.assertRaises(ValueError):
            retro.parse_time_spec("not-a-time")

    def test_thinking_token_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            # System deltas win over the character-count estimate.
            events = [
                {"type": "system", "subtype": "thinking_tokens", "estimated_tokens_delta": 120},
                {"type": "system", "subtype": "thinking_tokens", "estimated_tokens_delta": 80},
                _assistant("m1", blocks=[{"type": "thinking", "thinking": "x" * 400}]),
                _result(num_turns=2, duration_ms=1000, cost=0.01),
            ]
            _write_run(runs_dir, "think-sys", _meta("think-sys"), events)
            self.assertEqual(_run_by_id(_audit(runs_dir), "think-sys")["thinking_tokens"], 200)

            # Without system deltas: len(thinking_text) // 4.
            events = [
                _assistant("m1", blocks=[{"type": "thinking", "thinking": "y" * 400}]),
                _result(num_turns=2, duration_ms=1000, cost=0.01),
            ]
            _write_run(runs_dir, "think-chars", _meta("think-chars"), events)
            self.assertEqual(_run_by_id(_audit(runs_dir), "think-chars")["thinking_tokens"], 100)

            # Result details win over everything.
            events = [
                {"type": "system", "subtype": "thinking_tokens", "estimated_tokens_delta": 50},
                _assistant("m1", blocks=[{"type": "thinking", "thinking": "z" * 400}]),
                _result(num_turns=2, duration_ms=1000, cost=0.01,
                        usage=_usage(0, 0, 0, 0, thinking=500)),
            ]
            _write_run(runs_dir, "think-res", _meta("think-res"), events)
            self.assertEqual(_run_by_id(_audit(runs_dir), "think-res")["thinking_tokens"], 500)

    def test_error_signature_truncation(self):
        long_line = "E: " + ("detail " * 60)
        signature = retro._error_signature(long_line)
        self.assertLessEqual(len(signature), 120)
        self.assertTrue(signature.endswith("..."))
        self.assertEqual(retro._error_signature("  spaced   out \nsecond line"), "spaced out")

    def test_unmeasured_assistant_context_does_not_fallback_to_result_sum(self):
        # OpenRouter/cloud runs often omit per-turn assistant usage while the
        # final result sums cache_read_input_tokens across all turns (millions).
        # Peak context MUST stay None (unmeasured), must NOT trip context_bloat,
        # and must be excluded from median/p90 peak ctx % stats.
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            cloud_events = [
                _assistant("m1", usage=_usage(0, 0, 0, 0)),
                _assistant("m2", usage=_usage(0, 0, 0, 0)),
                _result(
                    num_turns=25,
                    duration_ms=90000,
                    cost=1.25,
                    usage=_usage(120000, 6017984, 0, 9000),
                ),
            ]
            _write_run(
                runs_dir,
                "cloud-unmeasured",
                _meta("cloud-unmeasured", model="glm", resolved="OpenRouter/z-ai/glm-5.3-flash"),
                cloud_events,
            )
            local_events = [
                _assistant("m1", usage=_usage(65536, 0, 0, 0)),
                _result(
                    num_turns=5,
                    duration_ms=10000,
                    cost=0.10,
                    usage=_usage(10000, 50000, 0, 1000),
                ),
            ]
            _write_run(runs_dir, "local-measured", _meta("local-measured"), local_events)

            report = _audit(runs_dir)
            cloud = _run_by_id(report, "cloud-unmeasured")
            local = _run_by_id(report, "local-measured")

            self.assertIsNone(cloud["max_context_tokens"])
            self.assertIsNone(cloud["max_context_pct"])
            self.assertNotIn("context_bloat", cloud["candidate_buckets"])

            self.assertEqual(local["max_context_pct"], 25.0)
            self.assertEqual(report["overall"]["max_context_measured_count"], 1)
            self.assertEqual(report["overall"]["median_max_context_pct"], 25.0)
            self.assertEqual(report["overall"]["p90_max_context_pct"], 25.0)

            # A group with zero measured runs yields None rather than 0.0 / >1000%.
            self.assertEqual(report["by_model"]["glm"]["max_context_measured_count"], 0)
            self.assertIsNone(report["by_model"]["glm"]["median_max_context_pct"])
            self.assertIsNone(report["by_model"]["glm"]["p90_max_context_pct"])

            md = retro.render_markdown(report)
            self.assertIn("Peak ctx % coverage", md)
            self.assertIn("1 of 2 runs", md)

    def test_output_tokens_estimated_passthrough_without_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            _write_run(
                runs_dir,
                "in-flight",
                _meta(
                    "in-flight",
                    status="stopped",
                    usage={
                        "num_turns": 3,
                        "output_tokens_estimated": True,
                        "usage": {"input_tokens": 20000, "output_tokens": 450},
                    },
                ),
                raw_events="",
            )
            report = _audit(runs_dir)
            run = _run_by_id(report, "in-flight")
            self.assertTrue(run["output_tokens_estimated"])
            self.assertEqual(run["output_tokens"], 450)


if __name__ == "__main__":
    unittest.main()
