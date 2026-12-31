"""Hermetic tests for Den Lead Shift 1 Onboarding, Skip Controls & Shift 2 Rotation (wp-gwn.2)."""

from __future__ import annotations

import http.server
import json
import os
import pathlib
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

from tests import _isolation

_isolation.install_test_sandbox()

WOLFEDEN_DIR = _isolation.WOLFEDEN_DIR
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import onboarding_deps  # noqa: E402
import onboarding_shift1  # noqa: E402


def _http_request(
    url: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict | None = None,
):
    raw_body = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if raw_body is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=raw_body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), json.loads(err.read().decode("utf-8"))


_SAMPLE_PROFILE = {
    "name": "Vega",
    "pronouns": "she/her",
    "emoji": "🦊",
    "traits": ["razor-sharp", "curious", "detail-oriented", "fast-moving"],
}

_SAMPLE_DEPS = {
    "ok": True,
    "schema": "wolfeden-onboarding-deps.v1",
    "dependencies": [
        {
            "id": "git",
            "name": "Git",
            "required": True,
            "status": "installed",
            "detected_path": "git",
            "install_guidance": "Install Git.",
            "skip_consequence": "Worktrees will not work.",
        },
        {
            "id": "bd",
            "name": "Beads CLI (bd)",
            "required": False,
            "status": "missing",
            "detected_path": None,
            "install_guidance": "Install bd on your PATH.",
            "skip_consequence": "Task DAG will not work.",
        },
        {
            "id": "docker",
            "name": "Docker",
            "required": False,
            "status": "skipped",
            "detected_path": None,
            "install_guidance": "Install Docker Desktop.",
            "skip_consequence": "Optional container stacks will not work.",
        },
    ],
    "summary": {"installed": 1, "missing": 1, "skipped": 1, "total": 3},
}


class TestShift1PromptAndCatalog(unittest.TestCase):
    def test_canonical_stage_sequence_and_optional_dives(self):
        ids = tuple(stage["id"] for stage in onboarding_shift1.SHIFT1_STAGES)
        self.assertEqual(
            ids,
            ("dependencies", "hardware_budget", "first_project_pack", "settings_tour"),
        )
        self.assertEqual(onboarding_shift1.SHIFT1_STAGE_IDS, ids)
        tour_dives = onboarding_shift1.SHIFT1_STAGES[-1]["optional_dives"]
        for expected in ("Pulse checkpoints", "Skills & Standing Rules", "Plugins", "Fleet guardrails"):
            self.assertIn(expected, tour_dives)

    def test_build_shift1_system_prompt_contains_identity_deps_and_controls(self):
        prompt = onboarding_shift1.build_shift1_system_prompt(
            _SAMPLE_PROFILE,
            deps_snapshot=_SAMPLE_DEPS,
            state={"current_stage": "dependencies", "stages": {"dependencies": {"status": "pending"}}},
        )
        # Identity
        self.assertIn(onboarding_shift1.SHIFT1_PROMPT_MARKER, prompt)
        self.assertIn("Vega", prompt)
        self.assertIn("🦊", prompt)
        self.assertIn("she/her", prompt)
        for trait in _SAMPLE_PROFILE["traits"]:
            self.assertIn(trait, prompt)

        # Live dependency rows & warning rule
        self.assertIn("Git", prompt)
        self.assertIn("installed", prompt)
        self.assertIn("Beads CLI (bd)", prompt)
        self.assertIn("Install bd on your PATH.", prompt)
        self.assertIn("Task DAG will not work.", prompt)
        self.assertIn("Docker", prompt)
        self.assertIn("skipped", prompt)
        self.assertIn("explicit consequence acknowledgment", prompt)

        # Global vs Project Pack explanation
        self.assertIn("Global vs Project Pack settings", prompt)
        self.assertIn("inherits Global defaults", prompt)

        # Skip controls & optional dives
        self.assertIn("/skip-one", prompt)
        self.assertIn("/skip", prompt)
        self.assertIn("Pulse checkpoints", prompt)
        self.assertIn("Fleet guardrails", prompt)


class TestShift1CommandsAndStateMachine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wp-gwn-2-shift1-")
        self.state_path = pathlib.Path(self.tmp.name) / ".wolfepack" / "onboarding-state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_parse_shift1_command(self):
        self.assertEqual(
            onboarding_shift1.parse_shift1_command("/skip-one"),
            {"command": "skip_one", "raw": "/skip-one", "reason": ""},
        )
        self.assertEqual(
            onboarding_shift1.parse_shift1_command("  /SKIP-ONE   already checked\t "),
            {"command": "skip_one", "raw": "/skip-one", "reason": "already checked"},
        )
        self.assertEqual(
            onboarding_shift1.parse_shift1_command("/skip"),
            {"command": "skip_all", "raw": "/skip", "all": True, "reason": ""},
        )
        self.assertEqual(
            onboarding_shift1.parse_shift1_command("/skip --all jump straight in"),
            {"command": "skip_all", "raw": "/skip", "all": True, "reason": "jump straight in"},
        )
        self.assertEqual(
            onboarding_shift1.parse_shift1_command("/skip just go"),
            {"command": "skip_all", "raw": "/skip", "all": True, "reason": "just go"},
        )
        # Normal chat & look-alike prefixes must be ignored
        for ignored in ("", "   ", "hello world", "can we /skip-one?", "/skipper", "/skip-two", None):
            self.assertIsNone(onboarding_shift1.parse_shift1_command(ignored))

    def test_skip_one_advances_stage_by_stage_and_preserves_other_state(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps({"version": 1, "custom_marker": "keep-me"}),
            encoding="utf-8",
        )

        expected_next = [
            ("dependencies", "hardware_budget", False),
            ("hardware_budget", "first_project_pack", False),
            ("first_project_pack", "settings_tour", False),
            ("settings_tour", None, True),
        ]
        for skipped_id, next_id, ready in expected_next:
            res = onboarding_shift1.apply_shift1_command(
                f"/skip-one skipping {skipped_id}",
                state_path=self.state_path,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["command"], "skip_one")
            self.assertEqual(res["skipped_stage_ids"], [skipped_id])
            self.assertEqual(res["shift1"]["current_stage"], next_id)
            self.assertEqual(res["ready_for_shift2"], ready)
            self.assertEqual(res["shift1"]["shift1_complete"], ready)
            self.assertEqual(res["shift1"]["stages"][skipped_id]["status"], "skipped")
            self.assertEqual(
                res["shift1"]["stages"][skipped_id]["reason"],
                f"skipping {skipped_id}",
            )

        # Idempotent extra /skip-one after all stages are finished
        extra = onboarding_shift1.apply_shift1_command("/skip-one", state_path=self.state_path)
        self.assertEqual(extra["skipped_stage_ids"], [])
        self.assertTrue(extra["ready_for_shift2"])

        persisted = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["custom_marker"], "keep-me")
        self.assertEqual(persisted["shift1"]["skipped_stages"], list(onboarding_shift1.SHIFT1_STAGE_IDS))
        self.assertEqual(len(persisted["shift1"]["history"]), 4)

    def test_skip_all_marks_only_remaining_stages_and_records_retired_at(self):
        onboarding_shift1.complete_shift1_stage(
            "dependencies",
            preferences={"hardware": {"compute_mix": "local_gpu_plus_cloud"}},
            state_path=self.state_path,
        )
        res = onboarding_shift1.apply_shift1_command(
            "/skip --all ready now",
            state_path=self.state_path,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["command"], "skip_all")
        self.assertEqual(
            res["skipped_stage_ids"],
            ["hardware_budget", "first_project_pack", "settings_tour"],
        )
        shift1 = res["shift1"]
        self.assertEqual(shift1["stages"]["dependencies"]["status"], "done")
        self.assertEqual(shift1["stages"]["hardware_budget"]["status"], "skipped")
        self.assertTrue(shift1["shift1_complete"])
        self.assertTrue(shift1["ready_for_shift2"])
        self.assertIsNone(shift1["current_stage"])
        self.assertTrue(bool(shift1["retired_at"]))

        with self.assertRaises(ValueError):
            onboarding_shift1.apply_shift1_command("not a command", state_path=self.state_path)

    def test_complete_stage_merges_preferences_and_waits_for_earlier_stages(self):
        r1 = onboarding_shift1.complete_shift1_stage(
            "dependencies",
            state_path=self.state_path,
        )
        self.assertEqual(r1["shift1"]["current_stage"], "hardware_budget")
        self.assertFalse(r1["ready_for_shift2"])

        r2 = onboarding_shift1.complete_shift1_stage(
            "hardware_budget",
            preferences={
                "hardware": {"class": "local_gpu", "has_mac_node": True},
                "budget": {"weekly_usd": 25},
            },
            state_path=self.state_path,
        )
        self.assertEqual(r2["shift1"]["current_stage"], "first_project_pack")

        # Completing settings_tour early keeps ready_for_shift2 False until first_project_pack completes
        r_early = onboarding_shift1.complete_shift1_stage(
            "settings_tour",
            preferences={"budget": {"monthly_usd": 100}, "tour": {"dives": ["Pulse checkpoints"]}},
            state_path=self.state_path,
        )
        self.assertFalse(r_early["ready_for_shift2"])
        self.assertEqual(r_early["shift1"]["current_stage"], "first_project_pack")
        self.assertEqual(
            r_early["shift1"]["user_preferences"]["budget"],
            {"weekly_usd": 25, "monthly_usd": 100},
        )

        # Completing the remaining stage finishes Shift 1
        r_final = onboarding_shift1.complete_shift1_stage(
            "first_project_pack",
            preferences={"first_project": {"slug": "starter-app", "pack": "core"}},
            state_path=self.state_path,
        )
        self.assertTrue(r_final["ready_for_shift2"])
        self.assertTrue(r_final["shift1"]["shift1_complete"])
        self.assertIsNone(r_final["shift1"]["current_stage"])

        with self.assertRaises(ValueError):
            onboarding_shift1.complete_shift1_stage("unknown_stage", state_path=self.state_path)
        with self.assertRaises(ValueError):
            onboarding_shift1.complete_shift1_stage(
                "dependencies",
                preferences=["not", "a", "dict"],  # type: ignore[arg-type]
                state_path=self.state_path,
            )

    def test_shift2_rotation_retires_shift1_idempotently_and_hydrates_prompt(self):
        onboarding_deps.record_dependency_skip(
            "docker",
            acknowledged_consequence=True,
            state_path=self.state_path,
        )
        onboarding_shift1.complete_shift1_stage(
            "dependencies",
            state_path=self.state_path,
        )
        onboarding_shift1.complete_shift1_stage(
            "hardware_budget",
            preferences={
                "hardware": {"class": "unified_memory_mac"},
                "budget": {"weekly_usd": 30, "monthly_usd": 120},
            },
            state_path=self.state_path,
        )
        onboarding_shift1.complete_shift1_stage(
            "first_project_pack",
            preferences={"first_project": {"name": "Workbench", "lead": "Rook"}},
            state_path=self.state_path,
        )
        onboarding_shift1.complete_shift1_stage(
            "settings_tour",
            preferences={"tour": {"deep_dives": ["Fleet guardrails"]}},
            state_path=self.state_path,
        )

        handoff = onboarding_shift1.build_shift2_rotation_handoff(
            _SAMPLE_PROFILE,
            state_path=self.state_path,
        )
        self.assertTrue(handoff["ok"])
        self.assertEqual(handoff["schema"], "wolfeden-shift2-handoff.v1")
        self.assertEqual(handoff["shift_number"], 2)
        self.assertTrue(handoff["shift1_retired"])
        retired_at = handoff["retired_at"]
        self.assertTrue(bool(retired_at))

        manifest = handoff["handoff_manifest"]
        self.assertEqual(manifest["preferences"]["budget"], {"weekly_usd": 30, "monthly_usd": 120})
        self.assertEqual(manifest["preferences"]["hardware"], {"class": "unified_memory_mac"})
        self.assertEqual(manifest["preferences"]["first_project"], {"name": "Workbench", "lead": "Rook"})
        self.assertEqual(manifest["preferences"]["skipped_dependencies"], ["docker"])
        self.assertEqual(manifest["preferences"]["traits"], _SAMPLE_PROFILE["traits"])
        self.assertEqual(manifest["completed_stages"], list(onboarding_shift1.SHIFT1_STAGE_IDS))
        self.assertEqual(manifest["skipped_stages"], [])

        prompt = handoff["shift2_system_prompt"]
        self.assertIn("Vega", prompt)
        self.assertIn("Shift 2", prompt)
        self.assertIn("unified_memory_mac", prompt)
        self.assertIn("120", prompt)
        self.assertIn("Workbench", prompt)
        self.assertIn("docker", prompt)
        # Zero one-time Shift 1 onboarding prompt leakage
        for leaked in (
            onboarding_shift1.SHIFT1_PROMPT_MARKER,
            "Live Dependency Readiness Table",
            "Global vs Project Pack settings",
            "/skip-one",
            "/skip",
            "one-time Shift 1 guided onboarding",
        ):
            self.assertNotIn(leaked, prompt)

        # Idempotency check
        handoff_again = onboarding_shift1.build_shift2_rotation_handoff(
            _SAMPLE_PROFILE,
            state_path=self.state_path,
        )
        self.assertEqual(handoff_again["retired_at"], retired_at)
        self.assertEqual(handoff_again["shift_number"], 2)

        # Post-retirement commands are safe no-ops
        after_skip = onboarding_shift1.apply_shift1_command("/skip-one", state_path=self.state_path)
        self.assertEqual(after_skip["skipped_stage_ids"], [])
        self.assertTrue(after_skip["shift1"]["retired"])
        self.assertEqual(after_skip["shift1"]["retired_at"], retired_at)

    def test_env_override_isolates_shift1_state(self):
        with mock.patch.dict(os.environ, {"WOLFEPACK_ONBOARDING_STATE_PATH": str(self.state_path)}):
            onboarding_shift1.apply_shift1_command("/skip-one")
            loaded = onboarding_shift1.get_shift1_state()
            self.assertEqual(loaded["skipped_stages"], ["dependencies"])
            self.assertTrue(self.state_path.exists())


class TestShift1HTTP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wp-gwn-2-http-")
        self.state_path = pathlib.Path(self.tmp.name) / "onboarding-state.json"
        self.env_patch = mock.patch.dict(
            os.environ,
            {"WOLFEPACK_ONBOARDING_STATE_PATH": str(self.state_path)},
        )
        self.env_patch.start()
        self.srv_ctx = types.SimpleNamespace(DEMO_MODE=False, DEN_LEAD=_SAMPLE_PROFILE)
        srv_ctx_ref = self.srv_ctx

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def _json(self, status, payload, extra_headers=None):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(str(k), str(v))
                self.end_headers()
                self.wfile.write(body)

            def _drain_unread_body(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 0:
                    self.rfile.read(length)

            def _read_json_body(self, max_bytes=32768):
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    raise ValueError("empty body")
                if length > max_bytes:
                    raise ValueError("body too large")
                return json.loads(self.rfile.read(length).decode("utf-8"))

            def _require_authenticated_caller(self, *, drain_body=False):
                token = self.headers.get("Authorization", "")
                if token == "Bearer valid-test-token":
                    return {"kind": "human", "authenticated": True}
                if drain_body:
                    self._drain_unread_body()
                self._json(401, {"ok": False, "error": "auth required", "code": "human_auth_required"})
                return None

            def do_GET(self):
                parts = [p for p in self.path.split("?")[0].split("/") if p]
                if onboarding_shift1.handle_get_shift1_state(self, self.path, parts, {}, srv=srv_ctx_ref):
                    return
                self._json(404, {"ok": False, "error": "not found"})

            def do_POST(self):
                parts = [p for p in self.path.split("?")[0].split("/") if p]
                if onboarding_shift1.handle_post_shift1_action(self, self.path, parts, srv=srv_ctx_ref):
                    return
                self._json(404, {"ok": False, "error": "not found"})

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_unrelated_routes_return_false(self):
        status, _, _ = _http_request(f"{self.base_url}/api/other")
        self.assertEqual(status, 404)
        status, _, _ = _http_request(f"{self.base_url}/api/other", method="POST", body={})
        self.assertEqual(status, 404)

    def test_get_and_post_shift1_flow_auth_and_retirement(self):
        auth = {"Authorization": "Bearer valid-test-token"}

        # GET returns no-store, schema, 4 stages, and prompt preview
        status, headers, payload = _http_request(f"{self.base_url}/api/onboarding/shift1")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control") or headers.get("cache-control"), "no-store")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], "wolfeden-onboarding-shift1.v1")
        self.assertEqual(len(payload["stages"]), 4)
        self.assertIn("Vega", payload["prompt_preview"])
        self.assertIn("/skip-one", payload["prompt_preview"])

        # POST unauthenticated -> 401
        status, _, data = _http_request(
            f"{self.base_url}/api/onboarding/shift1/command",
            method="POST",
            body={"message": "/skip-one"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(data["code"], "human_auth_required")

        # POST invalid command -> 400
        status, headers, data = _http_request(
            f"{self.base_url}/api/onboarding/shift1/command",
            method="POST",
            body={"message": "hello there"},
            headers=auth,
        )
        self.assertEqual(status, 400)
        self.assertEqual(headers.get("Cache-Control") or headers.get("cache-control"), "no-store")
        self.assertEqual(data["code"], "invalid_shift1_command")

        # POST /skip-one -> 200
        status, headers, data = _http_request(
            f"{self.base_url}/api/onboarding/shift1/command",
            method="POST",
            body={"message": "/skip-one already checked"},
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control") or headers.get("cache-control"), "no-store")
        self.assertEqual(data["skipped_stage_ids"], ["dependencies"])
        self.assertEqual(data["shift1"]["current_stage"], "hardware_budget")

        # POST complete_stage -> 200
        status, _, data = _http_request(
            f"{self.base_url}/api/onboarding/shift1/command",
            method="POST",
            body={
                "action": "complete_stage",
                "stage_id": "hardware_budget",
                "preferences": {"budget": {"monthly_usd": 80}},
            },
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["shift1"]["current_stage"], "first_project_pack")

        # POST /skip -> 200
        status, _, data = _http_request(
            f"{self.base_url}/api/onboarding/shift1/command",
            method="POST",
            body={"command": "/skip"},
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertTrue(data["ready_for_shift2"])
        self.assertEqual(data["skipped_stage_ids"], ["first_project_pack", "settings_tour"])

        # POST rotate_to_shift2 -> 200
        status, headers, data = _http_request(
            f"{self.base_url}/api/onboarding/shift1/command",
            method="POST",
            body={"action": "rotate_to_shift2"},
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control") or headers.get("cache-control"), "no-store")
        self.assertTrue(data["shift1_retired"])
        self.assertEqual(data["shift_number"], 2)
        self.assertNotIn(onboarding_shift1.SHIFT1_PROMPT_MARKER, data["shift2_system_prompt"])

        # GET after retirement never serves the one-time onboarding prompt again
        status, _, payload = _http_request(f"{self.base_url}/api/onboarding/shift1")
        self.assertEqual(status, 200)
        self.assertTrue(payload["shift1"]["retired"])
        self.assertEqual(payload["shift1"]["shift_number"], 2)
        self.assertEqual(payload["prompt_preview"], "")

        # Demo mode -> 403
        self.srv_ctx.DEMO_MODE = True
        status, _, data = _http_request(
            f"{self.base_url}/api/onboarding/shift1/command",
            method="POST",
            body={"message": "/skip"},
            headers=auth,
        )
        self.assertEqual(status, 403)
        self.assertEqual(data["code"], "demo_mode")


if __name__ == "__main__":
    unittest.main()
