#!/usr/bin/env python3
"""Hermetic static, backend, Node.js, and Playwright Dark/Light tests for Action Card response bubbles (wp-e3l.15).

Covers:
1. Static hygiene & CSS parity: UTF-8 no-BOM and LF-only checks on index.html and
   server.py, ``node --check`` across every inline ``<script>`` block, Dark
   ``:root`` and Light (``:root[data-theme="light"]``, ``body.theme-light``,
   ``body.light``) ``--decision-*`` / ``--decision-auto-*`` tokens, and bubble
   CSS selectors.
2. Backend decision_meta & spoof-guard: ``_sanitize_decision_meta``,
   ``_normalize_harness_event``, ``_run_auto_decide_sweep_once`` (both new
   ``decision_meta`` and legacy ``deliver_fn`` signatures), and client
   spoof-guard on ``POST /api/sessions/<id>/reply``.
3. Node.js unit execution over verbatim ``wp-muq`` helpers extracted from
   ``index.html``: prefix stripping, balanced-paren parsing, multi-select,
   follow-up notes vs inline ``Note:``, custom ``reply_text`` via
   ``decision_meta``, plain-text & structured auto-decide, non-decision
   guards, and XSS escaping audit.
4. Playwright headless Chromium tests in BOTH Dark and Light themes against an
   ephemeral ``127.0.0.1:0`` static server with mocked ``/api/*`` and
   ``EventSource``: rendering, computed style separation, copy-button verbatim
   text, outgoing ``decision_meta`` + ``message`` on interactive card click,
   and WCAG AA (>= 4.5:1) contrast checks across gradient stops.
"""
from __future__ import annotations

import datetime
import functools
import http.server
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
SERVER_PY = WOLFEDEN_DIR / "server.py"

if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import providers as _providers  # noqa: E402
import server as _server  # noqa: E402
import session_ops as _session_ops  # noqa: E402
import task_ledger as _task_ledger  # noqa: E402
from tests.test_zero_drop_compaction import (  # noqa: E402
    _HermeticLedgerMixin,
    _write_harness_session,
)

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment guard
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False

_MARKER_REPORT_WIRING = "// --- Browser wiring for Inline HTML Report Cards (wp-z20) ---"

_DECISION_CSS_VARS = (
    "--decision-bg-top",
    "--decision-bg-bot",
    "--decision-border",
    "--decision-rail",
    "--decision-shadow",
    "--decision-badge-bg",
    "--decision-badge-border",
    "--decision-badge-fg",
    "--decision-title-fg",
    "--decision-chip-bg",
    "--decision-chip-border",
    "--decision-chip-fg",
    "--decision-chip-detail-fg",
    "--decision-note-bg",
    "--decision-note-border",
    "--decision-note-label-fg",
    "--decision-note-fg",
    "--decision-auto-bg-top",
    "--decision-auto-bg-bot",
    "--decision-auto-border",
    "--decision-auto-rail",
    "--decision-auto-badge-bg",
    "--decision-auto-badge-border",
    "--decision-auto-badge-fg",
    "--decision-auto-chip-bg",
    "--decision-auto-chip-border",
    "--decision-auto-chip-fg",
)

_DECISION_CSS_SELECTORS = (
    ".msg-user.msg-decision",
    ".msg-user.msg-decision.is-auto-decision",
    ".msg-decision-badge",
    ".msg-decision-title",
    ".msg-decision-chip",
    ".msg-decision-note",
    ".msg-decision-auto-meta",
)


def _extract_inline_scripts(html: str) -> list[str]:
    scripts: list[str] = []
    for match in re.finditer(r"<script([^>]*)>(.*?)</script>", html, re.S | re.I):
        attrs = match.group(1) or ""
        if re.search(r"\bsrc\s*=", attrs, re.I):
            continue
        body = match.group(2) or ""
        if body.strip():
            scripts.append(body)
    return scripts


def _card_block(kind: str, payload: dict) -> str:
    return f"```{kind}\n{json.dumps(payload, indent=2)}\n```"


def _backdate_commitment(ledger_path: pathlib.Path, commitment_id: str, created_at: str) -> None:
    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    out = []
    for line in lines:
        if not line.strip():
            continue
        ev = json.loads(line)
        if ev.get("op") == "create" and ev.get("id") == commitment_id:
            ev["created_at"] = created_at
            ev["updated_at"] = created_at
        out.append(json.dumps(ev))
    ledger_path.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")


def _past_iso(seconds_ago: int) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _fake_warm_pool() -> mock.MagicMock:
    wp = mock.MagicMock()
    wp.is_busy.return_value = False
    wp.is_warm.return_value = False
    wp.info.return_value = None
    wp.stop.return_value = None
    wp.send_message.return_value = None
    return wp


class _FakeReplyHandler:
    def __init__(self, caller: dict) -> None:
        self.responses: list[tuple[int, dict]] = []
        self._caller = caller

    def _require_valid_caller(self) -> dict:
        return self._caller

    def _json(self, status: int, obj: dict) -> None:
        self.responses.append((status, obj))

    def _trigger_alpha_mentions_detailed(self, *args: object, **kwargs: object) -> dict:
        return {"consulted": [], "council_ids": [], "live_threads": []}

    _post_reply = _server.WolfeDenHandler._post_reply


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


def _start_static_server() -> tuple[http.server.ThreadingHTTPServer, int]:
    handler = functools.partial(_QuietHandler, directory=str(WOLFEDEN_DIR))
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, port


class TestActionCardResponseStyleStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.index_bytes = INDEX_HTML.read_bytes()
        cls.server_bytes = SERVER_PY.read_bytes()
        cls.index_html = cls.index_bytes.decode("utf-8")

    def test_file_hygiene_utf8_no_bom_and_lf_only(self) -> None:
        for label, raw in (
            ("packages/wolfeden/index.html", self.index_bytes),
            ("packages/wolfeden/server.py", self.server_bytes),
        ):
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{label} must not start with UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{label} must use LF line endings only")
            self.assertNotIn(b"\r", raw, f"{label} must not contain bare CR bytes")
            raw.decode("utf-8")

    def test_inline_scripts_pass_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        scripts = _extract_inline_scripts(self.index_html)
        self.assertGreaterEqual(len(scripts), 1, "expected at least one inline <script> block")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            for idx, body in enumerate(scripts):
                p = pathlib.Path(tmpdir) / f"inline_{idx}.js"
                p.write_text(body, encoding="utf-8", newline="\n")
                proc = subprocess.run([node, "--check", str(p)], capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0, f"node --check failed on inline script #{idx}:\n{proc.stderr}")

    def test_css_tokens_and_rules_dark_and_light(self) -> None:
        style_match = re.search(r"<style[^>]*>(.*?)</style>", self.index_html, re.S)
        self.assertIsNotNone(style_match, "index.html must contain a <style> block")
        css = style_match.group(1)

        dark_root_match = re.search(r":root\s*\{([^}]*)\}", css)
        self.assertIsNotNone(dark_root_match, "missing dark :root token block")
        dark_root = dark_root_match.group(1)

        light_root_match = re.search(
            r':root\[data-theme="light"\]\s*,\s*body\.theme-light\s*,\s*body\.light\s*\{([^}]*)\}',
            css,
        )
        self.assertIsNotNone(
            light_root_match,
            'missing combined Light root token block (:root[data-theme="light"], body.theme-light, body.light)',
        )
        light_root = light_root_match.group(1)

        for var in _DECISION_CSS_VARS:
            self.assertIn(f"{var}:", dark_root, f"Dark :root missing {var}")
            self.assertIn(f"{var}:", light_root, f"Light theme root missing {var}")

        for sel in _DECISION_CSS_SELECTORS:
            self.assertRegex(css, re.escape(sel) + r"\s*[,{]", f"missing CSS rule for {sel}")

        for prefix in (':root[data-theme="light"]', "body.theme-light", "body.light"):
            for sel in (".msg-decision-chip.is-danger", ".msg-decision-auto-meta.is-warn"):
                self.assertIn(f"{prefix} {sel}", css, f"missing light override: {prefix} {sel}")


class TestActionCardDecisionMetaBackend(_HermeticLedgerMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_env(start_http=False)

    def tearDown(self) -> None:
        self._teardown_env()

    def _make_idle_session(self, run_id: str, **overrides: object) -> str:
        meta: dict = {
            "id": f"harness:{run_id}",
            "run_id": run_id,
            "source": "harness",
            "status": "idle",
            "archived": False,
            "cwd": str(self.repo_a),
            "title": run_id,
        }
        meta.update(overrides)
        _write_harness_session(self.runs_dir, run_id, meta, events=[])
        _server._invalidate_sessions_cache()
        return f"harness:{run_id}"

    def _capture_due_card(
        self,
        thread_id: str,
        *,
        card_key: str = "card-auto-1",
        title: str = "Fleet Policy",
        option_id: str = "opt_a",
        label: str = "Apply defaults",
        reply_text: str = "Apply recommended fleet defaults",
        api_action: dict | None = None,
        seconds_ago: int = 720,
    ) -> dict:
        opt: dict = {"id": option_id, "label": label, "reply_text": reply_text}
        if api_action is not None:
            opt["api_action"] = api_action
        md = _card_block(
            "action-card",
            {
                "id": card_key,
                "title": title,
                "recommended_option_id": option_id,
                "options": [opt],
            },
        )
        rec = _task_ledger.capture_emitted_cards(
            md, project_id="", thread_id=thread_id, path=self.ledger_path
        )[0]
        _backdate_commitment(self.ledger_path, rec["id"], _past_iso(seconds_ago))
        return rec

    def test_sanitize_decision_meta(self) -> None:
        # Non-dict and empty payloads -> None
        for empty in (None, "text", [], 123, {}, {"card_title": "   ", "options": [], "raw_reply_text": ""}):
            self.assertIsNone(_server._sanitize_decision_meta(empty), f"expected None for {empty!r}")

        # Valid manual payload with title alias & fallbacks
        manual = _server._sanitize_decision_meta({
            "title": "  Deploy v1.4  ",
            "card_id": "  card-42 ",
            "category": "INVALID_CAT",
            "multi_select": True,
            "options": [
                "not-a-dict",
                {"id": "skip", "label": "   ", "reply_text": ""},
                {"id": "go", "label": " Ship ", "style": "neon", "recommended": True, "reply_text": " Ship now "},
            ],
            "note": "  Watch latency  ",
            "raw_reply_text": "  Decision (Deploy v1.4): Ship  ",
        })
        self.assertIsNotNone(manual)
        self.assertEqual(manual["card_title"], "Deploy v1.4")
        self.assertEqual(manual["card_id"], "card-42")
        self.assertEqual(manual["category"], "decision")
        self.assertTrue(manual["multi_select"])
        self.assertEqual(len(manual["options"]), 1)
        self.assertEqual(
            manual["options"][0],
            {"id": "go", "label": "Ship", "style": "secondary", "recommended": True, "reply_text": "Ship now"},
        )
        self.assertEqual(manual["note"], "Watch latency")
        self.assertFalse(manual["auto_selected"])
        self.assertNotIn("auto_note", manual)
        self.assertNotIn("api_action_skipped", manual)
        self.assertNotIn("tier3_api_action_skipped", manual)

        # Valid auto payload keeps auto flags and valid category/style
        auto = _server._sanitize_decision_meta({
            "card_title": "Cleanup",
            "category": "cleanup",
            "options": [{"id": "del", "label": "Prune", "style": "danger", "recommended": False}],
            "auto_selected": True,
            "auto_note": "Auto-selected after 10m",
            "api_action_skipped": True,
            "tier3_api_action_skipped": True,
        })
        self.assertEqual(auto["category"], "cleanup")
        self.assertEqual(auto["options"][0]["style"], "danger")
        self.assertTrue(auto["auto_selected"])
        self.assertEqual(auto["auto_note"], "Auto-selected after 10m")
        self.assertTrue(auto["api_action_skipped"])
        self.assertTrue(auto["tier3_api_action_skipped"])

        # 24-option cap + empty option skipping
        many_opts = [{"id": "empty", "label": "", "reply_text": ""}] + [
            {"id": f"o{i}", "label": f"Option {i}"} for i in range(30)
        ]
        capped = _server._sanitize_decision_meta({"card_title": "Cap test", "options": many_opts})
        self.assertEqual(len(capped["options"]), 24)
        self.assertEqual(capped["options"][0]["id"], "o0")
        self.assertEqual(capped["options"][-1]["id"], "o23")

    def test_normalize_harness_event_preserves_decision_meta_and_auto_sender(self) -> None:
        manual_dm = {
            "card_title": "Ship now?",
            "card_id": "ship-1",
            "category": "confirm",
            "multi_select": False,
            "options": [{"id": "yes", "label": "Yes", "style": "primary", "recommended": True}],
            "note": "Proceed",
            "auto_selected": False,
        }
        ev_user = _server._normalize_harness_event({
            "type": "harness_user",
            "sender": "user",
            "text": "Decision (Ship now?): Yes\n\nNote: Proceed",
            "timestamp": "2026-12-21T16:00:00Z",
            "decision_meta": manual_dm,
        })
        self.assertEqual(len(ev_user), 1)
        self.assertEqual(ev_user[0]["sender"], "You")
        self.assertEqual(ev_user[0]["sender_type"], "user")
        self.assertEqual(ev_user[0]["decision_meta"]["card_title"], "Ship now?")
        self.assertEqual(ev_user[0]["decision_meta"]["note"], "Proceed")

        auto_dm = {
            "card_title": "Fleet Policy",
            "card_id": "fleet-1",
            "category": "policy",
            "multi_select": False,
            "options": [{"id": "apply", "label": "Apply", "style": "primary", "recommended": True}],
            "auto_selected": True,
            "auto_note": "Auto-selected after 10m",
            "api_action_skipped": True,
            "tier3_api_action_skipped": True,
        }
        ev_auto = _server._normalize_harness_event({
            "type": "harness_user",
            "sender": "auto_decide",
            "text": "Decision (Fleet Policy): Apply [Auto-selected after 10m — Tier-3 api_action not auto-executed; confirm manually]",
            "timestamp": "2026-12-21T16:10:00Z",
            "decision_meta": auto_dm,
        })
        self.assertEqual(len(ev_auto), 1)
        self.assertEqual(ev_auto[0]["sender_type"], "auto_decide")
        self.assertTrue(ev_auto[0]["decision_meta"]["auto_selected"])
        self.assertTrue(ev_auto[0]["decision_meta"]["api_action_skipped"])
        self.assertTrue(ev_auto[0]["decision_meta"]["tier3_api_action_skipped"])

        # Without decision_meta, sender_type == "auto_decide" is still preserved
        ev_auto_plain = _server._normalize_harness_event({
            "type": "harness_user",
            "sender": "auto_decide",
            "text": "Decision (Fleet Policy): Apply [Auto-selected after 10m]",
            "timestamp": "2026-12-21T16:12:00Z",
        })
        self.assertEqual(len(ev_auto_plain), 1)
        self.assertEqual(ev_auto_plain[0]["sender_type"], "auto_decide")
        self.assertNotIn("decision_meta", ev_auto_plain[0])

    def test_run_auto_decide_sweep_once_passes_decision_meta_and_supports_legacy_deliver_fn(self) -> None:
        # 1. deliver_fn accepting decision_meta receives structured auto flags
        tid_new = self._make_idle_session("run-dm-new")
        rec_new = self._capture_due_card(
            tid_new,
            card_key="tier3-card",
            title="Apply Fleet Policy",
            label="Apply defaults",
            reply_text="Proceed with fleet defaults",
            api_action={"method": "POST", "path": "/api/fleet/apply"},
        )
        captured_new: list[tuple] = []

        def new_deliver(target_tid: str, text: str, sender: str = "", decision_meta: dict | None = None):
            captured_new.append((target_tid, text, sender, decision_meta))
            return (True, "")

        with mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish", return_value=None):
            res_new = _server._run_auto_decide_sweep_once(
                ledger_path=self.ledger_path,
                deliver_fn=new_deliver,
            )
        self.assertEqual(res_new["decided"], 1)
        self.assertEqual(len(captured_new), 1)
        got_tid, got_text, got_sender, got_dm = captured_new[0]
        self.assertEqual(got_tid, tid_new)
        self.assertEqual(got_sender, "auto_decide")
        self.assertIn("[Auto-selected after ", got_text)
        self.assertIsInstance(got_dm, dict)
        self.assertEqual(got_dm["card_title"], "Apply Fleet Policy")
        self.assertEqual(got_dm["card_id"], "tier3-card")
        self.assertTrue(got_dm["auto_selected"])
        self.assertTrue(got_dm["auto_note"].startswith("Auto-selected after "))
        self.assertTrue(got_dm["api_action_skipped"])
        self.assertTrue(got_dm["tier3_api_action_skipped"])
        self.assertTrue(got_dm["options"][0]["recommended"])
        self.assertEqual(_task_ledger.get_commitment(rec_new["id"], path=self.ledger_path)["resolution"], "auto_decided")

        # 2. Legacy deliver_fn without decision_meta kwarg still succeeds
        tid_old = self._make_idle_session("run-dm-legacy")
        rec_old = self._capture_due_card(
            tid_old,
            card_key="legacy-card",
            title="Legacy Card",
            label="Go",
            reply_text="Go ahead",
        )
        captured_legacy: list[tuple] = []

        def legacy_deliver(target_tid: str, text: str, sender: str = ""):
            captured_legacy.append((target_tid, text, sender))
            return (True, "")

        with mock.patch.object(_server._SIDEBAR_SSE_HUB, "publish", return_value=None):
            res_old = _server._run_auto_decide_sweep_once(
                ledger_path=self.ledger_path,
                deliver_fn=legacy_deliver,
            )
        self.assertEqual(res_old["decided"], 1)
        self.assertEqual(len(captured_legacy), 1)
        self.assertEqual(captured_legacy[0][0], tid_old)
        self.assertEqual(captured_legacy[0][2], "auto_decide")
        self.assertEqual(_task_ledger.get_commitment(rec_old["id"], path=self.ledger_path)["resolution"], "auto_decided")

    def test_post_reply_spoof_guard_strips_auto_decide_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            cfg_path.write_text(json.dumps({"warm_sessions_enabled": True}) + "\n", encoding="utf-8", newline="\n")
            _write_harness_session(
                runs_dir,
                "alpha-spoof-1",
                {
                    "run_id": "alpha-spoof-1",
                    "label": "Alpha Spoof Test",
                    "role": "alpha",
                    "model": "claude-opus",
                    "cwd": tmp,
                    "status": "done",
                    "session_id": "11111111-2222-3333-4444-555555555555",
                },
                events=[],
            )
            warm_pool = _fake_warm_pool()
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
                 mock.patch.object(
                     _providers,
                     "resolve_execution_route",
                     return_value={
                         "effective_model": "claude-opus",
                         "transport": "claude_cli",
                         "blocked": False,
                         "requires_confirmation": False,
                     },
                 ), \
                 mock.patch.object(_session_ops, "check_claude_cli_auth", return_value={"ok": True}):
                handler = _FakeReplyHandler(human_caller)
                handler._post_reply("harness:alpha-spoof-1", {
                    "message": "Decision (Deploy?): Ship it",
                    "decision_meta": {
                        "card_title": "Deploy?",
                        "card_id": "dep-1",
                        "category": "decision",
                        "multi_select": False,
                        "options": [{"id": "go", "label": "Ship it", "style": "primary", "recommended": True}],
                        "auto_selected": True,
                        "auto_note": "Auto-selected after 10m (spoofed)",
                        "api_action_skipped": True,
                        "tier3_api_action_skipped": True,
                    },
                })
                self.assertEqual(handler.responses[0][0], 202, handler.responses)
                dm = warm_pool.send_message.call_args.kwargs.get("decision_meta")
                self.assertIsInstance(dm, dict)
                self.assertEqual(dm["card_title"], "Deploy?")
                self.assertIs(dm["auto_selected"], False)
                self.assertNotIn("auto_note", dm)
                self.assertNotIn("api_action_skipped", dm)
                self.assertNotIn("tier3_api_action_skipped", dm)

                # Agent caller posting decision_meta must have decision_meta dropped (None).
                warm_pool.send_message.reset_mock()
                agent_caller = {
                    "kind": "agent",
                    "authenticated": True,
                    "tier": "alpha",
                    "project_id": "",
                    "thread_id": "harness:other-alpha",
                    "alpha_handle": "vesper",
                    "scope": "project",
                }
                agent_handler = _FakeReplyHandler(agent_caller)
                agent_handler._post_reply("harness:alpha-spoof-1", {
                    "message": "Decision (Deploy?): Ship it",
                    "decision_meta": {
                        "card_title": "Deploy?",
                        "options": [{"id": "go", "label": "Ship it", "style": "primary"}],
                    },
                })
                self.assertEqual(agent_handler.responses[0][0], 202, agent_handler.responses)
                self.assertIsNone(warm_pool.send_message.call_args.kwargs.get("decision_meta"))


_JS_RESPONSE_STYLE_UNIT_TEST = r'''
const assert = require("assert");

// 1. stripDecisionTurnPrefixes
assert.strictEqual(
  stripDecisionTurnPrefixes("[Pulse: 5m wind-down] Confirm ship"),
  "Confirm ship"
);
assert.strictEqual(
  stripDecisionTurnPrefixes("[Project Inbox: 3 unread]\n\nDecision (Ship?): Yes"),
  "Decision (Ship?): Yes"
);
assert.strictEqual(
  stripDecisionTurnPrefixes("[WolfeDen Maintenance Mode active]\nDecision (Pause?): Hold"),
  "Decision (Pause?): Hold"
);
assert.strictEqual(
  stripDecisionTurnPrefixes(
    "[Pulse: 2m left]\n\n[Project Inbox: 1 unread]\n[WolfeDen Maintenance Mode: draining]\n\nDecision (Deploy v1.4 (staging)): Ship now"
  ),
  "Decision (Deploy v1.4 (staging)): Ship now"
);
assert.strictEqual(
  stripDecisionTurnPrefixes("Just a regular human turn"),
  "Just a regular human turn"
);

// 1b. [Channels:...] cross-post DM banners (wp-m2a.3): prefixRe must strip the
// banner on its own, stacked under [Pulse:...], and when nothing but the
// banner remains ("" -> the .msg-user branch falls back to the raw text).
assert.strictEqual(
  stripDecisionTurnPrefixes("[Channels: #init-hl-hj7 (1 new), #init-wp-m2a (2 new) — GET /api/channels/ch_init_hl-hj7/messages?since=0]\n\nHello Sara"),
  "Hello Sara"
);
assert.strictEqual(
  stripDecisionTurnPrefixes("[Pulse: 5m wind-down]\n\n[Channels: 2 new]\n\nDecision (Ship?): Yes"),
  "Decision (Ship?): Yes"
);
const stackedChannelsParsed = parseDecisionResponseMessage({
  kind: "user",
  sender: "You",
  text: "[Pulse: 5m wind-down]\n\n[Channels: #init-hl-hj7 (1 new)]\n\nDecision (Ship?): Yes",
});
assert.ok(stackedChannelsParsed && stackedChannelsParsed.isDecision);
assert.strictEqual(stackedChannelsParsed.title, "Ship?");
assert.strictEqual(stackedChannelsParsed.multiSelect, false);
assert.deepStrictEqual(stackedChannelsParsed.options.map((o) => o.label), ["Yes"]);
assert.strictEqual(stripDecisionTurnPrefixes("[Channels: 2 new]\n"), "");
assert.strictEqual(stripDecisionTurnPrefixes("[Channels: 2 new]"), "");

// 2. Single-select historical with nested parens in title and "):" in option
const nestedParsed = parseDecisionResponseMessage({
  kind: "user",
  sender: "You",
  text: "Decision (Deploy v1.4 (staging)): Run fn(): ok",
});
assert.ok(nestedParsed && nestedParsed.isDecision);
assert.strictEqual(nestedParsed.source, "text");
assert.strictEqual(nestedParsed.title, "Deploy v1.4 (staging)");
assert.strictEqual(nestedParsed.multiSelect, false);
assert.strictEqual(nestedParsed.autoSelected, false);
assert.deepStrictEqual(nestedParsed.options.map((o) => o.label), ["Run fn(): ok"]);

// 3. Multi-select with " — " detail
const multiParsed = parseDecisionResponseMessage({
  kind: "user",
  sender: "You",
  text: "Decision (Pick checks):\n- Option A\n- Option B — custom detail",
});
assert.ok(multiParsed && multiParsed.isDecision);
assert.strictEqual(multiParsed.title, "Pick checks");
assert.strictEqual(multiParsed.multiSelect, true);
assert.deepStrictEqual(
  multiParsed.options.map((o) => ({ label: o.label, detail: o.detail })),
  [
    { label: "Option A", detail: "" },
    { label: "Option B", detail: "custom detail" },
  ]
);

// 4. Follow-up Note blocks (single-line & multi-line) + non-splitting inline "Note:"
const singleNote = parseDecisionResponseMessage({
  kind: "user",
  sender: "You",
  text: "Decision (Ship?): Yes\n\nNote: Watch latency",
});
assert.strictEqual(singleNote.note, "Watch latency");
assert.deepStrictEqual(singleNote.options.map((o) => o.label), ["Yes"]);

const multiNote = parseDecisionResponseMessage({
  kind: "user",
  sender: "You",
  text: "Decision (Ship?): Yes\n\nNote: Line one\nLine two",
});
assert.strictEqual(multiNote.note, "Line one\nLine two");
assert.deepStrictEqual(multiNote.options.map((o) => o.label), ["Yes"]);

const inlineNote = parseDecisionResponseMessage({
  kind: "user",
  sender: "You",
  text: "Decision (Docs): Add Note: explain edge case",
});
assert.strictEqual(inlineNote.note, "");
assert.deepStrictEqual(inlineNote.options.map((o) => o.label), ["Add Note: explain edge case"]);

// 5. Custom reply_text via structured decision_meta (no "Decision (...):" prefix)
const customMetaParsed = parseDecisionResponseMessage({
  kind: "user",
  sender: "You",
  text: "Go ahead with option B right away",
  decision_meta: {
    card_title: "Choose Strategy",
    card_id: "strat-1",
    category: "choice",
    multi_select: false,
    options: [
      { id: "b", label: "Option B", style: "primary", recommended: true, reply_text: "Go ahead with option B right away" },
    ],
    note: "Fast track",
    auto_selected: false,
  },
});
assert.ok(customMetaParsed && customMetaParsed.isDecision);
assert.strictEqual(customMetaParsed.source, "meta");
assert.strictEqual(customMetaParsed.title, "Choose Strategy");
assert.strictEqual(customMetaParsed.options[0].label, "Option B");
assert.strictEqual(customMetaParsed.options[0].detail, "Go ahead with option B right away");
assert.strictEqual(customMetaParsed.note, "Fast track");
assert.strictEqual(customMetaParsed.autoSelected, false);

// 6. Auto-decided via plain text (normal + Tier-3 skipped) and via decision_meta
const autoPlain = parseDecisionResponseMessage({
  kind: "user",
  sender: "You",
  text: "Decision (Ship v2?): Ship now [Auto-selected after 10m]",
});
assert.strictEqual(autoPlain.autoSelected, true);
assert.strictEqual(autoPlain.autoNote, "Auto-selected after 10m");
assert.strictEqual(autoPlain.apiActionSkipped, false);
assert.strictEqual(autoPlain.tier3ApiActionSkipped, false);

const autoTier3 = parseDecisionResponseMessage({
  kind: "user",
  sender: "auto_decide",
  sender_type: "auto_decide",
  text: "Decision (Fleet Policy): Apply defaults [Auto-selected after 10m — Tier-3 api_action not auto-executed; confirm manually]",
});
assert.strictEqual(autoTier3.autoSelected, true);
assert.strictEqual(autoTier3.apiActionSkipped, true);
assert.strictEqual(autoTier3.tier3ApiActionSkipped, true);
assert.strictEqual(autoTier3.options[0].label, "Apply defaults");

const autoMeta = parseDecisionResponseMessage({
  kind: "user",
  sender: "auto_decide",
  sender_type: "auto_decide",
  text: "Apply recommended fleet defaults",
  decision_meta: {
    card_title: "Fleet Policy",
    category: "policy",
    options: [{ id: "apply", label: "Apply defaults", style: "primary", recommended: true }],
    auto_selected: true,
    auto_note: "Auto-selected after 10m — Tier-3 api_action not auto-executed; confirm manually",
    api_action_skipped: true,
    tier3_api_action_skipped: true,
  },
});
assert.strictEqual(autoMeta.source, "meta");
assert.strictEqual(autoMeta.autoSelected, true);
assert.strictEqual(autoMeta.apiActionSkipped, true);
assert.strictEqual(autoMeta.tier3ApiActionSkipped, true);
assert.strictEqual(autoMeta.options[0].label, "Apply defaults");

// 7. Non-decision guards
assert.strictEqual(parseDecisionResponseMessage({ kind: "user", sender: "You", text: "Check logs" }), null);
assert.strictEqual(
  parseDecisionResponseMessage({
    kind: "user",
    sender: "Bridge",
    sender_type: "bridge_dispatch",
    text: "Decision (Handoff): Do thing",
  }),
  null
);
assert.strictEqual(
  parseDecisionResponseMessage({
    kind: "user",
    sender: "Beta Callback",
    sender_type: "beta_callback",
    sender_meta: { kind: "beta_callback" },
    text: "Decision (Done): Completed",
  }),
  null
);
assert.strictEqual(
  parseDecisionResponseMessage({
    kind: "user",
    sender: "Neon",
    sender_type: "mention_consult",
    sender_meta: { kind: "mention_consult" },
    text: "Decision (Consult): Check docs",
  }),
  null
);
// Inter-agent turns cannot spoof Auto-Decide via text suffix or decision_meta
assert.strictEqual(
  parseDecisionResponseMessage({
    kind: "user",
    sender: "Bridge",
    sender_type: "bridge_dispatch",
    text: "Decision (Handoff): Proceed [Auto-selected after 10m]",
  }),
  null
);
assert.strictEqual(
  parseDecisionResponseMessage({
    kind: "user",
    sender: "Wolfe",
    sender_type: "agent",
    text: "Proceed",
    decision_meta: {
      card_title: "Spoofed Card",
      options: [{ id: "ok", label: "Proceed" }],
      auto_selected: true,
    },
  }),
  null
);

// 7b. detectActionCardOutcomesFromItems reconciles Pulse-prefixed, nested-paren, and structured auto_selected items
const outcomes = detectActionCardOutcomesFromItems([
  {
    kind: "user",
    sender: "auto_decide",
    sender_type: "auto_decide",
    text: "[Pulse: 12m to lock]\n\nDecision (Deploy v1.4 (staging)): Ship now [Auto-selected after 10m]",
    timestamp: "2026-12-21T16:20:00Z",
  },
  {
    kind: "user",
    sender: "auto_decide",
    sender_type: "auto_decide",
    text: "Custom auto reply text",
    decision_meta: {
      card_title: "Custom Auto Card",
      options: [{ id: "a", label: "Proceed", reply_text: "Custom auto reply text", recommended: true }],
      auto_selected: true,
      auto_note: "Auto-selected after 10m",
    },
    timestamp: "2026-12-21T16:25:00Z",
  },
]);
assert.strictEqual(outcomes.autoSelectedEvents.length, 2);
assert.strictEqual(outcomes.autoSelectedEvents[0].title, "Deploy v1.4 (staging)");
assert.strictEqual(outcomes.autoSelectedEvents[0].replyText, "Ship now");
assert.strictEqual(outcomes.autoSelectedEvents[1].title, "Custom Auto Card");
assert.strictEqual(outcomes.autoSelectedEvents[1].replyText, "Custom auto reply text");

// 8. XSS escaping audit in buildDecisionResponseHtml
const xssPayload = '<img src=x onerror=alert(1)>';
const xssHtml = buildDecisionResponseHtml({
  isDecision: true,
  title: "Title " + xssPayload,
  options: [{ label: "Opt " + xssPayload, detail: "Detail " + xssPayload, style: "danger", recommended: true }],
  note: "Note " + xssPayload,
  autoSelected: true,
  autoNote: "Auto " + xssPayload,
  apiActionSkipped: true,
  tier3ApiActionSkipped: true,
});
assert.strictEqual(xssHtml.includes("<img"), false, "raw <img tag must never appear");
assert.strictEqual(xssHtml.includes("onerror=alert(1)>"), false, "raw unescaped event handler must never appear");
assert.strictEqual((xssHtml.match(/&lt;img src=x onerror=alert\(1\)&gt;/g) || []).length, 5, "all 5 fields escaped");

console.log("DECISION_RESPONSE_STYLE_NODE_OK");
'''


class TestActionCardResponseStyleNode(unittest.TestCase):
    def test_wp_muq_decision_response_helpers_via_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        html = INDEX_HTML.read_text(encoding="utf-8")
        copy_start = html.index("const COPY_ICON_SVG =")
        copy_src = html[copy_start : html.index("\n", copy_start)]
        esc_src = html[html.index("function esc(str) {") : html.index("const ANSI_ESCAPE_RE")]
        hl_src = html[html.index("const _HL_KEYWORDS = new Set([") : html.index("window._onChatImgError = function")]
        card_src = html[html.index("function splitTableRow(") : html.index(_MARKER_REPORT_WIRING)]
        harness = "\n".join((copy_src, esc_src, hl_src, card_src, _JS_RESPONSE_STYLE_UNIT_TEST))

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            runner = pathlib.Path(tmpdir) / "run_decision_response_style.js"
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        self.assertEqual(proc.returncode, 0, f"Node unit test failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("DECISION_RESPONSE_STYLE_NODE_OK", proc.stdout)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestActionCardResponseStylePlaywright(unittest.TestCase):
    def _run_theme_flow(self, theme: str) -> None:
        httpd, port = _start_static_server()
        try:
            now_dt = datetime.datetime.now(datetime.timezone.utc)
            ts = lambda secs_ago: (now_dt - datetime.timedelta(seconds=secs_ago)).isoformat().replace("+00:00", "Z")

            ordinary_text = "Check the latest benchmark logs please."
            hist_text = (
                "[Pulse: 5m wind-down]\n\n"
                "[Project Inbox: 2 unread]\n\n"
                "Decision (Deploy v1.4 (staging)): Ship now\n\n"
                "Note: Watch latency"
            )
            multi_text = (
                "Decision (Pick cleanup targets):\n"
                "- Stale branches — older than 30d\n"
                "- Merged worktrees\n\n"
                "Note: Keep active PR branches"
            )
            custom_text = "Go ahead with option B right away"
            auto_text = (
                "Decision (Fleet Policy): Apply defaults "
                "[Auto-selected after 10m — Tier-3 api_action not auto-executed; confirm manually]"
            )
            pending_card = {
                "id": "pending-card-1",
                "title": "Enable telemetry?",
                "summary": "Optional anonymous performance metrics.",
                "category": "decision",
                "options": [
                    {"id": "yes", "label": "Yes", "style": "primary"},
                    {"id": "no", "label": "No", "style": "secondary"},
                ],
            }

            session_meta = {
                "id": "harness:sess-style-1",
                "source": "harness",
                "run_id": "sess-style-1",
                "label": "Decision Style Test",
                "title": "Decision Style Test",
                "display_title": "Decision Style Test",
                "status": "done",
                "tier": "alpha",
                "role": "alpha",
                "provider": "claude",
                "model": "claude-opus-4-6",
                "cwd": str(ROOT),
                "updated_at": ts(5),
                "mtime": now_dt.timestamp(),
                "archived": False,
                "pinned": True,
                "can_reply": True,
                "can_stop": False,
                "permission_mode": "acceptEdits",
            }
            items = [
                {
                    "kind": "user",
                    "sender": "You",
                    "sender_type": "user",
                    "text": ordinary_text,
                    "timestamp": ts(600),
                },
                {
                    "kind": "user",
                    "sender": "You",
                    "sender_type": "user",
                    "text": hist_text,
                    "timestamp": ts(500),
                },
                {
                    "kind": "user",
                    "sender": "You",
                    "sender_type": "user",
                    "text": multi_text,
                    "timestamp": ts(400),
                },
                {
                    "kind": "user",
                    "sender": "You",
                    "sender_type": "user",
                    "text": custom_text,
                    "timestamp": ts(300),
                    "decision_meta": {
                        "card_title": "Choose Strategy",
                        "card_id": "strat-b",
                        "category": "choice",
                        "multi_select": False,
                        "options": [
                            {
                                "id": "b",
                                "label": "Option B",
                                "style": "primary",
                                "recommended": True,
                                "reply_text": custom_text,
                            }
                        ],
                        "note": "Fast track",
                        "auto_selected": False,
                    },
                },
                {
                    "kind": "user",
                    "sender": "auto_decide",
                    "sender_type": "auto_decide",
                    "text": auto_text,
                    "timestamp": ts(200),
                },
                {
                    "kind": "assistant",
                    "model": "claude-opus-4-6",
                    "timestamp": ts(100),
                    "text": "```action-card\n" + json.dumps(pending_card) + "\n```",
                },
            ]

            reply_posts: list[dict] = []

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                context.add_init_script(f"""
                    try {{
                      localStorage.setItem('wolfeden.theme', {json.dumps(theme)});
                    }} catch (_) {{}}
                    window.__copiedTexts = [];
                    Object.defineProperty(navigator, 'clipboard', {{
                      configurable: true,
                      value: {{
                        writeText: (t) => {{
                          window.__copiedTexts.push(String(t));
                          return Promise.resolve();
                        }},
                      }},
                    }});
                    window.__mockSources = [];
                    class MockEventSource {{
                      constructor(url) {{
                        this.url = url;
                        this.listeners = {{}};
                        this.readyState = 1;
                        window.__mockSources.push(this);
                        setTimeout(() => {{ if (this.onopen) this.onopen({{}}); }}, 5);
                      }}
                      addEventListener(type, fn) {{
                        if (!this.listeners[type]) this.listeners[type] = [];
                        this.listeners[type].push(fn);
                      }}
                      removeEventListener(type, fn) {{
                        if (!this.listeners[type]) return;
                        this.listeners[type] = this.listeners[type].filter(f => f !== fn);
                      }}
                      close() {{ this.readyState = 2; }}
                    }}
                    window.EventSource = MockEventSource;
                """)
                page = context.new_page()

                def _route_api(route) -> None:
                    req = route.request
                    path = re.sub(r"^https?://[^/]+", "", req.url).split("?")[0]
                    method = req.method.upper()
                    if path == "/api/config":
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "default_cwd": str(ROOT),
                                "recent_cwds": [str(ROOT)],
                                "app_version": "0.0.0-test",
                                "auto_decide_cards": True,
                                "auto_decide_timeout_sec": 600,
                            }),
                        )
                        return
                    if path == "/api/sessions":
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"sessions": [session_meta]}),
                        )
                        return
                    if path == "/api/sessions/archive":
                        route.fulfill(status=200, content_type="application/json", body='{"ok":true,"archived":[]}')
                        return
                    if path in (
                        "/api/sessions/sess-style-1",
                        "/api/sessions/harness%3Asess-style-1",
                        "/api/sessions/harness:sess-style-1",
                    ):
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "meta": session_meta,
                                "items": items,
                                "total": len(items),
                            }),
                        )
                        return
                    if path.endswith("/reply") and method == "POST":
                        reply_posts.append(json.loads(req.post_data or "{}"))
                        route.fulfill(
                            status=202,
                            content_type="application/json",
                            body=json.dumps({"ok": True, "id": session_meta["id"]}),
                        )
                        return
                    route.fulfill(status=200, content_type="application/json", body="{}")

                page.route("**/api/**", _route_api)
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.evaluate(f"""() => {{
                    document.documentElement.setAttribute('data-theme', {json.dumps(theme)});
                    if ({json.dumps(theme)} === 'light') {{
                      document.documentElement.classList.add('theme-light');
                      if (document.body) document.body.classList.add('theme-light', 'light');
                    }}
                }}""")

                # Wait for all rendered bubbles and the pending interactive card
                page.locator('.msg-user.msg-decision[data-decision-response="1"]').first.wait_for(
                    state="visible", timeout=10000
                )
                page.locator('.action-card[data-action-card-title="Enable telemetry?"]').wait_for(
                    state="visible", timeout=10000
                )
                page.wait_for_timeout(200)

                # 1. Count & classification
                plain_users = page.locator(".msg-user:not(.msg-decision)")
                decisions = page.locator('.msg-user.msg-decision[data-decision-response="1"]')
                auto_decisions = page.locator(".msg-user.msg-decision.is-auto-decision")
                self.assertEqual(plain_users.count(), 1, f"[{theme}] expected 1 ordinary user bubble")
                self.assertEqual(decisions.count(), 4, f"[{theme}] expected 4 decision bubbles")
                self.assertEqual(auto_decisions.count(), 1, f"[{theme}] expected 1 auto-decided bubble")
                self.assertIn(ordinary_text, plain_users.nth(0).text_content() or "")

                # Auto-decided sender name is "Auto-Decide", NOT .msg-agent, and has warn chip
                auto_el = auto_decisions.nth(0)
                self.assertEqual((auto_el.locator(".msg-sender-name").text_content() or "").strip(), "Auto-Decide")
                self.assertFalse("msg-agent" in (auto_el.get_attribute("class") or "").split())
                warn_meta = auto_el.locator(".msg-decision-auto-meta.is-warn")
                self.assertEqual(warn_meta.count(), 1)
                self.assertIn("Tier-3", warn_meta.text_content() or "")

                # 2. Computed backgroundImage / borderLeftColor differentiation
                styles = page.evaluate("""() => {
                    const plain = document.querySelector('.msg-user:not(.msg-decision)');
                    const manual = document.querySelector('.msg-user.msg-decision:not(.is-auto-decision)');
                    const auto = document.querySelector('.msg-user.msg-decision.is-auto-decision');
                    const snap = (el) => {
                      const cs = getComputedStyle(el);
                      return { backgroundImage: cs.backgroundImage, borderLeftColor: cs.borderLeftColor };
                    };
                    return { plain: snap(plain), manual: snap(manual), auto: snap(auto) };
                }""")
                self.assertNotEqual(
                    (styles["manual"]["backgroundImage"], styles["manual"]["borderLeftColor"]),
                    (styles["plain"]["backgroundImage"], styles["plain"]["borderLeftColor"]),
                    f"[{theme}] manual decision must visually differ from ordinary user bubble: {styles}",
                )
                self.assertNotEqual(
                    (styles["auto"]["backgroundImage"], styles["auto"]["borderLeftColor"]),
                    (styles["manual"]["backgroundImage"], styles["manual"]["borderLeftColor"]),
                    f"[{theme}] auto decision must visually differ from manual decision bubble: {styles}",
                )

                # 3. Structured element contents
                hist_el = decisions.nth(0)
                self.assertEqual((hist_el.locator(".msg-decision-badge").text_content() or "").strip().lower(), "decision")
                self.assertIn("Deploy v1.4 (staging)", hist_el.locator(".msg-decision-title").text_content() or "")
                self.assertIn("Ship now", hist_el.locator(".msg-decision-chip").text_content() or "")
                self.assertIn("Watch latency", hist_el.locator(".msg-decision-note").text_content() or "")

                multi_el = decisions.nth(1)
                self.assertIn("Pick cleanup targets", multi_el.locator(".msg-decision-title").text_content() or "")
                self.assertEqual(multi_el.locator(".msg-decision-chip").count(), 2)
                self.assertIn("older than 30d", multi_el.locator(".msg-decision-chip").nth(0).text_content() or "")
                self.assertIn("Keep active PR branches", multi_el.locator(".msg-decision-note").text_content() or "")

                custom_el = decisions.nth(2)
                self.assertIn("Choose Strategy", custom_el.locator(".msg-decision-title").text_content() or "")
                self.assertIn("Option B", custom_el.locator(".msg-decision-chip").text_content() or "")
                self.assertIn(custom_text, custom_el.locator(".msg-decision-chip").text_content() or "")
                self.assertIn("Fast track", custom_el.locator(".msg-decision-note").text_content() or "")

                self.assertEqual((auto_el.locator(".msg-decision-badge").text_content() or "").strip().lower(), "auto-decided")
                self.assertIn("Fleet Policy", auto_el.locator(".msg-decision-title").text_content() or "")
                self.assertIn("Apply defaults", auto_el.locator(".msg-decision-chip").text_content() or "")

                # 4. Copy buttons copy exact verbatim item.text
                expected_copies = [hist_text, multi_text, custom_text, auto_text]
                for idx, expected_raw in enumerate(expected_copies):
                    bubble = decisions.nth(idx)
                    bubble.hover()
                    bubble.locator(".msg-copy-btn").click()
                    page.wait_for_function("n => window.__copiedTexts.length >= n", arg=idx + 1, timeout=5000)
                copied = page.evaluate("() => window.__copiedTexts")
                self.assertEqual(copied, expected_copies, f"[{theme}] copy buttons must copy exact verbatim text")

                # 5. Real WCAG AA (>= 4.5:1) contrast check across gradient stops
                contrast_results = page.evaluate("""() => {
                    function parseColors(str) {
                      const out = [];
                      const re = /rgba?\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)(?:\\s*,\\s*([\\d.]+))?\\s*\\)/g;
                      let m;
                      while ((m = re.exec(String(str || ''))) !== null) {
                        out.push([Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])]);
                      }
                      return out;
                    }
                    function composite(fg, bg) {
                      const a = fg[3];
                      return [
                        fg[0] * a + bg[0] * (1 - a),
                        fg[1] * a + bg[1] * (1 - a),
                        fg[2] * a + bg[2] * (1 - a),
                        1,
                      ];
                    }
                    function lum(rgb) {
                      const c = rgb.slice(0, 3).map(v => {
                        const s = v / 255;
                        return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
                      });
                      return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
                    }
                    function ratio(fg, bg) {
                      const l1 = Math.max(lum(fg), lum(bg));
                      const l2 = Math.min(lum(fg), lum(bg));
                      return (l1 + 0.05) / (l2 + 0.05);
                    }
                    function effectiveBgCandidates(node) {
                      const themeAttr = document.documentElement.getAttribute('data-theme');
                      let bgs = [themeAttr === 'light' ? [244, 238, 227, 1] : [20, 17, 15, 1]];
                      const chain = [];
                      let cur = node;
                      while (cur && cur.nodeType === 1) {
                        chain.push(cur);
                        cur = cur.parentElement;
                      }
                      for (let i = chain.length - 1; i >= 0; i--) {
                        const cs = getComputedStyle(chain[i]);
                        const bgColor = parseColors(cs.backgroundColor)[0];
                        if (bgColor && bgColor[3] > 0) {
                          bgs = bgs.map(b => composite(bgColor, b));
                        }
                        if (cs.backgroundImage && cs.backgroundImage.indexOf('gradient(') !== -1) {
                          const stops = parseColors(cs.backgroundImage).filter(c => c[3] > 0);
                          if (stops.length > 0) {
                            const next = [];
                            for (const b of bgs) {
                              for (const s of stops) next.push(composite(s, b));
                            }
                            bgs = next;
                          }
                        }
                      }
                      return bgs;
                    }
                    const selectors = [
                      '.msg-user.msg-decision:not(.is-auto-decision) .msg-decision-badge',
                      '.msg-user.msg-decision:not(.is-auto-decision) .msg-decision-title',
                      '.msg-user.msg-decision:not(.is-auto-decision) .msg-decision-chip',
                      '.msg-user.msg-decision:not(.is-auto-decision) .msg-decision-note-text',
                      '.msg-user.msg-decision.is-auto-decision .msg-decision-badge',
                      '.msg-user.msg-decision.is-auto-decision .msg-decision-title',
                      '.msg-user.msg-decision.is-auto-decision .msg-decision-chip',
                      '.msg-user.msg-decision.is-auto-decision .msg-decision-auto-meta',
                    ];
                    return selectors.map((sel) => {
                      const el = document.querySelector(sel);
                      if (!el) return { sel, ok: false, reason: 'missing element' };
                      const fgRaw = parseColors(getComputedStyle(el).color)[0];
                      const bgs = effectiveBgCandidates(el);
                      let worst = Infinity;
                      let worstBg = null;
                      for (const bg of bgs) {
                        const r = ratio(composite(fgRaw, bg), bg);
                        if (r < worst) { worst = r; worstBg = bg; }
                      }
                      return { sel, ok: true, ratio: worst, color: getComputedStyle(el).color, bg: worstBg };
                    });
                }""")
                for entry in contrast_results:
                    self.assertTrue(entry["ok"], f"[{theme}] contrast lookup failed: {entry}")
                    self.assertGreaterEqual(
                        entry["ratio"],
                        4.5,
                        f"[{theme}] WCAG AA contrast failed for {entry['sel']}: {entry}",
                    )

                # 6. Click pending Action Card option -> outgoing POST carries decision_meta + plain message
                pending_el = page.locator('.action-card[data-action-card-title="Enable telemetry?"]')
                pending_el.locator('[data-action-card-option="yes"]').click()
                page.wait_for_function(
                    "() => document.querySelector('.action-card[data-action-card-title=\"Enable telemetry?\"]').classList.contains('is-decided')",
                    timeout=5000,
                )
                self.assertEqual(len(reply_posts), 1, f"[{theme}] expected 1 outgoing /reply POST")
                post = reply_posts[0]
                self.assertEqual(post.get("message"), "Decision (Enable telemetry?): Yes")
                self.assertIsInstance(post.get("decision_meta"), dict)
                self.assertEqual(post["decision_meta"]["card_title"], "Enable telemetry?")
                self.assertEqual(post["decision_meta"]["card_id"], "pending-card-1")
                self.assertEqual(post["decision_meta"]["options"][0]["label"], "Yes")
                self.assertIs(post["decision_meta"]["multi_select"], False)
                self.assertIs(post["decision_meta"]["auto_selected"], False)

                browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_dark_theme_e2e(self) -> None:
        self._run_theme_flow("dark")

    def test_light_theme_e2e(self) -> None:
        self._run_theme_flow("light")


if __name__ == "__main__":
    unittest.main()
