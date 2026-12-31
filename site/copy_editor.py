#!/usr/bin/env python3
"""Founder Mode Phase 2 (wp-643.40): server-side copy editing for the public site.

Validation, HTML sanitization, the stdlib GitHub REST publisher and the
loopback-only ``--local-edit`` writer for the editable site copy extracted by
wp-643.39 (``site/content/{landing,founder,charter}.json``, allow-listed by
``dist/copy-manifest.json``). Stdlib only: ``urllib.request``,
``hmac``-grade constant-time checks stay in ``site/server.py``; this module
adds ``base64``, ``html.parser``, ``json``, ``re``, ``subprocess``, ``os``,
``sys``, ``pathlib`` and ``datetime``.

`site/server.py` keeps thin delegations for:
  - ``GET  /api/admin/copy-edit/status``
  - ``POST /api/admin/copy-edit``

Publish modes:
  - ``pr`` (default): create ``copy-edit/<YYYYMMDD-HHMMSS>-<4hex>`` from ``main`` HEAD,
    patch the edited content JSON blobs deterministically, open a Pull Request.
  - ``main``: commit straight to ``main`` (explicit request only).
  - ``local`` (``--local-edit``, loopback bind only): patch ``site/content/*.json``
    atomically in place and rebuild ``site/dist`` via ``site/build.py``.

Founder Mode Phase 3 (wp-643.41) adds ``MarkdownEditorService``: the quick-edit
stack for the Markdown sources behind ``/blog/<slug>``, ``/docs/<slug>`` and
``/docs/concepts/<slug>`` (allow-listed by the ``markdown`` section of
``dist/copy-manifest.json``), served by ``site/server.py`` as:
  - ``GET  /api/admin/copy-edit/markdown?key=<md_key>``
  - ``POST /api/admin/copy-edit/markdown``
Same guards as Phase 2 (constant-time Bearer, CSRF header + loopback Origin in
``--local-edit``, sliding-window rate limit). ``pr``/``main`` publish modes and
the atomic local write + ``site/build.py`` rebuild mirror the copy pipeline.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Callable

DEFAULT_GITHUB_REPO = "dion-hagan/wolfepack"
GITHUB_API_BASE = "https://api.github.com"
BASE_BRANCH = "main"
COPY_PAGES = ("landing", "founder", "charter")
COPY_SCHEMA_ID = "wolfepack-copy-manifest.v1"

# Copy keys are dotted names stamped by site/build.py (e.g. "landing.s1.heading").
COPY_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

MAX_COPY_VALUE_LEN = 20_000
MAX_COPY_EDITS = 100
MAX_MESSAGE_LEN = 300
MAX_COPY_BODY_BYTES = 256 * 1024
DEFAULT_BUILD_TIMEOUT_S = 300.0
GITHUB_TIMEOUT_S = 15.0
BRANCH_PREFIX = "copy-edit/"

# Founder Mode Phase 3 (wp-643.41): Markdown quick-edit for the /blog, /docs and
# /concepts pages. Manifest keys are "<prefix>.<slug>" where the prefix maps to
# the entry kind; files are repo-relative .md sources strictly under docs/wiki/
# or site/concepts/ — never anywhere else in the repository.
MD_KIND_BY_PREFIX = {"blog": "blog", "docs": "doc", "concepts": "concept"}
MD_KEY_RE = re.compile(r"^(blog|docs|concepts)\.[A-Za-z0-9][A-Za-z0-9._-]*$")
MD_FILE_ROOTS = (("docs", "wiki"), ("site", "concepts"))
MAX_MD_CONTENT_BYTES = 400_000
MAX_MD_BODY_BYTES = 512 * 1024

# Inline-mode allow-list: only these tags survive sanitization, and `span`
# only with a class from the fixed allow-list (the classes the committed copy
# actually uses). Everything else is stripped (tag dropped, text kept).
INLINE_ALLOWED_TAGS = frozenset({"strong", "em", "code", "br", "span", "a"})
INLINE_ALLOWED_SPAN_CLASSES = frozenset({
    "meta-sep",
    "dot-sage",
    "dossier-role",
    "eyebrow-dot",
})
# Tags whose inner content is code/UI rather than copy: dropped tag AND content.
INLINE_DROP_CONTENT_TAGS = frozenset({
    "script", "style", "iframe", "object", "embed", "template", "noscript",
    "svg", "math", "form", "input", "button", "select", "textarea",
    "video", "audio", "canvas", "frame", "frameset", "applet",
})

# Tag-shaped sequences stripped from text-mode values; the build escapes any
# stray `<`/`>` at render time, so stored text can never carry live markup.
_TEXT_TAGISH_RE = re.compile(r"</?[A-Za-z][^>]*>?")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_UNSAFE_HREF_RE = re.compile(r"""[\s\x00-\x1f\x7f"'<>\\]""")


class CopyEditError(Exception):
    """Validation/publish failure carrying the HTTP status and error code."""

    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.status = int(status)
        self.code = code
        self.message = message or code


def load_copy_manifest(manifest_path: pathlib.Path) -> dict[str, dict[str, str]]:
    """Load the Phase 1 build manifest; tolerate a missing/invalid file as empty."""
    path = pathlib.Path(manifest_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    keys = data.get("keys")
    return keys if isinstance(keys, dict) else {}


def _well_formed_entries(manifest: dict[str, dict[str, Any]]) -> dict[str, dict[str, str]]:
    """Keep only manifest entries with a usable `{file, page, key, mode}` shape."""
    cleaned: dict[str, dict[str, str]] = {}
    for full_key, entry in manifest.items():
        if not isinstance(full_key, str) or not isinstance(entry, dict):
            continue
        page = entry.get("page")
        key = entry.get("key")
        mode = entry.get("mode")
        if page not in COPY_PAGES or not isinstance(key, str) or mode not in ("text", "inline"):
            continue
        if full_key != f"{page}.{key}":
            continue
        cleaned[full_key] = {
            "file": f"site/content/{page}.json",
            "page": page,
            "key": key,
            "mode": mode,
        }
    return cleaned


def sanitize_text_value(value: str) -> str:
    """Sanitize a `text`-mode copy value per the build contract (wp-643.39).

    Strips control characters and tag-shaped sequences (`<script>`, `</b>`, ...);
    stray `<`/`>` that are not tag-shaped pass through and are escaped by
    `site/build.py` at render time, so a stored value can never carry live
    markup. HTML entities (`&middot;`, ...) are kept verbatim, matching the
    committed content files.
    """
    cleaned = value.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
    cleaned = _TEXT_TAGISH_RE.sub("", cleaned)
    return cleaned.strip()


class _InlineSanitizer(HTMLParser):
    """Strict allow-list sanitizer for `inline`-mode copy fragments.

    Keeps only `strong`, `em`, `code`, `br`, allow-listed-class `span` and
    `a[href]` (https:// or same-site relative). External https links gain
    `rel="noopener noreferrer"`. `on*` attributes, `javascript:`/`data:`
    URLs, `<script>`, `<iframe>`, `<img>` and every other tag are stripped;
    tags whose content is code (script/style/...) drop their content too.
    HTML entities are preserved verbatim (`convert_charrefs=False`).
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._out: list[str] = []
        self._open_tags: list[str] = []
        self._drop_tag: str | None = None
        self._drop_depth = 0

    # -- attribute filtering ------------------------------------------------
    def _clean_attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> str:
        rendered: list[str] = []
        if tag == "span":
            for name, val in attrs:
                if name == "class" and val and val.strip() in INLINE_ALLOWED_SPAN_CLASSES:
                    rendered.append(f' class="{html.escape(val.strip(), quote=True)}"')
                    break  # one class only, allow-listed
            return "".join(rendered)
        if tag == "a":
            href = None
            for name, val in attrs:
                if name == "href" and isinstance(val, str):
                    href = val.strip()
                    break
            if href is None or not _href_is_safe(href):
                return None  # type: ignore[return-value]  (caller drops the tag)
            out = f' href="{html.escape(href, quote=True)}"'
            if href.lower().startswith("https://"):
                out += ' rel="noopener noreferrer"'
            return out
        return ""  # strong/em/code/br carry no attributes

    # -- parser hooks -------------------------------------------------------
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._drop_depth:
            if tag == self._drop_tag:
                self._drop_depth += 1
            return
        if tag in INLINE_DROP_CONTENT_TAGS:
            self._drop_tag = tag
            self._drop_depth = 1
            return
        if tag not in INLINE_ALLOWED_TAGS:
            return  # unknown tag: drop the tag, keep the text content
        clean = self._clean_attrs(tag, attrs)
        if clean is None:
            return  # a/span with rejected attributes: drop the tag, keep text
        if tag == "br":
            self._out.append("<br>")
            return
        self._out.append(f"<{tag}{clean}>")
        self._open_tags.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._drop_depth or tag not in INLINE_ALLOWED_TAGS or tag in INLINE_DROP_CONTENT_TAGS:
            return
        clean = self._clean_attrs(tag, attrs)
        if clean is None:
            return
        if tag == "br":
            self._out.append("<br>")
        else:
            self._out.append(f"<{tag}{clean}></{tag}>")

    def handle_endtag(self, tag: str) -> None:
        if self._drop_depth:
            if tag == self._drop_tag:
                self._drop_depth -= 1
                if self._drop_depth == 0:
                    self._drop_tag = None
            return
        if tag not in INLINE_ALLOWED_TAGS or tag not in self._open_tags:
            return
        while self._open_tags:
            opened = self._open_tags.pop()
            self._out.append(f"</{opened}>")
            if opened == tag:
                break

    def handle_data(self, data: str) -> None:
        if self._drop_depth:
            return
        # Entities never reach handle_data (convert_charrefs=False); escape any
        # stray angle brackets so the fragment cannot open a new tag.
        self._out.append(data.replace("<", "&lt;").replace(">", "&gt;"))

    def handle_entityref(self, name: str) -> None:
        if not self._drop_depth:
            self._out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self._drop_depth:
            self._out.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        pass  # comments are never copy

    def handle_decl(self, decl: str) -> None:
        pass

    def unknown_decl(self, data: str) -> None:
        pass

    def result(self) -> str:
        # Close any tags left open so the fragment is balanced.
        while self._open_tags:
            self._out.append(f"</{self._open_tags.pop()}>")
        return "".join(self._out)


def _href_is_safe(href: str) -> bool:
    """Only absolute https:// URLs and same-site relative `/path` hrefs are safe."""
    if not href or href.startswith("//"):
        return False  # protocol-relative or empty
    if _UNSAFE_HREF_RE.search(href) or _UNSAFE_HREF_RE.search(html.unescape(href)):
        return False  # quotes, angle brackets, backslash, whitespace, or control chars
    lowered = href.lower()
    if lowered.startswith("https://"):
        authority = href[len("https://"):].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        if not authority or "@" in authority:
            return False  # empty host or userinfo trick (https://user:pass@host)
        return True
    if href.startswith("/"):
        return True  # same-site relative path
    return False  # javascript:, data:, http:, mailto:, fragment-only, ... all rejected


def _is_valid_repo(repo: str) -> bool:
    """Validate `owner/name`, rejecting all-dot traversal segments (`.`, `..`, ...)."""
    if not REPO_RE.match(repo):
        return False
    owner, name = repo.split("/", 1)
    return bool(owner.strip(".")) and bool(name.strip("."))


def sanitize_inline_value(value: str) -> str:
    """Sanitize an `inline`-mode copy value through the strict allow-list."""
    parser = _InlineSanitizer()
    try:
        parser.feed(value)
        parser.close()
    except AssertionError as exc:  # HTMLParser asserts on malformed input
        raise CopyEditError(400, "invalid_value", "Copy value could not be parsed as HTML.") from exc
    return parser.result().strip()


def serialize_copy_page(data: dict[str, Any]) -> str:
    """Deterministic LF JSON serialization for a page content file (no BOM)."""
    return json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def _atomic_write_text(path: pathlib.Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def validate_edit_request(
    payload: Any,
    manifest: dict[str, dict[str, str]],
) -> tuple[list[dict[str, str]], str, str]:
    """Validate a `POST /api/admin/copy-edit` payload against the manifest.

    Returns `(edits, message, publish_mode)` where each edit is
    `{key, file_key, page, file, mode, value}`: `key` is the full manifest key
    (`page.dotted.name`, used for reporting), `file_key` is the key as stored
    in the page's content JSON (the dotted name without the page prefix), and
    `value` is sanitized per its mode. Raises `CopyEditError` (400) on any
    contract violation.
    """
    if not isinstance(payload, dict):
        raise CopyEditError(400, "invalid_payload", "Expected a JSON object.")

    raw_mode = payload.get("mode", "pr")
    if not isinstance(raw_mode, str) or raw_mode not in ("pr", "main"):
        raise CopyEditError(400, "invalid_mode", "Mode must be 'pr' or 'main'.")
    publish_mode = raw_mode

    raw_message = payload.get("message", "")
    if raw_message is None:
        raw_message = ""
    if not isinstance(raw_message, str):
        raise CopyEditError(400, "invalid_payload", "Message must be a string.")
    message = _CONTROL_CHARS_RE.sub("", raw_message).strip()
    if len(message) > MAX_MESSAGE_LEN:
        message = message[:MAX_MESSAGE_LEN]

    raw_edits = payload.get("edits")
    if not isinstance(raw_edits, list) or not raw_edits:
        raise CopyEditError(400, "invalid_payload", "Expected a non-empty 'edits' list.")
    if len(raw_edits) > MAX_COPY_EDITS:
        raise CopyEditError(400, "too_many_edits", f"At most {MAX_COPY_EDITS} edits per request.")

    edits: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_edits:
        if not isinstance(item, dict):
            raise CopyEditError(400, "invalid_payload", "Each edit must be an object.")
        key = item.get("key")
        value = item.get("value")
        if not isinstance(key, str) or not isinstance(value, str):
            raise CopyEditError(400, "invalid_payload", "Each edit needs a string key and value.")
        if not COPY_KEY_RE.match(key):
            raise CopyEditError(400, "invalid_key", f"Copy key {key!r} has an invalid charset.")
        if key in seen:
            raise CopyEditError(400, "duplicate_key", f"Copy key {key!r} appears more than once.")
        seen.add(key)
        entry = manifest.get(key)
        if entry is None:
            raise CopyEditError(400, "unknown_key", f"Copy key {key!r} is not in the site manifest.")
        if len(value) > MAX_COPY_VALUE_LEN:
            raise CopyEditError(400, "value_too_long", f"Copy value for {key!r} is too long.")
        if entry["mode"] == "inline":
            sanitized = sanitize_inline_value(value)
        else:
            sanitized = sanitize_text_value(value)
        if not sanitized.strip():
            raise CopyEditError(400, "empty_value", f"Copy value for {key!r} must not be empty.")
        edits.append({
            "key": key,
            "file_key": entry["key"],
            "page": entry["page"],
            "file": entry["file"],
            "mode": entry["mode"],
            "value": sanitized,
        })

    return edits, message, publish_mode


def _group_by_page(edits: list[dict[str, str]]) -> dict[str, list[dict[str, str]]]:
    grouped: dict[str, list[dict[str, str]]] = {}
    for edit in edits:
        grouped.setdefault(edit["page"], []).append(edit)
    return grouped


def default_build_runner(
    build_py: pathlib.Path,
    content_dir: pathlib.Path,
    out_dir: pathlib.Path,
) -> None:
    """Rebuild the static site with `site/build.py` after a local copy edit."""
    build_py = pathlib.Path(build_py)
    if not build_py.is_file():
        raise CopyEditError(500, "build_script_missing", "site/build.py is not available for rebuild.")
    cmd = [
        sys.executable,
        str(build_py),
        "--content-dir", str(content_dir),
        "--out-dir", str(out_dir),
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=DEFAULT_BUILD_TIMEOUT_S
        )
    except subprocess.TimeoutExpired as exc:
        raise CopyEditError(500, "rebuild_failed", "Site rebuild timed out.") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise CopyEditError(500, "rebuild_failed", f"Site rebuild failed: {tail}")


class GithubTransport:
    """Default stdlib transport for the GitHub REST publisher (injectable in tests)."""

    def __init__(self, token: str, timeout: float = GITHUB_TIMEOUT_S) -> None:
        self._token = token
        self._timeout = timeout

    def __call__(self, method: str, url: str, body: bytes | None) -> tuple[int, bytes]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "WolfePack-Site-CopyEditor/1.0",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.read()


Transport = Callable[[str, str, bytes | None], tuple[int, bytes]]


def _github_api(
    transport: Transport,
    repo: str,
    method: str,
    path: str,
    body: Any = None,
) -> dict[str, Any]:
    url = GITHUB_API_BASE + path.format(repo=repo)
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    try:
        status, resp_bytes = transport(method, url, raw)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CopyEditError(502, "github_api_error", f"GitHub API unreachable ({exc}).") from exc
    if status < 200 or status >= 300:
        raise CopyEditError(
            502, "github_api_error", f"GitHub API {method} {path} failed (HTTP {status})."
        )
    try:
        parsed = json.loads(resp_bytes.decode("utf-8")) if resp_bytes else {}
    except (UnicodeDecodeError, ValueError) as exc:
        raise CopyEditError(502, "github_api_error", "GitHub API returned invalid JSON.") from exc
    return parsed if isinstance(parsed, dict) else {}


def _default_commit_message(message: str, edits: list[dict[str, str]]) -> str:
    if message:
        return message[:MAX_MESSAGE_LEN]
    return f"Founder Mode copy edit ({len(edits)} block{'s' if len(edits) != 1 else ''})"


def publish_via_github(
    *,
    transport: Transport,
    repo: str,
    github_token: str,
    edits: list[dict[str, str]],
    message: str,
    publish_mode: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Patch the edited content JSON files on GitHub and open a PR (or commit to main).

    `mode="pr"` (default) branches `copy-edit/<YYYYMMDD-HHMMSS>-<4hex>` from `main`
    HEAD and opens a Pull Request. `mode="main"` commits straight to `main`.
    Only the edited keys change; each page file is re-serialized with
    `serialize_copy_page` (sorted keys, indent 2, LF, trailing newline).
    """
    if not github_token.strip():
        raise CopyEditError(
            503, "github_publisher_unconfigured",
            "GITHUB_EDITOR_TOKEN is not set; the copy publisher is disabled.",
        )
    if not _is_valid_repo(repo):
        raise CopyEditError(500, "invalid_repo", "GITHUB_REPO must look like 'owner/name'.")

    commit_message = _default_commit_message(message, edits)
    now = now or datetime.now(timezone.utc)
    branch = f"{BRANCH_PREFIX}{now.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    target_branch = branch if publish_mode == "pr" else BASE_BRANCH

    base_ref = _github_api(
        transport, repo, "GET", "/repos/{repo}/git/ref/heads/main"
    )
    base_sha = base_ref.get("object", {}).get("sha") if isinstance(base_ref.get("object"), dict) else None
    if not isinstance(base_sha, str) or not base_sha:
        raise CopyEditError(502, "github_api_error", "Could not resolve main HEAD SHA.")

    if publish_mode == "pr":
        _github_api(
            transport, repo, "POST", "/repos/{repo}/git/refs",
            {"ref": f"refs/heads/{branch}", "sha": base_sha},
        )

    files_updated: list[str] = []
    head_sha = base_sha
    commit_url = ""
    for page, page_edits in _group_by_page(edits).items():
        path = f"site/content/{page}.json"
        blob = _github_api(
            transport, repo, "GET", f"/repos/{{repo}}/contents/{path}?ref={BASE_BRANCH}"
        )
        blob_sha = blob.get("sha")
        raw_content = blob.get("content")
        if not isinstance(blob_sha, str) or not isinstance(raw_content, str):
            raise CopyEditError(502, "github_api_error", f"Could not read {path} from GitHub.")
        try:
            data = json.loads(base64.b64decode(raw_content).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise CopyEditError(500, "content_file_unreadable", f"{path} is not valid JSON on GitHub.") from exc
        if not isinstance(data, dict):
            raise CopyEditError(500, "content_file_unreadable", f"{path} is not a JSON object on GitHub.")
        for edit in page_edits:
            # Content files are flat with page-less dotted keys ("s1.heading");
            # `file_key` is that local name, `key` the full manifest key.
            existing = data.get(edit["file_key"])
            if not isinstance(existing, dict):
                raise CopyEditError(
                    500, "content_key_missing",
                    f"{path} on GitHub has no key {edit['file_key']!r}.",
                )
            data[edit["file_key"]] = {
                "mode": existing.get("mode", edit["mode"]),
                "value": edit["value"],
            }
        new_text = serialize_copy_page(data)
        resp = _github_api(
            transport, repo, "PUT", f"/repos/{{repo}}/contents/{path}",
            {
                "message": commit_message,
                "content": base64.b64encode(new_text.encode("utf-8")).decode("ascii"),
                "branch": target_branch,
                "sha": blob_sha,
            },
        )
        commit = resp.get("commit") if isinstance(resp.get("commit"), dict) else {}
        head_sha = commit.get("sha") or head_sha
        commit_url = str(commit.get("html_url") or "")
        files_updated.append(path)

    if publish_mode == "pr":
        pr = _github_api(
            transport, repo, "POST", "/repos/{repo}/pulls",
            {
                "title": commit_message[:80],
                "head": branch,
                "base": BASE_BRANCH,
                "body": (
                    f"{message}\n\n" if message else ""
                ) + "Edited keys:\n" + "\n".join(f"- {e['key']}" for e in edits)
                + "\n\nGenerated by the Founder Mode copy editor (wp-643.40). "
                "Review before merge."
            },
        )
        url = str(pr.get("html_url") or "")
    else:
        url = commit_url or f"https://github.com/{repo}/commit/{head_sha}"

    return {
        "ok": True,
        "mode": publish_mode,
        "url": url,
        "branch": target_branch,
        "sha": head_sha,
        "files_updated": files_updated,
    }


class CopyEditorService:
    """Validates copy edits and applies them via GitHub or local rebuild."""

    def __init__(
        self,
        *,
        manifest: dict[str, dict[str, Any]],
        content_dir: pathlib.Path,
        dist_dir: pathlib.Path,
        editor_token: str = "",
        github_token: str = "",
        github_repo: str = DEFAULT_GITHUB_REPO,
        local_edit: bool = False,
        transport: Transport | None = None,
        build_runner: Callable[[pathlib.Path, pathlib.Path, pathlib.Path], None] | None = None,
        build_py: pathlib.Path | None = None,
    ) -> None:
        self.manifest = _well_formed_entries(manifest)
        self.content_dir = pathlib.Path(content_dir)
        self.dist_dir = pathlib.Path(dist_dir)
        self.editor_token = editor_token or ""
        self.github_token = github_token or ""
        self.github_repo = (github_repo or "").strip() or DEFAULT_GITHUB_REPO
        self.local_edit = bool(local_edit)
        self.transport = transport
        self.build_runner = build_runner
        self.build_py = pathlib.Path(build_py) if build_py else None

    @property
    def enabled(self) -> bool:
        return self.local_edit or bool(self.editor_token.strip())

    @property
    def key_count(self) -> int:
        return len(self.manifest)

    def status_payload(self, authenticated: bool) -> dict[str, Any]:
        """Never includes token values; safe to return to an unauthenticated caller."""
        return {
            "ok": True,
            "enabled": self.enabled,
            "local_edit": self.local_edit,
            "authenticated": bool(authenticated),
            "repo": self.github_repo,
            "key_count": self.key_count,
        }

    def process(self, payload: Any) -> tuple[int, dict[str, Any]]:
        """Validate and apply an edit request; returns `(status, body)`."""
        try:
            edits, message, publish_mode = validate_edit_request(payload, self.manifest)
        except CopyEditError as exc:
            return exc.status, {"ok": False, "error": exc.code, "message": exc.message}
        try:
            if self.local_edit:
                body = self._apply_local(edits, message)
            else:
                body = publish_via_github(
                    transport=self.transport or GithubTransport(self.github_token),
                    repo=self.github_repo,
                    github_token=self.github_token,
                    edits=edits,
                    message=message,
                    publish_mode=publish_mode,
                )
        except CopyEditError as exc:
            return exc.status, {"ok": False, "error": exc.code, "message": exc.message}
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return 500, {"ok": False, "error": "copy_edit_failed", "message": str(exc)[:200]}
        return 200, body

    def _apply_local(self, edits: list[dict[str, str]], message: str) -> dict[str, Any]:
        content_dir = self.content_dir
        if not content_dir.is_dir():
            raise CopyEditError(500, "content_dir_missing", "The site content directory is unavailable.")
        files_updated: list[str] = []
        for page, page_edits in _group_by_page(edits).items():
            path = content_dir / f"{page}.json"
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise CopyEditError(
                    500, "content_file_unreadable", f"site/content/{page}.json could not be read."
                ) from exc
            if not isinstance(data, dict):
                raise CopyEditError(500, "content_file_unreadable", f"{page}.json is not a JSON object.")
            for edit in page_edits:
                existing = data.get(edit["file_key"])
                if not isinstance(existing, dict):
                    raise CopyEditError(
                        500, "content_key_missing",
                        f"site/content/{page}.json has no key {edit['file_key']!r}.",
                    )
                data[edit["file_key"]] = {
                    "mode": existing.get("mode", edit["mode"]),
                    "value": edit["value"],
                }
            _atomic_write_text(path, serialize_copy_page(data))
            files_updated.append(f"site/content/{page}.json")

        runner = self.build_runner or default_build_runner
        build_py = self.build_py
        if build_py is None:
            build_py = pathlib.Path(__file__).resolve().parent / "build.py"
        runner(build_py, content_dir, self.dist_dir)
        return {
            "ok": True,
            "mode": "local",
            "local_edit": True,
            "rebuilt": True,
            "files_updated": files_updated,
            "message": message or _default_commit_message("", edits),
            "url": None,
            "branch": None,
            "sha": None,
        }


# ---------------------------------------------------------------------------
# Founder Mode Phase 3 (wp-643.41): Markdown quick-edit for /blog, /docs and
# /concepts pages. Same guard stack, transport and publish modes as Phase 2,
# scoped to the repo-relative .md sources the build allow-lists.
# ---------------------------------------------------------------------------

def load_markdown_manifest(manifest_path: pathlib.Path) -> dict[str, Any]:
    """Load the Phase 3 `markdown` allow-list; tolerate a missing/invalid file as empty."""
    path = pathlib.Path(manifest_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    markdown = data.get("markdown")
    return markdown if isinstance(markdown, dict) else {}


def _md_file_is_safe(rel_path: str) -> bool:
    """True only for repo-relative paths strictly under docs/wiki/ or site/concepts/
    whose final segment is a real `.md` file name (no traversal, no absolutes)."""
    if not isinstance(rel_path, str) or not rel_path:
        return False
    if rel_path.startswith("/") or "\\" in rel_path or "\x00" in rel_path:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in rel_path):
        return False
    parts = rel_path.split("/")
    if len(parts) < 3 or tuple(parts[:2]) not in MD_FILE_ROOTS:
        return False
    if any((not part) or part in (".", "..") for part in parts):
        return False
    name = parts[-1]
    return name.endswith(".md") and len(name) > len(".md")


def _well_formed_markdown_entries(manifest: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Keep only manifest entries with a safe file and a well-shaped {file, kind, route, title}."""
    cleaned: dict[str, dict[str, str]] = {}
    for key, entry in manifest.items():
        if not isinstance(key, str) or not MD_KEY_RE.match(key):
            continue
        if not isinstance(entry, dict):
            continue
        prefix = key.split(".", 1)[0]
        kind = entry.get("kind")
        file = entry.get("file")
        route = entry.get("route")
        title = entry.get("title")
        if kind != MD_KIND_BY_PREFIX.get(prefix):
            continue
        if not isinstance(file, str) or not _md_file_is_safe(file):
            continue
        if not isinstance(route, str) or not route.startswith("/") or route.startswith("//"):
            continue
        if not isinstance(title, str):
            continue
        cleaned[key] = {"file": file, "kind": kind, "route": route, "title": title}
    return cleaned


def _resolve_markdown_file(repo_root: pathlib.Path, rel_file: str) -> pathlib.Path:
    """Resolve an allow-listed .md path under repo_root, refusing traversal and symlinks."""
    if not _md_file_is_safe(rel_file):
        raise CopyEditError(
            400, "invalid_md_file", f"Markdown file {rel_file!r} is outside the allow-list."
        )
    root = pathlib.Path(repo_root).resolve()
    candidate = root.joinpath(*rel_file.split("/"))
    probe = candidate
    while probe != root:
        if probe.is_symlink():
            raise CopyEditError(
                400, "md_symlink_rejected", f"{rel_file} must not be a symlink."
            )
        probe = probe.parent
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise CopyEditError(
            400, "md_path_escape", f"{rel_file} resolves outside the repository root."
        )
    return resolved


def _read_markdown_file(path: pathlib.Path) -> tuple[str, str]:
    """Read an allow-listed .md file; returns (content, sha256 hex digest)."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CopyEditError(
            500, "md_file_unreadable", "The Markdown source file could not be read."
        ) from exc
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CopyEditError(
            500, "md_file_unreadable", "The Markdown source file is not valid UTF-8."
        ) from exc
    return content, hashlib.sha256(raw).hexdigest()


def normalize_markdown_content(content: str) -> str:
    """Normalize CRLF/CR line endings to LF and end the file with exactly one newline."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.rstrip("\n") + "\n"


def validate_markdown_request(
    payload: Any,
    manifest: dict[str, dict[str, str]],
) -> tuple[str, dict[str, str], str, str, str, str]:
    """Validate a `POST /api/admin/copy-edit/markdown` payload against the allow-list.

    Returns `(key, entry, content, expected_sha, message, publish_mode)` where
    `content` is normalized (LF, single trailing newline). Raises `CopyEditError`
    (400/409-class codes) on any contract violation.
    """
    if not isinstance(payload, dict):
        raise CopyEditError(400, "invalid_payload", "Expected a JSON object.")

    key = payload.get("key")
    if not isinstance(key, str) or not key:
        raise CopyEditError(400, "invalid_payload", "A string 'key' is required.")
    if not MD_KEY_RE.match(key):
        raise CopyEditError(400, "invalid_key", f"Markdown key {key!r} has an invalid charset.")
    entry = manifest.get(key)
    if entry is None:
        raise CopyEditError(400, "unknown_key", f"Markdown key {key!r} is not in the site manifest.")

    content = payload.get("content")
    if not isinstance(content, str):
        raise CopyEditError(400, "invalid_payload", "Markdown 'content' must be a string.")
    if "\x00" in content:
        raise CopyEditError(400, "nul_byte", "Markdown content must not contain NUL bytes.")
    if len(content.encode("utf-8")) > MAX_MD_CONTENT_BYTES:
        raise CopyEditError(
            400, "content_too_large",
            f"Markdown content must be at most {MAX_MD_CONTENT_BYTES} bytes.",
        )
    if not content.strip():
        raise CopyEditError(400, "empty_content", "Markdown content must not be empty.")
    content = normalize_markdown_content(content)

    expected_sha = payload.get("expected_sha", "")
    if expected_sha is None:
        expected_sha = ""
    if not isinstance(expected_sha, str):
        raise CopyEditError(400, "invalid_payload", "expected_sha must be a string.")
    expected_sha = expected_sha.strip()
    if len(expected_sha) > 128:
        raise CopyEditError(400, "invalid_payload", "expected_sha is too long.")

    raw_mode = payload.get("mode", "pr")
    if not isinstance(raw_mode, str) or raw_mode not in ("pr", "main"):
        raise CopyEditError(400, "invalid_mode", "Mode must be 'pr' or 'main'.")
    publish_mode = raw_mode

    raw_message = payload.get("message", "")
    if raw_message is None:
        raw_message = ""
    if not isinstance(raw_message, str):
        raise CopyEditError(400, "invalid_payload", "Message must be a string.")
    message = _CONTROL_CHARS_RE.sub("", raw_message).strip()
    if len(message) > MAX_MESSAGE_LEN:
        message = message[:MAX_MESSAGE_LEN]

    return key, entry, content, expected_sha, message, publish_mode


def fetch_markdown_via_github(
    *,
    transport: Transport,
    repo: str,
    github_token: str,
    file_path: str,
) -> tuple[str, str]:
    """Read the current .md content + blob sha from GitHub; returns (content, sha)."""
    if not github_token.strip():
        raise CopyEditError(
            503, "github_publisher_unconfigured",
            "GITHUB_EDITOR_TOKEN is not set; the copy publisher is disabled.",
        )
    if not _is_valid_repo(repo):
        raise CopyEditError(500, "invalid_repo", "GITHUB_REPO must look like 'owner/name'.")
    quoted = urllib.parse.quote(file_path, safe="/")
    blob = _github_api(
        transport, repo, "GET", f"/repos/{{repo}}/contents/{quoted}?ref={BASE_BRANCH}"
    )
    blob_sha = blob.get("sha")
    raw_content = blob.get("content")
    if not isinstance(blob_sha, str) or not isinstance(raw_content, str):
        raise CopyEditError(502, "github_api_error", f"Could not read {file_path} from GitHub.")
    try:
        content = base64.b64decode(raw_content).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise CopyEditError(
            500, "md_file_unreadable", f"{file_path} is not valid UTF-8 on GitHub."
        ) from exc
    return content, blob_sha


def publish_markdown_via_github(
    *,
    transport: Transport,
    repo: str,
    github_token: str,
    file_path: str,
    content: str,
    expected_sha: str = "",
    message: str = "",
    publish_mode: str = "pr",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Commit an updated .md file to GitHub and open a PR (or commit straight to main).

    `mode="pr"` (default) branches `copy-edit/<YYYYMMDD-HHMMSS>-<4hex>` from
    `main` HEAD and opens a Pull Request. `mode="main"` commits straight to
    `main`. When `expected_sha` is given it must match the current blob sha or
    the publish is rejected with 409 `sha_mismatch` (optimistic concurrency).
    """
    if not github_token.strip():
        raise CopyEditError(
            503, "github_publisher_unconfigured",
            "GITHUB_EDITOR_TOKEN is not set; the copy publisher is disabled.",
        )
    if not _is_valid_repo(repo):
        raise CopyEditError(500, "invalid_repo", "GITHUB_REPO must look like 'owner/name'.")

    quoted = urllib.parse.quote(file_path, safe="/")
    contents_path = f"/repos/{{repo}}/contents/{quoted}"
    blob = _github_api(transport, repo, "GET", f"{contents_path}?ref={BASE_BRANCH}")
    blob_sha = blob.get("sha")
    if not isinstance(blob_sha, str) or not blob_sha:
        raise CopyEditError(502, "github_api_error", f"Could not read {file_path} from GitHub.")
    if expected_sha and expected_sha != blob_sha:
        raise CopyEditError(
            409, "sha_mismatch",
            f"{file_path} changed on the server; reload the latest version before publishing.",
        )

    commit_message = message or f"Founder Mode markdown edit ({file_path})"
    now = now or datetime.now(timezone.utc)
    branch = f"{BRANCH_PREFIX}{now.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
    target_branch = branch if publish_mode == "pr" else BASE_BRANCH

    if publish_mode == "pr":
        base_ref = _github_api(
            transport, repo, "GET", "/repos/{repo}/git/ref/heads/main"
        )
        base_sha = (
            base_ref.get("object", {}).get("sha")
            if isinstance(base_ref.get("object"), dict) else None
        )
        if not isinstance(base_sha, str) or not base_sha:
            raise CopyEditError(502, "github_api_error", "Could not resolve main HEAD SHA.")
        _github_api(
            transport, repo, "POST", "/repos/{repo}/git/refs",
            {"ref": f"refs/heads/{branch}", "sha": base_sha},
        )

    resp = _github_api(
        transport, repo, "PUT", contents_path,
        {
            "message": commit_message,
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": target_branch,
            "sha": blob_sha,
        },
    )
    commit = resp.get("commit") if isinstance(resp.get("commit"), dict) else {}
    head_sha = commit.get("sha") or blob_sha
    commit_url = str(commit.get("html_url") or "")

    if publish_mode == "pr":
        pr = _github_api(
            transport, repo, "POST", "/repos/{repo}/pulls",
            {
                "title": commit_message[:80],
                "head": branch,
                "base": BASE_BRANCH,
                "body": (
                    f"{message}\n\n" if message else ""
                ) + f"Updated Markdown source: `{file_path}`\n\n"
                "Generated by the Founder Mode markdown drawer (wp-643.41). "
                "Review before merge."
            },
        )
        url = str(pr.get("html_url") or "")
    else:
        url = commit_url or f"https://github.com/{repo}/commit/{head_sha}"

    return {
        "ok": True,
        "mode": publish_mode,
        "url": url,
        "branch": target_branch,
        "sha": head_sha,
        "files_updated": [file_path],
    }


def default_markdown_build_runner(
    build_py: pathlib.Path,
    repo_root: pathlib.Path,
    out_dir: pathlib.Path,
    content_dir: pathlib.Path | None = None,
) -> None:
    """Rebuild the static site from a repo_root's own wiki/concepts sources
    after a local Markdown edit (mirrors `default_build_runner`)."""
    build_py = pathlib.Path(build_py)
    if not build_py.is_file():
        raise CopyEditError(500, "build_script_missing", "site/build.py is not available for rebuild.")
    repo_root = pathlib.Path(repo_root)
    cmd = [
        sys.executable,
        str(build_py),
        "--wiki-dir", str(repo_root / "docs" / "wiki"),
        "--concepts-dir", str(repo_root / "site" / "concepts"),
        "--out-dir", str(pathlib.Path(out_dir)),
    ]
    if content_dir is not None:
        cmd += ["--content-dir", str(pathlib.Path(content_dir))]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=DEFAULT_BUILD_TIMEOUT_S
        )
    except subprocess.TimeoutExpired as exc:
        raise CopyEditError(500, "rebuild_failed", "Site rebuild timed out.") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise CopyEditError(500, "rebuild_failed", f"Site rebuild failed: {tail}")


class MarkdownEditorService:
    """Reads and publishes the allow-listed Markdown sources behind /blog, /docs
    and /concepts pages, via GitHub or the loopback-only `--local-edit` writer."""

    def __init__(
        self,
        *,
        markdown_manifest: dict[str, Any],
        repo_root: pathlib.Path,
        dist_dir: pathlib.Path,
        editor_token: str = "",
        github_token: str = "",
        github_repo: str = DEFAULT_GITHUB_REPO,
        local_edit: bool = False,
        content_dir: pathlib.Path | None = None,
        transport: Transport | None = None,
        build_runner: Callable[[pathlib.Path, pathlib.Path, pathlib.Path], None] | None = None,
        build_py: pathlib.Path | None = None,
    ) -> None:
        self.manifest = _well_formed_markdown_entries(markdown_manifest)
        self.repo_root = pathlib.Path(repo_root)
        self.dist_dir = pathlib.Path(dist_dir)
        self.editor_token = editor_token or ""
        self.github_token = github_token or ""
        self.github_repo = (github_repo or "").strip() or DEFAULT_GITHUB_REPO
        self.local_edit = bool(local_edit)
        self.content_dir = pathlib.Path(content_dir) if content_dir is not None else None
        self.transport = transport
        self.build_runner = build_runner
        self.build_py = pathlib.Path(build_py) if build_py else None

    @property
    def enabled(self) -> bool:
        return self.local_edit or bool(self.editor_token.strip())

    @property
    def key_count(self) -> int:
        return len(self.manifest)

    def read(self, key: Any) -> tuple[int, dict[str, Any]]:
        """`GET /api/admin/copy-edit/markdown?key=...` -> (status, body)."""
        if not isinstance(key, str) or not key:
            return 400, {
                "ok": False, "error": "invalid_key",
                "message": "A 'key' query parameter is required.",
            }
        if not MD_KEY_RE.match(key):
            return 400, {
                "ok": False, "error": "invalid_key",
                "message": f"Markdown key {key!r} has an invalid charset.",
            }
        entry = self.manifest.get(key)
        if entry is None:
            return 400, {
                "ok": False, "error": "unknown_key",
                "message": f"Markdown key {key!r} is not in the site manifest.",
            }
        try:
            if self.local_edit:
                path = _resolve_markdown_file(self.repo_root, entry["file"])
                content, sha = _read_markdown_file(path)
            else:
                content, sha = fetch_markdown_via_github(
                    transport=self.transport or GithubTransport(self.github_token),
                    repo=self.github_repo,
                    github_token=self.github_token,
                    file_path=entry["file"],
                )
        except CopyEditError as exc:
            return exc.status, {"ok": False, "error": exc.code, "message": exc.message}
        except (OSError, ValueError) as exc:
            return 500, {"ok": False, "error": "md_read_failed", "message": str(exc)[:200]}
        return 200, {
            "ok": True,
            "key": key,
            "file": entry["file"],
            "kind": entry["kind"],
            "route": entry["route"],
            "title": entry["title"],
            "content": content,
            "sha": sha,
        }

    def process(self, payload: Any) -> tuple[int, dict[str, Any]]:
        """`POST /api/admin/copy-edit/markdown` -> (status, body)."""
        try:
            key, entry, content, expected_sha, message, publish_mode = validate_markdown_request(
                payload, self.manifest
            )
        except CopyEditError as exc:
            return exc.status, {"ok": False, "error": exc.code, "message": exc.message}
        try:
            if self.local_edit:
                body = self._apply_local(key, entry, content, expected_sha)
            else:
                body = publish_markdown_via_github(
                    transport=self.transport or GithubTransport(self.github_token),
                    repo=self.github_repo,
                    github_token=self.github_token,
                    file_path=entry["file"],
                    content=content,
                    expected_sha=expected_sha,
                    message=message,
                    publish_mode=publish_mode,
                )
        except CopyEditError as exc:
            return exc.status, {"ok": False, "error": exc.code, "message": exc.message}
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return 500, {"ok": False, "error": "md_publish_failed", "message": str(exc)[:200]}
        return 200, body

    def _apply_local(
        self, key: str, entry: dict[str, str], content: str, expected_sha: str
    ) -> dict[str, Any]:
        path = _resolve_markdown_file(self.repo_root, entry["file"])
        if not path.parent.is_dir():
            raise CopyEditError(
                500, "md_dir_missing", "The Markdown source directory is unavailable."
            )
        if expected_sha:
            _, current_sha = _read_markdown_file(path)
            if expected_sha != current_sha:
                raise CopyEditError(
                    409, "sha_mismatch",
                    f"{entry['file']} changed locally; reload the latest version before publishing.",
                )
        _atomic_write_text(path, content)
        self._run_build()
        return {
            "ok": True,
            "mode": "local",
            "local_edit": True,
            "rebuilt": True,
            "key": key,
            "file": entry["file"],
            "files_updated": [entry["file"]],
            "url": None,
            "branch": None,
            "sha": None,
        }

    def _run_build(self) -> None:
        build_py = self.build_py
        if build_py is None:
            build_py = pathlib.Path(__file__).resolve().parent / "build.py"
        build_py = pathlib.Path(build_py)
        if not build_py.is_file():
            raise CopyEditError(
                500, "build_script_missing", "site/build.py is not available for rebuild."
            )
        if self.build_runner is not None:
            self.build_runner(build_py, self.repo_root, self.dist_dir)
            return
        default_markdown_build_runner(
            build_py, self.repo_root, self.dist_dir, content_dir=self.content_dir
        )