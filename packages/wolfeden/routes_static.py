"""Static page, asset, JS module, and PWA shell routes for WolfeDen (wp-0my.1).

Extracted from ``packages/wolfeden/server.py`` as Phase 1 of incremental
monolith decomposition. All path/config lookups go through ``srv`` (the
``server`` module) so existing tests that monkeypatch ``server.INDEX_HTML``,
``server.GUIDE_HTML``, ``server.ABOUT_HTML``, ``server.ASSETS_DIR``,
``server.DOCS_ASSETS_DIR``, or ``server.JS_DIR`` continue working unchanged.
"""
from __future__ import annotations

import json
import pathlib
import re
import urllib.parse

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Headers that mark a request as agent-originated rather than a human browser.
_AGENT_HEADER_NAMES = ("authorization", "x-wolfeden-thread-id", "x-wolfeden-role", "x-wolfeden-actor")
_HEAD_OPEN_RE = re.compile(r"(<head\b[^>]*>)", re.IGNORECASE)

_SERVICE_WORKER_JS = (
    'self.addEventListener("install", function () { self.skipWaiting(); });\n'
    'self.addEventListener("activate", function (ev) { ev.waitUntil(self.clients.claim()); });\n'
    'self.addEventListener("fetch", function () {});\n'
).encode("utf-8")

_PWA_MANIFEST = {
    "name": "WolfeDen",
    "short_name": "WolfeDen",
    "description": "Warm home base for packrun workers and Claude Code sessions",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#161311",
    "theme_color": "#161311",
    "icons": [
        {"src": "/assets/wolf-icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/assets/wolf-icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/assets/wolf-favicon.svg", "sizes": "any", "type": "image/svg+xml"},
    ],
}


def _safe_filename(raw_name: str) -> str | None:
    """Decode and strictly fence a single static filename (no traversal/slashes)."""
    if not raw_name or "/" in raw_name or "\\" in raw_name:
        return None
    name = urllib.parse.unquote(raw_name)
    if not name or ".." in name or "/" in name or "\\" in name:
        return None
    if not _SAFE_NAME_RE.fullmatch(name):
        return None
    return name


def _read_fenced_file(root_dirs, name: str) -> bytes | None:
    """Read ``name`` strictly from inside one of ``root_dirs`` (symlink-safe)."""
    for root_dir in root_dirs:
        if not root_dir:
            continue
        try:
            base = pathlib.Path(root_dir).resolve()
            target = (base / name).resolve()
        except OSError:
            continue
        if base in target.parents and target.is_file():
            try:
                return target.read_bytes()
            except OSError:
                continue
    return None


def _header_lookup(headers, name: str) -> str:
    """Case-insensitive header fetch; works for plain dicts and ``HTTPMessage``."""
    if headers is None:
        return ""
    name_lower = name.strip().lower()
    try:
        items = headers.items()
    except (AttributeError, TypeError):
        return ""
    for key, value in items:
        try:
            if str(key).strip().lower() == name_lower:
                return str(value or "").strip()
        except (AttributeError, TypeError):
            continue
    return ""


def _request_has_agent_headers(headers) -> bool:
    """True when any agent-identity header is present (or the scope says non-human)."""
    for hdr_name in _AGENT_HEADER_NAMES:
        if _header_lookup(headers, hdr_name):
            return True
    scope = _header_lookup(headers, "X-WolfeDen-Scope").lower()
    if scope and scope != "human":
        return True
    return False


def _accepts_html(headers) -> bool:
    """True only when the client's ``Accept`` header advertises ``text/html``."""
    return "text/html" in _header_lookup(headers, "Accept").lower()


_HUMAN_TOKEN_META_RE = re.compile(r'<meta\s+[^>]*name=["\']wolfeden-human-token["\']', re.IGNORECASE)


def _inject_human_token_meta(raw_bytes: bytes, token: str) -> bytes:
    """Insert the human-session-token meta tag right after the first ``<head>`` tag."""
    text = raw_bytes.decode("utf-8", errors="replace")
    if _HUMAN_TOKEN_META_RE.search(text):
        return raw_bytes
    injected = _HEAD_OPEN_RE.sub(
        lambda m: m.group(1) + f'\n<meta name="wolfeden-human-token" content="{token}">',
        text,
        count=1,
    )
    return injected.encode("utf-8")


def _serve_html_with_human_token(handler, raw_bytes: bytes, srv) -> None:
    """Serve an HTML page, attaching the human session token only to real browsers.

    Agents (identified by their headers, or a non-``text/html`` Accept) get the
    bytes unchanged; DEMO_MODE never leaks a real token.
    """
    headers = getattr(handler, "headers", None)
    attach_token = (
        not getattr(srv, "DEMO_MODE", False)
        and hasattr(srv, "get_human_session_token")
        and hasattr(srv, "build_human_session_cookie_header")
        and not _request_has_agent_headers(headers)
        and _accepts_html(headers)
    )
    if attach_token:
        token = srv.get_human_session_token()
        out_bytes = _inject_human_token_meta(raw_bytes, token)
        is_https = _header_lookup(headers, "X-Forwarded-Proto").lower() == "https"
        cookie_hdr = srv.build_human_session_cookie_header(secure=is_https)
        handler._send(
            200,
            out_bytes,
            "text/html; charset=utf-8",
            cache_control="no-store",
            extra_headers={"Set-Cookie": cookie_hdr},
        )
        return
    handler._send(200, raw_bytes, "text/html; charset=utf-8")


def serve_asset(handler, raw_name: str, srv) -> None:
    """Serve an allowlisted image/SVG asset from ``ASSETS_DIR`` or ``DOCS_ASSETS_DIR``."""
    name = _safe_filename(raw_name)
    if not name:
        handler._json(404, {"error": "not found"})
        return
    ext = pathlib.Path(name).suffix.lower()
    ctype = srv.ASSET_CONTENT_TYPES.get(ext)
    if not ctype:
        handler._json(404, {"error": "not found"})
        return
    body = _read_fenced_file((srv.ASSETS_DIR, srv.DOCS_ASSETS_DIR), name)
    if body is None:
        handler._json(404, {"error": "not found"})
        return
    handler._send(200, body, ctype, cache_control="public, max-age=3600")


def serve_js(handler, raw_name: str, srv) -> None:
    """Serve a local frontend ``.js`` module strictly from ``JS_DIR``."""
    name = _safe_filename(raw_name)
    if not name or pathlib.Path(name).suffix.lower() != ".js":
        handler._json(404, {"error": "not found"})
        return
    body = _read_fenced_file((srv.JS_DIR,), name)
    if body is None:
        handler._json(404, {"error": "not found"})
        return
    handler._send(
        200,
        body,
        "application/javascript; charset=utf-8",
        cache_control="no-cache",
    )


def handle_static_get(handler, path: str, parts: list[str], srv) -> bool:
    """Handle WolfeDen static HTML, asset, JS module, and PWA shell GET routes.

    Returns ``True`` when the request was handled (response already sent), or
    ``False`` when the caller should continue dispatching API routes.
    """
    if path in ("/", "/index.html"):
        try:
            body = srv.INDEX_HTML.read_bytes()
        except OSError:
            handler._json(500, {"error": "WolfeDen UI not found"})
            return True
        _serve_html_with_human_token(handler, body, srv)
        return True

    if path in ("/guide", "/guide.html"):
        try:
            body = srv.GUIDE_HTML.read_bytes()
        except OSError:
            handler._json(404, {"error": "WolfeDen guide not found"})
            return True
        _serve_html_with_human_token(handler, body, srv)
        return True

    if path in ("/about", "/about.html"):
        try:
            body = srv.ABOUT_HTML.read_bytes()
        except OSError:
            handler._json(404, {"error": "WolfeDen about page not found"})
            return True
        _serve_html_with_human_token(handler, body, srv)
        return True

    if parts and parts[0] == "assets":
        if len(parts) == 2:
            serve_asset(handler, parts[1], srv)
        else:
            handler._json(404, {"error": "not found"})
        return True

    if parts and parts[0] == "js":
        if len(parts) == 2:
            serve_js(handler, parts[1], srv)
        else:
            handler._json(404, {"error": "not found"})
        return True

    if path == "/favicon.ico":
        serve_asset(handler, "wolf-favicon.svg", srv)
        return True

    if path == "/manifest.json":
        payload = json.dumps(_PWA_MANIFEST, ensure_ascii=False).encode("utf-8")
        handler._send(200, payload, "application/manifest+json; charset=utf-8")
        return True

    if path == "/sw.js":
        handler._send(
            200,
            _SERVICE_WORKER_JS,
            "application/javascript; charset=utf-8",
            cache_control="no-cache",
        )
        return True

    return False
