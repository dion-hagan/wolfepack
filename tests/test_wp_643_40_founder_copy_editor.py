"""Founder Mode Phase 2 (wp-643.40): hermetic tests for the copy-editing stack.

Covers, without touching live GitHub, DigitalOcean or `site/dist`:

  - `site/copy_editor.py` units: manifest loading, text/inline sanitizers
    (allow-list keeps `strong`/`em`/`code`/`br`/safe `span`/`a[href]`, strips
    `<script>`, `<iframe>`, `<img>`, `on*`, `javascript:`, `data:`), edit
    request validation (allow-list + charset + traversal + duplicates), and
    the deterministic LF JSON page serializer.
  - The GitHub publisher against an injected fake transport: `mode="pr"`
    creates `copy-edit/<YYYYMMDD-HHMMSS>`, patches only edited keys and opens
    a PR; `mode="main"` commits straight to main; missing token -> 503;
    GitHub failures -> 502 without leaking the token.
  - `site/server.py` HTTP wiring on loopback: status 503 when disabled,
    Bearer auth matrix (401/200), per-IP sliding-window rate limit (429),
    payload limits, and the loopback-only `--local-edit` guard (refuses
    0.0.0.0) with an unauthenticated local POST that patches a temp content
    copy and invokes the build runner.
  - A real `site/build.py` rebuild in a temp dir proving a local edit
    propagates into regenerated HTML while live `site/content/` stays intact.
  - Zero public overhead: served HTML carries no `copy-editor.js` tag and the
    CSP stays strict; `do-app.yaml` declares the placeholder env keys with no
    real secret values; the Dockerfile ships `copy_editor.py`.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import pathlib
import re
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
CONTENT_DIR = SITE_DIR / "content"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


copy_editor = _load_module("wolfepack_copy_editor_643_40", SITE_DIR / "copy_editor.py")
site_server = _load_module("wolfepack_site_server_643_40", SITE_DIR / "server.py")
site_build = _load_module("wolfepack_site_build_643_40", SITE_DIR / "build.py")

EDITOR_TOKEN = "wp64340-editor-token"
GITHUB_TOKEN = "wp64340-github-token"

SYNTHETIC_MANIFEST: dict[str, Any] = {
    "schema": "wolfepack-copy-manifest.v1",
    "pages": ["landing", "founder", "charter"],
    "keys": {
        "landing.s1.heading": {
            "file": "site/content/landing.json", "page": "landing",
            "key": "s1.heading", "mode": "text",
        },
        "landing.hero.deck": {
            "file": "site/content/landing.json", "page": "landing",
            "key": "hero.deck", "mode": "inline",
        },
        "founder.hero.title": {
            "file": "site/content/founder.json", "page": "founder",
            "key": "hero.title", "mode": "inline",
        },
        "charter.wip.tag": {
            "file": "site/content/charter.json", "page": "charter",
            "key": "wip.tag", "mode": "text",
        },
    },
}


@pytest.fixture(autouse=True)
def _clean_editor_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the copy-edit stack hermetic: no ambient env can enable it."""
    for key in (
        "SITE_EDITOR_TOKEN", "GITHUB_EDITOR_TOKEN", "GITHUB_REPO",
        "SITE_LOCAL_EDIT", "SITE_CONTENT_DIR", "COPY_EDIT_RATE_LIMIT_MAX",
    ):
        monkeypatch.delenv(key, raising=False)


# ---------------------------------------------------------------------------
# Helpers: fake GitHub transport, fake build runner, dist + server fixtures
# ---------------------------------------------------------------------------


def _page_blob(page: str) -> tuple[str, str]:
    """Canned GitHub blob for a synthetic page: (blob sha, file text)."""
    keys = {
        "landing": {"s1.heading": "text", "hero.deck": "inline"},
        "founder": {"hero.title": "inline"},
        "charter": {"wip.tag": "text"},
    }[page]
    data = {k: {"mode": m, "value": f"original {k}"} for k, m in keys.items()}
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    return "c" * 40, text


class FakeGitHubTransport:
    """Injectable transport recording every call; canned GitHub responses."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.main_sha = "a" * 40
        self.commit_sha = "b" * 40
        self.pr_url = "https://github.com/dion-hagan/wolfepack/pull/7"
        self.fail_path_suffix: str | None = None
        self.fail_status = 401

    def __call__(self, method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        parsed = urllib.parse.urlsplit(url)
        self.calls.append({
            "method": method,
            "url": url,
            "path": parsed.path,
            "query": parsed.query,
            "body": json.loads(body.decode("utf-8")) if body else None,
            "raw": body,
        })
        if self.fail_path_suffix and parsed.path.endswith(self.fail_path_suffix):
            return self.fail_status, json.dumps({"message": "Bad credentials"}).encode()
        if method == "GET" and parsed.path.endswith("/git/ref/heads/main"):
            return 200, json.dumps({"object": {"sha": self.main_sha}}).encode()
        if method == "POST" and parsed.path.endswith("/git/refs"):
            return 201, json.dumps({"ref": "refs/heads/copy-edit/x"}).encode()
        if method == "GET" and "/contents/" in parsed.path:
            page = parsed.path.rsplit("/", 1)[-1].removesuffix(".json")
            blob_sha, text = _page_blob(page)
            return 200, json.dumps({
                "sha": blob_sha,
                "encoding": "base64",
                "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
            }).encode()
        if method == "PUT" and "/contents/" in parsed.path:
            return 200, json.dumps({
                "content": {"sha": "d" * 40},
                "commit": {
                    "sha": self.commit_sha,
                    "html_url": f"https://github.com/dion-hagan/wolfepack/commit/{self.commit_sha}",
                },
            }).encode()
        if method == "POST" and parsed.path.endswith("/pulls"):
            return 201, json.dumps({"html_url": self.pr_url, "number": 7}).encode()
        return 404, json.dumps({"message": "Not found"}).encode()

    def by_method_path(self, method: str, suffix: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["method"] == method and c["path"].endswith(suffix)]


class FakeBuildRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[pathlib.Path, pathlib.Path, pathlib.Path]] = []

    def __call__(self, build_py: pathlib.Path, content_dir: pathlib.Path, out_dir: pathlib.Path) -> None:
        self.calls.append((pathlib.Path(build_py), pathlib.Path(content_dir), pathlib.Path(out_dir)))


def _make_dist(tmp_path: pathlib.Path, manifest: dict[str, Any] | None = None) -> pathlib.Path:
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text(
        '<!doctype html><html><head><script src="/static/app.js" defer></script></head>'
        "<body><h1 data-copy-key=\"landing.s1.heading\" data-copy-mode=\"text\">hi</h1></body></html>",
        encoding="utf-8",
        newline="\n",
    )
    payload = manifest if manifest is not None else SYNTHETIC_MANIFEST
    (dist / "copy-manifest.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    static_dir = dist / "static"
    static_dir.mkdir(exist_ok=True)
    shutil.copy2(SITE_DIR / "static" / "copy-editor.js", static_dir / "copy-editor.js")
    return dist


def _start_server(dist_dir: pathlib.Path, db_path: pathlib.Path, **kwargs: Any):
    kwargs.setdefault("host", "127.0.0.1")
    kwargs.setdefault("port", 0)
    kwargs.setdefault("log_stream", io.StringIO())
    srv = site_server.create_server(dist_dir=dist_dir, db_path=db_path, **kwargs)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()}
        return err.code, hdrs, err.read()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def real_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    """One real hermetic `build_site` run reused by the integration tests."""
    out_dir = tmp_path_factory.mktemp("wp64340_real_dist")
    site_build.build_site(wiki_dir=WIKI_DIR, static_dir=SITE_DIR / "static", out_dir=out_dir)
    return out_dir


# ---------------------------------------------------------------------------
# 1. Sanitizers & serialization (units)
# ---------------------------------------------------------------------------


def test_sanitize_text_value_strips_tags_and_controls() -> None:
    assert copy_editor.sanitize_text_value("<script>alert(1)</script>Keep") == "alert(1)Keep"
    assert copy_editor.sanitize_text_value("b<b>c</b>d") == "bcd"
    # Stray comparison operators are not tag-shaped: they pass through and the
    # build escapes them at render time.
    assert copy_editor.sanitize_text_value("5 < 6 > 4") == "5 < 6 > 4"
    # NUL/BEL are stripped; tab and LF are copy whitespace and survive.
    assert copy_editor.sanitize_text_value("a\x00b\x07c\td") == "abc\td"
    assert copy_editor.sanitize_text_value("line1\r\nline2") == "line1\nline2"
    assert copy_editor.sanitize_text_value("A &middot; B") == "A &middot; B"
    assert "<" not in copy_editor.sanitize_text_value("<img src=x onerror=alert(1)>text")


def test_sanitize_inline_preserves_allowlist() -> None:
    src = (
        'Strong <strong>b</strong> <em>i</em> <code>c</code> line<br>next '
        '<span class="meta-sep">&middot;</span> '
        '<a href="https://example.com/x">ext</a> <a href="/docs/concepts/beta">rel</a>'
    )
    out = copy_editor.sanitize_inline_value(src)
    assert "<strong>b</strong>" in out
    assert "<em>i</em>" in out
    assert "<code>c</code>" in out
    assert "<br>" in out
    assert '<span class="meta-sep">&middot;</span>' in out
    # External https links gain rel="noopener noreferrer"; relative links stay bare.
    assert '<a href="https://example.com/x" rel="noopener noreferrer">ext</a>' in out
    assert '<a href="/docs/concepts/beta">rel</a>' in out
    tail = out.split('<a href="/docs/concepts/beta">', 1)[1]
    assert "rel=" not in tail


def test_sanitize_inline_strips_dangerous_markup() -> None:
    assert copy_editor.sanitize_inline_value("<script>alert(1)</script>safe") == "safe"
    assert copy_editor.sanitize_inline_value('<img src="x" onerror="alert(1)">') == ""
    assert copy_editor.sanitize_inline_value('<iframe src="https://evil.example"></iframe>x') == "x"
    assert copy_editor.sanitize_inline_value('<a href="javascript:alert(1)">click</a>') == "click"
    assert copy_editor.sanitize_inline_value('<a href="data:text/html;base64,PHN2Zz4=">x</a>') == "x"
    assert copy_editor.sanitize_inline_value('<a href="//evil.example/x">proto-rel</a>') == "proto-rel"
    # on* attributes are stripped even on allow-listed tags.
    assert copy_editor.sanitize_inline_value(
        '<span class="meta-sep" onclick="alert(1)">z</span>'
    ) == '<span class="meta-sep">z</span>'
    assert copy_editor.sanitize_inline_value('<div onclick="x">d</div>') == "d"
    # Non-allow-listed span class: class removed.
    out = copy_editor.sanitize_inline_value('<span class="not-allowed">q</span>')
    assert "not-allowed" not in out and "q" in out
    # Entities survive verbatim; nested inline tags balance.
    assert copy_editor.sanitize_inline_value("<em>a &mdash; b</em>") == "<em>a &mdash; b</em>"
    assert copy_editor.sanitize_inline_value("<strong>bold <em>and</em></strong>") == \
        "<strong>bold <em>and</em></strong>"


def test_sanitize_inline_blocks_attr_breakout_backslash_and_userinfo() -> None:
    # Single-quoted source attr with embedded double quotes must never emit
    # onmouseover or break out of the double-quoted href attribute.
    sq_out = copy_editor.sanitize_inline_value(
        """<a href='https://x.com/"onmouseover="alert(1)'>click</a>"""
    )
    assert sq_out == "click"
    assert "onmouseover" not in sq_out
    assert '"' not in sq_out

    # &quot; entity variant decodes in HTMLParser and must likewise be rejected.
    ent_out = copy_editor.sanitize_inline_value(
        '<a href="https://x.com/&quot;onmouseover=&quot;alert(1)">click</a>'
    )
    assert ent_out == "click"
    assert "onmouseover" not in ent_out
    assert '"' not in ent_out

    # Backslash, userinfo '@', whitespace/control chars, and single quotes rejected.
    for bad in (
        r"/\evil.com",
        "https://user:pass@evil.com",
        "https://evil.com@good.com/x",
        "https://example.com/a b",
        "https://example.com/a\nb",
        "https://example.com/'onclick='alert(1)",
        "https://example.com/<script>",
        "https:///no-host",
        "https://?query-only",
    ):
        out = copy_editor.sanitize_inline_value(f'<a href="{bad}">x</a>')
        assert out == "x", f"Expected rejected href for {bad!r}, got {out!r}"

    # Legitimate https URL with query &amp; survives properly escaped.
    assert copy_editor.sanitize_inline_value(
        '<a href="https://example.com/search?a=1&amp;b=2">ok</a>'
    ) == '<a href="https://example.com/search?a=1&amp;b=2" rel="noopener noreferrer">ok</a>'

    # Same-site relative path with clean chars still works.
    assert copy_editor.sanitize_inline_value(
        '<a href="/docs/guide#intro">guide</a>'
    ) == '<a href="/docs/guide#intro">guide</a>'

    # {{term:...}} placeholder tokens survive inline sanitization untouched.
    assert copy_editor.sanitize_inline_value(
        "Runs on {{term:open-weight}} models."
    ) == "Runs on {{term:open-weight}} models."


def test_serialize_copy_page_is_deterministic_lf_json() -> None:
    data = {"b.key": {"mode": "text", "value": "x"}, "a.key": {"mode": "inline", "value": "<em>y</em>"}}
    text = copy_editor.serialize_copy_page(data)
    assert text.endswith("\n") and "\r" not in text
    assert not text.startswith("﻿")
    keys = [line.split('"')[1] for line in text.splitlines() if line.startswith('  "')]
    assert keys == ["a.key", "b.key"]
    assert json.loads(text) == data
    assert text == json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


# ---------------------------------------------------------------------------
# 2. Edit-request validation (units)
# ---------------------------------------------------------------------------


def _service(**kwargs: Any) -> copy_editor.CopyEditorService:
    defaults: dict[str, Any] = {
        "manifest": SYNTHETIC_MANIFEST["keys"],
        "content_dir": pathlib.Path(tempfile.gettempdir()) / "wp64340-content",
        "dist_dir": pathlib.Path(tempfile.gettempdir()) / "wp64340-dist",
    }
    defaults.update(kwargs)
    return copy_editor.CopyEditorService(**defaults)


def test_validate_rejects_bad_keys_and_payloads() -> None:
    manifest = SYNTHETIC_MANIFEST["keys"]

    def _validate(payload: Any) -> tuple[int, str]:
        try:
            copy_editor.validate_edit_request(payload, manifest)
            return 200, ""
        except copy_editor.CopyEditError as exc:
            return exc.status, exc.code

    assert _validate("not-a-dict")[1] == "invalid_payload"
    assert _validate({"edits": []})[1] == "invalid_payload"
    assert _validate({"edits": [{"key": "landing.s1.heading", "value": "ok"}], "mode": "deploy"})[1] == "invalid_mode"
    assert _validate({"edits": [{"key": "../../server", "value": "x"}]})[1] == "invalid_key"
    assert _validate({"edits": [{"key": "landing.s1 heading", "value": "x"}]})[1] == "invalid_key"
    assert _validate({"edits": [{"key": "landing.nonexistent", "value": "x"}]})[1] == "unknown_key"
    assert _validate({"edits": [
        {"key": "landing.s1.heading", "value": "a"},
        {"key": "landing.s1.heading", "value": "b"},
    ]})[1] == "duplicate_key"
    assert _validate({"edits": [{"key": "landing.s1.heading", "value": "   "}]})[1] == "empty_value"
    assert _validate({"edits": [{"key": "landing.s1.heading", "value": "x" * (copy_editor.MAX_COPY_VALUE_LEN + 1)}]})[1] == "value_too_long"
    many = [{"key": f"landing.k{i}", "value": "x"} for i in range(copy_editor.MAX_COPY_EDITS + 1)]
    assert _validate({"edits": many})[1] == "too_many_edits"
    # A valid request round-trips with per-mode sanitization applied.
    status, code = _validate({"edits": [{"key": "landing.s1.heading", "value": " <b>bold</b> text "}]})
    assert status == 200 and code == ""
    edits, message, mode = copy_editor.validate_edit_request(
        {"edits": [{"key": "landing.s1.heading", "value": " <b>bold</b> text "}]}, manifest
    )
    assert edits[0]["value"] == "bold text"
    assert edits[0]["mode"] == "text" and edits[0]["page"] == "landing"
    # `key` is the full manifest key; `file_key` is the page-local JSON key.
    assert edits[0]["key"] == "landing.s1.heading"
    assert edits[0]["file_key"] == "s1.heading"
    assert mode == "pr" and message == ""


# ---------------------------------------------------------------------------
# 3. GitHub publisher (fake transport, hermetic)
# ---------------------------------------------------------------------------


def test_publish_pr_mode_creates_branch_and_pull_request() -> None:
    transport = FakeGitHubTransport()
    service = _service(
        github_token=GITHUB_TOKEN,
        transport=transport,
        github_repo="dion-hagan/wolfepack",
    )
    status, body = service.process({
        "edits": [
            {"key": "landing.s1.heading", "value": "New headline & more"},
            {"key": "founder.hero.title", "value": "<strong>Founder</strong> title"},
        ],
        "message": "Sharpen the headlines",
        "mode": "pr",
    })
    assert status == 200, body
    assert body["ok"] is True
    assert body["mode"] == "pr"
    assert body["url"] == transport.pr_url
    assert re.fullmatch(r"copy-edit/\d{8}-\d{6}-[0-9a-f]{4}", body["branch"]), body["branch"]
    assert body["sha"] == transport.commit_sha
    assert body["files_updated"] == ["site/content/landing.json", "site/content/founder.json"]

    # Branch created from main HEAD, then per-page blob patched on that branch.
    refs_calls = transport.by_method_path("POST", "/git/refs")
    assert len(refs_calls) == 1
    assert refs_calls[0]["body"]["ref"] == f"refs/heads/{body['branch']}"
    assert refs_calls[0]["body"]["sha"] == transport.main_sha
    assert len(transport.by_method_path("GET", "/git/ref/heads/main")) == 1

    puts = transport.by_method_path("PUT", ".json")
    assert len(puts) == 2
    for call in puts:
        assert call["body"]["branch"] == body["branch"]
        assert call["body"]["message"] == "Sharpen the headlines"
        assert call["query"] == ""
    landing_put = next(c for c in puts if c["path"].endswith("landing.json"))
    decoded = base64.b64decode(landing_put["body"]["content"]).decode("utf-8")
    _blob_sha, orig_text = _page_blob("landing")
    original = json.loads(orig_text)
    expected = {
        "hero.deck": original["hero.deck"],
        "s1.heading": {"mode": "text", "value": "New headline & more"},
    }
    assert json.loads(decoded) == expected
    assert decoded == json.dumps(expected, indent=2, ensure_ascii=False, sort_keys=True) + "\n"

    gets = [c for c in transport.calls if c["method"] == "GET" and "/contents/" in c["path"]]
    assert len(gets) == 2
    assert all("ref=main" in c["query"] for c in gets)

    pulls = transport.by_method_path("POST", "/pulls")
    assert len(pulls) == 1
    assert pulls[0]["body"]["head"] == body["branch"]
    assert pulls[0]["body"]["base"] == "main"
    assert pulls[0]["body"]["title"] == "Sharpen the headlines"
    assert "- landing.s1.heading" in pulls[0]["body"]["body"]


def test_publish_main_mode_commits_directly() -> None:
    transport = FakeGitHubTransport()
    service = _service(github_token=GITHUB_TOKEN, transport=transport)
    status, body = service.process({
        "edits": [{"key": "charter.wip.tag", "value": "WORKING DRAFT &middot; v0.2"}],
        "mode": "main",
    })
    assert status == 200, body
    assert body["mode"] == "main"
    assert body["branch"] == "main"
    assert body["sha"] == transport.commit_sha
    assert body["url"] == f"https://github.com/dion-hagan/wolfepack/commit/{transport.commit_sha}"
    assert body["files_updated"] == ["site/content/charter.json"]
    assert transport.by_method_path("POST", "/git/refs") == []
    assert transport.by_method_path("POST", "/pulls") == []
    puts = transport.by_method_path("PUT", ".json")
    assert len(puts) == 1
    assert puts[0]["body"]["branch"] == "main"


def test_publish_requires_github_token_and_maps_api_errors() -> None:
    service = _service(github_token="", transport=FakeGitHubTransport())
    status, body = service.process({"edits": [{"key": "landing.s1.heading", "value": "x"}]})
    assert status == 503
    assert body["error"] == "github_publisher_unconfigured"

    transport = FakeGitHubTransport()
    transport.fail_path_suffix = "/git/ref/heads/main"
    service = _service(github_token=GITHUB_TOKEN, transport=transport)
    status, body = service.process({"edits": [{"key": "landing.s1.heading", "value": "x"}]})
    assert status == 502
    assert body["error"] == "github_api_error"
    assert GITHUB_TOKEN not in json.dumps(body)


def test_publish_rejects_dot_segment_repos_and_adds_branch_suffix() -> None:
    transport = FakeGitHubTransport()
    for bad_repo in ("owner/..", "./repo", "owner/.", "../repo", "owner/...", ".../repo"):
        service = _service(github_token=GITHUB_TOKEN, transport=transport, github_repo=bad_repo)
        status, body = service.process({"edits": [{"key": "landing.s1.heading", "value": "x"}]})
        assert status == 500, (bad_repo, status, body)
        assert body["error"] == "invalid_repo", (bad_repo, body)
    assert transport.calls == []

    # Same timestamp produces valid 4-hex suffixed branch names (no deterministic collision).
    from datetime import datetime, timezone
    fixed_now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
    edits, msg, mode = copy_editor.validate_edit_request(
        {"edits": [{"key": "landing.s1.heading", "value": "x"}]},
        SYNTHETIC_MANIFEST["keys"],
    )
    branches = set()
    for _ in range(5):
        res = copy_editor.publish_via_github(
            transport=FakeGitHubTransport(),
            repo="dion-hagan/wolfepack",
            github_token=GITHUB_TOKEN,
            edits=edits,
            message=msg,
            publish_mode=mode,
            now=fixed_now,
        )
        assert re.fullmatch(r"copy-edit/20261231-120000-[0-9a-f]{4}", res["branch"])
        branches.add(res["branch"])
    assert len(branches) > 1


# ---------------------------------------------------------------------------
# 4. Server HTTP wiring: auth matrix, rate limit, payload limits (loopback)
# ---------------------------------------------------------------------------


def test_status_returns_503_when_editor_disabled(tmp_path: pathlib.Path) -> None:
    dist = _make_dist(tmp_path)
    srv, base = _start_server(dist, tmp_path / "waitlist.db")
    try:
        st, _, body = _http_request(f"{base}/api/admin/copy-edit/status")
        assert st == 503
        assert json.loads(body)["error"] == "copy_edit_disabled"
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit", method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"edits": [{"key": "landing.s1.heading", "value": "x"}]}).encode(),
        )
        assert st == 503
        assert json.loads(body)["error"] == "copy_edit_disabled"
    finally:
        srv.shutdown()
        srv.server_close()


def test_status_reports_state_without_leaking_token(tmp_path: pathlib.Path) -> None:
    dist = _make_dist(tmp_path)
    srv, base = _start_server(dist, tmp_path / "waitlist.db", editor_token=EDITOR_TOKEN)
    try:
        st, _, body = _http_request(f"{base}/api/admin/copy-edit/status")
        assert st == 200
        data = json.loads(body)
        assert data == {
            "ok": True,
            "enabled": True,
            "local_edit": False,
            "authenticated": False,
            "repo": "dion-hagan/wolfepack",
            "key_count": len(SYNTHETIC_MANIFEST["keys"]),
        }
        assert EDITOR_TOKEN not in body.decode("utf-8")

        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit/status", headers=_bearer(EDITOR_TOKEN)
        )
        assert st == 200
        assert json.loads(body)["authenticated"] is True
        assert EDITOR_TOKEN not in body.decode("utf-8")
    finally:
        srv.shutdown()
        srv.server_close()


def test_post_auth_matrix(tmp_path: pathlib.Path) -> None:
    dist = _make_dist(tmp_path)
    srv, base = _start_server(dist, tmp_path / "waitlist.db", editor_token=EDITOR_TOKEN)
    try:
        headers = {"Content-Type": "application/json", "X-Wolfepack-Copy-Edit": "1"}
        payload = json.dumps({"edits": [{"key": "landing.s1.heading", "value": "x"}]}).encode()

        st, hdrs, body = _http_request(f"{base}/api/admin/copy-edit", method="POST", headers=headers, body=payload)
        assert st == 401
        assert json.loads(body)["error"] == "unauthorized"
        assert hdrs.get("www-authenticate", "").startswith("Bearer")

        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit", method="POST",
            headers={**headers, **_bearer("wrong-token")}, body=payload,
        )
        assert st == 401
        assert json.loads(body)["error"] == "unauthorized"

        # Non-ASCII Bearer value must return clean 401 (never 500/TypeError).
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit", method="POST",
            headers={**headers, **_bearer("caf\u00e9-token")}, body=payload,
        )
        assert st == 401
        assert json.loads(body)["error"] == "unauthorized"
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit/status",
            headers=_bearer("caf\u00e9-token"),
        )
        assert st == 200
        assert json.loads(body)["authenticated"] is False

        # Valid auth passes the gate; validation then rejects the unknown key.
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit", method="POST",
            headers={**headers, **_bearer(EDITOR_TOKEN)},
            body=json.dumps({"edits": [{"key": "landing.nope", "value": "x"}]}).encode(),
        )
        assert st == 400
        assert json.loads(body)["error"] == "unknown_key"
    finally:
        srv.shutdown()
        srv.server_close()


def test_post_rate_limit_returns_429(tmp_path: pathlib.Path) -> None:
    dist = _make_dist(tmp_path)
    srv, base = _start_server(
        dist, tmp_path / "waitlist.db",
        editor_token=EDITOR_TOKEN, copy_edit_rate_limit_max=2,
    )
    try:
        headers = {
            "Content-Type": "application/json",
            "X-Wolfepack-Copy-Edit": "1",
            **_bearer(EDITOR_TOKEN),
        }
        body = json.dumps({"edits": [{"key": "landing.nope", "value": "x"}]}).encode()
        st1, _, _ = _http_request(f"{base}/api/admin/copy-edit", method="POST", headers=headers, body=body)
        st2, _, _ = _http_request(f"{base}/api/admin/copy-edit", method="POST", headers=headers, body=body)
        assert (st1, st2) == (400, 400)
        st3, hdrs, body3 = _http_request(f"{base}/api/admin/copy-edit", method="POST", headers=headers, body=body)
        assert st3 == 429
        assert json.loads(body3)["error"] == "rate_limited"
        assert hdrs.get("retry-after")
    finally:
        srv.shutdown()
        srv.server_close()


def test_post_payload_limits(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist = _make_dist(tmp_path)
    srv, base = _start_server(dist, tmp_path / "waitlist.db", editor_token=EDITOR_TOKEN)
    try:
        headers = {
            "Content-Type": "application/json",
            "X-Wolfepack-Copy-Edit": "1",
            **_bearer(EDITOR_TOKEN),
        }
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit", method="POST", headers=headers,
            body=b"{not json",
        )
        assert st == 400
        assert json.loads(body)["error"] == "invalid_json"

        # Shrink the ceiling so the oversized-body path is exercised without a
        # multi-hundred-KB upload race against a server that never reads it.
        monkeypatch.setattr(site_server.copy_editor, "MAX_COPY_BODY_BYTES", 64)
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit", method="POST", headers=headers,
            body=b'{"edits": [' + b"x" * 200 + b"]}",
        )
        assert st == 413
        assert json.loads(body)["error"] == "payload_too_large"
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 5. --local-edit mode: loopback guard + unauthenticated local apply
# ---------------------------------------------------------------------------


def test_local_edit_refuses_non_loopback_bind(tmp_path: pathlib.Path) -> None:
    dist = _make_dist(tmp_path)
    for bad_host in ("0.0.0.0", "192.168.1.5", ""):
        with pytest.raises(ValueError, match="loopback"):
            site_server.create_server(
                dist_dir=dist, db_path=tmp_path / "guard.db", host=bad_host, port=0,
                local_edit=True,
            )
    assert "127.0.0.1" in site_server.LOOPBACK_HOSTS
    assert "::1" in site_server.LOOPBACK_HOSTS
    assert "localhost" in site_server.LOOPBACK_HOSTS


def test_local_edit_http_no_auth_patches_content_and_runs_build(tmp_path: pathlib.Path) -> None:
    content_dir = tmp_path / "content"
    shutil.copytree(CONTENT_DIR, content_dir)
    dist = _make_dist(tmp_path)
    runner = FakeBuildRunner()
    srv, base = _start_server(
        dist, tmp_path / "waitlist.db",
        local_edit=True, content_dir=content_dir, copy_editor_build_runner=runner,
    )
    try:
        st, _, body = _http_request(f"{base}/api/admin/copy-edit/status")
        assert st == 200
        data = json.loads(body)
        assert data["local_edit"] is True
        assert data["enabled"] is True
        assert data["authenticated"] is True

        payload = json.dumps({
            "edits": [
                {"key": "landing.s1.heading", "value": "Founder rewritten <script>x</script>"},
                {"key": "founder.hero.title", "value": "<em>Founder</em> title"},
            ],
            "message": "local e2e",
        }).encode()
        # Missing CSRF header or non-loopback Origin is rejected with 403.
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit", method="POST",
            headers={"Content-Type": "application/json"}, body=payload,
        )
        assert st == 403
        assert json.loads(body)["error"] == "csrf_rejected"

        for bad_origin in (
            "https://evil.example",
            "http://evil.example",
            "http://127.0.0.1.evil.example",
            "null",
            "https://localhost:8080",
            "http://localhost:badport",
        ):
            st, _, body = _http_request(
                f"{base}/api/admin/copy-edit", method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Wolfepack-Copy-Edit": "1",
                    "Origin": bad_origin,
                },
                body=payload,
            )
            assert st == 403, (bad_origin, st, body)
            assert json.loads(body)["error"] == "csrf_rejected"

        # No Authorization header at all: local mode requires no auth when CSRF header is set.
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit", method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Wolfepack-Copy-Edit": "1",
                "Origin": "http://127.0.0.1:8080",
            },
            body=payload,
        )
        assert st == 200, body
        data = json.loads(body)
        assert data["ok"] is True
        assert data["mode"] == "local"
        assert data["rebuilt"] is True
        assert data["files_updated"] == ["site/content/landing.json", "site/content/founder.json"]

        landing = json.loads((content_dir / "landing.json").read_text(encoding="utf-8"))
        # Text-mode sanitization strips tag shapes; the rest of the value survives.
        assert landing["s1.heading"]["value"] == "Founder rewritten x"
        assert "<script>" not in (content_dir / "landing.json").read_text(encoding="utf-8")
        founder = json.loads((content_dir / "founder.json").read_text(encoding="utf-8"))
        assert founder["hero.title"]["value"] == "<em>Founder</em> title"
        # Untouched keys survive verbatim.
        assert landing["hero.deck"]["value"]

        assert len(runner.calls) == 1
        build_py, ran_content, ran_out = runner.calls[0]
        assert pathlib.Path(build_py).name == "build.py"
        assert pathlib.Path(ran_content).resolve() == content_dir.resolve()
        assert pathlib.Path(ran_out).resolve() == dist.resolve()

        # Serialized deterministically: sorted keys, indent 2, LF, trailing newline.
        raw = (content_dir / "landing.json").read_bytes()
        assert b"\r" not in raw
        assert raw.endswith(b"\n")
        assert json.loads(raw.decode("utf-8")) == landing
    finally:
        srv.shutdown()
        srv.server_close()


def test_local_edit_without_github_token_still_publishes_503(tmp_path: pathlib.Path) -> None:
    """Non-local mode with a valid editor token but no GH token -> 503, no network."""
    dist = _make_dist(tmp_path)
    srv, base = _start_server(dist, tmp_path / "waitlist.db", editor_token=EDITOR_TOKEN)
    try:
        payload = json.dumps({"edits": [{"key": "landing.s1.heading", "value": "x"}]}).encode()
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit", method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Wolfepack-Copy-Edit": "1",
                **_bearer(EDITOR_TOKEN),
            },
            body=payload,
        )
        assert st == 503
        assert json.loads(body)["error"] == "github_publisher_unconfigured"
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 6. Real-build integration: local edit -> rebuilt HTML, live content intact
# ---------------------------------------------------------------------------


def test_real_manifest_loads_and_local_edit_rebuilds_in_temp_dir(
    tmp_path: pathlib.Path, real_dist: pathlib.Path
) -> None:
    manifest = copy_editor.load_copy_manifest(real_dist / "copy-manifest.json")
    assert "landing.s1.heading" in manifest
    assert manifest["landing.s1.heading"]["mode"] == "text"

    content_dir = tmp_path / "content"
    shutil.copytree(CONTENT_DIR, content_dir)
    out_dir = tmp_path / "dist_rebuilt"
    live_hashes = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(CONTENT_DIR.glob("*.json"))
    }

    service = copy_editor.CopyEditorService(
        manifest=manifest,
        content_dir=content_dir,
        dist_dir=out_dir,
        local_edit=True,
        build_py=SITE_DIR / "build.py",
    )
    status, body = service.process({
        "edits": [{
            "key": "landing.s1.heading",
            "value": "Sovereignty headline edited <script>alert(1)</script>",
        }],
        "message": "wp-643.40 e2e",
    })
    assert status == 200, body
    assert body["ok"] is True and body["rebuilt"] is True

    html = (out_dir / "index.html").read_text(encoding="utf-8")
    assert "landing.s1.heading" in html
    assert "Sovereignty headline edited alert(1)" in html
    assert "<script>alert(1)</script>" not in html

    # Live site/content/ untouched (the edit landed only in the temp copy).
    after = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(CONTENT_DIR.glob("*.json"))
    }
    assert after == live_hashes


# ---------------------------------------------------------------------------
# 7. Zero public overhead + deploy-spec hygiene
# ---------------------------------------------------------------------------


def test_zero_public_overhead_html_csp_and_lazy_script(
    tmp_path: pathlib.Path, real_dist: pathlib.Path
) -> None:
    # Served HTML must never reference the editor, and the CSP must stay strict.
    srv, base = _start_server(real_dist, tmp_path / "waitlist.db")
    try:
        st, hdrs, body = _http_request(f"{base}/")
        assert st == 200
        html = body.decode("utf-8")
        assert "copy-editor.js" not in html
        assert "/static/app.js" in html
        csp = hdrs.get("content-security-policy", "")
        assert "script-src 'self'" in csp
        assert "connect-src 'self'" in csp
        assert "unsafe-inline" not in csp
        assert "unsafe-eval" not in csp

        # The editor file itself is servable (static copy) but only ever fetched
        # on demand by the lazy trigger in app.js.
        st, _, body = _http_request(f"{base}/static/copy-editor.js")
        assert st == 200
        served_js = body.decode("utf-8")
        assert "__wolfepackCopyEditorLoaded" in served_js
        assert "/api/admin/copy-edit" in served_js
    finally:
        srv.shutdown()
        srv.server_close()

    app_js = (SITE_DIR / "static" / "app.js").read_text(encoding="utf-8")
    assert "__wolfepackEnableCopyEditor" in app_js
    assert "/static/copy-editor.js" in app_js
    assert "edit=1" in app_js
    assert "shiftKey" in app_js

    editor_js = (SITE_DIR / "static" / "copy-editor.js").read_text(encoding="utf-8")
    assert "document.cookie" not in editor_js
    assert "http://" not in editor_js and "https://" not in editor_js
    assert "/api/admin/copy-edit/status" in editor_js
    assert '/api/admin/copy-edit"' in editor_js or "'/api/admin/copy-edit'" in editor_js
    assert 'credentials: "omit"' in editor_js
    assert '"X-Wolfepack-Copy-Edit": "1"' in editor_js
    assert "{{term:" in editor_js


def test_do_app_yaml_declares_editor_envs_without_secrets() -> None:
    yaml = pytest.importorskip("yaml")
    do_raw = (SITE_DIR / "do-app.yaml").read_text(encoding="utf-8")
    assert "github.com/" not in do_raw
    spec = yaml.safe_load(do_raw)
    envs = {e["key"]: e for e in spec["services"][0]["envs"]}
    for key in ("SITE_EDITOR_TOKEN", "GITHUB_EDITOR_TOKEN"):
        assert key in envs, f"do-app.yaml must declare {key}"
        assert envs[key]["type"] == "SECRET"
        assert envs[key]["value"] == "", f"{key} must stay an empty placeholder"
    assert "GITHUB_REPO" in envs
    assert envs["GITHUB_REPO"]["value"] == "dion-hagan/wolfepack"
    assert envs["GITHUB_REPO"].get("type") != "SECRET"


def test_dockerfile_ships_copy_editor_module() -> None:
    df = (SITE_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert df.count("copy_editor.py") >= 2  # builder stage + runtime stage
    assert "COPY site/copy_editor.py /src/site/copy_editor.py" in df
    assert "/src/site/copy_editor.py /app/site/copy_editor.py" in df


def test_load_copy_manifest_tolerates_garbage(tmp_path: pathlib.Path) -> None:
    assert copy_editor.load_copy_manifest(tmp_path / "missing.json") == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert copy_editor.load_copy_manifest(bad) == {}
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"schema": "x"}), encoding="utf-8")
    assert copy_editor.load_copy_manifest(empty) == {}