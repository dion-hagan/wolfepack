#!/usr/bin/env python3
"""Hermetic unit, HTTP, isolation, and Node JS tests for realtime provider quotas (Bead wp-15p).

Covers:
1. Antigravity / Gemini live quota (`agy usage --json`): envelope parsing,
   `remaining_fraction` -> `used_pct`/`remaining_pct` conversion, 5h/weekly &
   secondary model-group extraction, 60s TTL cache, `force=True`, poll throttle,
   auth-required & rate-limit backoff, atomic snapshot persistence, stale cache
   fallback, and honest unavailable remediation (zero fabricated estimates).
2. Codex / GPT live quota (`wham/usage` OAuth + local rollout JSONL fallback):
   dual-window (Plus/Pro 5h+7d) and single-window (Free 30d) parsing, strict
   PII/token redaction in return dicts and persisted snapshots, live OAuth
   headers, expired-JWT zero-network short-circuit, HTTP 401/403 & HTTP 429
   `Retry-After` backoff, rollout JSONL `token_count` `rate_limits` Tier-2
   fallback (fresh vs stale), Tier-3 persisted 30d-only Free snapshot loading,
   API-key-only and unauthenticated Tier-4 unavailable responses.
3. Integration & HTTP routes: `_compute_platform_cloud_usage` live wiring &
   calibration boundaries, hermetic `127.0.0.1:0` HTTP checks for `/api/usage`,
   `/api/spend-guard`, `/api/spend-guard?force=1`, `/api/spend-guard/refresh`,
   `/api/config`, demo mode, and Standing Rule #7 sandbox/zero-network guards.
4. Frontend UI (`packages/wolfeden/index.html`): `node --check` on every inline
   `<script>` block, DOM element presence, Node-executed tests for
   `window._wolfedenQuotaHelpers` (Live/Stale/Unavailable badges, Antigravity
   subgroups, Codex Free `30d Limit`, XSS escaping) and
   `window._wolfedenCloudMeterHelpers` (live Antigravity meter & null-reset
   epoch-0 guard).
"""
from __future__ import annotations

import base64
import contextlib
import datetime
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import (  # noqa: E402
    REAL_CLAUDE_DIR,
    REAL_CODEX_DIR,
    REAL_GEMINI_DIR,
    REAL_WOLFE_DIR,
    install_test_sandbox,
    is_under_live_home_state,
)

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import demo_data as _demo_data  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

_NOW_DT = datetime.datetime(2026, 12, 20, 3, 30, 0, tzinfo=datetime.timezone.utc)
_NOW_EPOCH = _NOW_DT.timestamp()


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _make_jwt(claims: dict) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode("utf-8")).rstrip(b"=").decode("ascii")
    pay = base64.urlsafe_b64encode(json.dumps(claims).encode("utf-8")).rstrip(b"=").decode("ascii")
    return f"{hdr}.{pay}.synthetic_sig"


def _reset_quota_caches() -> None:
    _server._invalidate_spend_guard_cache()
    with _server._ANTIGRAVITY_QUOTA_LOCK:
        _server._ANTIGRAVITY_QUOTA_CACHE.update({"ts": 0.0, "data": None, "attempt_ts": 0.0, "backoff_until": 0.0})
    with _server._CODEX_QUOTA_LOCK:
        _server._CODEX_QUOTA_CACHE.update({"ts": 0.0, "data": None, "oauth_attempt_ts": 0.0, "backoff_until": 0.0})
    with _server._CLAUDE_QUOTA_LOCK:
        _server._CLAUDE_QUOTA_CACHE.update({"ts": 0.0, "data": None, "oauth_attempt_ts": 0.0})


class _FakeHTTPResponse:
    def __init__(self, payload: dict, status: int = 200):
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


_SAMPLE_AGY_ENVELOPE = {
    "conversation_id": "",
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "description": "Within each group, models share a weekly limit and a 5-hour limit.",
            "groups": [
                {
                    "name": "Gemini Models",
                    "description": "Gemini Neon, Carbon, Helium, Hydrogen",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.7078166604042053,
                            "reset_time": "2026-12-24T01:21:03Z",
                        },
                        {
                            "id": "gemini-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 0.9869466423988342,
                            "reset_time": "2026-12-20T07:58:17Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "description": "Third-party models",
                    "buckets": [
                        {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 1},
                        {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 1},
                    ],
                },
            ],
        },
    },
}


# ---------------------------------------------------------------------------
# 1. Antigravity / Gemini realtime quota
# ---------------------------------------------------------------------------


class TestAntigravityRealtimeQuota(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.snap_path = self.root / "wolfeden-antigravity-quota.json"
        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_ANTIGRAVITY_QUOTA_PATH", self.snap_path))
        self._stack.enter_context(mock.patch.object(_server, "_AGY_USAGE_SUBPROCESS_ENABLED", True))
        _reset_quota_caches()

    def tearDown(self) -> None:
        _reset_quota_caches()
        self._stack.close()
        self._tmp.cleanup()

    def test_parse_full_agy_usage_envelope(self) -> None:
        parsed = _server._parse_antigravity_usage_payload(_SAMPLE_AGY_ENVELOPE)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["seven_day_pct"], 29.2)
        self.assertEqual(parsed["seven_day_remaining_pct"], 70.8)
        self.assertEqual(parsed["seven_day_resets_at"], "2026-12-24T01:21:03Z")
        self.assertEqual(parsed["five_hour_pct"], 1.3)
        self.assertEqual(parsed["five_hour_remaining_pct"], 98.7)
        self.assertEqual(parsed["five_hour_resets_at"], "2026-12-20T07:58:17Z")
        self.assertEqual(len(parsed["groups"]), 2)
        self.assertEqual(parsed["groups"][1]["name"], "Claude and GPT models")
        self.assertEqual(parsed["groups"][1]["buckets"][0]["used_pct"], 0.0)
        self.assertEqual(parsed["groups"][1]["buckets"][0]["remaining_pct"], 100.0)

    def test_parse_rejects_error_status_and_clamps_bounds(self) -> None:
        self.assertIsNone(_server._parse_antigravity_usage_payload({"status": "ERROR", "command": {"data": {"groups": []}}}))
        self.assertIsNone(_server._parse_antigravity_usage_payload({"groups": [{"name": "Gemini", "buckets": []}]}))
        clamped = _server._parse_antigravity_usage_payload({
            "groups": [{
                "name": "Gemini Models",
                "buckets": [
                    {"id": "gemini-5h", "window": "5h", "remaining_fraction": -0.25},
                    {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 1.5},
                ],
            }]
        })
        self.assertEqual(clamped["five_hour_pct"], 100.0)
        self.assertEqual(clamped["five_hour_remaining_pct"], 0.0)
        self.assertEqual(clamped["seven_day_pct"], 0.0)
        self.assertEqual(clamped["seven_day_remaining_pct"], 100.0)

    def test_live_fetch_persists_snapshot_and_honors_cache_ttl_and_force(self) -> None:
        cli_mock = mock.Mock(return_value=(0, json.dumps(_SAMPLE_AGY_ENVELOPE), ""))
        with mock.patch.object(_providers, "_find_agy_bin", return_value="/fake/agy"), \
             mock.patch.object(_server, "_run_agy_usage_cli", cli_mock):
            q1 = _server._fetch_antigravity_quota(now_epoch=_NOW_EPOCH)
            self.assertTrue(q1["live_available"])
            self.assertFalse(q1["is_stale"])
            self.assertEqual(q1["source"], "agy_cli")
            self.assertEqual(q1["source_label"], "Antigravity Live (agy CLI)")
            self.assertEqual(q1["five_hour_pct"], 1.3)
            self.assertEqual(q1["seven_day_pct"], 29.2)
            self.assertIsNone(q1["error"])
            self.assertIsNotNone(q1["fetched_at"])
            self.assertTrue(self.snap_path.is_file())
            self.assertEqual(cli_mock.call_count, 1)

            # Within 60s TTL -> in-memory cache hit, CLI not called again.
            q2 = _server._fetch_antigravity_quota(now_epoch=_NOW_EPOCH + 30.0)
            self.assertEqual(q2["seven_day_pct"], 29.2)
            self.assertEqual(cli_mock.call_count, 1)

            # Force bypasses cache & poll throttle.
            q3 = _server._fetch_antigravity_quota(force=True, now_epoch=_NOW_EPOCH + 35.0)
            self.assertTrue(q3["live_available"])
            self.assertEqual(cli_mock.call_count, 2)

    def test_auth_failure_without_snapshot_and_backoff(self) -> None:
        cli_mock = mock.Mock(return_value=(1, "", "Error: not signed in; run agy login"))
        with mock.patch.object(_providers, "_find_agy_bin", return_value="/fake/agy"), \
             mock.patch.object(_server, "_run_agy_usage_cli", cli_mock):
            q1 = _server._fetch_antigravity_quota(now_epoch=_NOW_EPOCH)
            self.assertFalse(q1["live_available"])
            self.assertTrue(q1["auth_expired"])
            self.assertEqual(q1["source"], "unavailable")
            self.assertEqual(q1["error"], "auth_required")
            self.assertIsNone(q1["five_hour_pct"])
            self.assertIsNone(q1["seven_day_pct"])
            self.assertIn("agy login", q1["hint"])
            self.assertEqual(cli_mock.call_count, 1)

            # After cache TTL expires (70s) but still inside 300s backoff -> CLI skipped.
            q2 = _server._fetch_antigravity_quota(now_epoch=_NOW_EPOCH + 70.0)
            self.assertFalse(q2["live_available"])
            self.assertEqual(cli_mock.call_count, 1)

    def test_rate_limit_with_prior_snapshot_returns_stale_cache(self) -> None:
        ok_cli = mock.Mock(return_value=(0, json.dumps(_SAMPLE_AGY_ENVELOPE), ""))
        rl_cli = mock.Mock(return_value=(1, "", "HTTP 429 RESOURCE_EXHAUSTED"))
        with mock.patch.object(_providers, "_find_agy_bin", return_value="/fake/agy"), \
             mock.patch.object(_server, "_run_agy_usage_cli", ok_cli):
            _server._fetch_antigravity_quota(now_epoch=_NOW_EPOCH)
        with mock.patch.object(_providers, "_find_agy_bin", return_value="/fake/agy"), \
             mock.patch.object(_server, "_run_agy_usage_cli", rl_cli):
            q_stale = _server._fetch_antigravity_quota(now_epoch=_NOW_EPOCH + 180.0)
            self.assertFalse(q_stale["live_available"])
            self.assertTrue(q_stale["is_stale"])
            self.assertEqual(q_stale["source"], "agy_cli_cache")
            self.assertEqual(q_stale["error"], "rate_limited")
            self.assertEqual(q_stale["seven_day_pct"], 29.2)
            self.assertEqual(q_stale["five_hour_pct"], 1.3)
            self.assertIn("rate-limited", q_stale["hint"].lower())

    def test_missing_cli_returns_honest_unavailable_never_estimates(self) -> None:
        with mock.patch.object(_providers, "_find_agy_bin", return_value=None):
            q = _server._fetch_antigravity_quota(now_epoch=_NOW_EPOCH)
            self.assertFalse(q["live_available"])
            self.assertEqual(q["source"], "unavailable")
            self.assertEqual(q["error"], "cli_missing")
            self.assertIsNone(q["five_hour_pct"])
            self.assertIsNone(q["seven_day_pct"])
            self.assertIn("agy", q["hint"])


# ---------------------------------------------------------------------------
# 2. Codex / GPT realtime quota
# ---------------------------------------------------------------------------


class TestCodexRealtimeQuota(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.snap_path = self.root / "wolfeden-codex-quota.json"
        self.auth_path = self.root / "auth.json"
        self.sessions_dir = self.root / "sessions"
        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CODEX_QUOTA_PATH", self.snap_path))
        self._stack.enter_context(mock.patch.object(_server, "CODEX_AUTH_PATH", self.auth_path))
        self._stack.enter_context(mock.patch.object(_server, "CODEX_SESSIONS_DIR", self.sessions_dir))
        _reset_quota_caches()

    def tearDown(self) -> None:
        _reset_quota_caches()
        self._stack.close()
        self._tmp.cleanup()

    def test_parse_plus_dual_window_and_free_30d_single_window(self) -> None:
        plus_payload = {
            "user_id": "secret-user-123",
            "account_id": "secret-acct-456",
            "email": "private@example.com",
            "plan_type": "plus",
            "rate_limit": {
                "allowed": True,
                "limit_reached": False,
                "primary_window": {
                    "used_percent": 24.5,
                    "limit_window_seconds": 18000,
                    "reset_at": 1797753600,
                },
                "secondary_window": {
                    "used_percent": 61.0,
                    "limit_window_seconds": 604800,
                    "reset_at": 1798272000,
                },
            },
            "credits": {"has_credits": True, "unlimited": False, "overage_limit_reached": False, "balance": 14.5},
        }
        p_plus = _server._parse_codex_usage_payload(plus_payload, now_epoch=_NOW_EPOCH)
        self.assertEqual(p_plus["plan_type"], "plus")
        self.assertEqual(p_plus["five_hour_pct"], 24.5)
        self.assertEqual(p_plus["seven_day_pct"], 61.0)
        self.assertEqual(p_plus["primary_window"]["window_label"], "5h")
        self.assertEqual(p_plus["secondary_window"]["window_label"], "7d")
        self.assertIsNotNone(p_plus["five_hour_resets_at"])
        self.assertIsNotNone(p_plus["seven_day_resets_at"])
        self.assertEqual(p_plus["credits"]["balance"], 14.5)
        # PII must never survive parsing.
        dumped = json.dumps(p_plus)
        for forbidden in ("secret-user-123", "secret-acct-456", "private@example.com"):
            self.assertNotIn(forbidden, dumped)

        # Free plan (matches real machine audit): single 30-day window.
        free_payload = {
            "plan_type": "free",
            "rate_limit": {
                "allowed": True,
                "limit_reached": False,
                "primary_window": {
                    "used_percent": 0,
                    "limit_window_seconds": 2592000,
                    "reset_after_seconds": 2592000,
                    "reset_at": 1800329221,
                },
                "secondary_window": None,
            },
        }
        p_free = _server._parse_codex_usage_payload(free_payload, now_epoch=_NOW_EPOCH)
        self.assertEqual(p_free["plan_type"], "free")
        self.assertIsNone(p_free["five_hour_pct"])
        self.assertIsNone(p_free["seven_day_pct"])
        self.assertEqual(p_free["primary_window"]["window_label"], "30d")
        self.assertEqual(p_free["primary_window"]["used_pct"], 0.0)

    def test_live_oauth_headers_snapshot_redaction_and_cache(self) -> None:
        tok = _make_jwt({"exp": int(_NOW_EPOCH) + 3600, "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"}})
        _write_json(self.auth_path, {
            "auth_mode": "chatgpt",
            "tokens": {"access_token": tok, "refresh_token": "rt_secret_999", "account_id": "acct_secret_777"},
        })
        resp_body = {
            "user_id": "usr_secret",
            "account_id": "acct_secret_777",
            "email": "owner@example.com",
            "plan_type": "plus",
            "rate_limit": {
                "allowed": True,
                "limit_reached": False,
                "primary_window": {"used_percent": 15.0, "limit_window_seconds": 18000, "reset_at": int(_NOW_EPOCH) + 7200},
                "secondary_window": {"used_percent": 42.0, "limit_window_seconds": 604800, "reset_at": int(_NOW_EPOCH) + 86400},
            },
        }
        seen_reqs = []

        def fake_urlopen(req, timeout=None):
            seen_reqs.append(req)
            return _FakeHTTPResponse(resp_body, status=200)

        with mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            q1 = _server._fetch_codex_quota(now_epoch=_NOW_EPOCH)
            self.assertTrue(q1["live_available"])
            self.assertEqual(q1["source"], "codex_oauth")
            self.assertEqual(q1["source_label"], "Codex Live (OAuth)")
            self.assertEqual(q1["five_hour_pct"], 15.0)
            self.assertEqual(q1["seven_day_pct"], 42.0)
            self.assertEqual(len(seen_reqs), 1)
            self.assertEqual(seen_reqs[0].get_header("Authorization"), "Bearer " + tok)
            self.assertEqual(seen_reqs[0].get_header("Chatgpt-account-id"), "acct_secret_777")

            # Verify zero secrets or PII in return dict AND persisted snapshot.
            self.assertTrue(self.snap_path.is_file())
            snap_txt = self.snap_path.read_text(encoding="utf-8")
            ret_txt = json.dumps(q1)
            for secret in (tok, "rt_secret_999", "acct_secret_777", "usr_secret", "owner@example.com"):
                self.assertNotIn(secret, snap_txt)
                self.assertNotIn(secret, ret_txt)

            # 60s cache hit -> no second HTTP request; force=True bypasses.
            _server._fetch_codex_quota(now_epoch=_NOW_EPOCH + 30.0)
            self.assertEqual(len(seen_reqs), 1)
            _server._fetch_codex_quota(force=True, now_epoch=_NOW_EPOCH + 35.0)
            self.assertEqual(len(seen_reqs), 2)

    def test_expired_jwt_skips_network_call(self) -> None:
        expired_tok = _make_jwt({"exp": int(_NOW_EPOCH) - 600, "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"}})
        _write_json(self.auth_path, {"auth_mode": "chatgpt", "tokens": {"access_token": expired_tok}})
        urlopen_mock = mock.Mock()
        with mock.patch.object(urllib.request, "urlopen", urlopen_mock):
            q = _server._fetch_codex_quota(now_epoch=_NOW_EPOCH)
            urlopen_mock.assert_not_called()
            self.assertFalse(q["live_available"])
            self.assertTrue(q["oauth_expired"])
            self.assertEqual(q["error"], "auth_expired")
            self.assertIsNone(q["five_hour_pct"])
            self.assertIsNone(q["seven_day_pct"])
            self.assertIn("codex login", q["hint"])

    def test_http_401_and_429_retry_after_backoff(self) -> None:
        tok = _make_jwt({"exp": int(_NOW_EPOCH) + 3600})
        _write_json(self.auth_path, {"auth_mode": "chatgpt", "tokens": {"access_token": tok}})

        err_401 = urllib.error.HTTPError(_server.CODEX_USAGE_API_URL, 401, "Unauthorized", {}, io.BytesIO(b""))
        with mock.patch.object(urllib.request, "urlopen", side_effect=err_401):
            q401 = _server._fetch_codex_quota(now_epoch=_NOW_EPOCH)
            self.assertFalse(q401["live_available"])
            self.assertTrue(q401["oauth_expired"])
            self.assertEqual(q401["error"], "auth_expired")

        _reset_quota_caches()
        err_429 = urllib.error.HTTPError(
            _server.CODEX_USAGE_API_URL, 429, "Too Many Requests", {"Retry-After": "180"}, io.BytesIO(b"")
        )
        urlopen_mock = mock.Mock(side_effect=err_429)
        with mock.patch.object(urllib.request, "urlopen", urlopen_mock):
            q429 = _server._fetch_codex_quota(now_epoch=_NOW_EPOCH)
            self.assertEqual(q429["error"], "rate_limited")
            self.assertEqual(urlopen_mock.call_count, 1)
            with _server._CODEX_QUOTA_LOCK:
                self.assertEqual(_server._CODEX_QUOTA_CACHE["backoff_until"], _NOW_EPOCH + 180.0)
            # After 60s TTL but inside 180s Retry-After window -> no network call.
            _server._fetch_codex_quota(now_epoch=_NOW_EPOCH + 100.0)
            self.assertEqual(urlopen_mock.call_count, 1)

    def test_rollout_jsonl_session_fallback_fresh_and_stale(self) -> None:
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        rollout = self.sessions_dir / "2026" / "12" / "rollout-1.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        fresh_ts = _server._iso(_NOW_DT - datetime.timedelta(minutes=20))
        event = {
            "type": "event_msg",
            "timestamp": fresh_ts,
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "primary": {"used_percent": 33.0, "window_minutes": 300, "resets_at": int(_NOW_EPOCH) + 3600},
                    "secondary": {"used_percent": 52.0, "window_minutes": 10080, "resets_at": int(_NOW_EPOCH) + 86400},
                    "plan_type": "pro",
                },
            },
        }
        rollout.write_text(json.dumps(event) + "\n", encoding="utf-8", newline="\n")

        q_fresh = _server._fetch_codex_quota(now_epoch=_NOW_EPOCH)
        self.assertTrue(q_fresh["live_available"])
        self.assertFalse(q_fresh["is_stale"])
        self.assertEqual(q_fresh["source"], "codex_session")
        self.assertEqual(q_fresh["five_hour_pct"], 33.0)
        self.assertEqual(q_fresh["seven_day_pct"], 52.0)

        # 8 hours later (>6h session freshness, <24h max age) -> stale cache.
        _reset_quota_caches()
        q_stale = _server._fetch_codex_quota(now_epoch=_NOW_EPOCH + 8 * 3600.0)
        self.assertFalse(q_stale["live_available"])
        self.assertTrue(q_stale["is_stale"])
        self.assertEqual(q_stale["source"], "codex_session")
        self.assertEqual(q_stale["five_hour_pct"], 33.0)

    def test_persisted_free_30d_snapshot_loaded_on_tier3(self) -> None:
        snap_ts = _server._iso(_NOW_DT - datetime.timedelta(minutes=5))
        _write_json(self.snap_path, {
            "provider": "codex",
            "source": "codex_oauth",
            "plan_type": "free",
            "five_hour_pct": None,
            "five_hour_resets_at": None,
            "seven_day_pct": None,
            "seven_day_resets_at": None,
            "primary_window": {
                "used_pct": 12.0,
                "remaining_pct": 88.0,
                "window_seconds": 2592000,
                "window_label": "30d",
                "resets_at": "2027-01-19T00:00:00Z",
            },
            "secondary_window": None,
            "fetched_at": snap_ts,
            "updated_at": snap_ts,
        })
        q = _server._fetch_codex_quota(now_epoch=_NOW_EPOCH)
        self.assertTrue(q["live_available"])
        self.assertEqual(q["plan_type"], "free")
        self.assertIsNone(q["five_hour_pct"])
        self.assertIsNone(q["seven_day_pct"])
        self.assertEqual(q["primary_window"]["window_label"], "30d")
        self.assertEqual(q["primary_window"]["used_pct"], 12.0)

    def test_api_key_mode_and_unauthenticated_return_honest_unavailable(self) -> None:
        # Unauthenticated (no auth.json)
        q_none = _server._fetch_codex_quota(now_epoch=_NOW_EPOCH)
        self.assertFalse(q_none["live_available"])
        self.assertEqual(q_none["source"], "unavailable")
        self.assertEqual(q_none["error"], "not_authenticated")
        self.assertIsNone(q_none["five_hour_pct"])
        self.assertIsNone(q_none["seven_day_pct"])

        # API-key-only auth.json
        _reset_quota_caches()
        _write_json(self.auth_path, {"auth_mode": "api_key", "OPENAI_API_KEY": "sk-test-only", "tokens": {}})
        q_key = _server._fetch_codex_quota(now_epoch=_NOW_EPOCH)
        self.assertFalse(q_key["live_available"])
        self.assertEqual(q_key["error"], "api_key_mode")
        self.assertIsNone(q_key["five_hour_pct"])
        self.assertIsNone(q_key["seven_day_pct"])
        self.assertIn("API key", q_key["hint"])


# ---------------------------------------------------------------------------
# 3. Integration, HTTP routes, and Standing Rule #7 isolation
# ---------------------------------------------------------------------------


class TestProviderQuotaIntegrationAndHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.pdir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(self.alphas_path, {"alphas": []})
        _write_json(self.profiles_path, {"profiles": [{"id": "claude", "name": "Claude", "slots": {}}]})

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_TASKS_PATH", self.root / "tasks.json"))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_ANTIGRAVITY_QUOTA_PATH", self.root / "agy-q.json"))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CODEX_QUOTA_PATH", self.root / "codex-q.json"))
        self._stack.enter_context(mock.patch.object(_server, "CODEX_AUTH_PATH", self.root / "codex-auth.json"))
        self._stack.enter_context(mock.patch.object(_server, "CODEX_SESSIONS_DIR", self.root / "codex-sessions"))
        self._stack.enter_context(mock.patch.object(_server, "_AGY_USAGE_SUBPROCESS_ENABLED", False))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        self._stack.enter_context(mock.patch.object(_server, "_query_ccr_usage", lambda *a, **kw: None))
        self._stack.enter_context(mock.patch.object(_server, "_query_ccr_daily_usage", lambda *a, **kw: None))
        self._stack.enter_context(mock.patch.object(
            _server, "_fetch_claude_code_quota", lambda *a, **kw: {
                "source": "claude_oauth",
                "source_label": "Claude Code Live (OAuth)",
                "live_available": True,
                "is_stale": False,
                "five_hour_pct": 11.0,
                "five_hour_resets_at": "2026-12-20T08:00:00Z",
                "seven_day_pct": 32.0,
                "seven_day_resets_at": "2026-12-24T00:00:00Z",
                "updated_at": "2026-12-20T03:30:00Z",
            }
        ))
        agy_store = getattr(_server, "_agy_store", None)
        if agy_store is not None and hasattr(agy_store, "list_antigravity_sessions"):
            self._stack.enter_context(mock.patch.object(agy_store, "list_antigravity_sessions", lambda *a, **kw: []))

        _reset_quota_caches()
        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.base_url = "http://127.0.0.1:%d" % self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            _reset_quota_caches()
            self._stack.close()
            self._tmp.cleanup()

    def _req(self, method: str, path: str, body=None):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        # wp-h9q.2 fail-closed auth (pre-existing on main): :4100 write routes
        # require the human session token, same precedent as a874312.
        headers[_server.HUMAN_SESSION_HEADER] = _server.get_human_session_token()
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})

    def test_cloud_usage_live_antigravity_calibrates_and_codex_30d_does_not(self) -> None:
        usage_7d = {
            "summary": {},
            "by_model": [
                {"model": "antigravity-pro", "family": "antigravity", "is_local": False, "est_cost_usd": 146.0},
                {"model": "codex-gpt", "family": "codex", "is_local": False, "est_cost_usd": 50.0},
            ],
        }
        pqs = {
            "antigravity": {
                "live_available": True,
                "source": "agy_cli",
                "source_label": "Antigravity Live (agy CLI)",
                "five_hour_pct": 1.3,
                "five_hour_resets_at": "2026-12-20T07:58:17Z",
                "seven_day_pct": 29.2,
                "seven_day_resets_at": "2026-12-24T01:21:03Z",
            },
            "codex": {
                "live_available": True,
                "source": "codex_oauth",
                "source_label": "Codex Live (OAuth)",
                "plan_type": "free",
                "five_hour_pct": None,
                "seven_day_pct": None,
                "primary_window": {
                    "used_pct": 25.0,
                    "remaining_pct": 75.0,
                    "window_seconds": 2592000,
                    "window_label": "30d",
                    "resets_at": "2027-01-19T00:00:00Z",
                },
            },
        }
        cu = _server._compute_platform_cloud_usage(
            usage_24h=None, usage_7d=usage_7d, quota=None, cfg={}, now_epoch=_NOW_EPOCH, provider_quotas=pqs
        )
        agy = cu["antigravity"]
        self.assertTrue(agy["is_live"])
        self.assertEqual(agy["total_weekly_pct"], 29.2)
        self.assertEqual(agy["five_hour_pct"], 1.3)
        self.assertEqual(agy["resets_at"], "2026-12-24T01:21:03Z")
        self.assertTrue(agy["weekly_limit_calibrated"])
        self.assertEqual(agy["weekly_limit_usd"], 500.0)

        cdx = cu["codex"]
        self.assertTrue(cdx["is_live"])
        self.assertEqual(cdx["total_weekly_pct"], 25.0)
        self.assertEqual(cdx["window_label"], "30d")
        self.assertFalse(cdx["weekly_limit_calibrated"])
        self.assertEqual(cdx["weekly_limit_usd"], 250.0)

    def test_http_usage_spend_guard_refresh_and_config_expose_provider_quotas(self) -> None:
        agy_live = {
            "provider": "antigravity",
            "source": "agy_cli",
            "source_label": "Antigravity Live (agy CLI)",
            "live_available": True,
            "is_stale": False,
            "five_hour_pct": 1.3,
            "five_hour_remaining_pct": 98.7,
            "five_hour_resets_at": "2026-12-20T07:58:17Z",
            "seven_day_pct": 29.2,
            "seven_day_remaining_pct": 70.8,
            "seven_day_resets_at": "2026-12-24T01:21:03Z",
            "groups": [],
            "error": None,
            "hint": "",
        }
        codex_live = {
            "provider": "codex",
            "source": "codex_oauth",
            "source_label": "Codex Live (OAuth)",
            "live_available": True,
            "is_stale": False,
            "five_hour_pct": 9.0,
            "five_hour_resets_at": "2026-12-20T08:00:00Z",
            "seven_day_pct": 21.0,
            "seven_day_resets_at": "2026-12-25T00:00:00Z",
            "plan_type": "plus",
            "error": None,
            "hint": "",
        }
        agy_mock = mock.Mock(return_value=agy_live)
        cdx_mock = mock.Mock(return_value=codex_live)
        with mock.patch.object(_server, "_fetch_antigravity_quota", agy_mock), \
             mock.patch.object(_server, "_fetch_codex_quota", cdx_mock):
            st, usage = self._req("GET", "/api/usage?window=7d")
            self.assertEqual(st, 200)
            self.assertIn("provider_quotas", usage)
            self.assertEqual(usage["provider_quotas"]["antigravity"]["seven_day_pct"], 29.2)
            self.assertEqual(usage["provider_quotas"]["codex"]["seven_day_pct"], 21.0)

            st, sg = self._req("GET", "/api/spend-guard")
            self.assertEqual(st, 200)
            self.assertIn("provider_quotas", sg)
            self.assertTrue(sg["cloud_usage"]["antigravity"]["is_live"])
            self.assertTrue(sg["cloud_usage"]["codex"]["is_live"])

            before_calls = agy_mock.call_count
            st, sg_f = self._req("GET", "/api/spend-guard?force=1")
            self.assertEqual(st, 200)
            self.assertGreater(agy_mock.call_count, before_calls)
            self.assertEqual(sg_f["provider_quotas"]["antigravity"]["source"], "agy_cli")

            st, ref = self._req("POST", "/api/spend-guard/refresh", {})
            self.assertEqual(st, 200)
            self.assertTrue(ref["ok"])
            self.assertIn("provider_quotas", ref["spend_guard"])

            st, cfg = self._req("GET", "/api/config")
            self.assertEqual(st, 200)
            self.assertIn("provider_quotas", cfg["spend_guard"])

    def test_demo_mode_serves_synthetic_provider_quotas(self) -> None:
        with mock.patch.object(_server, "DEMO_MODE", True):
            st1, u = self._req("GET", "/api/usage?window=7d")
            self.assertEqual(st1, 200)
            self.assertIn("provider_quotas", u)
            self.assertEqual(set(u["provider_quotas"].keys()), {"claude", "antigravity", "codex"})

            st2, sg = self._req("GET", "/api/spend-guard")
            self.assertEqual(st2, 200)
            self.assertIn("provider_quotas", sg)
            self.assertTrue(sg["provider_quotas"]["antigravity"]["live_available"])
            self.assertTrue(sg["provider_quotas"]["codex"]["live_available"])

    def test_standing_rule_7_isolation_and_zero_live_calls(self) -> None:
        # Outside per-test overrides, module-level sandboxed paths must never point at live home dirs.
        self._stack.close()
        try:
            for attr in (
                "WOLFEDEN_ANTIGRAVITY_QUOTA_PATH",
                "WOLFEDEN_CODEX_QUOTA_PATH",
                "CODEX_AUTH_PATH",
                "CODEX_SESSIONS_DIR",
            ):
                p = getattr(_server, attr)
                self.assertFalse(is_under_live_home_state(p), f"{attr}={p} leaked into live home state")
                for live_dir in (REAL_CLAUDE_DIR, REAL_GEMINI_DIR, REAL_CODEX_DIR, REAL_WOLFE_DIR):
                    self.assertNotIn(live_dir, pathlib.Path(p).resolve().parents)
            self.assertFalse(_server._AGY_USAGE_SUBPROCESS_ENABLED)

            _reset_quota_caches()
            with mock.patch.object(urllib.request, "urlopen") as net_mock, \
                 mock.patch.object(subprocess, "run") as proc_mock:
                agy_q = _server._fetch_antigravity_quota(now_epoch=_NOW_EPOCH)
                cdx_q = _server._fetch_codex_quota(now_epoch=_NOW_EPOCH)
                net_mock.assert_not_called()
                proc_mock.assert_not_called()
                self.assertFalse(agy_q["live_available"])
                self.assertFalse(cdx_q["live_available"])
        finally:
            self._stack = contextlib.ExitStack()


# ---------------------------------------------------------------------------
# 4. Frontend UI static & Node-executed unit tests
# ---------------------------------------------------------------------------


class TestProviderQuotaFrontendUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.node_bin = shutil.which("node")

    def test_inline_scripts_pass_node_check(self) -> None:
        if not self.node_bin:
            self.skipTest("node not available on PATH")
        blocks = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertGreaterEqual(len(blocks), 1)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            for idx, src in enumerate(blocks):
                js_path = pathlib.Path(tmp) / f"block_{idx}.js"
                js_path.write_text(src, encoding="utf-8", newline="\n")
                proc = subprocess.run([self.node_bin, "--check", str(js_path)], capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, msg=f"script block {idx} syntax error: {proc.stderr}")

    def test_required_dom_elements_exist(self) -> None:
        for dom_id in (
            'id="providerQuotaCard"',
            'id="usageProviderQuotaGrid"',
            'id="usageRefreshQuotaBtn"',
            'id="settingsProviderQuotaGrid"',
        ):
            self.assertIn(dom_id, self.html)

    def test_node_provider_quota_renderer_and_cloud_meter_helpers(self) -> None:
        if not self.node_bin:
            self.skipTest("node not available on PATH")

        # Extract the pure helper slices directly from index.html so we test real code.
        def _slice_fn(start_marker: str, end_marker: str) -> str:
            i = self.html.index(start_marker)
            j = self.html.index(end_marker, i)
            return self.html[i:j]

        esc_fn = _slice_fn("  function esc(", "  function toText(")
        rel_fn = _slice_fn("  function relTime(", "  function fmtClock(")
        cloud_fns = _slice_fn("  function fmtCloudPct(", "  function renderHeaderCloudMeter(")
        pq_fns = _slice_fn("  function fmtQuotaReset(", "  function renderSpendGuard(")

        harness = "\n".join([
            "const assert = require('assert');",
            "const window = {};",
            esc_fn,
            rel_fn,
            cloud_fns,
            pq_fns,
            r"""
const renderCard = window._wolfedenQuotaHelpers.renderProviderQuotaCardHtml;
const computeMeter = window._wolfedenCloudMeterHelpers.computeCloudMeterModel;

// 1. Live Antigravity card with secondary model group
const agyHtml = renderCard('antigravity', {
  provider: 'antigravity',
  source: 'agy_cli',
  source_label: 'Antigravity Live (agy CLI)',
  live_available: true,
  is_stale: false,
  five_hour_pct: 1.3,
  five_hour_remaining_pct: 98.7,
  five_hour_resets_at: new Date(Date.now() + 3600000).toISOString(),
  seven_day_pct: 29.2,
  seven_day_remaining_pct: 70.8,
  seven_day_resets_at: new Date(Date.now() + 86400000).toISOString(),
  groups: [
    { name: 'Gemini Models', buckets: [{ window: 'weekly', used_pct: 29.2, remaining_pct: 70.8 }] },
    { name: 'Claude and GPT models', buckets: [{ window: 'weekly', used_pct: 0.0, remaining_pct: 100.0 }] },
  ],
  fetched_at: new Date().toISOString(),
});
assert(agyHtml.includes('pq-status live'), 'Antigravity should render Live badge');
assert(agyHtml.includes('1.3% used (98.7% left)'), 'Antigravity 5h remaining% missing');
assert(agyHtml.includes('29.2% used (70.8% left)'), 'Antigravity weekly remaining% missing');
assert(agyHtml.includes('Claude and GPT models: 0% used (100% left)'), 'Secondary group missing');

// 2. Live Codex Free card renders 30d Limit (never mislabeled as 5h/7d)
const cdxFreeHtml = renderCard('codex', {
  provider: 'codex',
  source: 'codex_oauth',
  source_label: 'Codex Live (OAuth)',
  live_available: true,
  is_stale: false,
  plan_type: 'free',
  five_hour_pct: null,
  seven_day_pct: null,
  primary_window: { used_pct: 0.0, remaining_pct: 100.0, window_seconds: 2592000, window_label: '30d', resets_at: new Date(Date.now() + 864000000).toISOString() },
  secondary_window: null,
  fetched_at: new Date().toISOString(),
});
assert(cdxFreeHtml.includes('30d Limit'), 'Codex Free must render 30d Limit');
assert(!cdxFreeHtml.includes('5-Hour Limit'), 'Codex Free must not mislabel 30d as 5-Hour');
assert(!cdxFreeHtml.includes('7-Day Limit'), 'Codex Free must not mislabel 30d as 7-Day');

// 3. Unavailable card shows explicit status + XSS-escaped hint, zero fabricated % bars
const unavailHtml = renderCard('codex', {
  provider: 'codex',
  source: 'unavailable',
  source_label: '<img src=x onerror=alert(1)>',
  live_available: false,
  is_stale: true,
  plan_type: '<b>bad</b>',
  five_hour_pct: null,
  seven_day_pct: null,
  hint: 'Run <script>evil()</script> `codex login`',
});
assert(unavailHtml.includes('pq-status unavail'), 'Unavailable badge expected');
assert(unavailHtml.includes('Live quota unavailable'), 'Unavailable copy expected');
assert(!unavailHtml.includes('quota-bar-fill'), 'No fabricated progress bar when unavailable');
assert(!unavailHtml.includes('<script>evil()'), 'XSS in hint must be escaped');
assert(!unavailHtml.includes('<img src=x'), 'XSS in source_label must be escaped');

// 4. computeCloudMeterModel: live Antigravity has no "est." and null 5h reset has no Jan 1 epoch-0 bug
const meter = computeMeter(
  { stats: { cost_mode: 'plan', plan_platform: 'antigravity', weekly_limit_pct: 4.0 } },
  {
    cloud_usage: {
      antigravity: {
        total_weekly_pct: 29.2,
        is_live: true,
        source_label: 'Antigravity Live (agy CLI)',
        five_hour_pct: 1.3,
        five_hour_resets_at: null,
        window_label: '7d',
      },
    },
    provider_quotas: {
      antigravity: { live_available: true, five_hour_pct: 1.3, five_hour_resets_at: null },
    },
  },
  Date.UTC(2026, 11, 20, 3, 30, 0)
);
assert(meter.isLive === true, 'meter should be live');
assert(!meter.totalLabel.includes('est.'), 'live meter must not say est.');
assert(meter.title.includes('Antigravity weekly (Antigravity Live (agy CLI))'), '7d should label as weekly');
assert(meter.title.includes('5-hour limit: 1.3% used'), '5-hour limit line expected');
assert(!meter.title.includes('Jan 1'), 'null reset must not format epoch 0 (Jan 1)');

console.log('NODE_UI_OK');
""",
        ])
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            js_file = pathlib.Path(tmp) / "quota_ui_test.js"
            js_file.write_text(harness, encoding="utf-8", newline="\n")
            env = dict(os.environ)
            env["TZ"] = "UTC"
            proc = subprocess.run([self.node_bin, str(js_file)], capture_output=True, text=True, timeout=15, env=env)
            self.assertEqual(proc.returncode, 0, msg=f"Node UI tests failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertIn("NODE_UI_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
