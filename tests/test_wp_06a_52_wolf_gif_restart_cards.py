"""Unit tests for Wolf GIF restart cards (wp-06a.52).

Covers the four surfaces of the Bead:

1. ``shift_prompt_visibility.py`` — seat/standing-rule wrapper stripping and
   graceful-server-restart classification (``system_prompt_kind ==
   "server_restart"``), with the raw prompt text never mutated (the LLM,
   Recall and diagnostics keep seeing 100% of the prompt).
2. ``routes_static.py`` + ``server.py`` wiring — strictly-fenced
   ``/assets/wolf-gifs/<name>`` serving (browser-download basenames with
   spaces/parens, traversal/control-char/dotfile/extension rejection,
   ``image/gif`` MIME, ``nosniff``), the ``/api/assets/wolf-gifs`` manifest
   (sorted, quoted, empty-folder safe, symlink-excluding), and the
   ``.gitignore`` rule for user-dropped GIFs.
3. ``js/shift-continuity.js`` — exact Python/JS classification parity plus
   the Wolf GIF restart card: deterministic seed-stable GIF pick, captions,
   viewer-local timestamp, collapsed Details toggle carrying the raw text via
   textContent only, wolf-badge fallback, and pending-card upgrade once the
   manifest lands. JS tests run under ``node`` and skip when unavailable.
4. ``css/shift-continuity.css`` + ``index.html`` — theme-safe card styling
   (var() tokens only, reduced-motion calm, responsive) and the incremental
   render hook.

Hermetic: runs inside the shared test sandbox (tests/_isolation.py).
"""

import io
import json
import os
import pathlib
import re
import shutil
import subprocess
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

import server as _server  # noqa: E402
import routes_static as _routes_static  # noqa: E402
import shift_prompt_visibility as _spv  # noqa: E402

# Reuse the node harness scaffolding from the wp-06a.47 continuity suite.
from tests.test_wp_06a_shift_continuity import (  # noqa: E402
    NodeHarnessTestCase,
)

JS_PATH = WOLFEDEN_DIR / "js" / "shift-continuity.js"
CSS_PATH = WOLFEDEN_DIR / "css" / "shift-continuity.css"
INDEX_PATH = WOLFEDEN_DIR / "index.html"

TS = "2026-12-28T10:00:00Z"
GIF_BYTES = b"GIF89a\x01\x00\x80\x00\x00\xff\x00,\x00\x00\x00\x00fake-gif"

# --- Realistic fixture wrappers (server.py preambles, compacted) -----------

STANDING_RULE_WRAPPER = (
    "[ALPHA STANDING RULE — DELEGATE, DON'T BUILD DIRECTLY]\n"
    "You are an Alpha strategist. Coordinate, design, review, and verify.\n"
    "- Check idle Betas first before taking new work.\n"
    "- Delegate bounded implementation to Pups.\n"
)
DEN_LEAD_WRAPPER = (
    "[WolfeDen Den Lead Seat | Level 4 Meta-Alpha]\n"
    "You are Wolfe, the Den Lead operating at All Projects scope.\n"
    "Rules: coordinate through the Bridge.\n"
)
PROJECT_SEAT_WRAPPER = (
    "[Project Lead Alpha Seat]\n"
    "Alpha persona: spruce (handle: spruce)\n"
    "Project: wolfepack (id: proj_x, slug: wolfepack)\n"
)
PULSE_PROMPT = (
    "[Pulse Auto-Resume | window: w-9 | drift: 0]\n"
    "Check the board and continue the sprint."
)

RESTART_DISPATCH = (
    "[Cross-Project Bridge Dispatch | Alpha-to-Alpha]\n"
    "from: WolfeDen Server (@wolfeden)\n"
    "subject: Graceful Server Restart Requested (2 active runs)\n"
    "body: Draining 2 active runs before the restart completes.\n"
)
RESTART_SUBJECT_ONLY = (
    "subject: Graceful Server Restart Requested (1 active run)\n"
    "body: Draining 1 run.\n"
)
RESTART_PLAIN = (
    "Graceful Server Restart Requested (2 active runs)\n"
    "Draining 2 active runs before the restart completes."
)
RESTART_SUBJECT_LINE = "Graceful Server Restart Requested (2 active runs)"
DISTILLED_RESTART_BODY = (
    "**Graceful Server Restart Requested (2 active runs)**\n\n"
    "WolfeDen has entered **graceful restart drain mode**."
)
PROSE_MENTION = (
    "Earlier we talked about Graceful Server Restart Requested in the drain flow.\n"
    "Nothing actionable here.\n"
)

BOOTSTRAP = (
    "[Session Bootstrap]\n"
    "Bootstrap contract v1 | role: pup | project: wp-06a\n"
    "[/Session Bootstrap]"
)


# ---------------------------------------------------------------------------
# Response stubs (pattern: tests/test_spend_banner_dismiss_ui.py)
# ---------------------------------------------------------------------------


class _StubHandler:
    def __init__(self):
        self.sent = []
        self.json_resp = None

    def _send(self, code, body, ctype, cache_control=None, extra_headers=None):
        self.sent.append({
            "code": code, "body": body, "ctype": ctype,
            "cache_control": cache_control,
        })

    def _json(self, code, payload):
        self.json_resp = (code, payload)


class _HeaderCapture:
    """Captures the headers ``WolfeDenHandler._send`` writes, unbound."""

    def __init__(self):
        self.headers = {}
        self.status = None
        self.wfile = io.BytesIO()

    def send_response(self, code):
        self.status = code

    def send_header(self, key, value):
        self.headers[str(key).lower()] = str(value)

    def end_headers(self):
        pass

    def _maybe_send_server_timing_header(self, extra_headers=None):
        pass


# ---------------------------------------------------------------------------
# Python: wrapper stripping + restart classification
# ---------------------------------------------------------------------------


class WrapperStripClassificationTests(unittest.TestCase):

    def test_standing_rule_wrapper_pulse_hidden(self):
        out = _spv.classify_user_prompt_for_display(
            STANDING_RULE_WRAPPER + "\n\n" + PULSE_PROMPT)
        self.assertTrue(out["hidden_in_ui"])
        self.assertEqual(out["system_prompt_kind"], "pulse_resume")
        self.assertEqual(out["display_text"], "")

    def test_den_lead_seat_wrapper_pulse_hidden(self):
        out = _spv.classify_user_prompt_for_display(
            DEN_LEAD_WRAPPER + "\n\n" + PULSE_PROMPT)
        self.assertTrue(out["hidden_in_ui"])
        self.assertEqual(out["system_prompt_kind"], "pulse_resume")

    def test_project_seat_wrapper_pulse_hidden(self):
        out = _spv.classify_user_prompt_for_display(
            PROJECT_SEAT_WRAPPER + "\n\n" + PULSE_PROMPT)
        self.assertTrue(out["hidden_in_ui"])
        self.assertEqual(out["system_prompt_kind"], "pulse_resume")

    def test_stacked_wrappers_pulse_hidden(self):
        stacked = (STANDING_RULE_WRAPPER + "\n\n" + DEN_LEAD_WRAPPER
                   + "\n\n" + PROJECT_SEAT_WRAPPER + "\n\n" + PULSE_PROMPT)
        out = _spv.classify_user_prompt_for_display(stacked)
        self.assertTrue(out["hidden_in_ui"])
        self.assertEqual(out["system_prompt_kind"], "pulse_resume")

    def test_wrapper_with_real_message_visible_and_cleaned(self):
        out = _spv.classify_user_prompt_for_display(
            STANDING_RULE_WRAPPER + "\n\n" + "Ship it")
        self.assertFalse(out["hidden_in_ui"])
        self.assertEqual(out["display_text"], "Ship it")

    def test_unwrapped_pulse_still_hidden(self):
        out = _spv.classify_user_prompt_for_display(PULSE_PROMPT)
        self.assertTrue(out["hidden_in_ui"])
        self.assertEqual(out["system_prompt_kind"], "pulse_resume")

    def test_existing_bootstrap_and_bridge_behavior_untouched(self):
        out = _spv.classify_user_prompt_for_display(BOOTSTRAP)
        self.assertTrue(out["hidden_in_ui"])
        self.assertEqual(out["system_prompt_kind"], "bootstrap")
        out2 = _spv.classify_user_prompt_for_display(
            "[Cross-Project Bridge brg_1] dispatch")
        self.assertFalse(out2["hidden_in_ui"])
        out3 = _spv.classify_user_prompt_for_display("Plain human message")
        self.assertFalse(out3["hidden_in_ui"])
        self.assertEqual(out3["display_text"], "Plain human message")


class RestartClassificationTests(unittest.TestCase):

    def test_bridge_wrapped_restart_dispatch_carded(self):
        out = _spv.classify_user_prompt_for_display(RESTART_DISPATCH)
        self.assertTrue(out["hidden_in_ui"])
        self.assertTrue(out["is_system_prompt"])
        self.assertEqual(out["system_prompt_kind"], "server_restart")

    def test_subject_only_and_bare_restart_carded(self):
        for sample in (RESTART_SUBJECT_ONLY, RESTART_PLAIN):
            out = _spv.classify_user_prompt_for_display(sample)
            self.assertEqual(out["system_prompt_kind"], "server_restart", sample[:40])
            self.assertTrue(out["hidden_in_ui"])

    def test_prose_mention_not_carded(self):
        out = _spv.classify_user_prompt_for_display(PROSE_MENTION)
        self.assertFalse(out["hidden_in_ui"])
        self.assertEqual(out["display_text"], PROSE_MENTION)

    def test_distilled_bold_subject_body_carded(self):
        # _parse_inter_agent_envelope distills a dispatch body as
        # "**<subject>**\n\n<body>" — that is the transcript text the UI sees.
        distilled = ("**Graceful Server Restart Requested (2 active runs)**\n\n"
                     "WolfeDen has entered **graceful restart drain mode**.")
        out = _spv.classify_user_prompt_for_display(distilled)
        self.assertTrue(out["hidden_in_ui"])
        self.assertEqual(out["system_prompt_kind"], "server_restart")

    def test_annotate_restart_subject_in_sender_meta_carded(self):
        body = "WolfeDen has entered **graceful restart drain mode**."
        item = {"kind": "user", "sender_type": "bridge_dispatch",
                "sender": "WolfeDen Server", "text": body,
                "sender_meta": {"name": "WolfeDen Server",
                                "subject": RESTART_SUBJECT_LINE},
                "timestamp": TS}
        out = _spv.annotate_user_item(item)
        self.assertTrue(out.get("hidden_in_ui"))
        self.assertEqual(out.get("system_prompt_kind"), "server_restart")
        self.assertEqual(out["text"], body)  # raw text intact

    def test_annotate_unrelated_subject_not_carded(self):
        item = {"kind": "user", "sender_type": "bridge_dispatch",
                "sender": "Wolfe", "text": "Status ping from Wolfe.",
                "sender_meta": {"name": "Wolfe", "subject": "Sprint status"},
                "timestamp": TS}
        out = _spv.annotate_user_item(item)
        self.assertFalse(out.get("hidden_in_ui", False))

    def test_case_and_spacing_variants_carded(self):
        self.assertEqual(
            _spv.classify_user_prompt_for_display(
                "graceful  server\trestart requested now")["system_prompt_kind"],
            "server_restart")

    def test_annotate_protected_bridge_sender_hidden_text_intact(self):
        item = {"kind": "user", "sender_type": "bridge_dispatch",
                "sender": "WolfeDen Server", "text": RESTART_DISPATCH,
                "timestamp": TS}
        out = _spv.annotate_user_item(item)
        self.assertTrue(out.get("hidden_in_ui"))
        self.assertEqual(out.get("system_prompt_kind"), "server_restart")
        self.assertEqual(out["text"], RESTART_DISPATCH)  # raw prompt intact

    def test_annotate_plain_user_restart_hidden_text_intact(self):
        item = {"kind": "user", "sender": "You", "sender_type": "user",
                "text": RESTART_PLAIN, "timestamp": TS}
        out = _spv.annotate_user_item(item)
        self.assertTrue(out.get("hidden_in_ui"))
        self.assertEqual(out.get("system_prompt_kind"), "server_restart")
        self.assertEqual(out["text"], RESTART_PLAIN)

    def test_annotate_legitimate_bridge_traffic_still_visible(self):
        item = {"kind": "user", "sender_type": "bridge_dispatch",
                "text": "[Cross-Project Bridge brg_9] status ping",
                "timestamp": TS}
        out = _spv.annotate_user_item(item)
        self.assertFalse(out.get("hidden_in_ui", False))
        self.assertNotIn("system_prompt_kind", out)

    def test_filter_tail_skips_restart_and_pulse(self):
        items = [
            {"kind": "user", "text": RESTART_DISPATCH},
            {"kind": "user", "text": PULSE_PROMPT},
            {"kind": "user", "text": "[Cross-Project Bridge brg_1] dispatch"},
            {"kind": "assistant", "text": "ok"},
        ]
        snapshot = [dict(it) for it in items]
        recent = _spv.filter_tail_items(items)
        texts = [it.get("text") for it in recent]
        self.assertNotIn(RESTART_DISPATCH, texts)
        self.assertNotIn(PULSE_PROMPT, texts)
        self.assertIn("[Cross-Project Bridge brg_1] dispatch", texts)
        self.assertIn("ok", texts)
        self.assertEqual(items, snapshot)  # source items never mutated


class ServerWiringTests(unittest.TestCase):

    def test_harness_user_restart_dispatch_annotated(self):
        items = _server._normalize_harness_event({
            "type": "harness_user", "sender": "user",
            "text": RESTART_DISPATCH, "timestamp": TS,
        })
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["kind"], "user")
        self.assertTrue(item.get("hidden_in_ui"))
        self.assertEqual(item.get("system_prompt_kind"), "server_restart")
        self.assertIn("Graceful Server Restart", item["text"])

    def test_claude_user_restart_hidden_text_intact(self):
        items = _server._normalize_claude_line({
            "type": "user", "timestamp": TS,
            "message": {"content": [{"type": "text", "text": RESTART_PLAIN}]},
        })
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["text"], RESTART_PLAIN)  # raw prompt intact
        self.assertTrue(item.get("hidden_in_ui"))
        self.assertEqual(item.get("system_prompt_kind"), "server_restart")

    def test_tail_skips_restart_prompts(self):
        items = [
            {"kind": "user", "text": RESTART_PLAIN},
            {"kind": "user", "text": "Real question"},
            {"kind": "assistant", "text": "answer"},
        ]

        def fake_session_items(source, key, after):
            return {"meta": {}}, items

        with mock.patch.object(_server, "_session_items", fake_session_items):
            recent = _server._load_recent_chat_turns_tail(
                "harness", "run-x", max_turns=8)
        texts = [it.get("text") for it in recent]
        self.assertNotIn(RESTART_PLAIN, texts)
        self.assertIn("Real question", texts)
        self.assertIn("answer", texts)


# ---------------------------------------------------------------------------
# Python: static asset serving + manifest
# ---------------------------------------------------------------------------


def _make_srv(assets_dir):
    return types.SimpleNamespace(
        ASSETS_DIR=str(assets_dir),
        ASSET_CONTENT_TYPES=_server.ASSET_CONTENT_TYPES,
    )


class WolfGifAssetRouteTests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="wp06a52_")
        self.assets = pathlib.Path(self._tmp) / "assets"
        self.wolf_dir = self.assets / "wolf-gifs"
        self.wolf_dir.mkdir(parents=True)
        (self.wolf_dir / "fox-belly-rub (1).gif").write_bytes(GIF_BYTES)
        (self.wolf_dir / "wolf-eyes.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBPxx")
        (self.wolf_dir / "b_wolf.png").write_bytes(b"\x89PNG\r\n\x1a\n fake")
        (self.wolf_dir / "notes.txt").write_text("not an image")
        (self.wolf_dir / ".hidden.gif").write_bytes(GIF_BYTES)
        self.srv = _make_srv(self.assets)

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    # -- name fencing ------------------------------------------------------

    def test_bad_names_rejected_by_fencer(self):
        bad = [
            "", "..", "../x.gif", "..%2Fx.gif", "%2e%2e%2fx.gif",
            "a%2Fb.gif", "..\\x.gif", "wolf%00.gif", "wolf\x7f.gif",
            ".hidden.gif", "evil.sh", "evil.exe", "a<b>.gif", "a;b.gif",
            "notes.txt", "-lead.gif", ".gif",
        ]
        for name in bad:
            self.assertIsNone(_routes_static._safe_wolf_gif_name(name),
                              "should reject: %r" % name)

    def test_browser_download_names_accepted(self):
        good = [
            "fox-belly-rub (1).gif", "wolf-eyes.webp", "b_wolf.png",
            "Big.Wolf-2 (final).GIF",
        ]
        for name in good:
            self.assertEqual(_routes_static._safe_wolf_gif_name(name), name,
                             "should accept: %r" % name)
        # URL-encoded spaces decode to the same accepted basename.
        self.assertEqual(
            _routes_static._safe_wolf_gif_name("fox-belly-rub%20(1).gif"),
            "fox-belly-rub (1).gif")

    # -- serving -------------------------------------------------------------

    def test_serve_fox_belly_rub_with_spaces(self):
        h = _StubHandler()
        _routes_static.serve_wolf_gif_asset(
            h, "fox-belly-rub%20(1).gif", self.srv)
        self.assertEqual(h.json_resp, None)
        self.assertEqual(len(h.sent), 1)
        sent = h.sent[0]
        self.assertEqual(sent["code"], 200)
        self.assertEqual(sent["ctype"], "image/gif")
        self.assertEqual(sent["body"], GIF_BYTES)
        self.assertIn("public", sent["cache_control"] or "")

    def test_serve_plain_name_and_other_image_types(self):
        h = _StubHandler()
        _routes_static.serve_wolf_gif_asset(h, "b_wolf.png", self.srv)
        self.assertEqual(h.sent[0]["ctype"], "image/png")
        h2 = _StubHandler()
        _routes_static.serve_wolf_gif_asset(h2, "wolf-eyes.webp", self.srv)
        self.assertEqual(h2.sent[0]["ctype"], "image/webp")

    def test_bad_name_serves_400(self):
        for raw in ("..", "..%2Fsecret.gif", "wolf%00.gif", ".hidden.gif",
                    "notes.txt", ""):
            h = _StubHandler()
            _routes_static.serve_wolf_gif_asset(h, raw, self.srv)
            self.assertEqual(len(h.sent), 0, "no bytes for %r" % raw)
            self.assertIsNotNone(h.json_resp)
            self.assertEqual(h.json_resp[0], 400, "status for %r" % raw)

    def test_missing_file_serves_404(self):
        h = _StubHandler()
        _routes_static.serve_wolf_gif_asset(h, "nope.gif", self.srv)
        self.assertEqual(h.json_resp[0], 404)

    def test_traversal_through_static_route(self):
        h = _StubHandler()
        handled = _routes_static.handle_static_get(
            h, "/assets/wolf-gifs/..%2F..%2Fserver.py",
            ["assets", "wolf-gifs", "..%2F..%2Fserver.py"], self.srv)
        self.assertTrue(handled)
        self.assertEqual(h.json_resp[0], 400)

    def test_slash_in_name_falls_through_to_404(self):
        h = _StubHandler()
        handled = _routes_static.handle_static_get(
            h, "/assets/wolf-gifs/a/b.gif",
            ["assets", "wolf-gifs", "a", "b.gif"], self.srv)
        self.assertTrue(handled)
        self.assertEqual(h.json_resp[0], 404)

    def test_static_route_serves_real_gif(self):
        h = _StubHandler()
        handled = _routes_static.handle_static_get(
            h, "/assets/wolf-gifs/fox-belly-rub%20(1).gif",
            ["assets", "wolf-gifs", "fox-belly-rub%20(1).gif"], self.srv)
        self.assertTrue(handled)
        self.assertEqual(h.sent[0]["code"], 200)
        self.assertEqual(h.sent[0]["ctype"], "image/gif")
        self.assertEqual(h.sent[0]["body"], GIF_BYTES)

    def test_gif_content_type_registered(self):
        self.assertEqual(_server.ASSET_CONTENT_TYPES.get(".gif"), "image/gif")

    def test_send_attaches_nosniff_to_gif_response(self):
        cap = _HeaderCapture()
        _server.WolfeDenHandler._send(
            cap, 200, GIF_BYTES, "image/gif",
            cache_control="public, max-age=300")
        self.assertEqual(cap.status, 200)
        self.assertEqual(cap.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(cap.headers.get("content-type"), "image/gif")
        self.assertEqual(cap.headers.get("cache-control"), "public, max-age=300")
        self.assertEqual(cap.wfile.getvalue(), GIF_BYTES)

    def test_symlink_escape_fails_closed(self):
        outside = pathlib.Path(self._tmp) / "outside-secret.gif"
        outside.write_bytes(GIF_BYTES)
        link = self.wolf_dir / "link.gif"
        try:
            os.symlink(str(outside), str(link))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not permitted on this platform")
        try:
            h = _StubHandler()
            _routes_static.serve_wolf_gif_asset(h, "link.gif", self.srv)
            self.assertEqual(h.json_resp[0], 404)
            self.assertEqual(h.sent, [])
        finally:
            try:
                link.unlink()
            except OSError:
                pass


class WolfGifManifestTests(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="wp06a52m_")
        self.assets = pathlib.Path(self._tmp) / "assets"
        self.wolf_dir = self.assets / "wolf-gifs"
        self.wolf_dir.mkdir(parents=True)
        self.srv = _make_srv(self.assets)

    def tearDown(self):
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_manifest_sorted_quoted_and_filtered(self):
        (self.wolf_dir / "b_wolf.png").write_bytes(b"\x89PNG fake")
        (self.wolf_dir / "fox-belly-rub (1).gif").write_bytes(GIF_BYTES)
        (self.wolf_dir / "Wolf-A.gif").write_bytes(GIF_BYTES)
        (self.wolf_dir / "notes.txt").write_text("not an image")
        (self.wolf_dir / ".hidden.gif").write_bytes(GIF_BYTES)
        # Non-ASCII basename: rejected by the fence regex (and safe on Windows).
        (self.wolf_dir / "wolvên.gif").write_bytes(GIF_BYTES)
        (self.wolf_dir / "subdir").mkdir()
        h = _StubHandler()
        handled = _routes_static.handle_get_wolf_gifs_manifest(
            h, "/api/assets/wolf-gifs", ["api", "assets", "wolf-gifs"], self.srv)
        self.assertTrue(handled)
        code, payload = h.json_resp
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["files"],
                         ["b_wolf.png", "fox-belly-rub (1).gif", "Wolf-A.gif"])
        self.assertEqual(payload["urls"], [
            "/assets/wolf-gifs/b_wolf.png",
            # urllib.parse.quote escapes the space and the parens.
            "/assets/wolf-gifs/fox-belly-rub%20%281%29.gif",
            "/assets/wolf-gifs/Wolf-A.gif",
        ])

    def test_manifest_empty_when_folder_absent(self):
        srv = _make_srv(pathlib.Path(self._tmp) / "no-such-assets")
        h = _StubHandler()
        handled = _routes_static.handle_get_wolf_gifs_manifest(
            h, "/api/assets/wolf-gifs", ["api", "assets", "wolf-gifs"], srv)
        self.assertTrue(handled)
        code, payload = h.json_resp
        self.assertEqual(code, 200)
        self.assertEqual(payload, {"ok": True, "files": [], "urls": []})

    def test_manifest_empty_when_folder_empty(self):
        h = _StubHandler()
        handled = _routes_static.handle_get_wolf_gifs_manifest(
            h, "/api/assets/wolf-gifs", ["api", "assets", "wolf-gifs"], self.srv)
        self.assertTrue(handled)
        self.assertEqual(h.json_resp[1], {"ok": True, "files": [], "urls": []})

    def test_manifest_skips_symlinks(self):
        outside = pathlib.Path(self._tmp) / "outside.gif"
        outside.write_bytes(GIF_BYTES)
        link = self.wolf_dir / "link.gif"
        try:
            os.symlink(str(outside), str(link))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not permitted on this platform")
        try:
            (self.wolf_dir / "ok.gif").write_bytes(GIF_BYTES)
            h = _StubHandler()
            _routes_static.handle_get_wolf_gifs_manifest(
                h, "/api/assets/wolf-gifs",
                ["api", "assets", "wolf-gifs"], self.srv)
            self.assertEqual(h.json_resp[1]["files"], ["ok.gif"])
        finally:
            try:
                link.unlink()
            except OSError:
                pass

    def test_manifest_only_matches_exact_path(self):
        h = _StubHandler()
        self.assertFalse(_routes_static.handle_get_wolf_gifs_manifest(
            h, "/api/assets/wolf-gifs/extra",
            ["api", "assets", "wolf-gifs", "extra"], self.srv))
        self.assertFalse(_routes_static.handle_get_wolf_gifs_manifest(
            h, "/api/other", ["api", "other"], self.srv))
        self.assertIsNone(h.json_resp)


class GitignoreTests(unittest.TestCase):

    def test_wolf_gifs_ignored_except_gitkeep(self):
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("packages/wolfeden/assets/wolf-gifs/*", gitignore)
        self.assertIn("!packages/wolfeden/assets/wolf-gifs/.gitkeep", gitignore)
        gitkeep = WOLFEDEN_DIR / "assets" / "wolf-gifs" / ".gitkeep"
        self.assertTrue(gitkeep.is_file())
        self.assertTrue(gitkeep.read_text(encoding="utf-8").strip())

    def test_git_check_ignore_agrees(self):
        probe = WOLFEDEN_DIR / "assets" / "wolf-gifs" / "_probe_wolf.gif"
        try:
            probe.write_bytes(GIF_BYTES)
            ignored = subprocess.run(
                ["git", "check-ignore", "-q", str(probe)],
                cwd=str(ROOT), capture_output=True)
            self.assertEqual(ignored.returncode, 0,
                             "dropped GIF must be git-ignored")
            keep = subprocess.run(
                ["git", "check-ignore", "-q",
                 str(WOLFEDEN_DIR / "assets" / "wolf-gifs" / ".gitkeep")],
                cwd=str(ROOT), capture_output=True)
            self.assertNotEqual(keep.returncode, 0,
                                ".gitkeep must stay trackable")
        finally:
            try:
                probe.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# JS: parity + Wolf GIF restart card under node
# ---------------------------------------------------------------------------


class WolfGifJsTests(NodeHarnessTestCase):

    def test_js_module_syntax(self):
        node = self._node()
        proc = subprocess.run([node, "--check", str(JS_PATH)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_js_python_parity_matrix(self):
        samples = [
            STANDING_RULE_WRAPPER + "\n\n" + PULSE_PROMPT,
            DEN_LEAD_WRAPPER + "\n\n" + PULSE_PROMPT,
            PROJECT_SEAT_WRAPPER + "\n\n" + PULSE_PROMPT,
            STANDING_RULE_WRAPPER + "\n\n" + DEN_LEAD_WRAPPER
            + "\n\n" + PROJECT_SEAT_WRAPPER + "\n\n" + PULSE_PROMPT,
            STANDING_RULE_WRAPPER + "\n\n" + "Ship it",
            PULSE_PROMPT,
            RESTART_DISPATCH,
            RESTART_SUBJECT_ONLY,
            RESTART_PLAIN,
            DISTILLED_RESTART_BODY,
            PROSE_MENTION,
            "[Cross-Project Bridge brg_x] dispatch",
            BOOTSTRAP,
            "[Pulse: wind_down | tick]\n\nReal human message",
            "Plain human message",
        ]
        expected = [_spv.classify_user_prompt_for_display(s) for s in samples]
        body = (
            "var samples = %s;\nvar expected = %s;\n" % (
                json.dumps(samples), json.dumps(expected))
        ) + r"""
for (var i = 0; i < samples.length; i++) {
  var r = SC.classifyUserItemForDisplay({ kind: "user", text: samples[i] });
  var e = expected[i];
  assertEq(r.hidden, e.hidden_in_ui, "hidden parity sample " + i);
  if (e.hidden_in_ui) {
    assertEq(r.reason, e.system_prompt_kind, "kind parity sample " + i);
  } else {
    assertEq(r.text, e.display_text, "display parity sample " + i);
  }
}
report();
"""
        self._run_js(body)

    def test_js_wrapper_and_restart_classification(self):
        self._run_js(r"""
var standing = "[ALPHA STANDING RULE — DELEGATE, DON'T BUILD DIRECTLY]\n"
  + "You are an Alpha strategist.\n- Check idle Betas first.\n";
var denLead = "[WolfeDen Den Lead Seat | Level 4 Meta-Alpha]\n"
  + "You are Wolfe, the Den Lead.\n";
var seat = "[Project Lead Alpha Seat]\nAlpha persona: spruce\n";
var pulse = "[Pulse Auto-Resume | window: w-9 | drift: 0]\nCheck the board.";
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: standing + "\n\n" + pulse }).reason, "pulse_resume", "standing rule wrapper stripped");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: denLead + "\n\n" + pulse }).reason, "pulse_resume", "den lead wrapper stripped");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: seat + "\n\n" + pulse }).reason, "pulse_resume", "project seat wrapper stripped");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: standing + "\n\n" + denLead + "\n\n" + seat + "\n\n" + pulse }).hidden, true, "stacked wrappers hidden");
var wrappedReal = SC.classifyUserItemForDisplay({ kind: "user", text: standing + "\n\n" + "Ship it" });
assertEq(wrappedReal.hidden, false, "wrapper with real message visible");
assertEq(wrappedReal.text, "Ship it", "wrapper cleaned from real message");
var restart = "[Cross-Project Bridge Dispatch | Alpha-to-Alpha]\n"
  + "from: WolfeDen Server (@wolfeden)\n"
  + "subject: Graceful Server Restart Requested (2 active runs)\n"
  + "body: Draining 2 runs.\n";
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: restart }).reason, "server_restart", "bridge-wrapped restart carded");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: "subject: Graceful Server Restart Requested (1)\nbody: x" }).reason, "server_restart", "subject-only restart carded");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", sender_type: "bridge_dispatch", text: restart }).reason, "server_restart", "protected sender restart still carded");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: "**Graceful Server Restart Requested (2 active runs)**\n\nDraining 2 runs." }).reason, "server_restart", "distilled bold subject carded");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", sender_type: "bridge_dispatch", text: "WolfeDen has entered graceful restart drain mode.", sender_meta: { subject: "Graceful Server Restart Requested (2 active runs)" } }).reason, "server_restart", "sender_meta subject carded");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", sender_type: "bridge_dispatch", text: "Status ping from Wolfe.", sender_meta: { subject: "Sprint status" } }).hidden, false, "unrelated subject not carded");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", text: "Earlier we talked about Graceful Server Restart Requested in the drain flow.\nNothing." }).hidden, false, "prose mention not carded");
assertEq(SC.classifyUserItemForDisplay({ kind: "user", sender_type: "bridge_dispatch", text: "[Cross-Project Bridge brg_x] dispatch" }).hidden, false, "legitimate bridge traffic visible");
report();
""")

    def test_js_pick_wolf_gif_deterministic(self):
        self._run_js(r"""
var urls = ["/assets/wolf-gifs/a.gif", "/assets/wolf-gifs/b (1).gif", "/assets/wolf-gifs/c.png"];
assertEq(SC.pickWolfGifUrl(urls, "msg-1"), SC.pickWolfGifUrl(urls, "msg-1"), "same seed stable");
var seen = {};
for (var i = 0; i < 24; i++) seen[SC.pickWolfGifUrl(urls, "seed-" + i)] = 1;
assert(Object.keys(seen).length >= 2, "picks spread across the list");
for (var k in seen) assert(urls.indexOf(k) >= 0, "pick is a manifest url");
assertEq(SC.pickWolfGifUrl([], "x"), "", "empty list");
assertEq(SC.pickWolfGifUrl(null, "x"), "", "null list");
assertEq(SC.pickWolfGifUrl(urls, undefined), SC.pickWolfGifUrl(urls, ""), "null seed tolerated");
report();
""")

    def test_js_render_card_structure_and_details(self):
        self._run_js(r"""
var urls = ["/assets/wolf-gifs/a.gif", "/assets/wolf-gifs/b (1).gif"];
var raw = "[Cross-Project Bridge Dispatch]\nsubject: Graceful Server Restart Requested (2)\nbody: draining";
var card = SC.renderWolfRestartCard(
  { id: "m-1", timestamp: "2026-12-28T10:00:00Z", text: raw },
  "server_restart",
  { urls: urls, fmtTime: function (ts) { return "LOCAL:" + ts; } });
assert(card, "card built");
assertEq(card.getAttribute("data-wolf-restart-card"), "1", "card marker");
assertEq(card.getAttribute("data-restart-kind"), "server_restart", "kind attr");
assertEq(card.getAttribute("data-has-gif"), "1", "gif present");
assertEq(card.querySelector(".wolf-restart-caption").textContent, "Restarting WolfeDen", "restart caption");
assertEq(card.querySelector(".wolf-restart-ts").textContent, "LOCAL:2026-12-28T10:00:00Z", "viewer-local ts via fmtTime");
var img = card.querySelector(".wolf-restart-gif");
assert(img, "autoplaying img");
assert(img.getAttribute("src").indexOf("/assets/wolf-gifs/") === 0, "manifest url");
assertEq(img.getAttribute("loading"), "lazy", "lazy loading");
assertEq(img.getAttribute("decoding"), "async", "async decoding");
var det = card.querySelector(".wolf-restart-details");
assert(det, "details toggle");
assertEq(det.getAttribute("open"), null, "collapsed by default");
assertEq(det.querySelector("summary").textContent, "Details", "details label");
var pre = card.querySelector(".wolf-restart-raw");
assertEq(pre.textContent, raw, "raw prompt in details");
assertEq(pre.innerHTML, "", "no innerHTML injection");
/* img error degrades to the static badge, never a broken frame */
img.dispatch("error");
assertEq(card.getAttribute("data-has-gif"), "0", "error falls back");
report();
""")

    def test_js_render_card_pulse_caption_and_fallback(self):
        self._run_js(r"""
var pulse = "[Pulse Auto-Resume | window: w]\nContinue.";
var card = SC.renderWolfRestartCard({ id: "p-1", text: pulse }, "pulse_resume", { urls: [] });
assertEq(card.getAttribute("data-restart-kind"), "pulse_resume", "pulse kind");
assertEq(card.querySelector(".wolf-restart-caption").textContent, "Back online after Pulse restart", "pulse caption");
assertEq(card.getAttribute("data-has-gif"), "0", "no gif -> fallback");
assert(card.querySelector(".wolf-restart-static"), "static wolf badge shown");
assertEq(card.querySelector(".wolf-restart-raw").textContent, pulse, "raw prompt preserved in details");
/* Deterministic: the same seed renders the same structure twice. */
var urls = ["/assets/wolf-gifs/a.gif", "/assets/wolf-gifs/b (1).gif", "/assets/wolf-gifs/c.png"];
var a = serialize(SC.renderWolfRestartCard({ id: "same-1", text: pulse }, "pulse_resume", { urls: urls }));
var b = serialize(SC.renderWolfRestartCard({ id: "same-1", text: pulse }, "pulse_resume", { urls: urls }));
assertEq(a, b, "same message same card");
var c = serialize(SC.renderWolfRestartCard({ id: "same-2", text: pulse }, "pulse_resume", { urls: urls }));
assert(a !== "" && c !== "", "cards rendered");
/* Timestamp falls back to Intl when no formatter is injected. */
var withTs = SC.renderWolfRestartCard({ id: "t-1", timestamp: "2026-12-28T10:00:00Z", text: pulse }, "pulse_resume", { urls: [] });
assert(withTs.querySelector(".wolf-restart-ts").textContent.length > 0, "Intl timestamp rendered");
report();
""")

    def test_js_prime_manifest_upgrades_pending_cards(self):
        self._run_js(r"""
var calls = 0;
function fakeFetch() {
  calls += 1;
  return Promise.resolve({ ok: true, json: function () {
    return Promise.resolve({ urls: ["/assets/wolf-gifs/a.gif", "/assets/wolf-gifs/b (1).gif"] });
  }});
}
var card = SC.renderWolfRestartCard({ id: "up-1", text: "restart me" }, "server_restart", { fetchFn: fakeFetch });
assertEq(card.getAttribute("data-has-gif"), "0", "cozy fallback while manifest is in flight");
setTimeout(function () {
  assertEq(calls, 1, "manifest fetched once");
  assertEq(card.getAttribute("data-has-gif"), "1", "pending card upgraded in place");
  assert(card.querySelector(".wolf-restart-gif"), "gif img inserted after manifest");
  var card2 = SC.renderWolfRestartCard({ id: "up-2", text: "pulse me" }, "pulse_resume", {});
  assertEq(card2.getAttribute("data-has-gif"), "1", "later cards use the cached manifest");
  assertEq(calls, 1, "manifest never re-fetched");
  SC.primeWolfGifs(fakeFetch);
  assertEq(calls, 1, "prime is idempotent once cached");
  report();
}, 40);
""")

    def test_js_prime_manifest_error_keeps_fallback(self):
        self._run_js(r"""
var calls = 0;
function badFetch() {
  calls += 1;
  return Promise.reject(new Error("network down"));
}
var card = SC.renderWolfRestartCard({ id: "err-1", text: "restart me" }, "server_restart", { fetchFn: badFetch });
setTimeout(function () {
  assertEq(card.getAttribute("data-has-gif"), "0", "error keeps the wolf badge");
  assert(card.querySelector(".wolf-restart-static"), "badge intact after error");
  assertEq(calls, 1, "fetched once despite error");
  var card2 = SC.renderWolfRestartCard({ id: "err-2", text: "x" }, "pulse_resume", {});
  assertEq(card2.getAttribute("data-has-gif"), "0", "empty cache cached");
  report();
}, 40);
""")


# ---------------------------------------------------------------------------
# Static: CSS token purity, reduced motion, responsive, index.html hook
# ---------------------------------------------------------------------------


class WolfCardStaticTests(unittest.TestCase):

    def test_css_theme_vars_only(self):
        css = CSS_PATH.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3}\b", css), "hex colour found")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{6}\b", css), "hex colour found")
        self.assertNotIn("rgb(", css)
        self.assertNotIn("rgba(", css)
        self.assertNotIn("hsl(", css)
        self.assertNotIn("url(", css)
        self.assertNotIn("http", css)
        for var in ("--surface", "--surface-2", "--border", "--text",
                    "--muted", "--dim", "--accent"):
            self.assertIn("var(" + var + ")", css)

    def test_css_wolf_card_rules(self):
        css = CSS_PATH.read_text(encoding="utf-8")
        self.assertIn(".wolf-restart-card", css)
        self.assertIn(".wolf-restart-gif", css)
        self.assertIn(".wolf-restart-caption", css)
        self.assertIn(".wolf-restart-raw", css)
        # GIF frame stays inside the 140-180px band at desktop and phone.
        self.assertIn("max-height: 160px", css)
        self.assertIn("max-height: 140px", css)
        # No horizontal overflow at phone widths.
        self.assertIn("overflow-wrap: anywhere", css)
        self.assertIn("max-width: 100%", css)

    def test_css_reduced_motion_calm(self):
        css = CSS_PATH.read_text(encoding="utf-8")
        m = re.search(r"@media \(prefers-reduced-motion: reduce\)\s*\{(.*?)\n\}",
                      css, re.DOTALL)
        self.assertIsNotNone(m, "reduced-motion block found")
        block = m.group(1)
        self.assertIn(".wolf-restart-gif", block)
        self.assertIn("display: none", block)
        self.assertIn(".wolf-restart-static", block)
        self.assertIn("display: block", block)

    def test_index_html_wolf_card_hook(self):
        txt = INDEX_PATH.read_text(encoding="utf-8")
        # Module + stylesheet wiring still present (wp-06a.47 regression).
        self.assertIn('<link rel="stylesheet" href="/css/shift-continuity.css">', txt)
        self.assertIn('<script src="/js/shift-continuity.js"></script>', txt)
        # The incremental-render hook cards Pulse/restart prompts instead of
        # silently dropping them.
        self.assertIn('_clsUser.reason === "pulse_resume"', txt)
        self.assertIn('_clsUser.reason === "server_restart"', txt)
        self.assertIn("renderWolfRestartCard(item, _clsUser.reason", txt)
        self.assertIn("el.threadInner.appendChild(_wolfCard)", txt)
        self.assertIn("{ fmtTime: fmtLocalMessageTime }", txt)

    def test_visibility_module_never_assigns_raw_text(self):
        src = (WOLFEDEN_DIR / "shift_prompt_visibility.py").read_text(
            encoding="utf-8")
        self.assertNotIn('item["text"] =', src)
        self.assertIn("new_it[\"text\"] = display", src)


if __name__ == "__main__":
    unittest.main()