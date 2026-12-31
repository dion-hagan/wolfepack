#!/usr/bin/env python3
"""Hermetic tests for ``scripts/bead-attach.py`` and curated deliverable capture (wp-ew5.3).

Two surfaces, one file:

* the CLI, exercised through ``subprocess`` against a fake stdlib ``http.server``
  bound to ``127.0.0.1:0`` that records every request and serves canned
  ``/api/beads/<id>/attachments`` JSON — so exit codes, stdout, stderr, auth
  headers and token redaction are asserted exactly as a shell user would see them;
* ``beads_attachments.capture_curated_deliverables_from_text``, called directly
  against a throwaway projects dir under ``tmp_path``.

Hermeticity: no wolfeden server import, no live ``:4100``, ambient ``WOLFEDEN_*``
env vars are stripped and re-seeded per run, the dead-port network test binds then
closes a loopback socket, and every store write lands under ``tmp_path`` — nothing
touches live ``~/.wolfepack``. LF, no BOM, stdlib + pytest only.
"""
from __future__ import annotations

import base64
import hashlib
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
SCRIPT = ROOT / "scripts" / "bead-attach.py"
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, is_under_live_home_state  # noqa: E402

install_test_sandbox()

import beads_attachments as ba  # noqa: E402

FAKE_TOKEN = "fake-thread-token-never-leak-9f3a"
PROJECT = "wp-test"
BEAD = "wp-test.3"

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)

ATTACHMENTS = [
    {"id": "att_0000000001", "bead_id": BEAD, "kind": "mockup", "stage": "design",
     "title": "Layout mockup", "mime_type": "text/html", "storage_mode": "snapshot",
     "size_bytes": 2048, "created_at": "2026-12-22T09:00:00Z"},
    {"id": "att_0000000002", "bead_id": BEAD, "kind": "screenshot", "stage": "verification",
     "title": "Device shot", "mime_type": "image/png", "storage_mode": "pointer",
     "size_bytes": 512, "created_at": "2026-12-22T10:30:00Z"},
]

MOCKUP_HTML = "<!doctype html>\n<html><body><h1>Layout</h1></body></html>\n"
MOCKUP_VARIANT_HTML = "<!doctype html>\n<html><body><h1>Layout v2</h1></body></html>\n"
MOCKUP = f"```html mockup\n{MOCKUP_HTML}```\n"
MOCKUP_VARIANT = f"```html mockup\n{MOCKUP_VARIANT_HTML}```\n"
DESIGN = f"```html design\n<!doctype html>\n<html><body><h1>Spec</h1></body></html>\n```\n"
AUDIT = f"```html audit\n<!doctype html>\n<html><body><h1>Audit</h1></body></html>\n```\n"
PLAIN_HTML = "```html\n<h1>Pulse status rollup</h1>\n```\n"
STATUS_TAGGED = "```html status\n<h1>routine status</h1>\n```\n"
SUMMARY_TAGGED = "```html summary\n<h1>routine summary</h1>\n```\n"


# ---------------------------------------------------------------------------
# Fake WolfeDen server (CLI surface)
# ---------------------------------------------------------------------------


class _FakeWolfeDenHandler(http.server.BaseHTTPRequestHandler):
    """Serves canned ``/api/beads/<id>/attachments`` responses and records requests."""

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

    def _bead_parts(self):
        parsed = urllib.parse.urlparse(self.path)
        return parsed, [seg for seg in parsed.path.split("/") if seg]

    def do_GET(self):
        self._record("GET")
        parsed, parts = self._bead_parts()
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "beads" and parts[3] == "attachments":
            bid = parts[2]
            if bid == "bead_gone":
                self._send_json(404, {"ok": False, "error": f"unknown bead: {bid}",
                                      "code": "bead_not_found"})
                return
            query = urllib.parse.parse_qs(parsed.query)
            self._send_json(200, {
                "ok": True,
                "bead_id": bid,
                "project_id": (query.get("project_id") or ["proj_fake"])[0],
                "attachments": [dict(rec) for rec in ATTACHMENTS],
            })
            return
        self._send_json(404, {"ok": False, "error": f"unknown route: {parsed.path}",
                              "code": "not_found"})

    def do_POST(self):
        entry = self._record("POST")
        _parsed, parts = self._bead_parts()
        if len(parts) != 4 or parts[0] != "api" or parts[1] != "beads" or parts[3] != "attachments":
            self._send_json(404, {"ok": False, "error": "unknown route", "code": "not_found"})
            return
        bid = parts[2]
        if bid == "bead_boom":
            self._send_json(500, {"ok": False, "error": "synthetic boom",
                                  "code": "internal_error"})
            return
        if bid == "bead_unauth":
            self._send_json(401, {"ok": False,
                                  "error": "Human session token or authenticated agent Bearer token required",
                                  "code": "human_auth_required"})
            return
        payload = entry["json"] if isinstance(entry["json"], dict) else {}
        record = {
            "id": "att_0000000009",
            "bead_id": bid,
            "kind": payload.get("kind") or "doc",
            "stage": payload.get("stage") or "build",
            "title": payload.get("title"),
            "storage_mode": "pointer" if payload.get("file_path") else "snapshot",
            "size_bytes": 1024,
            "created_at": "2026-12-22T12:00:00Z",
        }
        if bid == "bead_dup":
            record["id"] = "att_0000000001"
            self._send_json(200, {"ok": True, "attachment": record,
                                  "created": False, "deduped": True})
            return
        self._send_json(201, {"ok": True, "attachment": record, "created": True})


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


def run_cli(url, *args, token=None, thread_id=None, project=None, extra_env=None):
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
        input="",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=120,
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


def test_dry_run_content_attach_sends_no_http(den):
    url = _url(den)
    proc = run_cli(url, "--bead", BEAD, "--content", MOCKUP_HTML,
                   "--kind", "mockup", "--stage", "design", "--title", "Layout",
                   "--dry-run", "--json")
    assert proc.returncode == 0
    assert den.requests == []  # zero HTTP of any kind for a dry run
    out = json.loads(proc.stdout)
    assert out["dry_run"] is True
    assert out["method"] == "POST"
    assert out["url"] == f"{url}/api/beads/{BEAD}/attachments"
    assert out["payload"] == {
        "title": "Layout",
        "kind": "mockup",
        "stage": "design",
        "dedupe": False,
        "source": {"origin": "cli"},
        "content": MOCKUP_HTML,
    }


def test_dry_run_file_pointer_payload(den, tmp_path):
    url = _url(den)
    layout = tmp_path / "layout.html"
    layout.write_text(MOCKUP_HTML, encoding="utf-8")
    proc = run_cli(url, "--bead", BEAD, "--file", str(layout),
                   "--kind", "mockup", "--dry-run")
    assert proc.returncode == 0
    assert den.requests == []
    assert "DRY-RUN POST" in proc.stdout
    assert f"/api/beads/{BEAD}/attachments" in proc.stdout
    assert '"file_path"' in proc.stdout
    # the title is derived from the file name when --title is omitted
    assert '"title": "layout"' in proc.stdout


def test_cli_accepts_kind_doc(den, tmp_path):
    """Explicit ``--kind doc`` matches server VALID_KINDS (wp-gm3 / brg_4b5959e84e)."""
    url = _url(den)
    doc = tmp_path / "guide.md"
    doc.write_text("# Guide\n", encoding="utf-8")
    proc = run_cli(url, "--bead", BEAD, "--file", str(doc),
                   "--kind", "doc", "--dry-run", "--json")
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["payload"]["kind"] == "doc"
    from packages.wolfeden.beads_attachments import VALID_KINDS
    assert "doc" in VALID_KINDS


def test_dry_run_human_output_truncates_inline_payloads(den):
    url = _url(den)
    long_text = "<!doctype html>" + ("x" * 500)
    proc = run_cli(url, "--bead", BEAD, "--content", long_text,
                   "--title", "Big", "--dry-run")
    assert proc.returncode == 0
    assert "chars total" in proc.stdout  # content truncated in the human preview
    assert long_text not in proc.stdout


# ---------------------------------------------------------------------------
# --list
# ---------------------------------------------------------------------------


def test_list_prints_concise_rows(den):
    url = _url(den)
    proc = run_cli(url, "--list", BEAD, "--project", "proj_fake")
    assert proc.returncode == 0
    assert "att_0000000001" in proc.stdout
    assert "Layout mockup" in proc.stdout
    assert "mockup" in proc.stdout and "design" in proc.stdout
    assert "2048 B" in proc.stdout
    assert "att_0000000002" in proc.stdout and "Device shot" in proc.stdout
    assert den.requests[0]["method"] == "GET"
    assert den.requests[0]["path"] == f"/api/beads/{BEAD}/attachments?project_id=proj_fake"
    assert "authorization" not in den.requests[0]["headers"]  # no token -> no auth header


def test_list_json_machine_output(den):
    url = _url(den)
    proc = run_cli(url, "--list", BEAD, "--json", token=FAKE_TOKEN)
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["bead_id"] == BEAD
    assert [rec["id"] for rec in data["attachments"]] == ["att_0000000001", "att_0000000002"]
    assert den.requests[0]["headers"].get("authorization") == f"Bearer {FAKE_TOKEN}"


def test_list_dry_run_sends_no_http(den):
    url = _url(den)
    proc = run_cli(url, "--list", BEAD, "--dry-run", "--json")
    assert proc.returncode == 0
    assert den.requests == []
    out = json.loads(proc.stdout)
    assert out["dry_run"] is True
    assert out["method"] == "GET"
    assert out["url"].endswith(f"/api/beads/{BEAD}/attachments")


# ---------------------------------------------------------------------------
# Attaching
# ---------------------------------------------------------------------------


def test_file_pointer_attach_posts_with_auth_and_thread_headers(den, tmp_path):
    url = _url(den)
    shot = tmp_path / "shot.png"
    shot.write_bytes(PNG_BYTES)
    proc = run_cli(url, "--bead", BEAD, "--file", str(shot),
                   "--kind", "screenshot", "--stage", "verification",
                   "--title", "Device shot", "--summary", "from pixel 9",
                   token=FAKE_TOKEN, thread_id="th_abc", project=PROJECT)
    assert proc.returncode == 0
    post = _last_post(den)
    assert post["path"] == f"/api/beads/{BEAD}/attachments"
    assert post["headers"].get("authorization") == f"Bearer {FAKE_TOKEN}"
    assert post["headers"].get("x-wolfeden-thread-id") == "th_abc"
    sent = post["json"]
    assert sent["file_path"] == str(shot)
    assert sent["kind"] == "screenshot"
    assert sent["stage"] == "verification"
    assert sent["title"] == "Device shot"
    assert sent["summary"] == "from pixel 9"
    assert sent["project_id"] == PROJECT
    assert sent["source"] == {"origin": "cli", "thread_id": "th_abc"}
    assert sent["dedupe"] is False
    assert "content_base64" not in sent and "content" not in sent  # a pointer, not a copy
    assert f"attached att_0000000009 to {BEAD}" in proc.stdout
    assert "screenshot/verification" in proc.stdout


def test_inline_file_attach_encodes_bytes(den, tmp_path):
    url = _url(den)
    shot = tmp_path / "shot.png"
    shot.write_bytes(PNG_BYTES)
    proc = run_cli(url, "--bead", BEAD, "--inline-file", str(shot),
                   "--kind", "screenshot", "--json", token=FAKE_TOKEN)
    assert proc.returncode == 0
    sent = _last_post(den)["json"]
    assert base64.b64decode(sent["content_base64"]) == PNG_BYTES
    assert "file_path" not in sent
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["attachment"]["storage_mode"] == "snapshot"


def test_content_attach_inline_text(den):
    url = _url(den)
    proc = run_cli(url, "--bead", BEAD, "--content", MOCKUP_HTML,
                   "--kind", "mockup", "--title", "Layout", token=FAKE_TOKEN)
    assert proc.returncode == 0
    sent = _last_post(den)["json"]
    assert sent["content"] == MOCKUP_HTML
    assert sent["kind"] == "mockup"
    assert "content_base64" not in sent and "file_path" not in sent


def test_title_derived_from_inline_file_name(den, tmp_path):
    url = _url(den)
    spec = tmp_path / "My Mockup.html"
    spec.write_text(MOCKUP_HTML, encoding="utf-8")
    proc = run_cli(url, "--bead", BEAD, "--inline-file", str(spec),
                   "--kind", "mockup", "--dry-run", "--json")
    assert proc.returncode == 0
    assert json.loads(proc.stdout)["payload"]["title"] == "My Mockup"


def test_dedupe_flag_and_deduped_response_line(den):
    url = _url(den)
    proc = run_cli(url, "--bead", "bead_dup", "--content", MOCKUP_HTML,
                   "--title", "Layout", "--dedupe", token=FAKE_TOKEN)
    assert proc.returncode == 0
    assert _last_post(den)["json"]["dedupe"] is True
    assert "deduped:" in proc.stdout
    assert "att_0000000001" in proc.stdout


# ---------------------------------------------------------------------------
# Failure modes: HTTP errors, network, redaction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args,status_fragment,detail_fragment",
    [
        (["--list", "bead_gone"], "404", "bead_not_found"),
        (["--bead", "bead_boom", "--content", "x", "--title", "T"], "500", "synthetic boom"),
        (["--bead", "bead_unauth", "--content", "x", "--title", "T"], "401", "human_auth_required"),
    ],
)
def test_http_error_statuses_exit_1_and_never_leak_token(den, args,
                                                         status_fragment,
                                                         detail_fragment):
    url = _url(den)
    proc = run_cli(url, *args, token=FAKE_TOKEN)
    assert proc.returncode == 1
    combined = proc.stdout + proc.stderr
    assert FAKE_TOKEN not in combined
    assert "Traceback" not in combined
    assert status_fragment in proc.stderr
    assert detail_fragment in proc.stderr


def test_network_failure_exit_1():
    url = _dead_url()
    proc = run_cli(url, "--list", BEAD, token=FAKE_TOKEN)
    assert proc.returncode == 1
    combined = proc.stdout + proc.stderr
    assert FAKE_TOKEN not in combined
    assert "Traceback" not in combined
    assert "network error" in proc.stderr


# ---------------------------------------------------------------------------
# Usage errors (exit 2)
# ---------------------------------------------------------------------------


def test_usage_errors_exit_2(den):
    url = _url(den)
    assert run_cli(url).returncode == 2  # no mode selected
    assert run_cli(url, "--list", BEAD, "--bead", BEAD).returncode == 2
    assert run_cli(url, "--list", BEAD, "--title", "T").returncode == 2
    assert run_cli(url, "--bead", BEAD, "--file", "a", "--content", "b").returncode == 2
    assert run_cli(url, "--bead", BEAD).returncode == 2  # no content source
    assert run_cli(url, "--bead", BEAD, "--content", "x").returncode == 2  # no title
    assert run_cli(url, "--bead", BEAD, "--content", "x", "--title", "   ").returncode == 2
    assert run_cli(url, "--bead", "../etc/passwd", "--content", "x",
                   "--title", "T").returncode == 2  # invalid bead id
    assert run_cli(url, "--bead", "bad id!", "--content", "x",
                   "--title", "T").returncode == 2
    assert run_cli(url, "--bead", BEAD, "--content", "x", "--title", "T",
                   "--kind", "bogus").returncode == 2
    assert run_cli(url, "--bead", BEAD, "--content", "x", "--title", "T",
                   "--stage", "bogus").returncode == 2
    assert run_cli(url, "--bead", BEAD, "--file", str(pathlib.Path(__file__).parent / "nope.xyz"),
                   "--title", "T").returncode == 2  # unreadable --file
    assert run_cli(url, "--bead", BEAD, "--inline-file", str(pathlib.Path(__file__).parent / "nope.xyz"),
                   "--kind", "mockup").returncode == 2  # unreadable --inline-file
    assert run_cli(url, "--bead", BEAD, "--content", "x",
                   "--title", "T" * 201).returncode == 2  # title over the cap
    assert run_cli(url, "--bead", BEAD, "--content", "x", "--title", "T",
                   "--summary", "s" * 1001).returncode == 2  # summary over the cap


def test_oversize_inline_file_exit_2(den, tmp_path):
    url = _url(den)
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (10 * 1024 * 1024 + 1))  # one byte over the snapshot cap
    proc = run_cli(url, "--bead", BEAD, "--inline-file", str(big), "--kind", "other")
    assert proc.returncode == 2
    assert "snapshot cap" in proc.stderr


def test_url_flag_overrides_env(den):
    url = _url(den)
    proc = run_cli(None, "--url", url, "--list", BEAD)  # no WOLFEDEN_URL in env
    assert proc.returncode == 0
    assert den.requests and den.requests[0]["path"].startswith(f"/api/beads/{BEAD}")


def test_token_flag_overrides_env(den):
    url = _url(den)
    proc = run_cli(url, "--list", BEAD, "--token", "flag-token", token="env-token")
    assert proc.returncode == 0
    assert den.requests[0]["headers"].get("authorization") == "Bearer flag-token"
    assert "env-token" not in proc.stdout + proc.stderr


# ---------------------------------------------------------------------------
# capture_curated_deliverables_from_text (direct store calls, temp projects dir)
# ---------------------------------------------------------------------------


def _store_dir(tmp_path, name="projects"):
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    assert not is_under_live_home_state(d)
    return d


def _manifest_bucket(store_dir, bead_id=BEAD):
    path = store_dir / PROJECT / ba.MANIFEST_FILENAME
    if not path.is_file():
        return []
    manifest = json.loads(path.read_text(encoding="utf-8"))
    return manifest.get("by_bead", {}).get(bead_id, [])


def test_captures_tagged_mockup_design_audit(tmp_path):
    d = _store_dir(tmp_path)
    text = f"# Turn report\n\n{MOCKUP}\nSome prose.\n\n{DESIGN}\n{AUDIT}\n"
    recs = ba.capture_curated_deliverables_from_text(
        PROJECT, BEAD, text, author="pup-7", thread_id="th_abc", store_dir=d
    )
    assert len(recs) == 3
    assert sorted(r["kind"] for r in recs) == ["design", "mockup", "report"]
    for rec in recs:
        assert rec["mime_type"] == "text/html"
        assert rec["storage_mode"] == "snapshot"
        assert rec["bead_id"] == BEAD
        assert rec["project_id"] == PROJECT
        assert rec["source"]["origin"] == "auto_capture"
        assert rec["source"]["thread_id"] == "th_abc"
    assert sorted(rec["title"] for rec in recs) == ["Audit", "Layout", "Spec"]
    # the mockup snapshot is the normalized block bytes
    mockup = next(r for r in recs if r["kind"] == "mockup")
    expected_sha = hashlib.sha256(MOCKUP_HTML.strip().encode("utf-8")).hexdigest()
    assert mockup["sha256"] == expected_sha
    assert mockup["size_bytes"] == len(MOCKUP_HTML.strip().encode("utf-8"))
    # durable sidecar layout: manifest + .html blobs under the bead dir
    assert len(_manifest_bucket(d)) == 3
    blobs = sorted((d / PROJECT / ba.ATTACHMENTS_DIR_NAME / BEAD).glob("*.html"))
    assert len(blobs) == 3


def test_ignores_plain_html_and_routine_tags(tmp_path):
    d = _store_dir(tmp_path)
    text = (
        "# Pulse card\n\n" + PLAIN_HTML + "\n" + STATUS_TAGGED
        + "\nA prose mention of `html mockup` that is not a fence.\n"
    )
    recs = ba.capture_curated_deliverables_from_text(PROJECT, BEAD, text, store_dir=d)
    assert recs == []
    assert _manifest_bucket(d) == []
    assert not (d / PROJECT / ba.MANIFEST_FILENAME).exists()  # nothing written at all


def test_tags_are_case_insensitive(tmp_path):
    d = _store_dir(tmp_path)
    text = "```HTML Mockup\n<!doctype html><h1>x</h1>\n```\n"
    recs = ba.capture_curated_deliverables_from_text(PROJECT, BEAD, text, store_dir=d)
    assert len(recs) == 1
    assert recs[0]["kind"] == "mockup"
    assert recs[0]["title"] == "x"


def test_repeated_scans_dedupe_by_sha256(tmp_path):
    d = _store_dir(tmp_path)
    text = f"{MOCKUP}{DESIGN}"
    first = ba.capture_curated_deliverables_from_text(PROJECT, BEAD, text, store_dir=d)
    assert len(first) == 2
    second = ba.capture_curated_deliverables_from_text(PROJECT, BEAD, text, store_dir=d)
    assert second == []  # re-scan of the same deliverables never duplicates
    assert len(_manifest_bucket(d)) == 2
    # two identical blocks inside one text collapse to a single attachment
    d2 = _store_dir(tmp_path, name="projects2")
    twin = ba.capture_curated_deliverables_from_text(PROJECT, BEAD, f"{MOCKUP}{MOCKUP}", store_dir=d2)
    assert len(twin) == 1


def test_same_tag_different_content_both_captured(tmp_path):
    d = _store_dir(tmp_path)
    recs = ba.capture_curated_deliverables_from_text(
        PROJECT, BEAD, f"{MOCKUP}{MOCKUP_VARIANT}", store_dir=d
    )
    assert len(recs) == 2
    titles = sorted(r["title"] for r in recs)
    assert titles == ["Layout", "Layout v2"]


def test_crlf_block_dedupes_against_lf_block(tmp_path):
    d = _store_dir(tmp_path)
    crlf = MOCKUP.replace("\n", "\r\n")
    first = ba.capture_curated_deliverables_from_text(PROJECT, BEAD, crlf, store_dir=d)
    assert len(first) == 1
    again = ba.capture_curated_deliverables_from_text(PROJECT, BEAD, MOCKUP, store_dir=d)
    assert again == []  # normalization makes the sha256 platform-stable
    assert len(_manifest_bucket(d)) == 1


def test_stage_defaults_to_design_and_honours_override(tmp_path):
    d = _store_dir(tmp_path)
    recs = ba.capture_curated_deliverables_from_text(PROJECT, BEAD, MOCKUP, store_dir=d)
    assert recs[0]["stage"] == "design"
    d2 = _store_dir(tmp_path, name="projects-review")
    recs2 = ba.capture_curated_deliverables_from_text(
        PROJECT, BEAD, MOCKUP, stage="review", store_dir=d2
    )
    assert recs2[0]["stage"] == "review"


def test_empty_text_and_unclosed_or_empty_blocks_are_skipped(tmp_path):
    d = _store_dir(tmp_path)
    assert ba.capture_curated_deliverables_from_text(PROJECT, BEAD, "", store_dir=d) == []
    assert ba.capture_curated_deliverables_from_text(PROJECT, BEAD, None, store_dir=d) == []
    unterminated = "```html mockup\n<!doctype html><h1>never closed\n"
    assert ba.capture_curated_deliverables_from_text(PROJECT, BEAD, unterminated, store_dir=d) == []
    blank = "```html mockup\n```\n"
    assert ba.capture_curated_deliverables_from_text(PROJECT, BEAD, blank, store_dir=d) == []
    assert not (d / PROJECT / ba.MANIFEST_FILENAME).exists()


def test_invalid_ids_and_stage_raise(tmp_path):
    d = _store_dir(tmp_path)
    with pytest.raises(ValueError):
        ba.capture_curated_deliverables_from_text("../bad", BEAD, MOCKUP, store_dir=d)
    with pytest.raises(ValueError):
        ba.capture_curated_deliverables_from_text(PROJECT, "bad id!", MOCKUP, store_dir=d)
    with pytest.raises(ValueError):
        ba.capture_curated_deliverables_from_text(PROJECT, BEAD, MOCKUP, stage="bogus", store_dir=d)


# ---------------------------------------------------------------------------
# --scan-refs zero-token discovery & backfill (wp-ew5.5)
# ---------------------------------------------------------------------------


def _file_uri(path: pathlib.Path) -> str:
    return path.resolve().as_uri()


class _StatefulScanDenHandler(http.server.BaseHTTPRequestHandler):
    """In-memory attachment server so --scan-refs idempotency is tested end-to-end."""

    def log_message(self, fmt, *args):
        return

    def _send_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        parts = [seg for seg in parsed.path.split("/") if seg]
        self.server.requests.append({"method": "GET", "path": self.path})
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "beads" and parts[3] == "attachments":
            bid = parts[2]
            self._send_json(200, {
                "ok": True,
                "bead_id": bid,
                "attachments": list(self.server.store.get(bid, [])),
            })
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        parsed = urllib.parse.urlparse(self.path)
        parts = [seg for seg in parsed.path.split("/") if seg]
        self.server.requests.append({"method": "POST", "path": self.path, "json": payload})
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "beads" and parts[3] == "attachments":
            bid = parts[2]
            bucket = self.server.store.setdefault(bid, [])
            fp = payload.get("file_path")
            for existing in bucket:
                if existing.get("file_path") == fp:
                    self._send_json(200, {"ok": True, "attachment": existing, "created": False, "deduped": True})
                    return
            cwd = pathlib.Path(self.server.repo_root)
            sha = hashlib.sha256((cwd / fp).read_bytes()).hexdigest() if fp and (cwd / fp).is_file() else ""
            rec = {
                "id": f"att_{len(bucket) + 1:010d}",
                "bead_id": bid,
                "kind": payload.get("kind") or "doc",
                "stage": payload.get("stage") or "build",
                "title": payload.get("title"),
                "file_path": fp,
                "sha256": sha,
                "storage_mode": "pointer",
            }
            bucket.append(rec)
            self._send_json(201, {"ok": True, "attachment": rec, "created": True})
            return
        self._send_json(404, {"ok": False, "error": "not found"})


def _start_stateful_den(repo_root):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StatefulScanDenHandler)
    server.requests = []
    server.store = {}
    server.repo_root = str(repo_root)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_scan_refs_discovers_titles_kinds_and_is_idempotent(tmp_path):
    repo = tmp_path / "repo"
    (repo / "docs" / "specs").mkdir(parents=True)
    (repo / "docs" / "retros").mkdir(parents=True)
    (repo / "mockups").mkdir(parents=True)
    (repo / ".git").mkdir(parents=True)

    spec_md = repo / "docs" / "specs" / "plugin-spec.md"
    spec_md.write_text("# Plugin System Specification\n\nDetails.\n", encoding="utf-8")

    retro_md = repo / "docs" / "retros" / "2026-12-28.md"
    retro_md.write_text("```sh\n# not a title\n```\n# Sprint Retro\n", encoding="utf-8")

    report_html = repo / "mockups" / "audit-report.html"
    report_html.write_text(
        "<!doctype html><html><head><title>UI Audit &amp; Score</title></head><body><h1>Ignored</h1></body></html>",
        encoding="utf-8",
    )

    readme_md = repo / "README.md"
    readme_md.write_text("# Project Overview\n", encoding="utf-8")

    # Security-blocked targets
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside Secret\n", encoding="utf-8")
    env_file = repo / ".env"
    env_file.write_text("SECRET=1\n", encoding="utf-8")
    env_md = repo / ".env.local.md"
    env_md.write_text("# Env Notes\n", encoding="utf-8")
    creds = repo / "credentials.json"
    creds.write_text("{}\n", encoding="utf-8")
    git_md = repo / ".git" / "internal.md"
    git_md.write_text("# Git Internal\n", encoding="utf-8")
    py_file = repo / "script.py"
    py_file.write_text("print('hi')\n", encoding="utf-8")

    symlink_escape = repo / "docs" / "escape.md"
    symlink_supported = False
    try:
        os.symlink(str(outside), str(symlink_escape))
        symlink_supported = True
    except (OSError, NotImplementedError):
        symlink_supported = False

    bead_json = tmp_path / "bead.json"
    bead_data = {
        "id": "wp-scan.1",
        "title": "Attach docs/specs/plugin-spec.md#L1-L20",
        "description": (
            "See [retro](docs/retros/2026-12-28.md#section) and `README.md:10` "
            f"and {_file_uri(report_html)} and https://example.com/fake-page.html\n"
            "Bad refs: ../outside.md, " + str(outside) + ", .env, .env.local.md, "
            "credentials.json, .git/internal.md, script.py, docs/missing.md"
            + (", docs/escape.md" if symlink_supported else "")
        ),
        "notes": "Also referenced docs/specs/plugin-spec.md again.",
        "comments": [{"text": "Double-check README.md"}],
    }
    bead_json.write_text(json.dumps(bead_data), encoding="utf-8")

    server, thread = _start_stateful_den(repo)
    try:
        url = _url(server)
        # 1) --dry-run sends zero HTTP
        dry = run_cli(
            url, "--scan-refs", "--bead-json", str(bead_json), "--cwd", str(repo),
            "--dry-run", "--json",
        )
        assert dry.returncode == 0, dry.stderr
        assert server.requests == []
        dry_out = json.loads(dry.stdout)
        assert dry_out["dry_run"] is True
        assert dry_out["attached"] == 4
        assert dry_out["skipped"] == 0
        assert dry_out["failed"] == 0

        # 2) Live run attaches all 4 safe docs with real titles/kinds/stages
        live = run_cli(
            url, "--scan-refs", "--bead-json", str(bead_json), "--cwd", str(repo),
            "--project", PROJECT, "--json", token=FAKE_TOKEN,
        )
        assert live.returncode == 0, live.stderr
        out = json.loads(live.stdout)
        assert out["ok"] is True
        assert out["attached"] == 4
        assert out["skipped"] == 0
        by_path = {item["file_path"]: item for item in out["results"][0]["attached"]}
        assert sorted(by_path) == [
            "README.md",
            "docs/retros/2026-12-28.md",
            "docs/specs/plugin-spec.md",
            "mockups/audit-report.html",
        ]
        assert by_path["docs/specs/plugin-spec.md"]["title"] == "Plugin System Specification"
        assert by_path["docs/specs/plugin-spec.md"]["kind"] == "design"
        assert by_path["docs/specs/plugin-spec.md"]["stage"] == "design"
        assert by_path["docs/retros/2026-12-28.md"]["title"] == "Sprint Retro"
        assert by_path["docs/retros/2026-12-28.md"]["kind"] == "report"
        assert by_path["docs/retros/2026-12-28.md"]["stage"] == "review"
        assert by_path["mockups/audit-report.html"]["title"] == "UI Audit & Score"
        assert by_path["mockups/audit-report.html"]["kind"] == "report"
        assert by_path["README.md"]["title"] == "Project Overview"
        assert by_path["README.md"]["kind"] == "doc"

        # Verify pointer storage & valid source.origin
        posts = [r for r in server.requests if r["method"] == "POST"]
        assert len(posts) == 4
        for p in posts:
            assert p["json"]["source"]["origin"] == "cli"
            assert "file_path" in p["json"]
            assert p["json"]["dedupe"] is True

        # 3) Second run is 100% idempotent (0 new POSTs)
        second = run_cli(
            url, "--scan-refs", "--bead-json", str(bead_json), "--cwd", str(repo),
            "--project", PROJECT, "--json", token=FAKE_TOKEN,
        )
        assert second.returncode == 0, second.stderr
        out2 = json.loads(second.stdout)
        assert out2["attached"] == 0
        assert out2["skipped"] == 4
        posts_after = [r for r in server.requests if r["method"] == "POST"]
        assert len(posts_after) == 4
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_scan_refs_usage_errors_exit_2(den, tmp_path):
    url = _url(den)
    assert run_cli(url, "--scan-refs").returncode == 2
    assert run_cli(url, "--scan-refs", "--list", BEAD).returncode == 2
    assert run_cli(url, "--scan-refs", "--bead", BEAD, "--content", "x").returncode == 2
    assert run_cli(url, "--all-active").returncode == 2
    assert run_cli(url, "--scan-refs", "--all-active", "--limit", "0").returncode == 2
    assert run_cli(url, "--scan-refs", "--all-active", "--cwd", str(tmp_path / "nope")).returncode == 2


def test_scan_refs_status_filter_and_limit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.md").write_text("# Doc A\n", encoding="utf-8")
    (repo / "b.md").write_text("# Doc B\n", encoding="utf-8")
    (repo / "c.md").write_text("# Doc C\n", encoding="utf-8")
    beads_file = tmp_path / "beads.json"
    beads_file.write_text(json.dumps([
        {"id": "wp-1", "status": "open", "description": "a.md"},
        {"id": "wp-2", "status": "closed", "description": "b.md"},
        {"id": "wp-3", "status": "in_progress", "description": "c.md"},
    ]), encoding="utf-8")
    proc = run_cli(
        "http://127.0.0.1:9", "--scan-refs", "--bead-json", str(beads_file),
        "--status", "open,in_progress", "--limit", "1", "--cwd", str(repo),
        "--dry-run", "--json",
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["beads_scanned"] == 1
    assert out["results"][0]["bead_id"] == "wp-1"
    assert out["results"][0]["attached"][0]["file_path"] == "a.md"