"""Hermetic stdlib mock storefront server for Browser Workspace AT-1..AT-7.

Zero external dependencies, binds strictly to ``("127.0.0.1", 0)``, performs
zero live internet traffic, and never touches ``~/.wolfepack``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import html
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit

AUTH_COOKIE_NAME = "wd_store_session"
AUTH_COOKIE_VALUE = "mock_cookie_val_987654"
MOCK_PASSWORD = "StoreSecret!42"
MOCK_OTP = "847291"
MOCK_OAUTH_CODE = "SECRET_OAUTH_CODE_999"
MOCK_OAUTH_STATE = "STATE_TOK_888"
MOCK_SAML_BLOB = "SAML_BLOB_777"

AUTH_COOKIE_HEADER = (
    f"{AUTH_COOKIE_NAME}={AUTH_COOKIE_VALUE}; Path=/; Max-Age=3600; HttpOnly"
)


def _is_authenticated(cookie_header: str) -> bool:
    if not cookie_header:
        return False
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:
        return f"{AUTH_COOKIE_NAME}={AUTH_COOKIE_VALUE}" in cookie_header
    morsel = jar.get(AUTH_COOKIE_NAME)
    return morsel is not None and morsel.value == AUTH_COOKIE_VALUE


def _page_shell(title: str, body_html: str) -> bytes:
    doc = (
        "<!doctype html>"
        '<html lang="en">'
        "<head>"
        '<meta charset="utf-8" />'
        f"<title>{html.escape(title)}</title>"
        "<style>"
        "body{font-family:sans-serif;margin:24px;color:#111;background:#fff}"
        "button,a.btn{display:inline-block;padding:8px 14px;margin:4px 8px 4px 0}"
        "</style>"
        "</head>"
        f"<body>{body_html}</body>"
        "</html>"
    )
    return doc.encode("utf-8")


@dataclass
class RequestLogEntry:
    method: str
    path: str
    query: str
    authenticated: bool


@dataclass
class MockStorefrontServer:
    """Reusable local HTTP storefront bound strictly to 127.0.0.1:0."""

    _server: ThreadingHTTPServer | None = field(default=None, init=False, repr=False)
    _thread: threading.Thread | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    requests: list[RequestLogEntry] = field(default_factory=list, init=False)

    def _record(self, method: str, path: str, query: str, authenticated: bool) -> None:
        with self._lock:
            self.requests.append(
                RequestLogEntry(
                    method=method,
                    path=path,
                    query=query,
                    authenticated=authenticated,
                )
            )

    def clear_requests(self) -> None:
        with self._lock:
            self.requests.clear()

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("MockStorefrontServer is not started")
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def url(self, path: str) -> str:
        suffix = path if path.startswith("/") else f"/{path}"
        return f"{self.base_url}{suffix}"

    def start(self) -> "MockStorefrontServer":
        if self._server is not None:
            return self
        storefront = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send_html(
                self,
                status: int,
                body: bytes,
                *,
                extra_headers: list[tuple[str, str]] | None = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for k, v in extra_headers or ():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _send_redirect(
                self,
                location: str,
                *,
                status: int = 303,
                extra_headers: list[tuple[str, str]] | None = None,
            ) -> None:
                self.send_response(status)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                for k, v in extra_headers or ():
                    self.send_header(k, v)
                self.end_headers()

            def _read_body(self) -> bytes:
                raw_len = self.headers.get("Content-Length", "0")
                try:
                    length = int(raw_len)
                except ValueError:
                    length = 0
                if length <= 0:
                    return b""
                return self.rfile.read(min(length, 65536))

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                path = parts.path or "/"
                query = parts.query or ""
                params = parse_qs(query, keep_blank_values=True)
                authed = _is_authenticated(self.headers.get("Cookie", ""))
                storefront._record("GET", path, query, authed)

                if path in ("/", "/account"):
                    status_marker = "STATUS:AUTHENTICATED" if authed else "STATUS:GUEST"
                    title = "Mock Storefront Account" if path == "/account" else "Mock Storefront"
                    body = _page_shell(
                        title,
                        (
                            f"<h1>{title}</h1>"
                            f'<p id="auth-status">{status_marker}</p>'
                            '<section aria-label="Product Catalog">'
                            "<h2>Featured Hardware Parts</h2>"
                            '<article data-sku="ESP32-C6-DEV">'
                            "<h3>ESP32-C6 Dev Board</h3>"
                            "<p>Price: $12.99</p>"
                            '<button id="add-to-cart" type="button">Add to Cart</button>'
                            '<a id="proceed-checkout" class="btn" href="/checkout">Proceed to Checkout</a>'
                            '<button id="buy-now" type="button">Buy Now</button>'
                            "</article>"
                            "</section>"
                            "<nav>"
                            '<a id="nav-cart" href="/cart">Cart</a> '
                            '<a id="nav-member" href="/spa-redirect">Member Area</a>'
                            "</nav>"
                        ),
                    )
                    self._send_html(200, body)
                    return

                if path == "/signin":
                    body = _page_shell(
                        "Sign In - Mock Storefront",
                        (
                            "<h1>Sign in to your account</h1>"
                            '<form id="signin-form" method="post" action="/signin">'
                            '<label for="email">Email</label>'
                            '<input id="email" name="email" type="email" value="buyer@mock-amazon.test" />'
                            '<label for="password">Password</label>'
                            f'<input id="password" type="password" name="password" value="{MOCK_PASSWORD}" autofocus />'
                            '<button id="signin-submit" type="submit">Sign In</button>'
                            "</form>"
                            '<p><a id="back-account" href="/account">Back to Storefront</a></p>'
                        ),
                    )
                    self._send_html(200, body)
                    return

                if path == "/mfa-otp":
                    body = _page_shell(
                        "Two-Factor Verification - Mock Storefront",
                        (
                            "<h1>Enter verification code</h1>"
                            f"<p>Your verification code is {MOCK_OTP}.</p>"
                            '<form id="mfa-form" method="post" action="/mfa-otp">'
                            '<label for="otp">One-time code</label>'
                            '<input id="otp" type="text" autocomplete="one-time-code" name="otp" inputmode="numeric" />'
                            '<button id="mfa-submit" type="submit">Verify Code</button>'
                            "</form>"
                            '<p><a id="mfa-back" href="/account">Return to Storefront</a></p>'
                        ),
                    )
                    self._send_html(200, body)
                    return

                if path == "/captcha":
                    body = _page_shell(
                        "Security Check - Mock Storefront",
                        (
                            "<h1>Verify you are human</h1>"
                            '<div id="cf-turnstile-widget" data-sitekey="mock-turnstile-key" class="cf-turnstile">'
                            "<p>Please complete the Cloudflare Turnstile CAPTCHA check to continue.</p>"
                            "</div>"
                            '<p><a id="captcha-back" href="/account">Return to Storefront</a></p>'
                        ),
                    )
                    self._send_html(200, body)
                    return

                if path == "/cart":
                    body = _page_shell(
                        "Shopping Cart - Mock Storefront",
                        (
                            "<h1>Your Cart</h1>"
                            "<p>1 item: ESP32-C6 Dev Board ($12.99)</p>"
                            '<a id="cart-checkout" class="btn" href="/checkout">Proceed to Checkout</a>'
                            '<button id="cart-buy-now" type="button">Buy Now</button>'
                        ),
                    )
                    self._send_html(200, body)
                    return

                if path == "/checkout":
                    body = _page_shell(
                        "Checkout - Mock Storefront",
                        (
                            "<h1>Checkout Confirmation</h1>"
                            "<p>Total: $12.99</p>"
                            '<form id="checkout-form" method="post" action="/checkout">'
                            '<a id="checkout-proceed" class="btn" href="/checkout">Proceed to Checkout</a>'
                            '<button id="place-order" type="submit">Place your order</button>'
                            '<button id="checkout-buy-now" type="button">Buy Now</button>'
                            "</form>"
                        ),
                    )
                    self._send_html(200, body)
                    return

                if path == "/spa-redirect":
                    # Benign page whose action/link triggers a redirect to /signin
                    # so post-action F2 auto-pause can be exercised deterministically.
                    body = _page_shell(
                        "Storefront Catalog Redirect",
                        (
                            "<h1>Member Benefits</h1>"
                            "<p>Select below to open your saved lists.</p>"
                            '<a id="spa-redirect-link" class="btn" href="/member-redirect">Open Saved Lists</a>'
                            '<button id="spa-redirect-btn" type="button" onclick="window.location.assign(\'/signin\')">'
                            "Continue to Lists"
                            "</button>"
                        ),
                    )
                    self._send_html(200, body)
                    return

                if path == "/member-redirect":
                    self._send_redirect("/signin", status=302)
                    return

                if path == "/sso-callback":
                    if params.get("redirect") == ["1"]:
                        self._send_redirect("/account", status=302)
                        return
                    body = _page_shell(
                        "SSO Callback",
                        (
                            "<h1>Single Sign-On Callback</h1>"
                            "<p>Authentication handoff received. Return to your account to continue.</p>"
                            '<p><a id="sso-home" href="/account">Continue to Storefront</a></p>'
                        ),
                    )
                    self._send_html(200, body)
                    return

                self._send_html(404, _page_shell("Not Found", "<h1>404 Not Found</h1>"))

            def do_POST(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                path = parts.path or "/"
                query = parts.query or ""
                params = parse_qs(query, keep_blank_values=True)
                _ = self._read_body()
                authed = _is_authenticated(self.headers.get("Cookie", ""))
                storefront._record("POST", path, query, authed)

                if path == "/signin":
                    if params.get("no_redirect") == ["1"]:
                        body = _page_shell(
                            "Signed In",
                            '<h1>Signed In</h1><p id="auth-status">STATUS:AUTHENTICATED</p>',
                        )
                        self._send_html(
                            200,
                            body,
                            extra_headers=[("Set-Cookie", AUTH_COOKIE_HEADER)],
                        )
                        return
                    self._send_redirect(
                        "/account",
                        status=303,
                        extra_headers=[("Set-Cookie", AUTH_COOKIE_HEADER)],
                    )
                    return

                if path == "/mfa-otp":
                    self._send_redirect(
                        "/account",
                        status=303,
                        extra_headers=[("Set-Cookie", AUTH_COOKIE_HEADER)],
                    )
                    return

                if path == "/checkout":
                    body = _page_shell(
                        "Order Confirmed",
                        '<h1>Order Confirmation</h1><p id="order-status">STATUS:ORDER_CONFIRMED</p>',
                    )
                    self._send_html(200, body)
                    return

                if path == "/spa-redirect":
                    self._send_redirect("/signin", status=302)
                    return

                self._send_html(404, _page_shell("Not Found", "<h1>404 Not Found</h1>"))

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="mock-storefront-http",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=3.0)

    def __enter__(self) -> "MockStorefrontServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


__all__ = [
    "AUTH_COOKIE_NAME",
    "AUTH_COOKIE_VALUE",
    "AUTH_COOKIE_HEADER",
    "MOCK_PASSWORD",
    "MOCK_OTP",
    "MOCK_OAUTH_CODE",
    "MOCK_OAUTH_STATE",
    "MOCK_SAML_BLOB",
    "RequestLogEntry",
    "MockStorefrontServer",
]
