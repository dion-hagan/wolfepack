"""Hermetic tests for P1 Bead wp-pi2.2: node-agnostic compute routing.

Covers the selector grammar (``providers.parse_compute_model_selector``),
multi-node least-loaded selection with unclamped per-node slots (1..16),
dynamic ``/v1/models`` model discovery, and the direct ``/api/runs/launch``
resolver (``lan_spillover_launch.resolve_direct_lan_launch``) including post-scrub
token secrecy and the P0 / security / rented-GPU refusals. Also covers the
wp-pi2.2 security-review must-fix #1 forwarding: the cold server-launched
``_launch_worker`` / ``_execute_launch`` path carries the launch payload's
``priority`` / ``workload_class`` into the worker env so the Go howl runner
enforces the same $0 lan_compute hard blocks.

Every test is hermetic: registries live in a ``TemporaryDirectory``, the bearer
token is passed as an ``environ`` mapping (never read from the host), model
discovery is injected via ``models_fn`` or a 127.0.0.1 stub server, and the
isolation sandbox keeps ``~/.wolfepack`` out of it.
"""

from __future__ import annotations

import http.server
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import lan_spillover_launch as _lsl  # noqa: E402
import providers  # noqa: E402
import remote_basalt_adapter as rba  # noqa: E402
import remote_node_registry as rnr  # noqa: E402
import server as _server  # noqa: E402


SECRET = "wp-pi2-2-lan-compute-super-secret-token-VALUE"
TOKEN_ENV = "WOLFEPACK_LAN_M4_TOKEN"
NODE_A = "studio-a"
NODE_B = "m4-pro-48g"
NODE_C = "office-mac"
BASE_A = "http://192.168.1.21:8086"
BASE_B = "http://100.88.12.34:8086"
BASE_C = "http://192.168.1.23:8086"
OK_PROBE = lambda url, auth_token, timeout_s, **kw: (True, "")  # noqa: E731


def _write_registry(tmp_dir: str, nodes: list[dict]) -> pathlib.Path:
    path = pathlib.Path(tmp_dir) / "remote-nodes.json"
    path.write_text(json.dumps({"version": 1, "nodes": nodes}), encoding="utf-8")
    return path


def _node(
    node_id: str,
    base_url: str,
    *,
    label: str = "",
    max_slots: int = 4,
    priority: int = 0,
    model_id: str = "",
    enabled: bool = True,
    spend_locked: bool = False,
    node_class: str = "lan_compute",
    token_env: str = TOKEN_ENV,
) -> dict:
    return {
        "node_id": node_id,
        "label": label or node_id,
        "node_class": node_class,
        "base_url": base_url,
        "engine": "llama-cpp",
        "max_slots": max_slots,
        "context_ceiling": 65536,
        "credential_env_ref": token_env,
        "priority": priority,
        "model_id": model_id,
        "enabled": enabled,
        "spend_locked": spend_locked,
    }


class NodeAgnosticIsolationCase(unittest.TestCase):
    def setUp(self) -> None:
        rba.reset_lan_circuit_breaker()
        rba.reset_lan_models_cache()
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = self._tmp.name
        self._reg_n = 0

    def tearDown(self) -> None:
        rba.reset_lan_circuit_breaker()
        rba.reset_lan_models_cache()
        self._tmp.cleanup()

    def _sub(self, name: str) -> str:
        path = os.path.join(self.tmp_dir, name)
        os.makedirs(path, exist_ok=True)
        return path

    def _write_meta(self, runs_dir: str, run_id: str, node_id: str, *, model: str = "lan-m4", status: str = "running") -> None:
        os.makedirs(runs_dir, exist_ok=True)
        payload = {"run_id": run_id, "model": model, "status": status, "lan_node_id": node_id}
        pathlib.Path(runs_dir, "%s.meta.json" % run_id).write_text(
            json.dumps(payload), encoding="utf-8"
        )


class TestComputeModelSelectorGrammar(NodeAgnosticIsolationCase):
    """Required change 1: the node-agnostic model selector grammar."""

    def test_pool_and_local_aliases(self) -> None:
        for raw in ("lan", "lan-pool", "LAN", "  lan  ", "Lan-Pool"):
            with self.subTest(raw=raw):
                sel = providers.parse_compute_model_selector(raw)
                self.assertEqual(sel["kind"], providers.SELECTOR_KIND_LAN)
                self.assertEqual(sel["node_id"], "")
                self.assertEqual(sel["model"], "")
                self.assertEqual(sel["error"], "")
                self.assertEqual(sel["raw"], raw)
        for raw in ("local", "local-primary", "LOCAL", " local "):
            with self.subTest(raw=raw):
                sel = providers.parse_compute_model_selector(raw)
                self.assertEqual(sel["kind"], providers.SELECTOR_KIND_LOCAL)
                self.assertEqual(sel["node_id"], "")
                self.assertEqual(sel["model"], "")

    def test_node_pin_and_explicit_model(self) -> None:
        sel = providers.parse_compute_model_selector("node:%s" % NODE_B)
        self.assertEqual(sel["kind"], providers.SELECTOR_KIND_NODE)
        self.assertEqual(sel["node_id"], NODE_B)
        self.assertEqual(sel["model"], "")

        # Node ids cannot contain "/", so the first "/" separates node from model.
        sel = providers.parse_compute_model_selector("node:studio.a_1-2/qwen4-35b-a3b")
        self.assertEqual(sel["kind"], providers.SELECTOR_KIND_NODE)
        self.assertEqual(sel["node_id"], "studio.a_1-2")
        self.assertEqual(sel["model"], "qwen4-35b-a3b")

        sel = providers.parse_compute_model_selector("node:STUDIO-A/llama-3.1-8b-instruct:q4")
        self.assertEqual(sel["node_id"], "studio-a")
        self.assertEqual(sel["model"], "llama-3.1-8b-instruct:q4")

    def test_lan_m4_compat_alias(self) -> None:
        for raw in ("lan-m4", "LAN-M4", " lan-m4 "):
            with self.subTest(raw=raw):
                sel = providers.parse_compute_model_selector(raw)
                self.assertEqual(sel["kind"], providers.SELECTOR_KIND_LAN_M4)
                self.assertEqual(sel["node_id"], providers.LAN_M4_COMPAT_NODE_ID)
                self.assertEqual(sel["model"], "")
        sel = providers.parse_compute_model_selector("lan-m4/qwen4-35b-a3b")
        self.assertEqual(sel["kind"], providers.SELECTOR_KIND_LAN_M4)
        self.assertEqual(sel["node_id"], providers.LAN_M4_COMPAT_NODE_ID)
        self.assertEqual(sel["model"], "qwen4-35b-a3b")
        # 100% zero breakage: the compat alias is still recognisable by name.
        self.assertEqual(providers.LAN_M4_COMPAT_ALIAS, "lan-m4")
        self.assertEqual(providers.LAN_M4_COMPAT_NODE_ID, "m4-pro-48g")

    def test_invalid_selectors_never_raise(self) -> None:
        bad = [
            "", "   ", None, 123,
            "helium", "local-basalt", "local-vllm", "openrouter/qwen/qwen4",
            "node:", "node:-bad", "node:bad id", "node:BAD/../etc",
            "lan node", "node:m4\x00/model", "node:m4/model name",
            "lan-m4/../secret", "lan-m4/-bad model", "node:m4/", "node:/model",
        ]
        for raw in bad:
            with self.subTest(raw=raw):
                sel = providers.parse_compute_model_selector(raw)
                self.assertEqual(sel["kind"], providers.SELECTOR_KIND_INVALID)
                self.assertTrue(sel["error"])
                self.assertFalse(providers.is_compute_model_selector(raw))
                self.assertFalse(providers.is_lan_compute_model(raw))

    def test_is_lan_compute_model_and_compat_alias(self) -> None:
        lan_like = ["lan", "lan-pool", "node:%s" % NODE_B, "node:%s/qwen4-35b-a3b" % NODE_B,
                    "lan-m4", "lan-m4/qwen4-35b-a3b"]
        not_lan = ["local", "local-primary", "helium", "local-basalt", "", "qwen4", "node:-bad"]
        for raw in lan_like:
            with self.subTest(raw=raw):
                self.assertTrue(providers.is_lan_compute_model(raw))
                # The deprecated alias must stay in lockstep (zero breakage).
                self.assertEqual(providers.is_lan_m4_model(raw), True)
                self.assertTrue(providers.is_compute_model_selector(raw))
        for raw in not_lan:
            with self.subTest(raw=raw):
                self.assertFalse(providers.is_lan_compute_model(raw))
                self.assertFalse(providers.is_lan_m4_model(raw))
        # "local" is a compute selector but not a lan_compute route.
        self.assertTrue(providers.is_compute_model_selector("local"))
        self.assertFalse(providers.is_lan_compute_model("local"))

    def test_local_primary_model_is_a_known_local_engine(self) -> None:
        self.assertIn(providers.local_primary_model(), ("local-basalt", "local-vllm"))


class TestLeastLoadedMultiNode(NodeAgnosticIsolationCase):
    """Required change 2: unclamped per-node slots + least-loaded ordering."""

    def _select(self, nodes: list[dict], active, **kw):
        self._reg_n += 1
        reg = _write_registry(self._sub("reg-%d" % self._reg_n), nodes)
        kwargs = {
            "role": "pup", "label": "docs-pass", "registry_path": reg, "probe_fn": OK_PROBE,
            "active_lan_slots": active, "environ": {TOKEN_ENV: SECRET},
        }
        kwargs.update(kw)
        return rba.select_lan_compute_spillover_target(**kwargs)

    def test_priority_beats_load(self) -> None:
        nodes = [
            _node(NODE_A, BASE_A), _node(NODE_C, BASE_C),
            _node(NODE_B, BASE_B, priority=5),
        ]
        res = self._select(nodes, {NODE_A: 0, NODE_C: 1, NODE_B: 3})
        self.assertTrue(res["selected"])
        self.assertEqual(res["target"]["node_id"], NODE_B)

    def test_ratio_then_active_then_node_id(self) -> None:
        # Equal priority: the lower active/max ratio wins over the first id.
        reg_nodes = [_node("aaa-busy", BASE_A, max_slots=4), _node("mmm-idle", BASE_C, max_slots=4)]
        res = self._select(reg_nodes, {"aaa-busy": 3, "mmm-idle": 0})
        self.assertEqual(res["target"]["node_id"], "mmm-idle")

        # Equal priority and ratio: fewer active slots wins.
        tie_nodes = [_node("aaa-a", BASE_A, max_slots=4), _node("zzz-z", BASE_C, max_slots=2)]
        res = self._select(tie_nodes, {"aaa-a": 2, "zzz-z": 1})
        self.assertEqual(res["target"]["node_id"], "zzz-z")

        # Equal priority, ratio and active: node_id makes it deterministic.
        same_nodes = [_node("zzz-same", BASE_C, max_slots=4), _node("aaa-same", BASE_A, max_slots=4)]
        res = self._select(same_nodes, {"zzz-same": 1, "aaa-same": 1})
        self.assertEqual(res["target"]["node_id"], "aaa-same")

    def test_operator_slot_cap_up_to_sixteen(self) -> None:
        nodes = [_node("aaa-full", BASE_A, max_slots=2), _node(NODE_C, BASE_C, max_slots=8)]
        res = self._select(nodes, {"aaa-full": 2, NODE_C: 0})
        self.assertTrue(res["selected"])
        self.assertEqual(res["target"]["node_id"], NODE_C)
        # wp-pi2.2: the old hard "<= 2" cap is gone, the operator's cap is honoured.
        self.assertEqual(res["target"]["max_slots"], 8)

        all_full = self._select(nodes, {"aaa-full": 2, NODE_C: 8})
        self.assertFalse(all_full["selected"])
        self.assertEqual(all_full["reason"], "lan_slots_full")
        self.assertEqual(all_full["fallback"], "helium")

    def test_slot_cap_clamps_to_one_through_sixteen(self) -> None:
        huge = self._select([_node(NODE_C, BASE_C, max_slots=99)], {NODE_C: 16})
        self.assertFalse(huge["selected"])
        self.assertEqual(huge["reason"], "lan_slots_full")
        under = self._select([_node(NODE_C, BASE_C, max_slots=99)], {NODE_C: 15})
        self.assertTrue(under["selected"])
        self.assertEqual(under["target"]["max_slots"], rba.LAN_MAX_SLOTS_CAP)

        single = self._select([_node(NODE_C, BASE_C, max_slots=1)], {NODE_C: 1})
        self.assertFalse(single["selected"])
        self.assertEqual(single["reason"], "lan_slots_full")

        # A nonsense cap is unconfigured, not "1 slot": it falls back to the default.
        unset = self._select([_node(NODE_C, BASE_C, max_slots=-4)], {NODE_C: 0})
        self.assertTrue(unset["selected"])
        self.assertEqual(unset["target"]["max_slots"], rba.LAN_DEFAULT_MAX_SLOTS)

    def test_count_active_lan_slots_attributes_per_node(self) -> None:
        runs_dir = self._sub("runs")
        self._write_meta(runs_dir, "r1", NODE_A, model="lan")
        self._write_meta(runs_dir, "r2", NODE_B, model="node:%s/qwen4-35b-a3b" % NODE_B)
        self._write_meta(runs_dir, "r3", NODE_B, model="lan-m4")
        self._write_meta(runs_dir, "r4", NODE_A, status="stopped")
        counts = _lsl.count_active_lan_slots(runs_dir)
        self.assertEqual(counts[NODE_A], 1)
        self.assertEqual(counts[NODE_B], 2)
        self.assertEqual(counts[_lsl.LAN_ACTIVE_TOTAL_KEY], 3)

    def test_slot_accounting_covers_the_new_selector_grammar(self) -> None:
        """A direct ``lan`` / ``node:`` Pup must consume its node's slots."""
        runs_dir = self._sub("runs2")
        self._write_meta(runs_dir, "d1", NODE_A, model="lan")
        nodes = [_node(NODE_A, BASE_A, max_slots=1), _node(NODE_C, BASE_C, max_slots=1)]
        res = _lsl.resolve_direct_lan_launch(
            "lan", runs_dir=runs_dir, role="pup", label="docs-pass",
            registry_path=_write_registry(self._sub("reg-direct"), nodes),
            probe_fn=OK_PROBE, environ={TOKEN_ENV: SECRET},
        )
        self.assertTrue(res["selected"])
        self.assertEqual(res["target"]["node_id"], NODE_C)
        self.assertEqual(res["active_slots"], 0)


class TestNodePinAndHardBlocks(NodeAgnosticIsolationCase):
    """``node:<id>`` pins refuse cleanly; the hard rules still come first."""

    def _nodes(self) -> list[dict]:
        return [
            _node(NODE_B, BASE_B, label="M4 Pro 48GB"),
            _node("runpod-5090", "https://pod.example.com", node_class="rented_gpu", spend_locked=False),
            _node("off-node", "http://192.168.1.50:8086", enabled=False),
            _node("locked-node", "http://192.168.1.51:8086", spend_locked=True),
        ]

    def _pin(self, node_id: str, **kw):
        reg = _write_registry(self._sub("pin"), self._nodes())
        kwargs = {
            "role": "pup", "label": "docs-pass", "registry_path": reg, "probe_fn": OK_PROBE,
            "pin_node_id": node_id, "environ": {TOKEN_ENV: SECRET},
        }
        kwargs.update(kw)
        return rba.select_lan_compute_spillover_target(**kwargs)

    def test_rented_gpu_spend_lock_untouched(self) -> None:
        self.assertTrue(rnr.RENTED_GPU_SPEND_LOCKED)
        # The pool never spills onto rented_gpu, even unlocked.
        res = rba.select_lan_compute_spillover_target(
            role="pup", label="docs-pass",
            registry_path=_write_registry(self._sub("rented"), self._nodes()),
            probe_fn=OK_PROBE, environ={TOKEN_ENV: SECRET},
        )
        self.assertTrue(res["selected"])
        self.assertNotEqual(res["target"]["node_class"], "rented_gpu")
        self.assertNotEqual(res["target"]["node_id"], "runpod-5090")

    def test_pin_refusals_are_clean_and_never_spill(self) -> None:
        cases = [
            ("ghost-node", "node_not_found"),
            ("runpod-5090", "node_not_lan_compute"),
            ("off-node", "node_disabled"),
            ("locked-node", "node_spend_locked"),
        ]
        for node_id, reason in cases:
            with self.subTest(node_id=node_id):
                res = self._pin(node_id)
                self.assertFalse(res["selected"])
                self.assertEqual(res["reason"], reason)
                # A strict pin never silently spills onto another node or helium.
                self.assertIsNone(res["fallback"])
                self.assertIsNone(res["target"])

    def test_pin_succeeds_on_a_healthy_enabled_node(self) -> None:
        res = self._pin(NODE_B)
        self.assertTrue(res["selected"])
        self.assertEqual(res["target"]["node_id"], NODE_B)
        # The adapter's target carries the bearer for the in-memory child env;
        # what must never leak is the token in human-readable text.
        self.assertNotIn(SECRET, res["detail"])
        self.assertNotIn(SECRET, res["reason"])
        self.assertNotIn(SECRET, res["target"]["label"])

    def test_workload_block_still_runs_before_a_pin(self) -> None:
        for label in ("P0 incident", "security review", "billing fix", "auth refactor",
                      "stripe webhook", "db migration", "credentials rotation"):
            with self.subTest(label=label):
                res = self._pin(NODE_B, label=label)
                self.assertFalse(res["selected"])
                self.assertEqual(res["reason"], "workload_blocked")
                self.assertEqual(res["fallback"], "helium")

    def test_unreachable_pin_does_not_probe_another_node(self) -> None:
        calls: list[str] = []

        def down_probe(url, auth_token, timeout_s, **kw):
            calls.append(url)
            return False, "connection refused"

        res = self._pin(NODE_B, probe_fn=down_probe)
        self.assertFalse(res["selected"])
        self.assertEqual(res["reason"], "lan_unreachable")
        self.assertEqual(calls, [BASE_B])

    def test_pool_never_picks_a_spend_locked_node(self) -> None:
        # wp-pi2.2 security review (must-fix #3): the lan / lan-m4 pool filter
        # skips spend_locked nodes too — not only the explicit-pin path.
        nodes = [
            # Ranks first by priority but must never be picked.
            _node("aaa-locked", "http://192.168.1.61:8086", priority=9, spend_locked=True),
            _node("mmm-free", "http://192.168.1.62:8086"),
        ]
        reg = _write_registry(self._sub("pool-locked"), nodes)
        res = rba.select_lan_compute_spillover_target(
            role="pup", label="docs-pass", registry_path=reg,
            probe_fn=OK_PROBE, environ={TOKEN_ENV: SECRET},
        )
        self.assertTrue(res["selected"])
        self.assertEqual(res["target"]["node_id"], "mmm-free")

        # The deprecated lan-m4 preference does not resurrect a locked node.
        m4 = rba.select_lan_compute_spillover_target(
            role="pup", label="docs-pass", registry_path=reg, prefer_node_id="aaa-locked",
            probe_fn=OK_PROBE, environ={TOKEN_ENV: SECRET},
        )
        self.assertTrue(m4["selected"])
        self.assertEqual(m4["target"]["node_id"], "mmm-free")

        # A locked node alone: a clean no_enabled_lan_node with $0 helium fallback.
        only = rba.select_lan_compute_spillover_target(
            role="pup", label="docs-pass",
            registry_path=_write_registry(
                self._sub("pool-locked-only"),
                [_node("aaa-locked", "http://192.168.1.61:8086", spend_locked=True)],
            ),
            probe_fn=OK_PROBE, environ={TOKEN_ENV: SECRET},
        )
        self.assertFalse(only["selected"])
        self.assertEqual(only["reason"], "no_enabled_lan_node")
        self.assertEqual(only["fallback"], "helium")


class TestDynamicModelDiscovery(NodeAgnosticIsolationCase):
    """Required change 2: dynamic ``/v1/models`` discovery, cached, secret-free."""

    def setUp(self) -> None:
        super().setUp()
        self.hits = 0
        self.status = 200
        self.body = b'{"data":[{"id":"qwen4-35b-a3b"},{"id":""},{"id":"llama-3.1-8b"}]}'
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.hits += 1
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/v1/models")
                    self.end_headers()
                    return
                if self.path != "/v1/models":
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(outer.body)

            def log_message(self, fmt, *args) -> None:  # noqa: A003
                return

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = "http://127.0.0.1:%d" % self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()
        super().tearDown()

    def test_discovery_returns_ids_and_caches_per_node(self) -> None:
        ids = rba.discover_lan_node_models(self.base_url, auth_token=SECRET, node_id="disc-node")
        self.assertEqual(ids, ["qwen4-35b-a3b", "llama-3.1-8b"])
        self.assertEqual(self.hits, 1)
        again = rba.discover_lan_node_models(self.base_url, auth_token=SECRET, node_id="disc-node")
        self.assertEqual(again, ids)
        self.assertEqual(self.hits, 1, "a cached discovery must not re-probe")
        # A different node id is a different cache key.
        rba.discover_lan_node_models(self.base_url, auth_token=SECRET, node_id="other-node")
        self.assertEqual(self.hits, 2)

    def test_discovery_never_caches_a_token_or_a_failure(self) -> None:
        rba.discover_lan_node_models(self.base_url, auth_token=SECRET, node_id="disc-node")
        with rba._LAN_MODELS_CACHE_LOCK:
            cached = json.dumps({k: v[1] for k, v in rba._LAN_MODELS_CACHE.items()})
        self.assertNotIn(SECRET, cached)

        self.status = 401
        self.assertEqual(rba.discover_lan_node_models(self.base_url, auth_token="wrong", node_id="bad"), [])
        self.assertEqual(self.hits, 2, "a failure must not be cached")
        with rba._LAN_MODELS_CACHE_LOCK:
            self.assertNotIn("bad", rba._LAN_MODELS_CACHE)

    def test_discovery_refuses_ssrf_and_redirects(self) -> None:
        for url in ("http://8.8.8.8:8086", "https://api.openai.com",
                    "http://169.254.169.254", "http://user:pw@192.168.1.1:8086"):
            with self.subTest(url=url):
                self.assertEqual(rba.discover_lan_node_models(url, node_id="ssrf"), [])
        self.assertEqual(self.hits, 0, "an SSRF refusal must not reach the network")
        self.assertEqual(rba.discover_lan_node_models(self.base_url + "/redirect", node_id="redir"), [])

    def test_discovery_rejects_unsafe_ids(self) -> None:
        # wp-pi2.2 security review (should-fix #4): a discovered id is
        # untrusted server output. An embedded newline, a leading dash, an
        # interior space, a trailing newline, a control char and an over-long
        # id are all skipped; only the strict safe-model id survives.
        self.body = (
            b'{"data":[{"id":"qwen\\n4"},{"id":"-leading-dash"},{"id":"has space"},'
            b'{"id":"trail\\n"},{"id":"ctrl\\u0000x"},{"id":"' + b"x" * 129 + b'"},'
            b'{"id":"good-model_1:q4/v2"}]}'
        )
        ids = rba.discover_lan_node_models(self.base_url, auth_token=SECRET, node_id="unsafe")
        self.assertEqual(ids, ["good-model_1:q4/v2"])
        # The cache holds the filtered ids only: nothing unsafe is replayed.
        with rba._LAN_MODELS_CACHE_LOCK:
            cached = rba._LAN_MODELS_CACHE["unsafe"][1]
        self.assertEqual(cached, ["good-model_1:q4/v2"])

    def test_selection_rejects_unsafe_models_fn_ids(self) -> None:
        # Defence in depth: an injected models_fn cannot smuggle an unsafe id
        # into the served model either.
        reg = _write_registry(self._sub("unsafe-fn"), [_node("auto-node", BASE_A, model_id="auto")])
        res = rba.select_lan_compute_spillover_target(
            role="pup", label="docs-pass", registry_path=reg, probe_fn=OK_PROBE,
            environ={TOKEN_ENV: SECRET},
            models_fn=lambda *a, **kw: ["bad id\n", "-dash", "ctrl\x00x"],
        )
        self.assertTrue(res["selected"])
        self.assertFalse(res["target"]["served_model"])

    def test_model_resolution_precedence(self) -> None:
        nodes = [
            _node("auto-node", BASE_A, model_id="auto"),
            _node("cfg-node", BASE_C, model_id="configured-model"),
        ]
        reg = _write_registry(self._sub("models"), nodes)
        discovered = lambda *a, **kw: ["discovered-1", "discovered-2"]  # noqa: E731
        never = lambda *a, **kw: self.fail("discovery must not run when a model is known")  # noqa: E731

        def select(node_id: str, explicit: str = "", models_fn=discovered):
            return rba.select_lan_compute_spillover_target(
                role="pup", label="docs-pass", registry_path=reg, probe_fn=OK_PROBE,
                pin_node_id=node_id, explicit_model=explicit, models_fn=models_fn,
                environ={TOKEN_ENV: SECRET},
            )

        # (1) an explicit "<selector>/<model>" wins over everything.
        res = select("auto-node", explicit="explicit-model", models_fn=never)
        self.assertEqual(res["target"]["served_model"], "explicit-model")
        # (2) the node's configured model_id beats discovery.
        res = select("cfg-node", models_fn=never)
        self.assertEqual(res["target"]["served_model"], "configured-model")
        self.assertEqual(res["target"]["model_id"], "configured-model")
        # (3) model_id "auto" means discover from /v1/models.
        res = select("auto-node")
        self.assertEqual(res["target"]["served_model"], "discovered-1")
        self.assertFalse(res["target"]["model_id"])
        # (4) nothing known: no served model at all, and the token never reaches
        # human-readable text (the launch-level sanitizer drops it entirely).
        res = select("auto-node", models_fn=lambda *a, **kw: [])
        self.assertFalse(res["target"]["served_model"])
        self.assertNotIn(SECRET, res["detail"])
        launch = _lsl.resolve_direct_lan_launch(
            "node:auto-node", registry_path=reg, role="pup", label="docs-pass",
            probe_fn=OK_PROBE, environ={TOKEN_ENV: SECRET},
        )
        self.assertNotIn(SECRET, json.dumps(launch))
        self.assertNotIn("bearer_token", launch["target"])


class TestDirectLanLaunch(NodeAgnosticIsolationCase):
    """Required change 3: ``/api/runs/launch`` resolves a compute selector."""

    def _reg(self, nodes: list[dict], name: str = "direct") -> pathlib.Path:
        return _write_registry(self._sub(name), nodes)

    def _launch(self, model: str, *, nodes=None, runs_dir=None, **kw):
        if nodes is None:
            nodes = [
                _node(NODE_A, BASE_A, label="Studio A"),
                _node(NODE_B, BASE_B, label="M4 Pro 48GB"),
            ]
        kwargs = {
            "runs_dir": runs_dir,
            "role": "pup",
            "label": "docs-pass",
            "registry_path": self._reg(nodes),
            "probe_fn": OK_PROBE,
            "environ": {TOKEN_ENV: SECRET},
        }
        kwargs.update(kw)
        return _lsl.resolve_direct_lan_launch(model, **kwargs)

    def test_pool_selector_launches_on_the_least_loaded_node(self) -> None:
        runs_dir = self._sub("pool-runs")
        self._write_meta(runs_dir, "busy-1", "aaa-studio", model="lan")
        res = self._launch(
            "lan",
            nodes=[_node("aaa-studio", BASE_A), _node("zzz-studio", BASE_C)],
            runs_dir=runs_dir,
        )
        self.assertEqual(res["kind"], providers.SELECTOR_KIND_LAN)
        self.assertTrue(res["selected"])
        self.assertEqual(res["eff_model"], "lan")
        # aaa-studio already hosts a Pup, so the empty node wins.
        self.assertEqual(res["target"]["node_id"], "zzz-studio")
        self.assertEqual(res["resolved_model"], "lan/default")
        self.assertEqual(res["status"], 0)
        self.assertEqual(res["error"], "")

        # Equal load: node_id makes the choice deterministic.
        tie = self._launch("lan", nodes=[_node("zzz-same", BASE_C), _node("aaa-same", BASE_A)])
        self.assertEqual(tie["target"]["node_id"], "aaa-same")

    def test_node_pin_and_explicit_model(self) -> None:
        res = self._launch("node:%s" % NODE_B)
        self.assertTrue(res["selected"])
        self.assertEqual(res["eff_model"], "node:%s" % NODE_B)
        self.assertEqual(res["target"]["node_id"], NODE_B)
        self.assertEqual(res["resolved_model"], "node:%s/default" % NODE_B)

        explicit = self._launch("node:%s/qwen4-35b-a3b" % NODE_B)
        self.assertEqual(explicit["target"]["served_model"], "qwen4-35b-a3b")
        self.assertEqual(explicit["resolved_model"], "node:%s/qwen4-35b-a3b" % NODE_B)

    def test_lan_m4_compat_still_works(self) -> None:
        nodes = [_node("aaa-studio", BASE_A), _node(NODE_B, BASE_B, label="M4 Pro 48GB")]
        res = self._launch("lan-m4", nodes=nodes)
        self.assertEqual(res["kind"], providers.SELECTOR_KIND_LAN_M4)
        self.assertTrue(res["selected"])
        self.assertEqual(res["eff_model"], "lan-m4")
        self.assertEqual(res["target"]["node_id"], NODE_B)
        self.assertEqual(res["resolved_model"], _lsl.LAN_M4_RESOLVED_MODEL)

        with_model = self._launch("lan-m4/llama-3.1-8b", nodes=nodes)
        self.assertEqual(with_model["target"]["served_model"], "llama-3.1-8b")
        self.assertEqual(with_model["resolved_model"], "lan-m4/llama-3.1-8b")

    def test_local_selector_needs_no_node(self) -> None:
        for raw in ("local", "local-primary"):
            with self.subTest(raw=raw):
                res = self._launch(raw, nodes=[])
                self.assertEqual(res["kind"], providers.SELECTOR_KIND_LOCAL)
                self.assertFalse(res["selected"])
                self.assertEqual(res["status"], 0)
                self.assertEqual(res["error"], "")
                self.assertIn(res["local_model"], ("local-basalt", "local-vllm"))
                self.assertEqual(res["eff_model"], res["local_model"])

    def test_invalid_selector_is_a_400(self) -> None:
        for raw in ("helium", "node:-bad", "", "lan node"):
            with self.subTest(raw=raw):
                res = self._launch(raw)
                self.assertEqual(res["status"], 400)
                self.assertEqual(res["error_code"], "compute_selector_invalid")
                self.assertFalse(res["selected"])

    def test_refusals_are_409_with_a_clean_reason(self) -> None:
        nodes = [
            _node(NODE_B, BASE_B),
            _node("runpod-5090", "https://pod.example.com", node_class="rented_gpu", spend_locked=False),
            _node("off-node", "http://192.168.1.50:8086", enabled=False),
            _node("locked-node", "http://192.168.1.51:8086", spend_locked=True),
        ]
        cases = [
            ("node:ghost", "node_not_found"),
            ("node:runpod-5090", "node_not_lan_compute"),
            ("node:off-node", "node_disabled"),
            ("node:locked-node", "node_spend_locked"),
        ]
        for model, code in cases:
            with self.subTest(model=model):
                res = self._launch(model, nodes=nodes)
                self.assertFalse(res["selected"])
                self.assertEqual(res["status"], 409)
                self.assertEqual(res["error_code"], code)

        full = self._launch("node:%s" % NODE_B, nodes=[_node(NODE_B, BASE_B, max_slots=1)],
                            runs_dir=self._filled_runs(NODE_B))
        self.assertEqual(full["status"], 409)
        self.assertEqual(full["error_code"], "lan_slots_full")

    def _filled_runs(self, node_id: str) -> str:
        runs_dir = self._sub("full-runs")
        self._write_meta(runs_dir, "busy-1", node_id, model="lan")
        return runs_dir

    def test_workload_blocks_refuse_a_direct_lan_launch(self) -> None:
        for label in ("P0 incident", "security review", "billing fix", "auth refactor",
                      "db migration", "stripe webhook", "secrets rotation"):
            with self.subTest(label=label):
                res = self._launch("lan", label=label)
                self.assertFalse(res["selected"])
                self.assertEqual(res["status"], 409)
                self.assertEqual(res["error_code"], "workload_blocked")
                self.assertIsNone(res["target"])

    def test_priority_and_workload_class_block_a_direct_launch(self) -> None:
        # wp-pi2.2 security review (must-fix #1 parity): the explicit priority
        # and workload-class fields block on an innocent label too — the Go
        # howl runner now enforces the same rule (IsLANComputeWorkloadBlockedFull).
        for kw in ({"priority": "p0"}, {"priority": "P0"}, {"priority": " p0 "},
                   {"workload_class": "billing"}, {"workload_class": "security"},
                   {"workload_class": "tier-3"}, {"workload_class": "secret"},
                   {"workload_class": "credential"}):
            with self.subTest(**kw):
                res = self._launch("lan", **kw)
                self.assertFalse(res["selected"])
                self.assertEqual(res["status"], 409)
                self.assertEqual(res["error_code"], "workload_blocked")
                self.assertIsNone(res["target"])

    def test_selection_never_carries_a_bearer_token(self) -> None:
        res = self._launch("node:%s" % NODE_B)
        dumped = json.dumps(res)
        self.assertNotIn(SECRET, dumped)
        self.assertNotIn("bearer_token", res["target"])
        self.assertEqual(res["target"]["auth_token_env"], TOKEN_ENV)
        # The seed meta and the post-scrub worker env stay secret-safe too.
        seed = _lsl.build_lan_spillover_seed_meta(
            lan_target=res["target"], model=res["eff_model"], reason="direct_lan_selector",
        )
        self.assertNotIn(SECRET, json.dumps(seed))
        worker_env, settings_env = _lsl.build_lan_m4_worker_env(
            {"PATH": "C:/fake/bin", "ANTHROPIC_AUTH_TOKEN": "stale-host-token"},
            res["target"],
            host_environ={TOKEN_ENV: SECRET},
        )
        self.assertNotIn(SECRET, json.dumps(settings_env))
        self.assertEqual(worker_env["ANTHROPIC_AUTH_TOKEN"], SECRET)
        self.assertEqual(settings_env["ANTHROPIC_MODEL"], "lan-m4")

    def test_seed_meta_is_hardware_neutral(self) -> None:
        res = self._launch("node:%s" % NODE_B)
        seed = _lsl.build_lan_spillover_seed_meta(
            lan_target=res["target"], model=res["eff_model"], reason="direct_lan_selector",
        )
        # wp-pi2.2: hardware-neutral billing label, $0 billing source intact.
        self.assertEqual(seed["billing_label"], "LAN Compute (M4 Pro 48GB)")
        self.assertEqual(seed["billing_source"], "local")
        self.assertEqual(seed["transport"], "lan_http")
        self.assertEqual(seed["model"], "node:%s" % NODE_B)
        self.assertEqual(seed["lan_node_id"], NODE_B)
        self.assertIn("[lan-compute] Direct $0 route", seed["fallback_notice"])

    def test_served_model_reaches_the_worker_env(self) -> None:
        nodes = [_node(NODE_B, BASE_B, model_id="qwen4-35b-a3b")]
        res = self._launch("node:%s" % NODE_B, nodes=nodes)
        self.assertEqual(res["target"]["served_model"], "qwen4-35b-a3b")
        worker_env, settings_env = _lsl.build_lan_m4_worker_env(
            {}, res["target"], host_environ={TOKEN_ENV: SECRET},
        )
        self.assertEqual(worker_env["ANTHROPIC_MODEL"], "qwen4-35b-a3b")
        self.assertEqual(settings_env["ANTHROPIC_MODEL"], "qwen4-35b-a3b")


class TestColdLaunchForwardsPriorityAndWorkloadClass(NodeAgnosticIsolationCase):
    """wp-pi2.2 security review (must-fix #1): the cold server-launched howl
    path carries the launch payload's priority / workload class into the
    worker env (``WOLFEPACK_PRIORITY`` / ``WOLFEPACK_WORKLOAD_CLASS``), so the
    Go howl runner enforces the same $0 lan_compute hard blocks as the
    ``/api/runs/launch`` resolver above — even for non-selector models."""

    def test_launch_worker_sets_priority_and_workload_class_env(self):
        captured = []

        def _fake_spawn(args, cwd=None, env=None):
            captured.append((list(args), dict(env or {})))
            return mock.Mock(pid=12345)

        # Neutralise any host value so the "absent" assertions are deterministic.
        neutral = mock.patch.dict(os.environ, {"WOLFEPACK_PRIORITY": "", "WOLFEPACK_WORKLOAD_CLASS": ""})
        with neutral, \
             mock.patch.object(_server, "_find_howl_bin", return_value="/fake/howl"), \
             mock.patch.object(_server, "_spawn_detached", side_effect=_fake_spawn):
            _server._launch_worker(
                "local-basalt", self.tmp_dir, "acceptEdits", "r1", "lbl", "/tmp/t.md",
                role="pup", priority="p1", workload_class="billing",
            )
            _server._launch_worker(
                "local-basalt", self.tmp_dir, "acceptEdits", "r2", "lbl", "/tmp/t.md", role="pup",
            )
            _server._launch_worker(
                "local-basalt", self.tmp_dir, "acceptEdits", "r3", "lbl", "/tmp/t.md",
                role="pup", priority="   ", workload_class="  billing  ",
            )

        args1, env1 = captured[0]
        self.assertEqual(env1.get("WOLFEPACK_PRIORITY"), "p1")
        self.assertEqual(env1.get("WOLFEPACK_WORKLOAD_CLASS"), "billing")
        # The env is the carrier: no extra howl flags are emitted.
        self.assertNotIn("--priority", args1)
        self.assertNotIn("--workload-class", args1)

        # Defaults (empty) are never forwarded.
        _, env2 = captured[1]
        self.assertEqual(str(env2.get("WOLFEPACK_PRIORITY") or ""), "")
        self.assertEqual(str(env2.get("WOLFEPACK_WORKLOAD_CLASS") or ""), "")

        # Values are stripped; a whitespace-only priority is never forwarded.
        _, env3 = captured[2]
        self.assertEqual(str(env3.get("WOLFEPACK_PRIORITY") or ""), "")
        self.assertEqual(env3.get("WOLFEPACK_WORKLOAD_CLASS"), "billing")

        # The PowerShell fallback (no howl bin) carries the same env.
        captured.clear()
        with mock.patch.object(_server, "_find_howl_bin", return_value=None), \
             mock.patch.object(_server, "_spawn_detached", side_effect=_fake_spawn):
            _server._launch_worker(
                "local-basalt", self.tmp_dir, "acceptEdits", "r4", "lbl", "/tmp/t.md",
                role="pup", priority="p2", workload_class="migration",
            )
        _, env4 = captured[0]
        self.assertEqual(env4.get("WOLFEPACK_PRIORITY"), "p2")
        self.assertEqual(env4.get("WOLFEPACK_WORKLOAD_CLASS"), "migration")

    def test_execute_launch_cold_path_forwards_priority_and_workload_class(self):
        fake_route = {
            "effective_model": "local-basalt",
            "resolved_route": "basalt/qwen4-35b-a3b",
            "transport": "local_http",
            "billing_source": "local",
            "billing_label": "Local Basalt ($0)",
            "fallback_level": 0,
            "blocked": False,
            "requires_confirmation": False,
        }
        runs_dir = pathlib.Path(self._sub("launch-runs"))
        with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
             mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": False}), \
             mock.patch.object(_server, "_compute_spend_guard_stale", return_value={}), \
             mock.patch.object(_server._basalt_slots, "read_active_engine_mode", return_value=("quality", False)), \
             mock.patch.object(_server._providers, "resolve_execution_route", return_value=fake_route), \
             mock.patch.object(_server, "_launch_worker", return_value=mock.Mock(pid=4321)) as m_launch:
            code, body = _server._execute_launch({
                "model": "local-basalt",
                "cwd": self.tmp_dir,
                "permission_mode": "acceptEdits",
                "prompt": "do work",
                "tier": "pup",
                "priority": "p1",
                "workload_class": "billing",
            })
            self.assertEqual(code, 202, body)
            kwargs = m_launch.call_args.kwargs
            self.assertEqual(kwargs.get("priority"), "p1")
            self.assertEqual(kwargs.get("workload_class"), "billing")

            # A payload without the fields forwards empty defaults.
            m_launch.reset_mock()
            code, body = _server._execute_launch({
                "model": "local-basalt",
                "cwd": self.tmp_dir,
                "permission_mode": "acceptEdits",
                "prompt": "do work",
                "tier": "pup",
            })
            self.assertEqual(code, 202, body)
            kwargs = m_launch.call_args.kwargs
            self.assertEqual(kwargs.get("priority"), "")
            self.assertEqual(kwargs.get("workload_class"), "")


class TestRemoteNodeRegistryFields(NodeAgnosticIsolationCase):
    """The registry carries the wp-pi2.2 ``priority`` / ``model_id`` fields."""

    def _spec(self, **kw):
        base = {
            "node_id": "studio-a",
            "label": "Studio A",
            "node_class": rnr.NODE_CLASS_LAN_COMPUTE,
            "base_url": BASE_A,
            "engine": "mlx-lm",
            "api_surfaces": ("openai", "anthropic"),
            "max_slots": 4,
            "context_ceiling": 65536,
            "credential_env_ref": TOKEN_ENV,
            "enabled": True,
        }
        base.update(kw)
        return rnr.RemoteNodeSpec(**base)

    def test_defaults_and_round_trip(self) -> None:
        spec = self._spec()
        self.assertEqual(spec.priority, 0)
        self.assertIsNone(spec.model_id)
        self.assertEqual(spec.to_dict()["priority"], 0)
        self.assertIsNone(spec.to_dict()["model_id"])

        ranked = self._spec(priority=7, model_id="qwen4-35b-a3b")
        again = rnr.RemoteNodeSpec.from_dict(ranked.to_dict())
        self.assertEqual(again.priority, 7)
        self.assertEqual(again.model_id, "qwen4-35b-a3b")

        auto = self._spec(model_id="auto")
        self.assertEqual(auto.model_id, "auto")
        self.assertEqual(rnr.RemoteNodeSpec.from_dict(auto.to_dict()).model_id, "auto")

    def test_validation_rejects_unsafe_values(self) -> None:
        for bad in ("qwen 4", "qwen\n4", "../etc/passwd", "-bad", "x" * 200):
            with self.subTest(model_id=bad):
                with self.assertRaises(ValueError):
                    self._spec(model_id=bad)
        for bad in ("qwen4-35b a3b", "model;rm", "model|pipe"):
            with self.subTest(model_id=bad):
                with self.assertRaises(ValueError):
                    self._spec(model_id=bad)
        # Strict int, matching the wp-pi2.1 ``memory_gb`` convention: a string,
        # a bool, a float or an out-of-range rank is rejected.
        for bad in ("12", 1.5, True, -1001, 1001):
            with self.subTest(priority=bad):
                with self.assertRaises(ValueError):
                    self._spec(priority=bad)
        self.assertEqual(self._spec(priority=-5).priority, -5)
        # A blank model_id normalises to None (meaning "discover at launch").
        self.assertIsNone(self._spec(model_id="   ").model_id)


if __name__ == "__main__":
    unittest.main()