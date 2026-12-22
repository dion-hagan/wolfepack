#!/usr/bin/env python3
"""channel-post.py — zero-token CLI helper for WolfeDen Initiative & System channels.

Posts milestones, handoffs, decisions, thread replies and emoji reactions to a
project's channels without spending a single LLM token: this is a plain stdlib
HTTP client against the WolfeDen API (wp-m2a.4). Endpoints used (see
``packages/wolfeden/channels_routes.py``):

    GET  /api/channels                 --list (and slug -> id resolution)
    POST /api/channels/<cid>/messages  post a message or 1-level thread reply
    POST /api/channels/<cid>/react     toggle a 0-token emoji reaction

Zero-Wake etiquette (skills/project-bridge/SKILL.md): posts are Zero-Wake by
default (``no_wake: true``). An ``@handle`` only wakes a bounded set of targets
when the caller explicitly passes ``--allow-wake``; without it, mentions ride
along in the body and the CLI prints a reminder instead of waking anyone.

Environment (CLI flags override):
    WOLFEDEN_URL           WolfeDen base URL (default http://127.0.0.1:4100)
    WOLFEDEN_THREAD_TOKEN  Bearer thread token — never printed or logged
    WOLFEDEN_PROJECT_ID    project scope for --list and posts
    WOLFEDEN_THREAD_ID     sent as the X-WolfeDen-Thread-Id header

Exit codes: 0 success · 2 usage/validation · 1 HTTP/network failure.
Stdlib only; safe on Windows/macOS/Linux.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = "http://127.0.0.1:4100"
USER_AGENT = "channel-post/1.0 (wolfepack; stdlib)"
HTTP_TIMEOUT_SEC = 60.0

# Mirrors of the server-side limits in packages/wolfeden/channels.py (read-only reference).
MAX_BODY_BYTES = 4000  # channels.MAX_BODY_BYTES (spec §1.3)
MAX_REFS = 20  # channels.MAX_REFS
CHANNEL_ID_RE = re.compile(r"^ch_[a-z0-9][a-z0-9._-]{1,64}$")  # channels._CHANNEL_ID_RE
MENTION_SCAN_RE = re.compile(r"(?:^|[\s(\[,])@([a-zA-Z0-9_-]{2,32})")  # channels._MENTION_RE
FENCED_CODE_RE = re.compile(r"```.*?(?:```|$)", re.DOTALL)  # channels._FENCED_CODE_RE
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")  # channels._INLINE_CODE_RE
HANDLE_RE = re.compile(r"^[A-Za-z0-9_-]{2,32}$")

# ``--kind`` surface (wp-m2a.4) mapped onto the server's VALID_MESSAGE_KINDS:
# ``note``/``handoff`` pass through; ``milestone``/``decision``/``alert`` post as
# ``note`` and keep the friendly label in ``meta.semantic_kind`` so the intent
# survives in the channel log.
KIND_PASSTHROUGH = ("note", "handoff")
KIND_ALIASES = {"milestone": "note", "decision": "note", "alert": "note"}
CLI_KINDS = KIND_PASSTHROUGH + tuple(sorted(KIND_ALIASES))

ZERO_WAKE_NOTE = (
    "Zero-Wake: mentions ride along in the body but no agent was woken "
    "(no_wake sent). Re-run with --allow-wake only when a named agent must act "
    "now; wakes are capped (<=2 agent targets, <=10 messages / <=2KB delta)."
)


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
# Channel resolution, body, mentions, refs
# ---------------------------------------------------------------------------


def _resolve_channel_id(channel_arg, *, url, token, thread_id, project):
    """Accept ``#slug``, ``slug`` or a ``ch_...`` id; resolve slugs via GET /api/channels.

    Returns ``(channel_id, record_or_None)``. A slug miss is a usage error (exit 2);
    an unreachable server is an HTTP failure (exit 1).
    """
    raw = str(channel_arg or "").strip()
    if not raw:
        raise UsageError("--channel is required (a #slug, slug, or ch_... id)")
    candidate = raw.lstrip("#").strip()
    if CHANNEL_ID_RE.match(candidate):
        return candidate, None
    # Slug: resolve through the channel listing (the POST path only accepts ch_ ids).
    query = ""
    if project:
        query = "?" + urllib.parse.urlencode({"project_id": project})
    status, parsed = _request(f"{url}/api/channels{query}", token=token, thread_id=thread_id)
    data = _check_status(status, parsed, what="listing channels to resolve a slug")
    wanted = candidate.lower()
    match = None
    for rec in data.get("channels") or []:
        if isinstance(rec, dict) and str(rec.get("slug") or "").strip().lower() == wanted:
            match = rec
            break
    if match is None:
        raise UsageError(
            f"channel not found: {raw!r} — run '--list' to see the project's channel slugs"
        )
    cid = str(match.get("id") or "").strip()
    if not CHANNEL_ID_RE.match(cid):
        raise HttpError(f"server returned an invalid channel id for {raw!r}: {cid!r}")
    return cid, match


def _load_body(args):
    has_body = args.body is not None
    has_file = args.body_file is not None
    if has_body and has_file:
        raise UsageError("use only one of --body or --body-file")
    if has_body:
        text = str(args.body)
    elif has_file:
        path = str(args.body_file)
        if path == "-":
            text = sys.stdin.read()
        else:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    text = fh.read()
            except OSError as exc:
                raise UsageError(f"cannot read --body-file {path!r}: {exc}") from None
    else:
        raise UsageError(
            "a message body is required: pass --body <text> or --body-file <path> "
            "('-' reads stdin)"
        )
    _check_body_size(text)
    return text


def _check_body_size(text):
    if not str(text or "").strip():
        raise UsageError("message body must not be empty")
    size = len(str(text).encode("utf-8"))
    if size > MAX_BODY_BYTES:
        raise UsageError(
            f"message body is {size} UTF-8 bytes; the channel cap is {MAX_BODY_BYTES}"
        )


def _normalize_mentions(raw_mentions):
    out = []
    for item in str(raw_mentions or "").split(","):
        handle = item.strip().lstrip("@").strip()
        if not handle:
            continue
        if not HANDLE_RE.match(handle):
            raise UsageError(
                f"invalid @mention handle: {item!r} (2-32 chars of A-Z a-z 0-9 _ -)"
            )
        if handle not in out:
            out.append(handle)
    return out


def _apply_mentions(body_text, mentions):
    if not mentions:
        return body_text
    return str(body_text).rstrip() + " " + " ".join("@" + h for h in mentions)


def _mentions_in_body(text):
    """Mirror of the server's mention scan (code spans excluded), for the reminder."""
    cleaned = FENCED_CODE_RE.sub("\n", str(text or ""))
    cleaned = INLINE_CODE_RE.sub(" ", cleaned)
    found = []
    for match in MENTION_SCAN_RE.finditer(cleaned):
        handle = match.group(1).lower()
        if handle not in found:
            found.append(handle)
    return found


def _resolve_kind(raw_kind):
    kind = str(raw_kind or "note").strip().lower()
    if kind not in CLI_KINDS:
        raise UsageError(
            f"--kind must be one of: {', '.join(CLI_KINDS)} (got {raw_kind!r})"
        )
    if kind in KIND_PASSTHROUGH:
        return kind, None
    return KIND_ALIASES[kind], kind


def _resolve_refs(args):
    refs = []
    for item in str(args.refs or "").split(","):
        text = item.strip()
        if text and text not in refs:
            refs.append(text)
    bead = str(args.bead or "").strip()
    if bead and bead not in refs:
        refs.append(bead)
    if len(refs) > MAX_REFS:
        raise UsageError(f"too many refs ({len(refs)}); the channel cap is {MAX_REFS}")
    return refs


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
    else:
        print(f"DRY-RUN {method} {api_url}")
        print("payload:")
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def _cmd_list(args, settings):
    url, token, project, thread_id = settings
    query = ""
    if project:
        query = "?" + urllib.parse.urlencode({"project_id": project})
    api_url = f"{url}/api/channels{query}"
    status, parsed = _request(api_url, token=token, thread_id=thread_id)
    data = _check_status(status, parsed, what="listing channels")
    if args.as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    channels = [rec for rec in (data.get("channels") or []) if isinstance(rec, dict)]
    if not channels:
        print("no channels")
        return 0
    for rec in channels:
        slug = str(rec.get("slug") or "").strip()
        cid = str(rec.get("id") or "").strip()
        name = str(rec.get("title") or rec.get("display_name") or "").strip()
        line = f"#{slug}  {cid}  {name}".rstrip()
        unread = rec.get("unread_count")
        if isinstance(unread, int) and unread > 0:
            line += f"  unread={unread}"
        print(line)
    return 0


def _cmd_post(args, settings):
    url, token, project, thread_id = settings
    body_text = _load_body(args)
    cid, _rec = _resolve_channel_id(
        args.channel, url=url, token=token, thread_id=thread_id, project=project
    )
    kind_server, semantic_kind = _resolve_kind(args.kind)
    refs = _resolve_refs(args)
    mentions = _normalize_mentions(args.mentions)
    body_text = _apply_mentions(body_text, mentions)
    _check_body_size(body_text)  # the mention append may have crossed the cap

    payload = {"body": body_text, "kind": kind_server}
    if project:
        payload["project_id"] = project
    if refs:
        payload["refs"] = refs
    if semantic_kind:
        payload["meta"] = {"semantic_kind": semantic_kind}
    parent = str(args.parent_msg or "").strip()
    if parent:
        payload["reply_to_msg_id"] = parent
    if not args.allow_wake:
        payload["no_wake"] = True
        found = _mentions_in_body(body_text)
        if found:
            _warn(ZERO_WAKE_NOTE + " Detected: " + " ".join("@" + h for h in found) + ".")

    api_url = f"{url}/api/channels/{urllib.parse.quote(cid)}/messages"
    if args.dry_run:
        _print_dry_run("POST", api_url, payload, as_json=args.as_json)
        return 0
    status, parsed = _request(
        api_url, method="POST", payload=payload, token=token, thread_id=thread_id
    )
    data = _check_status(status, parsed, what=f"posting to channel {cid}")

    if args.as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    msg = data.get("message") if isinstance(data.get("message"), dict) else {}
    channel_rec = data.get("channel") if isinstance(data.get("channel"), dict) else {}
    slug = str(channel_rec.get("slug") or "").strip()
    where = f"#{slug}" if slug else cid
    line = (
        f"posted {where} ({cid}) seq={msg.get('seq')} id={msg.get('id')} "
        f"kind={msg.get('kind') or kind_server}"
    )
    if data.get("deduped"):
        line += " (deduped: existing message returned)"
    wakes = data.get("wakes") if isinstance(data.get("wakes"), list) else []
    woken = sum(
        1 for w in wakes
        if isinstance(w, dict) and str(w.get("status") or "") == "woken"
    )
    if woken:
        line += f" woken={woken}"
    print(line)
    return 0


def _cmd_react(args, settings):
    url, token, project, thread_id = settings
    emoji = str(args.react or "").strip()
    if not emoji:
        raise UsageError("--react requires an emoji")
    msg_id = str(args.msg_id or "").strip()
    if not msg_id:
        raise UsageError("--react requires --msg-id <message id>")
    cid, _rec = _resolve_channel_id(
        args.channel, url=url, token=token, thread_id=thread_id, project=project
    )
    payload = {"msg_id": msg_id, "emoji": emoji}
    if project:
        payload["project_id"] = project
    api_url = f"{url}/api/channels/{urllib.parse.quote(cid)}/react"
    if args.dry_run:
        _print_dry_run("POST", api_url, payload, as_json=args.as_json)
        return 0
    status, parsed = _request(
        api_url, method="POST", payload=payload, token=token, thread_id=thread_id
    )
    data = _check_status(status, parsed, what=f"reacting in channel {cid}")
    if args.as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(
        f"reaction {data.get('emoji') or emoji} added={data.get('added')} "
        f"msg={data.get('msg_id') or msg_id} channel={cid}"
    )
    return 0


# ---------------------------------------------------------------------------
# CLI plumbing
# ---------------------------------------------------------------------------


def _validate_mode(args):
    has_body = args.body is not None or args.body_file is not None
    if args.list_channels:
        if args.channel or has_body or args.react or args.msg_id:
            raise UsageError("--list takes no --channel/--body/--body-file/--react/--msg-id")
        return
    if args.react:
        if has_body:
            raise UsageError("--react mode carries no message body; use a post for messages")
        if not args.channel:
            raise UsageError("--react requires --channel")
        return
    if args.msg_id:
        raise UsageError("--msg-id is only valid together with --react")
    if not args.channel:
        raise UsageError(
            "nothing to do: pass --list, or --channel <slug-or-id> with --body/--body-file "
            "(post) or --react --msg-id (reaction)"
        )


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="channel-post.py",
        description=(
            "Zero-token CLI helper for WolfeDen Initiative & System channels: list, "
            "post (milestones, handoffs, decisions, 1-level replies) and react."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  channel-post.py --list\n"
            "  channel-post.py --channel '#init-wp-m2a' --body 'PR #41 merged' --kind milestone\n"
            "  channel-post.py --channel init-wp-m2a --body-file handoff.md --kind handoff --bead wp-m2a.4\n"
            "  channel-post.py --channel ch_init_wp_m2a --body 'on it' --parent-msg msg_123\n"
            "  channel-post.py --channel '#init-wp-m2a' --react '👍' --msg-id msg_123\n"
            "  channel-post.py --channel '#init-wp-m2a' --body 'blocked' --mentions '@wolfe' --allow-wake\n"
            "\n"
            "Zero-Wake by default: posts send no_wake=true; --allow-wake is the explicit\n"
            "opt-in for waking @mention targets (bounded: <=2 agent targets, <=10 msgs / <=2KB delta).\n"
            "The thread token is never printed. Exit codes: 0 ok, 2 usage, 1 HTTP/network.\n"
        ),
    )
    parser.add_argument("--url",
                        help=f"WolfeDen base URL (env WOLFEDEN_URL; default {DEFAULT_URL})")
    parser.add_argument("--token", help="Bearer thread token (env WOLFEDEN_THREAD_TOKEN; never printed)")
    parser.add_argument("--project", help="project id (env WOLFEDEN_PROJECT_ID)")
    parser.add_argument("--thread", help="thread id (env WOLFEDEN_THREAD_ID; sent as X-WolfeDen-Thread-Id)")
    parser.add_argument("--list", dest="list_channels", action="store_true",
                        help="list channels (slug, id, name, unread)")
    parser.add_argument("--channel", help="target channel: '#slug', 'slug', or 'ch_...' id")
    parser.add_argument("--body", help="message body text")
    parser.add_argument("--body-file", dest="body_file", help="read the body from a file ('-' = stdin)")
    parser.add_argument("--kind", default="note",
                        help=f"message kind: {', '.join(CLI_KINDS)} (default note)")
    parser.add_argument("--parent-msg", dest="parent_msg",
                        help="message id to reply to (1-level Slack-style thread reply)")
    parser.add_argument("--bead", help="bead id; appended to refs")
    parser.add_argument("--refs", help="comma-separated refs (PR#41,packages/x.py; max 20)")
    parser.add_argument("--mentions", help="comma-separated @handles appended to the body")
    parser.add_argument("--allow-wake", dest="allow_wake", action="store_true",
                        help="opt in to waking @mention targets (default: Zero-Wake)")
    parser.add_argument("--react", help="emoji to toggle as a reaction (0 tokens)")
    parser.add_argument("--msg-id", dest="msg_id", help="message id to react to (with --react)")
    parser.add_argument("--json", dest="as_json", action="store_true",
                        help="machine-readable JSON output")
    parser.add_argument("--dry-run", dest="dry_run", action="store_true",
                        help="print the resolved URL + payload without POSTing "
                             "(slug resolution may issue one read-only GET)")
    return parser


def _harden_streams():
    """Keep emoji/unicode output from crashing on legacy code-page consoles."""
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
        if args.list_channels:
            return _cmd_list(args, settings)
        if args.react:
            return _cmd_react(args, settings)
        return _cmd_post(args, settings)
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