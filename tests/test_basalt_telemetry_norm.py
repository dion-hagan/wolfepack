"""Hermetic tests for local-basalt telemetry normalization (wp-vvg.6).

Verifies:
1. ``_normalize_basalt_model`` / ``_normalize_basalt_pair`` / ``_is_basalt_endpoint_url``.
2. ``_enrich_harness_entry`` and ``_load_session_meta_light`` normalize live,
   historical bare ``qwen4-35b-a3b``, and disk-indexed runs to ``basalt/<id>``
   while preserving custom Basalt model suffixes, ``local-vllm``, and real
   cloud mismatches.
3. ``_compute_usage_report`` (both harness and CCR branches) and
   ``_compute_pack_usage_analytics`` attribute Basalt cleanly and keep Basalt
   and vLLM separate when both run ``qwen4-35b-a3b``.
4. Frontend JS helpers in ``packages/wolfeden/index.html`` display
   ``basalt/qwen4-35b-a3b`` unmistakably and map Basalt rows/sessions to
   ``local-basalt`` rather than ``local-vllm``.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _d in (str(ROOT), str(WOLFEDEN_DIR)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import server as _server  # noqa: E402

INDEX_HTML = WOLFEDEN_DIR / "index.html"


def _iso_offset(hours: float = 0.0) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class TestBasaltTelemetryHelpers(unittest.TestCase):
    def test_is_basalt_endpoint_url(self):
        with mock.patch.dict(os.environ, {"WOLFEPACK_BASALT_URL": "", "BASALT_URL": ""}, clear=False):
            self.assertTrue(_server._is_basalt_endpoint_url("http://127.0.0.1:8085"))
            self.assertTrue(_server._is_basalt_endpoint_url("http://127.0.0.1:8085/v1"))
            self.assertTrue(_server._is_basalt_endpoint_url("127.0.0.1:8085"))
            self.assertFalse(_server._is_basalt_endpoint_url("http://127.0.0.1:8100/v1"))
            self.assertFalse(_server._is_basalt_endpoint_url("https://openrouter.ai/api/v1"))
            self.assertFalse(_server._is_basalt_endpoint_url(""))

        with mock.patch.dict(os.environ, {"WOLFEPACK_BASALT_URL": "http://10.0.0.8:9085/v1"}, clear=False):
            self.assertTrue(_server._is_basalt_endpoint_url("http://10.0.0.8:9085/v1/models"))
            self.assertFalse(_server._is_basalt_endpoint_url("http://10.0.0.8:8100/v1"))

    def test_normalize_basalt_model_cases(self):
        cases = [
            # Bare Qwen4 on local-basalt -> basalt/qwen4-35b-a3b
            ("qwen4-35b-a3b", {"requested_model": "local-basalt"}, "basalt/qwen4-35b-a3b"),
            ("qwen4-35b-a3b", {"resolved_model": "basalt/qwen4-35b-a3b"}, "basalt/qwen4-35b-a3b"),
            # Preserves alternate Basalt model family suffix
            ("mistral-5-nano", {"requested_model": "local-basalt"}, "basalt/mistral-5-nano"),
            ("gemma-4-27b", {"provider": "Basalt"}, "basalt/gemma-4-27b"),
            # Endpoint :8085 triggers Basalt normalization
            ("qwen4-35b-a3b", {"endpoint": "http://127.0.0.1:8085/v1"}, "basalt/qwen4-35b-a3b"),
            # Already prefixed (any case) normalized to lowercase basalt/ preserving suffix
            ("basalt/qwen4-35b-a3b", {"requested_model": "local-basalt"}, "basalt/qwen4-35b-a3b"),
            ("Basalt/Qwen4-35B-A3B-NVFP4", {"requested_model": "local-basalt"}, "basalt/Qwen4-35B-A3B-NVFP4"),
            # Alias local-basalt normalizes to resolved basalt route or default
            ("local-basalt", {"requested_model": "local-basalt", "resolved_model": "basalt/mistral-5-nano"}, "basalt/mistral-5-nano"),
            ("local-basalt", {"requested_model": "local-basalt"}, "basalt/qwen4-35b-a3b"),
            # Non-Basalt runs stay untouched
            ("qwen4-35b-a3b", {"requested_model": "local-vllm", "resolved_model": "vLLM/qwen4-35b-a3b"}, "qwen4-35b-a3b"),
            ("qwen4-35b-a3b", {"requested_model": "claude-sonnet-5-5"}, "qwen4-35b-a3b"),
            # Genuine non-Basalt cloud mismatches are NOT masked as basalt/
            ("claude-opus-4-6", {"requested_model": "local-basalt", "resolved_model": "basalt/qwen4-35b-a3b"}, "claude-opus-4-6"),
            ("OpenRouter/deepseek/deepseek-v4.1-flash", {"requested_model": "local-basalt"}, "OpenRouter/deepseek/deepseek-v4.1-flash"),
            # Empty / synthetic -> None
            ("<synthetic>", {"requested_model": "local-basalt"}, None),
            ("", {"requested_model": "local-basalt"}, None),
            (None, {"requested_model": "local-basalt"}, None),
            # Leaked :8085 endpoint vetoed for known non-Basalt platforms (SF-2)
            ("deepseek-v3.2", {"requested_model": "qwen4", "endpoint": "http://127.0.0.1:8085/v1"}, "deepseek-v3.2"),
            ("qwen4-35b-a3b", {"requested_model": "local-vllm", "endpoint": "http://127.0.0.1:8085/v1"}, "qwen4-35b-a3b"),
        ]
        for raw, kw, want in cases:
            with self.subTest(raw=raw, kw=kw):
                self.assertEqual(_server._normalize_basalt_model(raw, **kw), want)

    def test_normalize_basalt_pair_does_not_synthesize_route_on_cloud_mismatch(self):
        # SF-3: when resolved_model is empty and actual_model is a genuine cloud mismatch,
        # never fabricate basalt/qwen4-35b-a3b as resolved_model.
        res, act = _server._normalize_basalt_pair(
            "local-basalt", None, "claude-sonnet-4-5"
        )
        self.assertIsNone(res)
        self.assertEqual(act, "claude-sonnet-4-5")

        # When actual_model is missing or basalt-prefixed, Basalt default synthesis still applies.
        res2, act2 = _server._normalize_basalt_pair("local-basalt", None, None)
        self.assertEqual(res2, "basalt/qwen4-35b-a3b")
        self.assertIsNone(act2)


class TestHarnessEnrichmentBasaltNormalization(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp_vvg6_enrich_")
        self.runs_dir = pathlib.Path(self._tmp.name)
        _server._harness_actual_model_cache.clear()
        _server._invalidate_harness_usage_disk_index()

    def tearDown(self):
        _server._harness_actual_model_cache.clear()
        _server._invalidate_harness_usage_disk_index()
        self._tmp.cleanup()

    def _write_run(self, run_id: str, meta: dict, events: list[dict]) -> tuple[dict, pathlib.Path]:
        mp = self.runs_dir / f"{run_id}.meta.json"
        ep = self.runs_dir / f"{run_id}.events.jsonl"
        mp.write_text(json.dumps(meta), encoding="utf-8")
        ep.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        return meta, ep

    def test_historical_bare_qwen4_on_local_basalt_normalizes_and_survives_disk_index(self):
        run_id = "hist-basalt-1"
        meta, ep = self._write_run(
            run_id,
            {
                "run_id": run_id,
                "label": "Historical Basalt Pup",
                "model": "local-basalt",
                "status": "done",
                "role": "pup",
                "started_at": _iso_offset(2),
                "updated_at": _iso_offset(1.5),
                "finished_at": _iso_offset(1.5),
                "usage": {"usage": {"input_tokens": 8000, "output_tokens": 900}},
            },
            [
                {"type": "system", "subtype": "init", "session_id": "sid-1", "model": "qwen4-35b-a3b"},
                {
                    "type": "assistant",
                    "message": {
                        "id": "m1",
                        "model": "qwen4-35b-a3b",
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Done."}],
                        "usage": {"input_tokens": 8000, "output_tokens": 900},
                    },
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "usage": {"input_tokens": 8000, "output_tokens": 900},
                },
            ],
        )

        # First read populates the disk index; second read hits disk_hit.
        entry1 = _server._enrich_harness_entry(meta, run_id, events_path=ep)
        self.assertEqual(entry1["actual_model"], "basalt/qwen4-35b-a3b")
        self.assertEqual(entry1["resolved_model"], "basalt/qwen4-35b-a3b")
        self.assertIs(entry1["model_mismatch"], False)
        self.assertEqual(entry1["billing_source"], "local")
        self.assertEqual(entry1["billing_label"], "Local Basalt ($0)")
        self.assertEqual(entry1["stats"]["provider"], "Local Basalt")

        # Simulate a legacy disk index written before wp-vvg.6 with bare actual_model.
        ev_stat = ep.stat()
        _server._put_harness_disk_index_entry(
            ep,
            run_id,
            ev_stat,
            False,
            {
                "usage": {"input_tokens": 8000, "output_tokens": 900},
                "actual_model": "qwen4-35b-a3b",
                "ctx_used": 8900,
                "snippet": "Done.",
            },
        )
        entry2 = _server._enrich_harness_entry(meta, run_id, events_path=ep)
        self.assertEqual(entry2["actual_model"], "basalt/qwen4-35b-a3b")
        self.assertEqual(entry2["resolved_model"], "basalt/qwen4-35b-a3b")
        self.assertIs(entry2["model_mismatch"], False)

    def test_basalt_custom_suffix_and_endpoint_and_vllm_isolation(self):
        # 1. Custom model family served by Basalt
        meta_m, ep_m = self._write_run(
            "basalt-mistral",
            {
                "run_id": "basalt-mistral",
                "model": "local-basalt",
                "resolved_model": "basalt/mistral-5-nano",
                "status": "done",
                "started_at": _iso_offset(1),
                "updated_at": _iso_offset(0.9),
            },
            [
                {
                    "type": "assistant",
                    "message": {"id": "m1", "model": "mistral-5-nano", "content": [{"type": "text", "text": "ok"}]},
                }
            ],
        )
        en_m = _server._enrich_harness_entry(meta_m, "basalt-mistral", events_path=ep_m)
        self.assertEqual(en_m["actual_model"], "basalt/mistral-5-nano")
        self.assertEqual(en_m["resolved_model"], "basalt/mistral-5-nano")
        self.assertIs(en_m["model_mismatch"], False)

        # 2. Endpoint :8085 without local-basalt alias
        meta_ep, ep_ep = self._write_run(
            "basalt-endpoint",
            {
                "run_id": "basalt-endpoint",
                "model": "qwen4-35b-a3b",
                "api_base_url": "http://127.0.0.1:8085/v1",
                "status": "done",
                "started_at": _iso_offset(1),
                "updated_at": _iso_offset(0.9),
            },
            [
                {
                    "type": "assistant",
                    "message": {"id": "m1", "model": "qwen4-35b-a3b", "content": [{"type": "text", "text": "ok"}]},
                }
            ],
        )
        en_ep = _server._enrich_harness_entry(meta_ep, "basalt-endpoint", events_path=ep_ep)
        self.assertEqual(en_ep["actual_model"], "basalt/qwen4-35b-a3b")
        self.assertEqual(en_ep["resolved_model"], "basalt/qwen4-35b-a3b")

        # 3. local-vllm bare qwen4-35b-a3b MUST NOT be rewritten to basalt/
        meta_v, ep_v = self._write_run(
            "vllm-run",
            {
                "run_id": "vllm-run",
                "model": "local-vllm",
                "resolved_model": "vLLM/qwen4-35b-a3b",
                "status": "done",
                "started_at": _iso_offset(1),
                "updated_at": _iso_offset(0.9),
            },
            [
                {
                    "type": "assistant",
                    "message": {"id": "m1", "model": "qwen4-35b-a3b", "content": [{"type": "text", "text": "ok"}]},
                }
            ],
        )
        en_v = _server._enrich_harness_entry(meta_v, "vllm-run", events_path=ep_v)
        self.assertEqual(en_v["actual_model"], "qwen4-35b-a3b")
        self.assertEqual(en_v["resolved_model"], "vLLM/qwen4-35b-a3b")

        # 4. Genuine mismatch on local-basalt stays flagged
        meta_bad, ep_bad = self._write_run(
            "basalt-mismatch",
            {
                "run_id": "basalt-mismatch",
                "model": "local-basalt",
                "resolved_model": "basalt/qwen4-35b-a3b",
                "status": "done",
                "started_at": _iso_offset(1),
                "updated_at": _iso_offset(0.9),
            },
            [
                {
                    "type": "assistant",
                    "message": {"id": "m1", "model": "claude-opus-4-6", "content": [{"type": "text", "text": "ok"}]},
                }
            ],
        )
        en_bad = _server._enrich_harness_entry(meta_bad, "basalt-mismatch", events_path=ep_bad)
        self.assertEqual(en_bad["actual_model"], "claude-opus-4-6")
        self.assertIs(en_bad["model_mismatch"], True)

    def test_load_session_meta_light_normalizes_basalt_and_context_window(self):
        run_id = "light-basalt"
        _, ep = self._write_run(
            run_id,
            {
                "run_id": run_id,
                "model": "qwen4-35b-a3b",
                "api_base_url": "http://127.0.0.1:8085/v1",
                "actual_model": "qwen4-35b-a3b",
                "status": "done",
                "usage": {"usage": {"input_tokens": 10000, "output_tokens": 1000}},
            },
            [],
        )
        mp = self.runs_dir / f"{run_id}.meta.json"
        with mock.patch.object(_server, "_find_harness_files", return_value=(mp, ep)):
            out = _server._load_session_meta_light("harness", run_id, need_context_pct=True)
        self.assertEqual(out["actual_model"], "basalt/qwen4-35b-a3b")
        self.assertEqual(out["resolved_model"], "basalt/qwen4-35b-a3b")
        # SF-4: context stats must use the normalized Basalt 262,144 window, not vLLM 65,536.
        self.assertEqual(out["stats"].get("context_window_tokens"), 262144)


class TestUsageAndPackAnalyticsBasaltSeparation(unittest.TestCase):
    def _sessions(self):
        now_s = _iso_offset(0.5)
        start_s = _iso_offset(1.0)
        # Historical local-basalt run (bare actual_model, missing resolved_model)
        s_basalt = {
            "id": "harness:hist-basalt",
            "source": "harness",
            "run_id": "hist-basalt",
            "role": "pup",
            "status": "done",
            "project_id": "proj_1",
            "pack_id": "pack_main",
            "model": "local-basalt",
            "resolved_model": None,
            "actual_model": "qwen4-35b-a3b",
            "started_at": start_s,
            "updated_at": now_s,
            "stats": {
                "input_tokens": 40000,
                "cache_read_tokens": 10000,
                "cache_write_tokens": 0,
                "output_tokens": 4000,
                "total_tokens": 54000,
                "est_cost_usd": 0.0,
                "provider": "Local GPU",
                "is_local": True,
                "is_subscription": False,
                "output_tok_s": 52.0,
            },
            "usage": {"num_turns": 4},
        }
        # Concurrent local-vllm run serving the same bare qwen4-35b-a3b model
        s_vllm = {
            "id": "harness:hist-vllm",
            "source": "harness",
            "run_id": "hist-vllm",
            "role": "pup",
            "status": "done",
            "project_id": "proj_1",
            "pack_id": "pack_main",
            "model": "local-vllm",
            "resolved_model": "vLLM/qwen4-35b-a3b",
            "actual_model": "qwen4-35b-a3b",
            "started_at": start_s,
            "updated_at": now_s,
            "stats": {
                "input_tokens": 20000,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 2000,
                "total_tokens": 22000,
                "est_cost_usd": 0.0,
                "provider": "Local GPU",
                "is_local": True,
                "is_subscription": False,
                "output_tok_s": 70.0,
            },
            "usage": {"num_turns": 2},
        }
        return [s_basalt, s_vllm]

    def test_usage_report_harness_separates_basalt_and_vllm(self):
        sessions = self._sessions()
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(_server, "_query_ccr_usage", lambda *_a, **_k: None))
            st.enter_context(mock.patch.object(_server, "_query_ccr_daily_usage", lambda *_a, **_k: None))
            st.enter_context(mock.patch.object(_server, "_has_claude_projects_root", lambda: False))
            st.enter_context(mock.patch.object(_server, "_fetch_all_provider_quotas", lambda: {}))
            report = _server._compute_usage_report("7d", sessions, provider_quotas={})

        local_rows = [r for r in report["by_model"] if r["billing_source"] == "local"]
        self.assertEqual(len(local_rows), 2, f"Expected Basalt and vLLM rows to stay separate: {local_rows}")
        by_resolved = {r["resolved_model"]: r for r in local_rows}
        self.assertIn("basalt/qwen4-35b-a3b", by_resolved)
        self.assertIn("vLLM/qwen4-35b-a3b", by_resolved)
        basalt_row = by_resolved["basalt/qwen4-35b-a3b"]
        self.assertEqual(basalt_row["provider"], "Local Basalt")
        self.assertEqual(basalt_row["billing_label"], "Local Basalt ($0)")
        self.assertEqual(basalt_row["total_tokens"], 54000)
        self.assertEqual(by_resolved["vLLM/qwen4-35b-a3b"]["total_tokens"], 22000)

    def test_usage_report_ccr_branch_normalizes_basalt_provider_rows(self):
        sessions = self._sessions()
        now_s = _iso_offset(0.5)
        fake_ccr_rows = [
            ("Basalt", "qwen4-35b-a3b", 12, 40000, 10000, 0, 4000, 0.0, now_s, now_s),
            ("vLLM", "qwen4-35b-a3b", 5, 20000, 0, 0, 2000, 0.0, now_s, now_s),
        ]
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch.object(_server, "_query_ccr_usage", lambda *_a, **_k: fake_ccr_rows))
            st.enter_context(mock.patch.object(_server, "_query_ccr_daily_usage", lambda *_a, **_k: []))
            st.enter_context(mock.patch.object(_server, "_has_claude_projects_root", lambda: False))
            st.enter_context(mock.patch.object(_server, "_fetch_all_provider_quotas", lambda: {}))
            report = _server._compute_usage_report("7d", sessions, provider_quotas={})

        local_rows = [r for r in report["by_model"] if r["billing_source"] == "local"]
        self.assertEqual(len(local_rows), 2, f"Expected Basalt and vLLM CCR rows separate: {local_rows}")
        basalt_rows = [r for r in local_rows if r.get("resolved_model") == "basalt/qwen4-35b-a3b"]
        self.assertEqual(len(basalt_rows), 1)
        self.assertEqual(basalt_rows[0]["provider"], "Local Basalt")
        self.assertEqual(basalt_rows[0]["billing_label"], "Local Basalt ($0)")
        self.assertEqual(basalt_rows[0]["total_threads"], 1)
        self.assertEqual(basalt_rows[0]["requests"], 12)

    def test_pack_usage_analytics_attributes_historical_basalt_separately_from_vllm(self):
        sessions = self._sessions()
        projects_state = {
            "projects": [
                {
                    "id": "proj_1",
                    "name": "Project One",
                    "color": "#5bc0eb",
                    "packs": [{"id": "pack_main", "name": "Main Pack", "model_stack_id": "claude"}],
                    "thread_packs": {},
                }
            ]
        }
        res = _server._compute_pack_usage_analytics(
            window="7d",
            sessions=sessions,
            projects_state=projects_state,
            beads_by_project={},
            links_by_project={},
            now=datetime.datetime.now(datetime.timezone.utc),
            provider_quotas={},
        )
        self.assertEqual(len(res["packs"]), 1)
        breakdown = res["packs"][0]["breakdown"]
        self.assertEqual(len(breakdown), 2, f"Expected separate Basalt and vLLM rows: {breakdown}")
        by_res = {b["resolved_model"]: b for b in breakdown}
        self.assertIn("basalt/qwen4-35b-a3b", by_res)
        self.assertIn("vLLM/qwen4-35b-a3b", by_res)
        self.assertEqual(by_res["basalt/qwen4-35b-a3b"]["provider"], "Local Basalt")
        self.assertEqual(by_res["basalt/qwen4-35b-a3b"]["billing_label"], "Local Basalt ($0)")
        self.assertEqual(by_res["basalt/qwen4-35b-a3b"]["total_tokens"], 54000)


class TestFrontendBasaltTelemetryRendering(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.node_bin = shutil.which("node")

    def _slice(self, start_marker: str, end_marker: str) -> str:
        s = self.html.index(start_marker)
        e = self.html.index(end_marker, s + len(start_marker))
        return self.html[s:e]

    def test_node_basalt_display_and_alias_routing(self):
        if not self.node_bin:
            self.skipTest("node not installed")
        slices = (
            ("  function esc(str) {", "  function toText(val) {"),
            ("  function rawModelOf(modelOrSession) {", "  function translateCanonicalTier("),
            ("  function fmtMoney(val, sampled) {", "  function fmtWeeklyPct("),
            ("  function fmtTokens(n) {", "  // Token-rate formatting."),
            ("  function packKeyOf(pack) {", "  function syncPackWindowPills(win) {"),
            ("  window._wolfedenPackAnalyticsHelpers = {", "  async function fetchUsage() {"),
        )
        code = ["const assert = require('assert');\nconst window = {};\n"]
        for sm, em in slices:
            code.append(self._slice(sm, em))
            code.append("\n")
        code.append(
            r"""
var fmtWeeklyPct = typeof fmtWeeklyPct === 'function' ? fmtWeeklyPct : function () { return ''; };
var state = { usageWindow: '7d', packAnalyticsExpanded: {} };
var H = window._wolfedenPackAnalyticsHelpers;
var U = window._wolfedenUsageHelpers;

// 1. packrunAliasKeyFor attributes Basalt objects to local-basalt (never local-vllm)
assert.strictEqual(packrunAliasKeyFor({ model: "local-basalt", actual_model: "qwen4-35b-a3b" }), "local-basalt");
assert.strictEqual(packrunAliasKeyFor({ model: "qwen4-35b-a3b", provider: "Local Basalt" }), "local-basalt");
assert.strictEqual(packrunAliasKeyFor("basalt/qwen4-35b-a3b"), "local-basalt");
assert.strictEqual(packrunAliasKeyFor("vLLM/qwen4-35b-a3b"), "local-vllm");

// 2. renderPackBreakdownHtml displays basalt/qwen4-35b-a3b clearly vs vLLM/qwen4-35b-a3b
var bdHtml = H.renderPackBreakdownHtml([
  {
    role: "pup", model_alias: "local-basalt", model_label: "qwen4-35b-a3b",
    resolved_model: "basalt/qwen4-35b-a3b", provider: "Local Basalt",
    billing_source: "local", billing_label: "Local Basalt ($0)", is_local: true,
    run_count: 3, turn_count: 12, total_tokens: 54000, api_cost_usd: 0, total_cost_usd: 0
  },
  {
    role: "pup", model_alias: "local-vllm", model_label: "qwen4-35b-a3b",
    resolved_model: "vLLM/qwen4-35b-a3b", provider: "Local GPU",
    billing_source: "local", billing_label: "Local · $0", is_local: true,
    run_count: 1, turn_count: 4, total_tokens: 22000, api_cost_usd: 0, total_cost_usd: 0
  }
]);
assert.ok(bdHtml.indexOf(">basalt/qwen4-35b-a3b<") !== -1, "breakdown shows basalt/qwen4-35b-a3b: " + bdHtml);
assert.ok(bdHtml.indexOf(">vLLM/qwen4-35b-a3b<") !== -1, "breakdown shows vLLM/qwen4-35b-a3b: " + bdHtml);

// 3. renderUsageModelRowsHtml displays basalt/qwen4-35b-a3b for both normalized and historical Basalt rows
var tierCalls = [];
var usageHtml = U.renderUsageModelRowsHtml([
  {
    model: "qwen4-35b-a3b", resolved_model: "basalt/qwen4-35b-a3b", family: "qwen",
    provider: "Local Basalt", billing_source: "local", billing_label: "Local Basalt ($0)",
    is_local: true, is_subscription: false, total_threads: 5, active_threads: 0,
    total_tokens: 54000, cache_hit_pct: 80, est_cost_usd: 0, api_cost_usd: 0
  },
  {
    model: "qwen4-35b-a3b", resolved_model: null, family: "qwen",
    provider: "Local Basalt", billing_source: "local", billing_label: "Local Basalt ($0)",
    is_local: true, is_subscription: false, total_threads: 1, active_threads: 0,
    total_tokens: 12000, cache_hit_pct: 50, est_cost_usd: 0, api_cost_usd: 0
  }
], {
  copy: { eco: "claude", planName: "Claude", tierHeader: "Claude Tier" },
  claudeTierFor: function (m) { tierCalls.push(m); return packrunAliasKeyFor(m) || m; },
  actualModelName: actualModelName
});
assert.ok(usageHtml.indexOf(">basalt/qwen4-35b-a3b<") !== -1, "usage table shows basalt/qwen4-35b-a3b: " + usageHtml);
assert.deepStrictEqual(tierCalls, ["basalt/qwen4-35b-a3b", "basalt/qwen4-35b-a3b"]);
console.log("BASALT_UI_OK");
"""
        )
        with tempfile.TemporaryDirectory(prefix="basalt_ui_node_") as td:
            js_path = os.path.join(td, "check.js")
            with open(js_path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("".join(code))
            proc = subprocess.run([self.node_bin, js_path], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("BASALT_UI_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
