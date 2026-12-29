#!/usr/bin/env python3
"""Tests for wp-l4a.10: True Regenerate All, style-word sweep, and human AI PFP opt-in.

Uses `tests._isolation` so live `~/.wolfepack` and `~/.claude` are never touched.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import avatar_pipeline as _ap  # noqa: E402
import avatar_routes as _ar  # noqa: E402

_STUB_WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 28


def _make_tiny_png(width: int = 4, height: int = 4) -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + (b"\x44\x77\xaa" * width) for _ in range(height))
    idat = zlib.compress(raw_rows)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _fake_generator(prompt: str, out_path: pathlib.Path, size: int = 512) -> dict:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(_STUB_WEBP)
    return {"ok": True, "provider": _ap.PROVIDER_NANO_BANANA}


class _FakeCouncil:
    def __init__(self, roster: list[dict]):
        self._roster = roster

    def list_alphas(self):
        return list(self._roster)


class _FakeSrv:
    def __init__(self, roster: list[dict] | None = None, demo: bool = False):
        self.DEMO_MODE = demo
        self._council = _FakeCouncil(roster or [])


class _FakeHandler:
    def __init__(self, body: bytes = b"", headers: dict[str, str] | None = None, caller: dict | None = None):
        self._body = body
        self.headers = dict(headers or {})
        if body and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body))
        self._caller = caller if caller is not None else {"kind": "human"}
        self.status: int | None = None
        self.json_body: dict | None = None
        self.drained = False

    def _drain_unread_body(self, max_bytes: int = 100_000):
        self.drained = True

    def _read_json_body(self, max_bytes: int = 100_000):
        if len(self._body) > max_bytes:
            raise ValueError("body too large")
        if not self._body:
            return {}
        return json.loads(self._body.decode("utf-8"))

    def _require_human_caller(self, agent_code="human_approval_required", agent_msg="forbidden", drain_body=False):
        if self._caller.get("kind") != "human":
            if drain_body:
                self._drain_unread_body()
            self._json(403, {"ok": False, "code": agent_code, "error": agent_msg})
            return None
        return self._caller

    def _require_authenticated_caller(self):
        return self._caller

    def _json(self, status: int, body: dict):
        self.status = status
        self.json_body = body


class TestRegenAllStyleSweepBackend(unittest.TestCase):
    def setUp(self):
        self._saved_avatars = os.environ.get("WOLFEPACK_AVATARS_DIR")
        self._saved_cfg = os.environ.get("WOLFEPACK_AVATAR_CONFIG_PATH")
        tmp = tempfile.TemporaryDirectory(prefix="wp-l4a-10-")
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()
        os.environ["WOLFEPACK_AVATARS_DIR"] = str(self.tmp / "avatars")
        os.environ["WOLFEPACK_AVATAR_CONFIG_PATH"] = str(self.tmp / "avatar-config.json")
        _ap.reset_rate_limit_state()
        self.roster = [
            {"handle": "wolfe", "name": "Wolfe"},
            {"handle": "kestrel", "name": "Kestrel"},
            {"handle": "torin", "name": "Torin"},
            {"handle": "mira", "name": "Mira"},
            {"handle": "dax", "name": "Dax"},
        ]
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self._saved_avatars is None:
            os.environ.pop("WOLFEPACK_AVATARS_DIR", None)
        else:
            os.environ["WOLFEPACK_AVATARS_DIR"] = self._saved_avatars
        if self._saved_cfg is None:
            os.environ.pop("WOLFEPACK_AVATAR_CONFIG_PATH", None)
        else:
            os.environ["WOLFEPACK_AVATAR_CONFIG_PATH"] = self._saved_cfg
        _ap.reset_rate_limit_state()

    def _enable(self, style_words: list[str] | None = None):
        _ap.save_config({
            "alpha_auto_pfp_enabled": True,
            "style_words": style_words if style_words is not None else [],
            "max_concurrent": 2,
            "min_interval_sec": 0,
        })

    def _post_regen_all(self, payload: dict, srv: _FakeSrv | None = None) -> tuple[int, dict]:
        body = json.dumps(payload).encode("utf-8")
        h = _FakeHandler(body=body)
        with mock.patch.object(_ap, "default_generator", side_effect=_fake_generator):
            _ar.handle_post_avatar(
                h, "/api/alphas/avatars/regenerate-all",
                ["api", "alphas", "avatars", "regenerate-all"], {},
                srv=srv or _FakeSrv(self.roster),
            )
        return h.status or 0, h.json_body or {}

    def test_force_true_drains_full_cached_roster_via_skip_handles(self):
        self._enable(["minimalist"])
        # Pre-populate cache for every Alpha.
        for rec in self.roster:
            _ap.generate_alpha_avatar(rec, force=True, style_words=["minimalist"], generator_fn=_fake_generator)

        # Drain across rate-limited batches of 2 with force=True.
        skip_handles: list[str] = []
        all_generated: list[str] = []
        batches = 0
        while True:
            batches += 1
            status, body = self._post_regen_all({
                "max_batch": 2,
                "force": True,
                "skip_handles": skip_handles,
                "style_words": ["painterly", "warm"],
            })
            self.assertEqual(status, 200)
            self.assertTrue(body["ok"])
            self.assertEqual(body["total_targets"], 5)
            self.assertIn("failed", body)
            self.assertEqual(body["failed"], [])
            for g in body["generated"]:
                all_generated.append(g["handle"])
            for h in body["processed_handles"]:
                if h not in skip_handles:
                    skip_handles.append(h)
            if body["remaining"] == 0:
                break
            self.assertLessEqual(batches, 5, "drain loop did not terminate")

        self.assertEqual(batches, 3)
        self.assertEqual(all_generated, ["wolfe", "kestrel", "torin", "mira", "dax"])
        for rec in self.roster:
            meta = _ap.get_avatar_meta(rec["handle"])
            self.assertIsNotNone(meta)
            self.assertEqual(meta["style_words"], ["painterly", "warm"])

    def test_handles_filter_limits_sweep_targets(self):
        self._enable(["warm"])
        status, body = self._post_regen_all({
            "max_batch": 2,
            "force": True,
            "handles": ["torin", "dax"],
        })
        self.assertEqual(status, 200)
        self.assertEqual(body["total_targets"], 2)
        self.assertEqual(body["processed_handles"], ["torin", "dax"])
        self.assertEqual(body["remaining"], 0)
        self.assertTrue(_ap.avatar_exists("torin"))
        self.assertTrue(_ap.avatar_exists("dax"))
        self.assertFalse(_ap.avatar_exists("wolfe"))

    def test_only_stale_style_regenerates_only_mismatched_and_missing(self):
        self._enable(["minimalist"])
        # wolfe & kestrel match new style ["editorial"], torin is stale, mira & dax missing.
        _ap.generate_alpha_avatar(self.roster[0], force=True, style_words=["editorial"], generator_fn=_fake_generator)
        _ap.generate_alpha_avatar(self.roster[1], force=True, style_words=["editorial"], generator_fn=_fake_generator)
        _ap.generate_alpha_avatar(self.roster[2], force=True, style_words=["vintage"], generator_fn=_fake_generator)

        _ap.save_config({"style_words": ["editorial"]})
        srv = _FakeSrv(self.roster)

        # GET /api/alphas/avatar-config reports stale_style_handles / stale_style_count
        gh = _FakeHandler()
        _ar.handle_get_avatar(gh, "/api/alphas/avatar-config", ["api", "alphas", "avatar-config"], {}, srv=srv)
        self.assertEqual(gh.status, 200)
        self.assertEqual(gh.json_body["config"]["stale_style_handles"], ["torin", "mira", "dax"])
        self.assertEqual(gh.json_body["config"]["stale_style_count"], 3)

        # Drain only_stale_style=True
        skip: list[str] = []
        regen_handles: list[str] = []
        while True:
            status, body = self._post_regen_all({
                "max_batch": 2,
                "force": True,
                "only_stale_style": True,
                "skip_handles": skip,
            }, srv=srv)
            self.assertEqual(status, 200)
            self.assertEqual(body["total_targets"], 3)
            regen_handles.extend(g["handle"] for g in body["generated"])
            skip.extend(body["processed_handles"])
            if body["remaining"] == 0:
                break

        self.assertEqual(regen_handles, ["torin", "mira", "dax"])
        self.assertEqual(_ap.get_stale_style_handles(self.roster, ["editorial"]), [])

    def test_uploaded_human_pfp_never_overwritten_while_ai_human_tracks_style(self):
        self._enable(["minimalist"])
        # Save an uploaded human portrait.
        res_up = _ap.save_uploaded_avatar("human", _STUB_WEBP, source_mime="image/webp")
        self.assertTrue(res_up["ok"])
        self.assertEqual(_ap.get_avatar_meta("human")["source"], "upload")

        # Even if human is included in a style sweep roster with force=True, upload is protected.
        _ap.save_config({"style_words": ["editorial"]})
        self.assertFalse(_ap.is_avatar_style_stale("human", ["editorial"]))
        out = _ap.run_rate_limited_backfill(
            [{"handle": "human", "name": "Human"}],
            max_batch=2,
            force=True,
            only_stale_style=True,
            generator_fn=_fake_generator,
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["generated"], [])
        self.assertEqual(out["skipped"][0]["reason"], "upload_protected")
        self.assertEqual(_ap.get_avatar_meta("human")["source"], "upload")

        # AI-generated human portrait stores style_words and is detected stale on style change.
        ai_res = _ap.generate_human_avatar("glasses", style_words=["minimalist"], generator_fn=_fake_generator)
        self.assertTrue(ai_res["ok"])
        self.assertEqual(_ap.get_avatar_meta("human")["style_words"], ["minimalist"])
        self.assertTrue(_ap.is_avatar_style_stale("human", ["editorial"]))
        self.assertFalse(_ap.is_avatar_style_stale("human", ["minimalist"]))

    def test_force_true_allows_sweep_when_auto_pfp_off_but_force_false_refuses(self):
        _ap.save_config({"alpha_auto_pfp_enabled": False, "style_words": ["editorial"], "min_interval_sec": 0})
        status_off, body_off = self._post_regen_all({"max_batch": 2, "force": False})
        self.assertEqual(status_off, 403)
        self.assertEqual(body_off["code"], "auto_pfp_disabled")

        status_force, body_force = self._post_regen_all({"max_batch": 2, "force": True, "only_stale_style": True})
        self.assertEqual(status_force, 200)
        self.assertTrue(body_force["ok"])
        self.assertEqual(len(body_force["generated"]), 2)

    def test_patch_config_returns_stale_style_metadata(self):
        self._enable(["minimalist"])
        _ap.generate_alpha_avatar(self.roster[0], force=True, style_words=["minimalist"], generator_fn=_fake_generator)
        ph = _FakeHandler(body=json.dumps({"style_words": ["painterly"]}).encode("utf-8"))
        _ar.handle_patch_avatar(
            ph, "/api/alphas/avatar-config", ["api", "alphas", "avatar-config"], {},
            srv=_FakeSrv(self.roster),
        )
        self.assertEqual(ph.status, 200)
        cfg = ph.json_body["config"]
        self.assertEqual(cfg["style_words"], ["painterly"])
        self.assertEqual(cfg["stale_style_count"], 5)
        self.assertEqual(len(cfg["stale_style_handles"]), 5)


class TestRegenAllStaticAndCss(unittest.TestCase):
    def test_js_syntax_node_check(self):
        js_path = WOLFEDEN_DIR / "js" / "alpha-self-pfp.js"
        res = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)

    def test_css_token_purity_no_literal_colors_or_urls(self):
        css_text = (WOLFEDEN_DIR / "css" / "alpha-self-pfp.css").read_text(encoding="utf-8")
        stripped = re.sub(r"/\*.*?\*/", "", css_text, flags=re.S)
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", stripped), "hardcoded hex color found")
        self.assertIsNone(re.search(r"\brgba?\s*\(", stripped, re.I), "hardcoded rgb/rgba color found")
        self.assertIsNone(re.search(r"url\s*\(", stripped, re.I), "external url() found")


class TestRegenAllPlaywrightE2E(unittest.TestCase):
    def _build_html(self) -> str:
        js_src = (WOLFEDEN_DIR / "js" / "alpha-self-pfp.js").read_text(encoding="utf-8")
        css_src = (WOLFEDEN_DIR / "css" / "alpha-self-pfp.css").read_text(encoding="utf-8")
        return (
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<style>.epfp-user-avatar,.td-user-avatar{{position:relative;width:38px;height:38px;}}{css_src}</style></head><body>"
            "<div id='sec-alpha-self-pfp'></div>"
            "<div class='epfp-user-avatar'>Y</div>"
            "<div class='td-user-avatar'>D</div>"
            f"<script>{js_src}</script>"
            "</body></html>"
        )

    def test_regen_all_drains_batches_with_progress_cancel_and_style_flows(self):
        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except Exception:
            self.skipTest("playwright not installed")

        html = self._build_html()
        with sync_playwright() as p:
            try:
                browser = _isolation.launch_chromium_hermetic(p, headless=True)
            except Exception as exc:
                self.skipTest(f"playwright chromium unavailable in sandbox: {exc}")
            page = browser.new_page()
            try:
                png_bytes = _make_tiny_png()
                page.route("http://127.0.0.1/test-pfp-sweep", lambda r: r.fulfill(status=200, content_type="text/html", body=html))
                page.route("**/api/alphas/*/avatar*", lambda r: r.fulfill(status=200, content_type="image/png", body=png_bytes))
                page.goto("http://127.0.0.1/test-pfp-sweep")

                # 1. Regenerate All drains 5 Alphas in batches of 2 with live progress + human AI checkbox skipped for uploads
                result = page.evaluate("""async () => {
                    window.__calls = [];
                    window.__progressSnapshots = [];
                    window.__humanMeta = { source: 'upload', provider: 'human_upload', style_words: [] };
                    const roster = [
                        { handle: 'wolfe', name: 'Wolfe' },
                        { handle: 'kestrel', name: 'Kestrel' },
                        { handle: 'torin', name: 'Torin' },
                        { handle: 'mira', name: 'Mira' },
                        { handle: 'dax', name: 'Dax' },
                    ];
                    const cfg = { alpha_auto_pfp_enabled: true, style_words: ['minimalist'], max_concurrent: 2, stale_style_handles: [], stale_style_count: 0 };

                    window.__fakeFetch = function(url, opts) {
                        const method = (opts && opts.method) || 'GET';
                        const body = (opts && opts.body) ? JSON.parse(opts.body) : null;
                        window.__calls.push({ url, method, body });

                        if (url.includes('/api/alphas/avatar-config') && method === 'GET') {
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, config: { ...cfg } }) });
                        }
                        if (url.includes('/api/alphas/avatar-config') && method === 'PATCH') {
                            Object.assign(cfg, body);
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, config: { ...cfg, stale_style_count: roster.length, stale_style_handles: roster.map(r => r.handle) } }) });
                        }
                        if (url.includes('/api/alphas/human/avatar?meta=1')) {
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, handle: 'human', meta: window.__humanMeta }) });
                        }
                        if (url.includes('/api/alphas/human/avatar/regenerate') && method === 'POST') {
                            window.__humanMeta = { provider: 'antigravity_nano_banana', style_words: (body && body.style_words) || [] };
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, handle: 'human', meta: window.__humanMeta }) });
                        }
                        if (url.includes('/api/alphas/avatars/regenerate-all') && method === 'POST') {
                            const skip = new Set((body && body.skip_handles) || []);
                            const maxB = Math.min(2, (body && body.max_batch) || 2);
                            const remainingTargets = roster.filter(r => !skip.has(r.handle));
                            const slice = remainingTargets.slice(0, maxB);
                            const progressText = (document.getElementById('aspfpProgressWrap') || {}).innerText || '';
                            window.__progressSnapshots.push(progressText);
                            return new Promise(resolve => {
                                setTimeout(() => {
                                    resolve({
                                        ok: true,
                                        status: 200,
                                        json: () => Promise.resolve({
                                            ok: true,
                                            generated: slice.map(r => ({ handle: r.handle, meta: { style_words: (body && body.style_words) || cfg.style_words } })),
                                            skipped: [],
                                            errors: [],
                                            failed: [],
                                            processed_handles: slice.map(r => r.handle),
                                            total_targets: roster.length,
                                            remaining: Math.max(0, remainingTargets.length - slice.length),
                                        }),
                                    });
                                }, 10);
                            });
                        }
                        return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ ok: false }) });
                    };

                    window.WolfeDenAlphaSelfPfp.reset();
                    window.WolfeDenAlphaSelfPfp.init({ doc: document, win: window, alphas: roster, fetchImpl: window.__fakeFetch, styleSweepDebounceMs: 60 });
                    await new Promise(r => setTimeout(r, 30));

                    const chkBefore = document.getElementById('aspfpIncludeHumanCheckbox');
                    const uploadDisabled = Boolean(chkBefore && chkBefore.disabled);

                    document.getElementById('aspfpRegenAllBtn').click();
                    await new Promise(r => setTimeout(r, 120));

                    const regenCalls = window.__calls.filter(c => c.url.includes('/regenerate-all'));
                    const humanRegenCallsWhenUpload = window.__calls.filter(c => c.url.includes('/human/avatar/regenerate'));
                    return {
                        uploadDisabled,
                        regenCallCount: regenCalls.length,
                        allForced: regenCalls.every(c => c.body && c.body.force === true),
                        humanRegenCallsWhenUpload: humanRegenCallsWhenUpload.length,
                        progressSawRegenerating: window.__progressSnapshots.some(t => t.includes('Regenerating')),
                        finalStatus: (document.getElementById('aspfpStatus') || {}).innerText || '',
                    };
                }""")

                self.assertTrue(result["uploadDisabled"])
                self.assertEqual(result["regenCallCount"], 3)
                self.assertTrue(result["allForced"])
                self.assertEqual(result["humanRegenCallsWhenUpload"], 0)
                self.assertTrue(result["progressSawRegenerating"])
                self.assertIn("Generated 5", result["finalStatus"])

                # 2. Cancel stops remaining batches cleanly
                cancel_res = page.evaluate("""async () => {
                    window.__cancelCalls = [];
                    const roster = [
                        { handle: 'wolfe', name: 'Wolfe' },
                        { handle: 'kestrel', name: 'Kestrel' },
                        { handle: 'torin', name: 'Torin' },
                        { handle: 'mira', name: 'Mira' },
                    ];
                    const f = function(url, opts) {
                        const body = (opts && opts.body) ? JSON.parse(opts.body) : null;
                        if (url.includes('/api/alphas/avatars/regenerate-all')) {
                            window.__cancelCalls.push(body);
                            const skip = new Set((body && body.skip_handles) || []);
                            const left = roster.filter(r => !skip.has(r.handle));
                            const slice = left.slice(0, 2);
                            return new Promise(resolve => {
                                setTimeout(() => {
                                    resolve({
                                        ok: true,
                                        status: 200,
                                        json: () => Promise.resolve({
                                            ok: true,
                                            generated: slice.map(r => ({ handle: r.handle, meta: { style_words: [] } })),
                                            skipped: [],
                                            errors: [],
                                            failed: [],
                                            processed_handles: slice.map(r => r.handle),
                                            total_targets: 4,
                                            remaining: Math.max(0, left.length - slice.length),
                                        }),
                                    });
                                }, 40);
                            });
                        }
                        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, config: { alpha_auto_pfp_enabled: true, style_words: [] } }) });
                    };
                    window.WolfeDenAlphaSelfPfp.reset();
                    window.WolfeDenAlphaSelfPfp.init({ doc: document, win: window, alphas: roster, config: { alpha_auto_pfp_enabled: true, style_words: [] }, fetchImpl: f, skipFetch: true });
                    const p = window.WolfeDenAlphaSelfPfp.regenerateAll({ max_batch: 2, force: true });
                    await new Promise(r => setTimeout(r, 10));
                    const cancelBtn = document.getElementById('aspfpCancelSweepBtn');
                    if (cancelBtn) cancelBtn.click();
                    await p;
                    return {
                        callCount: window.__cancelCalls.length,
                        status: (document.getElementById('aspfpStatus') || {}).innerText || '',
                    };
                }""")
                self.assertEqual(cancel_res["callCount"], 1)
                self.assertIn("Cancelled", cancel_res["status"])

                # 3. Auto-PFP ON + style word change triggers debounced only_stale_style sweep & refreshes AI human portrait when checked
                auto_res = page.evaluate("""async () => {
                    window.__autoCalls = [];
                    const roster = [{ handle: 'wolfe', name: 'Wolfe' }];
                    const f = function(url, opts) {
                        const method = (opts && opts.method) || 'GET';
                        const body = (opts && opts.body) ? JSON.parse(opts.body) : null;
                        window.__autoCalls.push({ url, method, body });
                        if (url.includes('/api/alphas/human/avatar?meta=1')) {
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, handle: 'human', meta: { provider: 'antigravity_nano_banana', style_words: ['warm'] } }) });
                        }
                        if (url.includes('/api/alphas/avatar-config') && method === 'PATCH') {
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, config: { alpha_auto_pfp_enabled: true, style_words: body.style_words, stale_style_count: 1, stale_style_handles: ['wolfe'] } }) });
                        }
                        if (url.includes('/api/alphas/avatars/regenerate-all')) {
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, generated: [{ handle: 'wolfe', meta: { style_words: body.style_words } }], skipped: [], errors: [], failed: [], processed_handles: ['wolfe'], total_targets: 1, remaining: 0 }) });
                        }
                        if (url.includes('/api/alphas/human/avatar/regenerate')) {
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, handle: 'human', meta: { provider: 'antigravity_nano_banana', style_words: body.style_words } }) });
                        }
                        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, config: { alpha_auto_pfp_enabled: true, style_words: ['warm'] } }) });
                    };
                    window.WolfeDenAlphaSelfPfp.reset();
                    window.WolfeDenAlphaSelfPfp.init({ doc: document, win: window, alphas: roster, config: { alpha_auto_pfp_enabled: true, style_words: ['warm'] }, fetchImpl: f, styleSweepDebounceMs: 50 });
                    await new Promise(r => setTimeout(r, 30));
                    const chk = document.getElementById('aspfpIncludeHumanCheckbox');
                    const chkEnabled = Boolean(chk && !chk.disabled);
                    if (chk) { chk.checked = true; chk.dispatchEvent(new Event('change')); }
                    const inp = document.getElementById('aspfpStyleInput');
                    inp.value = 'editorial';
                    document.getElementById('aspfpStyleAddBtn').click();
                    await new Promise(r => setTimeout(r, 150));
                    const sweepCalls = window.__autoCalls.filter(c => c.url.includes('/regenerate-all'));
                    const humanCalls = window.__autoCalls.filter(c => c.url.includes('/human/avatar/regenerate'));
                    return {
                        chkEnabled,
                        sweepCount: sweepCalls.length,
                        onlyStale: Boolean(sweepCalls[0] && sweepCalls[0].body && sweepCalls[0].body.only_stale_style === true),
                        humanCallsCount: humanCalls.length,
                        humanStyles: humanCalls[0] && humanCalls[0].body ? humanCalls[0].body.style_words : [],
                        epfpUserImg: Boolean(document.querySelector('.epfp-user-avatar img.aspfp-user-img')),
                        tdUserImg: Boolean(document.querySelector('.td-user-avatar img.aspfp-user-img')),
                    };
                }""")
                self.assertTrue(auto_res["chkEnabled"])
                self.assertEqual(auto_res["sweepCount"], 1)
                self.assertTrue(auto_res["onlyStale"])
                self.assertEqual(auto_res["humanCallsCount"], 1)
                self.assertEqual(auto_res["humanStyles"], ["warm", "editorial"])
                self.assertTrue(auto_res["epfpUserImg"])
                self.assertTrue(auto_res["tdUserImg"])

                # 4. Auto-PFP OFF + style word change shows prominent banner button instead of auto-running
                off_res = page.evaluate("""async () => {
                    window.__offCalls = [];
                    const roster = [{ handle: 'wolfe', name: 'Wolfe' }];
                    const f = function(url, opts) {
                        const method = (opts && opts.method) || 'GET';
                        const body = (opts && opts.body) ? JSON.parse(opts.body) : null;
                        window.__offCalls.push({ url, method, body });
                        if (url.includes('/api/alphas/avatar-config') && method === 'PATCH') {
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, config: { alpha_auto_pfp_enabled: false, style_words: body.style_words, stale_style_count: 1, stale_style_handles: ['wolfe'] } }) });
                        }
                        if (url.includes('/api/alphas/avatars/regenerate-all')) {
                            return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, generated: [{ handle: 'wolfe', meta: { style_words: body.style_words } }], skipped: [], errors: [], failed: [], processed_handles: ['wolfe'], total_targets: 1, remaining: 0 }) });
                        }
                        return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ ok: false }) });
                    };
                    window.WolfeDenAlphaSelfPfp.reset();
                    window.WolfeDenAlphaSelfPfp.init({ doc: document, win: window, alphas: roster, config: { alpha_auto_pfp_enabled: false, style_words: [] }, fetchImpl: f, skipFetch: true, styleSweepDebounceMs: 30 });
                    const inp = document.getElementById('aspfpStyleInput');
                    inp.value = 'painterly';
                    document.getElementById('aspfpStyleAddBtn').click();
                    await new Promise(r => setTimeout(r, 90));
                    const bannerBtn = document.getElementById('aspfpStyleRegenBtn');
                    const bannerText = bannerBtn ? bannerBtn.innerText : '';
                    const autoSweepsBeforeClick = window.__offCalls.filter(c => c.url.includes('/regenerate-all')).length;
                    if (bannerBtn) bannerBtn.click();
                    await new Promise(r => setTimeout(r, 50));
                    const sweepsAfterClick = window.__offCalls.filter(c => c.url.includes('/regenerate-all'));
                    return {
                        bannerVisible: Boolean(bannerBtn),
                        bannerText,
                        autoSweepsBeforeClick,
                        sweepsAfterClick: sweepsAfterClick.length,
                        clickedOnlyStale: Boolean(sweepsAfterClick[0] && sweepsAfterClick[0].body && sweepsAfterClick[0].body.only_stale_style === true),
                    };
                }""")
                self.assertTrue(off_res["bannerVisible"])
                self.assertIn("Style words updated", off_res["bannerText"])
                self.assertEqual(off_res["autoSweepsBeforeClick"], 0)
                self.assertEqual(off_res["sweepsAfterClick"], 1)
                self.assertTrue(off_res["clickedOnlyStale"])
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
