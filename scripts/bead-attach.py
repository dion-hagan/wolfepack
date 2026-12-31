#!/usr/bin/env python3
"""bead-attach.py — zero-token CLI helper for Bead attachments (wp-ew5.3).

Lists and attaches deliverables (mockups, design specs, audit reports, device
screenshots, diffs, diagrams) to a project's Beads without spending a single
LLM token: this is a plain stdlib HTTP client against the WolfeDen API, the
``bead-attach`` sibling of ``channel-post.py`` (wp-m2a.4). Endpoints used (see
``packages/wolfeden/beads_attachments_routes.py``):

    GET    /api/beads/<id>/attachments   --list (manifest records for one bead)
    POST   /api/beads/<id>/attachments   attach inline text, an inline file
                                         (base64) or a workspace file pointer

Curated deliverable tags: blocks fenced as ```html mockup / ```html design /
```html spec / ```html audit / ```html report / ```html update / ```html summary
(or plain ```html blocks with <!-- bead-attach: <tag> -->) are auto-captured onto
the bead's progression story by ``beads_attachments.capture_curated_deliverables_from_text``
(sha256-deduped, real HTML title extracted); plain unlabeled ```html blocks,
```html status cards and Pulse/checkpoint status cards are never captured. This CLI
is the explicit-attach and zero-token ``--scan-refs`` discovery path for workspace docs.

Environment (CLI flags override):
    WOLFEDEN_URL           WolfeDen base URL (default http://127.0.0.1:4100)
    WOLFEDEN_THREAD_TOKEN  Bearer thread token — never printed or logged
    WOLFEDEN_PROJECT_ID    project scope for --list and attaches
    WOLFEDEN_THREAD_ID     sent as the X-WolfeDen-Thread-Id header

Exit codes: 0 success · 2 usage/validation · 1 HTTP/network failure.
Stdlib only; safe on Windows/macOS/Linux.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html as _html
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = "http://127.0.0.1:4100"
USER_AGENT = "bead-attach/1.0 (wolfepack; stdlib)"
HTTP_TIMEOUT_SEC = 60.0

# Mirrors of the server-side limits in packages/wolfeden/beads_attachments.py
# (read-only reference; the server re-validates everything on every request).
MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024  # beads_attachments.MAX_SNAPSHOT_BYTES
MAX_TITLE_LEN = 200  # beads_attachments.MAX_TITLE_LEN
MAX_SUMMARY_LEN = 1000  # beads_attachments.MAX_SUMMARY_LEN
BEAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")  # beads_attachments.VALID_BEAD_ID_RE

# The --kind / --stage surface from the task spec; the server's VALID_KINDS also
# carries "doc" (its default when --kind is omitted) and VALID_STAGES defaults to
# "build" when --stage is omitted.
CLI_KINDS = ("mockup", "design", "report", "screenshot", "diff", "diagram", "other")
CLI_STAGES = ("scoping", "design", "build", "review", "verification", "closed")

# Mirrors of the pointer-fence secret lists in packages/wolfeden/beads_attachments.py.
ALLOWED_SCAN_SUFFIXES = frozenset({".md", ".html", ".htm"})
PROTECTED_SECRET_BASENAMES = frozenset({
    ".env",
    ".credentials.json",
    "credentials.json",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "auth.json",
    "runtime-tokens.json",
    ".netrc",
    "_netrc",
    ".npmrc",
    ".pypirc",
    ".htpasswd",
    "wolfeden-projects.json",
})
PROTECTED_SECRET_SUFFIXES = frozenset({
    ".pem", ".key", ".p12", ".pfx", ".keystore", ".jks", ".gpg", ".asc",
})
PROTECTED_SECRET_PREFIXES = (".env.",)

_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\r\n]+?)(?:\s+[\"'][^\"']*[\"'])?\)")
_FILE_URI_RE = re.compile(r"file://[^\s<>)\"'`\]]+", re.IGNORECASE)
_BACKTICK_DOC_RE = re.compile(
    r"`([^`\r\n]+?\.(?:md|html|htm)(?:[#?:][^`\r\n]*)?)`",
    re.IGNORECASE,
)
_PLAIN_DOC_RE = re.compile(
    r"(?<![A-Za-z0-9:/\\])((?:[A-Za-z0-9._-]+[/\\])*[A-Za-z0-9._-]+\.(?:md|html|htm)(?:[#?:][A-Za-z0-9._=:/-]*)?)",
    re.IGNORECASE,
)
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_TRAILING_LINE_SUFFIX_RE = re.compile(r":\d+(?::\d+)?$")
_HTML_NOISE_RE = re.compile(
    r"<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>|<!--.*?-->",
    re.IGNORECASE | re.DOTALL,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_TITLE_TAG_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HTML_HEADING_TAG_RES = (
    re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<h2\b[^>]*>(.*?)</h2>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<h3\b[^>]*>(.*?)</h3>", re.IGNORECASE | re.DOTALL),
)
_MD_ATX_H1_RE = re.compile(r"^#{1}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_MD_ATX_H2_RE = re.compile(r"^#{2}[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_MD_FENCE_RE = re.compile(r"^[ \t]*(?:```|~~~)")
_MD_INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_ACTIVE_EXCLUDED_STATUSES = frozenset({"closed", "tombstone", "archived", "deleted"})


class UsageError(Exception):
    """Client-side validation failure -> exit code 2."""


class HttpError(Exception):
    """HTTP/network failure -> exit code 1. The message must never contain the token."""


# ---------------------------------------------------------------------------
# Settings & HTTP
# ---------------------------------------------------------------------------


def _resolve_settings(args):
    """Merge CLI flags over env vars. Returns (url, token, project_id, thread_id)."""
    url = (args.url or os.environ.get("WOLFEDEN_URL") or DEFAULT_URL).strip().rstrip("/")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        raise UsageError(f"--url/WOLFEDEN_URL must be an http(s) URL, got: {url!r}")
    raw_token = args.token if args.token is not None else os.environ.get("WOLFEDEN_THREAD_TOKEN")
    token = str(raw_token or "").strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise UsageError("Bearer token contains invalid control characters")
    project = str(args.project or os.environ.get("WOLFEDEN_PROJECT_ID") or "").strip()
    thread = str(args.thread or os.environ.get("WOLFEDEN_THREAD_ID") or "").strip()
    return url, token, project, thread


def _parse_body(raw: bytes):
    text = raw.decode("utf-8", "replace")
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return {"_text": text[:400]}


def _request(url, *, method="GET", payload=None, token="", thread_id=""):
    """One JSON HTTP call against WolfeDen. Returns ``(status, parsed)``.

    Raises :class:`HttpError` on transport failures only; HTTP error statuses are
    returned so the caller can render the server's own error text. The bearer
    token is never included in any exception message.
    """
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if thread_id:
        headers["X-WolfeDen-Thread-Id"] = thread_id
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
            return resp.status, _parse_body(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        except OSError:
            raw = b""
        return exc.code, (_parse_body(raw) if raw else None)
    except urllib.error.URLError as exc:
        raise HttpError(f"network error talking to {url}: {getattr(exc, 'reason', exc)}") from None
    except OSError as exc:
        raise HttpError(f"network error talking to {url}: {exc}") from None


def _check_status(status, parsed, *, what):
    """Return the parsed dict for a 2xx response; raise HttpError otherwise."""
    if not (200 <= status < 300):
        detail = ""
        if isinstance(parsed, dict):
            err = str(parsed.get("error") or "").strip()
            code = str(parsed.get("code") or "").strip()
            detail = " — ".join(part for part in (err, code) if part)
        raise HttpError(f"HTTP {status} {what}: {detail or 'no error detail'}")
    if not isinstance(parsed, dict):
        raise HttpError(f"HTTP {status} {what}: expected a JSON object response")
    return parsed


# ---------------------------------------------------------------------------
# Field validation (mirrors beads_attachments.py so bad input fails with exit 2)
# ---------------------------------------------------------------------------


def _validate_bead_id(raw):
    bid = str(raw or "").strip()
    if not BEAD_ID_RE.fullmatch(bid):
        raise UsageError(
            f"invalid bead id: {raw!r} (A-Z a-z 0-9 . _ -, starting alphanumeric, max 128 chars)"
        )
    return bid


def _validate_choice(value, choices, flag):
    text = str(value or "").strip().lower()
    if text not in choices:
        raise UsageError(f"{flag} must be one of: {', '.join(choices)} (got {value!r})")
    return text


def _resolve_title(args):
    """An explicit --title wins; otherwise derive one from a --file/--inline-file name."""
    if args.title is not None:
        title = str(args.title).strip()
        if not title:
            raise UsageError("--title must not be empty")
        if len(title) > MAX_TITLE_LEN:
            raise UsageError(f"--title must be at most {MAX_TITLE_LEN} characters")
        return title
    src = args.file if args.file is not None else args.inline_file
    if src is not None:
        stem = pathlib.Path(str(src)).stem.strip()
        if not stem:
            raise UsageError("cannot derive a title from that path; pass --title")
        return stem[:MAX_TITLE_LEN]
    raise UsageError("--title is required with --content (inline text has no filename)")


def _resolve_summary(args):
    if args.summary is None:
        return ""
    text = str(args.summary)
    if len(text) > MAX_SUMMARY_LEN:
        raise UsageError(f"--summary must be at most {MAX_SUMMARY_LEN} characters")
    return text.strip()


def _read_inline_file(path_arg):
    path = str(path_arg)
    try:
        return pathlib.Path(path).read_bytes()
    except OSError as exc:
        raise UsageError(f"cannot read --inline-file {path!r}: {exc}") from None


def _check_inline_size(raw: bytes, *, label):
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise UsageError(
            f"{label} is {len(raw)} bytes; the snapshot cap is {MAX_SNAPSHOT_BYTES} bytes"
        )


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _warn(text):
    try:
        sys.stderr.write(str(text) + "\n")
        sys.stderr.flush()
    except Exception:  # pragma: no cover - a broken stderr must not crash the CLI
        pass


def _print_dry_run(method, api_url, payload, *, as_json):
    if as_json:
        print(json.dumps(
            {"dry_run": True, "method": method, "url": api_url, "payload": payload},
            ensure_ascii=False, indent=2,
        ))
    elif payload is None:
        print(f"DRY-RUN {method} {api_url}")
    else:
        print(f"DRY-RUN {method} {api_url}")
        print("payload:")
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def _display_payload(payload):
    """Human dry-run preview: never dump megabytes of base64 or text to a console."""
    out = dict(payload)
    b64 = out.get("content_base64")
    if isinstance(b64, str) and len(b64) > 80:
        out["content_base64"] = f"<base64 omitted: {len(b64)} chars>"
    text = out.get("content")
    if isinstance(text, str) and len(text) > 120:
        out["content"] = text[:120] + f"... <{len(text)} chars total>"
    return out


def _format_attachment_line(rec):
    att_id = str(rec.get("id") or "?")
    kind = str(rec.get("kind") or "?")
    stage = str(rec.get("stage") or "?")
    title = str(rec.get("title") or "")
    mime = str(rec.get("mime_type") or "")
    mode = str(rec.get("storage_mode") or "")
    size = rec.get("size_bytes")
    size_s = f"{size} B" if isinstance(size, int) else "?"
    created = str(rec.get("created_at") or "")
    return "  ".join(part for part in (att_id, kind, stage, title, mime, size_s, mode, created) if part)


def _cmd_list(args, settings):
    url, token, project, thread_id = settings
    bead_id = _validate_bead_id(args.list_bead)
    query = "?" + urllib.parse.urlencode({"project_id": project}) if project else ""
    api_url = f"{url}/api/beads/{urllib.parse.quote(bead_id)}/attachments{query}"
    if args.dry_run:
        _print_dry_run("GET", api_url, None, as_json=args.as_json)
        return 0
    status, parsed = _request(api_url, token=token, thread_id=thread_id)
    data = _check_status(status, parsed, what=f"listing attachments on bead {bead_id}")
    if args.as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    records = [rec for rec in (data.get("attachments") or []) if isinstance(rec, dict)]
    if not records:
        print(f"no attachments on {bead_id}")
        return 0
    for rec in records:
        print(_format_attachment_line(rec))
    return 0


def _cmd_attach(args, settings):
    url, token, project, thread_id = settings
    bead_id = _validate_bead_id(args.bead)
    title = _resolve_title(args)
    summary = _resolve_summary(args)
    kind = _validate_choice(args.kind, CLI_KINDS, "--kind") if args.kind else None
    stage = _validate_choice(args.stage, CLI_STAGES, "--stage") if args.stage else None

    has_file = args.file is not None
    has_inline = args.inline_file is not None
    has_content = args.content is not None
    if sum(bool(x) for x in (has_file, has_inline, has_content)) != 1:
        raise UsageError(
            "pass exactly one of --file <path> (workspace pointer), "
            "--inline-file <path> (snapshot) or --content <text> (snapshot)"
        )

    payload = {"title": title, "dedupe": bool(args.dedupe)}
    if kind:
        payload["kind"] = kind
    if stage:
        payload["stage"] = stage
    if summary:
        payload["summary"] = summary
    source = {"origin": "cli"}
    if thread_id:
        source["thread_id"] = thread_id
    payload["source"] = source
    if project:
        payload["project_id"] = project

    if has_file:
        path = str(args.file)
        if not pathlib.Path(path).is_file():
            raise UsageError(f"--file {path!r} is not a readable file (fence-checked server-side)")
        payload["file_path"] = path
    elif has_inline:
        data = _read_inline_file(args.inline_file)
        _check_inline_size(data, label="--inline-file payload")
        payload["content_base64"] = base64.b64encode(data).decode("ascii")
    else:
        text = str(args.content)
        try:
            raw = text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise UsageError(f"--content is not valid UTF-8 text: {exc}") from None
        _check_inline_size(raw, label="--content")
        payload["content"] = text

    api_url = f"{url}/api/beads/{urllib.parse.quote(bead_id)}/attachments"
    if args.dry_run:
        _print_dry_run("POST", api_url, payload if args.as_json else _display_payload(payload),
                       as_json=args.as_json)
        return 0
    status, parsed = _request(
        api_url, method="POST", payload=payload, token=token, thread_id=thread_id
    )
    data = _check_status(status, parsed, what=f"attaching to bead {bead_id}")

    if args.as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    rec = data.get("attachment") if isinstance(data.get("attachment"), dict) else {}
    if data.get("created") is False or data.get("deduped"):
        print(
            f"deduped: bead {bead_id} already holds this payload "
            f"({rec.get('id') or '?'}, {rec.get('kind') or kind or '?'})"
        )
    else:
        size = rec.get("size_bytes")
        size_s = f"{size} B" if isinstance(size, int) else "?"
        print(
            f"attached {rec.get('id') or '?'} to {bead_id} "
            f"({kind or 'doc'}/{stage or 'build'}, {rec.get('storage_mode') or 'snapshot'}, {size_s})"
        )
    return 0


# ---------------------------------------------------------------------------
# Zero-token doc-link discovery & backfill (--scan-refs, wp-ew5.5)
# ---------------------------------------------------------------------------


def _is_protected_secret_name(path_val):
    try:
        p = path_val if isinstance(path_val, pathlib.Path) else pathlib.Path(str(path_val))
    except (TypeError, ValueError):
        return True
    name = p.name.lower()
    if name in PROTECTED_SECRET_BASENAMES:
        return True
    if p.suffix.lower() in PROTECTED_SECRET_SUFFIXES:
        return True
    for prefix in PROTECTED_SECRET_PREFIXES:
        if name.startswith(prefix):
            return True
    return False


def _strip_doc_suffixes(raw_ref):
    """Strip URL #fragment, ?query, trailing punctuation and :line[:col] suffixes."""
    text = str(raw_ref or "").strip().strip("<>").strip("\"'")
    if not text:
        return ""
    if "#" in text:
        text = text.split("#", 1)[0]
    if "?" in text:
        text = text.split("?", 1)[0]
    text = text.rstrip(".,;:")
    text = _TRAILING_LINE_SUFFIX_RE.sub("", text)
    return text.strip()


def _parse_file_uri(uri):
    """Convert a local ``file:///...`` URI to a filesystem path, or ``None`` if unsafe."""
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme.lower() != "file":
        return None
    if parsed.netloc not in ("", "localhost"):
        return None
    path_str = urllib.parse.unquote(parsed.path or "")
    if not path_str or "\x00" in path_str:
        return None
    if re.match(r"^/[A-Za-z]:[/\\]", path_str):
        path_str = path_str[1:]
    return path_str


def extract_doc_refs(text):
    """Deterministically extract candidate ``.md`` / ``.html`` / ``.htm`` path refs from text."""
    if not isinstance(text, str) or not text.strip():
        return []
    seen = set()
    out = []

    def _add(cand):
        cleaned = _strip_doc_suffixes(cand)
        if not cleaned or cleaned in seen:
            return
        seen.add(cleaned)
        out.append(cleaned)

    for m in _FILE_URI_RE.finditer(text):
        _add(m.group(0))
    for m in _MD_LINK_RE.finditer(text):
        target = m.group(1).strip()
        low = target.lower()
        if low.startswith(("http://", "https://", "mailto:", "javascript:", "data:", "ftp://", "#")):
            continue
        _add(target)
    for m in _BACKTICK_DOC_RE.finditer(text):
        target = m.group(1).strip()
        if target.lower().startswith(("http://", "https://", "ftp://")):
            continue
        _add(target)
    for m in _PLAIN_DOC_RE.finditer(text):
        start = m.start(1)
        tok_start = start
        while tok_start > 0 and text[tok_start - 1] not in " \t\r\n([\"'<{,;`":
            tok_start -= 1
        token_prefix = text[tok_start:start]
        if "://" in token_prefix:
            continue
        candidate = text[tok_start:m.end(1)] if token_prefix else m.group(1)
        _add(candidate)
    return out


def _resolve_fenced_doc_ref(raw_ref, cwd_real):
    """Resolve ``raw_ref`` to ``(rel_posix_path, real_abs_path)`` or ``None`` if fenced out."""
    cleaned = _strip_doc_suffixes(raw_ref)
    if not cleaned or "\x00" in cleaned:
        return None
    if cleaned.lower().startswith("file://"):
        path_text = _parse_file_uri(cleaned)
        if not path_text:
            return None
    elif _URL_SCHEME_RE.match(cleaned) and not _WIN_DRIVE_RE.match(cleaned):
        return None
    else:
        path_text = cleaned

    if "\x00" in path_text:
        return None
    raw_parts = re.split(r"[/\\]", path_text)
    if any(part == ".." for part in raw_parts):
        return None
    if any(part.lower() == ".git" for part in raw_parts):
        return None
    if pathlib.Path(path_text).suffix.lower() not in ALLOWED_SCAN_SUFFIXES:
        return None
    if _is_protected_secret_name(path_text):
        return None

    is_abs = os.path.isabs(path_text) or bool(_WIN_DRIVE_RE.match(path_text))
    joined = path_text if is_abs else os.path.join(cwd_real, path_text)
    if os.path.islink(joined):
        return None
    try:
        resolved = os.path.realpath(joined)
        common = os.path.commonpath([cwd_real, resolved])
    except (OSError, ValueError):
        return None
    if os.path.normcase(common) != os.path.normcase(cwd_real):
        return None
    if os.path.normcase(resolved) == os.path.normcase(cwd_real):
        return None
    if os.path.islink(resolved) or not os.path.isfile(resolved):
        return None
    rel_path = os.path.relpath(resolved, cwd_real)
    rel_parts = re.split(r"[/\\]", rel_path)
    if any(part == ".." for part in rel_parts):
        return None
    if any(part.lower() == ".git" for part in rel_parts):
        return None
    if pathlib.Path(resolved).suffix.lower() not in ALLOWED_SCAN_SUFFIXES:
        return None
    if _is_protected_secret_name(resolved):
        return None
    return rel_path.replace("\\", "/"), resolved


def _extract_html_title(html_text):
    if not isinstance(html_text, str) or not html_text.strip():
        return None
    cleaned = _HTML_NOISE_RE.sub(" ", html_text)
    candidates = [_HTML_TITLE_TAG_RE, *_HTML_HEADING_TAG_RES]
    for pattern in candidates:
        for match in pattern.finditer(cleaned):
            text = _HTML_TAG_RE.sub(" ", match.group(1))
            text = _html.unescape(text).replace("\x00", " ")
            text = re.sub(r"\s+", " ", text).strip()
            if text:
                return text[:MAX_TITLE_LEN].rstrip() or None
    return None


def _extract_markdown_title(md_text):
    if not isinstance(md_text, str) or not md_text.strip():
        return None
    in_fence = False
    h2_fallback = None
    for raw_line in md_text.splitlines():
        if _MD_FENCE_RE.match(raw_line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        line = raw_line.strip()
        m1 = _MD_ATX_H1_RE.match(line)
        if m1:
            cand = _MD_INLINE_LINK_RE.sub(r"\1", m1.group(1)).replace("`", "").strip()
            cand = re.sub(r"\s+", " ", cand)
            if cand:
                return cand[:MAX_TITLE_LEN].rstrip() or None
        if h2_fallback is None:
            m2 = _MD_ATX_H2_RE.match(line)
            if m2:
                cand = _MD_INLINE_LINK_RE.sub(r"\1", m2.group(1)).replace("`", "").strip()
                cand = re.sub(r"\s+", " ", cand)
                if cand:
                    h2_fallback = cand[:MAX_TITLE_LEN].rstrip() or None
    return h2_fallback


def _extract_doc_title(resolved_path):
    suffix = pathlib.Path(resolved_path).suffix.lower()
    stem = pathlib.Path(resolved_path).stem.strip() or pathlib.Path(resolved_path).name
    try:
        with open(resolved_path, "rb") as fh:
            head = fh.read(65536).decode("utf-8", errors="replace")
    except OSError:
        return stem[:MAX_TITLE_LEN]
    title = _extract_html_title(head) if suffix in (".html", ".htm") else _extract_markdown_title(head)
    return (title or stem)[:MAX_TITLE_LEN]


def _infer_doc_kind(rel_path):
    low = rel_path.lower()
    if any(tok in low for tok in ("spec", "design", "architecture", "plan")):
        return "design"
    if any(tok in low for tok in ("retro", "audit", "report", "benchmark", "summary")):
        return "report"
    return "doc"


def _infer_doc_stage(rel_path, kind):
    low = rel_path.lower()
    if any(tok in low for tok in ("retro", "audit", "review", "critique")):
        return "review"
    if any(tok in low for tok in ("benchmark", "test", "qa", "verify", "verification", "report", "summary")):
        return "verification"
    if kind == "design" or any(tok in low for tok in ("spec", "design", "architecture", "plan", "mockup")):
        return "design"
    return "build"


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _collect_bead_text_blobs(bead):
    """Collect searchable text strings from a Bead metadata dictionary."""
    blobs = []

    def _push(val):
        if isinstance(val, str) and val.strip():
            blobs.append(val)

    for key in ("title", "description", "notes", "close_reason", "external_ref"):
        _push(bead.get(key))

    comments = bead.get("comments")
    if isinstance(comments, list):
        for item in comments:
            if isinstance(item, str):
                _push(item)
            elif isinstance(item, dict):
                for key in ("text", "body", "content", "note", "message"):
                    _push(item.get(key))

    for list_key in ("prs", "pull_requests", "links"):
        items = bead.get(list_key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, str):
                    _push(item)
                elif isinstance(item, dict):
                    for key in ("title", "body", "description", "url", "notes"):
                        _push(item.get(key))
    pr_obj = bead.get("pr")
    if isinstance(pr_obj, dict):
        for key in ("title", "body", "description", "url", "notes"):
            _push(pr_obj.get(key))
    return blobs


def _run_bd_json(cmd, *, cwd):
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except OSError as exc:
        raise UsageError(f"cannot invoke bd ({' '.join(cmd)}): {exc}") from None
    except subprocess.TimeoutExpired:
        raise HttpError(f"timed out running: {' '.join(cmd)}") from None
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:300]
        raise HttpError(f"bd failed ({proc.returncode}): {err or 'no detail'}")
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise HttpError(f"bd returned invalid JSON: {exc}") from None


def _parse_status_filter(raw):
    if not raw:
        return None
    parts = [s.strip().lower() for s in str(raw).split(",") if s.strip()]
    return frozenset(parts) if parts else None


def _load_beads_for_scan(args, cwd_real):
    status_filter = _parse_status_filter(args.status)
    beads = []

    if args.bead_json:
        try:
            raw = pathlib.Path(args.bead_json).read_text(encoding="utf-8")
            loaded = json.loads(raw)
        except OSError as exc:
            raise UsageError(f"cannot read --bead-json {args.bead_json!r}: {exc}") from None
        except ValueError as exc:
            raise UsageError(f"invalid JSON in --bead-json {args.bead_json!r}: {exc}") from None
        if isinstance(loaded, dict):
            if isinstance(loaded.get("beads"), list):
                beads = [b for b in loaded["beads"] if isinstance(b, dict)]
            elif isinstance(loaded.get("issues"), list):
                beads = [b for b in loaded["issues"] if isinstance(b, dict)]
            else:
                item = dict(loaded)
                if args.bead and not item.get("id"):
                    item["id"] = args.bead
                beads = [item]
        elif isinstance(loaded, list):
            beads = [b for b in loaded if isinstance(b, dict)]
        else:
            raise UsageError("--bead-json must contain a JSON object or array")
        if args.bead:
            target = _validate_bead_id(args.bead)
            beads = [b for b in beads if str(b.get("id") or "").strip() == target]
        elif args.beads:
            wanted = [_validate_bead_id(x) for x in args.beads.split(",") if x.strip()]
            wanted_set = set(wanted)
            beads = [b for b in beads if str(b.get("id") or "").strip() in wanted_set]
        if status_filter is not None:
            beads = [
                b for b in beads
                if str(b.get("status") or "").strip().lower() in status_filter
            ]
    elif args.bead:
        bid = _validate_bead_id(args.bead)
        loaded = _run_bd_json(["bd", "show", bid, "--json"], cwd=cwd_real)
        if isinstance(loaded, list):
            beads = [b for b in loaded if isinstance(b, dict)]
        elif isinstance(loaded, dict):
            beads = [loaded]
    elif args.beads:
        seen_ids = set()
        for raw_id in args.beads.split(","):
            raw_id = raw_id.strip()
            if not raw_id:
                continue
            bid = _validate_bead_id(raw_id)
            if bid in seen_ids:
                continue
            seen_ids.add(bid)
            loaded = _run_bd_json(["bd", "show", bid, "--json"], cwd=cwd_real)
            if isinstance(loaded, list):
                beads.extend(b for b in loaded if isinstance(b, dict))
            elif isinstance(loaded, dict):
                beads.append(loaded)
    else:
        cmd = ["bd", "list", "--json"]
        if status_filter is not None and ("closed" in status_filter or "all" in status_filter):
            cmd.append("--all")
        loaded = _run_bd_json(cmd, cwd=cwd_real)
        if isinstance(loaded, dict):
            loaded = loaded.get("issues") or loaded.get("beads") or []
        if isinstance(loaded, list):
            beads = [b for b in loaded if isinstance(b, dict)]
        if status_filter is not None and "all" not in status_filter:
            beads = [
                b for b in beads
                if str(b.get("status") or "").strip().lower() in status_filter
            ]
        elif args.all_active and status_filter is None:
            beads = [
                b for b in beads
                if str(b.get("status") or "").strip().lower() not in _ACTIVE_EXCLUDED_STATUSES
            ]

    if args.limit is not None:
        beads = beads[:args.limit]
    return beads


def _cmd_scan_refs(args, settings):
    url, token, project, thread_id = settings
    cwd_raw = args.cwd or os.getcwd()
    if not os.path.isdir(cwd_raw):
        raise UsageError(f"--cwd {cwd_raw!r} is not an existing directory")
    cwd_real = os.path.realpath(cwd_raw)

    beads = _load_beads_for_scan(args, cwd_real)
    total_attached = 0
    total_skipped = 0
    total_failed = 0
    results = []

    source = {"origin": "cli"}
    if thread_id:
        source["thread_id"] = thread_id

    for bead in beads:
        raw_bid = str(bead.get("id") or "").strip()
        if not raw_bid:
            continue
        bead_id = _validate_bead_id(raw_bid)
        bead_entry = {
            "bead_id": bead_id,
            "attached": [],
            "skipped": [],
            "errors": [],
        }

        candidates = []
        seen_real = set()
        for blob in _collect_bead_text_blobs(bead):
            for raw_ref in extract_doc_refs(blob):
                resolved_pair = _resolve_fenced_doc_ref(raw_ref, cwd_real)
                if resolved_pair is None:
                    continue
                rel_path, abs_path = resolved_pair
                key = os.path.normcase(abs_path)
                if key in seen_real:
                    continue
                seen_real.add(key)
                candidates.append((rel_path, abs_path))

        existing_shas = set()
        existing_paths = set()
        if not args.dry_run and candidates:
            query = "?" + urllib.parse.urlencode({"project_id": project}) if project else ""
            list_url = f"{url}/api/beads/{urllib.parse.quote(bead_id)}/attachments{query}"
            try:
                status, parsed = _request(list_url, token=token, thread_id=thread_id)
                data = _check_status(status, parsed, what=f"listing attachments on bead {bead_id}")
                for rec in (data.get("attachments") or []):
                    if not isinstance(rec, dict):
                        continue
                    sha_val = str(rec.get("sha256") or "").strip().lower()
                    if sha_val:
                        existing_shas.add(sha_val)
                    fp = str(rec.get("file_path") or "").strip()
                    if fp:
                        existing_paths.add(os.path.normcase(fp.replace("\\", "/")))
                        if not os.path.isabs(fp):
                            existing_paths.add(os.path.normcase(os.path.realpath(os.path.join(cwd_real, fp))))
                        else:
                            existing_paths.add(os.path.normcase(os.path.realpath(fp)))
            except HttpError as exc:
                bead_entry["errors"].append({"file_path": None, "error": str(exc)})
                total_failed += 1
                results.append(bead_entry)
                continue

        post_url = f"{url}/api/beads/{urllib.parse.quote(bead_id)}/attachments"
        for rel_path, abs_path in candidates:
            try:
                sha = _sha256_file(abs_path)
            except OSError as exc:
                bead_entry["errors"].append({"file_path": rel_path, "error": f"cannot read file: {exc}"})
                total_failed += 1
                continue
            rel_key = os.path.normcase(rel_path)
            abs_key = os.path.normcase(abs_path)
            if sha in existing_shas or rel_key in existing_paths or abs_key in existing_paths:
                bead_entry["skipped"].append({
                    "file_path": rel_path,
                    "reason": "already_attached",
                    "sha256": sha,
                })
                total_skipped += 1
                continue

            title = _extract_doc_title(abs_path)
            kind = _infer_doc_kind(rel_path)
            stage = _infer_doc_stage(rel_path, kind)
            payload = {
                "title": title,
                "kind": kind,
                "stage": stage,
                "file_path": rel_path,
                "dedupe": True,
                "source": dict(source),
            }
            if project:
                payload["project_id"] = project

            if args.dry_run:
                bead_entry["attached"].append({
                    "file_path": rel_path,
                    "title": title,
                    "kind": kind,
                    "stage": stage,
                    "sha256": sha,
                    "dry_run": True,
                })
                existing_shas.add(sha)
                existing_paths.add(rel_key)
                existing_paths.add(abs_key)
                total_attached += 1
                continue

            try:
                status, parsed = _request(
                    post_url, method="POST", payload=payload, token=token, thread_id=thread_id
                )
                data = _check_status(status, parsed, what=f"attaching {rel_path} to bead {bead_id}")
            except HttpError as exc:
                bead_entry["errors"].append({"file_path": rel_path, "error": str(exc)})
                total_failed += 1
                continue

            rec = data.get("attachment") if isinstance(data.get("attachment"), dict) else {}
            existing_shas.add(sha)
            existing_paths.add(rel_key)
            existing_paths.add(abs_key)
            if data.get("created") is False or data.get("deduped"):
                bead_entry["skipped"].append({
                    "file_path": rel_path,
                    "reason": "deduped",
                    "id": rec.get("id"),
                    "sha256": sha,
                })
                total_skipped += 1
            else:
                bead_entry["attached"].append({
                    "id": rec.get("id"),
                    "file_path": rel_path,
                    "title": title,
                    "kind": kind,
                    "stage": stage,
                    "sha256": sha,
                })
                total_attached += 1

        results.append(bead_entry)

    if args.as_json:
        print(json.dumps({
            "ok": total_failed == 0,
            "dry_run": bool(args.dry_run),
            "cwd": cwd_real,
            "beads_scanned": len(results),
            "attached": total_attached,
            "skipped": total_skipped,
            "failed": total_failed,
            "results": results,
        }, ensure_ascii=False, indent=2))
        return 0 if total_failed == 0 else 1

    label = "DRY-RUN" if args.dry_run else "scan-refs"
    for entry in results:
        print(
            f"{label} {entry['bead_id']}: "
            f"attached={len(entry['attached'])} skipped={len(entry['skipped'])} errors={len(entry['errors'])}"
        )
        for item in entry["attached"]:
            verb = "would_attach" if args.dry_run else f"attached {item.get('id') or '?'}"
            print(f"  {verb}: {item['file_path']} ({item['kind']}/{item['stage']}) \"{item['title']}\"")
        for item in entry["skipped"]:
            print(f"  skip ({item['reason']}): {item['file_path']}")
        for item in entry["errors"]:
            print(f"  error: {item.get('file_path') or '<list>'}: {item['error']}")
    return 0 if total_failed == 0 else 1


# ---------------------------------------------------------------------------
# CLI plumbing
# ---------------------------------------------------------------------------


def _validate_mode(args):
    has_content = args.file is not None or args.inline_file is not None or args.content is not None
    if args.scan_refs:
        if args.list_bead or has_content or args.title is not None or args.summary is not None:
            raise UsageError(
                "--scan-refs takes no --list/--file/--inline-file/--content/--title/--summary"
            )
        if not (args.bead or args.beads or args.all_active or args.status or args.bead_json):
            raise UsageError(
                "--scan-refs requires one of --bead, --beads, --all-active, --status, or --bead-json"
            )
        if args.limit is not None and args.limit < 1:
            raise UsageError("--limit must be a positive integer")
        return
    if args.all_active or args.beads or args.status or args.limit is not None or args.bead_json:
        raise UsageError(
            "--all-active/--beads/--status/--limit/--bead-json require --scan-refs"
        )
    if args.list_bead:
        if args.bead or has_content or args.title is not None or args.summary is not None \
                or args.dedupe:
            raise UsageError(
                "--list takes no --bead/--file/--inline-file/--content/--title/--summary/--dedupe"
            )
        return
    if not args.bead:
        raise UsageError(
            "nothing to do: pass --list <bead-id>, --scan-refs ..., or --bead <bead-id> with exactly one of "
            "--file/--inline-file/--content"
        )


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="bead-attach.py",
        description=(
            "Zero-token CLI helper for Bead attachments: list a bead's deliverables, "
            "attach a workspace file pointer or an inline snapshot (mockups, design "
            "specs, audit reports, screenshots, diffs, diagrams)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  bead-attach.py --list wp-ew5.3\n"
            "  bead-attach.py --bead wp-ew5.3 --file mockups/layout.html --kind mockup --stage design\n"
            "  bead-attach.py --bead wp-ew5.3 --inline-file shot.png --kind screenshot "
            "--stage verification\n"
            "  bead-attach.py --bead wp-ew5.3 --content '<!doctype html>...' --kind design "
            "--title 'Spec v2' --dedupe\n"
            "  bead-attach.py --bead wp-ew5.3 --file report.md --kind report --json --dry-run\n"
            "  bead-attach.py --bead wp-ew5.5 --scan-refs --dry-run --json\n"
            "  bead-attach.py --scan-refs --all-active --cwd /path/to/repo\n"
            "\n"
            "Curated deliverable tags: ```html mockup / ```html design / ```html spec /\n"
            "```html audit / ```html report / ```html update / ```html summary blocks are\n"
            "auto-captured onto the bead (sha256-deduped); plain ```html status cards never are.\n"
            "File paths are fence-checked server-side. The thread token is never printed.\n"
            "Exit codes: 0 ok, 2 usage, 1 HTTP/network.\n"
        ),
    )
    parser.add_argument("--url",
                        help=f"WolfeDen base URL (env WOLFEDEN_URL; default {DEFAULT_URL})")
    parser.add_argument("--token", help="Bearer thread token (env WOLFEDEN_THREAD_TOKEN; never printed)")
    parser.add_argument("--project", help="project id (env WOLFEDEN_PROJECT_ID)")
    parser.add_argument("--thread", help="thread id (env WOLFEDEN_THREAD_ID; sent as X-WolfeDen-Thread-Id)")
    parser.add_argument("--list", dest="list_bead", metavar="BEAD_ID",
                        help="list the attachments on a bead (id, kind, stage, title, mime, size, mode)")
    parser.add_argument("--bead", help="target bead id to attach to")
    parser.add_argument("--file", help="workspace file path to attach as a pointer (fence-checked server-side)")
    parser.add_argument("--inline-file", dest="inline_file",
                        help="read a file and attach its bytes as an inline snapshot (base64)")
    parser.add_argument("--content", help="inline text to attach as a snapshot")
    parser.add_argument("--kind",
                        help=f"attachment kind: {', '.join(CLI_KINDS)} (server default: doc)")
    parser.add_argument("--stage",
                        help=f"progression stage: {', '.join(CLI_STAGES)} (server default: build)")
    parser.add_argument("--title", help=f"attachment title (<= {MAX_TITLE_LEN} chars; derived from the file name when omitted)")
    parser.add_argument("--summary", help=f"one-line summary (<= {MAX_SUMMARY_LEN} chars)")
    parser.add_argument("--dedupe", action="store_true",
                        help="return the existing attachment instead of duplicating a sha256 match")
    parser.add_argument("--json", dest="as_json", action="store_true",
                        help="machine-readable JSON output")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true",
                        help="print the resolved URL + payload without any HTTP request")
    parser.add_argument("--scan-refs", dest="scan_refs", action="store_true",
                        help="zero-token discovery/backfill of referenced .md/.html workspace docs")
    parser.add_argument("--all-active", dest="all_active", action="store_true",
                        help="with --scan-refs, scan all non-closed beads from bd list --json")
    parser.add_argument("--beads",
                        help="with --scan-refs, comma-separated bead IDs to scan")
    parser.add_argument("--status",
                        help="with --scan-refs, comma-separated statuses (e.g. open,in_progress,closed)")
    parser.add_argument("--limit", type=int,
                        help="with --scan-refs, maximum number of beads to scan")
    parser.add_argument("--bead-json", dest="bead_json", metavar="FILE",
                        help="with --scan-refs, read bead metadata JSON from FILE instead of calling bd")
    parser.add_argument("--cwd",
                        help="with --scan-refs, workspace root for resolving and fencing refs (default: cwd)")
    return parser


def _harden_streams():
    """Keep unicode output from crashing on legacy code-page consoles."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv=None):
    _harden_streams()
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        _validate_mode(args)
        settings = _resolve_settings(args)
        if args.scan_refs:
            return _cmd_scan_refs(args, settings)
        if args.list_bead:
            return _cmd_list(args, settings)
        return _cmd_attach(args, settings)
    except UsageError as exc:
        _warn(f"usage error: {exc}")
        return 2
    except HttpError as exc:
        _warn(f"error: {exc}")
        return 1
    except Exception as exc:  # defensive: never leak a traceback (or the token)
        _warn(f"error: {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())