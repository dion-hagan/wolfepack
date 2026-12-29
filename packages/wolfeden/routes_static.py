"""Static page, asset, JS module, and PWA shell routes for WolfeDen (wp-0my.1).

Extracted from ``packages/wolfeden/server.py`` as Phase 1 of incremental
monolith decomposition. All path/config lookups go through ``srv`` (the
``server`` module) so existing tests that monkeypatch ``server.INDEX_HTML``,
``server.GUIDE_HTML``, ``server.ABOUT_HTML``, ``server.ASSETS_DIR``,
``server.DOCS_ASSETS_DIR``, or ``server.JS_DIR`` continue working unchanged.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import socket
import urllib.parse

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Wolf GIF reaction cards (wp-06a.52): browser-downloaded basenames may carry
# spaces, parentheses, dots, hyphens and underscores ("fox-belly-rub (1).gif").
# Anything else -- traversal, control chars, dotfiles, other extensions -- is
# rejected before the filesystem is touched.
_WOLF_GIF_EXTS = frozenset({".gif", ".webp", ".png"})
_WOLF_GIF_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()'-]*$")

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


def _extract_host_without_port(host_header: str) -> str | None:
    """Extract lowercase hostname from a ``Host`` header, stripping optional ``:port``."""
    raw = str(host_header or "").strip().lower()
    if not raw or any(ch in raw for ch in (" ", "\t", "\r", "\n", "/", "\\", "@", "?", "#", "*")):
        return None
    # Handle bracketed IPv6 like "[::1]:4100" or "[::1]"
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return None
        host_only = raw[1:end]
        rest = raw[end + 1:]
        if rest:
            if not rest.startswith(":") or not rest[1:].isdigit():
                return None
            port = int(rest[1:])
            if port < 1 or port > 65535:
                return None
        return host_only or None
    if ":" in raw:
        host_only, port_str = raw.rsplit(":", 1)
        if ":" in host_only or not port_str.isdigit():
            return None
        port = int(port_str)
        if port < 1 or port > 65535:
            return None
    else:
        host_only = raw
    return host_only or None


def _is_trusted_lan_host(host_header: str, bound_host: str, lan_mod) -> bool:
    """Return True when ``Host`` names this host's explicit bind address, LAN IP, or hostname."""
    host_only = _extract_host_without_port(host_header)
    if not host_only:
        return False
    norm_bound = str(bound_host or "").strip().lower()
    if norm_bound.startswith("[") and norm_bound.endswith("]"):
        norm_bound = norm_bound[1:-1]
    if norm_bound and norm_bound not in ("0.0.0.0", "::", "*") and host_only == norm_bound:
        return True
    discover = getattr(lan_mod, "discover_lan_ips", None)
    if callable(discover):
        try:
            lan_ips = {str(ip).strip().lower() for ip in (discover() or []) if ip}
        except Exception:
            lan_ips = set()
        if host_only in lan_ips:
            return True
    try:
        local_name = str(socket.gethostname() or "").strip().lower()
    except OSError:
        local_name = ""
    if local_name and host_only in (local_name, f"{local_name}.local"):
        return True
    return False


def _is_trusted_loopback_host(host_header: str) -> bool:
    """Return True iff ``Host`` names loopback (blocks DNS-rebinding hosts)."""
    host_only = _extract_host_without_port(host_header)
    return host_only in ("127.0.0.1", "localhost", "::1")


def _is_browser_navigation_request(headers) -> bool:
    """True only for genuine top-level browser document navigations.

    Requires Fetch Metadata headers sent automatically by modern browsers on
    top-level loopback/HTTPS document loads (``Sec-Fetch-Mode: navigate``,
    ``Sec-Fetch-Dest: document``, ``Sec-Fetch-Site: none|same-origin``), which
    rejects bare ``curl -H 'Accept: text/html'``, cross-site iframes, and
    non-navigation ``fetch()`` calls.
    """
    if not _accepts_html(headers):
        return False
    mode = _header_lookup(headers, "Sec-Fetch-Mode").lower()
    dest = _header_lookup(headers, "Sec-Fetch-Dest").lower()
    site = _header_lookup(headers, "Sec-Fetch-Site").lower()
    if mode != "navigate" or dest != "document":
        return False
    return site in ("none", "same-origin")


def _strict_human_pairing_enabled() -> bool:
    """Opt-in flag disabling automatic HTML token minting in favor of /pair."""
    val = str(os.environ.get("WOLFEDEN_STRICT_HUMAN_PAIRING") or "").strip().lower()
    return val in ("1", "true", "yes")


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

    Rejects:
    - ``DEMO_MODE`` or ``WOLFEDEN_STRICT_HUMAN_PAIRING=1``
    - Requests carrying any agent identity header
    - Non-browser / cross-site requests lacking Fetch Metadata navigation headers
    - Untrusted ``Host`` headers on loopback binds (DNS-rebinding defense)
    """
    headers = getattr(handler, "headers", None)
    host_hdr = _header_lookup(headers, "Host")
    is_https = _header_lookup(headers, "X-Forwarded-Proto").lower() == "https"
    host_ok = False
    try:
        bound_host = handler._lan_hub_bound_host() if hasattr(handler, "_lan_hub_bound_host") else "127.0.0.1"
        lan_mod = getattr(srv, "_lan_hub", None)
        is_lan_bind = bool(lan_mod and lan_mod.is_non_loopback_bind_host(bound_host))
        if not is_lan_bind:
            host_ok = _is_trusted_loopback_host(host_hdr)
        else:
            remote_addr = handler._lan_hub_remote_addr() if hasattr(handler, "_lan_hub_remote_addr") else ""
            is_loopback_remote = (
                not remote_addr
                or (lan_mod is not None and lan_mod.is_loopback_address(remote_addr))
            )
            if is_loopback_remote:
                # Loopback connections bypass the LAN pairing gate, so keep
                # strict Host validation (blocks local DNS rebinding on 0.0.0.0 binds).
                host_ok = (
                    _is_trusted_loopback_host(host_hdr)
                    or _is_trusted_lan_host(host_hdr, bound_host, lan_mod)
                )
            else:
                # Non-loopback clients have already passed _enforce_lan_hub_auth
                # (256-bit LAN pairing token/cookie); allow LAN IP / MagicDNS / mDNS.
                host_ok = True
    except Exception:
        host_ok = False

    attach_token = (
        not getattr(srv, "DEMO_MODE", False)
        and not _strict_human_pairing_enabled()
        and hasattr(srv, "get_human_session_token")
        and hasattr(srv, "build_human_session_cookie_header")
        and not _request_has_agent_headers(headers)
        and host_ok
        and _is_browser_navigation_request(headers)
    )
    if attach_token:
        token = srv.get_human_session_token()
        out_bytes = _inject_human_token_meta(raw_bytes, token)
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


def serve_css(handler, raw_name: str, srv) -> None:
    """Serve a local frontend ``.css`` stylesheet strictly from ``CSS_DIR``."""
    name = _safe_filename(raw_name)
    if not name or pathlib.Path(name).suffix.lower() != ".css":
        handler._json(404, {"error": "not found"})
        return
    body = _read_fenced_file((srv.CSS_DIR,), name)
    if body is None:
        handler._json(404, {"error": "not found"})
        return
    handler._send(200, body, "text/css; charset=utf-8", cache_control="no-cache")


def _safe_wolf_gif_name(raw_name: str) -> str | None:
    """Decode and strictly fence one Wolf GIF reaction filename (wp-06a.52).

    Rejects path traversal (``..``, slashes), NUL/control characters,
    dotfiles and any extension outside ``_WOLF_GIF_EXTS``; allows the
    spaces/parens/dots/hyphens/underscores of ordinary browser downloads.
    """
    if not raw_name:
        return None
    name = urllib.parse.unquote(raw_name)
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return None
    if name.startswith("."):
        return None
    if not _WOLF_GIF_NAME_RE.fullmatch(name):
        return None
    if pathlib.PurePosixPath(name).suffix.lower() not in _WOLF_GIF_EXTS:
        return None
    return name


def serve_wolf_gif_asset(handler, raw_name: str, srv) -> None:
    """Serve one reaction GIF strictly from ``ASSETS_DIR/wolf-gifs`` (wp-06a.52).

    ``_read_fenced_file`` resolves symlinks, so a link escaping the folder
    fails closed with 404; bad names get 400. ``_send`` always attaches
    ``X-Content-Type-Options: nosniff``.
    """
    name = _safe_wolf_gif_name(raw_name)
    if not name:
        handler._json(400, {"error": "invalid asset name"})
        return
    ext = pathlib.PurePosixPath(name).suffix.lower()
    ctype = srv.ASSET_CONTENT_TYPES.get(ext)
    if not ctype:
        handler._json(400, {"error": "unsupported asset type"})
        return
    wolf_dir = pathlib.Path(srv.ASSETS_DIR) / "wolf-gifs"
    body = _read_fenced_file((wolf_dir,), name)
    if body is None:
        handler._json(404, {"error": "not found"})
        return
    handler._send(200, body, ctype, cache_control="public, max-age=300")


def handle_get_wolf_gifs_manifest(handler, path: str, parts: list[str], srv) -> bool:
    """Serve ``GET /api/assets/wolf-gifs`` (wp-06a.52).

    Returns the live sorted manifest of regular, non-symlink reaction images
    in ``ASSETS_DIR/wolf-gifs`` as ``{ok, files, urls}``; an absent or empty
    folder yields empty lists rather than an error.
    """
    if path != "/api/assets/wolf-gifs" or len(parts) != 3:
        return False
    wolf_dir = pathlib.Path(srv.ASSETS_DIR) / "wolf-gifs"
    names = []
    try:
        if wolf_dir.is_dir():
            for entry in wolf_dir.iterdir():
                try:
                    if entry.is_symlink() or not entry.is_file():
                        continue
                except OSError:
                    continue
                if _safe_wolf_gif_name(entry.name):
                    names.append(entry.name)
    except OSError:
        names = []
    names.sort(key=lambda n: n.lower())
    urls = ["/assets/wolf-gifs/" + urllib.parse.quote(n) for n in names]
    handler._json(200, {"ok": True, "files": names, "urls": urls})
    return True


def serve_theme_asset(handler, raw_name: str, srv) -> None:
    """Serve an allowlisted chat-wallpaper image strictly from ``ASSETS_DIR/themes``.

    Build-time theme art (wp-l4a): long-lived immutable files, so this route
    caches for a day while general ``/assets/`` stays at one hour.
    """
    name = _safe_filename(raw_name)
    if not name:
        handler._json(404, {"error": "not found"})
        return
    ext = pathlib.Path(name).suffix.lower()
    ctype = srv.ASSET_CONTENT_TYPES.get(ext)
    if not ctype:
        handler._json(404, {"error": "not found"})
        return
    theme_dir = pathlib.Path(srv.ASSETS_DIR) / "themes"
    body = _read_fenced_file((theme_dir,), name)
    if body is None:
        handler._json(404, {"error": "not found"})
        return
    handler._send(200, body, ctype, cache_control="public, max-age=86400")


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

    if path in ("/mobile", "/mobile.html"):
        try:
            body = srv.MOBILE_HTML.read_bytes()
        except OSError:
            handler._json(404, {"error": "WolfeDen mobile companion not found"})
            return True
        _serve_html_with_human_token(handler, body, srv)
        return True

    if parts and parts[0] == "assets":
        if len(parts) == 2:
            serve_asset(handler, parts[1], srv)
        elif len(parts) == 3 and parts[1] == "themes":
            serve_theme_asset(handler, parts[2], srv)
        elif len(parts) == 3 and parts[1] == "wolf-gifs":
            serve_wolf_gif_asset(handler, parts[2], srv)
        else:
            handler._json(404, {"error": "not found"})
        return True

    if parts and parts[0] == "css":
        if len(parts) == 2:
            serve_css(handler, parts[1], srv)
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
