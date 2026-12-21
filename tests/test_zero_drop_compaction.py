#!/usr/bin/env python3
"""Comprehensive hermetic test suite for Zero-Drop Compaction Recovery (wp-ynv.1).

Covers:
1. Human vs automated noise turn separation in ``_build_compaction_brief``.
2. HTML/SVG/``<style>`` boilerplate stripping before clipping assistant responses.
3. Recursive ``Prior Compaction Summary`` flattening across successive compactions.
4. ``_CONTEXT_RULES_MAX_CHARS == 1600`` and standing-rules preservation across rotation.
5. Durable ``task-ledger.jsonl`` CRUD, ``/api/commitments`` HTTP API (including project-scoped
   403 ``cross_project_denied``), card auto-capture/reconciliation, and Bridge memo
   capture/reconciliation over HTTP.
6. Un-clippable Zero-Drop Anchor in compaction and rotation handoff briefs even under
   aggressive ``max_chars`` limits.
7. ``_run_scheduled_action(reply_thread)`` multi-hop live shift leaf resolution and
   dead-target refusal (``shift_rotated_dead``).
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402
import task_ledger as _task_ledger  # noqa: E402
import thread_rotation as _tr  # noqa: E402

_ISO_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _write_harness_session(runs_dir: pathlib.Path, run_id: str, meta: dict, events=None):
    runs_dir = pathlib.Path(runs_dir)
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta_path = runs_dir / f"{run_id}.meta.json"
    events_path = runs_dir / f"{run_id}.events.jsonl"
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    lines = [json.dumps(ev, ensure_ascii=False) for ev in (events or [])]
    events_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n")
    return meta_path, events_path


def _user_event(text: str, *, sender: str = "user", ts: str = "2026-12-20T10:00:00Z") -> dict:
    return {
        "type": "harness_user",
        "sender": sender,
        "text": text,
        "timestamp": ts,
    }


def _assistant_event(
    text: str,
    *,
    msg_id: str = "msg_1",
    model: str = "claude-opus",
    ts: str = "2026-12-20T10:01:00Z",
) -> dict:
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {
            "id": msg_id,
            "model": model,
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 500, "output_tokens": 200},
        },
    }


def _compaction_event(summary: str, *, count: int = 1, ts: str = "2026-12-20T10:05:00Z") -> dict:
    return {
        "type": "harness_compaction",
        "timestamp": ts,
        "trigger": "manual",
        "prev_context_pct": 85.0,
        "compaction_count": count,
        "summary": summary,
    }


def _fake_warm_pool(busy_ids=None):
    busy_set = set(busy_ids or ())
    wp = mock.MagicMock()
    wp.is_busy.side_effect = lambda sid: sid in busy_set
    wp.is_warm.return_value = False
    wp.info.return_value = None
    wp.stop.return_value = None
    wp.send_turn.return_value = {"ok": True}
    wp.send_message.return_value = None
    return wp


class _HermeticLedgerMixin:
    """Sets up an isolated temp directory for runs, projects, bridge, tokens, and task ledger."""

    def _setup_env(self, *, start_http: bool = False):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.pdir = self.root / "projects"
        self.pdir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.root / "wolfeden-projects.json"
        self.log_path = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.ledger_path = self.root / "task-ledger.jsonl"
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.memory_dir = self.root / "memory"
        self.memory_dir.mkdir(parents=True, exist_ok=True)

        self.repo_a = self.root / "repo_acme"
        self.repo_b = self.root / "repo_nova"
        self.repo_a.mkdir(parents=True, exist_ok=True)
        self.repo_b.mkdir(parents=True, exist_ok=True)

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(
            self.alphas_path,
            {
                "alphas": [
                    {"handle": "sara", "name": "Sara", "gender": "she/her", "model": "claude-opus"},
                    {"handle": "wolfe", "name": "Wolfe", "gender": "he/him", "model": "claude-opus"},
                ]
            },
        )
        _write_json(self.profiles_path, {"profiles": []})

        self.addCleanup(self._teardown_env)
        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        self._stack.enter_context(mock.patch.object(_task_ledger, "DEFAULT_LEDGER_PATH", self.ledger_path))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "_git_branch_for", return_value=(None, "")))
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", return_value=[]))
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
                    "WOLFEPACK_BRIDGE_LOG_PATH": str(self.log_path),
                    "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                    "WOLFEPACK_TASK_LEDGER_PATH": str(self.ledger_path),
                    "WOLFEPACK_MEMORY_DIR": str(self.memory_dir),
                },
            )
        )

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _bridge.reset_cooldown_cache()

        self._httpd = None
        self.base_url = ""
        if start_http:
            self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
            port = self._httpd.server_address[1]
            self.base_url = f"http://127.0.0.1:{port}"
            self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
            self._thread.start()

    def _teardown_env(self):
        if getattr(self, "_torn_down", False):
            return
        self._torn_down = True
        if getattr(self, "_httpd", None) is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _bridge.reset_cooldown_cache()
        if hasattr(self, "_stack"):
            self._stack.close()
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def _http(self, method: str, path: str, body=None, *, headers=None):
        url = self.base_url + path
        req_headers = dict(headers or {})
        if headers is None and method in ("POST", "PATCH", "PUT", "DELETE"):
            req_headers.setdefault(_server.HUMAN_SESSION_HEADER, _server.get_human_session_token())
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw) if raw else {}

    def _auth_header(self, thread_id: str, *, project_id: str, tier: str, alpha_handle: str = "") -> dict:
        tok = _server._issue_thread_token(
            thread_id, project_id=project_id, tier=tier, alpha_handle=alpha_handle
        )
        return {"Authorization": f"Bearer {tok}"}


class TestNoiseSeparationAndMarkupStripping(_HermeticLedgerMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env(start_http=False)

    def tearDown(self):
        self._teardown_env()

    def test_last_eight_genuine_human_turns_survive_noise_flood(self):
        run_id = "noise-test-01"
        noise_templates = [
            ("[Pulse Auto-Resume] resumed after window", "user"),
            ("[Cross-Project Bridge Dispatch] ping from Nova", "user"),
            ("[Beta Completed] pup finished task", "user"),
            ("[Ready Queue Auto-Wake] checking ready queue", "user"),
            ("[Session Idle] target thread idle", "user"),
            ("[Blocked Escalation] pup needs answer", "user"),
            ("Callback payload without prefix", "beta_callback"),
        ]
        events = []
        # Interleave 10 real human turns with 22 automated noise bursts.
        noise_idx = 0
        for h in range(1, 11):
            if h == 10:
                events.append(_user_event(f"[Pulse: 5m wind-down] human #{h} confirm release"))
            else:
                events.append(_user_event(f"human #{h} actionable instruction"))
            burst = 3 if h <= 2 else 2
            for _ in range(burst):
                txt, sender = noise_templates[noise_idx % len(noise_templates)]
                events.append(_user_event(f"{txt} (seq {noise_idx})", sender=sender))
                noise_idx += 1
        self.assertEqual(noise_idx, 22)
        events.append(_assistant_event("All instructions logged."))

        _write_harness_session(
            self.runs_dir,
            run_id,
            {"run_id": run_id, "label": "Noise Test", "role": "alpha", "cwd": str(self.repo_a), "status": "done"},
            events,
        )

        brief = _server._build_compaction_brief("harness", run_id)
        self.assertIn("## Recent User Requests", brief)
        user_section = brief.split("## Recent User Requests", 1)[1].split("\n## ", 1)[0]

        # Human #1 and #2 dropped (only last 8 kept); #3..#10 all present including Pulse banner turn.
        self.assertNotIn("human #1 ", user_section)
        self.assertNotIn("human #2 ", user_section)
        for h in range(3, 11):
            self.assertIn(f"human #{h}", user_section)
        self.assertIn("[Pulse: 5m wind-down] human #10", user_section)

        # None of the 22 automated noise bursts should appear in Recent User Requests.
        for marker in (
            "[Pulse Auto-Resume]",
            "[Cross-Project Bridge Dispatch]",
            "[Beta Completed]",
            "[Ready Queue Auto-Wake]",
            "[Session Idle]",
            "[Blocked Escalation]",
            "Callback payload without prefix",
        ):
            self.assertNotIn(marker, user_section)

    def test_html_svg_style_stripped_before_clipping_latest_response(self):
        run_id = "markup-test-01"
        huge_css = ".card { color: var(--text); padding: 12px; margin: 4px; }\n" * 45
        huge_html = (
            f"```html\n<style>\n{huge_css}</style>\n"
            "<div class='summary'><h3>Metrics Table</h3><p>Lots of markup noise.</p></div>\n"
            "```\n\n"
            "```svg\n<svg viewBox='0 0 100 100'><rect width='100' height='100'/></svg>\n```\n\n"
            "FINAL CONCLUSION: Ship Phase 1 now."
        )
        self.assertGreater(len(huge_html), 2200)
        _write_harness_session(
            self.runs_dir,
            run_id,
            {"run_id": run_id, "label": "Markup Test", "role": "alpha", "cwd": str(self.repo_a), "status": "done"},
            [
                _user_event("Summarize Phase 1 status"),
                _assistant_event(huge_html, msg_id="m_html"),
            ],
        )

        brief = _server._build_compaction_brief("harness", run_id)
        self.assertIn("### Latest Response", brief)
        latest = brief.split("### Latest Response", 1)[1].split("\n## ", 1)[0]
        self.assertIn("FINAL CONCLUSION: Ship Phase 1 now.", latest)
        self.assertNotIn("<style>", latest)
        self.assertNotIn(".card {", latest)
        self.assertNotIn("```html", latest)
        self.assertNotIn("```svg", latest)

    def test_pure_html_only_response_preserves_plain_text_fallback(self):
        run_id = "markup-pure-01"
        pure_html = (
            "```html\n"
            "<style>.box { display: flex; }</style>\n"
            "<div class='box'><strong>Release ready</strong><span>All 14 checks passed.</span></div>\n"
            "```"
        )
        _write_harness_session(
            self.runs_dir,
            run_id,
            {"run_id": run_id, "label": "Pure HTML", "role": "alpha", "cwd": str(self.repo_a), "status": "done"},
            [_user_event("Status?"), _assistant_event(pure_html, msg_id="m_pure")],
        )

        brief = _server._build_compaction_brief("harness", run_id)
        latest = brief.split("### Latest Response", 1)[1].split("\n## ", 1)[0]
        self.assertIn("Release ready", latest)
        self.assertIn("All 14 checks passed.", latest)
        self.assertNotIn("<div", latest)
        self.assertNotIn("<style>", latest)
        self.assertNotIn("```html", latest)

    def test_recursive_prior_compaction_summary_flattens_to_single_heading(self):
        run_id = "flatten-test-01"
        stale_anchor = (
            "\n\n## Live Task & Queue State (Zero-Drop Anchor)\n"
            "- [open|P0] wp-old999: STALE FROZEN BEAD\n\n"
            "## Active Un-Beaded Commitments & Pending Cards\n"
            "- [commitment] cmt_stale: STALE COMMITMENT"
        )

        # Compaction 1
        _write_harness_session(
            self.runs_dir,
            run_id,
            {"run_id": run_id, "label": "Flatten", "role": "alpha", "cwd": str(self.repo_a), "status": "done"},
            [
                _user_event("Goal 1: migrate ledger"),
                _assistant_event("Step 1 completed.", msg_id="m1"),
            ],
        )
        s1 = _server._build_compaction_brief("harness", run_id)

        # Compaction 2 (uses distinct run_id to avoid append-only event cache assumptions)
        run_id_2 = "flatten-test-02"
        events2 = [
            _compaction_event(s1 + stale_anchor, count=1),
            _user_event("Goal 2: wire HTTP routes"),
            _assistant_event("Step 2 completed.", msg_id="m2"),
        ]
        _write_harness_session(
            self.runs_dir,
            run_id_2,
            {"run_id": run_id_2, "label": "Flatten", "role": "alpha", "cwd": str(self.repo_a), "status": "done"},
            events2,
        )
        s2 = _server._build_compaction_brief("harness", run_id_2)

        # Compaction 3 (feeds s2 back in again with another nested heading)
        run_id_3 = "flatten-test-03"
        events3 = [
            _compaction_event(s2 + stale_anchor, count=2),
            _user_event("Goal 3: run verification"),
            _assistant_event("Step 3 completed.", msg_id="m3"),
        ]
        _write_harness_session(
            self.runs_dir,
            run_id_3,
            {"run_id": run_id_3, "label": "Flatten", "role": "alpha", "cwd": str(self.repo_a), "status": "done"},
            events3,
        )
        s3 = _server._build_compaction_brief("harness", run_id_3)

        self.assertEqual(s3.count("## Prior Compaction Summary"), 1)
        prior_block = s3.split("## Prior Compaction Summary", 1)[1].split("\n## ", 1)[0]
        self.assertLessEqual(len(prior_block.strip()), 600)
        self.assertNotIn("# Compacted Context", prior_block)
        self.assertNotIn("- Thread:", prior_block)
        self.assertNotIn("wp-old999", prior_block)
        self.assertNotIn("cmt_stale", prior_block)
        self.assertNotIn("STALE FROZEN BEAD", prior_block)


class TestRulesBudgetAndAnchorPreservation(_HermeticLedgerMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env(start_http=False)

    def tearDown(self):
        self._teardown_env()

    def test_context_rules_max_chars_is_1600_and_1200_char_rules_survive_rotation(self):
        self.assertEqual(_tr._CONTEXT_RULES_MAX_CHARS, 1600)
        rules_lines = []
        for idx in range(1, 13):
            rules_lines.append(
                f"- [2026-12-20] Standing rule #{idx:02d}: keep compaction zero-drop and preserve context cleanly."
            )
        rules_body = "\n".join(rules_lines)
        sentinel = "- [2026-12-20] Standing rule #99: FINAL-RULE-SENTINEL-INTACT."
        full_rules = rules_body + "\n" + sentinel
        self.assertGreater(len(full_rules), 1100)
        self.assertLess(len(full_rules), 1350)

        (self.memory_dir / "RULES.md").write_text(full_rules + "\n", encoding="utf-8", newline="\n")

        old_id = "rot-rules-01"
        _write_harness_session(
            self.runs_dir,
            old_id,
            {
                "run_id": old_id,
                "label": "Sara",
                "role": "alpha",
                "cwd": str(self.repo_a),
                "status": "done",
                "compaction_count": 2,
            },
            [_user_event("Keep all standing rules"), _assistant_event("Understood.")],
        )

        warm_pool = _fake_warm_pool()
        with mock.patch.object(_server, "_WARM_POOL", warm_pool), \
             mock.patch.object(_server, "_new_run_id", return_value="rot-rules-02"), \
             mock.patch.object(_projects, "load_projects_state", return_value={"projects": [], "thread_projects": {}}):
            res = _tr.rotate_harness_thread(old_id, srv=_server, sessions=[], trigger_recall=False)

        self.assertTrue(res["rotated"])
        new_meta_path = self.runs_dir / "rot-rules-02.meta.json"
        new_meta = json.loads(new_meta_path.read_text(encoding="utf-8"))
        pending = new_meta.get("pending_compaction_summary") or ""
        self.assertIn("FINAL-RULE-SENTINEL-INTACT", pending)
        self.assertIn("Standing rule #01:", pending)

    def test_unclippable_zero_drop_anchor_survives_aggressive_max_chars(self):
        # Create project and register thread mapping
        proj, _state = _projects.create_project({"name": "AcmeApp", "cwd": str(self.repo_a)})
        pid = proj["id"]
        run_id = "anchor-run-01"
        tid = f"harness:{run_id}"
        _projects.assign_thread_project(tid, pid)

        # Create .beads directory so collect_live_anchor_for_session reads mocked beads.
        (self.repo_a / ".beads").mkdir(parents=True, exist_ok=True)
        seeded_beads = [
            {"id": "wp-ynv.1", "title": "Zero-Drop Compaction Recovery", "status": "in_progress", "priority": 0},
            {"id": "wp-ynv.2", "title": "Follow-up UI Drawer", "status": "open", "priority": 2},
        ]

        # Seed unread Bridge inbox memo
        _bridge.create_bridge_message(
            proj,
            {"subject": "URGENT-BRIDGE-SUBJECT-99", "body": "Please review release notes."},
            mode="inbox",
            from_project_id="proj_other",
            from_project_name="Nova",
            from_alpha_handle="wolfe",
            from_thread_id="harness:nova-1",
            to_thread_id=tid,
        )

        # Seed open task_ledger commitment / pending card
        _task_ledger.record_commitment(
            title="PENDING-CARD-TITLE-77",
            kind="action_card",
            summary="Approve deploy window",
            project_id=pid,
            thread_id=tid,
            card_key="card-77",
            path=self.ledger_path,
        )

        long_history = "HISTORICAL PROSE FILLER. " * 120
        _write_harness_session(
            self.runs_dir,
            run_id,
            {
                "run_id": run_id,
                "label": "Sara",
                "role": "alpha",
                "cwd": str(self.repo_a),
                "project_id": pid,
                "status": "done",
                "compaction_count": 2,
            },
            [
                _user_event(long_history),
                _assistant_event(long_history, msg_id="m_long"),
            ],
        )

        with mock.patch.object(_server, "_list_beads_for_fleet", return_value=seeded_beads):
            brief = _server._build_compaction_brief("harness", run_id, max_chars=250)

        self.assertIn(_task_ledger.ZERO_DROP_ANCHOR_HEADING, brief)
        self.assertIn(_task_ledger.UNBEADED_COMMITMENTS_HEADING, brief)
        self.assertIn("wp-ynv.1", brief)
        self.assertIn("wp-ynv.2", brief)
        self.assertIn("URGENT-BRIDGE-SUBJECT-99", brief)
        self.assertIn("PENDING-CARD-TITLE-77", brief)

        # Also verify build_rotation_handoff_brief preserves the anchor under aggressive max_chars=250
        rot_brief = _tr.build_rotation_handoff_brief(brief, tid, 1, max_chars=250)
        self.assertIn(_task_ledger.ZERO_DROP_ANCHOR_HEADING, rot_brief)
        self.assertIn(_task_ledger.UNBEADED_COMMITMENTS_HEADING, rot_brief)
        self.assertIn("wp-ynv.1", rot_brief)
        self.assertIn("URGENT-BRIDGE-SUBJECT-99", rot_brief)
        self.assertIn("PENDING-CARD-TITLE-77", rot_brief)

        # Full rotate_harness_thread persists the Zero-Drop Anchor in new shift's pending_compaction_summary
        with mock.patch.object(_server, "_list_beads_for_fleet", return_value=seeded_beads), \
             mock.patch.object(_server, "_WARM_POOL", _fake_warm_pool()), \
             mock.patch.object(_server, "_new_run_id", return_value="anchor-run-02"):
            rot_res = _tr.rotate_harness_thread(run_id, srv=_server, sessions=[], trigger_recall=False)

        self.assertTrue(rot_res["rotated"])
        new_meta = json.loads((self.runs_dir / "anchor-run-02.meta.json").read_text(encoding="utf-8"))
        pending = new_meta.get("pending_compaction_summary") or ""
        self.assertIn(_task_ledger.ZERO_DROP_ANCHOR_HEADING, pending)
        self.assertIn(_task_ledger.UNBEADED_COMMITMENTS_HEADING, pending)
        self.assertIn("wp-ynv.1", pending)
        self.assertIn("URGENT-BRIDGE-SUBJECT-99", pending)
        self.assertIn("PENDING-CARD-TITLE-77", pending)


class TestTaskLedgerHttpAndReconciliation(_HermeticLedgerMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env(start_http=True)
        self.proj_a, _ = _projects.create_project({"name": "AcmeApp", "cwd": str(self.repo_a)})
        self.proj_b, _ = _projects.create_project({"name": "NovaApp", "cwd": str(self.repo_b)})
        self.pid_a = self.proj_a["id"]
        self.pid_b = self.proj_b["id"]

    def tearDown(self):
        self._teardown_env()

    def test_ledger_crud_dedup_malformed_jsonl_and_utc_z(self):
        # Write a malformed JSONL line to verify parser tolerance.
        self.ledger_path.write_text("{not valid json\n\n", encoding="utf-8", newline="\n")

        c1 = _task_ledger.record_commitment(
            title="Track manual DNS cutover",
            kind="commitment",
            summary="Coordinate before release",
            project_id=self.pid_a,
            thread_id="harness:t1",
            source_id="src-dns-1",
            path=self.ledger_path,
        )
        self.assertEqual(c1["status"], "open")
        self.assertRegex(c1["created_at"], _ISO_UTC_Z_RE)
        self.assertRegex(c1["updated_at"], _ISO_UTC_Z_RE)

        # Idempotent dedup on matching source_id + kind
        c1_dup = _task_ledger.record_commitment(
            title="Track manual DNS cutover (dup)",
            kind="commitment",
            project_id=self.pid_a,
            thread_id="harness:t1",
            source_id="src-dns-1",
            path=self.ledger_path,
        )
        self.assertEqual(c1_dup["id"], c1["id"])
        self.assertEqual(len(_task_ledger.list_commitments(status="all", path=self.ledger_path)), 1)

        # Resolve and link bead_id
        c1_res = _task_ledger.update_commitment(
            c1["id"], status="resolved", bead_id="wp-ynv.1", resolution="Filed Bead", path=self.ledger_path
        )
        self.assertEqual(c1_res["status"], "resolved")
        self.assertEqual(c1_res["bead_id"], "wp-ynv.1")
        self.assertRegex(c1_res["resolved_at"], _ISO_UTC_Z_RE)
        self.assertEqual(_task_ledger.list_commitments(project_id=self.pid_a, status="open", path=self.ledger_path), [])
        self.assertEqual(len(_task_ledger.list_commitments(project_id=self.pid_a, status="resolved", path=self.ledger_path)), 1)

    def test_commitments_http_crud_and_cross_project_denial(self):
        # POST /api/commitments -> 201
        st, body = self._http(
            "POST",
            "/api/commitments",
            {
                "title": "Follow up staging smoke",
                "kind": "commitment",
                "summary": "Check health checks after deploy",
                "project_id": self.pid_a,
                "thread_id": "harness:alpha-a",
            },
        )
        self.assertEqual(st, 201, body)
        self.assertTrue(body["ok"])
        cid = body["commitment"]["id"]

        # GET open -> 200
        st, body = self._http("GET", f"/api/commitments?project_id={self.pid_a}&status=open")
        self.assertEqual(st, 200)
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["commitments"][0]["id"], cid)

        # Cross-project agent caller gets 403 cross_project_denied on GET, POST, PATCH
        hdr_b = self._auth_header("harness:alpha-b", project_id=self.pid_b, tier="alpha", alpha_handle="wolfe")
        st_g, b_g = self._http("GET", f"/api/commitments?project_id={self.pid_a}", headers=hdr_b)
        self.assertEqual(st_g, 403)
        self.assertEqual(b_g.get("code"), "cross_project_denied")

        st_p, b_p = self._http(
            "POST",
            "/api/commitments",
            {"title": "Spoofed cross-project", "project_id": self.pid_a},
            headers=hdr_b,
        )
        self.assertEqual(st_p, 403)
        self.assertEqual(b_p.get("code"), "cross_project_denied")

        st_m, b_m = self._http(
            "PATCH",
            f"/api/commitments/{cid}",
            {"status": "resolved"},
            headers=hdr_b,
        )
        self.assertEqual(st_m, 403)
        self.assertEqual(b_m.get("code"), "cross_project_denied")

        # PATCH resolve + bead_id -> 200
        st, body = self._http(
            "PATCH",
            f"/api/commitments/{cid}",
            {"status": "resolved", "bead_id": "wp-ynv.1", "resolution": "Tracked in wp-ynv.1"},
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body["commitment"]["status"], "resolved")
        self.assertEqual(body["commitment"]["bead_id"], "wp-ynv.1")

        # GET resolved and all -> 200
        st_r, body_r = self._http("GET", f"/api/commitments?project_id={self.pid_a}&status=resolved")
        self.assertEqual(st_r, 200)
        self.assertEqual(body_r["count"], 1)

        st_o, body_o = self._http("GET", f"/api/commitments?project_id={self.pid_a}&status=open")
        self.assertEqual(st_o, 200)
        self.assertEqual(body_o["count"], 0)

        st_all, body_all = self._http("GET", f"/api/commitments?project_id={self.pid_a}&status=all")
        self.assertEqual(st_all, 200)
        self.assertEqual(body_all["count"], 1)

    def test_emitted_cards_auto_capture_and_reconcile(self):
        tid = "harness:card-thread-1"
        text = (
            "Here are the decisions:\n\n"
            "```action-card\n"
            + json.dumps({
                "id": "ac_1",
                "title": "Enable Zero-Drop Anchor",
                "summary": "Turn on anchor preservation by default",
                "options": [
                    {"label": "Ship it", "reply_text": "Approve anchor rollout"},
                    {"label": "Wait", "reply_text": "Defer anchor rollout"},
                ],
            })
            + "\n```\n\n"
            "```decision-card\n"
            + json.dumps({
                "id": "dc_1",
                "title": "Retention Window",
                "summary": "Keep resolved records for 30 days?",
                "options": [{"label": "30 days", "reply_text": "Keep 30 days"}],
            })
            + "\n```\n\n"
            "```dispatch-card\n"
            + json.dumps({
                "id": "dp_1",
                "title": "Sync Nova Docs",
                "payload": {"subject": "Sync Nova Docs", "body": "Update guide links"},
            })
            + "\n```\n"
        )
        captured = _server._capture_cards_from_assistant_text(text, thread_id=tid, project_id=self.pid_a)
        self.assertEqual(len(captured), 3)
        kinds = {c["kind"] for c in captured}
        self.assertEqual(kinds, {"action_card", "decision_card", "dispatch_card"})
        self.assertTrue(all(c["status"] == "open" for c in captured))

        # Re-capturing is idempotent (still 3 open records).
        _server._capture_cards_from_assistant_text(text, thread_id=tid, project_id=self.pid_a)
        self.assertEqual(len(_task_ledger.list_commitments(project_id=self.pid_a, status="open")), 3)

        # Bare conversational replies like "No" or an option label like "Wait"
        # must NOT accidentally resolve a pending card without card_key / Decision form.
        self.assertEqual(
            _task_ledger.reconcile_card_decision("No", project_id=self.pid_a, thread_id=tid),
            [],
        )
        self.assertEqual(
            _task_ledger.reconcile_card_decision("Wait", project_id=self.pid_a, thread_id=tid),
            [],
        )
        self.assertEqual(len(_task_ledger.list_commitments(project_id=self.pid_a, status="open")), 3)

        # Reconcile action-card via matching explicit option reply_text.
        res1 = _task_ledger.reconcile_card_decision(
            "Approve anchor rollout", project_id=self.pid_a, thread_id=tid
        )
        self.assertEqual(len(res1), 1)
        self.assertEqual(res1[0]["card_key"], "ac_1")
        self.assertEqual(res1[0]["status"], "resolved")

        # Reconcile decision-card via "Decision (<title>): ...".
        res2 = _task_ledger.reconcile_card_decision(
            "Decision (Retention Window): 30 days", project_id=self.pid_a, thread_id=tid
        )
        self.assertEqual(len(res2), 1)
        self.assertEqual(res2[0]["card_key"], "dc_1")
        self.assertEqual(res2[0]["status"], "resolved")

        # Dispatch card still open until dispatched/reconciled.
        remaining = _task_ledger.list_commitments(project_id=self.pid_a, status="open")
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["card_key"], "dp_1")

    def test_review_regressions_flatten_tail_and_noise_senders(self):
        # M1: content after anchor bullets (plain prose or ### heading) must survive flattening.
        raw_with_tail = (
            "# Compacted Context\n"
            "- Thread: Sara\n\n"
            "## Recent User Requests\n"
            "- Ship phase 1\n\n"
            "## Live Task & Queue State (Zero-Drop Anchor)\n"
            "- [open|P0] wp-ynv.1: Stale snapshot\n\n"
            "## Active Un-Beaded Commitments & Pending Cards\n"
            "- [action_card] cmt_old: Stale card\n\n"
            "### Trailing Detail\n"
            "IMPORTANT TAIL\n"
        )
        flattened = _task_ledger.flatten_prior_compaction_summary(raw_with_tail, max_chars=800)
        self.assertNotIn("Stale snapshot", flattened)
        self.assertNotIn("Stale card", flattened)
        self.assertIn("### Trailing Detail", flattened)
        self.assertIn("IMPORTANT TAIL", flattened)

        # S1: real automated senders ready_queue_watcher and mention_consult are filtered,
        # while explicit_human=True turns quoting a noise prefix are never dropped.
        self.assertTrue(_task_ledger.is_automated_noise_turn({"text": "Wake up", "sender_type": "ready_queue_watcher"}))
        self.assertTrue(_task_ledger.is_automated_noise_turn({"text": "Consult", "sender_type": "mention_consult"}))
        self.assertFalse(
            _task_ledger.is_automated_noise_turn(
                {"text": "[Pulse Auto-Resume] why did this fire?", "explicit_human": True}
            )
        )

    def test_bridge_inbox_capture_and_reply_reconciliation_over_http(self):
        hdr_a = self._auth_header("harness:alpha-a", project_id=self.pid_a, tier="alpha", alpha_handle="sara")
        hdr_b = self._auth_header("harness:alpha-b", project_id=self.pid_b, tier="alpha", alpha_handle="wolfe")

        # Also seed a dispatch-card on AcmeApp that should auto-reconcile when Nova memo with matching subject is queued.
        _task_ledger.record_commitment(
            title="Sync API contract",
            kind="dispatch_card",
            summary="Send memo to NovaApp",
            project_id=self.pid_a,
            thread_id="harness:alpha-a",
            card_key="dp_sync_contract",
        )

        # 1. Un-beaded Bridge memo -> auto-captures into task-ledger.jsonl as open bridge_memo
        st1, body1 = self._http(
            "POST",
            f"/api/projects/{self.proj_b['slug']}/bridge/inbox",
            {"subject": "Sync API contract", "body": "Please align endpoint schema."},
            headers=hdr_a,
        )
        self.assertEqual(st1, 201, body1)
        brg_unbeaded = body1["bridge"]["id"]

        # Verify sender's dispatch-card was reconciled.
        acme_cmts = _task_ledger.list_commitments(project_id=self.pid_a, status="all")
        dp_rec = next(c for c in acme_cmts if c["card_key"] == "dp_sync_contract")
        self.assertEqual(dp_rec["status"], "resolved")
        self.assertIn(brg_unbeaded, dp_rec["resolution"])

        # Verify target's un-beaded bridge_memo is open.
        nova_open = _task_ledger.list_commitments(project_id=self.pid_b, status="open")
        self.assertEqual(len(nova_open), 1)
        self.assertEqual(nova_open[0]["kind"], "bridge_memo")
        self.assertEqual(nova_open[0]["bridge_id"], brg_unbeaded)

        # 2. Already-beaded Bridge memo (refs: ["wp-ynv.1"]) -> does NOT create an un-beaded commitment
        st2, body2 = self._http(
            "POST",
            f"/api/projects/{self.proj_b['slug']}/bridge/inbox",
            {"subject": "Tracked follow-up", "body": "See existing bead.", "refs": ["wp-ynv.1"]},
            headers=hdr_a,
        )
        self.assertEqual(st2, 201, body2)
        nova_open_after = _task_ledger.list_commitments(project_id=self.pid_b, status="open")
        self.assertEqual(len(nova_open_after), 1)

        # 3. Replying to the un-beaded Bridge memo with a Bead reference reconciles it to resolved
        with mock.patch.object(_server, "_deliver_bridge_message_to_thread", return_value=(True, "")):
            st3, body3 = self._http(
                "POST",
                f"/api/projects/{self.proj_b['slug']}/bridge/{brg_unbeaded}/reply",
                {"status": "replied", "reply": "Filed wp-ynv.2 to track schema alignment."},
                headers=hdr_b,
            )
        self.assertEqual(st3, 200, body3)

        nova_open_final = _task_ledger.list_commitments(project_id=self.pid_b, status="open")
        self.assertEqual(len(nova_open_final), 0)
        nova_resolved = _task_ledger.list_commitments(project_id=self.pid_b, status="resolved")
        self.assertEqual(len(nova_resolved), 1)
        self.assertEqual(nova_resolved[0]["bridge_id"], brg_unbeaded)
        self.assertEqual(nova_resolved[0]["bead_id"], "wp-ynv.2")


class TestScheduledReplyShiftLeafResolution(_HermeticLedgerMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env(start_http=False)

    def tearDown(self):
        self._teardown_env()

    def test_three_hop_rotated_chain_resolves_to_live_leaf(self):
        _write_harness_session(
            self.runs_dir,
            "shift1",
            {
                "run_id": "shift1",
                "label": "Sara",
                "role": "alpha",
                "cwd": str(self.repo_a),
                "status": "done",
                "model": "claude-opus",
                "rotated_to": "harness:shift2",
            },
        )
        _write_harness_session(
            self.runs_dir,
            "shift2",
            {
                "run_id": "shift2",
                "label": "Sara",
                "role": "alpha",
                "cwd": str(self.repo_a),
                "status": "done",
                "model": "claude-opus",
                "rotated_to": "harness:shift3",
            },
        )
        _write_harness_session(
            self.runs_dir,
            "shift3",
            {
                "run_id": "shift3",
                "label": "Sara",
                "role": "alpha",
                "cwd": str(self.repo_a),
                "status": "done",
                "model": "claude-opus",
            },
        )

        warm_pool = _fake_warm_pool()
        with mock.patch.object(_server, "_WARM_POOL", warm_pool):
            res = _server._run_scheduled_action(
                {
                    "action_type": "reply_thread",
                    "target_session_id": "harness:shift1",
                    "prompt": "Cron check",
                },
                "",
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["session_id"], "harness:shift3")
        self.assertEqual(res["resolved_from"], "harness:shift1")
        warm_pool.send_turn.assert_called_once()
        called_sid = warm_pool.send_turn.call_args.args[0]
        self.assertEqual(called_sid, "harness:shift3")
        self.assertEqual(warm_pool.send_turn.call_args.kwargs.get("run_id"), "shift3")

    def test_dead_rotated_chain_returns_shift_rotated_dead_without_writing(self):
        old_ts = "2026-12-01T00:00:00Z"
        mp1, _ = _write_harness_session(
            self.runs_dir,
            "dead1",
            {
                "run_id": "dead1",
                "label": "Sara",
                "role": "alpha",
                "cwd": str(self.repo_a),
                "status": "done",
                "updated_at": old_ts,
                "rotated_to": "harness:missing_leaf",
            },
        )

        warm_pool = _fake_warm_pool()
        with mock.patch.object(_server, "_WARM_POOL", warm_pool):
            res = _server._run_scheduled_action(
                {
                    "action_type": "reply_thread",
                    "target_session_id": "harness:dead1",
                    "prompt": "Should not send",
                },
                "",
            )

        self.assertFalse(res["ok"])
        self.assertEqual(res.get("code"), "shift_rotated_dead")
        self.assertEqual(res.get("original_session_id"), "harness:dead1")
        warm_pool.send_turn.assert_not_called()

        # Verify archived shift meta was never mutated.
        meta_after = json.loads(mp1.read_text(encoding="utf-8"))
        self.assertEqual(meta_after["updated_at"], old_ts)


if __name__ == "__main__":
    unittest.main()
