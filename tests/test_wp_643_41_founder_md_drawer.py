"""Founder Mode Phase 3 (wp-643.41): hermetic tests for the Markdown quick-edit stack.

Covers, without touching live GitHub, DigitalOcean or `site/dist`:

  - `site/copy_editor.py` Phase 3 units: the sorted `markdown` manifest allow-list
    loader, path safety (allow-listed roots, traversal, symlinks), CRLF/trailing
    newline normalization, request validation (charset, empty, NUL, oversized,
    mode), and the GitHub read/publish flows against an injected fake transport
    (`mode="pr"` branches + PR, `mode="main"` commits, `expected_sha` conflict
    -> 409). Tokens never leak into errors or responses.
  - The real `site/build.py` manifest: every markdown entry maps to an existing
    allow-listed .md file, the JSON stays sorted/deterministic, `schema`/`pages`/
    `keys` are regression-free, and every rendered page stamps its article
    container with `data-md-source` / `data-md-file`.
  - `site/server.py` HTTP wiring on loopback: 503 when disabled, the full
    Bearer/CSRF/rate-limit/validation matrix on `GET`+`POST
    /api/admin/copy-edit/markdown`, the 512 KB body cap, and the loopback-only
    `--local-edit` guard.
  - `--local-edit` end to end in a temp repo: GET returns file + sha, POST
    atomically rewrites the .md (LF, single trailing newline), invokes the
    build runner, and rejects stale `expected_sha` with 409. A real subprocess
    rebuild in a temp repo proves the edit reaches regenerated HTML while the
    live repo's .md files stay byte-identical (SHA-256 verified).
  - Frontend hygiene: `node --check` passes, the drawer section is CSSOM-only
    (no <style> elements, no style= attributes, no innerHTML sinks, no URL
    literals) and carries the drawer hooks; Phase 2 literals stay intact.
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
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
CONTENT_DIR = SITE_DIR / "content"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"
CONCEPTS_DIR = SITE_DIR / "concepts"
EDITOR_JS = SITE_DIR / "static" / "copy-editor.js"


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


copy_editor = _load_module("wolfepack_copy_editor_643_41", SITE_DIR / "copy_editor.py")
site_server = _load_module("wolfepack_site_server_643_41", SITE_DIR / "server.py")
site_build = _load_module("wolfepack_site_build_643_41", SITE_DIR / "build.py")

EDITOR_TOKEN = "wp64341-editor-token"
GITHUB_TOKEN = "wp64341-github-token"
MD_ORIGIN = "docs/wiki/Hello-World.md"
MD_TEXT = "# Hello wp-643.41\r\n\r\nOriginal body.\r\n"
MD_BLOB_SHA = "c" * 40
MD_MAIN_SHA = "a" * 40
MD_COMMIT_SHA = "b" * 40
MD_PR_URL = "https://github.com/dion-hagan/wolfepack/pull/9"

SYNTHETIC_MANIFEST: dict[str, Any] = {
    "schema": "wolfepack-copy-manifest.v1",
    "pages": ["landing", "founder", "charter"],
    "keys": {
        "landing.s1.heading": {
            "file": "site/content/landing.json", "page": "landing",
            "key": "s1.heading", "mode": "text",
        },
    },
    "markdown": {
        "blog.hello-world": {
            "file": MD_ORIGIN, "kind": "blog",
            "route": "/blog/hello-world", "title": "Hello World",
        },
        "docs.guide": {
            "file": "docs/wiki/Guide.md", "kind": "doc",
            "route": "/docs/guide", "title": "Guide",
        },
        "concepts.sovereignty": {
            "file": "site/concepts/pages/sovereignty.md", "kind": "concept",
            "route": "/docs/concepts/sovereignty", "title": "Sovereignty",
        },
    },
}


@pytest.fixture(autouse=True)
def _clean_editor_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the copy-edit stack hermetic: no ambient env can enable it."""
    for key in (
        "SITE_EDITOR_TOKEN", "GITHUB_EDITOR_TOKEN", "GITHUB_REPO",
        "SITE_LOCAL_EDIT", "SITE_CONTENT_DIR", "COPY_EDIT_RATE_LIMIT_MAX",
        "SITE_REPO_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)


# ---------------------------------------------------------------------------
# Helpers: fake GitHub transport for .md blobs, fake build runner, HTTP fixtures
# ---------------------------------------------------------------------------


class FakeGitHubTransport:
    """Injectable transport answering the Markdown Contents/Refs/PRs endpoints."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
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
        })
        if self.fail_path_suffix and parsed.path.endswith(self.fail_path_suffix):
            return self.fail_status, json.dumps({"message": "Bad credentials"}).encode()
        if method == "GET" and parsed.path.endswith("/git/ref/heads/main"):
            return 200, json.dumps({"object": {"sha": MD_MAIN_SHA}}).encode()
        if method == "POST" and parsed.path.endswith("/git/refs"):
            return 201, json.dumps({"ref": "refs/heads/copy-edit/x"}).encode()
        if method == "GET" and "/contents/" in parsed.path:
            return 200, json.dumps({
                "sha": MD_BLOB_SHA,
                "encoding": "base64",
                "content": base64.b64encode(MD_TEXT.encode("utf-8")).decode("ascii"),
            }).encode()
        if method == "PUT" and "/contents/" in parsed.path:
            return 200, json.dumps({
                "content": {"sha": "d" * 40},
                "commit": {
                    "sha": MD_COMMIT_SHA,
                    "html_url": f"https://github.com/dion-hagan/wolfepack/commit/{MD_COMMIT_SHA}",
                },
            }).encode()
        if method == "POST" and parsed.path.endswith("/pulls"):
            return 201, json.dumps({"html_url": MD_PR_URL, "number": 9}).encode()
        return 404, json.dumps({"message": "Not found"}).encode()

    def by_method(self, method: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["method"] == method]


class FakeBuildRunner:
    """Records (build_py, repo_root, dist_dir) triples from the md rebuild hook."""

    def __init__(self) -> None:
        self.calls: list[tuple[pathlib.Path, pathlib.Path, pathlib.Path]] = []

    def __call__(self, build_py: pathlib.Path, repo_root: pathlib.Path, out_dir: pathlib.Path) -> None:
        self.calls.append((pathlib.Path(build_py), pathlib.Path(repo_root), pathlib.Path(out_dir)))


def _make_dist(tmp_path: pathlib.Path, manifest: dict[str, Any] | None = None) -> pathlib.Path:
    dist = tmp_path / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text(
        '<!doctype html><html><body><article class="article-main"'
        ' data-md-source="blog.hello-world" data-md-file="docs/wiki/Hello-World.md">'
        "<h1>hi</h1></article></body></html>",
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
    shutil.copy2(EDITOR_JS, static_dir / "copy-editor.js")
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
        with urllib.request.urlopen(req, timeout=15) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()}
        return err.code, hdrs, err.read()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _md_headers(**extra: str) -> dict[str, str]:
    headers = {"X-Wolfepack-Copy-Edit": "1"}
    headers.update(extra)
    return headers


def _md_service(**kwargs: Any) -> copy_editor.MarkdownEditorService:
    kwargs.setdefault("markdown_manifest", SYNTHETIC_MANIFEST["markdown"])
    kwargs.setdefault("github_repo", "dion-hagan/wolfepack")
    return copy_editor.MarkdownEditorService(**kwargs)


@pytest.fixture(scope="module")
def real_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    """One real hermetic `build_site` run reused by the manifest/stamping tests."""
    out_dir = tmp_path_factory.mktemp("wp64341_real_dist")
    site_build.build_site(wiki_dir=WIKI_DIR, static_dir=SITE_DIR / "static", out_dir=out_dir)
    return out_dir


# ---------------------------------------------------------------------------
# 1. Manifest loading & path safety (units)
# ---------------------------------------------------------------------------


def test_load_markdown_manifest_tolerates_garbage(tmp_path: pathlib.Path) -> None:
    assert copy_editor.load_markdown_manifest(tmp_path / "missing.json") == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert copy_editor.load_markdown_manifest(bad) == {}
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"schema": "x"}), encoding="utf-8")
    assert copy_editor.load_markdown_manifest(empty) == {}
    wrong_shape = tmp_path / "shape.json"
    wrong_shape.write_text(json.dumps({"markdown": ["not", "a", "dict"]}), encoding="utf-8")
    assert copy_editor.load_markdown_manifest(wrong_shape) == {}
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"markdown": SYNTHETIC_MANIFEST["markdown"]}), encoding="utf-8")
    assert copy_editor.load_markdown_manifest(good) == SYNTHETIC_MANIFEST["markdown"]


def test_md_file_is_safe_matrix() -> None:
    safe = copy_editor._md_file_is_safe
    assert safe("docs/wiki/Hello-World.md")
    assert safe("site/concepts/pages/sovereignty.md")
    assert safe("site/concepts/deep/nested/page.md")
    # Wrong roots, traversal, absolutes, weird chars, non-.md extensions.
    for bad_path in (
        "site/content/landing.json",
        "docs/other/page.md",
        "etc/passwd.md",
        "docs/wiki/../../etc/passwd",
        "site/concepts/../../../secret.md",
        "/docs/wiki/Absolute.md",
        "docs\\wiki\\Backslash.md",
        "docs/wiki/\x00Nul.md",
        "docs/wiki/no-extension",
        "docs/wiki/.md",
        "docs/wiki/./dot.md",
        "docs/wiki/../up.md",
        "",
        None,
        42,
    ):
        assert not safe(bad_path), bad_path


def test_well_formed_markdown_entries_filters_bad_entries() -> None:
    manifest = {
        "blog.ok": {"file": "docs/wiki/Ok.md", "kind": "blog", "route": "/blog/ok", "title": "Ok"},
        # Wrong kind for its prefix.
        "blog.wrong-kind": {"file": "docs/wiki/X.md", "kind": "doc", "route": "/blog/x", "title": "X"},
        # Traversal file.
        "docs.traversal": {"file": "docs/wiki/../../etc/passwd", "kind": "doc", "route": "/docs/t", "title": "T"},
        # Bad route.
        "concepts.bad-route": {"file": "site/concepts/pages/c.md", "kind": "concept", "route": "//evil", "title": "C"},
        # Non-dict entry and invalid key.
        "docs.not-dict": "nope",
        "Bad-Key": {"file": "docs/wiki/B.md", "kind": "doc", "route": "/docs/b", "title": "B"},
        "docs.ok": {"file": "docs/wiki/Guide.md", "kind": "doc", "route": "/docs/guide", "title": "Guide"},
    }
    cleaned = copy_editor._well_formed_markdown_entries(manifest)
    assert set(cleaned) == {"blog.ok", "docs.ok"}
    assert cleaned["blog.ok"]["file"] == "docs/wiki/Ok.md"


def test_resolve_markdown_file_blocks_traversal(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "repo"
    (root / "docs" / "wiki").mkdir(parents=True)
    resolved = copy_editor._resolve_markdown_file(root, "docs/wiki/Hello-World.md")
    assert resolved == (root / "docs" / "wiki" / "Hello-World.md").resolve()
    with pytest.raises(copy_editor.CopyEditError) as exc:
        copy_editor._resolve_markdown_file(root, "docs/wiki/../../outside.md")
    assert exc.value.status == 400
    assert exc.value.code == "invalid_md_file"


def test_resolve_markdown_file_rejects_symlink(tmp_path: pathlib.Path) -> None:
    root = tmp_path / "repo"
    (root / "docs" / "wiki").mkdir(parents=True)
    (root / "outside").mkdir()
    target = root / "outside" / "evil.md"
    target.write_text("x", encoding="utf-8")
    link = root / "docs" / "wiki" / "Evil.md"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform/configuration")
    with pytest.raises(copy_editor.CopyEditError) as exc:
        copy_editor._resolve_markdown_file(root, "docs/wiki/Evil.md")
    assert exc.value.status == 400
    assert exc.value.code == "md_symlink_rejected"


def test_normalize_markdown_content() -> None:
    normalize = copy_editor.normalize_markdown_content
    assert normalize("a\r\nb\r\n") == "a\nb\n"
    assert normalize("a\rb\r") == "a\nb\n"
    assert normalize("a\n\n\n") == "a\n"
    assert normalize("a") == "a\n"
    assert normalize("# H\n\ntext\n") == "# H\n\ntext\n"
    # Internal blank lines survive; only the trailing run collapses.
    assert normalize("a\n\n\nb\n\n\n") == "a\n\n\nb\n"


# ---------------------------------------------------------------------------
# 2. Request validation (units)
# ---------------------------------------------------------------------------


def _valid_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "key": "blog.hello-world",
        "content": "Edited body\r\n",
        "expected_sha": MD_BLOB_SHA,
        "message": "tighten the intro",
        "mode": "pr",
    }
    payload.update(overrides)
    return payload


def test_validate_markdown_request_accepts_and_normalizes() -> None:
    manifest = copy_editor._well_formed_markdown_entries(SYNTHETIC_MANIFEST["markdown"])
    key, entry, content, sha, message, mode = copy_editor.validate_markdown_request(
        _valid_payload(), manifest
    )
    assert key == "blog.hello-world"
    assert entry["file"] == MD_ORIGIN
    assert content == "Edited body\n"  # CRLF -> LF, single trailing newline
    assert sha == MD_BLOB_SHA
    assert message == "tighten the intro"
    assert mode == "pr"

    # An over-long message truncates to MAX_MESSAGE_LEN; control characters
    # (BEL here) are stripped from the note.
    _, _, _, _, message2, mode2 = copy_editor.validate_markdown_request(
        _valid_payload(message="x" * 500 + "\x07bell"), manifest
    )
    assert mode2 == "pr"
    assert len(message2) <= copy_editor.MAX_MESSAGE_LEN
    assert "\x07" not in message2

    _, _, _, _, _, mode3 = copy_editor.validate_markdown_request(
        {k: v for k, v in _valid_payload().items() if k != "mode"}, manifest
    )
    assert mode3 == "pr"


def test_validate_markdown_request_rejects_bad_payloads() -> None:
    manifest = copy_editor._well_formed_markdown_entries(SYNTHETIC_MANIFEST["markdown"])

    def _expect(payload: Any, code: str) -> None:
        with pytest.raises(copy_editor.CopyEditError) as exc:
            copy_editor.validate_markdown_request(payload, manifest)
        assert exc.value.status == 400, (code, exc.value.status)
        assert exc.value.code == code, (code, exc.value.code)

    _expect("not-a-dict", "invalid_payload")
    _expect(_valid_payload(key=""), "invalid_payload")
    _expect(_valid_payload(key="../etc/passwd"), "invalid_key")
    _expect(_valid_payload(key="Blog.Hello"), "invalid_key")
    _expect(_valid_payload(key="blog..x"), "invalid_key")
    _expect(_valid_payload(key="blog.<script>"), "invalid_key")
    _expect(_valid_payload(key="blog.nope"), "unknown_key")
    _expect(_valid_payload(content=123), "invalid_payload")
    _expect(_valid_payload(content=""), "empty_content")
    _expect(_valid_payload(content="   \n\n"), "empty_content")
    _expect(_valid_payload(content="a\x00b"), "nul_byte")
    _expect(_valid_payload(content="x" * (copy_editor.MAX_MD_CONTENT_BYTES + 1)), "content_too_large")
    _expect(_valid_payload(mode="push"), "invalid_mode")
    _expect(_valid_payload(expected_sha=123), "invalid_payload")
    _expect(_valid_payload(message=["x"]), "invalid_payload")


# ---------------------------------------------------------------------------
# 3. GitHub read & publish (fake transport; no network, no token leakage)
# ---------------------------------------------------------------------------


def test_fetch_markdown_via_github_matrix() -> None:
    fake = FakeGitHubTransport()
    content, sha = copy_editor.fetch_markdown_via_github(
        transport=fake, repo="dion-hagan/wolfepack", github_token=GITHUB_TOKEN,
        file_path=MD_ORIGIN,
    )
    assert content == MD_TEXT
    assert sha == MD_BLOB_SHA
    assert fake.calls[0]["query"] == "ref=main"

    with pytest.raises(copy_editor.CopyEditError) as exc:
        copy_editor.fetch_markdown_via_github(
            transport=fake, repo="dion-hagan/wolfepack", github_token="",
            file_path=MD_ORIGIN,
        )
    assert (exc.value.status, exc.value.code) == (503, "github_publisher_unconfigured")
    assert GITHUB_TOKEN not in str(exc.value)

    with pytest.raises(copy_editor.CopyEditError) as exc:
        copy_editor.fetch_markdown_via_github(
            transport=fake, repo="not a repo", github_token=GITHUB_TOKEN,
            file_path=MD_ORIGIN,
        )
    assert exc.value.status == 500
    assert exc.value.code == "invalid_repo"

    fake.fail_path_suffix = "Hello-World.md"  # the Contents GET for our .md blob
    with pytest.raises(copy_editor.CopyEditError) as exc:
        copy_editor.fetch_markdown_via_github(
            transport=fake, repo="dion-hagan/wolfepack", github_token=GITHUB_TOKEN,
            file_path=MD_ORIGIN,
        )
    assert exc.value.status == 502
    assert exc.value.code == "github_api_error"
    assert GITHUB_TOKEN not in str(exc.value)


def test_publish_markdown_pr_mode_creates_branch_and_pull_request() -> None:
    fake = FakeGitHubTransport()
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
    # The service normalizes upstream; the publisher commits exactly what it gets.
    result = copy_editor.publish_markdown_via_github(
        transport=fake, repo="dion-hagan/wolfepack", github_token=GITHUB_TOKEN,
        file_path=MD_ORIGIN, content="New body\n",
        expected_sha=MD_BLOB_SHA, message="fix the body", publish_mode="pr", now=now,
    )
    assert result["ok"] is True
    assert result["mode"] == "pr"
    assert result["url"] == MD_PR_URL
    assert result["files_updated"] == [MD_ORIGIN]

    methods = [c["method"] for c in fake.calls]
    assert methods == ["GET", "GET", "POST", "PUT", "POST"]
    put = fake.by_method("PUT")[0]
    assert put["path"].endswith("/contents/docs/wiki/Hello-World.md")
    assert put["body"]["branch"].startswith("copy-edit/20261231-120000-")
    branch_suffix = put["body"]["branch"].rsplit("-", 1)[-1]
    assert re.fullmatch(r"[0-9a-f]{4}", branch_suffix)
    assert put["body"]["sha"] == MD_BLOB_SHA
    assert base64.b64decode(put["body"]["content"]).decode("utf-8") == "New body\n"
    pr = fake.by_method("POST")[-1]
    assert pr["path"].endswith("/pulls")
    assert pr["body"]["head"] == put["body"]["branch"]
    assert pr["body"]["base"] == "main"
    assert "fix the body" in pr["body"]["body"]
    assert GITHUB_TOKEN not in json.dumps(result)


def test_publish_markdown_main_mode_commits_directly() -> None:
    fake = FakeGitHubTransport()
    result = copy_editor.publish_markdown_via_github(
        transport=fake, repo="dion-hagan/wolfepack", github_token=GITHUB_TOKEN,
        file_path=MD_ORIGIN, content="Straight to main\n",
        publish_mode="main", now=datetime(2026, 12, 31, tzinfo=timezone.utc),
    )
    assert result["ok"] is True
    assert result["mode"] == "main"
    assert result["branch"] == "main"
    assert result["url"].endswith(MD_COMMIT_SHA)
    # No branch creation, no PR: GET contents -> PUT contents only.
    assert [c["method"] for c in fake.calls] == ["GET", "PUT"]
    assert fake.by_method("PUT")[0]["body"]["branch"] == "main"


def test_publish_markdown_expected_sha_conflict_is_409() -> None:
    fake = FakeGitHubTransport()
    with pytest.raises(copy_editor.CopyEditError) as exc:
        copy_editor.publish_markdown_via_github(
            transport=fake, repo="dion-hagan/wolfepack", github_token=GITHUB_TOKEN,
            file_path=MD_ORIGIN, content="conflict\n", expected_sha="f" * 40,
            publish_mode="pr",
        )
    assert exc.value.status == 409
    assert exc.value.code == "sha_mismatch"
    assert GITHUB_TOKEN not in str(exc.value)
    # Rejected before any write: only the GET contents probe ran.
    assert [c["method"] for c in fake.calls] == ["GET"]


def test_service_read_and_process_with_fake_transport(tmp_path: pathlib.Path) -> None:
    fake = FakeGitHubTransport()
    service = _md_service(
        repo_root=tmp_path, dist_dir=tmp_path / "dist",
        editor_token=EDITOR_TOKEN, github_token=GITHUB_TOKEN, transport=fake,
    )
    assert service.enabled is True
    assert service.key_count == 3

    status, body = service.read("blog.hello-world")
    assert status == 200, body
    assert body == {
        "ok": True, "key": "blog.hello-world", "file": MD_ORIGIN, "kind": "blog",
        "route": "/blog/hello-world", "title": "Hello World",
        "content": MD_TEXT, "sha": MD_BLOB_SHA,
    }

    status, body = service.read("blog.nope")
    assert status == 400
    assert body["error"] == "unknown_key"
    status, body = service.read("blog..x")
    assert status == 400
    assert body["error"] == "invalid_key"
    status, body = service.read("")
    assert status == 400
    assert body["error"] == "invalid_key"
    status, body = service.read(None)
    assert status == 400

    status, body = service.process(_valid_payload(content="Published body\n"))
    assert status == 200, body
    assert body["ok"] is True and body["mode"] == "pr" and body["url"] == MD_PR_URL

    status, body = service.process(_valid_payload(content="stale\n", expected_sha="f" * 40))
    assert status == 409
    assert body["error"] == "sha_mismatch"

    status, body = service.process(_valid_payload(content="x" * (copy_editor.MAX_MD_CONTENT_BYTES + 1)))
    assert status == 400
    assert body["error"] == "content_too_large"


def test_service_github_mode_without_token_is_503(tmp_path: pathlib.Path) -> None:
    """Editor token set but no GitHub token: reads/publishes fail closed with 503."""
    service = _md_service(
        repo_root=tmp_path, dist_dir=tmp_path / "dist",
        editor_token=EDITOR_TOKEN, github_token="",
    )
    status, body = service.read("blog.hello-world")
    assert status == 503
    assert body["error"] == "github_publisher_unconfigured"
    assert GITHUB_TOKEN not in json.dumps(body)

    status, body = service.process(_valid_payload())
    assert status == 503
    assert body["error"] == "github_publisher_unconfigured"


def test_service_enabled_matrix(tmp_path: pathlib.Path) -> None:
    assert _md_service(repo_root=tmp_path, dist_dir=tmp_path).enabled is False
    assert _md_service(
        repo_root=tmp_path, dist_dir=tmp_path, editor_token="t"
    ).enabled is True
    assert _md_service(repo_root=tmp_path, dist_dir=tmp_path, local_edit=True).enabled is True


# ---------------------------------------------------------------------------
# 4. Real build: manifest section, stamping, Dockerfile
# ---------------------------------------------------------------------------


def test_real_markdown_manifest_sorted_and_consistent(real_dist: pathlib.Path) -> None:
    raw = (real_dist / "copy-manifest.json").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in raw

    def _reject_unsorted(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        flat = [k for k, _ in pairs]
        assert flat == sorted(flat), f"copy-manifest.json keys must be sorted, got {flat[:5]}"
        return dict(pairs)

    manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_unsorted)
    # Phase 1/2 contract unchanged.
    assert manifest["schema"] == "wolfepack-copy-manifest.v1"
    assert manifest["pages"] == ["landing", "founder", "charter"]
    assert "landing.s1.heading" in manifest["keys"]

    markdown = manifest["markdown"]
    assert isinstance(markdown, dict) and markdown, "markdown section must be populated"
    kinds: dict[str, int] = {}
    for key, entry in markdown.items():
        assert copy_editor.MD_KEY_RE.match(key), key
        prefix = key.split(".", 1)[0]
        assert entry["kind"] == copy_editor.MD_KIND_BY_PREFIX[prefix], key
        assert copy_editor._md_file_is_safe(entry["file"]), (key, entry["file"])
        assert (REPO_ROOT / entry["file"]).is_file(), (key, entry["file"])
        assert entry["route"].startswith("/") and not entry["route"].startswith("//"), key
        assert isinstance(entry["title"], str) and entry["title"], key
        assert set(entry) == {"file", "kind", "route", "title"}, key
        kinds[entry["kind"]] = kinds.get(entry["kind"], 0) + 1
    # The live site has blog posts, docs and concepts; every kind must appear.
    assert set(kinds) == {"blog", "doc", "concept"}, kinds
    # Deterministic: re-serializing sorted produces the identical bytes.
    reserialized = (
        json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    ).encode("utf-8")
    assert reserialized == raw


def test_real_pages_carry_md_stamps(real_dist: pathlib.Path) -> None:
    markdown = copy_editor.load_markdown_manifest(real_dist / "copy-manifest.json")
    assert markdown, "no markdown entries in the real manifest"
    for key, entry in markdown.items():
        dist_page = real_dist / entry["route"].strip("/") / "index.html"
        assert dist_page.is_file(), f"{key}: missing rendered page {dist_page}"
        html = dist_page.read_text(encoding="utf-8")
        assert html.count(f'data-md-source="{key}"') == 1, key
        assert f'data-md-file="{entry["file"]}"' in html, key
        # Zero visible change: the stamp rides on an existing container attribute.
        assert "<article" in html, key


def test_dockerfile_copies_md_sources() -> None:
    dockerfile = (SITE_DIR / "Dockerfile").read_text(encoding="utf-8")
    # Builder stage still copies the Markdown sources the Phase 3 rebuild needs.
    assert "COPY docs/wiki /src/docs/wiki" in dockerfile
    assert "COPY site/concepts /src/site/concepts" in dockerfile
    assert "COPY site/content /src/site/content" in dockerfile
    # Runtime ships only the compiled dist + server modules (no repo sources).
    assert "COPY site/copy_editor.py /src/site/copy_editor.py" in dockerfile
    assert "/src/site/copy_editor.py /app/site/copy_editor.py" in dockerfile
    assert "COPY --from=builder --chown=wolfepack:wolfepack /src/site/dist /app/site/dist" in dockerfile


# ---------------------------------------------------------------------------
# 5. HTTP matrix: 503 / CSRF / Bearer / rate limit / validation (GitHub mode)
# ---------------------------------------------------------------------------


def test_md_endpoints_503_when_disabled(tmp_path: pathlib.Path) -> None:
    dist = _make_dist(tmp_path)
    srv, base = _start_server(dist, tmp_path / "waitlist.db")
    try:
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit/markdown?key=blog.hello-world",
            headers=_md_headers(),
        )
        assert st == 503
        assert json.loads(body)["error"] == "copy_edit_disabled"

        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit/markdown", method="POST",
            headers={**_md_headers(), "Content-Type": "application/json"},
            body=json.dumps(_valid_payload()).encode(),
        )
        assert st == 503
        assert json.loads(body)["error"] == "copy_edit_disabled"
    finally:
        srv.shutdown()
        srv.server_close()


def test_md_get_auth_and_csrf_matrix(tmp_path: pathlib.Path) -> None:
    dist = _make_dist(tmp_path)
    fake = FakeGitHubTransport()
    srv, base = _start_server(
        dist, tmp_path / "waitlist.db",
        editor_token=EDITOR_TOKEN, github_token=GITHUB_TOKEN,
        copy_editor_transport=fake, copy_edit_rate_limit_max=100,
    )
    url = f"{base}/api/admin/copy-edit/markdown?key=blog.hello-world"
    try:
        # Missing CSRF header -> 403 even with a valid Bearer.
        st, _, body = _http_request(url, headers=_bearer(EDITOR_TOKEN))
        assert st == 403
        assert json.loads(body)["error"] == "csrf_rejected"

        # CSRF header but no/wrong/non-ASCII Bearer -> clean 401 + challenge.
        st, hdrs, body = _http_request(url, headers=_md_headers())
        assert st == 401
        assert json.loads(body)["error"] == "unauthorized"
        assert hdrs.get("www-authenticate", "").startswith("Bearer")
        st, _, body = _http_request(url, headers={**_md_headers(), **_bearer("wrong")})
        assert st == 401
        st, _, body = _http_request(url, headers={**_md_headers(), **_bearer("café-token")})
        assert st == 401
        assert json.loads(body)["error"] == "unauthorized"

        # Valid auth -> 200 with the allow-listed content + blob sha, no token leak.
        st, _, body = _http_request(
            url, headers={**_md_headers(), **_bearer(EDITOR_TOKEN)}
        )
        assert st == 200, body
        data = json.loads(body)
        assert data["ok"] is True
        assert data["key"] == "blog.hello-world"
        assert data["file"] == MD_ORIGIN
        assert data["kind"] == "blog"
        assert data["route"] == "/blog/hello-world"
        assert data["content"] == MD_TEXT
        assert data["sha"] == MD_BLOB_SHA
        assert EDITOR_TOKEN not in body.decode("utf-8")
    finally:
        srv.shutdown()
        srv.server_close()


def test_md_get_unknown_and_invalid_keys(tmp_path: pathlib.Path) -> None:
    dist = _make_dist(tmp_path)
    fake = FakeGitHubTransport()
    srv, base = _start_server(
        dist, tmp_path / "waitlist.db",
        editor_token=EDITOR_TOKEN, copy_editor_transport=fake,
        copy_edit_rate_limit_max=100,
    )
    try:
        headers = {**_md_headers(), **_bearer(EDITOR_TOKEN)}
        for query, code in (
            ("key=blog.nope", "unknown_key"),
            ("key=docs/wiki/Hello-World.md", "invalid_key"),
            ("key=blog...x", "invalid_key"),
            ("key=", "invalid_key"),
        ):
            st, _, body = _http_request(
                f"{base}/api/admin/copy-edit/markdown?{query}", headers=headers
            )
            assert st == 400, (query, st, body)
            assert json.loads(body)["error"] == code, query
        # No network round-trip happened for rejected keys.
        assert fake.calls == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_md_post_auth_and_validation_matrix(tmp_path: pathlib.Path) -> None:
    dist = _make_dist(tmp_path)
    fake = FakeGitHubTransport()
    srv, base = _start_server(
        dist, tmp_path / "waitlist.db",
        editor_token=EDITOR_TOKEN, github_token=GITHUB_TOKEN,
        copy_editor_transport=fake, copy_edit_rate_limit_max=200,
    )
    url = f"{base}/api/admin/copy-edit/markdown"
    try:
        json_headers = {"Content-Type": "application/json"}

        # CSRF gate first: no custom header -> 403 even with a valid Bearer.
        st, _, body = _http_request(
            url, method="POST",
            headers={**json_headers, **_bearer(EDITOR_TOKEN)},
            body=json.dumps(_valid_payload()).encode(),
        )
        assert st == 403
        assert json.loads(body)["error"] == "csrf_rejected"

        # Then auth: no / wrong / non-ASCII Bearer -> 401.
        st, hdrs, _ = _http_request(
            url, method="POST", headers=_md_headers(**json_headers),
            body=json.dumps(_valid_payload()).encode(),
        )
        assert st == 401
        assert hdrs.get("www-authenticate", "").startswith("Bearer")
        st, _, body = _http_request(
            url, method="POST", headers={**_md_headers(**json_headers), **_bearer("wrong")},
            body=json.dumps(_valid_payload()).encode(),
        )
        assert st == 401
        st, _, body = _http_request(
            url, method="POST", headers={**_md_headers(**json_headers), **_bearer("café-token")},
            body=json.dumps(_valid_payload()).encode(),
        )
        assert st == 401

        authed = {**_md_headers(**json_headers), **_bearer(EDITOR_TOKEN)}
        for payload, code in (
            (_valid_payload(key="blog.nope"), "unknown_key"),
            (_valid_payload(key="../../etc/passwd"), "invalid_key"),
            (_valid_payload(content=""), "empty_content"),
            (_valid_payload(content="a\x00b"), "nul_byte"),
            (_valid_payload(content="x" * (copy_editor.MAX_MD_CONTENT_BYTES + 1)), "content_too_large"),
            (_valid_payload(mode="push"), "invalid_mode"),
            (_valid_payload(expected_sha="f" * 40), "sha_mismatch"),
        ):
            st, _, body = _http_request(
                url, method="POST", headers=authed, body=json.dumps(payload).encode()
            )
            assert st == (409 if code == "sha_mismatch" else 400), (code, st, body)
            assert json.loads(body)["error"] == code, code

        # Valid PR-mode publish through the fake transport.
        st, _, body = _http_request(
            url, method="POST", headers=authed,
            body=json.dumps(_valid_payload(content="Published via HTTP\n")).encode(),
        )
        assert st == 200, body
        data = json.loads(body)
        assert data["ok"] is True and data["mode"] == "pr" and data["url"] == MD_PR_URL
        assert EDITOR_TOKEN not in body.decode("utf-8")

        # main mode commits straight to main.
        st, _, body = _http_request(
            url, method="POST", headers=authed,
            body=json.dumps(_valid_payload(content="Straight\n", mode="main")).encode(),
        )
        assert st == 200, body
        assert json.loads(body)["branch"] == "main"
    finally:
        srv.shutdown()
        srv.server_close()


def test_md_post_body_limits(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dist = _make_dist(tmp_path)
    fake = FakeGitHubTransport()
    srv, base = _start_server(
        dist, tmp_path / "waitlist.db",
        editor_token=EDITOR_TOKEN, github_token=GITHUB_TOKEN,
        copy_editor_transport=fake, copy_edit_rate_limit_max=100,
    )
    url = f"{base}/api/admin/copy-edit/markdown"
    try:
        headers = {**_md_headers(), "Content-Type": "application/json", **_bearer(EDITOR_TOKEN)}
        st, _, body = _http_request(
            url, method="POST", headers=headers, body=b"{not json"
        )
        assert st == 400
        assert json.loads(body)["error"] == "invalid_json"

        # Shrink the ceiling so the oversized-body path is exercised hermetically.
        monkeypatch.setattr(site_server.copy_editor, "MAX_MD_BODY_BYTES", 64)
        st, _, body = _http_request(
            url, method="POST", headers=headers,
            body=b'{"key": "blog.hello-world", "content": "' + b"x" * 200 + b'"}',
        )
        assert st == 413
        assert json.loads(body)["error"] == "payload_too_large"
    finally:
        srv.shutdown()
        srv.server_close()


def test_md_rate_limit_returns_429(tmp_path: pathlib.Path) -> None:
    dist = _make_dist(tmp_path)
    fake = FakeGitHubTransport()
    srv, base = _start_server(
        dist, tmp_path / "waitlist.db",
        editor_token=EDITOR_TOKEN, copy_editor_transport=fake,
        copy_edit_rate_limit_max=2,
    )
    url = f"{base}/api/admin/copy-edit/markdown?key=blog.nope"
    headers = {**_md_headers(), **_bearer(EDITOR_TOKEN)}
    try:
        st1, _, _ = _http_request(url, headers=headers)
        st2, _, _ = _http_request(url, headers=headers)
        assert (st1, st2) == (400, 400)
        st3, hdrs, body3 = _http_request(url, headers=headers)
        assert st3 == 429
        assert json.loads(body3)["error"] == "rate_limited"
        assert hdrs.get("retry-after")
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 6. --local-edit mode: loopback writer + real rebuild in a temp repo
# ---------------------------------------------------------------------------


def _temp_repo(tmp_path: pathlib.Path) -> pathlib.Path:
    repo = tmp_path / "repo"
    (repo / "docs" / "wiki").mkdir(parents=True)
    (repo / "site" / "concepts" / "pages").mkdir(parents=True)
    with open(repo / "docs" / "wiki" / "Hello-World.md", "w", encoding="utf-8", newline="") as fh:
        fh.write(MD_TEXT)
    return repo


def test_local_edit_md_http_roundtrip(tmp_path: pathlib.Path) -> None:
    repo = _temp_repo(tmp_path)
    content_dir = tmp_path / "content"
    shutil.copytree(CONTENT_DIR, content_dir)
    dist = _make_dist(tmp_path)
    runner = FakeBuildRunner()
    srv, base = _start_server(
        dist, tmp_path / "waitlist.db",
        local_edit=True, repo_root=repo, content_dir=content_dir,
        copy_editor_build_runner=runner, copy_edit_rate_limit_max=200,
    )
    md_file = repo / MD_ORIGIN
    try:
        # GET needs the CSRF header but no token in local mode.
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit/markdown?key=blog.hello-world",
            headers=_md_headers(),
        )
        assert st == 200, body
        data = json.loads(body)
        assert data["content"] == MD_TEXT
        assert data["sha"] == hashlib.sha256(md_file.read_bytes()).hexdigest()

        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit/markdown?key=blog.hello-world"
        )
        assert st == 403  # missing CSRF header even locally
        assert json.loads(body)["error"] == "csrf_rejected"

        # POST: bad Origin rejected, loopback Origin accepted, no auth needed.
        payload = json.dumps({
            "key": "blog.hello-world",
            "content": "Edited\r\n\r\nsecond line\r\n\r\n\r\n",
            "expected_sha": data["sha"],
            "message": "local e2e",
        }).encode()
        for bad_origin in ("https://evil.example", "http://evil.example", "null"):
            st, _, body = _http_request(
                f"{base}/api/admin/copy-edit/markdown", method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Wolfepack-Copy-Edit": "1",
                    "Origin": bad_origin,
                },
                body=payload,
            )
            assert st == 403, (bad_origin, st, body)
            assert json.loads(body)["error"] == "csrf_rejected"

        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit/markdown", method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Wolfepack-Copy-Edit": "1",
                "Origin": "http://127.0.0.1:8080",
            },
            body=payload,
        )
        assert st == 200, body
        result = json.loads(body)
        assert result["ok"] is True
        assert result["mode"] == "local"
        assert result["local_edit"] is True
        assert result["rebuilt"] is True
        assert result["key"] == "blog.hello-world"
        assert result["files_updated"] == [MD_ORIGIN]
        assert result["url"] is None

        # Atomic write: CRLF -> LF, the internal blank line is content (kept),
        # and the trailing newline run collapses to exactly one.
        raw = md_file.read_bytes()
        assert raw == b"Edited\n\nsecond line\n"
        assert b"\r" not in raw

        # The rebuild hook fired once with (build.py, repo_root, dist).
        assert len(runner.calls) == 1
        build_py, ran_root, ran_out = runner.calls[0]
        assert pathlib.Path(build_py).name == "build.py"
        assert pathlib.Path(ran_root).resolve() == repo.resolve()
        assert pathlib.Path(ran_out).resolve() == dist.resolve()

        # Stale expected_sha (the file just changed) -> 409 sha_mismatch.
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit/markdown", method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Wolfepack-Copy-Edit": "1",
                "Origin": "http://127.0.0.1:8080",
            },
            body=json.dumps({
                "key": "blog.hello-world",
                "content": "stale writer\n",
                "expected_sha": data["sha"],
            }).encode(),
        )
        assert st == 409
        assert json.loads(body)["error"] == "sha_mismatch"
        assert md_file.read_bytes() == b"Edited\n\nsecond line\n"  # untouched

        # Unknown key still rejected locally.
        st, _, body = _http_request(
            f"{base}/api/admin/copy-edit/markdown", method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Wolfepack-Copy-Edit": "1",
            },
            body=json.dumps({"key": "blog.nope", "content": "x\n"}).encode(),
        )
        assert st == 400
        assert json.loads(body)["error"] == "unknown_key"
    finally:
        srv.shutdown()
        srv.server_close()


def test_local_edit_md_real_rebuild_leaves_live_repo_untouched(
    tmp_path: pathlib.Path, real_dist: pathlib.Path
) -> None:
    """Real subprocess rebuild against a temp repo copy; live .md files stay identical."""
    manifest = copy_editor.load_markdown_manifest(real_dist / "copy-manifest.json")
    # Pick a doc (not blog) key so the assertion targets the docs renderer.
    doc_key = next(k for k, e in sorted(manifest.items()) if e["kind"] == "doc")
    entry = manifest[doc_key]

    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copytree(WIKI_DIR, repo / "docs" / "wiki")
    shutil.copytree(CONCEPTS_DIR, repo / "site" / "concepts")
    content_dir = tmp_path / "content"
    shutil.copytree(CONTENT_DIR, content_dir)
    out_dir = tmp_path / "dist_rebuilt"

    live_md = sorted(
        list((REPO_ROOT / "docs" / "wiki").rglob("*.md"))
        + list(CONCEPTS_DIR.rglob("*.md"))
    )
    live_hashes = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in live_md}

    service = copy_editor.MarkdownEditorService(
        markdown_manifest=manifest,
        repo_root=repo,
        dist_dir=out_dir,
        local_edit=True,
        content_dir=content_dir,
        build_py=SITE_DIR / "build.py",
    )
    status, body = service.read(doc_key)
    assert status == 200, body
    original = body["content"]
    marker = f"Unique wp64341 paragraph {doc_key}."
    status, body = service.process({
        "key": doc_key,
        "content": original + f"\n\n{marker}\n\n",
        "expected_sha": body["sha"],
        "message": "wp-643.41 local e2e",
    })
    assert status == 200, body
    assert body["ok"] is True and body["rebuilt"] is True

    edited = (repo / entry["file"]).read_text(encoding="utf-8")
    assert marker in edited

    rendered = out_dir / entry["route"].strip("/") / "index.html"
    assert rendered.is_file()
    html = rendered.read_text(encoding="utf-8")
    assert marker in html
    assert f'data-md-source="{doc_key}"' in html

    after = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in live_md}
    assert after == live_hashes, "live repo .md files must be untouched by local edits"


# ---------------------------------------------------------------------------
# 7. Frontend: syntax + strict-CSP hygiene + drawer hooks
# ---------------------------------------------------------------------------


def test_copy_editor_js_passes_node_check() -> None:
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    proc = subprocess.run(
        ["node", "--check", str(EDITOR_JS)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr


def test_copy_editor_js_csp_and_sink_hygiene() -> None:
    js = EDITOR_JS.read_text(encoding="utf-8")
    # Phase 2 contract stays intact.
    assert "document.cookie" not in js
    assert "http://" not in js and "https://" not in js
    assert 'credentials: "omit"' in js
    assert '"X-Wolfepack-Copy-Edit": "1"' in js
    assert "{{term:" in js
    # No HTML-injection sinks or style-attribute escapes anywhere in the file.
    for forbidden in (
        "insertAdjacentHTML",
        "outerHTML",
        'createElement("style")',
        "setAttribute(\"style\"",
        "document.write",
    ):
        assert forbidden not in js, forbidden
    # The drawer section (between its banner and the Publish section) must be
    # pure CSSOM/textContent: no innerHTML at all.
    drawer_start = js.index("/* Markdown quick-edit drawer")
    publish_start = js.index("/* Publish")
    assert drawer_start < publish_start
    drawer_section = js[drawer_start:publish_start]
    assert "innerHTML" not in drawer_section


def test_copy_editor_js_drawer_hooks() -> None:
    js = EDITOR_JS.read_text(encoding="utf-8")
    # The pill gains the entry point only on stamped pages, and init() collects
    # the stamp even when the page has no [data-copy-key] blocks.
    assert 'document.querySelector("[data-md-source]")' in js
    assert 'state.mdKey = mdEl.getAttribute("data-md-source")' in js
    assert 'button("Edit Markdown", openMdDrawer)' in js
    assert "if (!state.blocks.length && !state.mdKey) return;" in js
    # Drawer chrome + behaviour hooks.
    assert 'panel.setAttribute("role", "dialog")' in js
    assert 'translateX(100%)' in js
    assert 'ev.key === "Escape"' in js
    assert "MD_URL + \"?key=\" + encodeURIComponent(state.mdKey)" in js
    assert "expected_sha: md.sha" in js
    assert 'mode: state.localEdit ? "pr" : md.mode' in js
    # Publish target toggle + local-edit awareness.
    assert 'button("Open PR", function () { setMdPublishMode("pr"); })' in js
    assert 'button("Commit to main", function () { setMdPublishMode("main"); })' in js
    assert "if (!state.localEdit) {" in js
    # Live counts + dirty state + revert.
    assert 'lines + " lines · " + chars + " chars"' in js
    assert "unsaved changes" in js
    assert "function revertMd()" in js
    # Diff renderer is bounded and textContent-based.
    assert "MD_MAX_DIFF_LINES" in js
    assert "function computeLineDiff(" in js
    assert "function renderMdDiff(" in js
    # File badge shows the repo-relative source; the drawer never injects markup.
    assert 'make("code", md.file)' in js