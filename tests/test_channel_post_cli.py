#!/usr/bin/env python3
"""Hermetic tests for ``scripts/channel-post.py`` (wp-m2a.4 — Agent Channel CLI helper).

Everything runs against a fake stdlib ``http.server`` bound to ``127.0.0.1:0`` that
records every request and serves canned WolfeDen channel JSON; the CLI itself is
exercised through ``subprocess`` so exit codes, stdout and stderr are asserted
exactly as a shell user (or an agent piping output) would see them.

Hermeticity: no wolfeden import, no live ``:4100``, ambient ``WOLFEDEN_*`` env
vars are stripped and re-seeded per run, and the dead-port network test binds
then closes a loopback socket. LF, no BOM, stdlib + pytest only.
"""
from __future__ import annotations

import http.server
import json
import os
import pathlib
import socket
import subprocess
import sys
import threading
import urllib.parse

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "channel-post.py"
FAKE_TOKEN = "fake-thread-token-never-leak-9f3a"

CHANNELS = [
    {"id": "ch_init_wp_m2a", "slug": "init-wp-m2a", "kind": "initiative",
     "title": "Initiative: wp-m2a", "status": "active", "unread_count": 2},
    {"id": "ch_sys_general", "slug": "sys-general", "kind": "system",
     "title": "General", "status": "active", "unread_count": 0},
]


# ---------------------------------------------------------------------------
# Fake WolfeDen server
# ---------------------------------------------------------------------------


class _FakeWolfeDenHandler(http.server.BaseHTTPRequestHandler):
    """Serves canned ``/api/channels*`` responses and records every request."""

    def log_message(self, fmt, *args):  # silence per-request logging
        return

    def _record(self, method):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        entry = {
            "method": method,
            "path": self.path,
            "headers": {str(k).lower(): str(v) for k, v in self.headers.items()},
            "json": None,
        }
        if raw:
            try:
                entry["json"] = json.loads(raw.decode("utf-8"))
            except ValueError:
                entry["json"] = None
        self.server.requests.append(entry)
        return entry

    def _send_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._record("GET")
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/channels":
            self._send_json(200, {
                "ok": True,
                "project_id": "proj_fake",
                "channels": [dict(rec) for rec in CHANNELS],
                "unread_by_channel": {"ch_init_wp_m2a": 2, "ch_sys_general": 0},
            })
            return
        self._send_json(404, {"ok": False,
                              "error": f"unknown route: {parsed.path}",
                              "code": "not_found"})

    def do_POST(self):
        entry = self._record("POST")
        parsed = urllib.parse.urlparse(self.path)
        parts = [seg for seg in parsed.path.split("/") if seg]
        cid = parts[2] if len(parts) >= 3 else ""
        action = parts[3] if len(parts) >= 4 else ""
        if cid == "ch_gone":
            self._send_json(404, {"ok": False, "error": "unknown channel: ch_gone",
                                  "code": "channel_not_found"})
        elif cid == "ch_boom":
            self._send_json(500, {"ok": False, "error": "synthetic boom",
                                  "code": "internal_error"})
        elif cid == "ch_unauth":
            self._send_json(401, {"error": "Human session token or authenticated "
                                           "agent Bearer token required",
                                  "code": "human_auth_required"})
        elif len(parts) == 4 and action == "messages":
            payload = entry["json"] if isinstance(entry["json"], dict) else {}
            rec = next((c for c in CHANNELS if c["id"] == cid), None)
            message = {
                "id": "msg_fake_7",
                "seq": 7,
                "kind": payload.get("kind") or "note",
                "body": payload.get("body"),
                "thread_root_id": None,
                "reply_to_msg_id": payload.get("reply_to_msg_id"),
                "refs": payload.get("refs") or [],
                "meta": payload.get("meta") or {},
            }
            self._send_json(201, {
                "ok": True,
                "message": message,
                "wakes": [],
                "channel": {"id": cid, "slug": (rec or {}).get("slug")},
                "deduped": False,
            })
        elif len(parts) == 4 and action == "react":
            payload = entry["json"] if isinstance(entry["json"], dict) else {}
            self._send_json(200, {
                "ok": True,
                "msg_id": payload.get("msg_id"),
                "emoji": payload.get("emoji"),
                "added": True,
                "actors": ["th_fake"],
                "reactions": {},
            })
        else:
            self._send_json(404, {"ok": False, "error": "unknown route",
                                  "code": "not_found"})


@pytest.fixture()
def den():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeWolfeDenHandler)
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _url(server):
    return f"http://127.0.0.1:{server.server_address[1]}"


def _dead_url():
    """A loopback port that is bound only to grab it, then closed (ECONNREFUSED)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# CLI runner
# ---------------------------------------------------------------------------


def run_cli(url, *args, token=None, thread_id=None, project=None,
            stdin_text=None, extra_env=None):
    """Run the CLI in a subprocess with a sanitized WOLFEDEN_* environment."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("WOLFEDEN_")}
    env["PYTHONIOENCODING"] = "utf-8"
    if url is not None:
        env["WOLFEDEN_URL"] = url
    if token is not None:
        env["WOLFEDEN_THREAD_TOKEN"] = token
    if thread_id is not None:
        env["WOLFEDEN_THREAD_ID"] = thread_id
    if project is not None:
        env["WOLFEDEN_PROJECT_ID"] = project
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input=stdin_text if stdin_text is not None else "",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
        cwd=str(ROOT),
    )


def _requests(server, method=None):
    return [r for r in server.requests if method is None or r["method"] == method]


def _last_post(server):
    posts = _requests(server, "POST")
    assert posts, "expected the CLI to POST"
    return posts[-1]


# ---------------------------------------------------------------------------
# --dry-run
# ---------------------------------------------------------------------------


def test_dry_run_post_by_id_sends_no_http(den):
    url = _url(den)
    proc = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "Ship it",
                   "--kind", "milestone", "--dry-run", "--json")
    assert proc.returncode == 0
    assert den.requests == []  # zero HTTP of any kind for an id-based dry run
    out = json.loads(proc.stdout)
    assert out["dry_run"] is True
    assert out["method"] == "POST"
    assert out["url"] == f"{url}/api/channels/ch_init_wp_m2a/messages"
    assert out["payload"] == {
        "body": "Ship it",
        "kind": "note",
        "meta": {"semantic_kind": "milestone"},
        "no_wake": True,
    }


@pytest.mark.parametrize(
    "kind_arg,expected_kind,expected_semantic",
    [
        ("note", "note", None),
        ("handoff", "handoff", None),
        ("milestone", "note", "milestone"),
        ("decision", "note", "decision"),
        ("alert", "note", "alert"),
    ],
)
def test_dry_run_kind_mapping(den, kind_arg, expected_kind, expected_semantic):
    url = _url(den)
    proc = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "x",
                   "--kind", kind_arg, "--dry-run", "--json")
    assert proc.returncode == 0
    assert den.requests == []
    payload = json.loads(proc.stdout)["payload"]
    assert payload["kind"] == expected_kind
    if expected_semantic is None:
        assert "meta" not in payload
    else:
        assert payload["meta"] == {"semantic_kind": expected_semantic}


def test_dry_run_strips_hash_and_never_posts(den):
    url = _url(den)
    proc = run_cli(url, "--channel", "#init-wp-m2a", "--body", "hello", "--dry-run")
    assert proc.returncode == 0
    # Slug resolution may issue one read-only GET; a mutation is never sent.
    assert den.requests, "expected the slug-resolution GET"
    assert all(r["method"] == "GET" for r in den.requests)
    assert _requests(den, "POST") == []
    assert "DRY-RUN POST" in proc.stdout
    assert "/api/channels/ch_init_wp_m2a/messages" in proc.stdout


# ---------------------------------------------------------------------------
# --list
# ---------------------------------------------------------------------------


def test_list_prints_concise_rows(den):
    url = _url(den)
    proc = run_cli(url, "--list", "--project", "proj_fake")
    assert proc.returncode == 0
    assert "#init-wp-m2a" in proc.stdout
    assert "ch_init_wp_m2a" in proc.stdout
    assert "Initiative: wp-m2a" in proc.stdout
    assert "#sys-general" in proc.stdout
    assert "unread=2" in proc.stdout
    query = urllib.parse.parse_qs(urllib.parse.urlparse(den.requests[0]["path"]).query)
    assert query.get("project_id") == ["proj_fake"]
    assert "authorization" not in den.requests[0]["headers"]  # no token -> no auth header


def test_list_json_machine_output(den):
    url = _url(den)
    proc = run_cli(url, "--list", "--json")
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert [rec["slug"] for rec in data["channels"]] == ["init-wp-m2a", "sys-general"]


# ---------------------------------------------------------------------------
# Posting
# ---------------------------------------------------------------------------


def test_post_by_slug_resolves_and_sends_auth_headers(den):
    url = _url(den)
    proc = run_cli(url, "--channel", "init-wp-m2a", "--body", "Beta merged wp-36c.3",
                   "--kind", "handoff", "--json",
                   token=FAKE_TOKEN, thread_id="th_abc", project="proj_fake")
    assert proc.returncode == 0
    post = _last_post(den)
    assert post["path"] == "/api/channels/ch_init_wp_m2a/messages"
    assert post["headers"].get("authorization") == f"Bearer {FAKE_TOKEN}"
    assert post["headers"].get("x-wolfeden-thread-id") == "th_abc"
    sent = post["json"]
    assert sent["body"] == "Beta merged wp-36c.3"
    assert sent["kind"] == "handoff"
    assert sent["project_id"] == "proj_fake"
    assert sent["no_wake"] is True  # Zero-Wake default
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["message"]["seq"] == 7


def test_post_by_id_hash_prefixed_and_success_line(den):
    url = _url(den)
    proc = run_cli(url, "--channel", "#sys-general", "--body", "standup notes",
                   token=FAKE_TOKEN)
    assert proc.returncode == 0
    assert _last_post(den)["path"] == "/api/channels/ch_sys_general/messages"
    assert "posted #sys-general" in proc.stdout
    assert "seq=7" in proc.stdout
    assert "id=msg_fake_7" in proc.stdout


def test_body_file_and_stdin(den, tmp_path):
    url = _url(den)
    note = tmp_path / "handoff.md"
    note.write_text("handoff body from file", encoding="utf-8")
    proc = run_cli(url, "--channel", "ch_init_wp_m2a", "--body-file", str(note),
                   token=FAKE_TOKEN)
    assert proc.returncode == 0
    assert _last_post(den)["json"]["body"] == "handoff body from file"

    proc2 = run_cli(url, "--channel", "ch_init_wp_m2a", "--body-file", "-",
                    token=FAKE_TOKEN, stdin_text="body from stdin")
    assert proc2.returncode == 0
    assert _last_post(den)["json"]["body"] == "body from stdin"

    proc3 = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "a",
                    "--body-file", str(note), token=FAKE_TOKEN)
    assert proc3.returncode == 2  # both -> usage error

    proc4 = run_cli(url, "--channel", "ch_init_wp_m2a",
                    "--body-file", str(tmp_path / "nope.md"), token=FAKE_TOKEN)
    assert proc4.returncode == 2  # unreadable file -> usage error


def test_parent_msg_maps_to_reply_to_msg_id(den):
    url = _url(den)
    proc = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "on it",
                   "--parent-msg", "msg_root_1", token=FAKE_TOKEN)
    assert proc.returncode == 0
    sent = _last_post(den)["json"]
    assert sent["reply_to_msg_id"] == "msg_root_1"
    assert "thread_root_id" not in sent  # the server derives the 1-level root


def test_mentions_zero_wake_default_and_allow_wake(den):
    url = _url(den)
    proc = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "status update",
                   "--mentions", "@wolfe,pup-2", token=FAKE_TOKEN)
    assert proc.returncode == 0
    sent = _last_post(den)["json"]
    assert sent["body"] == "status update @wolfe @pup-2"
    assert sent["no_wake"] is True
    assert "Zero-Wake" in proc.stderr
    assert "@wolfe" in proc.stderr and "@pup-2" in proc.stderr

    den.requests.clear()
    proc2 = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "status update",
                    "--mentions", "wolfe", "--allow-wake", token=FAKE_TOKEN)
    assert proc2.returncode == 0
    assert "no_wake" not in _last_post(den)["json"]
    assert "Zero-Wake" not in proc2.stderr

    proc3 = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "x",
                    "--mentions", "bad handle!", token=FAKE_TOKEN)
    assert proc3.returncode == 2  # invalid handle -> usage error


def test_bead_and_refs(den):
    url = _url(den)
    proc = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "x",
                   "--bead", "wp-m2a.4", "--refs", "PR#41, packages/x.py",
                   token=FAKE_TOKEN)
    assert proc.returncode == 0
    assert _last_post(den)["json"]["refs"] == ["PR#41", "packages/x.py", "wp-m2a.4"]

    many = ",".join(f"r{i}" for i in range(21))
    proc2 = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "x", "--refs", many,
                    token=FAKE_TOKEN)
    assert proc2.returncode == 2  # over the 20-ref cap -> usage error
    assert "20" in proc2.stderr


# ---------------------------------------------------------------------------
# Reactions
# ---------------------------------------------------------------------------


def test_react_hits_react_route(den):
    url = _url(den)
    proc = run_cli(url, "--channel", "#init-wp-m2a", "--react", "\U0001f44d",
                   "--msg-id", "msg_fake_7", "--json", token=FAKE_TOKEN)
    assert proc.returncode == 0
    post = _last_post(den)
    assert post["path"] == "/api/channels/ch_init_wp_m2a/react"
    assert post["json"] == {"msg_id": "msg_fake_7", "emoji": "\U0001f44d"}
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["added"] is True


def test_react_dry_run(den):
    url = _url(den)
    proc = run_cli(url, "--channel", "ch_init_wp_m2a", "--react", "✅",
                   "--msg-id", "m1", "--dry-run", "--json")
    assert proc.returncode == 0
    assert den.requests == []  # an id-based react dry run sends nothing
    out = json.loads(proc.stdout)
    assert out["url"] == f"{url}/api/channels/ch_init_wp_m2a/react"
    assert out["payload"] == {"msg_id": "m1", "emoji": "✅"}


# ---------------------------------------------------------------------------
# Failure modes: HTTP errors, network, redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cid,status_fragment,detail_fragment",
    [
        ("ch_gone", "404", "channel_not_found"),
        ("ch_boom", "500", "synthetic boom"),
        ("ch_unauth", "401", "human_auth_required"),
    ],
)
def test_http_error_statuses_exit_1_and_never_leak_token(den, cid,
                                                         status_fragment,
                                                         detail_fragment):
    url = _url(den)
    proc = run_cli(url, "--channel", cid, "--body", "x", token=FAKE_TOKEN)
    assert proc.returncode == 1
    combined = proc.stdout + proc.stderr
    assert FAKE_TOKEN not in combined
    assert "Traceback" not in combined
    assert status_fragment in proc.stderr
    assert detail_fragment in proc.stderr


def test_network_failure_exit_1():
    url = _dead_url()
    proc = run_cli(url, "--list", token=FAKE_TOKEN)
    assert proc.returncode == 1
    combined = proc.stdout + proc.stderr
    assert FAKE_TOKEN not in combined
    assert "Traceback" not in combined
    assert "network error" in proc.stderr


def test_missing_or_oversize_body_exit_2(den):
    url = _url(den)
    proc = run_cli(url, "--channel", "ch_init_wp_m2a", token=FAKE_TOKEN)
    assert proc.returncode == 2
    assert "--body" in proc.stderr

    proc2 = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "   \n ",
                    token=FAKE_TOKEN)
    assert proc2.returncode == 2  # whitespace-only -> usage error

    proc3 = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "x" * 4001,
                    token=FAKE_TOKEN)
    assert proc3.returncode == 2
    assert "4000" in proc3.stderr  # over the channel body cap -> usage error

    proc4 = run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "x" * 4000,
                    token=FAKE_TOKEN)
    assert proc4.returncode == 0  # exactly at the cap passes client validation


# ---------------------------------------------------------------------------
# Usage errors & config precedence
# ---------------------------------------------------------------------------


def test_usage_errors_exit_2(den):
    url = _url(den)
    assert run_cli(url).returncode == 2  # no mode selected
    assert run_cli(url, "--list", "--channel", "x").returncode == 2
    assert run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "x",
                   "--react", "\U0001f44d").returncode == 2  # react + body
    assert run_cli(url, "--channel", "ch_init_wp_m2a",
                   "--react", "\U0001f44d").returncode == 2  # react without --msg-id
    assert run_cli(url, "--msg-id", "m1").returncode == 2  # --msg-id without --react
    assert run_cli(url, "--body", "x").returncode == 2  # no --channel
    assert run_cli(url, "--channel", "ch_init_wp_m2a", "--body", "x",
                   "--kind", "bogus").returncode == 2
    proc = run_cli(url, "--channel", "no-such-channel", "--body", "x",
                   token=FAKE_TOKEN)
    assert proc.returncode == 2  # slug miss -> usage error, not HTTP
    assert "--list" in proc.stderr


def test_url_flag_overrides_env(den):
    url = _url(den)
    proc = run_cli(None, "--url", url, "--list")  # no WOLFEDEN_URL in env
    assert proc.returncode == 0
    assert den.requests and den.requests[0]["path"].startswith("/api/channels")


def test_token_flag_overrides_env(den):
    url = _url(den)
    proc = run_cli(url, "--list", "--token", "flag-token", token="env-token")
    assert proc.returncode == 0
    assert den.requests[0]["headers"].get("authorization") == "Bearer flag-token"
    assert "env-token" not in proc.stdout + proc.stderr