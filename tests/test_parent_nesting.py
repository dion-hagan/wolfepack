"""Unit tests for WolfeDen thread parent-nesting persistence, validation, and scoped fallback."""

import copy
import json
import pathlib
import sys
import tempfile
import types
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

import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


class _FakeHandler(_server.WolfeDenHandler):
    def __init__(self):
        self.responses = []

    def _json(self, status, payload):
        self.responses.append((status, payload))


def _make_session(
    sid,
    *,
    source="harness",
    role="pup",
    cwd="C:/code/beatstash",
    updated_at="2026-12-18T05:00:00Z",
    parent_id=None,
    parent_session_id=None,
    session_id=None,
    pack_id="claude",
    model="claude-sonnet",
    sender="orchestrator",
    alias_ids=None,
    is_subagent=False,
    label=None,
):
    return {
        "id": sid,
        "source": source,
        "run_id": sid.split(":", 1)[1] if ":" in sid else sid,
        "session_id": session_id,
        "agy_conversation_id": None,
        "prior_session_ids": [],
        "parent_session_id": parent_session_id,
        "parent_id": parent_id,
        "pack_id": pack_id,
        "provider_id": pack_id,
        "sender": sender,
        "role": role,
        "label": label or sid,
        "display_title": label or sid,
        "model": model,
        "resolved_model": model,
        "cwd": cwd,
        "status": "done",
        "started_at": updated_at,
        "updated_at": updated_at,
        "stats": {"est_cost_usd": 0.0, "is_subscription": True, "is_local": False},
        "uses_claude_model": pack_id == "claude",
        "is_subagent": is_subagent,
        "alias_ids": list(alias_ids or []),
    }


def _run_list_sessions(
    harness_sessions=None,
    claude_sessions=None,
    agy_sessions=None,
    thread_projects=None,
    projects_state_override=...,
):
    if projects_state_override is ...:
        proj_state = {"projects": [], "thread_projects": dict(thread_projects or {})}
    else:
        proj_state = projects_state_override
    prev_name_map = dict(_server._SESSION_NAME_MAP)
    try:
        with mock.patch.object(_server, "_list_harness_sessions", return_value=copy.deepcopy(list(harness_sessions or []))), \
             mock.patch.object(_server, "_list_claude_sessions", return_value=copy.deepcopy(list(claude_sessions or []))), \
             mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=copy.deepcopy(list(agy_sessions or []))), \
             mock.patch.object(_projects, "load_projects_state", return_value=proj_state), \
             mock.patch.object(_providers, "load_profiles_state", return_value={"profiles": []}) as m_profiles, \
             mock.patch.object(_server, "_attach_git_pr", side_effect=lambda s: s), \
             mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
             mock.patch.object(_server, "_read_wolfeden_config", return_value={}), \
             mock.patch.object(_server, "_attach_plan_quota_stats", side_effect=lambda s, **kw: s), \
             mock.patch.object(_server, "_session_billing_info", return_value=("subscription", "Plan")):
            result = _server._list_sessions()
            return result, m_profiles.call_count
    finally:
        _server._SESSION_NAME_MAP = prev_name_map


class PostLaunchParentPersistenceTests(unittest.TestCase):
    def _invoke_post_launch(
        self,
        payload,
        *,
        runs_dir,
        run_id="run-fixed-001",
        transport="claude_cli",
        warm_enabled=True,
    ):
        handler = _FakeHandler()
        route = {
            "effective_model": payload.get("model", "claude-sonnet"),
            "resolved_route": payload.get("model", "claude-sonnet"),
            "transport": transport,
            "billing_source": "subscription",
            "billing_label": "Plan",
            "fallback_level": 0,
            "warning": "",
            "blocked": False,
            "requires_confirmation": False,
        }
        fake_proc = types.SimpleNamespace(pid=42424)
        with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
             mock.patch.object(_server, "_new_run_id", return_value=run_id), \
             mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
             mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": warm_enabled}), \
             mock.patch.object(_providers, "resolve_execution_route", return_value=route), \
             mock.patch.object(_providers, "session_pack_id", return_value="claude"), \
             mock.patch.object(_server, "_find_claude_exe", return_value="claude"), \
             mock.patch.object(_server, "_write_temp_text", return_value=str(runs_dir / "task.tmp")), \
             mock.patch.object(_server, "_record_launch_event"), \
             mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy, \
             mock.patch.object(_server._WARM_POOL, "send_message") as m_warm, \
             mock.patch.object(_server, "_launch_worker", return_value=fake_proc) as m_cold, \
             mock.patch.object(_projects, "assign_thread_project") as m_assign:
            handler._post_launch(payload)
        return handler.responses, {"agy": m_agy, "warm": m_warm, "cold": m_cold, "assign": m_assign}

    def test_post_launch_persists_parent_fields_on_warm_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            payload = {
                "model": "claude-sonnet",
                "cwd": tmp,
                "permission_mode": "acceptEdits",
                "prompt": "Build widget",
                "tier": "pup",
                "parent_id": "  harness:alpha-bram  ",
                "parent_session_id": "11111111-2222-3333-4444-555555555555",
            }
            responses, mocks = self._invoke_post_launch(payload, runs_dir=runs_dir, transport="claude_cli", warm_enabled=True)
            self.assertEqual(len(responses), 1)
            self.assertEqual(responses[0][0], 202)
            mocks["warm"].assert_called_once()
            meta = json.loads((runs_dir / "run-fixed-001.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["parent_id"], "harness:alpha-bram")
            self.assertEqual(meta["parent_session_id"], "11111111-2222-3333-4444-555555555555")

    def test_post_launch_persists_parent_fields_on_agy_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            payload = {
                "model": "antigravity-pro",
                "cwd": tmp,
                "permission_mode": "acceptEdits",
                "prompt": "Research bug",
                "tier": "beta",
                "parent_id": "harness:alpha-sara",
            }
            responses, mocks = self._invoke_post_launch(payload, runs_dir=runs_dir, transport="agy_cli", warm_enabled=False)
            self.assertEqual(responses[0][0], 202)
            mocks["agy"].assert_called_once()
            meta_updates = mocks["agy"].call_args.kwargs["meta_updates"]
            self.assertEqual(meta_updates["parent_id"], "harness:alpha-sara")
            self.assertIsNone(meta_updates["parent_session_id"])
            meta = json.loads((runs_dir / "run-fixed-001.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["parent_id"], "harness:alpha-sara")
            self.assertIsNone(meta["parent_session_id"])

    def test_post_launch_persists_and_forwards_parent_on_cold_worker_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            payload = {
                "model": "claude-sonnet",
                "cwd": tmp,
                "permission_mode": "acceptEdits",
                "prompt": "Run cold worker",
                "tier": "pup",
                "parent_id": "harness:alpha-sara",
            }
            responses, mocks = self._invoke_post_launch(payload, runs_dir=runs_dir, transport="claude_cli", warm_enabled=False)
            self.assertEqual(responses[0][0], 202)
            mocks["cold"].assert_called_once()
            self.assertEqual(mocks["cold"].call_args.kwargs["parent_session_id"], "harness:alpha-sara")
            meta = json.loads((runs_dir / "run-fixed-001.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["parent_id"], "harness:alpha-sara")
            self.assertIsNone(meta["parent_session_id"])

    def test_post_launch_cold_worker_prefers_parent_id_over_parent_session_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            payload = {
                "model": "claude-sonnet",
                "cwd": tmp,
                "permission_mode": "acceptEdits",
                "prompt": "Run cold worker",
                "parent_id": "harness:alpha-sara",
                "parent_session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            }
            responses, mocks = self._invoke_post_launch(payload, runs_dir=runs_dir, transport="claude_cli", warm_enabled=False)
            self.assertEqual(responses[0][0], 202)
            self.assertEqual(
                mocks["cold"].call_args.kwargs["parent_session_id"],
                "harness:alpha-sara",
            )

            # When only parent_session_id is supplied, it is forwarded.
            payload_psid = {
                "model": "claude-sonnet",
                "cwd": tmp,
                "permission_mode": "acceptEdits",
                "prompt": "Run cold worker",
                "parent_session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            }
            responses2, mocks2 = self._invoke_post_launch(
                payload_psid, runs_dir=runs_dir, run_id="run-fixed-002", transport="claude_cli", warm_enabled=False
            )
            self.assertEqual(responses2[0][0], 202)
            self.assertEqual(
                mocks2["cold"].call_args.kwargs["parent_session_id"],
                "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            )

    def test_post_launch_validates_parent_refs_and_rejects_bad_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            bad_values = [
                123,
                True,
                ["harness:a"],
                {"id": "harness:a"},
                "a" * 241,
                "harness:abc\ndef",
                "harness:abc\rdef",
                "harness:abc\x00def",
                "harness:abc\tdef",
                "\n",
                "-ForceModel",
                "--force-model",
                "-",
                "harness:has space",
                "harness:a;whoami",
                "harness:a'b",
                "harness:a\"b",
                " " * 600,
            ]
            for field in ("parent_id", "parent_session_id"):
                for bad in bad_values:
                    payload = {
                        "model": "claude-sonnet",
                        "cwd": tmp,
                        "permission_mode": "acceptEdits",
                        "prompt": "Hello",
                        field: bad,
                    }
                    responses, mocks = self._invoke_post_launch(payload, runs_dir=runs_dir)
                    self.assertEqual(len(responses), 1, msg=f"{field}={bad!r}")
                    self.assertEqual(responses[0][0], 400, msg=f"{field}={bad!r}")
                    self.assertEqual(responses[0][1]["error"], f"invalid {field}", msg=f"{field}={bad!r}")
                    mocks["warm"].assert_not_called()
                    mocks["cold"].assert_not_called()

    def test_post_launch_blank_parent_refs_normalize_to_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            payload = {
                "model": "claude-sonnet",
                "cwd": tmp,
                "permission_mode": "acceptEdits",
                "prompt": "Hello",
                "parent_id": "   ",
                "parent_session_id": "",
            }
            responses, _mocks = self._invoke_post_launch(payload, runs_dir=runs_dir)
            self.assertEqual(responses[0][0], 202)
            meta = json.loads((runs_dir / "run-fixed-001.meta.json").read_text(encoding="utf-8"))
            self.assertIsNone(meta["parent_id"])
            self.assertIsNone(meta["parent_session_id"])

    def test_post_launch_rejects_self_parenting(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            for field in ("parent_id", "parent_session_id"):
                payload = {
                    "model": "claude-sonnet",
                    "cwd": tmp,
                    "permission_mode": "acceptEdits",
                    "prompt": "Hello",
                    field: "harness:run-self-1",
                }
                responses, mocks = self._invoke_post_launch(payload, runs_dir=runs_dir, run_id="run-self-1")
                self.assertEqual(responses[0][0], 400, msg=field)
                self.assertEqual(responses[0][1]["error"], f"invalid {field}", msg=field)
                mocks["warm"].assert_not_called()
                mocks["cold"].assert_not_called()

    def test_post_launch_rejects_parent_on_alpha_tier(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            for field in ("parent_id", "parent_session_id"):
                payload = {
                    "model": "claude-sonnet",
                    "cwd": tmp,
                    "permission_mode": "acceptEdits",
                    "prompt": "Lead the team",
                    "tier": "alpha",
                    field: "harness:alpha-other",
                }
                responses, mocks = self._invoke_post_launch(payload, runs_dir=runs_dir)
                self.assertEqual(responses[0][0], 400, msg=field)
                self.assertEqual(responses[0][1]["error"], "alpha sessions cannot have a parent", msg=field)
                mocks["warm"].assert_not_called()
                mocks["cold"].assert_not_called()
                mocks["agy"].assert_not_called()

    def test_launch_worker_passes_parent_flag_to_howl_and_packrun(self):
        with mock.patch.object(_server, "_find_howl_bin", return_value="C:/bin/howl.exe"), \
             mock.patch.object(_server, "_spawn_detached") as m_spawn:
            _server._launch_worker(
                "claude-sonnet", "C:/code/repo", "acceptEdits", "run-1", "lbl", "C:/tmp/task.txt",
                parent_session_id="harness:alpha-1",
            )
        howl_args = m_spawn.call_args.args[0]
        self.assertIn("--parent=harness:alpha-1", howl_args)

        with mock.patch.object(_server, "_find_howl_bin", return_value=None), \
             mock.patch.object(_server, "_spawn_detached") as m_spawn:
            _server._launch_worker(
                "claude-sonnet", "C:/code/repo", "acceptEdits", "run-1", "lbl", "C:/tmp/task.txt",
                parent_session_id="harness:alpha-1",
            )
        ps_args = m_spawn.call_args.args[0]
        self.assertIn("-ParentSessionId", ps_args)
        self.assertEqual(ps_args[ps_args.index("-ParentSessionId") + 1], "harness:alpha-1")

    def test_launch_worker_skips_invalid_or_leading_dash_parent_ref(self):
        for bad_ref in ("-ForceModel", "--force-model", "-", "harness:a b", "harness:a\nb", "harness:a;whoami", "harness:a'b"):
            with mock.patch.object(_server, "_find_howl_bin", return_value="C:/bin/howl.exe"), \
                 mock.patch.object(_server, "_spawn_detached") as m_spawn:
                _server._launch_worker(
                    "claude-sonnet", "C:/code/repo", "acceptEdits", "run-1", "lbl", "C:/tmp/task.txt",
                    parent_session_id=bad_ref,
                )
            howl_args = m_spawn.call_args.args[0]
            self.assertFalse(any(a.startswith("--parent") for a in howl_args), msg=f"howl leaked {bad_ref!r}")

            with mock.patch.object(_server, "_find_howl_bin", return_value=None), \
                 mock.patch.object(_server, "_spawn_detached") as m_spawn:
                _server._launch_worker(
                    "claude-sonnet", "C:/code/repo", "acceptEdits", "run-1", "lbl", "C:/tmp/task.txt",
                    parent_session_id=bad_ref,
                )
            ps_args = m_spawn.call_args.args[0]
            self.assertNotIn("-ParentSessionId", ps_args, msg=f"packrun leaked {bad_ref!r}")

    def test_post_reply_cold_worker_forwards_parent_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            route = {
                "effective_model": "claude-sonnet",
                "resolved_route": "claude-sonnet",
                "transport": "claude_cli",
                "billing_source": "subscription",
                "billing_label": "Plan",
                "fallback_level": 0,
                "warning": "",
                "blocked": False,
                "requires_confirmation": False,
            }
            for meta_parent, expected_forwarded in (
                ({"parent_id": "harness:alpha-bram", "parent_session_id": "11111111-1111-1111-1111-111111111111"}, "harness:alpha-bram"),
                ({"parent_id": None, "parent_session_id": "11111111-1111-1111-1111-111111111111"}, "11111111-1111-1111-1111-111111111111"),
            ):
                handler = _FakeHandler()
                meta = {
                    "id": "harness:pup-1",
                    "source": "harness",
                    "run_id": "pup-1",
                    "session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                    "cwd": tmp,
                    "model": "claude-sonnet",
                    "permission_mode": "acceptEdits",
                    "role": "pup",
                    "label": "Build Pup",
                    **meta_parent,
                }
                with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                     mock.patch.object(_server, "_session_items", return_value=(meta, [], 0)), \
                     mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                     mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": False}), \
                     mock.patch.object(_providers, "resolve_execution_route", return_value=route), \
                     mock.patch.object(_server, "_write_temp_text", return_value=str(runs_dir / "reply.tmp")), \
                     mock.patch.object(_server, "_launch_worker") as m_cold:
                    handler._post_reply("harness:pup-1", {"message": "Follow-up"})
                self.assertEqual(handler.responses[0][0], 202)
                m_cold.assert_called_once()
                self.assertEqual(m_cold.call_args.kwargs["parent_session_id"], expected_forwarded)


class EnrichHarnessEntryTests(unittest.TestCase):
    def test_enrich_harness_entry_preserves_parent_id_and_pack_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            meta = {
                "run_id": "pup-1",
                "label": "Build Pup",
                "role": "pup",
                "model": "claude-sonnet",
                "cwd": tmp,
                "status": "done",
                "parent_id": "  harness:alpha-bram  ",
                "parent_session_id": "11111111-2222-3333-4444-555555555555",
                "pack_id": "antigravity",
            }
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                 mock.patch.object(_server, "_session_billing_info", return_value=("subscription", "Plan")):
                out = _server._enrich_harness_entry(meta, "pup-1")
            self.assertEqual(out["parent_id"], "harness:alpha-bram")
            self.assertEqual(out["parent_session_id"], "11111111-2222-3333-4444-555555555555")
            self.assertEqual(out["pack_id"], "antigravity")

    def test_enrich_harness_entry_cleans_invalid_blank_or_self_parent_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp)
            bad_refs = (
                None,
                "",
                "   ",
                42,
                ["harness:x"],
                "-ForceModel",
                "--flag",
                "harness:abc\ndef",
                "harness:pup-2",
            )
            for raw_ref in bad_refs:
                meta = {
                    "run_id": "pup-2",
                    "label": "Build Pup",
                    "role": "pup",
                    "model": "claude-sonnet",
                    "cwd": tmp,
                    "status": "done",
                    "parent_id": raw_ref,
                    "parent_session_id": raw_ref,
                }
                with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                     mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                     mock.patch.object(_server, "_git_branch_for", return_value=(None, "")), \
                     mock.patch.object(_server, "_session_billing_info", return_value=("subscription", "Plan")):
                    out = _server._enrich_harness_entry(meta, "pup-2")
                self.assertIsNone(out["parent_id"], msg=f"parent_id={raw_ref!r}")
                self.assertIsNone(out["parent_session_id"], msg=f"parent_session_id={raw_ref!r}")


class ListSessionsParentNestingTests(unittest.TestCase):
    def _assert_acyclic_and_valid_promotions(self, sessions, initial_roles):
        by_id = {s["id"]: s for s in sessions}
        for s in sessions:
            seen = {s["id"]}
            cur = s.get("parent_id")
            while cur:
                self.assertNotIn(cur, seen, msg=f"Cycle detected starting at {s['id']}")
                self.assertIn(cur, by_id, msg=f"Dangling parent_id {cur} on {s['id']}")
                seen.add(cur)
                cur = by_id[cur].get("parent_id")
        actual_parents = {s["parent_id"] for s in sessions if s.get("parent_id")}
        for s in sessions:
            if initial_roles.get(s["id"]) == "pup" and s["role"] == "beta":
                self.assertIn(s["id"], actual_parents, msg=f"Broken parent {s['id']} falsely promoted to beta")

    def test_explicit_parent_id_on_harness_beats_newer_alpha_and_loads_profiles_once(self):
        alpha_old = _make_session(
            "harness:alpha-bram",
            role="alpha",
            cwd="C:/code/other-repo",
            updated_at="2026-12-18T01:00:00Z",
            pack_id="antigravity",
        )
        alpha_new = _make_session(
            "harness:alpha-kestrel",
            role="alpha",
            cwd="C:/code/beatstash",
            updated_at="2026-12-18T06:00:00Z",
            pack_id="claude",
        )
        pup = _make_session(
            "harness:pup-1",
            role="pup",
            cwd="C:/code/beatstash",
            updated_at="2026-12-18T05:00:00Z",
            pack_id="claude",
            parent_id="harness:alpha-bram",
        )
        sessions, profile_loads = _run_list_sessions(
            harness_sessions=[alpha_old, alpha_new, pup],
            thread_projects={"harness:alpha-kestrel": "proj_a", "harness:pup-1": "proj_a"},
        )
        by_id = {s["id"]: s for s in sessions}
        self.assertEqual(by_id["harness:pup-1"]["parent_id"], "harness:alpha-bram")
        self.assertEqual(profile_loads, 1)

    def test_parent_session_id_resolves_canonical_by_id_and_raw_uuid(self):
        alpha_1 = _make_session(
            "harness:alpha-1",
            role="alpha",
            session_id="11111111-1111-1111-1111-111111111111",
            updated_at="2026-12-18T01:00:00Z",
        )
        alpha_2 = _make_session(
            "harness:alpha-2",
            role="alpha",
            session_id="22222222-2222-2222-2222-222222222222",
            updated_at="2026-12-18T05:00:00Z",
        )
        pup_by_canonical = _make_session(
            "harness:pup-canon",
            role="pup",
            parent_session_id="harness:alpha-1",
            updated_at="2026-12-18T04:00:00Z",
        )
        pup_by_uuid = _make_session(
            "harness:pup-uuid",
            role="pup",
            parent_session_id="11111111-1111-1111-1111-111111111111",
            updated_at="2026-12-18T04:00:00Z",
        )
        sessions, _ = _run_list_sessions(harness_sessions=[alpha_1, alpha_2, pup_by_canonical, pup_by_uuid])
        by_id = {s["id"]: s for s in sessions}
        self.assertEqual(by_id["harness:pup-canon"]["parent_id"], "harness:alpha-1")
        self.assertEqual(by_id["harness:pup-uuid"]["parent_id"], "harness:alpha-1")

    def test_cycle_safety_self_two_node_and_three_node_cycles(self):
        # Self-parenting (no Alpha present so fallback returns None)
        self_pup = _make_session(
            "harness:self",
            role="pup",
            parent_id="harness:self",
            updated_at="2026-12-18T05:00:00Z",
        )
        # 2-node cycle: A <-> B
        a2 = _make_session("harness:a2", role="pup", parent_id="harness:b2", updated_at="2026-12-18T04:00:00Z")
        b2 = _make_session("harness:b2", role="pup", parent_id="harness:a2", updated_at="2026-12-18T03:00:00Z")
        # 3-node cycle: A3 -> B3 -> C3 -> A3
        a3 = _make_session("harness:a3", role="pup", parent_id="harness:b3", updated_at="2026-12-18T02:30:00Z")
        b3 = _make_session("harness:b3", role="pup", parent_id="harness:c3", updated_at="2026-12-18T02:20:00Z")
        c3 = _make_session("harness:c3", role="pup", parent_id="harness:a3", updated_at="2026-12-18T02:10:00Z")

        all_in = [self_pup, a2, b2, a3, b3, c3]
        initial_roles = {s["id"]: s["role"] for s in all_in}
        sessions, _ = _run_list_sessions(harness_sessions=all_in)
        by_id = {s["id"]: s for s in sessions}

        self.assertIsNone(by_id["harness:self"]["parent_id"])
        self.assertEqual(by_id["harness:self"]["role"], "pup")
        # In A2 <-> B2, all cycle nodes are cleared so neither is promoted to beta.
        self.assertIsNone(by_id["harness:a2"]["parent_id"])
        self.assertIsNone(by_id["harness:b2"]["parent_id"])
        self.assertEqual(by_id["harness:a2"]["role"], "pup")
        self.assertEqual(by_id["harness:b2"]["role"], "pup")
        # In A3 -> B3 -> C3 -> A3, all cycle nodes are cleared so none is promoted to beta.
        self.assertIsNone(by_id["harness:a3"]["parent_id"])
        self.assertIsNone(by_id["harness:b3"]["parent_id"])
        self.assertIsNone(by_id["harness:c3"]["parent_id"])
        self.assertEqual(by_id["harness:a3"]["role"], "pup")
        self.assertEqual(by_id["harness:b3"]["role"], "pup")
        self.assertEqual(by_id["harness:c3"]["role"], "pup")
        self._assert_acyclic_and_valid_promotions(sessions, initial_roles)

    def test_cycle_safety_lasso_and_dangling_chain_preserve_valid_child_link(self):
        # Lasso: D -> A <-> B where D is newest. D -> A must stay intact; A <-> B must clear cleanly.
        d = _make_session("harness:d", role="pup", parent_id="harness:a", updated_at="2026-12-18T06:00:00Z")
        a = _make_session("harness:a", role="pup", parent_id="harness:b", updated_at="2026-12-18T05:00:00Z")
        b = _make_session("harness:b", role="pup", parent_id="harness:a", updated_at="2026-12-18T04:00:00Z")
        # Dangling chain: X -> Y -> missing. X -> Y must stay intact; Y -> missing cleared.
        x = _make_session("harness:x", role="pup", parent_id="harness:y", updated_at="2026-12-18T03:00:00Z")
        y = _make_session("harness:y", role="pup", parent_id="harness:missing", updated_at="2026-12-18T02:00:00Z")

        all_in = [d, a, b, x, y]
        initial_roles = {s["id"]: s["role"] for s in all_in}
        sessions, _ = _run_list_sessions(harness_sessions=all_in)
        by_id = {s["id"]: s for s in sessions}

        self.assertEqual(by_id["harness:d"]["parent_id"], "harness:a")
        self.assertIsNone(by_id["harness:a"]["parent_id"])
        self.assertIsNone(by_id["harness:b"]["parent_id"])
        self.assertEqual(by_id["harness:a"]["role"], "beta")
        self.assertEqual(by_id["harness:b"]["role"], "pup")
        self.assertEqual(by_id["harness:d"]["role"], "pup")

        self.assertEqual(by_id["harness:x"]["parent_id"], "harness:y")
        self.assertIsNone(by_id["harness:y"]["parent_id"])
        self.assertEqual(by_id["harness:y"]["role"], "beta")
        self._assert_acyclic_and_valid_promotions(sessions, initial_roles)

    def test_explicit_parent_resolves_via_deduped_alias_ids(self):
        alpha = _make_session(
            "harness:alpha-1",
            role="alpha",
            cwd="C:/code/other-repo",
            session_id="aaaa1111-1111-1111-1111-111111111111",
            updated_at="2026-12-18T01:00:00Z",
        )
        alpha_newer = _make_session(
            "harness:alpha-2",
            role="alpha",
            cwd="C:/code/beatstash",
            updated_at="2026-12-18T06:00:00Z",
        )
        claude_dup = _make_session(
            "claude:aaaa1111-1111-1111-1111-111111111111",
            source="claude",
            role="alpha",
            session_id="aaaa1111-1111-1111-1111-111111111111",
            updated_at="2026-12-18T01:00:00Z",
        )
        pup_by_pid = _make_session(
            "harness:pup-pid",
            role="pup",
            cwd="C:/code/beatstash",
            parent_id="claude:aaaa1111-1111-1111-1111-111111111111",
            updated_at="2026-12-18T05:00:00Z",
        )
        pup_by_psid = _make_session(
            "harness:pup-psid",
            role="pup",
            cwd="C:/code/beatstash",
            parent_session_id="claude:aaaa1111-1111-1111-1111-111111111111",
            updated_at="2026-12-18T04:00:00Z",
        )
        sessions, _ = _run_list_sessions(
            harness_sessions=[alpha, alpha_newer, pup_by_pid, pup_by_psid],
            claude_sessions=[claude_dup],
        )
        by_id = {s["id"]: s for s in sessions}
        self.assertEqual(by_id["harness:pup-pid"]["parent_id"], "harness:alpha-1")
        self.assertEqual(by_id["harness:pup-psid"]["parent_id"], "harness:alpha-1")

        # Alias self-parenting must be blocked (when no other fallback Alpha matches).
        self_alias_pup = _make_session(
            "harness:pup-self-alias",
            role="pup",
            cwd="C:/code/isolated",
            sender="user",
            session_id="cccc3333-3333-3333-3333-333333333333",
            parent_id="claude:cccc3333-3333-3333-3333-333333333333",
            parent_session_id="claude:cccc3333-3333-3333-3333-333333333333",
            updated_at="2026-12-18T05:00:00Z",
        )
        self_claude_dup = _make_session(
            "claude:cccc3333-3333-3333-3333-333333333333",
            source="claude",
            role="pup",
            session_id="cccc3333-3333-3333-3333-333333333333",
            updated_at="2026-12-18T05:00:00Z",
        )
        sessions_self, _ = _run_list_sessions(
            harness_sessions=[self_alias_pup],
            claude_sessions=[self_claude_dup],
        )
        self.assertIsNone({s["id"]: s for s in sessions_self}["harness:pup-self-alias"]["parent_id"])

        # Pre-indexing race window: prefixed claude:/antigravity: ref before transcript merge resolves via _lookup_sid.
        alpha_agy = _make_session(
            "harness:alpha-agy",
            role="alpha",
            cwd="C:/code/other-repo",
            session_id="dddd4444-4444-4444-4444-444444444444",
            updated_at="2026-12-18T01:00:00Z",
        )
        pup_race_claude = _make_session(
            "harness:pup-race-c",
            role="pup",
            cwd="C:/code/beatstash",
            parent_id="claude:aaaa1111-1111-1111-1111-111111111111",
            updated_at="2026-12-18T05:00:00Z",
        )
        pup_race_agy = _make_session(
            "harness:pup-race-a",
            role="pup",
            cwd="C:/code/beatstash",
            parent_session_id="antigravity:dddd4444-4444-4444-4444-444444444444",
            updated_at="2026-12-18T04:00:00Z",
        )
        sessions_race, _ = _run_list_sessions(
            harness_sessions=[alpha, alpha_agy, alpha_newer, pup_race_claude, pup_race_agy],
        )
        race_by_id = {s["id"]: s for s in sessions_race}
        self.assertEqual(race_by_id["harness:pup-race-c"]["parent_id"], "harness:alpha-1")
        self.assertEqual(race_by_id["harness:pup-race-a"]["parent_id"], "harness:alpha-agy")

    def test_three_level_chain_promotes_middle_pup_to_beta(self):
        alpha = _make_session(
            "harness:alpha-top",
            role="alpha",
            cwd="C:/code/wolfepack",
            updated_at="2026-12-18T01:00:00Z",
        )
        pup1 = _make_session(
            "harness:pup-mid",
            role="pup",
            cwd="C:/code/wolfepack",
            parent_id="harness:alpha-top",
            updated_at="2026-12-18T02:00:00Z",
        )
        pup2 = _make_session(
            "harness:pup-leaf",
            role="pup",
            cwd="C:/code/wolfepack",
            parent_id="harness:pup-mid",
            updated_at="2026-12-18T03:00:00Z",
        )
        all_in = [alpha, pup1, pup2]
        initial_roles = {s["id"]: s["role"] for s in all_in}
        sessions, _ = _run_list_sessions(harness_sessions=all_in)
        by_id = {s["id"]: s for s in sessions}
        self.assertIsNone(by_id["harness:alpha-top"]["parent_id"])
        self.assertEqual(by_id["harness:alpha-top"]["role"], "alpha")
        self.assertEqual(by_id["harness:pup-mid"]["parent_id"], "harness:alpha-top")
        self.assertEqual(by_id["harness:pup-mid"]["role"], "beta")
        self.assertEqual(by_id["harness:pup-leaf"]["parent_id"], "harness:pup-mid")
        self.assertEqual(by_id["harness:pup-leaf"]["role"], "pup")
        self._assert_acyclic_and_valid_promotions(sessions, initial_roles)

    def test_list_sessions_handles_none_pack_provider_and_empty_or_none_projects_state(self):
        for proj_override in ({}, None):
            alpha_claude = _make_session(
                "harness:alpha-c",
                role="alpha",
                cwd="C:/code/wolfepack",
                model="claude-opus",
                pack_id=None,
                updated_at="2026-12-18T02:00:00Z",
            )
            alpha_claude["provider_id"] = None
            alpha_codex = _make_session(
                "harness:alpha-x",
                role="alpha",
                cwd="C:/code/wolfepack",
                model="codex-gpt",
                pack_id=None,
                updated_at="2026-12-18T06:00:00Z",
            )
            alpha_codex["provider_id"] = None
            pup = _make_session(
                "harness:pup-c",
                role="pup",
                cwd="C:/code/wolfepack",
                model="claude-sonnet",
                pack_id=None,
                updated_at="2026-12-18T05:00:00Z",
            )
            pup["provider_id"] = None

            sessions, _ = _run_list_sessions(
                harness_sessions=[alpha_claude, alpha_codex, pup],
                projects_state_override=proj_override,
            )
            by_id = {s["id"]: s for s in sessions}
            self.assertEqual(by_id["harness:pup-c"]["pack_id"], "claude")
            self.assertTrue(by_id["harness:pup-c"]["provider_id"])
            self.assertEqual(by_id["harness:pup-c"]["parent_id"], "harness:alpha-c")

    def test_scoped_fallback_same_project_beats_newer_cross_project_alpha_same_repo(self):
        # Reproduces Sara/Bram vs Kestrel on the same repo root.
        sara = _make_session(
            "harness:alpha-sara",
            role="alpha",
            cwd="C:/code/wolfepack",
            pack_id="antigravity",
            updated_at="2026-12-18T03:00:00Z",
        )
        kestrel = _make_session(
            "harness:alpha-kestrel",
            role="alpha",
            cwd="C:/code/wolfepack",
            pack_id="claude",
            updated_at="2026-12-18T06:00:00Z",
        )
        bram = _make_session(
            "harness:beta-bram",
            role="beta",
            cwd="C:/code/wolfepack/.claude/worktrees/fix-nesting",
            pack_id="claude",
            updated_at="2026-12-18T05:00:00Z",
        )
        sessions, _ = _run_list_sessions(
            harness_sessions=[sara, kestrel, bram],
            thread_projects={
                "harness:alpha-sara": "proj_hearthworks",
                "harness:beta-bram": "proj_hearthworks",
                "harness:alpha-kestrel": "proj_beatstash",
            },
        )
        by_id = {s["id"]: s for s in sessions}
        self.assertEqual(by_id["harness:beta-bram"]["parent_id"], "harness:alpha-sara")

    def test_scoped_fallback_same_project_tiebreak_order(self):
        # Within same project: (a) pack+repo > (b) pack > (c) repo > (d) newest.
        alpha_newest_other = _make_session(
            "harness:a-newest",
            role="alpha",
            cwd="C:/code/other",
            pack_id="codex",
            updated_at="2026-12-18T06:00:00Z",
        )
        alpha_same_repo = _make_session(
            "harness:a-repo",
            role="alpha",
            cwd="C:/code/wolfepack",
            pack_id="codex",
            updated_at="2026-12-18T05:00:00Z",
        )
        alpha_same_pack = _make_session(
            "harness:a-pack",
            role="alpha",
            cwd="C:/code/other",
            pack_id="claude",
            updated_at="2026-12-18T04:00:00Z",
        )
        alpha_both = _make_session(
            "harness:a-both",
            role="alpha",
            cwd="C:/code/wolfepack",
            pack_id="claude",
            updated_at="2026-12-18T03:00:00Z",
        )
        pup = _make_session(
            "harness:pup-1",
            role="pup",
            cwd="C:/code/wolfepack",
            pack_id="claude",
            updated_at="2026-12-18T05:30:00Z",
        )
        tp = {
            "harness:a-newest": "proj_1",
            "harness:a-repo": "proj_1",
            "harness:a-pack": "proj_1",
            "harness:a-both": "proj_1",
            "harness:pup-1": "proj_1",
        }
        # (a) pack + repo wins
        sessions, _ = _run_list_sessions(
            harness_sessions=[alpha_newest_other, alpha_same_repo, alpha_same_pack, alpha_both, pup],
            thread_projects=tp,
        )
        self.assertEqual({s["id"]: s for s in sessions}["harness:pup-1"]["parent_id"], "harness:a-both")
        # (b) pack wins over repo and newest
        sessions, _ = _run_list_sessions(
            harness_sessions=[alpha_newest_other, alpha_same_repo, alpha_same_pack, pup],
            thread_projects=tp,
        )
        self.assertEqual({s["id"]: s for s in sessions}["harness:pup-1"]["parent_id"], "harness:a-pack")
        # (c) repo wins over newest
        sessions, _ = _run_list_sessions(
            harness_sessions=[alpha_newest_other, alpha_same_repo, pup],
            thread_projects=tp,
        )
        self.assertEqual({s["id"]: s for s in sessions}["harness:pup-1"]["parent_id"], "harness:a-repo")
        # (d) newest same-project Alpha
        sessions, _ = _run_list_sessions(
            harness_sessions=[alpha_newest_other, pup],
            thread_projects=tp,
        )
        self.assertEqual({s["id"]: s for s in sessions}["harness:pup-1"]["parent_id"], "harness:a-newest")

    def test_scoped_fallback_honors_alias_id_project_assignment(self):
        alpha_proj = _make_session(
            "harness:alpha-sara",
            role="alpha",
            cwd="C:/code/wolfepack",
            pack_id="antigravity",
            updated_at="2026-12-18T02:00:00Z",
            session_id="aaaa1111-1111-1111-1111-111111111111",
        )
        alpha_other = _make_session(
            "harness:alpha-kestrel",
            role="alpha",
            cwd="C:/code/wolfepack",
            pack_id="claude",
            updated_at="2026-12-18T06:00:00Z",
        )
        pup = _make_session(
            "harness:pup-alias",
            role="pup",
            cwd="C:/code/wolfepack",
            pack_id="claude",
            updated_at="2026-12-18T05:00:00Z",
            session_id="bbbb2222-2222-2222-2222-222222222222",
        )
        # Deduping claude sessions attaches claude:<uuid> into alias_ids of harness sessions!
        claude_alias_alpha = _make_session(
            "claude:aaaa1111-1111-1111-1111-111111111111",
            source="claude",
            role="alpha",
            session_id="aaaa1111-1111-1111-1111-111111111111",
            updated_at="2026-12-18T02:00:00Z",
        )
        claude_alias_pup = _make_session(
            "claude:bbbb2222-2222-2222-2222-222222222222",
            source="claude",
            role="pup",
            session_id="bbbb2222-2222-2222-2222-222222222222",
            updated_at="2026-12-18T05:00:00Z",
        )
        sessions, _ = _run_list_sessions(
            harness_sessions=[alpha_proj, alpha_other, pup],
            claude_sessions=[claude_alias_alpha, claude_alias_pup],
            thread_projects={
                "claude:aaaa1111-1111-1111-1111-111111111111": "proj_hearthworks",
                "claude:bbbb2222-2222-2222-2222-222222222222": "proj_hearthworks",
            },
        )
        by_id = {s["id"]: s for s in sessions}
        self.assertEqual(by_id["harness:pup-alias"]["parent_id"], "harness:alpha-sara")

    def test_scoped_fallback_same_pack_beats_newer_cross_pack_same_repo_when_no_project(self):
        alpha_claude = _make_session(
            "harness:alpha-claude",
            role="alpha",
            cwd="C:/code/beatstash",
            pack_id="claude",
            updated_at="2026-12-18T02:00:00Z",
        )
        alpha_codex = _make_session(
            "harness:alpha-codex",
            role="alpha",
            cwd="C:/code/beatstash",
            pack_id="codex",
            updated_at="2026-12-18T06:00:00Z",
        )
        pup = _make_session(
            "harness:pup-claude",
            role="pup",
            cwd="C:/code/beatstash",
            pack_id="claude",
            updated_at="2026-12-18T05:00:00Z",
        )
        sessions, _ = _run_list_sessions(harness_sessions=[alpha_claude, alpha_codex, pup])
        by_id = {s["id"]: s for s in sessions}
        self.assertEqual(by_id["harness:pup-claude"]["parent_id"], "harness:alpha-claude")

    def test_scoped_fallback_tier2_and_tier3_prefer_unassigned_over_cross_project_alpha(self):
        # Child is in proj_x, no Alpha is in proj_x. Unassigned Alpha beats cross-project Alpha.
        alpha_other_proj = _make_session(
            "harness:alpha-other-proj",
            role="alpha",
            cwd="C:/code/repo",
            pack_id="claude",
            updated_at="2026-12-18T06:00:00Z",
        )
        alpha_unassigned = _make_session(
            "harness:alpha-unassigned",
            role="alpha",
            cwd="C:/code/repo",
            pack_id="claude",
            updated_at="2026-12-18T02:00:00Z",
        )
        pup = _make_session(
            "harness:pup-x",
            role="pup",
            cwd="C:/code/repo",
            pack_id="claude",
            updated_at="2026-12-18T05:00:00Z",
        )
        sessions, _ = _run_list_sessions(
            harness_sessions=[alpha_other_proj, alpha_unassigned, pup],
            thread_projects={
                "harness:alpha-other-proj": "proj_y",
                "harness:pup-x": "proj_x",
            },
        )
        self.assertEqual({s["id"]: s for s in sessions}["harness:pup-x"]["parent_id"], "harness:alpha-unassigned")

        # Same check for Tier 3 (different pack, same repo_root)
        pup_diff_pack = _make_session(
            "harness:pup-z",
            role="pup",
            cwd="C:/code/repo",
            pack_id="codex",
            updated_at="2026-12-18T05:00:00Z",
        )
        sessions, _ = _run_list_sessions(
            harness_sessions=[alpha_other_proj, alpha_unassigned, pup_diff_pack],
            thread_projects={
                "harness:alpha-other-proj": "proj_y",
                "harness:pup-z": "proj_x",
            },
        )
        self.assertEqual({s["id"]: s for s in sessions}["harness:pup-z"]["parent_id"], "harness:alpha-unassigned")

    def test_scoped_fallback_same_repo_root_when_packs_differ_and_no_project(self):
        alpha_repo_a = _make_session(
            "harness:alpha-a",
            role="alpha",
            cwd="C:/code/repo-a",
            pack_id="antigravity",
            updated_at="2026-12-18T02:00:00Z",
        )
        alpha_repo_b = _make_session(
            "harness:alpha-b",
            role="alpha",
            cwd="C:/code/repo-b",
            pack_id="codex",
            updated_at="2026-12-18T06:00:00Z",
        )
        pup = _make_session(
            "harness:pup-a",
            role="pup",
            cwd="C:/code/repo-a/.claude/worktrees/feat-1",
            pack_id="claude",
            updated_at="2026-12-18T05:00:00Z",
        )
        sessions, _ = _run_list_sessions(harness_sessions=[alpha_repo_a, alpha_repo_b, pup])
        self.assertEqual({s["id"]: s for s in sessions}["harness:pup-a"]["parent_id"], "harness:alpha-a")

    def test_scoped_fallback_latest_alpha_respects_sender_user_and_unassigned_preference(self):
        alpha_other_proj = _make_session(
            "harness:alpha-proj-y",
            role="alpha",
            cwd="C:/code/repo-y",
            pack_id="codex",
            updated_at="2026-12-18T06:00:00Z",
        )
        alpha_unassigned = _make_session(
            "harness:alpha-free",
            role="alpha",
            cwd="C:/code/repo-free",
            pack_id="antigravity",
            updated_at="2026-12-18T03:00:00Z",
        )
        pup_orch = _make_session(
            "harness:pup-orch",
            role="pup",
            cwd="C:/code/unrelated",
            pack_id="claude",
            sender="orchestrator",
            updated_at="2026-12-18T05:00:00Z",
        )
        pup_user = _make_session(
            "harness:pup-user",
            role="pup",
            cwd="C:/code/unrelated",
            pack_id="claude",
            sender="user",
            updated_at="2026-12-18T05:00:00Z",
        )
        sessions, _ = _run_list_sessions(
            harness_sessions=[alpha_other_proj, alpha_unassigned, pup_orch, pup_user],
            thread_projects={
                "harness:alpha-proj-y": "proj_y",
                "harness:pup-orch": "proj_x",
            },
        )
        by_id = {s["id"]: s for s in sessions}
        # Non-user sender with proj_x prefers unassigned Alpha over cross-project newest Alpha
        self.assertEqual(by_id["harness:pup-orch"]["parent_id"], "harness:alpha-free")
        # User sender does NOT attach to unrelated latest_alpha
        self.assertIsNone(by_id["harness:pup-user"]["parent_id"])

        # Without project on pup_orch, non-user sender attaches to newest Alpha overall
        sessions2, _ = _run_list_sessions(
            harness_sessions=[alpha_other_proj, alpha_unassigned, pup_orch],
            thread_projects={"harness:alpha-proj-y": "proj_y"},
        )
        self.assertEqual({s["id"]: s for s in sessions2}["harness:pup-orch"]["parent_id"], "harness:alpha-proj-y")

    def test_explicit_parent_id_pointing_to_missing_session_falls_back_safely(self):
        alpha = _make_session(
            "harness:alpha-live",
            role="alpha",
            cwd="C:/code/wolfepack",
            pack_id="claude",
            updated_at="2026-12-18T04:00:00Z",
        )
        pup = _make_session(
            "harness:pup-orphan",
            role="pup",
            cwd="C:/code/wolfepack",
            pack_id="claude",
            parent_id="harness:alpha-deleted",
            updated_at="2026-12-18T05:00:00Z",
        )
        sessions, _ = _run_list_sessions(harness_sessions=[alpha, pup])
        by_id = {s["id"]: s for s in sessions}
        self.assertEqual(by_id["harness:pup-orphan"]["parent_id"], "harness:alpha-live")

    def test_scoped_fallback_user_sender_unrelated_repo_stays_unnested_with_claude_pack_alpha(self):
        alpha_claude = _make_session(
            "harness:alpha-claude",
            role="alpha",
            cwd="C:/code/beatstash",
            pack_id="claude",
            updated_at="2026-12-18T06:00:00Z",
        )
        user_unrelated = _make_session(
            "harness:pup-user-unrelated",
            role="pup",
            cwd="C:/code/other-repo",
            pack_id="claude",
            sender="user",
            updated_at="2026-12-18T05:00:00Z",
        )
        user_same_repo = _make_session(
            "harness:pup-user-same-repo",
            role="pup",
            cwd="C:/code/beatstash/.claude/worktrees/feat",
            pack_id="claude",
            sender="user",
            updated_at="2026-12-18T04:00:00Z",
        )
        sessions, _ = _run_list_sessions(harness_sessions=[alpha_claude, user_unrelated, user_same_repo])
        by_id = {s["id"]: s for s in sessions}
        self.assertIsNone(by_id["harness:pup-user-unrelated"]["parent_id"])
        self.assertEqual(by_id["harness:pup-user-same-repo"]["parent_id"], "harness:alpha-claude")

    def test_scoped_fallback_alpha_role_stays_unnested(self):
        alpha_older = _make_session(
            "harness:alpha-old",
            role="alpha",
            cwd="C:/code/wolfepack",
            pack_id="claude",
            updated_at="2026-12-18T04:00:00Z",
        )
        alpha_newer = _make_session(
            "harness:alpha-new",
            role="alpha",
            cwd="C:/code/wolfepack",
            pack_id="claude",
            updated_at="2026-12-18T06:00:00Z",
        )
        sessions, _ = _run_list_sessions(
            harness_sessions=[alpha_older, alpha_newer],
            thread_projects={"harness:alpha-old": "proj_1", "harness:alpha-new": "proj_1"},
        )
        by_id = {s["id"]: s for s in sessions}
        self.assertIsNone(by_id["harness:alpha-old"]["parent_id"])
        self.assertIsNone(by_id["harness:alpha-new"]["parent_id"])


if __name__ == "__main__":
    unittest.main()
