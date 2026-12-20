"""Hermetic backend + JS + Playwright Dark/Light E2E tests for:

1. ``wp-xas`` — Cardless agent-authored renderer for inter-agent messages (fix 'You' bug):
   - ``_deliver_bridge_message_to_thread`` and ``POST /api/sessions/<id>/reply`` propagate
     structured ``sender`` and ``sender_meta`` into ``_spawn_agy_run_thread``,
     ``_WARM_POOL.send_message``, and ``_launch_worker``.
   - ``_detect_inter_agent_sender`` and ``_normalize_harness_event`` parse Bridge Dispatch,
     Bridge Reply, Mention Consult, and ``[Beta Completed]`` envelopes into structured
     ``sender_meta``, clean distilled Markdown ``body``, ``raw_envelope``, and ``refs``.
   - Frontend renders inter-agent turns as cardless left-aligned ``.msg-agent`` items
     (transparent bg, no box/shadow/gradient, quiet left rule, avatar + name + inline meta,
     browser local-TZ timestamp, copy button, collapsible Details/Raw panel) while keeping
     right-aligned ``.msg-user`` ("You") bubbles strictly human-only.

2. ``wp-06a.1`` — Beta/Pup threads user-read-only by default with explicit per-thread unlock:
   - Beta, Pup, Reviewer, and ``is_subagent`` threads lock the composer by default with a
     warning banner + ``Unlock Direct Message`` button + quiet ``Re-lock`` toggle.
   - Unlock state is stored per thread ID so switching threads preserves that thread's unlock
     without unlocking other Betas/Pups.
   - Alpha and Den Lead threads are ALWAYS unlocked.
   - Rotated shifts (``rotated_to``) ALWAYS keep rotated-shift banner priority over the
     read-only guard.
"""

import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"

if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import fleet_planner as _fleet_planner  # noqa: E402
import janitor as _janitor  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _server  # noqa: E402
import session_ops as _session_ops  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


BRIDGE_DISPATCH_ENVELOPE = "\n".join([
    "[Cross-Project Bridge Dispatch | Alpha-to-Alpha]",
    "id: brg_2b99994e44",
    "from: AcmeApp (@sara)",
    "pack: primary",
    "kind: feature_request | priority: high",
    "hops: 1/2",
    "subject: Cardless inter-agent message renderer",
    "body: Please render inter-agent messages cleanly without showing You.",
    "Include a subtle left rule and collapsible raw details.",
    "refs: packages/wolfeden/server.py, packages/wolfeden/index.html",
    "reply: POST /api/projects/wolfepack/bridge/brg_2b99994e44/reply",
    "Note: reply asynchronously via the endpoint above; do not loop-dispatch back to the sender.",
])

BRIDGE_REPLY_ENVELOPE = "\n".join([
    "[Cross-Project Bridge Reply | do not loop-dispatch]",
    "id: brg_2b99994e44",
    "to: WolfePack (@torin)",
    "subject: Cardless inter-agent message renderer",
    "status: resolved",
    "reply: Shipped the cardless renderer and verified Dark + Light E2E!",
])

MENTION_CONSULT_ENVELOPE = "\n\n".join([
    "[Mention Consult from (at)neon | origin: Release Readiness]",
    "Can you verify whether the release checklist includes the new chat UX tests?",
    "(Routed directly into your live thread to preserve context. Reply here — a summary of your response will be sent back to harness:origin-1 when this turn finishes.)",
])

BETA_COMPLETED_ENVELOPE = "\n".join([
    "[Beta Completed]",
    "- Beta: Rowan · Hearthworks (harness:beta-rowan-1)",
    "- Status: done",
    "- Duration: 18.2s",
    "- Preview: [done] Done: all 142 tests green",
    "- Summary: Landed wp-xas and wp-06a.1 cleanly with full Dark/Light E2E coverage.",
])

LIGHT_THEME_INIT_SCRIPT = (
    "document.addEventListener('DOMContentLoaded', () => {"
    " document.documentElement.setAttribute('data-theme', 'light');"
    " document.documentElement.classList.add('theme-light');"
    " if (document.body) document.body.classList.add('theme-light', 'light');"
    "});"
)

LIGHT_THEME_EVALUATE = (
    "() => {"
    " document.documentElement.setAttribute('data-theme', 'light');"
    " document.documentElement.classList.add('theme-light');"
    " if (document.body) document.body.classList.add('theme-light', 'light');"
    "}"
)


def _write_harness_session(runs_dir: pathlib.Path, run_id: str, meta: dict, events=None):
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta_path = runs_dir / f"{run_id}.meta.json"
    ev_path = runs_dir / f"{run_id}.events.jsonl"
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    lines = [json.dumps(e, ensure_ascii=False) for e in (events or [])]
    ev_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n")
    return meta_path, ev_path


def _fake_warm_pool():
    wp = mock.MagicMock()
    wp.is_busy.return_value = False
    wp.is_warm.return_value = False
    wp.info.return_value = None
    wp.stop.return_value = None
    wp.send_message.return_value = None
    return wp


class _FakeReplyHandler:
    def __init__(self, caller):
        self.responses = []
        self._caller = caller

    def _require_valid_caller(self):
        return self._caller

    def _json(self, status, obj):
        self.responses.append((status, obj))

    def _trigger_alpha_mentions_detailed(self, *args, **kwargs):
        return {"consulted": [], "council_ids": [], "live_threads": []}

    _post_reply = _server.WolfeDenHandler._post_reply


class TestInterAgentBackendPropagationAndParsing(unittest.TestCase):
    """Backend propagation of sender/sender_meta and envelope parsing (wp-xas)."""

    def test_detect_and_normalize_bridge_dispatch_reply_mention_and_beta_callback(self):
        # 1. Bridge Dispatch (even if legacy harness_user had sender='user')
        name, body, is_inter = _server._detect_inter_agent_sender(BRIDGE_DISPATCH_ENVELOPE)
        self.assertTrue(is_inter)
        self.assertIn("sara", name.lower())
        self.assertIn("Cardless inter-agent message renderer", body)
        self.assertIn("Please render inter-agent messages cleanly", body)
        self.assertNotIn("do not loop-dispatch", body)

        norm_disp = _server._normalize_harness_event({
            "type": "harness_user",
            "sender": "user",
            "text": BRIDGE_DISPATCH_ENVELOPE,
            "timestamp": "2026-12-20T17:00:00Z",
        })[0]
        self.assertEqual(norm_disp["kind"], "user")
        self.assertEqual(norm_disp["sender_type"], "bridge_dispatch")
        self.assertFalse(norm_disp["explicit_human"])
        self.assertEqual(norm_disp["sender_meta"]["kind"], "bridge_dispatch")
        self.assertEqual(norm_disp["sender_meta"]["handle"], "sara")
        self.assertEqual(norm_disp["sender_meta"]["project"], "AcmeApp")
        self.assertEqual(norm_disp["sender_meta"]["bridge_id"], "brg_2b99994e44")
        self.assertEqual(norm_disp["sender_meta"]["priority"], "high")
        self.assertEqual(norm_disp["refs"], ["packages/wolfeden/server.py", "packages/wolfeden/index.html"])
        self.assertIn("[Cross-Project Bridge Dispatch", norm_disp["raw_envelope"])

        # 1b. Multi-line dispatch body containing literal "refs:" and "reply:" lines is NOT truncated
        multiline_disp = "\n".join([
            "[Cross-Project Bridge Dispatch | Alpha-to-Alpha]",
            "id: brg_multiline_1",
            "from: AcmeApp (@sara)",
            "kind: question | priority: urgent",
            "hops: 1/2",
            "subject: Body with literal refs and reply lines",
            "body: First paragraph.",
            "refs: literal line inside body should stay intact",
            "reply: another literal line inside body",
            "Final paragraph of body.",
            "refs: docs/spec.md",
            "reply: POST /api/projects/wolfepack/bridge/brg_multiline_1/reply",
            "Note: reply asynchronously via the endpoint above; do not loop-dispatch back to the sender.",
        ])
        norm_ml = _server._normalize_harness_event({
            "type": "harness_user",
            "sender": "sara",
            "text": multiline_disp,
            "timestamp": "2026-12-20T17:00:30Z",
        })[0]
        self.assertEqual(norm_ml["sender_meta"]["priority"], "urgent")
        self.assertIn("refs: literal line inside body should stay intact", norm_ml["text"])
        self.assertIn("reply: another literal line inside body", norm_ml["text"])
        self.assertIn("Final paragraph of body.", norm_ml["text"])
        self.assertEqual(norm_ml["refs"], ["docs/spec.md"])
        self.assertEqual(
            norm_ml["sender_meta"]["reply_endpoint"],
            "POST /api/projects/wolfepack/bridge/brg_multiline_1/reply",
        )

        # 2. Bridge Reply
        norm_rep = _server._normalize_harness_event({
            "type": "harness_user",
            "sender": "torin",
            "text": BRIDGE_REPLY_ENVELOPE,
            "timestamp": "2026-12-20T17:01:00Z",
        })[0]
        self.assertEqual(norm_rep["sender_type"], "bridge_reply")
        self.assertEqual(norm_rep["sender_meta"]["kind"], "bridge_reply")
        self.assertEqual(norm_rep["sender_meta"]["handle"], "torin")
        self.assertEqual(norm_rep["sender_meta"]["project"], "WolfePack")
        self.assertEqual(norm_rep["sender_meta"]["status"], "resolved")
        self.assertIn("Shipped the cardless renderer", norm_rep["text"])
        self.assertNotIn("do not loop-dispatch", norm_rep["text"])
        self.assertIn("[Cross-Project Bridge Reply", norm_rep["raw_envelope"])

        # 3. Mention Consult
        norm_mc = _server._normalize_harness_event({
            "type": "harness_user",
            "sender": "user",
            "text": MENTION_CONSULT_ENVELOPE,
            "timestamp": "2026-12-20T17:02:00Z",
        })[0]
        self.assertEqual(norm_mc["sender_type"], "mention_consult")
        self.assertEqual(norm_mc["sender_meta"]["kind"], "mention_consult")
        self.assertEqual(norm_mc["sender_meta"]["handle"], "neon")
        self.assertEqual(norm_mc["sender_meta"]["origin"], "Release Readiness")
        self.assertIn("release checklist", norm_mc["text"])
        self.assertNotIn("Routed directly into your live thread", norm_mc["text"])
        self.assertIn("[Mention Consult from", norm_mc["raw_envelope"])

        # 4. Beta Completed callback (preserves Beta Callback contract + attaches sender_meta)
        norm_cb = _server._normalize_harness_event({
            "type": "harness_user",
            "sender": "beta_callback",
            "text": BETA_COMPLETED_ENVELOPE,
            "timestamp": "2026-12-20T17:03:00Z",
        })[0]
        self.assertEqual(norm_cb["sender"], "Beta Callback")
        self.assertEqual(norm_cb["sender_type"], "beta_callback")
        self.assertFalse(norm_cb["explicit_human"])
        self.assertEqual(norm_cb["sender_meta"]["kind"], "beta_callback")
        self.assertEqual(norm_cb["sender_meta"]["name"], "Rowan · Hearthworks")
        self.assertEqual(norm_cb["sender_meta"]["beta_id"], "harness:beta-rowan-1")
        self.assertEqual(norm_cb["sender_meta"]["status"], "done")
        self.assertEqual(norm_cb["sender_meta"]["duration"], "18.2s")
        self.assertIn("Landed wp-xas and wp-06a.1", norm_cb["text"])
        self.assertIn("[Beta Completed]", norm_cb["raw_envelope"])

        # 5. Pure human message stays strictly human 'You'
        norm_human = _server._normalize_harness_event({
            "type": "harness_user",
            "sender": "user",
            "text": "Please ship v1.3.0 once tests are green.",
            "timestamp": "2026-12-20T17:04:00Z",
        })[0]
        self.assertEqual(norm_human["sender"], "You")
        self.assertEqual(norm_human["sender_type"], "user")
        self.assertTrue(norm_human["explicit_human"])
        self.assertNotIn("sender_meta", norm_human)

    def test_deliver_bridge_message_propagates_sender_meta_to_warm_agy_and_cold_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            sid = "11111111-2222-3333-4444-555555555555"
            _write_harness_session(runs_dir, "alpha-1", {
                "run_id": "alpha-1",
                "label": "Torin",
                "role": "alpha",
                "model": "claude-opus",
                "cwd": tmp,
                "status": "done",
                "session_id": sid,
            })

            # Path A: Warm pool
            warm_pool = _fake_warm_pool()
            cfg_path.write_text(json.dumps({"warm_sessions_enabled": True}) + "\n", encoding="utf-8")
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_WARM_POOL", warm_pool), \
                 mock.patch.object(_server, "_pid_alive", return_value=False), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value={"effective_model": "claude-opus", "transport": "claude_cli"}), \
                 mock.patch.object(_session_ops, "check_claude_cli_auth", return_value={"ok": True}):
                ok, err = _server._deliver_bridge_message_to_thread("harness:alpha-1", BRIDGE_DISPATCH_ENVELOPE)
            self.assertTrue(ok, err)
            kw = warm_pool.send_message.call_args.kwargs
            self.assertNotEqual(kw["sender"], "user")
            self.assertEqual(kw["sender_meta"]["kind"], "bridge_dispatch")
            self.assertEqual(kw["sender_meta"]["handle"], "sara")
            self.assertEqual(kw["sender_meta"]["project"], "AcmeApp")

            # Path B: agy_cli
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_WARM_POOL", _fake_warm_pool()), \
                 mock.patch.object(_server, "_pid_alive", return_value=False), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value={"effective_model": "antigravity-pro", "transport": "agy_cli"}), \
                 mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy:
                ok_agy, err_agy = _server._deliver_bridge_message_to_thread(
                    "harness:alpha-1", BRIDGE_REPLY_ENVELOPE, is_bridge_reply=True
                )
            self.assertTrue(ok_agy, err_agy)
            agy_kw = m_agy.call_args.kwargs
            self.assertNotEqual(agy_kw["sender"], "user")
            self.assertEqual(agy_kw["sender_meta"]["kind"], "bridge_reply")
            self.assertEqual(agy_kw["sender_meta"]["handle"], "torin")

            # Path C: Cold _launch_worker fallback
            cfg_path.write_text(json.dumps({"warm_sessions_enabled": False}) + "\n", encoding="utf-8")
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_WARM_POOL", _fake_warm_pool()), \
                 mock.patch.object(_server, "_pid_alive", return_value=False), \
                 mock.patch.object(_server, "_is_session_busy", return_value=False), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value={"effective_model": "deepseek", "transport": "ccr"}), \
                 mock.patch.object(_server, "_launch_worker") as m_cold:
                ok_cold, err_cold = _server._deliver_bridge_message_to_thread("harness:alpha-1", MENTION_CONSULT_ENVELOPE)
            self.assertTrue(ok_cold, err_cold)
            cold_kw = m_cold.call_args.kwargs
            self.assertNotEqual(cold_kw["sender"], "user")
            self.assertEqual(cold_kw["sender_meta"]["kind"], "mention_consult")
            self.assertEqual(cold_kw["sender_meta"]["handle"], "neon")

    def test_post_reply_propagates_agent_sender_meta_and_keeps_human_as_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            cfg_path.write_text(json.dumps({"warm_sessions_enabled": True}) + "\n", encoding="utf-8")
            sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            _write_harness_session(runs_dir, "beta-1", {
                "run_id": "beta-1",
                "label": "Rowan",
                "role": "beta",
                "model": "claude-opus",
                "cwd": tmp,
                "status": "done",
                "session_id": sid,
            })

            warm_pool = _fake_warm_pool()
            agent_caller = {
                "kind": "agent",
                "authenticated": True,
                "tier": "alpha",
                "project_id": "",
                "thread_id": "harness:alpha-torin",
                "alpha_handle": "torin",
                "scope": "project",
            }
            human_caller = {
                "kind": "human",
                "authenticated": True,
                "tier": "human",
                "project_id": "",
                "thread_id": "",
                "alpha_handle": "",
                "scope": "",
            }

            with mock.patch.object(_server, "DEMO_MODE", False), \
                 mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_WARM_POOL", warm_pool), \
                 mock.patch.object(_server, "_list_claude_sessions", return_value=[]), \
                 mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[]), \
                 mock.patch.object(_server, "_pid_alive", return_value=False), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None), \
                 mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                 mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value={"effective_model": "claude-opus", "transport": "claude_cli", "blocked": False, "requires_confirmation": False}), \
                 mock.patch.object(_session_ops, "check_claude_cli_auth", return_value={"ok": True}):
                h_agent = _FakeReplyHandler(agent_caller)
                h_agent._post_reply("harness:beta-1", {
                    "message": "Ship wp-xas and wp-06a.1!",
                    "sender_meta": {"kind": "beta_callback", "status": "done", "name": "Spoofed"},
                })
                self.assertEqual(h_agent.responses[0][0], 202, h_agent.responses)
                agent_kw = warm_pool.send_message.call_args.kwargs
                self.assertEqual(agent_kw["sender"], "torin")
                self.assertEqual(agent_kw["sender_meta"]["handle"], "torin")
                self.assertEqual(agent_kw["sender_meta"]["thread_id"], "harness:alpha-torin")
                self.assertEqual(agent_kw["sender_meta"]["kind"], "agent")
                self.assertNotEqual(agent_kw["sender_meta"].get("name"), "Spoofed")
                self.assertNotIn("status", agent_kw["sender_meta"])
                disk_meta = json.loads((runs_dir / "beta-1.meta.json").read_text(encoding="utf-8"))
                self.assertEqual(disk_meta["last_turn_sender"], "torin")

                warm_pool.send_message.reset_mock()
                h_human = _FakeReplyHandler(human_caller)
                h_human._post_reply("harness:beta-1", {"message": "Human check-in"})
                self.assertEqual(h_human.responses[0][0], 202, h_human.responses)
                human_kw = warm_pool.send_message.call_args.kwargs
                self.assertEqual(human_kw["sender"], "user")
                self.assertIsNone(human_kw["sender_meta"])

    def test_spawn_agy_writes_sender_meta_into_harness_user_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            _write_harness_session(runs_dir, "agy-1", {
                "run_id": "agy-1", "label": "Torin", "role": "alpha", "model": "antigravity-pro",
                "cwd": tmp, "status": "done",
            })

            class _FakeProc:
                def __init__(self):
                    self.pid = 42424
                    lines = [
                        json.dumps({"event": "init", "conversation_id": "99999999-8888-7777-6666-555555555555",
                                    "init": {"model": "gemini-4-neon"}}),
                        json.dumps({"event": "result", "conversation_id": "99999999-8888-7777-6666-555555555555",
                                    "result": {"status": "SUCCESS", "response": "Done", "duration_seconds": 0.1,
                                               "num_turns": 1, "usage": {"input_tokens": 5, "output_tokens": 5}}}),
                    ]
                    self.stdout = io.StringIO("\n".join(lines) + "\n")
                    self.stderr = io.StringIO("")
                    self.stdin = None

                def wait(self, timeout=None):
                    return 0

                def poll(self):
                    return 0

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_providers, "_find_agy_bin", return_value="agy"), \
                 mock.patch.object(_providers, "resolve_agy_model", return_value="gemini-4-neon-high"), \
                 mock.patch.object(_server._permissions, "get_effective_additional_dirs", return_value=()), \
                 mock.patch.object(_server.subprocess, "Popen", return_value=_FakeProc()):
                _server._spawn_agy_run_thread(
                    run_id="agy-1",
                    model="antigravity-pro",
                    cwd=tmp,
                    prompt_text=BRIDGE_DISPATCH_ENVELOPE,
                    sender="sara",
                    sender_meta={"name": "Sara", "handle": "sara", "project": "AcmeApp", "kind": "bridge_dispatch"},
                )
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    meta_now = json.loads((runs_dir / "agy-1.meta.json").read_text(encoding="utf-8"))
                    if meta_now.get("finished_at") and not _server._ACTIVE_PROVIDER_RUNS:
                        break
                    time.sleep(0.02)
                time.sleep(0.05)

            ev_lines = (runs_dir / "agy-1.events.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertGreaterEqual(len(ev_lines), 1)
            raw_ev = json.loads(ev_lines[0])
            self.assertEqual(raw_ev["sender"], "sara")
            self.assertEqual(raw_ev["sender_meta"]["project"], "AcmeApp")
            self.assertEqual(raw_ev["sender_meta"]["kind"], "bridge_dispatch")


class TestFrontendStructureAndJsLogic(unittest.TestCase):
    """Static CSS/HTML parity, node --check, and Node VM logic tests."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def test_inline_script_passes_node_check(self):
        scripts = [
            m.group(1)
            for m in re.finditer(r"<script(?:\s[^>]*)?>(.*?)</script>", self.html, re.S)
            if m.group(1).strip()
        ]
        self.assertGreaterEqual(len(scripts), 1)
        with tempfile.TemporaryDirectory() as tmp:
            js_path = pathlib.Path(tmp) / "inline.js"
            js_path.write_text("\n".join(scripts), encoding="utf-8")
            proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_css_cardless_inter_agent_and_readonly_banner_dark_and_light(self):
        self.assertNotIn(".msg-user.from-orch", self.html)
        self.assertRegex(self.html, r"\.msg-user\s*\{[^}]*max-width:\s*78%")
        self.assertRegex(self.html, r"\.msg-agent\s*\{[^}]*background:\s*transparent")
        self.assertRegex(self.html, r"\.msg-agent\s*\{[^}]*box-shadow:\s*none")
        self.assertIn(':root[data-theme="light"] .msg-agent', self.html)
        self.assertIn(':root[data-theme="light"] .readonly-guard-banner', self.html)
        self.assertIn('id="composerReadOnlyBanner"', self.html)
        self.assertIn('id="composerUnlockDirectBtn"', self.html)
        self.assertIn('id="composerRelockDirectBtn"', self.html)
        # Global TZ rule: fmtLocalMessageTime uses Intl.DateTimeFormat with timeZoneName: "short"
        m_fmt = re.search(r"function fmtLocalMessageTime\([^)]*\)\s*\{[\s\S]*?\n  \}", self.html)
        self.assertIsNotNone(m_fmt)
        self.assertIn("Intl.DateTimeFormat", m_fmt.group(0))
        self.assertIn('timeZoneName: "short"', m_fmt.group(0))
        self.assertNotIn("America/Los_Angeles", m_fmt.group(0))

    def test_js_readonly_guard_helpers_behavior_in_node(self):
        m_block = re.search(
            r'const DIRECT_MSG_UNLOCK_KEY = "wolfeden\.directMsgUnlocked";[\s\S]*?function syncComposerRotatedBanner',
            self.html,
        )
        self.assertIsNotNone(m_block)
        snippet = m_block.group(0).rsplit("function syncComposerRotatedBanner", 1)[0]

        harness = r"""
const assert = require("assert");
const _store = {};
global.localStorage = {
  getItem: (k) => (k in _store ? _store[k] : null),
  setItem: (k, v) => { _store[k] = String(v); },
  removeItem: (k) => { delete _store[k]; },
};
global.sessionStorage = {
  getItem: (k) => (k in _store ? _store[k] : null),
  setItem: (k, v) => { _store[k] = String(v); },
  removeItem: (k) => { delete _store[k]; },
};
const el = {};
const state = { view: "threads", activeCouncilId: null };
""" + snippet + r"""
// Alpha and Den Lead are NEVER guarded
assert.strictEqual(isDirectMsgGuardThread({ id: "h:a", role: "alpha", can_reply: true }), false);
assert.strictEqual(isDirectMsgGuardThread({ id: "h:d", role: "den_lead", can_reply: true }), false);
assert.strictEqual(isDirectMsgGuardLocked({ id: "h:a", role: "alpha", can_reply: true }), false);
assert.strictEqual(isDirectMsgGuardLocked({ id: "h:d", role: "den_lead", can_reply: true }), false);

// Beta, Pup, Reviewer, and is_subagent ARE guarded and locked by default
const betaA = { id: "h:b1", role: "beta", can_reply: true };
const betaB = { id: "h:b2", role: "beta", can_reply: true };
const pup1 = { id: "h:p1", role: "pup", is_subagent: true, can_reply: true };
const rev1 = { id: "h:r1", role: "reviewer", can_reply: true };
const sub1 = { id: "h:s1", role: "", is_subagent: true, can_reply: true };
assert.strictEqual(isDirectMsgGuardLocked(betaA), true);
assert.strictEqual(isDirectMsgGuardLocked(betaB), true);
assert.strictEqual(isDirectMsgGuardLocked(pup1), true);
assert.strictEqual(isDirectMsgGuardLocked(rev1), true);
assert.strictEqual(isDirectMsgGuardLocked(sub1), true);
assert.strictEqual(directMsgRoleLabel(betaA), "Beta");
assert.strictEqual(directMsgRoleLabel(pup1), "Pup");
assert.strictEqual(directMsgRoleLabel(rev1), "Reviewer");

// Unlocking Beta A does NOT unlock Beta B or Pup 1
setThreadDirectMsgUnlocked(betaA.id, true);
assert.strictEqual(isDirectMsgGuardLocked(betaA), false);
assert.strictEqual(isDirectMsgGuardLocked(betaB), true);
assert.strictEqual(isDirectMsgGuardLocked(pup1), true);

// Re-locking Beta A locks it back
setThreadDirectMsgUnlocked(betaA.id, false);
assert.strictEqual(isDirectMsgGuardLocked(betaA), true);

// Rotated shift is NOT claimed by read-only guard (rotated banner owns it)
assert.strictEqual(isDirectMsgGuardLocked({ id: "h:rot", role: "beta", can_reply: false, rotated_to: "h:b1" }), false);
assert.strictEqual(isDirectMsgGuardLocked({ id: "h:rot2", role: "beta", can_reply: true, rotated_to: "h:b1" }), false);

console.log("OK");
"""
        with tempfile.TemporaryDirectory() as tmp:
            js_path = pathlib.Path(tmp) / "test_guard.js"
            js_path.write_text(harness, encoding="utf-8")
            proc = subprocess.run(["node", str(js_path)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertIn("OK", proc.stdout)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestInterAgentAndReadOnlyPlaywrightE2E(unittest.TestCase):
    """Real Chromium Dark + Light E2E tests for wp-xas and wp-06a.1."""

    _MEMORY_CACHE_NAMES = (
        "_HARNESS_ENTRY_CACHE",
        "_harness_usage_cache",
        "_harness_usage_inc_cache",
        "_harness_context_cache",
        "_harness_actual_model_cache",
        "_harness_snippet_cache",
        "_harness_last_result_cache",
        "_scan_cache",
        "_HARNESS_DISK_INDEX_MEM",
        "_HARNESS_DISK_INDEX_DIRTY",
    )
    _STRUCTURED_CACHE_NAMES = ("_PROVIDERS_CACHE", "_SPEND_GUARD_CACHE", "_BASALT_ONLINE_CACHE")
    _SERVICE_ATTR_NAMES = ("_FLEET_PLANNER_SERVICE", "_JANITOR_SERVICE", "_CRON_SCHEDULER")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wolfeden-chat-ux-e2e-")
        self.addCleanup(self._tmp.cleanup)
        base = pathlib.Path(self._tmp.name)

        self.runs_dir = base / "runs"
        self.runs_dir.mkdir(parents=True)
        self.claude_dir = base / "claude"
        self.claude_dir.mkdir(parents=True)
        self.claude_projects_dir = self.claude_dir / "projects"
        self.claude_projects_dir.mkdir(parents=True)
        self.wp_dir = base / "wolfepack"
        self.wp_dir.mkdir(parents=True)
        self.repo_dir = base / "repo"
        self.repo_dir.mkdir(parents=True)

        self.cfg_path = self.claude_dir / "wolfeden.json"
        self.cfg_path.write_text(
            json.dumps({
                "warm_sessions_enabled": False,
                "active_project_id": "proj_demo",
                "auto_archive_pups": False,
            }, indent=2),
            encoding="utf-8",
        )
        self.alphas_path = self.claude_dir / "wolfeden-alphas.json"
        self.alphas_path.write_text(
            json.dumps([
                {"handle": "torin", "name": "Torin", "model": "claude-opus", "color": "#e89c52", "emoji": "🐺"},
                {"handle": "sara", "name": "Sara", "model": "claude-opus", "color": "#6bc48c", "emoji": "🦊"},
                {"handle": "neon", "name": "Neon", "model": "antigravity-pro", "color": "#5bc0eb", "emoji": "⚡"},
            ], indent=2),
            encoding="utf-8",
        )
        self.councils_path = self.claude_dir / "wolfeden-councils.json"
        self.councils_path.write_text("[]", encoding="utf-8")
        self.profiles_path = self.claude_dir / "wolfeden-profiles.json"
        self.profiles_path.write_text(
            json.dumps({"profiles": [], "failover_policy": {}, "model_overrides": {}}, indent=2),
            encoding="utf-8",
        )
        self.projects_path = self.claude_dir / "wolfeden-projects.json"
        self.projects_path.write_text(
            json.dumps({
                "projects": [{
                    "id": "proj_demo",
                    "name": "WolfePack",
                    "slug": "wolfepack",
                    "root": str(self.repo_dir),
                    "color": "#e89c52",
                    "lead_alpha_handle": "torin",
                    "lead_thread_id": "harness:alpha-lead",
                }],
                "active_project_id": "proj_demo",
                "thread_projects": {
                    "harness:alpha-lead": "proj_demo",
                    "harness:beta-a": "proj_demo",
                    "harness:beta-b": "proj_demo",
                    "harness:pup-1": "proj_demo",
                    "harness:rev-1": "proj_demo",
                    "harness:beta-rot": "proj_demo",
                },
                "den_lead": {
                    "alpha_handle": "torin",
                    "thread_id": "harness:den-lead",
                },
            }, indent=2),
            encoding="utf-8",
        )

        # Seed threads covering Alpha, Den Lead, Beta A, Beta B, Pup, Reviewer, and Rotated Beta
        _write_harness_session(
            self.runs_dir,
            "alpha-lead",
            {
                "run_id": "alpha-lead",
                "label": "Torin (Alpha)",
                "agent_title": "Torin (Alpha)",
                "role": "alpha",
                "model": "claude-opus",
                "cwd": str(self.repo_dir),
                "status": "done",
                "session_id": "10000000-0000-4000-8000-000000000001",
                "started_at": "2026-12-20T17:00:00Z",
                "updated_at": "2026-12-20T17:10:00Z",
                "finished_at": "2026-12-20T17:10:00Z",
            },
            events=[
                {
                    "type": "harness_user",
                    "timestamp": "2026-12-20T17:00:00Z",
                    "sender": "user",
                    "text": "Good morning Torin — what is left for v1.3.0?",
                },
                {
                    "type": "harness_user",
                    "timestamp": "2026-12-20T17:01:00Z",
                    "sender": "sara",
                    "sender_meta": {
                        "name": "Sara",
                        "handle": "sara",
                        "emoji": "🦊",
                        "project": "AcmeApp",
                        "kind": "bridge_dispatch",
                    },
                    "text": BRIDGE_DISPATCH_ENVELOPE,
                },
                {
                    "type": "harness_user",
                    "timestamp": "2026-12-20T17:02:00Z",
                    "sender": "torin",
                    "text": BRIDGE_REPLY_ENVELOPE,
                },
                {
                    "type": "harness_user",
                    "timestamp": "2026-12-20T17:03:00Z",
                    "sender": "neon",
                    "text": MENTION_CONSULT_ENVELOPE,
                },
                {
                    "type": "harness_user",
                    "timestamp": "2026-12-20T17:04:00Z",
                    "sender": "beta_callback",
                    "text": BETA_COMPLETED_ENVELOPE,
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-12-20T17:05:00Z",
                    "message": {
                        "model": "claude-opus",
                        "content": [{"type": "text", "text": "All blockers tracked and ready to ship."}],
                    },
                },
            ],
        )

        now_iso = _server._iso(_server._utcnow())
        for idx, (rid, title, role, extra) in enumerate((
            ("den-lead", "Vela (Den Lead)", "den_lead", {"status": "done"}),
            ("beta-a", "Rowan (Beta A)", "beta", {"parent_id": "harness:alpha-lead", "status": "done"}),
            ("beta-b", "Bram (Beta B)", "beta", {"parent_id": "harness:alpha-lead", "status": "done"}),
            ("pup-1", "Builder Pup 1", "pup", {"parent_id": "harness:beta-a", "is_subagent": True, "status": "idle"}),
            ("rev-1", "GLM Reviewer 1", "reviewer", {"parent_id": "harness:beta-a", "is_subagent": True, "status": "idle"}),
            ("beta-rot", "Rotated Beta Shift", "beta", {"parent_id": "harness:alpha-lead", "rotated_to": "harness:beta-a", "status": "done"}),
        ), start=2):
            meta = {
                "run_id": rid,
                "label": title,
                "agent_title": title,
                "role": role,
                "model": "claude-opus",
                "cwd": str(self.repo_dir),
                "status": extra.get("status", "done"),
                "session_id": f"20000000-0000-4000-8000-{idx:012d}",
                "started_at": now_iso,
                "updated_at": now_iso,
                "finished_at": now_iso if extra.get("status", "done") == "done" else None,
                **extra,
            }
            _write_harness_session(
                self.runs_dir,
                rid,
                meta,
                events=[
                    {
                        "type": "assistant",
                        "timestamp": "2026-12-20T17:05:00Z",
                        "message": {"model": "claude-opus", "content": [{"type": "text", "text": f"Ready in {title}."}]},
                    }
                ],
            )

        self.projects_dir = self.wp_dir / "projects"
        self.projects_dir.mkdir(parents=True)
        self._patches = [
            mock.patch.object(_server, "DEMO_MODE", False),
            mock.patch.object(_server, "RUNS_DIR", self.runs_dir),
            mock.patch.object(_server, "EXTRA_RUNS_DIRS", []),
            mock.patch.object(_server, "PROJECTS_DIR", self.projects_dir),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path),
            mock.patch.object(_server, "WOLFEDEN_TASKS_PATH", self.claude_dir / "wolfeden-tasks.json"),
            mock.patch.object(_server, "CLAUDE_CREDENTIALS_PATH", self.claude_dir / ".credentials.json"),
            mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.wp_dir / "runtime-tokens.json"),
            mock.patch.object(_server, "_list_claude_sessions", return_value=[]),
            mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[]),
            mock.patch.object(_server, "_pid_alive", return_value=False),
            mock.patch.object(_server, "_attach_git_pr", return_value=None),
            mock.patch.object(_server, "_fetch_repo_prs_sync", return_value={}),
            mock.patch.object(_server, "_fetch_claude_code_quota", return_value={"live_available": False, "source": "test_stub"}),
            mock.patch.object(_server, "_fetch_antigravity_quota", return_value={"provider": "antigravity", "live_available": False, "source": "test_stub"}),
            mock.patch.object(_server, "_fetch_codex_quota", return_value={"provider": "codex", "live_available": False, "source": "test_stub"}),
            mock.patch.object(_server, "_is_basalt_online_for_fleet", return_value=False),
            mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path),
            mock.patch.object(_council, "COUNCILS_PATH", self.councils_path),
            mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path),
            mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path),
            mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir),
            mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.wp_dir / "bridge-log.jsonl"),
            mock.patch.object(_fleet_planner, "DEFAULT_FLEET_POLICY_PATH", self.wp_dir / "fleet-policy.json"),
            mock.patch.object(_fleet_planner, "DEFAULT_FLEET_AUDIT_PATH", self.wp_dir / "fleet-audit.jsonl"),
            mock.patch.object(_janitor, "DEFAULT_JANITOR_CONFIG_PATH", self.wp_dir / "janitor.json"),
            mock.patch.object(_janitor, "DEFAULT_JANITOR_AUDIT_PATH", self.wp_dir / "janitor-audit.jsonl"),
            mock.patch.object(_scheduler, "DEFAULT_SCHEDULES_PATH", self.wp_dir / "schedules.json"),
            mock.patch.object(_scheduler, "default_schedules_path", lambda: self.wp_dir / "schedules.json"),
            mock.patch.object(_beads_store.BeadsClient, "list_beads", lambda self_cli, *a, **k: {"ok": True, "beads": []}),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

        self._clear_caches()
        self.addCleanup(self._clear_caches)

        self._server = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._stop_server)

    def _clear_caches(self):
        reset_server_caches()
        for attr in self._MEMORY_CACHE_NAMES:
            obj = getattr(_server, attr, None)
            if hasattr(obj, "clear"):
                obj.clear()
        for attr in self._STRUCTURED_CACHE_NAMES:
            obj = getattr(_server, attr, None)
            if isinstance(obj, dict) and "ts" in obj:
                obj["ts"] = 0.0
        for attr in self._SERVICE_ATTR_NAMES:
            if hasattr(_server, attr):
                setattr(_server, attr, None)

    def _stop_server(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def _run_theme_pass(self, browser, theme: str):
        ctx = browser.new_context(viewport={"width": 1366, "height": 900})
        if theme == "light":
            ctx.add_init_script(LIGHT_THEME_INIT_SCRIPT)
        page = ctx.new_page()
        page_errors = []
        console_errors = []
        http_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("response", lambda resp: http_errors.append((resp.status, resp.url)) if resp.status >= 400 else None)

        try:
            page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
            if theme == "light":
                page.evaluate(LIGHT_THEME_EVALUATE)
            page.wait_for_selector("#sessionList .session-item", timeout=15000)

            # Helper to select a thread via its live sidebar/app selectSession hook
            def _open_thread(tid: str):
                page.evaluate(
                    "(tid) => { const item = document.querySelector(`.session-item[data-id='${tid}']`); if (item) item.click(); }",
                    tid,
                )
                page.wait_for_function(
                    "(tid) => document.querySelector('#replyInput') && (window._activeCheckTid = tid, true)",
                    arg=tid,
                    timeout=5000,
                )

            # 1. Open Alpha thread -> verify cardless inter-agent rendering vs human 'You' bubble
            page.locator('.session-item[data-id="harness:alpha-lead"]').first.click()
            page.wait_for_selector("#threadInner .msg-agent", timeout=10000)

            msg_audit = page.evaluate("""() => {
                const humans = Array.from(document.querySelectorAll('#threadInner .msg-user')).map(el => {
                    const cs = getComputedStyle(el);
                    return {
                        name: (el.querySelector('.msg-sender-name') || {}).textContent || '',
                        text: el.textContent || '',
                        alignSelf: cs.alignSelf,
                        isFromOrch: el.classList.contains('from-orch'),
                    };
                });
                const agents = Array.from(document.querySelectorAll('#threadInner .msg-agent')).map(el => {
                    const cs = getComputedStyle(el);
                    return {
                        kind: el.getAttribute('data-sender-kind'),
                        name: (el.querySelector('.msg-sender-name') || {}).textContent || '',
                        avatar: (el.querySelector('.msg-agent-avatar') || {}).textContent || '',
                        meta: (el.querySelector('.msg-agent-meta') || {}).textContent || '',
                        ts: (el.querySelector('.ts') || {}).textContent || '',
                        body: (el.querySelector('.md') || {}).textContent || '',
                        bg: cs.backgroundColor,
                        shadow: cs.boxShadow,
                        radius: cs.borderRadius,
                        hasCopy: Boolean(el.querySelector('.msg-copy-btn')),
                        hasDetailsBtn: Boolean(el.querySelector('.msg-envelope-toggle')),
                    };
                });
                return { humans, agents };
            }""")

            # Strictly 1 human 'You' bubble, right-aligned, never from-orch
            self.assertEqual(len(msg_audit["humans"]), 1, f"[{theme}] {msg_audit}")
            self.assertEqual(msg_audit["humans"][0]["name"], "You")
            self.assertEqual(msg_audit["humans"][0]["alignSelf"], "flex-end")
            self.assertFalse(msg_audit["humans"][0]["isFromOrch"])

            # All 4 inter-agent messages rendered as cardless .msg-agent
            self.assertEqual(len(msg_audit["agents"]), 4, f"[{theme}] {msg_audit}")
            by_kind = {a["kind"]: a for a in msg_audit["agents"]}
            self.assertEqual(set(by_kind.keys()), {"bridge_dispatch", "bridge_reply", "mention_consult", "beta_callback"})
            for k, a in by_kind.items():
                self.assertEqual(a["bg"], "rgba(0, 0, 0, 0)", f"[{theme}] {k} must be transparent/cardless")
                self.assertEqual(a["shadow"], "none", f"[{theme}] {k} must have no box shadow")
                self.assertTrue(a["hasCopy"], f"[{theme}] {k} missing copy button")
                self.assertTrue(a["hasDetailsBtn"], f"[{theme}] {k} missing details toggle")
                self.assertTrue(bool(a["ts"].strip()), f"[{theme}] {k} missing local-TZ timestamp")
                self.assertNotEqual(a["name"], "You", f"[{theme}] {k} must not say You")

            self.assertEqual(by_kind["bridge_dispatch"]["name"], "Sara")
            self.assertEqual(by_kind["bridge_dispatch"]["avatar"], "🦊")
            self.assertIn("@sara", by_kind["bridge_dispatch"]["meta"])
            self.assertIn("AcmeApp", by_kind["bridge_dispatch"]["meta"])
            self.assertIn("Bridge", by_kind["bridge_dispatch"]["meta"])
            self.assertNotIn("do not loop-dispatch", by_kind["bridge_dispatch"]["body"])

            self.assertEqual(by_kind["beta_callback"]["name"], "Rowan · Hearthworks")
            self.assertIn("Callback", by_kind["beta_callback"]["meta"])
            self.assertIn("done", by_kind["beta_callback"]["meta"])

            # Click Details toggle on first inter-agent message -> reveals raw envelope & refs
            first_toggle = page.locator("#threadInner .msg-agent .msg-envelope-toggle").first
            first_details = page.locator("#threadInner .msg-agent .msg-agent-details").first
            self.assertFalse(first_details.is_visible())
            first_toggle.click()
            self.assertTrue(first_details.is_visible())
            self.assertIn("packages/wolfeden/server.py", first_details.text_content())
            first_toggle.click()
            self.assertFalse(first_details.is_visible())

            # Alpha thread composer is ALWAYS unlocked (banner hidden)
            self.assertFalse(page.locator("#replyInput").is_disabled())
            self.assertFalse(page.locator("#composerReadOnlyBanner").is_visible())

            # 2. Den Lead thread is ALWAYS unlocked
            page.locator('.session-item[data-id="harness:den-lead"]').first.click()
            page.wait_for_function(
                "() => document.querySelector('#threadInner').textContent.includes('Ready in Vela (Den Lead)')",
                timeout=10000,
            )
            self.assertFalse(page.locator("#replyInput").is_disabled())
            self.assertFalse(page.locator("#composerReadOnlyBanner").is_visible())

            # 3. Beta A is read-only by default with warning banner
            page.locator('.session-item[data-id="harness:beta-a"]').first.click()
            page.wait_for_function(
                "() => document.querySelector('#threadInner').textContent.includes('Ready in Rowan (Beta A)')",
                timeout=10000,
            )
            self.assertTrue(page.locator("#replyInput").is_disabled())
            self.assertTrue(page.locator("#replySend").is_disabled())
            self.assertTrue(page.locator("#composerReadOnlyBanner").is_visible())
            self.assertEqual(page.locator("#composerReadOnlyBanner").get_attribute("data-guard-state"), "locked")
            self.assertIn("Alpha / Den Lead", page.locator("#composerReadOnlyText").text_content())
            self.assertEqual(page.locator("#composerReadOnlyRole").text_content(), "Beta")

            # Unlock Beta A explicitly
            page.locator("#composerUnlockDirectBtn").click()
            self.assertFalse(page.locator("#replyInput").is_disabled())
            self.assertFalse(page.locator("#replySend").is_disabled())
            self.assertEqual(page.locator("#composerReadOnlyBanner").get_attribute("data-guard-state"), "unlocked")
            self.assertTrue(page.locator("#composerRelockDirectBtn").is_visible())

            # Switch to Beta B -> STILL locked!
            page.locator('.session-item[data-id="harness:beta-b"]').first.click()
            page.wait_for_function(
                "() => document.querySelector('#threadInner').textContent.includes('Ready in Bram (Beta B)')",
                timeout=10000,
            )
            self.assertTrue(page.locator("#replyInput").is_disabled())
            self.assertEqual(page.locator("#composerReadOnlyBanner").get_attribute("data-guard-state"), "locked")

            # Expand nested children under Beta A so Pup & Reviewer are visible in the sidebar tree
            dbg = page.evaluate("""() => {
                const allBtns = Array.from(document.querySelectorAll('.session-item')).map(b => b.dataset.id);
                const btn = document.querySelector('.session-item[data-id="harness:beta-a"]');
                const wrap = btn && btn.closest('.session-row-wrap');
                const tog = wrap && wrap.querySelector('.tree-toggle');
                if (tog && (tog.title || '').toLowerCase().includes('expand')) tog.click();
                const afterBtns = Array.from(document.querySelectorAll('.session-item')).map(b => b.dataset.id);
                return { allBtns, hasTog: Boolean(tog), togTitle: tog ? tog.title : null, afterBtns };
            }""")
            self.assertIn("harness:pup-1", dbg["afterBtns"], f"[{theme}] sidebar debug: {dbg}")
            page.wait_for_selector('.session-item[data-id="harness:pup-1"]', timeout=10000)

            # Switch to Pup -> STILL locked with Pup role label!
            page.locator('.session-item[data-id="harness:pup-1"]').first.click()
            page.wait_for_function(
                "() => document.querySelector('#threadInner').textContent.includes('Ready in Builder Pup 1')",
                timeout=10000,
            )
            self.assertTrue(page.locator("#replyInput").is_disabled())
            self.assertEqual(page.locator("#composerReadOnlyRole").text_content(), "Pup")

            # Switch to Reviewer -> STILL locked with Reviewer role label!
            page.locator('.session-item[data-id="harness:rev-1"]').first.click()
            page.wait_for_function(
                "() => document.querySelector('#threadInner').textContent.includes('Ready in GLM Reviewer 1')",
                timeout=10000,
            )
            self.assertTrue(page.locator("#replyInput").is_disabled())
            self.assertEqual(page.locator("#composerReadOnlyRole").text_content(), "Reviewer")

            # Switch back to Beta A -> explicit unlock preserved!
            page.locator('.session-item[data-id="harness:beta-a"]').first.click()
            page.wait_for_function(
                "() => document.querySelector('#threadInner').textContent.includes('Ready in Rowan (Beta A)')",
                timeout=10000,
            )
            self.assertFalse(page.locator("#replyInput").is_disabled())
            self.assertEqual(page.locator("#composerReadOnlyBanner").get_attribute("data-guard-state"), "unlocked")

            # Re-lock Beta A -> immediately disabled again!
            page.locator("#composerRelockDirectBtn").click()
            self.assertTrue(page.locator("#replyInput").is_disabled())
            self.assertEqual(page.locator("#composerReadOnlyBanner").get_attribute("data-guard-state"), "locked")

            # 4. Rotated Beta keeps rotated-shift banner priority (read-only guard hidden)
            page.locator("#archiveFilterBtn").click()
            page.wait_for_selector('.session-item[data-id="harness:beta-rot"]', timeout=10000)
            page.locator('.session-item[data-id="harness:beta-rot"]').first.click()
            page.wait_for_function("() => document.querySelector('#composerRotatedBanner').classList.contains('show')", timeout=10000)
            self.assertTrue(page.locator("#composerRotatedBanner").is_visible())
            self.assertFalse(page.locator("#composerReadOnlyBanner").is_visible())
            self.assertTrue(page.locator("#replyInput").is_disabled())

            self.assertEqual(page_errors, [], f"[{theme}] page errors: {page_errors}")
            self.assertEqual(console_errors, [], f"[{theme}] console errors: {console_errors}")
            self.assertEqual(http_errors, [], f"[{theme}] HTTP errors: {http_errors}")
        finally:
            ctx.close()

    def test_dark_and_light_playwright_e2e(self):
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                self._run_theme_pass(browser, "dark")
                self._run_theme_pass(browser, "light")
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
