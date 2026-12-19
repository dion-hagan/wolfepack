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
import pathlib
import tempfile
import unittest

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
    """Cloud API models book real spend; nothing is avoided."""

    def test_cloud_model_cost(self):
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

            self.assertFalse(run["is_local"])
            self.assertEqual(run["actual_cost_usd"], 0.42)
            self.assertEqual(run["avoided_api_usd"], 0.0)
            self.assertEqual(run["context_window"], 200000)
            self.assertEqual(report["overall"]["actual_cost_usd_total"], 0.42)
            self.assertEqual(report["overall"]["avoided_api_usd_total"], 0.0)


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
