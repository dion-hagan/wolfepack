#!/usr/bin/env python3
"""Set or clear the WolfeDen sidebar iMessage-style status preview for the current thread.

Stdlib-only helper for Windows PowerShell and Unix shells. Reads WOLFEDEN_THREAD_ID
and WOLFEDEN_URL from the environment by default.

Examples:
    python C:/code/wolfepack/scripts/set-preview.py --kind action "Action needed: confirm rollout window"
    python C:/code/wolfepack/scripts/set-preview.py --kind working "Working: running unit tests"
    python C:/code/wolfepack/scripts/set-preview.py --clear
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

ALLOWED_KINDS = ("working", "action", "blocked", "done", "idle")
DEFAULT_URL = "http://127.0.0.1:4100"


def build_parser():
    parser = argparse.ArgumentParser(
        description="Set or clear the WolfeDen sidebar status preview for a thread.",
    )
    parser.add_argument(
        "message",
        nargs="*",
        help="Concise ~1-sentence preview text (front-load status/action cue). Omit with --clear.",
    )
    parser.add_argument(
        "--kind",
        "-k",
        choices=ALLOWED_KINDS,
        default="working",
        help="Preview kind: working (default), action, blocked, done, or idle.",
    )
    parser.add_argument(
        "--thread",
        "-t",
        default=None,
        help="Canonical WolfeDen thread ID (defaults to WOLFEDEN_THREAD_ID env var).",
    )
    parser.add_argument(
        "--url",
        "-u",
        default=None,
        help="WolfeDen server base URL (defaults to WOLFEDEN_URL env var or %s)." % DEFAULT_URL,
    )
    parser.add_argument(
        "--clear",
        action="store_true",
        help="Clear the current status preview for the thread.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=5.0,
        help="HTTP request timeout in seconds (default: 5.0).",
    )
    parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Suppress stdout confirmation on success.",
    )
    return parser


def normalize_base_url(raw_url):
    base = (raw_url or DEFAULT_URL).strip().rstrip("/")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in base):
        raise ValueError("invalid WolfeDen URL: %r (contains whitespace or control characters)" % (raw_url,))
    parsed = urllib.parse.urlparse(base)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("invalid WolfeDen URL: %r (expected clean http:// or https:// origin)" % (raw_url,))
    return base


def _is_loopback_url(url):
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    return host in ("127.0.0.1", "localhost", "::1")


def post_preview(thread_id, text, kind="working", base_url=DEFAULT_URL, timeout=5.0):
    tid = (thread_id or "").strip()
    if not tid:
        raise ValueError("missing thread ID: pass --thread or set WOLFEDEN_THREAD_ID")
    url = normalize_base_url(base_url) + "/api/preview"
    body = json.dumps(
        {"thread_id": tid, "text": text, "kind": kind},
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    thread_tok = os.environ.get("WOLFEDEN_THREAD_TOKEN", "").strip()
    if thread_tok:
        headers["Authorization"] = "Bearer " + thread_tok
    else:
        human_tok = os.environ.get("WOLFEDEN_HUMAN_TOKEN", "").strip()
        if human_tok:
            headers["X-WolfeDen-Human-Token"] = human_tok
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers=headers,
    )
    if _is_loopback_url(url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        cm = opener.open(req, timeout=timeout)
    else:
        cm = urllib.request.urlopen(req, timeout=timeout)
    with cm as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw) if raw.strip() else {"ok": True}


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    thread_id = args.thread if args.thread is not None else os.environ.get("WOLFEDEN_THREAD_ID", "")
    base_url = args.url if args.url is not None else os.environ.get("WOLFEDEN_URL", DEFAULT_URL)

    if args.clear:
        text = ""
    else:
        text = " ".join(args.message).strip()
        if not text:
            sys.stderr.write("error: provide preview text or pass --clear\n")
            return 2

    try:
        result = post_preview(
            thread_id=thread_id,
            text=text,
            kind=args.kind,
            base_url=base_url,
            timeout=max(0.5, float(args.timeout)),
        )
    except ValueError as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 2
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        sys.stderr.write("error: HTTP %s from WolfeDen%s\n" % (exc.code, (": " + detail) if detail else ""))
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        sys.stderr.write("error: could not reach WolfeDen at %s (%s)\n" % (base_url, exc))
        return 1

    if not args.quiet:
        preview = result.get("status_preview") or ""
        kind = result.get("status_preview_kind") or ""
        if preview:
            sys.stdout.write("[%s] %s\n" % (kind or args.kind, preview))
        else:
            sys.stdout.write("cleared preview for %s\n" % (result.get("id") or thread_id))
    return 0


if __name__ == "__main__":
    sys.exit(main())
