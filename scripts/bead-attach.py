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
```html audit are auto-captured onto the bead's progression story by
``beads_attachments.capture_curated_deliverables_from_text`` (sha256-deduped);
plain ```html status rollups, Pulse cards and routine summaries are never
captured. This CLI is the explicit-attach path for everything else.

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
import json
import os
import pathlib
import re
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
# CLI plumbing
# ---------------------------------------------------------------------------


def _validate_mode(args):
    has_content = args.file is not None or args.inline_file is not None or args.content is not None
    if args.list_bead:
        if args.bead or has_content or args.title is not None or args.summary is not None \
                or args.dedupe:
            raise UsageError(
                "--list takes no --bead/--file/--inline-file/--content/--title/--summary/--dedupe"
            )
        return
    if not args.bead:
        raise UsageError(
            "nothing to do: pass --list <bead-id>, or --bead <bead-id> with exactly one of "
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
            "\n"
            "Curated deliverable tags: ```html mockup / ```html design / ```html audit blocks\n"
            "are auto-captured onto the bead (sha256-deduped); plain ```html status cards never are.\n"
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