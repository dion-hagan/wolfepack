"""Harbor agent adapter: expose WolfePack's ``howl`` harness to the
FrontierHarness Eval and Terminal-Bench 2.1 datasets.

Registered with Harbor 0.30.0 as::

    harbor run -d frontier-harness-eval/frontier-harness-eval \
        --agent benchmarks.frontier_harness.howl_harbor_agent:HowlHarborAgent \
        --include-task-name terminal-bench/distributed-dedup

The module is stdlib-only and imports without the ``harbor`` package installed
(it subclasses ``harbor.agents.base.BaseAgent`` only when Harbor is present,
falling back to ``object`` otherwise): :class:`HowlHarborAgent` follows
Harbor's duck-typed agent protocol (``name()``, ``version()``,
``setup(environment)``, ``run(instruction, environment, context)``). Each task
delegates to ``howl run --model <model> --effort max --permission-mode
acceptEdits``.

Linux containers (Harbor 0.30.0 Docker environments) get a real ``howl``
bootstrap: :func:`build_linux_howl_binary` cross-compiles ``packages/howl``
(``GOOS=linux GOARCH=amd64 CGO_ENABLED=0``, cached by a source fingerprint)
and :func:`stage_howl_in_environment` uploads it plus the WolfePack skills and
standing rules into ``/opt/wolfepack``. When the Go toolchain is missing,
staging falls back to a ``howl`` already installed inside the container and
reports cleanly when neither is available - it never raises.

Isolation (Standing Rule #7) mirrors ``benchmarks/coder_eval/howl_adapter.py``:
every task runs with ``CLAUDE_HOME`` / ``WOLFE_DIR`` / ``RUNS_DIR`` and the
``WOLFEPACK_*`` state directories inside a throwaway ``wolfepack-harbor-*``
temp dir (``/tmp/wolfepack-harbor-<uuid>`` in containers), every ``WOLFEDEN_*``
variable is stripped, ``WOLFEPACK_BENCHMARK_MODE=1`` is set, and the sandbox
is removed in a ``finally`` block so live WolfeDen state is never mutated.

Named subsets: ``pinned-subset.yaml`` carries the default FrontierHarness
section plus curated ``subsets:`` (e.g. ``tb21``). Pass ``--subset tb21`` on
the CLI or ``subset="tb21"`` to :func:`load_pinned_subset` /
:func:`load_subset_metadata` to run that dataset instead.

Operator helpers::

    python benchmarks/frontier_harness/howl_harbor_agent.py --preflight
    python benchmarks/frontier_harness/howl_harbor_agent.py --print-cmd --limit 5
    python benchmarks/frontier_harness/howl_harbor_agent.py --print-cmd --subset tb21
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import inspect
import ipaddress
import json
import math
import os
import pathlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

try:  # Optional: subclass Harbor's BaseAgent when the package is installed.
    from harbor.agents.base import BaseAgent as _HarborBaseAgent
except ImportError:  # stdlib-only fallback; duck typing still satisfies Harbor.
    _HarborBaseAgent = object

try:  # Optional: the marker type for "a genuine Harbor environment".
    from harbor.environments.base import BaseEnvironment as _HarborBaseEnvironment
except ImportError:  # stdlib-only fallback: never a real Harbor environment.
    _HarborBaseEnvironment = object

__version__ = "0.2.0"

DEFAULT_DATASET = "frontier-harness-eval/frontier-harness-eval"
# Curated Terminal-Bench 2.1 subset (``subsets.tb21`` in pinned-subset.yaml).
TB21_DATASET = "NovitaAI/tb21-code-debug"
AGENT_IMPORT_PATH = "benchmarks.frontier_harness.howl_harbor_agent:HowlHarborAgent"

DEFAULT_MODEL = "local-basalt"
DEFAULT_EFFORT = "max"
DEFAULT_PERMISSION_MODE = "acceptEdits"
# Frontier tasks are larger than coder-eval snippets; the default is generous
# and overridable per agent instance.
DEFAULT_TIMEOUT_S = 600
SANDBOX_PREFIX = "wolfepack-harbor-"

# Container bootstrap targets (Linux Harbor hosts running Docker environments).
REMOTE_HOWL_PATH = "/usr/local/bin/howl"
REMOTE_WOLFE_DIR = "/opt/wolfepack"
# Basalt URL Dockerized containers use to reach the host GPU server; the
# start-basalt.ps1 script launches Basalt with --allowed-host for this name.
DEFAULT_DOCKER_BASALT_URL = "http://host.docker.internal:8085"

# Local-first -> cloud escalation. Phase 1 runs the local model under a small
# budget; anything but a clean ``done`` escalates in place to the cloud model.
DEFAULT_LOCAL_MODEL = "local-basalt"
DEFAULT_ESCALATE_MODEL = "antigravity-pro"
DEFAULT_LOCAL_TIMEOUT_S = 300
DEFAULT_LOCAL_MAX_TURNS = 40
DEFAULT_ESCALATE_TIMEOUT_S = 600
DEFAULT_ESCALATE_MAX_TURNS = 80

# Container ``claude`` CLI bootstrap.
DEFAULT_CLAUDE_VERSION = "latest"

# Host-side relay upstreams (the operator's machine, not the container).
DEFAULT_BASALT_UPSTREAM = ("127.0.0.1", 8085)
DEFAULT_CCR_UPSTREAM = ("127.0.0.1", 3456)
DEFAULT_DOCKER_HOST = "host.docker.internal"

# OpenRouter pricing used only when CCR's usage log has no cost of its own.
DEFAULT_OPENROUTER_PRICING: dict[str, dict[str, float]] = {
    "google/gemini-4-neon": {
        "input_per_m": 3.00,
        "cache_read_per_m": 0.15,
        "output_per_m": 15.00,
    },
}

PINNED_SUBSET_PATH = pathlib.Path(__file__).resolve().parent / "pinned-subset.yaml"

# Canonical name for the top-level ``tasks:`` section of the pinned subset.
DEFAULT_SUBSET_NAME = "frontier-harness"

_STANDING_RULES_REMOTE_NAME = "wolfepack-standing-rules.md"
_CONTAINER_CLAUDE_MD_STUB = (
    "# Benchmark container stub: WolfePack repo-root discovery marker."
)
_CONTAINER_SERVER_PY_STUB = (
    "# Benchmark container stub: see CLAUDE.md in the same root."
)

_INT_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+\.\d+$")

#: Every method the relay forwards verbatim to its upstream.
_RELAY_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")

#: Headers that belong to one hop only and must never be forwarded.
_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
    }
)

#: Container-supplied auth headers the CCR relay replaces with host-side ones.
_AUTH_HEADERS = frozenset({"x-api-key", "authorization"})

#: Header names the relay re-emits with their conventional casing.
_HEADER_CASING = {
    "content-type": "Content-Type",
    "content-length": "Content-Length",
    "accept": "Accept",
    "user-agent": "User-Agent",
    "accept-encoding": "Accept-Encoding",
    "cache-control": "Cache-Control",
    "x-api-key": "x-api-key",
    "authorization": "Authorization",
}

_READ_CHUNK_BYTES = 65536

#: How much of Phase 1's wrap-up and workspace listing the handoff brief keeps.
_ESCALATION_OUTPUT_TAIL_CHARS = 4000
_ESCALATION_SNAPSHOT_CHARS = 2000


def _env_flag(value: Any, *, default: bool = False) -> bool:
    """Coerce a CLI/env/``--ak`` value to a bool (``"0"``/``"false"`` are false)."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if not text:
        return default
    if text in ("1", "true", "yes", "on", "y", "t"):
        return True
    if text in ("0", "false", "no", "off", "n", "f", "none", "null"):
        return False
    return default


def _coerce_int(value: Any, default: int) -> int:
    """Coerce an int-or-numeric-string (Harbor ``--ak`` passes strings)."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if _INT_RE.match(text):
            return int(text)
    return default


def _coerce_optional_int(value: Any) -> int | None:
    if value is None:
        return None
    coerced = _coerce_int(value, -1)
    return coerced if coerced >= 0 else None


def _coerce_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _first_env(names: Sequence[str]) -> str | None:
    for name in names:
        text = (os.environ.get(name) or "").strip()
        if text:
            return text
    return None


def _default_escalation_enabled(model: str, escalate_model: str) -> bool:
    """Escalate by default only for local-first models with a cloud target."""
    if not escalate_model:
        return False
    lowered = (model or "").strip().lower()
    local_first = (
        lowered in ("local-basalt", "hybrid", "local-first")
        or lowered.startswith("basalt/")
    )
    return bool(local_first)


def _normalize_allowed_tools(
    value: str | Sequence[str] | None,
) -> tuple[str, ...]:
    """Normalise ``container_extra_allowed_tools`` to a tuple of tool names."""
    if value is None:
        return ()
    if isinstance(value, str):
        parts = [piece.strip() for piece in value.split(",")]
    else:
        parts = [str(piece).strip() for piece in value]
    return tuple(piece for piece in parts if piece)


def _local_model_names() -> tuple[str, ...]:
    """Model names that route to the local Basalt server."""
    return ("local-basalt", "local-vllm")


def _is_local_model(model: str) -> bool:
    """True for models served locally (Basalt / vLLM), which cost nothing."""
    lowered = (model or "").strip().lower()
    return lowered in _local_model_names() or lowered.startswith(("basalt/", "vllm/"))


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

def check_preflight(
    *,
    harbor_bin: str = "harbor",
    docker_bin: str = "docker",
    timeout_s: int = 10,
) -> dict[str, Any]:
    """Verify the ``harbor`` CLI and a running Docker daemon are reachable.

    Never raises: every failure becomes ``{"ok": False, "missing": ...,
    "message": ...}`` with an actionable fix instead of a stack trace.
    """
    harbor_path = shutil.which(harbor_bin)
    if harbor_path is None:
        return {
            "ok": False,
            "missing": "harbor",
            "message": (
                f"'{harbor_bin}' was not found on PATH. "
                "Install it with: uv tool install harbor"
            ),
        }

    docker_path = shutil.which(docker_bin)
    if docker_path is None:
        return {
            "ok": False,
            "missing": "docker",
            "harbor_path": harbor_path,
            "message": (
                f"'{docker_bin}' was not found on PATH. "
                "Install Docker Desktop and make sure the docker command is available."
            ),
        }

    try:
        proc = subprocess.run([docker_bin, "info"], capture_output=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "missing": "docker",
            "harbor_path": harbor_path,
            "message": (
                f"'{docker_bin} info' timed out after {timeout_s}s. "
                "Start Docker Desktop and retry."
            ),
        }
    except OSError as exc:
        return {
            "ok": False,
            "missing": "docker",
            "harbor_path": harbor_path,
            "message": (
                f"'{docker_bin} info' could not run "
                f"({exc.strerror or exc}). Install or start Docker Desktop."
            ),
        }

    if proc.returncode != 0:
        return {
            "ok": False,
            "missing": "docker",
            "harbor_path": harbor_path,
            "message": (
                f"'{docker_bin} info' exited with code {proc.returncode}. "
                "Docker is installed but the daemon is not running - "
                "start Docker Desktop and retry."
            ),
        }

    return {
        "ok": True,
        "harbor_path": harbor_path,
        "docker_path": docker_path,
        "message": "Preflight passed",
    }


# ---------------------------------------------------------------------------
# Command construction (Harbor 0.30.0)
# ---------------------------------------------------------------------------

def build_harbor_command(
    *,
    model: str = DEFAULT_MODEL,
    dataset: str = DEFAULT_DATASET,
    task_ids: Sequence[str] | None = None,
    limit: int | None = None,
    full: bool = False,
    output_dir: pathlib.Path | str | None = None,
    agent_path: str = AGENT_IMPORT_PATH,
    harbor_bin: str = "harbor",
    extra_agent_env: Mapping[str, str] | None = None,
    extra_args: Sequence[str] | None = None,
) -> list[str]:
    """Build the ``harbor run`` argv for one benchmark invocation.

    Harbor 0.30.0 renamed two flags: ``--agent`` replaces
    ``--agent-import-path`` (it accepts built-in agent names such as
    ``claude-code`` or a ``module:Class`` import path) and
    ``--include-task-name`` replaces ``--task-id``. Pinned-subset mode (the
    default) passes each task explicitly; ``full=True`` runs the whole
    dataset, optionally capped with ``--n-tasks``.

    ``extra_agent_env`` adds ``--agent-env KEY=VALUE`` pairs (sorted by key)
    and ``extra_args`` is appended after the standard flags; both default to
    ``None`` so existing callers see the exact Harbor 0.30.0 argv.
    """
    cmd = [
        harbor_bin,
        "run",
        "-d",
        dataset,
        "--agent",
        agent_path,
        "--model",
        model,
    ]
    if not full and task_ids:
        selected = list(task_ids[:limit]) if limit is not None else list(task_ids)
        for task_id in selected:
            cmd.extend(["--include-task-name", task_id])
    elif full and limit is not None:
        cmd.extend(["--n-tasks", str(limit)])
    if output_dir is not None:
        cmd.extend(["--jobs-dir", str(output_dir)])
    if extra_agent_env:
        for key in sorted(extra_agent_env):
            cmd.extend(["--agent-env", f"{key}={extra_agent_env[key]}"])
    if extra_args:
        cmd.extend(str(arg) for arg in extra_args)
    return cmd


# ---------------------------------------------------------------------------
# Managed host relay (Basalt + CCR, stdlib-only, ephemeral)
# ---------------------------------------------------------------------------

def _ccr_token_search_paths() -> list[pathlib.Path]:
    """Where CCR drops the host-side auth token, in discovery order."""
    paths: list[pathlib.Path] = []
    appdata = (os.environ.get("APPDATA") or "").strip()
    if appdata:
        paths.append(
            pathlib.Path(appdata)
            / "claude-code-router"
            / "bin"
            / "ccr-claude-code-wif-token-claude-code.txt"
        )
    home = pathlib.Path.home()
    paths.append(
        home / ".claude-code-router" / "bin" / "ccr-claude-code-wif-token-claude-code.txt"
    )
    paths.append(
        home
        / ".config"
        / "claude-code-router"
        / "bin"
        / "ccr-claude-code-wif-token-claude-code.txt"
    )
    return paths


def resolve_ccr_auth_token(
    *,
    token_override: str | None = None,
    token_path: pathlib.Path | str | None = None,
) -> str | None:
    """Find CCR's host-side auth token, without ever logging its value.

    Order: the explicit override, ``HOWL_CCR_AUTH_TOKEN``, ``token_path``, then
    the standard CCR locations. Returns ``None`` when nothing is available -
    the relay then forwards unauthenticated, exactly as the container would.
    """
    override = (token_override or "").strip()
    if override:
        return override
    from_env = (os.environ.get("HOWL_CCR_AUTH_TOKEN") or "").strip()
    if from_env:
        return from_env
    candidates: list[pathlib.Path] = []
    if token_path is not None:
        candidates.append(pathlib.Path(token_path))
    candidates.extend(_ccr_token_search_paths())
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            text = candidate.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if text:
            return text
    return None


def _copy_headers(
    headers: Mapping[str, str], *, drop_auth: bool = False
) -> dict[str, str]:
    """Copy request headers for the upstream, dropping hop-by-hop ones."""
    out: dict[str, str] = {}
    for raw_key, value in headers.items():
        key = str(raw_key)
        lowered = key.lower()
        if lowered in _HOP_BY_HOP_HEADERS:
            continue
        if drop_auth and lowered in _AUTH_HEADERS:
            continue
        out[_HEADER_CASING.get(lowered, key)] = str(value)
    return out


def _read_request_body(handler: BaseHTTPRequestHandler) -> bytes | None:
    """Read the request body, honouring both Content-Length and chunked.

    Returns ``None`` when there is no body, so the caller can omit it rather
    than send a spurious empty one.
    """
    raw_length = handler.headers.get("Content-Length")
    if raw_length is not None:
        try:
            length = int(str(raw_length).strip())
        except (TypeError, ValueError):
            return b""
        if length <= 0:
            return None
        return handler.rfile.read(length)

    encoding = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in encoding:
        chunks: list[bytes] = []
        while True:
            size_line = handler.rfile.readline(65536).strip()
            if not size_line:
                break
            try:
                size = int(size_line.split(b";", 1)[0], 16)
            except ValueError:
                break
            if size == 0:
                # Consume the trailer section up to the blank line.
                while True:
                    trailer = handler.rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            chunks.append(handler.rfile.read(size))
            handler.rfile.read(2)  # trailing CRLF
        return b"".join(chunks) if chunks else None
    return None


def _stream_upstream_response(
    handler: BaseHTTPRequestHandler, response: http.client.HTTPResponse
) -> None:
    """Relay the upstream response, flushing every chunk (SSE-safe).

    A response with a real ``Content-Length`` is copied verbatim. Anything
    else (SSE, chunked, connection-close framing) is streamed with
    ``Connection: close`` and no framing headers of our own, so tokens reach
    the container as soon as the upstream emits them.
    """
    content_type = (response.getheader("Content-Type") or "").lower()
    raw_length = response.getheader("Content-Length")
    length: int | None = None
    if raw_length is not None:
        try:
            length = int(str(raw_length).strip())
        except (TypeError, ValueError):
            length = None

    streaming = "text/event-stream" in content_type or length is None

    handler.send_response(response.status)
    for key, value in response.getheaders():
        if key.lower() in _HOP_BY_HOP_HEADERS:
            continue
        if streaming and key.lower() in ("content-length", "transfer-encoding"):
            continue
        handler.send_header(key, value)
    if streaming:
        handler.send_header("Connection", "close")
        handler.close_connection = True
    handler.end_headers()

    if streaming:
        if "text/event-stream" in content_type:
            while True:
                line = response.readline()
                if not line:
                    break
                handler.wfile.write(line)
                handler.wfile.flush()
        else:
            while True:
                chunk = response.read(8192)
                if not chunk:
                    break
                handler.wfile.write(chunk)
                handler.wfile.flush()
        return

    remaining = length or 0
    while remaining > 0:
        chunk = response.read(min(_READ_CHUNK_BYTES, remaining))
        if not chunk:
            break
        handler.wfile.write(chunk)
        handler.wfile.flush()
        remaining -= len(chunk)


_ALLOWED_RELAY_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
)


def _is_allowed_relay_peer(client_ip: str | None) -> bool:
    """Allow only loopback and RFC1918/Docker-bridge private peer addresses."""
    if not client_ip:
        return False
    try:
        addr = ipaddress.ip_address(str(client_ip).split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _ALLOWED_RELAY_NETWORKS if addr.version == net.version)


class _RelayRequestHandler(BaseHTTPRequestHandler):
    """One forwarded request; the upstream lives on the server instance."""

    protocol_version = "HTTP/1.1"
    server_version = "WolfePackManagedHostRelay/1.0"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Silence the default stderr access log; the relay counts instead."""

    # -- plumbing -----------------------------------------------------------

    def _upstream(self) -> tuple[str, int]:
        return self.server.upstream  # type: ignore[attr-defined]

    def _forward(self) -> None:
        client_ip = self.client_address[0] if self.client_address else None
        if not _is_allowed_relay_peer(client_ip):
            payload = json.dumps(
                {"error": "wolfepack host relay rejected non-local peer"}
            ).encode("utf-8")
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            self.close_connection = True
            return

        server = self.server
        host, port = self._upstream()
        server.requests += 1  # type: ignore[attr-defined]

        body = _read_request_body(self)
        headers = _copy_headers(
            self.headers, drop_auth=bool(server.inject_auth)  # type: ignore[attr-defined]
        )
        headers["Host"] = f"{host}:{port}"
        if server.inject_auth and server.auth_token:  # type: ignore[attr-defined]
            token = str(server.auth_token)  # type: ignore[attr-defined]
            headers["x-api-key"] = token
            headers["Authorization"] = f"Bearer {token}"

        connection = http.client.HTTPConnection(
            host, port, timeout=float(server.upstream_timeout_s)  # type: ignore[attr-defined]
        )
        try:
            connection.request(self.command, self.path, body=body, headers=headers)
            response = connection.getresponse()
            _stream_upstream_response(self, response)
            response.close()
        except (BrokenPipeError, ConnectionResetError):
            # The container hung up mid-stream; nothing to report.
            self.close_connection = True
        except (http.client.HTTPException, OSError):
            self._send_gateway_error()
        finally:
            with contextlib.suppress(Exception):
                connection.close()

    def _send_gateway_error(self) -> None:
        payload = json.dumps(
            {"error": "wolfepack host relay could not reach the upstream"}
        ).encode("utf-8")
        try:
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def do_GET(self) -> None:  # noqa: N802 - http.server's naming
        self._forward()

    def do_POST(self) -> None:  # noqa: N802
        self._forward()

    def do_PUT(self) -> None:  # noqa: N802
        self._forward()

    def do_DELETE(self) -> None:  # noqa: N802
        self._forward()

    def do_PATCH(self) -> None:  # noqa: N802
        self._forward()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._forward()

    def do_HEAD(self) -> None:  # noqa: N802
        self._forward()


class _RelayServer(ThreadingHTTPServer):
    """A ``ThreadingHTTPServer`` carrying its upstream and counters."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        *,
        upstream: tuple[str, int],
        inject_auth: bool,
        auth_token: str | None,
        upstream_timeout_s: float,
    ) -> None:
        self.upstream = upstream
        self.inject_auth = inject_auth
        self.auth_token = auth_token
        self.upstream_timeout_s = upstream_timeout_s
        self.requests = 0
        super().__init__(address, _RelayRequestHandler)


class ManagedHostRelay:
    """Ephemeral host-side HTTP relay for Basalt (8085) and CCR (3456).

    Containers reach the host by name (``host.docker.internal``), but Basalt
    and CCR both answer on loopback and validate the ``Host`` header, so a
    container cannot talk to them directly. This relay binds two ephemeral
    ports on ``0.0.0.0`` (required so both Docker Desktop VMs and Linux
    ``docker0`` bridge networks can reach it), restricts peers to loopback and
    private Docker/RFC1918 subnets (rejecting external peers with ``403``),
    rewrites ``Host`` on the way through, and injects CCR's auth token on the
    host side - so no secret ever enters the container image or its
    environment. Both servers are torn down by :meth:`stop`, which
    :meth:`__exit__` always calls (Standing Rule #7).
    """

    def __init__(
        self,
        *,
        bind_host: str = "0.0.0.0",
        docker_host: str = DEFAULT_DOCKER_HOST,
        basalt_upstream: tuple[str, int] = DEFAULT_BASALT_UPSTREAM,
        ccr_upstream: tuple[str, int] = DEFAULT_CCR_UPSTREAM,
        ccr_auth_token: str | None = None,
        ccr_token_path: pathlib.Path | str | None = None,
        upstream_timeout_s: float = 600,
    ) -> None:
        self.bind_host = bind_host
        self.docker_host = docker_host
        self.basalt_upstream = (str(basalt_upstream[0]), int(basalt_upstream[1]))
        self.ccr_upstream = (str(ccr_upstream[0]), int(ccr_upstream[1]))
        self.upstream_timeout_s = float(upstream_timeout_s)
        self._token_override = ccr_auth_token
        self._token_path = ccr_token_path
        self.ccr_auth_token: str | None = None
        self._basalt_server: _RelayServer | None = None
        self._ccr_server: _RelayServer | None = None
        self._basalt_thread: threading.Thread | None = None
        self._ccr_thread: threading.Thread | None = None
        self._started = False

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> ManagedHostRelay:
        """Bind both ephemeral ports and start serving. Idempotent."""
        if self._started:
            return self
        self.ccr_auth_token = resolve_ccr_auth_token(
            token_override=self._token_override, token_path=self._token_path
        )
        self._basalt_server = _RelayServer(
            (self.bind_host, 0),
            upstream=self.basalt_upstream,
            inject_auth=False,
            auth_token=None,
            upstream_timeout_s=self.upstream_timeout_s,
        )
        self._ccr_server = _RelayServer(
            (self.bind_host, 0),
            upstream=self.ccr_upstream,
            inject_auth=True,
            auth_token=self.ccr_auth_token,
            upstream_timeout_s=self.upstream_timeout_s,
        )
        self._basalt_thread = threading.Thread(
            target=self._basalt_server.serve_forever,
            name="wolfepack-relay-basalt",
            daemon=True,
        )
        self._ccr_thread = threading.Thread(
            target=self._ccr_server.serve_forever,
            name="wolfepack-relay-ccr",
            daemon=True,
        )
        self._basalt_thread.start()
        self._ccr_thread.start()
        self._started = True
        return self

    def stop(self) -> None:
        """Shut both servers down and join their threads. Idempotent."""
        for server, thread in (
            (self._basalt_server, self._basalt_thread),
            (self._ccr_server, self._ccr_thread),
        ):
            if server is not None:
                with contextlib.suppress(Exception):
                    server.shutdown()
                with contextlib.suppress(Exception):
                    server.server_close()
            if thread is not None and thread.is_alive():
                with contextlib.suppress(Exception):
                    thread.join(timeout=5)
        self._basalt_server = None
        self._ccr_server = None
        self._basalt_thread = None
        self._ccr_thread = None
        self._started = False

    def __enter__(self) -> ManagedHostRelay:
        return self.start()

    def __exit__(self, *exc_info: Any) -> None:
        self.stop()

    # -- introspection ------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._started

    @property
    def basalt_port(self) -> int | None:
        if self._basalt_server is None:
            return None
        return int(self._basalt_server.server_address[1])

    @property
    def ccr_port(self) -> int | None:
        if self._ccr_server is None:
            return None
        return int(self._ccr_server.server_address[1])

    @property
    def basalt_requests(self) -> int:
        return int(self._basalt_server.requests) if self._basalt_server else 0

    @property
    def ccr_requests(self) -> int:
        return int(self._ccr_server.requests) if self._ccr_server else 0

    def _url(self, host: str, port: int | None) -> str | None:
        if port is None:
            return None
        return f"http://{host}:{port}"

    @property
    def basalt_docker_url(self) -> str | None:
        """The Basalt URL a container uses to reach this relay."""
        return self._url(self.docker_host, self.basalt_port)

    @property
    def ccr_docker_url(self) -> str | None:
        """The CCR URL a container uses to reach this relay."""
        return self._url(self.docker_host, self.ccr_port)

    @property
    def basalt_local_url(self) -> str | None:
        """The Basalt URL the host itself uses to reach this relay."""
        return self._url("127.0.0.1", self.basalt_port)

    @property
    def ccr_local_url(self) -> str | None:
        """The CCR URL the host itself uses to reach this relay."""
        return self._url("127.0.0.1", self.ccr_port)


# ---------------------------------------------------------------------------
# Pinned-subset YAML (stdlib-only, indent-aware)
# ---------------------------------------------------------------------------

def _strip_inline_comment(text: str) -> str:
    """Cut a trailing ``# comment`` that follows whitespace, outside quotes."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(text):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or text[idx - 1] in " \t":
                return text[:idx]
    return text


def _parse_scalar(text: str) -> Any:
    """Parse one YAML scalar (int/float/bool/null/quoted/plain string)."""
    value = _strip_inline_comment(text).strip()
    if not value:
        return None
    if value in ("~", "null", "Null", "NULL"):
        return None
    if value in ("true", "True", "TRUE"):
        return True
    if value in ("false", "False", "FALSE"):
        return False
    if _INT_RE.match(value):
        return int(value)
    if _FLOAT_RE.match(value):
        return float(value)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _yaml_scan_lines(text: str) -> list[tuple[int, str]]:
    """Flatten YAML text into ``(indent, body)`` lines for the mini-parser.

    Comment and blank lines are dropped; ``- item`` list lines are split into
    a ``-`` marker at the item's indent plus the body at its own column, so
    ``_parse_mapping``/``_parse_list`` can treat both uniformly.
    """
    result: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if stripped.startswith("-"):
            rest = stripped[1:]
            spaces = len(rest) - len(rest.lstrip(" "))
            body = rest.strip()
            if body:
                result.append((indent, "-"))
                result.append((indent + 1 + spaces, body))
                continue
            stripped = "-"
        result.append((indent, stripped))
    return result


def _parse_node(
    lines: list[tuple[int, str]], i: int, indent: int
) -> tuple[Any, int]:
    """Parse the node starting at ``lines[i]``; returns ``(value, next_i)``."""
    body = lines[i][1]
    if body == "-":
        return _parse_list(lines, i, indent)
    if ":" not in body:
        return _parse_scalar(body), i + 1
    return _parse_mapping(lines, i, indent)


def _parse_mapping(
    lines: list[tuple[int, str]], i: int, indent: int
) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    while i < len(lines):
        line_indent, body = lines[i]
        if line_indent < indent:
            break
        if line_indent > indent:
            i += 1  # Unexpected deeper line inside a mapping: skip defensively.
            continue
        if body == "-" or body.startswith("- "):
            break  # A list item at this indent ends the mapping.
        key, sep, rest = body.partition(":")
        if not sep:
            i += 1  # Not a "key: value" line: skip defensively.
            continue
        key = key.strip()
        rest = rest.strip()
        i += 1
        if rest:
            result[key] = _parse_scalar(rest)
        elif i < len(lines) and lines[i][0] > indent:
            value, i = _parse_node(lines, i, lines[i][0])
            result[key] = value
        else:
            result[key] = None
    return result, i


def _parse_list(
    lines: list[tuple[int, str]], i: int, indent: int
) -> tuple[list[Any], int]:
    items: list[Any] = []
    while i < len(lines) and lines[i][0] == indent and lines[i][1] == "-":
        i += 1
        if i < len(lines) and lines[i][0] > indent:
            value, i = _parse_node(lines, i, lines[i][0])
            items.append(value)
        else:
            items.append(None)
    return items, i


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """Minimal indent-aware YAML parser for the pinned-subset dialect.

    Supports what ``pinned-subset.yaml`` uses - top-level scalar keys, a
    ``tasks:`` list of flat mappings, and a ``subsets:`` mapping of named
    subsets with the same shape - and deliberately nothing else. The module
    must stay stdlib-only, so PyYAML is never required; malformed input
    degrades to partial results instead of raising.
    """
    lines = _yaml_scan_lines(text)
    if not lines:
        return {}
    value, _ = _parse_node(lines, 0, lines[0][0])
    return value if isinstance(value, dict) else {}


def _resolve_subset_name(subset: str | None) -> str:
    """Normalize a ``subset`` argument to its canonical section name."""
    if subset is None:
        return DEFAULT_SUBSET_NAME
    name = str(subset).strip()
    if not name or name == "default":
        return DEFAULT_SUBSET_NAME
    return name


def load_subset_metadata(
    subset_path: pathlib.Path | str | None = None,
    *,
    subset: str | None = None,
) -> dict[str, Any]:
    """Resolve one named subset (or the default section) of the pinned YAML.

    Returns ``{"subset", "dataset", "default_limit", "task_ids", "tasks"}``
    where ``tasks`` keeps every parsed field (``id``, ``category``,
    ``description``, ``difficulty``, ...). ``subset=None`` (or
    ``"frontier-harness"`` / ``"default"``) selects the top-level ``tasks:``
    section; any other name selects ``subsets.<name>``. An unknown name
    degrades to the default section, and a missing or unreadable file yields
    the empty shape - this never raises.
    """
    path = pathlib.Path(subset_path) if subset_path else PINNED_SUBSET_PATH
    name = _resolve_subset_name(subset)
    metadata: dict[str, Any] = {
        "subset": name,
        "dataset": None,
        "default_limit": None,
        "task_ids": [],
        "tasks": [],
    }
    if not path.is_file():
        return metadata
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return metadata
    try:
        data = _parse_simple_yaml(text)
    except Exception:  # noqa: BLE001 - a malformed file degrades, never raises
        return metadata
    if not isinstance(data, dict):
        return metadata

    section: Any = data
    if name != DEFAULT_SUBSET_NAME:
        subsets = data.get("subsets")
        named = subsets.get(name) if isinstance(subsets, dict) else None
        if isinstance(named, dict):
            section = named
        # Unknown subset names degrade to the default top-level section.

    dataset = section.get("dataset")
    if isinstance(dataset, str) and dataset.strip():
        metadata["dataset"] = dataset.strip()
    limit = section.get("default_limit")
    if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 0:
        metadata["default_limit"] = limit
    tasks = section.get("tasks")
    if isinstance(tasks, list):
        entries = [task for task in tasks if isinstance(task, dict)]
        metadata["tasks"] = entries
        metadata["task_ids"] = [
            task_id
            for task_id in (
                entry.get("id").strip() if isinstance(entry.get("id"), str) else ""
                for entry in entries
            )
            if task_id
        ]
    return metadata


def load_pinned_subset(
    subset_path: pathlib.Path | str | None = None,
    *,
    subset: str | None = None,
) -> tuple[list[str], int | None]:
    """Read the pinned-subset YAML without requiring PyYAML.

    Section-aware: ``subset=None`` (or ``"frontier-harness"`` / ``"default"``)
    returns the top-level ``tasks:`` ids and ``default_limit`` only - named
    ``subsets:`` (e.g. ``tb21``) never leak into the default list. Returns
    ``([], None)`` when the file is missing or unreadable so callers degrade
    to a dataset-level run.
    """
    metadata = load_subset_metadata(subset_path, subset=subset)
    return metadata["task_ids"], metadata["default_limit"]


# ---------------------------------------------------------------------------
# Linux howl binary (container bootstrap)
# ---------------------------------------------------------------------------

def _howl_source_fingerprint(howl_dir: pathlib.Path) -> str:
    """SHA-256 over go.mod, go.sum and every ``*.go`` file under ``howl_dir``.

    Each entry contributes ``<relative POSIX path>:<size>:<mtime_ns>``; the
    digest is stable for an unchanged source tree, so the cache key changes
    exactly when the binary must be rebuilt.
    """
    candidates = {howl_dir / "go.mod", howl_dir / "go.sum"}
    candidates.update(path for path in howl_dir.rglob("*.go") if path.is_file())
    parts: list[str] = []
    for path in sorted(candidates, key=lambda item: item.as_posix()):
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        relative = path.relative_to(howl_dir).as_posix()
        parts.append(f"{relative}:{stat.st_size}:{stat.st_mtime_ns}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _remove_quietly(path: pathlib.Path) -> None:
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass


def build_linux_howl_binary(
    *,
    repo_root: pathlib.Path | str | None = None,
    cache_dir: pathlib.Path | str | None = None,
    go_bin: str = "go",
    force_rebuild: bool = False,
    timeout_s: int = 180,
) -> dict[str, Any]:
    """Cross-compile the Linux ``howl`` binary Harbor containers execute.

    Builds ``./cmd/howl`` from ``packages/howl`` with ``GOOS=linux``,
    ``GOARCH=amd64`` and ``CGO_ENABLED=0``, caching the result at
    ``<cache_dir>/howl-linux-amd64-<fingerprint[:12]>`` so repeated benchmark
    runs skip the build. Never raises: every failure becomes
    ``{"ok": False, "missing": ..., "error": ...}`` with an actionable fix.
    """
    root = (
        pathlib.Path(repo_root)
        if repo_root
        else pathlib.Path(__file__).resolve().parents[2]
    )
    howl_dir = root / "packages" / "howl"
    if not (howl_dir / "go.mod").is_file() or not (howl_dir / "cmd" / "howl").is_dir():
        return {
            "ok": False,
            "missing": "source",
            "binary_path": None,
            "cached": False,
            "error": (
                f"WolfePack howl source not found under {howl_dir} "
                "(expected packages/howl/go.mod and packages/howl/cmd/howl)."
            ),
        }

    fingerprint = _howl_source_fingerprint(howl_dir)
    cache_root = (
        pathlib.Path(cache_dir)
        if cache_dir
        else pathlib.Path(tempfile.gettempdir()) / "wolfepack-harbor-howl-cache"
    )
    cached_path = cache_root / f"howl-linux-amd64-{fingerprint[:12]}"
    if (
        not force_rebuild
        and cached_path.is_file()
        and cached_path.stat().st_size > 0
    ):
        return {
            "ok": True,
            "binary_path": str(cached_path),
            "cached": True,
            "fingerprint": fingerprint,
            "error": None,
        }

    go_path = shutil.which(go_bin)
    if go_path is None:
        return {
            "ok": False,
            "missing": "go",
            "binary_path": None,
            "cached": False,
            "error": (
                f"Go toolchain ('{go_bin}') not found on PATH; install Go "
                "(https://go.dev/dl/) or pre-build the Linux howl binary and "
                "pass linux_howl_binary=<path> to HowlHarborAgent."
            ),
        }

    try:
        cache_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {
            "ok": False,
            "missing": "build_failed",
            "binary_path": None,
            "cached": False,
            "error": f"cannot create the howl cache dir {cache_root} ({exc}).",
        }

    tmp_out = cache_root / f"{cached_path.name}.tmp{os.getpid()}"
    build_env = dict(os.environ)
    build_env["GOOS"] = "linux"
    build_env["GOARCH"] = "amd64"
    build_env["CGO_ENABLED"] = "0"
    cmd = [
        go_path,
        "build",
        "-trimpath",
        "-ldflags=-s -w",
        "-o",
        str(tmp_out),
        "./cmd/howl",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(howl_dir),
            env=build_env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        _remove_quietly(tmp_out)
        return {
            "ok": False,
            "missing": "build_failed",
            "binary_path": None,
            "cached": False,
            "error": (
                f"go build of packages/howl/cmd/howl timed out after {timeout_s}s."
            ),
        }
    except OSError as exc:
        _remove_quietly(tmp_out)
        return {
            "ok": False,
            "missing": "build_failed",
            "binary_path": None,
            "cached": False,
            "error": (
                f"go build of packages/howl/cmd/howl could not run ({exc})."
            ),
        }

    if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size == 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        if len(detail) > 400:
            detail = detail[-400:]
        _remove_quietly(tmp_out)
        return {
            "ok": False,
            "missing": "build_failed",
            "binary_path": None,
            "cached": False,
            "error": (
                f"go build of packages/howl/cmd/howl exited with code "
                f"{proc.returncode}." + (f" {detail}" if detail else "")
            ),
        }

    os.replace(tmp_out, cached_path)
    return {
        "ok": True,
        "binary_path": str(cached_path),
        "cached": False,
        "fingerprint": fingerprint,
        "error": None,
    }


def collect_wolfepack_bundle(
    *,
    repo_root: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Locate the WolfePack assets a Linux container needs: skills + rules.

    Skills are the sorted ``skills/*/SKILL.md`` subdirectories; the standing
    rules are ``templates/antigravity-plugin-AGENTS.md`` (falling back to the
    repo ``CLAUDE.md``). Missing pieces are reported as ``None`` - this never
    raises.
    """
    root = (
        pathlib.Path(repo_root)
        if repo_root
        else pathlib.Path(__file__).resolve().parents[2]
    )
    skills_dir = root / "skills"
    skill_names: list[str] = []
    if skills_dir.is_dir():
        for child in sorted(skills_dir.iterdir(), key=lambda item: item.name):
            if child.is_dir() and (child / "SKILL.md").is_file():
                skill_names.append(child.name)
    rules_path = root / "templates" / "antigravity-plugin-AGENTS.md"
    if not rules_path.is_file():
        fallback = root / "CLAUDE.md"
        rules_path = fallback if fallback.is_file() else rules_path
    return {
        "repo_root": str(root),
        "skills_dir": str(skills_dir) if skills_dir.is_dir() else None,
        "skill_names": skill_names,
        "standing_rules_path": str(rules_path) if rules_path.is_file() else None,
    }


def _stage_operations(
    *,
    binary_src: str | None,
    bundle: Mapping[str, Any],
    remote_bin_path: str,
    remote_wolfepack_dir: str,
    upload_dir_available: bool,
) -> list[tuple[str, ...]]:
    """Ordered staging plan shared by the sync and async runners.

    Each operation is ``("exec", command)``, ``("upload_file", src, dst)`` or
    ``("upload_dir", src, dst)``, so both environments stage exactly the same
    content: the howl binary, the WolfePack skills, the standing rules and
    the repo-root marker stubs howl's discovery expects.
    """
    q = shlex.quote
    wolfepack = remote_wolfepack_dir.rstrip("/") or "/"
    remote_skills = f"{wolfepack}/skills"
    remote_rules = f"{wolfepack}/rules"
    remote_wolfeden = f"{wolfepack}/packages/wolfeden"

    dirs = [remote_skills, remote_rules, remote_wolfeden]
    if "/" in remote_bin_path:
        dirs.append(remote_bin_path.rsplit("/", 1)[0])
    ops: list[tuple[str, ...]] = [
        ("exec", "mkdir -p " + " ".join(q(directory) for directory in dirs))
    ]

    if binary_src is not None:
        ops.append(("upload_file", str(binary_src), remote_bin_path))
        ops.append(("exec", f"chmod +x {q(remote_bin_path)}"))

    skills_dir = bundle.get("skills_dir")
    if skills_dir:
        if upload_dir_available:
            ops.append(("upload_dir", str(skills_dir), remote_skills))
        else:
            for skill_name in bundle.get("skill_names", []):
                local_skill = pathlib.Path(str(skills_dir)) / skill_name / "SKILL.md"
                remote_skill = f"{remote_skills}/{skill_name}/SKILL.md"
                ops.append(("upload_file", str(local_skill), remote_skill))

    rules_path = bundle.get("standing_rules_path")
    if rules_path:
        remote_rules_file = f"{remote_rules}/{_STANDING_RULES_REMOTE_NAME}"
        ops.append(("upload_file", str(rules_path), remote_rules_file))

    claude_md_remote = f"{wolfepack}/CLAUDE.md"
    server_py_remote = f"{remote_wolfeden}/server.py"
    ops.append((
        "exec",
        f"printf '%s\\n' {q(_CONTAINER_CLAUDE_MD_STUB)} > {q(claude_md_remote)}",
    ))
    ops.append((
        "exec",
        f"printf '%s\\n' {q(_CONTAINER_SERVER_PY_STUB)} > {q(server_py_remote)}",
    ))
    return ops


def _run_stage_operations(environment: Any, ops: Sequence[tuple[str, ...]]) -> None:
    for op in ops:
        kind = op[0]
        if kind == "exec":
            environment.exec(op[1])
        elif kind == "upload_file":
            environment.upload_file(op[1], op[2])
        elif kind == "upload_dir":
            environment.upload_dir(op[1], op[2])


async def _run_stage_operations_async(
    environment: Any, ops: Sequence[tuple[str, ...]]
) -> None:
    for op in ops:
        kind = op[0]
        if kind == "exec":
            await environment.exec(op[1])
        elif kind == "upload_file":
            await environment.upload_file(op[1], op[2])
        elif kind == "upload_dir":
            await environment.upload_dir(op[1], op[2])


def _exec_result_parts(result: Any) -> tuple[int | None, str, str]:
    """Best-effort ``(exit_code, stdout, stderr)`` from a Harbor exec result.

    Harbor 0.30.0's ``ExecResult`` names the field ``return_code``; older
    shapes use ``exit_code`` and ``subprocess``-like objects use
    ``returncode``, so all three are probed. Anything unrecognised degrades to
    ``(None, text, "")`` instead of raising.
    """
    if result is None:
        return None, "", ""
    if isinstance(result, (str, bytes)):
        return None, _as_text(result), ""
    if isinstance(result, int) and not isinstance(result, bool):
        return result, "", ""
    exit_code: Any = None
    for attr in ("exit_code", "return_code", "returncode"):
        value = getattr(result, attr, None)
        if value is not None:
            exit_code = value
            break
    stdout = _as_text(getattr(result, "stdout", ""))
    stderr = _as_text(getattr(result, "stderr", ""))
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        return exit_code, stdout, stderr
    return None, stdout or _as_text(result), stderr


def _exec_result_has_output(result: Any) -> bool:
    exit_code, stdout, _ = _exec_result_parts(result)
    if exit_code not in (None, 0):
        return False
    return bool((stdout or "").strip())


def _container_has_howl(environment: Any) -> bool:
    """Best effort: is ``howl`` already on the container's PATH?"""
    try:
        result = environment.exec("command -v howl")
    except Exception:  # noqa: BLE001 - a failed probe just means "not found"
        return False
    return _exec_result_has_output(result)


async def _container_has_howl_async(environment: Any) -> bool:
    try:
        result = await environment.exec("command -v howl")
    except Exception:  # noqa: BLE001
        return False
    return _exec_result_has_output(result)


def _stage_result_staged(
    remote_bin_path: str,
    remote_wolfepack_dir: str,
    bundle: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "ok": True,
        "mode": "staged",
        "staged": True,
        "fallback": None,
        "warning": None,
        "error": None,
        "binary_path": remote_bin_path,
        "remote_howl_path": remote_bin_path,
        "remote_wolfepack_dir": remote_wolfepack_dir,
        "skills_dir": bundle.get("skills_dir"),
        "skill_names": list(bundle.get("skill_names", [])),
        "standing_rules_path": bundle.get("standing_rules_path"),
    }


def _stage_result_preinstalled(build_error: str | None) -> dict[str, Any]:
    return {
        "ok": True,
        "mode": "container-preinstalled",
        "staged": False,
        "fallback": "existing_container_howl",
        "warning": build_error,
        "error": None,
        "binary_path": None,
        "remote_howl_path": "howl",
    }


def _stage_result_failed(error: str | None, mode: str = "bootstrap-failed") -> dict[str, Any]:
    return {
        "ok": False,
        "mode": mode,
        "staged": False,
        "fallback": None,
        "error": error,
        "binary_path": None,
        "remote_howl_path": None,
    }


def stage_howl_in_environment(
    environment: Any,
    *,
    repo_root: pathlib.Path | str | None = None,
    cache_dir: pathlib.Path | str | None = None,
    go_bin: str = "go",
    binary_path: pathlib.Path | str | None = None,
    remote_bin_path: str = REMOTE_HOWL_PATH,
    remote_wolfepack_dir: str = REMOTE_WOLFE_DIR,
) -> dict[str, Any]:
    """Stage the Linux howl binary + WolfePack bundle into a container (sync).

    Uploads the cross-compiled binary to ``remote_bin_path`` (or uses
    ``binary_path`` when given), creates the ``/opt/wolfepack`` tree, stages
    the skills and standing rules, and writes the repo marker stubs howl's
    root discovery expects. When the cross-compile fails (e.g. no Go
    toolchain) it falls back to a ``howl`` already installed in the container;
    when neither exists it reports ``bootstrap-failed``. Never raises.
    """
    bundle = collect_wolfepack_bundle(repo_root=repo_root)

    if binary_path is not None:
        local_binary = pathlib.Path(binary_path)
        if not local_binary.is_file():
            return _stage_result_failed(f"linux_howl_binary not found: {local_binary}")
        build_result: dict[str, Any] = {"ok": True, "error": None}
        binary_src = str(local_binary)
    else:
        build_result = build_linux_howl_binary(
            repo_root=repo_root, cache_dir=cache_dir, go_bin=go_bin
        )
        binary_src = build_result.get("binary_path") if build_result.get("ok") else None

    if not build_result.get("ok"):
        if _container_has_howl(environment):
            return _stage_result_preinstalled(build_result.get("error"))
        return _stage_result_failed(build_result.get("error"))

    ops = _stage_operations(
        binary_src=binary_src,
        bundle=bundle,
        remote_bin_path=remote_bin_path,
        remote_wolfepack_dir=remote_wolfepack_dir,
        upload_dir_available=hasattr(environment, "upload_dir"),
    )
    try:
        _run_stage_operations(environment, ops)
    except Exception as exc:  # noqa: BLE001 - reported as a stage failure, never raised
        return _stage_result_failed(
            f"staging howl into the container failed: {exc}", mode="stage-failed"
        )
    return _stage_result_staged(remote_bin_path, remote_wolfepack_dir, bundle)


async def stage_howl_in_environment_async(
    environment: Any,
    *,
    repo_root: pathlib.Path | str | None = None,
    cache_dir: pathlib.Path | str | None = None,
    go_bin: str = "go",
    binary_path: pathlib.Path | str | None = None,
    remote_bin_path: str = REMOTE_HOWL_PATH,
    remote_wolfepack_dir: str = REMOTE_WOLFE_DIR,
) -> dict[str, Any]:
    """Async counterpart of :func:`stage_howl_in_environment` for Harbor
    0.30.0's async ``BaseEnvironment``. Same semantics, ``await``ed."""
    bundle = collect_wolfepack_bundle(repo_root=repo_root)

    if binary_path is not None:
        local_binary = pathlib.Path(binary_path)
        if not local_binary.is_file():
            return _stage_result_failed(f"linux_howl_binary not found: {local_binary}")
        build_result = {"ok": True, "error": None}
        binary_src = str(local_binary)
    else:
        build_result = build_linux_howl_binary(
            repo_root=repo_root, cache_dir=cache_dir, go_bin=go_bin
        )
        binary_src = build_result.get("binary_path") if build_result.get("ok") else None

    if not build_result.get("ok"):
        if await _container_has_howl_async(environment):
            return _stage_result_preinstalled(build_result.get("error"))
        return _stage_result_failed(build_result.get("error"))

    ops = _stage_operations(
        binary_src=binary_src,
        bundle=bundle,
        remote_bin_path=remote_bin_path,
        remote_wolfepack_dir=remote_wolfepack_dir,
        upload_dir_available=hasattr(environment, "upload_dir"),
    )
    try:
        await _run_stage_operations_async(environment, ops)
    except Exception as exc:  # noqa: BLE001 - reported as a stage failure, never raised
        return _stage_result_failed(
            f"staging howl into the container failed: {exc}", mode="stage-failed"
        )
    return _stage_result_staged(remote_bin_path, remote_wolfepack_dir, bundle)


# ---------------------------------------------------------------------------
# Container ``claude`` CLI bootstrap
# ---------------------------------------------------------------------------

def _claude_install_script(claude_version: str = DEFAULT_CLAUDE_VERSION) -> str:
    """POSIX-sh script that guarantees a working ``claude`` in the container.

    ``howl run`` shells out to the ``claude`` CLI, which the benchmark images
    do not ship. The script prefers an existing install, otherwise installs
    the prerequisites its installer needs (best effort across apt/apk/yum)
    and runs Anthropic's bootstrap. It never fails hard: the caller reads the
    exit status and reports an install failure instead of raising.
    """
    q = shlex.quote
    version = (claude_version or DEFAULT_CLAUDE_VERSION).strip() or DEFAULT_CLAUDE_VERSION
    return "\n".join(
        [
            'export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"',
            'if command -v claude >/dev/null 2>&1; then',
            '  echo "claude already installed: $(command -v claude)"',
            "  exit 0",
            "fi",
            'missing=""',
            "for tool in curl bash; do",
            '  command -v "$tool" >/dev/null 2>&1 || missing="$missing $tool"',
            "done",
            'if [ -n "$missing" ]; then',
            '  if command -v apt-get >/dev/null 2>&1; then',
            "    apt-get update -qq >/dev/null 2>&1 || true",
            "    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
            "curl ca-certificates bash procps >/dev/null 2>&1 || true",
            '  elif command -v apk >/dev/null 2>&1; then',
            "    apk add --no-cache curl ca-certificates bash procps "
            "libgcc libstdc++ >/dev/null 2>&1 || true",
            '  elif command -v dnf >/dev/null 2>&1; then',
            "    dnf install -y -q curl ca-certificates bash procps-ng "
            ">/dev/null 2>&1 || true",
            '  elif command -v yum >/dev/null 2>&1; then',
            "    yum install -y -q curl ca-certificates bash procps-ng "
            ">/dev/null 2>&1 || true",
            "  fi",
            "fi",
            f"curl -fsSL https://downloads.claude.ai/claude-code-releases/bootstrap.sh"
            f" | bash -s -- {q(version)}",
            'if [ -x "$HOME/.local/bin/claude" ] && [ -w /usr/local/bin ]'
            ' && [ ! -e /usr/local/bin/claude ]; then',
            '  ln -sf "$HOME/.local/bin/claude" /usr/local/bin/claude || true',
            "fi",
            "claude --version",
        ]
    ) + "\n"


def _claude_probe_command() -> str:
    return (
        'export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"; command -v claude'
    )


def _claude_result(
    *, ok: bool, installed: bool, mode: str, claude_path: str | None, error: str | None
) -> dict[str, Any]:
    return {
        "ok": ok,
        "installed": installed,
        "mode": mode,
        "claude_path": claude_path,
        "error": error,
    }


def ensure_claude_cli_in_environment(
    environment: Any,
    *,
    claude_version: str = DEFAULT_CLAUDE_VERSION,
) -> dict[str, Any]:
    """Make sure the container has a ``claude`` CLI for ``howl run``.

    Returns ``{"ok", "installed", "mode", "claude_path", "error"}`` and never
    raises: a failed install is a reported ``install-failed``, not a crash.
    """
    try:
        probe = environment.exec(_claude_probe_command())
    except Exception:  # noqa: BLE001 - a failed probe means "not installed"
        probe = None
    probe_code, probe_out, _ = _exec_result_parts(probe)
    if probe_code in (None, 0) and (probe_out or "").strip():
        return _claude_result(
            ok=True,
            installed=False,
            mode="preinstalled",
            claude_path=(probe_out or "").strip().splitlines()[-1].strip(),
            error=None,
        )

    try:
        result = environment.exec(_claude_install_script(claude_version))
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return _claude_result(
            ok=False,
            installed=False,
            mode="install-failed",
            claude_path=None,
            error=f"installing the claude CLI in the container failed: {exc}",
        )
    exit_code, _, stderr = _exec_result_parts(result)
    if exit_code in (None, 0):
        return _claude_result(
            ok=True,
            installed=True,
            mode="installed",
            claude_path="claude",
            error=None,
        )
    return _claude_result(
        ok=False,
        installed=False,
        mode="install-failed",
        claude_path=None,
        error=(
            "claude CLI install failed in the container "
            f"(exit code {exit_code}): {(stderr or '').strip()[:400]}"
        ),
    )


async def ensure_claude_cli_in_environment_async(
    environment: Any,
    *,
    claude_version: str = DEFAULT_CLAUDE_VERSION,
) -> dict[str, Any]:
    """Async counterpart of :func:`ensure_claude_cli_in_environment`."""
    try:
        probe = await environment.exec(_claude_probe_command())
    except Exception:  # noqa: BLE001
        probe = None
    probe_code, probe_out, _ = _exec_result_parts(probe)
    if probe_code in (None, 0) and (probe_out or "").strip():
        return _claude_result(
            ok=True,
            installed=False,
            mode="preinstalled",
            claude_path=(probe_out or "").strip().splitlines()[-1].strip(),
            error=None,
        )

    try:
        result = await environment.exec(_claude_install_script(claude_version))
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return _claude_result(
            ok=False,
            installed=False,
            mode="install-failed",
            claude_path=None,
            error=f"installing the claude CLI in the container failed: {exc}",
        )
    exit_code, _, stderr = _exec_result_parts(result)
    if exit_code in (None, 0):
        return _claude_result(
            ok=True,
            installed=True,
            mode="installed",
            claude_path="claude",
            error=None,
        )
    return _claude_result(
        ok=False,
        installed=False,
        mode="install-failed",
        claude_path=None,
        error=(
            "claude CLI install failed in the container "
            f"(exit code {exit_code}): {(stderr or '').strip()[:400]}"
        ),
    )


def _is_real_harbor_environment(environment: Any) -> bool:
    """True only for a genuine Harbor environment (never a unit-test fake)."""
    if _HarborBaseAgent is object:
        return False
    base = globals().get("_HarborBaseEnvironment")
    if base is None or base is object:
        return False
    try:
        return isinstance(environment, base)
    except TypeError:  # pragma: no cover - defensive: odd metaclass
        return False


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------

def _environment_is_async(environment: Any) -> bool:
    """True when Harbor's environment methods are coroutine functions."""
    for attr in ("exec", "upload_file"):
        func = getattr(environment, attr, None)
        if func is not None and inspect.iscoroutinefunction(func):
            return True
    return False


class HowlHarborAgent(_HarborBaseAgent):
    """Harbor-compatible agent that delegates each task to ``howl run``.

    Accepts both Harbor 0.30.0's constructor kwargs (``logs_dir``,
    ``model_name``, ``extra_env``) and this module's own (``model``,
    ``effort``, ``permission_mode``, ...), so it instantiates under either
    protocol. Duck-typed against Harbor's agent protocol when the ``harbor``
    package is absent; subclasses ``harbor.agents.base.BaseAgent`` when it is
    installed. ``run`` returns a plain dict with the process outcome and
    extracted run telemetry.
    """

    def __init__(
        self,
        *,
        logs_dir: pathlib.Path | str | None = None,
        model_name: str | None = None,
        extra_env: Mapping[str, str] | None = None,
        model: str | None = None,
        effort: str = DEFAULT_EFFORT,
        permission_mode: str = DEFAULT_PERMISSION_MODE,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        howl_cmd: str | Sequence[str] = "howl",
        repo_root: pathlib.Path | str | None = None,
        cache_dir: pathlib.Path | str | None = None,
        go_bin: str = "go",
        linux_howl_binary: pathlib.Path | str | None = None,
        local_timeout_s: int | str | None = None,
        local_max_turns: int | str | None = None,
        escalate_model: str | None = None,
        escalate_timeout_s: int | str | None = None,
        escalate_max_turns: int | str | None = None,
        enable_escalation: bool | str | None = None,
        manage_relay: bool | str | None = None,
        install_claude: bool | str = True,
        claude_version: str = DEFAULT_CLAUDE_VERSION,
        container_extra_allowed_tools: str | Sequence[str] | None = ("Bash",),
        **kwargs: Any,
    ) -> None:
        normalized_extra_env: dict[str, str] = (
            {str(key): str(value) for key, value in dict(extra_env).items()}
            if extra_env
            else {}
        )
        resolved_model = model or model_name or DEFAULT_MODEL
        if _HarborBaseAgent is not object:
            resolved_logs = (
                pathlib.Path(logs_dir)
                if logs_dir is not None
                else pathlib.Path(tempfile.gettempdir()) / "wolfepack-harbor-logs"
            )
            try:
                super().__init__(
                    logs_dir=resolved_logs,
                    model_name=resolved_model,
                    extra_env=normalized_extra_env or None,
                    **kwargs,
                )
            except TypeError:
                super().__init__(
                    logs_dir=resolved_logs,
                    model_name=resolved_model,
                )
            self._extra_env = normalized_extra_env
        else:
            self.logs_dir = pathlib.Path(logs_dir) if logs_dir is not None else None
            self.model_name = resolved_model
            self._extra_env = normalized_extra_env
        self.model = resolved_model
        self.effort = effort
        self.permission_mode = permission_mode
        self.timeout_s = timeout_s
        self.howl_cmd = howl_cmd
        self.repo_root = repo_root
        self.cache_dir = cache_dir
        self.go_bin = go_bin
        self.linux_howl_binary = linux_howl_binary
        # Harbor may pass constructor extras this adapter does not use.
        self.extra_kwargs: dict[str, Any] = dict(kwargs)

        # -- local-first -> cloud escalation -------------------------------
        # Harbor passes ``--ak`` values as strings, so everything is coerced.
        env = normalized_extra_env
        self.local_timeout_s = _coerce_int(
            local_timeout_s
            if local_timeout_s is not None
            else env.get("HOWL_LOCAL_TIMEOUT_S"),
            _coerce_int(os.environ.get("HOWL_LOCAL_TIMEOUT_S"), DEFAULT_LOCAL_TIMEOUT_S),
        )
        self.local_max_turns = _coerce_int(
            local_max_turns
            if local_max_turns is not None
            else env.get("HOWL_LOCAL_MAX_TURNS"),
            _coerce_int(os.environ.get("HOWL_LOCAL_MAX_TURNS"), DEFAULT_LOCAL_MAX_TURNS),
        )
        raw_escalate = (
            escalate_model
            if escalate_model is not None
            else (env.get("HOWL_ESCALATE_MODEL") or os.environ.get("HOWL_ESCALATE_MODEL"))
        )
        resolved_escalate = (
            DEFAULT_ESCALATE_MODEL if raw_escalate is None else str(raw_escalate).strip()
        )
        if resolved_escalate.lower() in ("none", "off", "disabled"):
            resolved_escalate = ""
        self.escalate_model = resolved_escalate
        self.escalate_timeout_s = _coerce_int(
            escalate_timeout_s
            if escalate_timeout_s is not None
            else env.get("HOWL_ESCALATE_TIMEOUT_S"),
            _coerce_int(
                os.environ.get("HOWL_ESCALATE_TIMEOUT_S"), DEFAULT_ESCALATE_TIMEOUT_S
            ),
        )
        self.escalate_max_turns = _coerce_int(
            escalate_max_turns
            if escalate_max_turns is not None
            else env.get("HOWL_ESCALATE_MAX_TURNS"),
            _coerce_int(
                os.environ.get("HOWL_ESCALATE_MAX_TURNS"), DEFAULT_ESCALATE_MAX_TURNS
            ),
        )
        raw_enable = (
            enable_escalation
            if enable_escalation is not None
            else (env.get("HOWL_ENABLE_ESCALATION") or os.environ.get("HOWL_ENABLE_ESCALATION"))
        )
        default_enable = _default_escalation_enabled(resolved_model, resolved_escalate)
        self.enable_escalation = _env_flag(raw_enable, default=default_enable)
        raw_relay = (
            manage_relay
            if manage_relay is not None
            else (env.get("HOWL_MANAGE_RELAY") or os.environ.get("HOWL_MANAGE_RELAY"))
        )
        self.manage_relay = None if raw_relay is None else _env_flag(raw_relay)
        self.install_claude = _env_flag(install_claude, default=True)
        self.claude_version = claude_version or DEFAULT_CLAUDE_VERSION
        self.container_extra_allowed_tools = _normalize_allowed_tools(
            container_extra_allowed_tools
        )

        self._environment: Any = None
        self._bootstrap: dict[str, Any] | None = None

    def _should_escalate(self) -> bool:
        """Whether Phase 2 may run: escalation is on and a model is set."""
        return bool(self.enable_escalation and self.escalate_model)

    if _HarborBaseAgent is object:
        @property
        def extra_env(self) -> dict[str, str]:
            return dict(self._extra_env)

    @staticmethod
    def name() -> str:
        return "howl"

    def version(self) -> str:
        return __version__

    def setup(self, environment: Any = None) -> Any:
        """Prepare the run environment; returns the bootstrap report.

        ``None`` (host-side execution) needs no staging. A container
        environment is staged inline (sync) or via the coroutine returned
        here (async Harbor 0.30.0 environment, which Harbor awaits).
        """
        self._environment = environment
        if environment is None or not hasattr(environment, "exec"):
            # Host-side, or a path-only object Harbor handed us: nothing to
            # stage inside a container.
            self._bootstrap = {
                "ok": True,
                "mode": "host",
                "staged": False,
                "error": None,
            }
            return self._bootstrap
        if _environment_is_async(environment):
            return self._setup_async(environment)
        self._bootstrap = stage_howl_in_environment(
            environment,
            repo_root=self.repo_root,
            cache_dir=self.cache_dir,
            go_bin=self.go_bin,
            binary_path=self.linux_howl_binary,
        )
        self._bootstrap_claude_cli(environment, self._bootstrap)
        return self._bootstrap

    async def _setup_async(self, environment: Any) -> dict[str, Any]:
        self._bootstrap = await stage_howl_in_environment_async(
            environment,
            repo_root=self.repo_root,
            cache_dir=self.cache_dir,
            go_bin=self.go_bin,
            binary_path=self.linux_howl_binary,
        )
        await self._bootstrap_claude_cli_async(environment, self._bootstrap)
        return self._bootstrap

    # -- claude CLI bootstrap ----------------------------------------------

    def _bootstrap_claude_cli(
        self, environment: Any, bootstrap: dict[str, Any]
    ) -> None:
        """Install the ``claude`` CLI alongside a staged howl (best effort)."""
        if not self.install_claude or bootstrap.get("ok") is False:
            return
        claude_cli = ensure_claude_cli_in_environment(
            environment, claude_version=self.claude_version
        )
        bootstrap["claude_cli"] = claude_cli
        if not claude_cli["ok"]:
            bootstrap["ok"] = False
            bootstrap["error"] = claude_cli["error"]

    async def _bootstrap_claude_cli_async(
        self, environment: Any, bootstrap: dict[str, Any]
    ) -> None:
        if not self.install_claude or bootstrap.get("ok") is False:
            return
        claude_cli = await ensure_claude_cli_in_environment_async(
            environment, claude_version=self.claude_version
        )
        bootstrap["claude_cli"] = claude_cli
        if not claude_cli["ok"]:
            bootstrap["ok"] = False
            bootstrap["error"] = claude_cli["error"]

    def run(
        self,
        instruction: str,
        environment: Any = None,
        context: Any = None,
    ) -> dict[str, Any]:
        """Run one FrontierHarness task through ``howl run``.

        Container environments (anything with ``exec``) run inside the
        container against a throwaway ``/tmp/wolfepack-harbor-<uuid>``
        sandbox; async environments return the coroutine Harbor awaits.
        Everything else (host-side, ``environment=None`` or a path-only
        object) keeps the sandboxed local ``howl run`` execution.
        """
        env_source = environment if environment is not None else self._environment
        if env_source is not None and hasattr(env_source, "exec"):
            if _environment_is_async(env_source):
                return self._run_in_container_async(instruction, env_source, context)
            return self._run_in_container_sync(instruction, env_source, context)
        return self._run_on_host(instruction, env_source, context)

    # -- container execution ------------------------------------------------

    def _remote_howl_command(self) -> str:
        """The howl executable to invoke inside the container."""
        bootstrap = self._bootstrap if isinstance(self._bootstrap, dict) else {}
        remote = bootstrap.get("remote_howl_path")
        if isinstance(remote, str) and remote:
            return remote
        return REMOTE_HOWL_PATH

    def _docker_basalt_url(self) -> str | None:
        """Basalt endpoint for Dockerized containers, when the model is local."""
        if _is_local_model(self.model):
            return DEFAULT_DOCKER_BASALT_URL
        return None

    def _lookup_env(self, *names: str) -> str | None:
        """First non-empty value across Harbor's ``extra_env`` then ``os.environ``."""
        extra = self._extra_env or {}
        for name in names:
            raw = extra.get(name)
            if raw is not None and str(raw).strip():
                return str(raw).strip()
        for name in names:
            raw = os.environ.get(name)
            if raw is not None and str(raw).strip():
                return str(raw).strip()
        return None

    def _docker_ccr_url(self) -> str | None:
        """CCR endpoint for Dockerized containers, when the model is cloud."""
        return None if _is_local_model(self.model) else self._lookup_env("HOWL_CCR_RELAY_URL")

    # -- local-first -> cloud escalation ------------------------------------

    def _phase1_model(self) -> str:
        """The Phase 1 model: ``hybrid``/``local-first`` alias to local Basalt."""
        if (self.model or "").strip().lower() in ("hybrid", "local-first"):
            return DEFAULT_LOCAL_MODEL
        return self.model

    def _relay_is_usable(self, relay: ManagedHostRelay | None) -> bool:
        return relay is not None and relay.running

    def _phase_endpoint(
        self, relay: ManagedHostRelay | None, *, local: bool
    ) -> tuple[str | None, str | None]:
        """Resolve ``(anthropic_base_url, basalt_url)`` for one phase.

        A live relay wins; an operator-supplied ``HOWL_*_RELAY_URL`` is next;
        local phases finally fall back to the documented
        ``host.docker.internal`` address so the script always carries both
        ``ANTHROPIC_BASE_URL`` (for ``HOWL_DIRECT_ANTHROPIC=1``) and
        ``WOLFEPACK_BASALT_URL``.
        """
        if local:
            basalt: str | None = None
            if self._relay_is_usable(relay):
                basalt = relay.basalt_docker_url
            basalt = basalt or self._lookup_env(
                "HOWL_BASALT_RELAY_URL", "HOWL_BASALT_URL", "WOLFEPACK_BASALT_URL"
            )
            resolved = basalt or DEFAULT_DOCKER_BASALT_URL
            return resolved, resolved
        ccr: str | None = None
        if self._relay_is_usable(relay):
            ccr = relay.ccr_docker_url
        ccr = ccr or self._lookup_env("HOWL_CCR_RELAY_URL", "ANTHROPIC_BASE_URL")
        return ccr, None

    def _should_manage_relay(
        self, environment: Any, *, local_phase: bool, cloud_phase: bool
    ) -> bool:
        """Whether this run should bind the host-side relay.

        Explicit ``manage_relay=True`` always wins. ``None`` (the default)
        auto-starts only for a genuine Harbor environment that supplied no
        relay URLs of its own, so hermetic unit tests never bind sockets.
        """
        if not (local_phase or cloud_phase):
            return False
        if self.manage_relay is True:
            return True
        if self.manage_relay is False:
            return False
        if self._lookup_env(
            "HOWL_BASALT_RELAY_URL", "HOWL_CCR_RELAY_URL", "HOWL_BASALT_URL"
        ):
            return False
        return _is_real_harbor_environment(environment)

    def _relay_docker_env(self, relay: ManagedHostRelay) -> dict[str, str]:
        """``--agent-env`` style values a container needs to reach the relay."""
        values: dict[str, str] = {}
        if relay.basalt_docker_url:
            values["HOWL_BASALT_RELAY_URL"] = relay.basalt_docker_url
        if relay.ccr_docker_url:
            values["HOWL_CCR_RELAY_URL"] = relay.ccr_docker_url
        return values

    def _phase_record(
        self,
        *,
        phase: str,
        model: str,
        status: str,
        exit_code: int | None,
        duration_s: float,
        telemetry: Mapping[str, Any],
        cache_tokens: int,
        meta: Mapping[str, Any] | None,
        blocker_summary: str | None,
        anthropic_base_url: str | None,
        basalt_url: str | None,
        started_at_utc: str | None = None,
        finished_at_utc: str | None = None,
    ) -> dict[str, Any]:
        """One phase's structured record, used for reporting and cost splits."""
        now = _utc_now()
        return {
            "phase": phase,
            "model": model,
            "resolved_model": telemetry.get("resolved_model") or model,
            "status": status,
            "exit_code": exit_code,
            "duration_s": round(float(duration_s), 3),
            "turns": _as_int(telemetry.get("turns")),
            "input_tokens": _as_int(telemetry.get("input_tokens")),
            "output_tokens": _as_int(telemetry.get("output_tokens")),
            "cache_tokens": _as_int(cache_tokens),
            "cost_usd": float(telemetry.get("cost_usd") or 0.0),
            "blocker_summary": blocker_summary,
            "started_at_utc": started_at_utc or now,
            "finished_at_utc": finished_at_utc or now,
            "anthropic_base_url": anthropic_base_url,
            "basalt_url": basalt_url,
            "meta": dict(meta) if isinstance(meta, Mapping) else {},
        }

    def _run_phase_sync(
        self,
        environment: Any,
        *,
        sandbox: str,
        local_dir: pathlib.Path,
        task_file: str,
        model: str,
        run_id: str,
        phase_timeout_s: int | None,
        max_turns: int | None,
        anthropic_base_url: str | None,
        basalt_url: str | None,
    ) -> dict[str, Any]:
        """Run one howl phase inside the container and read its telemetry."""
        script = _container_run_script(
            sandbox=sandbox,
            remote_wolfepack_dir=REMOTE_WOLFE_DIR,
            remote_howl=self._remote_howl_command(),
            model=model,
            effort=self.effort,
            permission_mode=self.permission_mode,
            task_file=task_file,
            basalt_url=basalt_url,
            extra_env=self.extra_env,
            run_id=run_id,
            max_turns=max_turns,
            phase_timeout_s=phase_timeout_s,
            anthropic_base_url=anthropic_base_url,
            direct_anthropic=bool(anthropic_base_url),
            extra_allowed_tools=self.container_extra_allowed_tools,
        )
        started_at_utc = _utc_now()
        start = time.monotonic()
        try:
            result = environment.exec(script)
        finally:
            duration_s = time.monotonic() - start
            finished_at_utc = _utc_now()
        exit_code, stdout, stderr = _exec_result_parts(result)
        telemetry, cache_tokens, meta = self._container_phase_telemetry(
            environment, sandbox, run_id
        )
        status = _classify_phase_status(exit_code, meta)
        return {
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "duration_s": duration_s,
            "started_at_utc": started_at_utc,
            "finished_at_utc": finished_at_utc,
            "status": status,
            "telemetry": telemetry,
            "cache_tokens": cache_tokens,
            "meta": meta,
            "blocker_summary": _blocker_summary(meta),
            "anthropic_base_url": anthropic_base_url,
            "basalt_url": basalt_url,
        }

    def _container_phase_telemetry(
        self, environment: Any, sandbox: str, run_id: str
    ) -> tuple[dict[str, Any], int, dict[str, Any]]:
        """Read ``<run_id>.meta.json`` (falling back to the newest meta)."""
        meta = _read_phase_meta(environment, sandbox, run_id)
        if meta is None:
            telemetry, cache_tokens = self._container_telemetry(environment, sandbox)
            return telemetry, cache_tokens, {}
        return _meta_telemetry(meta), _cache_token_count(meta), meta

    async def _container_phase_telemetry_async(
        self, environment: Any, sandbox: str, run_id: str
    ) -> tuple[dict[str, Any], int, dict[str, Any]]:
        meta = await _read_phase_meta_async(environment, sandbox, run_id)
        if meta is None:
            telemetry, cache_tokens = await self._container_telemetry_async(
                environment, sandbox
            )
            return telemetry, cache_tokens, {}
        return _meta_telemetry(meta), _cache_token_count(meta), meta

    def _container_snapshot_sync(self, environment: Any, sandbox: str) -> str:
        """Best-effort ``git status``/listing of the container's work tree."""
        try:
            result = environment.exec(_workspace_snapshot_script(sandbox))
        except Exception:  # noqa: BLE001 - a snapshot is a nicety, not a need
            return ""
        _, stdout, _ = _exec_result_parts(result)
        return (stdout or "").strip()[:_ESCALATION_SNAPSHOT_CHARS]

    def _upload_escalation_prompt_sync(
        self,
        environment: Any,
        local_dir: pathlib.Path,
        sandbox: str,
        prompt: str,
    ) -> str:
        """Write the handoff brief into the container; returns its path."""
        remote = f"{sandbox}/escalation_task.md"
        prompt_file = local_dir / "escalation_task.md"
        prompt_file.write_text(prompt, encoding="utf-8", newline="\n")
        environment.upload_file(str(prompt_file), remote)
        return remote

    def _write_phase_log(self, payload: Mapping[str, Any]) -> None:
        """Persist the structured phase report next to the run logs."""
        logs_dir = getattr(self, "logs_dir", None)
        if logs_dir is None:
            return
        try:
            target = pathlib.Path(logs_dir)
            target.mkdir(parents=True, exist_ok=True)
            (target / "howl_phases.json").write_text(
                json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n",
                encoding="utf-8",
                newline="\n",
            )
        except (OSError, TypeError, ValueError):
            pass

    def _finalize_outcome(
        self,
        outcome: dict[str, Any],
        *,
        phases: Sequence[Mapping[str, Any]],
        relay: ManagedHostRelay | None,
    ) -> dict[str, Any]:
        """Fold the phase records into the single outcome the caller sees."""
        combined = _combine_phase_telemetry(phases)
        outcome.update(
            {
                "turns": combined["turns"],
                "input_tokens": combined["input_tokens"],
                "output_tokens": combined["output_tokens"],
                "cost_usd": combined["cost_usd"],
                "resolved_model": combined["resolved_model"],
                "exit_code": combined["exit_code"],
                "duration_s": combined["duration_s"],
                "phases": [dict(phase) for phase in phases],
                "cache_tokens": combined["cache_tokens"],
                "escalated": combined["escalated"],
                "escalation_reason": combined["escalation_reason"],
                "final_phase": combined["final_phase"],
            }
        )
        if relay is not None:
            outcome["relay"] = {
                "basalt_requests": relay.basalt_requests,
                "ccr_requests": relay.ccr_requests,
                "basalt_port": relay.basalt_port,
                "ccr_port": relay.ccr_port,
            }
        return outcome

    def _run_in_container_sync(
        self, instruction: str, environment: Any, context: Any
    ) -> dict[str, Any]:
        outcome = _new_outcome()
        bootstrap = self._bootstrap if isinstance(self._bootstrap, dict) else {}
        if bootstrap.get("ok") is False:
            outcome["exit_code"] = 127
            outcome["error"] = (
                bootstrap.get("error")
                or "howl could not be staged in the container (bootstrap failed)."
            )
            return outcome

        sandbox = f"/tmp/{SANDBOX_PREFIX}{uuid.uuid4().hex}"
        local_dir = pathlib.Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX))
        task_file = f"{sandbox}/task.md"
        phase1_model = self._phase1_model()
        escalating = self._should_escalate()
        local_phase = _is_local_model(phase1_model) or escalating
        cloud_phase = (not _is_local_model(phase1_model)) or escalating
        relay: ManagedHostRelay | None = None
        phases: list[dict[str, Any]] = []
        try:
            if self._should_manage_relay(
                environment, local_phase=local_phase, cloud_phase=cloud_phase
            ):
                relay = ManagedHostRelay(ccr_token_path=None)
                relay.start()

            instruction_file = local_dir / "task.md"
            instruction_file.write_text(
                instruction or "", encoding="utf-8", newline="\n"
            )
            environment.exec(f"mkdir -p {shlex.quote(sandbox)}")
            environment.upload_file(str(instruction_file), task_file)

            phase1_anthropic, basalt_url = self._phase_endpoint(
                relay, local=_is_local_model(phase1_model)
            )
            if _is_local_model(phase1_model) and not basalt_url:
                basalt_url = DEFAULT_DOCKER_BASALT_URL
            local_escalation_phase = escalating and _is_local_model(phase1_model)
            phase1 = self._run_phase_sync(
                environment,
                sandbox=sandbox,
                local_dir=local_dir,
                task_file=task_file,
                model=phase1_model,
                run_id="phase1-local" if local_escalation_phase else "phase1-run",
                phase_timeout_s=self.local_timeout_s if local_escalation_phase else None,
                max_turns=self.local_max_turns if local_escalation_phase else None,
                anthropic_base_url=phase1_anthropic,
                basalt_url=basalt_url,
            )
            phases.append(
                self._phase_record(
                    phase="local" if local_escalation_phase else "single",
                    model=phase1_model,
                    status=phase1["status"],
                    exit_code=phase1["exit_code"],
                    duration_s=phase1["duration_s"],
                    telemetry=phase1["telemetry"],
                    cache_tokens=phase1["cache_tokens"],
                    meta=phase1["meta"],
                    blocker_summary=phase1["blocker_summary"],
                    anthropic_base_url=phase1_anthropic,
                    basalt_url=basalt_url,
                    started_at_utc=phase1.get("started_at_utc"),
                    finished_at_utc=phase1.get("finished_at_utc"),
                )
            )
            outcome["stdout"] = phase1["stdout"]
            outcome["stderr"] = phase1["stderr"]
            # Flush Phase 1 telemetry immediately so an outer timeout during
            # Phase 2 can never wipe Phase 1's record.
            self._finalize_outcome(outcome, phases=phases, relay=relay)
            self._write_phase_log(_phase_log_payload(outcome))

            if escalating and phase1["status"] != "done":
                phases.append(
                    self._escalate_sync(
                        environment,
                        sandbox=sandbox,
                        local_dir=local_dir,
                        instruction=instruction,
                        phase1=phase1,
                        phase1_record=phases[0],
                        relay=relay,
                    )
                )
        except Exception as exc:  # noqa: BLE001 - reported in the outcome, never raised
            outcome["error"] = f"container execution failed: {exc}"
            if outcome["exit_code"] is None:
                outcome["exit_code"] = 1
        finally:
            if phases:
                self._finalize_outcome(outcome, phases=phases, relay=relay)
                cache_tokens = int(outcome.get("cache_tokens") or 0)
                _populate_context(context, outcome, cache_tokens)
                self._write_phase_log(_phase_log_payload(outcome))
            if relay is not None:
                relay.stop()
            # Standing Rule #7: remove the throwaway sandbox, both sides.
            try:
                environment.exec(f"rm -rf {shlex.quote(sandbox)}")
            except Exception:  # noqa: BLE001 - cleanup must never mask the outcome
                pass
            shutil.rmtree(str(local_dir), ignore_errors=True)

        return outcome

    def _escalate_sync(
        self,
        environment: Any,
        *,
        sandbox: str,
        local_dir: pathlib.Path,
        instruction: str,
        phase1: Mapping[str, Any],
        phase1_record: Mapping[str, Any] | None = None,
        relay: ManagedHostRelay | None,
    ) -> dict[str, Any]:
        """Phase 2: re-run the task in place with the cloud model."""
        snapshot = self._container_snapshot_sync(environment, sandbox)
        prompt = _build_escalation_prompt(
            instruction,
            phase1_record if phase1_record is not None else phase1,
            str(phase1.get("stdout") or ""),
            snapshot,
        )
        remote_task = self._upload_escalation_prompt_sync(
            environment, local_dir, sandbox, prompt
        )
        ccr_url, _ = self._phase_endpoint(relay, local=False)
        phase2 = self._run_phase_sync(
            environment,
            sandbox=sandbox,
            local_dir=local_dir,
            task_file=remote_task,
            model=self.escalate_model,
            run_id="phase2-escalated",
            phase_timeout_s=self.escalate_timeout_s,
            max_turns=self.escalate_max_turns,
            anthropic_base_url=ccr_url,
            basalt_url=None,
        )
        return self._phase_record(
            phase="escalated",
            model=self.escalate_model,
            status=phase2["status"],
            exit_code=phase2["exit_code"],
            duration_s=phase2["duration_s"],
            telemetry=phase2["telemetry"],
            cache_tokens=phase2["cache_tokens"],
            meta=phase2["meta"],
            blocker_summary=phase2["blocker_summary"],
            anthropic_base_url=ccr_url,
            basalt_url=None,
            started_at_utc=phase2.get("started_at_utc"),
            finished_at_utc=phase2.get("finished_at_utc"),
        )

    async def _run_phase_async(
        self,
        environment: Any,
        *,
        sandbox: str,
        local_dir: pathlib.Path,
        task_file: str,
        model: str,
        run_id: str,
        phase_timeout_s: int | None,
        max_turns: int | None,
        anthropic_base_url: str | None,
        basalt_url: str | None,
    ) -> dict[str, Any]:
        """Async counterpart of :meth:`_run_phase_sync`."""
        script = _container_run_script(
            sandbox=sandbox,
            remote_wolfepack_dir=REMOTE_WOLFE_DIR,
            remote_howl=self._remote_howl_command(),
            model=model,
            effort=self.effort,
            permission_mode=self.permission_mode,
            task_file=task_file,
            basalt_url=basalt_url,
            extra_env=self.extra_env,
            run_id=run_id,
            max_turns=max_turns,
            phase_timeout_s=phase_timeout_s,
            anthropic_base_url=anthropic_base_url,
            direct_anthropic=bool(anthropic_base_url),
            extra_allowed_tools=self.container_extra_allowed_tools,
        )
        started_at_utc = _utc_now()
        start = time.monotonic()
        try:
            result = await environment.exec(script)
        finally:
            duration_s = time.monotonic() - start
            finished_at_utc = _utc_now()
        exit_code, stdout, stderr = _exec_result_parts(result)
        telemetry, cache_tokens, meta = await self._container_phase_telemetry_async(
            environment, sandbox, run_id
        )
        status = _classify_phase_status(exit_code, meta)
        return {
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "duration_s": duration_s,
            "started_at_utc": started_at_utc,
            "finished_at_utc": finished_at_utc,
            "status": status,
            "telemetry": telemetry,
            "cache_tokens": cache_tokens,
            "meta": meta,
            "blocker_summary": _blocker_summary(meta),
            "anthropic_base_url": anthropic_base_url,
            "basalt_url": basalt_url,
        }

    async def _container_snapshot_async(self, environment: Any, sandbox: str) -> str:
        try:
            result = await environment.exec(_workspace_snapshot_script(sandbox))
        except Exception:  # noqa: BLE001 - a snapshot is a nicety, not a need
            return ""
        _, stdout, _ = _exec_result_parts(result)
        return (stdout or "").strip()[:_ESCALATION_SNAPSHOT_CHARS]

    async def _upload_escalation_prompt_async(
        self,
        environment: Any,
        local_dir: pathlib.Path,
        sandbox: str,
        prompt: str,
    ) -> str:
        remote = f"{sandbox}/escalation_task.md"
        prompt_file = local_dir / "escalation_task.md"
        prompt_file.write_text(prompt, encoding="utf-8", newline="\n")
        await environment.upload_file(str(prompt_file), remote)
        return remote

    async def _escalate_async(
        self,
        environment: Any,
        *,
        sandbox: str,
        local_dir: pathlib.Path,
        instruction: str,
        phase1: Mapping[str, Any],
        phase1_record: Mapping[str, Any] | None = None,
        relay: ManagedHostRelay | None,
    ) -> dict[str, Any]:
        """Phase 2 (async): re-run the task in place with the cloud model."""
        snapshot = await self._container_snapshot_async(environment, sandbox)
        prompt = _build_escalation_prompt(
            instruction,
            phase1_record if phase1_record is not None else phase1,
            str(phase1.get("stdout") or ""),
            snapshot,
        )
        remote_task = await self._upload_escalation_prompt_async(
            environment, local_dir, sandbox, prompt
        )
        ccr_url, _ = self._phase_endpoint(relay, local=False)
        phase2 = await self._run_phase_async(
            environment,
            sandbox=sandbox,
            local_dir=local_dir,
            task_file=remote_task,
            model=self.escalate_model,
            run_id="phase2-escalated",
            phase_timeout_s=self.escalate_timeout_s,
            max_turns=self.escalate_max_turns,
            anthropic_base_url=ccr_url,
            basalt_url=None,
        )
        return self._phase_record(
            phase="escalated",
            model=self.escalate_model,
            status=phase2["status"],
            exit_code=phase2["exit_code"],
            duration_s=phase2["duration_s"],
            telemetry=phase2["telemetry"],
            cache_tokens=phase2["cache_tokens"],
            meta=phase2["meta"],
            blocker_summary=phase2["blocker_summary"],
            anthropic_base_url=ccr_url,
            basalt_url=None,
            started_at_utc=phase2.get("started_at_utc"),
            finished_at_utc=phase2.get("finished_at_utc"),
        )

    async def _run_in_container_async(
        self, instruction: str, environment: Any, context: Any
    ) -> dict[str, Any]:
        outcome = _new_outcome()
        bootstrap = self._bootstrap if isinstance(self._bootstrap, dict) else {}
        if bootstrap.get("ok") is False:
            outcome["exit_code"] = 127
            outcome["error"] = (
                bootstrap.get("error")
                or "howl could not be staged in the container (bootstrap failed)."
            )
            return outcome

        sandbox = f"/tmp/{SANDBOX_PREFIX}{uuid.uuid4().hex}"
        local_dir = pathlib.Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX))
        task_file = f"{sandbox}/task.md"
        phase1_model = self._phase1_model()
        escalating = self._should_escalate()
        local_phase = _is_local_model(phase1_model) or escalating
        cloud_phase = (not _is_local_model(phase1_model)) or escalating
        relay: ManagedHostRelay | None = None
        phases: list[dict[str, Any]] = []
        try:
            if self._should_manage_relay(
                environment, local_phase=local_phase, cloud_phase=cloud_phase
            ):
                relay = ManagedHostRelay(ccr_token_path=None)
                relay.start()

            instruction_file = local_dir / "task.md"
            instruction_file.write_text(
                instruction or "", encoding="utf-8", newline="\n"
            )
            await environment.exec(f"mkdir -p {shlex.quote(sandbox)}")
            await environment.upload_file(str(instruction_file), task_file)

            phase1_anthropic, basalt_url = self._phase_endpoint(
                relay, local=_is_local_model(phase1_model)
            )
            if _is_local_model(phase1_model) and not basalt_url:
                basalt_url = DEFAULT_DOCKER_BASALT_URL
            local_escalation_phase = escalating and _is_local_model(phase1_model)
            phase1 = await self._run_phase_async(
                environment,
                sandbox=sandbox,
                local_dir=local_dir,
                task_file=task_file,
                model=phase1_model,
                run_id="phase1-local" if local_escalation_phase else "phase1-run",
                phase_timeout_s=self.local_timeout_s if local_escalation_phase else None,
                max_turns=self.local_max_turns if local_escalation_phase else None,
                anthropic_base_url=phase1_anthropic,
                basalt_url=basalt_url,
            )
            phases.append(
                self._phase_record(
                    phase="local" if local_escalation_phase else "single",
                    model=phase1_model,
                    status=phase1["status"],
                    exit_code=phase1["exit_code"],
                    duration_s=phase1["duration_s"],
                    telemetry=phase1["telemetry"],
                    cache_tokens=phase1["cache_tokens"],
                    meta=phase1["meta"],
                    blocker_summary=phase1["blocker_summary"],
                    anthropic_base_url=phase1_anthropic,
                    basalt_url=basalt_url,
                    started_at_utc=phase1.get("started_at_utc"),
                    finished_at_utc=phase1.get("finished_at_utc"),
                )
            )
            outcome["stdout"] = phase1["stdout"]
            outcome["stderr"] = phase1["stderr"]
            # Flush Phase 1 telemetry immediately so an outer Harbor timeout
            # (CancelledError) during Phase 2 never loses Phase 1's record.
            self._finalize_outcome(outcome, phases=phases, relay=relay)
            self._write_phase_log(_phase_log_payload(outcome))

            if escalating and phase1["status"] != "done":
                p2_started = _utc_now()
                p2_t0 = time.monotonic()
                try:
                    phases.append(
                        await self._escalate_async(
                            environment,
                            sandbox=sandbox,
                            local_dir=local_dir,
                            instruction=instruction,
                            phase1=phase1,
                            phase1_record=phases[0],
                            relay=relay,
                        )
                    )
                except BaseException:
                    # Record the interrupted Phase 2 window before propagating
                    # CancelledError from Harbor's outer trial deadline.
                    if len(phases) == 1:
                        phases.append(
                            self._phase_record(
                                phase="escalated",
                                model=self.escalate_model,
                                status="timeout",
                                exit_code=124,
                                duration_s=round(time.monotonic() - p2_t0, 3),
                                telemetry=_empty_telemetry(),
                                cache_tokens=0,
                                meta={},
                                blocker_summary="cancelled by outer trial timeout",
                                anthropic_base_url=None,
                                basalt_url=None,
                                started_at_utc=p2_started,
                                finished_at_utc=_utc_now(),
                            )
                        )
                    raise
        except Exception as exc:  # noqa: BLE001 - reported in the outcome, never raised
            outcome["error"] = f"container execution failed: {exc}"
            if outcome["exit_code"] is None:
                outcome["exit_code"] = 1
        finally:
            if phases:
                self._finalize_outcome(outcome, phases=phases, relay=relay)
                cache_tokens = int(outcome.get("cache_tokens") or 0)
                _populate_context(context, outcome, cache_tokens)
                self._write_phase_log(_phase_log_payload(outcome))
            if relay is not None:
                relay.stop()
            # Standing Rule #7: remove the throwaway sandbox, both sides.
            shutil.rmtree(str(local_dir), ignore_errors=True)
            try:
                await environment.exec(f"rm -rf {shlex.quote(sandbox)}")
            except BaseException:  # noqa: BLE001 - cleanup must never mask the outcome
                pass

        return outcome

    def _container_telemetry(
        self, environment: Any, sandbox: str
    ) -> tuple[dict[str, Any], int]:
        """Read the newest run meta howl left in the container sandbox."""
        try:
            result = environment.exec(_container_telemetry_script(sandbox))
        except Exception:  # noqa: BLE001 - telemetry is best effort
            return _empty_telemetry(), 0
        _, stdout, _ = _exec_result_parts(result)
        text = (stdout or "").strip()
        if not text:
            return _empty_telemetry(), 0
        try:
            meta = json.loads(text)
        except json.JSONDecodeError:
            return _empty_telemetry(), 0
        return _meta_telemetry(meta), _cache_token_count(meta)

    async def _container_telemetry_async(
        self, environment: Any, sandbox: str
    ) -> tuple[dict[str, Any], int]:
        try:
            result = await environment.exec(_container_telemetry_script(sandbox))
        except Exception:  # noqa: BLE001 - telemetry is best effort
            return _empty_telemetry(), 0
        _, stdout, _ = _exec_result_parts(result)
        text = (stdout or "").strip()
        if not text:
            return _empty_telemetry(), 0
        try:
            meta = json.loads(text)
        except json.JSONDecodeError:
            return _empty_telemetry(), 0
        return _meta_telemetry(meta), _cache_token_count(meta)

    # -- host execution -----------------------------------------------------

    def _run_on_host(
        self, instruction: str, environment: Any, context: Any
    ) -> dict[str, Any]:
        """Host-side execution: sandboxed ``howl run`` via subprocess.

        ``environment``/``context`` are Harbor's objects; their working
        directory is probed best-effort (see :func:`_resolve_workspace`) and
        the current directory is the fallback.
        """
        workspace = _resolve_workspace(environment, context)
        sandbox = pathlib.Path(tempfile.mkdtemp(prefix=SANDBOX_PREFIX))

        outcome = _new_outcome()
        try:
            env = _isolated_env(sandbox, extra_env=self.extra_env)
            prompt_file = sandbox / "instruction.md"
            prompt_file.write_text(instruction or "", encoding="utf-8", newline="\n")
            cmd_prefix = (
                [self.howl_cmd]
                if isinstance(self.howl_cmd, str)
                else list(self.howl_cmd)
            )
            cmd = [
                *cmd_prefix,
                "run",
                "--model",
                self.model,
                "--cwd",
                str(workspace),
                "--effort",
                self.effort,
                "--permission-mode",
                self.permission_mode,
                "--task-file",
                str(prompt_file),
            ]

            start = time.monotonic()
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(workspace),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=self.timeout_s,
                    encoding="utf-8",
                    errors="replace",
                )
            except FileNotFoundError:
                outcome["exit_code"] = 127
                outcome["error"] = (
                    f"howl executable not found ({cmd[0]}); "
                    "install WolfePack in the Harbor environment."
                )
            except subprocess.TimeoutExpired as exc:
                outcome["exit_code"] = 124
                outcome["error"] = f"howl run timed out after {self.timeout_s}s."
                outcome["stdout"] = _as_text(exc.stdout)
                outcome["stderr"] = _as_text(exc.stderr)
            else:
                outcome["exit_code"] = proc.returncode
                outcome["stdout"] = proc.stdout or ""
                outcome["stderr"] = proc.stderr or ""
            finally:
                outcome["duration_s"] = round(time.monotonic() - start, 3)

            # Telemetry must be read before the sandbox is removed.
            outcome.update(_extract_meta_telemetry(sandbox))
        finally:
            shutil.rmtree(str(sandbox), ignore_errors=True)

        return outcome


def _new_outcome() -> dict[str, Any]:
    """The outcome dict shape every execution path returns."""
    return {
        "exit_code": None,
        "stdout": "",
        "stderr": "",
        "duration_s": 0.0,
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_tokens": 0,
        "cost_usd": 0.0,
        "resolved_model": None,
        "error": None,
        # Local-first -> cloud escalation (see HowlHarborAgent).
        "phases": [],
        "escalated": False,
        "escalation_reason": None,
        "final_phase": None,
    }


def _utc_now() -> str:
    """ISO-8601 UTC timestamp used to window Phase 2 costs against CCR logs."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _classify_phase_status(
    exit_code: int | None, meta: Mapping[str, Any] | None
) -> str:
    """Turn one phase's exit code and meta into a status.

    A ``timeout`` kill (``124``/``137``/``143``) wins over everything, then
    howl's own ``meta.status``, then the exit code. A phase with no status
    field and exit code 0 is ``done`` - the shape single-phase callers see.
    """
    if exit_code in (124, 137, 143):
        return "timeout"
    if isinstance(meta, Mapping):
        status = meta.get("status")
        if status in ("done", "blocked", "partial", "failed"):
            return str(status)
    if exit_code == 0:
        return "done"
    return "failed"


def _blocker_summary(meta: Mapping[str, Any] | None) -> str | None:
    """Howl's own blocker/wrap-up text, when the run recorded one."""
    if not isinstance(meta, Mapping):
        return None
    for key in ("blocker_summary", "blocker", "wrap_up", "summary"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, Mapping):
            text = value.get("summary") or value.get("reason")
            if isinstance(text, str) and text.strip():
                return text.strip()
    return None


def _build_escalation_prompt(
    instruction: str,
    phase1_record: Mapping[str, Any],
    phase1_stdout: str,
    workspace_snapshot: str,
) -> str:
    """The handoff brief Phase 2 receives when Phase 1 did not finish.

    It carries what Phase 1 was trying to do, why it stopped, what it already
    changed on disk and the original instruction in full, so the cloud model
    continues rather than restarting from scratch.
    """
    status = str(phase1_record.get("status") or "unknown")
    turns = _as_int(phase1_record.get("turns"))
    duration = phase1_record.get("duration_s")
    blocker = phase1_record.get("blocker_summary")
    model = phase1_record.get("model")
    tail = (phase1_stdout or "").strip()[-_ESCALATION_OUTPUT_TAIL_CHARS:]
    snapshot = (workspace_snapshot or "").strip()[:_ESCALATION_SNAPSHOT_CHARS]

    lines = [
        "# Continuation brief: Phase 1 (local model) did not finish this task",
        "",
        f"Phase 1 model: {model}",
        f"Phase 1 status: {status}",
        f"Phase 1 turns: {turns}",
        f"Phase 1 duration: {duration}s",
    ]
    if blocker:
        lines.append(f"Phase 1 blocker summary: {blocker}")
    lines.extend(
        [
            "",
            "## What Phase 1 already changed on disk",
            "Partial work from Phase 1 is ALREADY on disk in the current working",
            "directory. Inspect it first (read the files, run `git status` / `git diff`)",
            "and continue from there. Do not discard it and start over unless it is",
            "clearly wrong - fixing what exists is faster and cheaper than a rewrite.",
            "",
        ]
    )
    if snapshot:
        lines.extend(["### Workspace snapshot", "```", snapshot, "```", ""])
    lines.extend(
        [
            "## Tail of Phase 1's output",
            "```",
            tail or "(no output captured)",
            "```",
            "",
            "## Your job",
            "1. Inspect the partial changes already on disk.",
            "2. Fix the remaining gaps and the blocker described above.",
            "3. Verify thoroughly - run the task's own tests or checks if it has any.",
            "",
            "## Original task instruction",
            "```",
            (instruction or "").strip(),
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def _combine_phase_telemetry(
    phases: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Sum every phase's telemetry; the last phase decides model and exit code."""
    totals: dict[str, Any] = {
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_tokens": 0,
        "cost_usd": 0.0,
        "duration_s": 0.0,
        "resolved_model": None,
        "exit_code": None,
        "escalated": False,
        "escalation_reason": None,
        "final_phase": None,
    }
    if not phases:
        return totals
    duration = 0.0
    for phase in phases:
        totals["turns"] += _as_int(phase.get("turns"))
        totals["input_tokens"] += _as_int(phase.get("input_tokens"))
        totals["output_tokens"] += _as_int(phase.get("output_tokens"))
        totals["cache_tokens"] += _as_int(phase.get("cache_tokens"))
        totals["cost_usd"] += float(phase.get("cost_usd") or 0.0)
        duration += float(phase.get("duration_s") or 0.0)
    last = phases[-1]
    totals["duration_s"] = round(duration, 3)
    totals["cost_usd"] = round(float(totals["cost_usd"]), 6)
    totals["resolved_model"] = last.get("resolved_model")
    totals["exit_code"] = last.get("exit_code")
    totals["final_phase"] = last.get("phase")
    escalated = [phase for phase in phases if phase.get("phase") == "escalated"]
    totals["escalated"] = bool(escalated)
    if escalated:
        totals["escalation_reason"] = phases[0].get("status")
    return totals


def _phase_log_payload(outcome: Mapping[str, Any]) -> dict[str, Any]:
    """The ``howl_phases.json`` body: per-phase records plus the combined totals."""
    phases = [dict(phase) for phase in outcome.get("phases") or []]
    return {
        "escalated": bool(outcome.get("escalated")),
        "escalation_reason": outcome.get("escalation_reason"),
        "final_phase": outcome.get("final_phase"),
        "resolved_model": outcome.get("resolved_model"),
        "exit_code": outcome.get("exit_code"),
        "error": outcome.get("error"),
        "combined": {
            "turns": _as_int(outcome.get("turns")),
            "input_tokens": _as_int(outcome.get("input_tokens")),
            "output_tokens": _as_int(outcome.get("output_tokens")),
            "cache_tokens": _as_int(outcome.get("cache_tokens")),
            "cost_usd": float(outcome.get("cost_usd") or 0.0),
            "duration_s": float(outcome.get("duration_s") or 0.0),
        },
        "phases": phases,
    }


def _container_run_script(
    *,
    sandbox: str,
    remote_wolfepack_dir: str,
    remote_howl: str,
    model: str,
    effort: str,
    permission_mode: str,
    task_file: str,
    basalt_url: str | None,
    extra_env: Mapping[str, str] | None,
    run_id: str | None = None,
    max_turns: int | None = None,
    phase_timeout_s: int | None = None,
    anthropic_base_url: str | None = None,
    direct_anthropic: bool = False,
    extra_allowed_tools: Sequence[str] | None = None,
) -> str:
    """POSIX-sh script that runs one howl task inside the container sandbox.

    Standing Rule #7: every state dir lives under the throwaway sandbox,
    every ``WOLFEDEN_*`` variable is unset, and ``WOLFEPACK_BENCHMARK_MODE=1``
    marks the run. The staged bundle is copied into ``$CLAUDE_HOME`` when it
    exists. The script's exit status is howl's (it is the last command).

    ``run_id`` names the run so a later phase can read exactly its own
    ``<run_id>.meta.json``; ``phase_timeout_s`` bounds the phase with
    ``timeout(1)`` when the image has it, so a hung local phase still hands
    over to Phase 2. ``direct_anthropic`` points howl at an
    ``ANTHROPIC_BASE_URL`` (the CCR relay) with a dummy, non-secret key.
    """
    q = shlex.quote
    wolfepack = remote_wolfepack_dir.rstrip("/") or "/"
    lines: list[str] = []
    # Harbor's extra_env first, so the isolation settings below always win.
    if extra_env:
        for key in sorted(extra_env):
            lines.append(f"export {key}={q(str(extra_env[key]))}")
    lines.extend([
        'export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"',
        f"SANDBOX={q(sandbox)}",
        'export CLAUDE_HOME="$SANDBOX/.claude"',
        'export CLAUDE_CONFIG_DIR="$SANDBOX/.claude"',
        'export WOLFE_DIR="$SANDBOX/.wolfepack"',
        'export RUNS_DIR="$SANDBOX/runs"',
        'export WOLFEPACK_RUNS_DIR="$SANDBOX/runs"',
        'export WOLFEPACK_PROJECTS_DIR="$SANDBOX/.wolfepack/projects"',
        'export WOLFEPACK_MEMORY_DIR="$SANDBOX/.wolfepack/memory"',
        'export WOLFE_PACK_REPO="$SANDBOX"',
        "export WOLFEPACK_BENCHMARK_MODE=1",
    ])
    if basalt_url:
        lines.append(f"export WOLFEPACK_BASALT_URL={q(basalt_url)}")
        lines.append(f"export BASALT_URL={q(basalt_url)}")
    if direct_anthropic and anthropic_base_url:
        lines.extend([
            "export HOWL_DIRECT_ANTHROPIC=1",
            "export HOWL_ALLOW_SESSION_PERSISTENCE=1",
            f"export ANTHROPIC_BASE_URL={q(anthropic_base_url)}",
            # Dummy placeholder: the real token is injected host-side by the
            # relay, so no secret ever reaches the container.
            "export ANTHROPIC_API_KEY=howl-direct-local",
            "export CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1",
            "export CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT=1",
        ])
    lines.append(
        "for v in $(env | grep '^WOLFEDEN_' | cut -d= -f1); do unset \"$v\"; done"
    )
    lines.append(
        'mkdir -p "$CLAUDE_HOME/rules" "$CLAUDE_HOME/skills" "$RUNS_DIR" '
        '"$SANDBOX/packages/wolfeden"'
    )
    lines.append('touch "$SANDBOX/CLAUDE.md" "$SANDBOX/packages/wolfeden/server.py"')
    rules_dir = f"{wolfepack}/rules"
    skills_dir = f"{wolfepack}/skills"
    lines.append(
        f'if [ -d {q(rules_dir)} ]; then cp -r {q(rules_dir)}/. "$CLAUDE_HOME/rules/"; fi'
    )
    lines.append(
        f'if [ -d {q(skills_dir)} ]; then cp -r {q(skills_dir)}/. "$CLAUDE_HOME/skills/"; fi'
    )

    command = (
        f"{q(remote_howl)} run --model {q(model)} --effort {q(effort)} "
        f"--permission-mode {q(permission_mode)}"
    )
    if run_id:
        command += f" --run-id {q(run_id)}"
    if max_turns is not None and max_turns > 0:
        command += f" --max-turns {int(max_turns)}"
    tools = [str(tool) for tool in (extra_allowed_tools or []) if str(tool).strip()]
    if tools:
        command += f" --extra-allowed-tools {q(','.join(tools))}"
    command += f" --task-file {q(task_file)}"

    if phase_timeout_s is not None and phase_timeout_s > 0:
        lines.append(
            "if command -v timeout >/dev/null 2>&1; then "
            f"timeout --signal=TERM --kill-after=15 {int(phase_timeout_s)} {command}; "
            f"else {command}; fi"
        )
    else:
        lines.append(command)
    return "\n".join(lines) + "\n"


def _container_telemetry_script(sandbox: str) -> str:
    """Print the newest ``*.meta.json`` howl left in the sandbox runs dirs."""
    root = sandbox.rstrip("/")
    runs = shlex.quote(f"{root}/runs")
    pkg_runs = shlex.quote(f"{root}/packages/packrun/runs")
    return (
        f"f=$(ls -t {runs}/*.meta.json {pkg_runs}/*.meta.json 2>/dev/null | head -n 1); "
        'if [ -n "$f" ]; then cat "$f"; fi'
    )


def _container_phase_meta_script(sandbox: str, run_id: str) -> str:
    """Print one phase's own meta, falling back to the newest one present."""
    root = sandbox.rstrip("/")
    q = shlex.quote
    runs = q(f"{root}/runs")
    pkg_runs = q(f"{root}/packages/packrun/runs")
    wanted = q(f"{run_id}.meta.json")
    return (
        f"f=$(ls -t {runs}/{wanted} {pkg_runs}/{wanted} 2>/dev/null | head -n 1); "
        f"if [ -z \"$f\" ]; then "
        f"f=$(ls -t {runs}/*.meta.json {pkg_runs}/*.meta.json 2>/dev/null | head -n 1); fi; "
        'if [ -n "$f" ]; then cat "$f"; fi'
    )


def _workspace_snapshot_script(sandbox: str) -> str:
    """List what Phase 1 changed in the task working directory for escalation."""
    del sandbox  # exec already runs in the container's task WORKDIR
    return "pwd && (git status --short 2>/dev/null || ls -la | head -n 40)"


def _parse_meta_text(text: str) -> dict[str, Any] | None:
    stripped = (text or "").strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_phase_meta(
    environment: Any, sandbox: str, run_id: str
) -> dict[str, Any] | None:
    """Read one phase's meta.json from the container (``None`` when absent)."""
    try:
        result = environment.exec(_container_phase_meta_script(sandbox, run_id))
    except Exception:  # noqa: BLE001 - telemetry is best effort
        return None
    _, stdout, _ = _exec_result_parts(result)
    return _parse_meta_text(stdout)


async def _read_phase_meta_async(
    environment: Any, sandbox: str, run_id: str
) -> dict[str, Any] | None:
    try:
        result = await environment.exec(_container_phase_meta_script(sandbox, run_id))
    except Exception:  # noqa: BLE001 - telemetry is best effort
        return None
    _, stdout, _ = _exec_result_parts(result)
    return _parse_meta_text(stdout)


def _populate_context(
    context: Any, outcome: Mapping[str, Any], cache_tokens: int
) -> None:
    """Fill Harbor's context object with the run telemetry (best effort)."""
    if context is None:
        return
    metadata = {
        "resolved_model": outcome.get("resolved_model"),
        "turns": outcome.get("turns"),
        "duration_s": outcome.get("duration_s"),
        "exit_code": outcome.get("exit_code"),
        "escalated": bool(outcome.get("escalated")),
        "escalation_reason": outcome.get("escalation_reason"),
        "final_phase": outcome.get("final_phase"),
        "cache_tokens": cache_tokens,
        "phases": [dict(phase) for phase in outcome.get("phases") or []],
    }
    values = {
        "n_input_tokens": outcome.get("input_tokens", 0),
        "n_output_tokens": outcome.get("output_tokens", 0),
        "n_cache_tokens": cache_tokens,
        "cost_usd": outcome.get("cost_usd", 0.0),
        "metadata": metadata,
    }
    for key, value in values.items():
        try:
            setattr(context, key, value)
        except (AttributeError, TypeError):
            try:
                context[key] = value
            except Exception:  # noqa: BLE001 - context shape is Harbor's; never fail the run
                pass


def _resolve_workspace(environment: Any, context: Any) -> pathlib.Path:
    """Best-effort working directory for the task, from Harbor's objects."""
    for obj in (environment, context):
        if obj is None:
            continue
        for attr in ("cwd", "workdir", "working_dir", "task_dir"):
            value = getattr(obj, attr, None)
            if not value:
                continue
            path = pathlib.Path(str(value))
            if path.is_dir():
                return path
    return pathlib.Path.cwd()


def _isolated_env(
    sandbox_root: pathlib.Path | str,
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Sandboxed environment for one Harbor task.

    Mirrors ``benchmarks/coder_eval/howl_adapter.build_isolated_env`` (kept
    self-contained so this module loads however Harbor resolves the import
    path): all state dirs inside the sandbox, ``WOLFEPACK_BENCHMARK_MODE=1``,
    every ``WOLFEDEN_*`` variable removed (Standing Rule #7 - benchmark runs
    must never post sidebar previews, wake parents or hit live APIs), and
    ``WOLFE_PACK_REPO`` pinned with the marker stubs howl's repo-root
    discovery expects so run logs never land in a live checkout.
    """
    root = pathlib.Path(sandbox_root)
    env: dict[str, str] = dict(base_env) if base_env is not None else dict(os.environ)

    # Harbor's extra_env first; the isolation settings below always win.
    if extra_env:
        for key, value in extra_env.items():
            env[str(key)] = str(value)

    env["CLAUDE_HOME"] = str(root / ".claude")
    env["WOLFE_DIR"] = str(root / ".wolfepack")
    env["RUNS_DIR"] = str(root / "runs")
    env["WOLFEPACK_RUNS_DIR"] = str(root / "runs")
    env["WOLFEPACK_PROJECTS_DIR"] = str(root / ".wolfepack" / "projects")
    env["WOLFEPACK_MEMORY_DIR"] = str(root / ".wolfepack" / "memory")
    env["WOLFEPACK_BENCHMARK_MODE"] = "1"
    # Standing Rule #7: strip every WOLFEDEN_* variable, whatever its name.
    for key in [name for name in env if name.startswith("WOLFEDEN_")]:
        env.pop(key, None)
    env["WOLFE_PACK_REPO"] = str(root)

    for directory in (root / ".claude", root / ".wolfepack" / "projects", root / "runs"):
        directory.mkdir(parents=True, exist_ok=True)

    claude_md = root / "CLAUDE.md"
    if not claude_md.exists():
        claude_md.write_text(
            "# Benchmark sandbox stub\n\n"
            "Created by benchmarks/frontier_harness/howl_harbor_agent.py so\n"
            "`howl run` resolves its run-log directory inside the sandbox.\n",
            encoding="utf-8",
            newline="\n",
        )
    marker_dir = root / "packages" / "wolfeden"
    marker_dir.mkdir(parents=True, exist_ok=True)
    server_stub = marker_dir / "server.py"
    if not server_stub.exists():
        server_stub.write_text(
            "# Benchmark sandbox stub: see CLAUDE.md in the sandbox root.\n",
            encoding="utf-8",
            newline="\n",
        )
    return env


def _as_text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


def _empty_telemetry() -> dict[str, Any]:
    return {
        "turns": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "resolved_model": None,
    }


def _meta_telemetry(meta: Any) -> dict[str, Any]:
    """Project one parsed meta.json dict onto the telemetry outcome fields."""
    telemetry = _empty_telemetry()
    if not isinstance(meta, dict):
        return telemetry
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    nested = usage.get("usage") if isinstance(usage.get("usage"), dict) else {}
    telemetry["turns"] = _as_int(usage.get("num_turns"))
    telemetry["input_tokens"] = _as_int(nested.get("input_tokens"))
    telemetry["output_tokens"] = _as_int(nested.get("output_tokens"))
    cost = usage.get("total_cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        telemetry["cost_usd"] = float(cost)
    telemetry["resolved_model"] = meta.get("resolved_model") or meta.get("model")
    model = (telemetry["resolved_model"] or "").strip().lower()
    if model in ("local-basalt", "local-vllm") or model.startswith(("basalt/", "vllm/")):
        telemetry["cost_usd"] = 0.0
    return telemetry


def _cache_token_count(meta: Any) -> int:
    """Prompt-cache tokens (read + creation) from one parsed meta.json dict."""
    if not isinstance(meta, dict):
        return 0
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    total = 0
    for source in (usage, usage.get("usage")):
        if isinstance(source, dict):
            for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
                total += _as_int(source.get(key))
    return total


def _extract_meta_telemetry(sandbox: pathlib.Path) -> dict[str, Any]:
    """Read the newest run log howl left in the sandbox (meta.json only).

    Harbor tasks run as a single howl invocation, so ``meta.json`` already
    carries the final accumulated usage; the result-event summation across
    resume invocations lives in the coder_eval adapter, which this module
    deliberately does not import (it must load however Harbor resolves the
    import path). Local models always report ``cost_usd`` of 0.0.
    """
    candidates = (
        sandbox / "runs",
        sandbox / ".claude" / "packrun-runs",
        sandbox / "packages" / "packrun" / "runs",
    )
    runs_dir = next(
        (c for c in candidates if c.is_dir() and next(c.glob("*.meta.json"), None)),
        candidates[0],
    )
    if not runs_dir.is_dir():
        return _empty_telemetry()
    meta_paths = sorted(
        runs_dir.glob("*.meta.json"), key=lambda p: (p.stat().st_mtime, p.name)
    )
    if not meta_paths:
        return _empty_telemetry()
    try:
        meta = json.loads(meta_paths[-1].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return _empty_telemetry()
    return _meta_telemetry(meta)


# ---------------------------------------------------------------------------
# Exact OpenRouter cost reconciliation (CCR usage.sqlite)
# ---------------------------------------------------------------------------

def default_ccr_usage_db() -> pathlib.Path:
    """CCR's usage log: ``%APPDATA%`` on Windows, ``~/.claude-code-router`` elsewhere."""
    appdata = (os.environ.get("APPDATA") or "").strip()
    if os.name == "nt" and appdata:
        return pathlib.Path(appdata) / "claude-code-router" / "usage.sqlite"
    return pathlib.Path.home() / ".claude-code-router" / "usage.sqlite"


def _open_usage_db(db_path: pathlib.Path) -> sqlite3.Connection:
    """Open the usage DB read-only, falling back to a plain connect."""
    uri = f"file:{db_path.as_posix()}?mode=ro"
    try:
        return sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error:
        return sqlite3.connect(str(db_path), timeout=5)


def get_ccr_usage_watermark(db_path: pathlib.Path | str | None = None) -> int:
    """The highest ``usage_events.id`` seen so far (``0`` when unavailable).

    The watermark is taken before a batch and again after, so the OpenRouter
    events a batch caused can be reconciled exactly rather than estimated.
    """
    path = pathlib.Path(db_path) if db_path is not None else default_ccr_usage_db()
    if not path.is_file():
        return 0
    connection: sqlite3.Connection | None = None
    try:
        connection = _open_usage_db(path)
        cursor = connection.execute("SELECT COALESCE(MAX(id), 0) FROM usage_events")
        row = cursor.fetchone()
        return _as_int(row[0]) if row else 0
    except sqlite3.Error:
        return 0
    finally:
        if connection is not None:
            with contextlib.suppress(sqlite3.Error):
                connection.close()


def _fallback_event_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    pricing: Mapping[str, Mapping[str, float]],
) -> float:
    """Estimate one event's cost from the configured per-million prices."""
    table = pricing.get(model)
    if table is None:
        lowered = (model or "").lower()
        for key, candidate in pricing.items():
            if key.lower() in lowered or lowered.endswith(key.lower()):
                table = candidate
                break
    if not table:
        return 0.0
    billable_input = max(input_tokens - cache_read_tokens, 0)
    return (
        billable_input * float(table.get("input_per_m", 0.0))
        + cache_read_tokens * float(table.get("cache_read_per_m", 0.0))
        + output_tokens * float(table.get("output_per_m", 0.0))
    ) / 1_000_000.0


def reconcile_ccr_openrouter_costs(
    db_path: pathlib.Path | str | None = None,
    *,
    since_id: int = 0,
    until_id: int | None = None,
    model_filter: str | None = None,
    fallback_pricing: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, Any]:
    """Read CCR's log and total the OpenRouter spend since ``since_id``.

    Prefers the cost CCR recorded; only events with no cost of their own are
    priced from ``fallback_pricing`` (default :data:`DEFAULT_OPENROUTER_PRICING`).
    Failed and non-OpenRouter requests are excluded. Never raises.
    """
    path = pathlib.Path(db_path) if db_path is not None else default_ccr_usage_db()
    pricing = fallback_pricing or DEFAULT_OPENROUTER_PRICING
    result: dict[str, Any] = {
        "ok": False,
        "db_path": str(path),
        "since_id": int(since_id),
        "max_id": int(since_id),
        "requests": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "total_cost_usd": 0.0,
        "events": [],
        "error": None,
    }
    if not path.is_file():
        result["error"] = f"CCR usage database not found: {path}"
        return result

    connection: sqlite3.Connection | None = None
    try:
        connection = _open_usage_db(path)
        connection.row_factory = sqlite3.Row
        cols = {
            str(r[1]).lower()
            for r in connection.execute("PRAGMA table_info(usage_events)").fetchall()
        }
        ts_col = "created_at" if "created_at" in cols else ("timestamp" if "timestamp" in cols else "''")
        query = (
            f"SELECT id, {ts_col} AS ts, model, provider, status_code, "
            "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd "
            "FROM usage_events WHERE id > ? AND LOWER(provider) = 'openrouter' "
            "AND status_code BETWEEN 200 AND 299"
        )
        params: list[Any] = [int(since_id)]
        if until_id is not None:
            query += " AND id <= ?"
            params.append(int(until_id))
        query += " ORDER BY id"
        for row in connection.execute(query, params):
            model = str(row["model"] or "")
            if model_filter and model_filter.lower() not in model.lower():
                continue
            input_tokens = _as_int(row["input_tokens"])
            output_tokens = _as_int(row["output_tokens"])
            cache_read = _as_int(row["cache_read_tokens"])
            cache_write = _as_int(row["cache_write_tokens"])
            raw_cost = row["cost_usd"]
            if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
                cost = float(raw_cost) if float(raw_cost) >= 0 else 0.0
                estimated = False
            else:
                cost = _fallback_event_cost(
                    model, input_tokens, output_tokens, cache_read, pricing
                )
                estimated = True
            ts_str = str(row["ts"] or "")
            result["requests"] += 1
            result["input_tokens"] += input_tokens
            result["output_tokens"] += output_tokens
            result["cache_read_tokens"] += cache_read
            result["cache_write_tokens"] += cache_write
            result["total_cost_usd"] += cost
            result["max_id"] = max(int(result["max_id"]), _as_int(row["id"]))
            result["events"].append(
                {
                    "id": _as_int(row["id"]),
                    "timestamp": ts_str,
                    "created_at": ts_str,
                    "model": model,
                    "status_code": _as_int(row["status_code"]),
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cache_read_tokens": cache_read,
                    "cache_write_tokens": cache_write,
                    "cost_usd": round(cost, 8),
                    "cost_estimated": estimated,
                }
            )
        result["total_cost_usd"] = round(float(result["total_cost_usd"]), 6)
        result["ok"] = True
    except sqlite3.Error as exc:
        result["error"] = f"reading the CCR usage database failed: {exc}"
    finally:
        if connection is not None:
            with contextlib.suppress(sqlite3.Error):
                connection.close()
    return result


def _parse_utc(text: Any) -> float | None:
    """Parse the ISO-8601 timestamps CCR records into epoch seconds."""
    if not isinstance(text, str) or not text.strip():
        return None
    cleaned = text.strip().replace("Z", "+0000").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = time.strptime(cleaned, fmt)
        except ValueError:
            continue
        # time.mktime reads local time; calendar-free UTC conversion:
        return _timegm(parsed)
    return None


def _timegm(parsed: time.struct_time) -> float:
    """UTC ``struct_time`` -> epoch seconds, without importing ``calendar``."""
    days = parsed.tm_yday - 1
    years = parsed.tm_year - 1970
    leap_days = sum(
        1
        for year in range(1970, parsed.tm_year)
        if (year % 4 == 0 and year % 100 != 0) or year % 400 == 0
    )
    return float(
        (years * 365 + leap_days + days) * 86400
        + parsed.tm_hour * 3600
        + parsed.tm_min * 60
        + parsed.tm_sec
    )


def attribute_trial_costs(
    trials: Sequence[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
) -> dict[str, float]:
    """Split reconciled OpenRouter events across the escalated trials.

    Each event is matched to the trials whose Phase 2 window (with a +/- 2s
    tolerance) contains it. An event inside several windows is split in
    proportion to those trials' Phase 2 tokens, so the attributed costs always
    add up to the exact reconciled total.
    """
    tolerance = 2.0
    windows: list[tuple[str, float, float, int]] = []
    for index, trial in enumerate(trials):
        if not trial.get("escalated"):
            continue
        started = _parse_utc(trial.get("escalation_started_at_utc"))
        finished = _parse_utc(trial.get("escalation_finished_at_utc"))
        if started is None or finished is None:
            continue
        if finished < started:
            started, finished = finished, started
        tokens = _as_int(trial.get("escalation_tokens"))
        key = str(trial.get("task_name") or trial.get("trial_dir") or index)
        windows.append((key, started - tolerance, finished + tolerance, tokens))

    attributed: dict[str, float] = {key: 0.0 for key, _, _, _ in windows}
    for event in events:
        cost = float(event.get("cost_usd") or 0.0)
        if cost <= 0:
            continue
        at = _parse_utc(event.get("timestamp"))
        if at is None:
            continue
        matches = [
            (key, tokens)
            for key, started, finished, tokens in windows
            if started <= at <= finished
        ]
        if not matches:
            continue
        total_tokens = sum(tokens for _, tokens in matches)
        if total_tokens <= 0:
            share = cost / len(matches)
            for key, _ in matches:
                attributed[key] += share
        else:
            for key, tokens in matches:
                attributed[key] += cost * (tokens / total_tokens)
    return {key: round(value, 6) for key, value in attributed.items()}


# ---------------------------------------------------------------------------
# Resumable ``--full`` suite runner
# ---------------------------------------------------------------------------

def discover_dataset_tasks(
    dataset: str,
    *,
    harbor_python: str | None = None,
    cache_dir: pathlib.Path | None = None,
) -> list[str]:
    """Best-effort task-id discovery for a whole-dataset run.

    Harbor caches dataset manifests under ``~/.cache/harbor``; when one is
    found the ids come from there, otherwise the ids are read through a small
    Harbor python helper when ``harbor_python`` names an interpreter. Returns
    a sorted list and never raises: an empty list means "let Harbor decide".
    """
    ids: set[str] = set()
    root = pathlib.Path(cache_dir) if cache_dir is not None else pathlib.Path.home() / ".cache" / "harbor"
    dataset_key = dataset.replace("/", "__")
    if root.is_dir():
        for candidate in sorted(root.rglob("*.json")):
            if dataset_key not in candidate.as_posix() and dataset.split("/")[-1] not in candidate.name:
                continue
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            ids.update(_collect_task_names(payload))
        tb_dir = root / "tasks" / "packages" / "terminal-bench"
        if not ids and tb_dir.is_dir():
            for child in sorted(tb_dir.iterdir(), key=lambda p: p.name):
                if child.is_dir():
                    ids.add(f"terminal-bench/{child.name}")
    if ids:
        return sorted(ids)

    if harbor_python:
        helper = (
            "import json, sys\n"
            "try:\n"
            "    from harbor.datasets import load_dataset\n"
            "except Exception:\n"
            "    print('[]'); sys.exit(0)\n"
            "try:\n"
            "    tasks = load_dataset(sys.argv[1])\n"
            "except Exception:\n"
            "    print('[]'); sys.exit(0)\n"
            "names = [getattr(t, 'name', None) or getattr(t, 'task_name', None) or str(t)\n"
            "         for t in tasks]\n"
            "print(json.dumps(sorted({n for n in names if n})))\n"
        )
        try:
            proc = subprocess.run(
                [harbor_python, "-I", "-c", helper, dataset],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if proc.returncode == 0:
            try:
                payload = json.loads((proc.stdout or "").strip() or "[]")
            except json.JSONDecodeError:
                payload = []
            if isinstance(payload, list):
                ids.update(str(item) for item in payload if str(item).strip())
    return sorted(ids)


def _collect_task_names(payload: Any) -> set[str]:
    """Pull ``terminal-bench/<name>`` ids out of an arbitrary dataset manifest."""
    found: set[str] = set()
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            if key in ("task_name", "name", "task_id", "id") and isinstance(value, str):
                if value.startswith("terminal-bench/"):
                    found.add(value)
            else:
                found.update(_collect_task_names(value))
    elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
        for item in payload:
            found.update(_collect_task_names(item))
    return found


def load_checkpoint(checkpoint_path: pathlib.Path) -> dict[str, Any]:
    """Read a runner checkpoint; a missing or unreadable file starts fresh."""
    empty = {"completed_tasks": {}, "batches": [], "updated_at_utc": None}
    try:
        if not pathlib.Path(checkpoint_path).is_file():
            return empty
        payload = json.loads(pathlib.Path(checkpoint_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(payload, dict):
        return empty
    completed = payload.get("completed_tasks")
    if not isinstance(completed, dict):
        payload["completed_tasks"] = {}
    if not isinstance(payload.get("batches"), list):
        payload["batches"] = []
    return payload


def save_checkpoint(checkpoint_path: pathlib.Path, data: Mapping[str, Any]) -> None:
    """Write the checkpoint atomically, so a killed run never truncates it."""
    target = pathlib.Path(checkpoint_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    body = dict(data)
    body["updated_at_utc"] = _utc_now()
    temporary = target.with_name(target.name + f".tmp-{os.getpid()}")
    temporary.write_text(
        json.dumps(body, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(str(temporary), str(target))


def parse_harbor_job_trials(job_dir: pathlib.Path) -> list[dict[str, Any]]:
    """Collect one entry per Harbor trial under ``job_dir``.

    Reads each trial's ``result.json`` plus the agent's own
    ``howl_phases.json`` when the run wrote one, so a resumed suite can report
    reward, escalation and the exact per-phase token/cost split together.
    """
    root = pathlib.Path(job_dir)
    trials: list[dict[str, Any]] = []
    if not root.is_dir():
        return trials
    for result_path in sorted(root.rglob("result.json")):
        trial_dir = result_path.parent
        try:
            payload = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        if not isinstance(payload, Mapping):
            payload = {}
        # Harbor writes a job-level result.json (containing "stats" / "job_name"
        # and no "task_name" / "trial_name") in the parent directory of trial
        # subdirectories. Skip job summaries so only real trials are returned.
        if (
            not payload.get("task_name")
            and not payload.get("trial_name")
            and not payload.get("task_id")
            and ("stats" in payload or "job_name" in payload or "n_total_trials" in payload)
        ):
            continue
        if any((child / "result.json").is_file() for child in trial_dir.iterdir() if child.is_dir()):
            continue
        reward = payload.get("reward")
        if reward is None and isinstance(payload.get("verifier_result"), Mapping):
            rewards = payload["verifier_result"].get("rewards")
            if isinstance(rewards, Mapping):
                reward = rewards.get("reward")
        reward_value = float(reward) if isinstance(reward, (int, float)) and not isinstance(reward, bool) else None
        phases_payload: Mapping[str, Any] = {}
        phase_log = _find_phase_log(trial_dir)
        if phase_log is not None:
            try:
                loaded = json.loads(phase_log.read_text(encoding="utf-8"))
                if isinstance(loaded, Mapping):
                    phases_payload = loaded
            except (OSError, json.JSONDecodeError):
                phases_payload = {}
        elif isinstance(payload.get("agent_result"), Mapping):
            agent_meta = payload["agent_result"].get("metadata")
            if isinstance(agent_meta, Mapping) and isinstance(agent_meta.get("phases"), list):
                phases_payload = {
                    "escalated": agent_meta.get("escalated"),
                    "escalation_reason": agent_meta.get("escalation_reason"),
                    "final_phase": agent_meta.get("final_phase"),
                    "phases": agent_meta.get("phases"),
                    "combined": {
                        "turns": agent_meta.get("turns"),
                        "duration_s": agent_meta.get("duration_s"),
                        "input_tokens": payload["agent_result"].get("n_input_tokens"),
                        "output_tokens": payload["agent_result"].get("n_output_tokens"),
                        "cache_tokens": payload["agent_result"].get("n_cache_tokens"),
                        "cost_usd": payload["agent_result"].get("cost_usd"),
                    },
                }
        combined = phases_payload.get("combined")
        combined = combined if isinstance(combined, Mapping) else {}
        phases = phases_payload.get("phases")
        phases = phases if isinstance(phases, list) else []
        escalation = _escalation_window(phases)
        exc_info = payload.get("exception_info")
        error_val = payload.get("error") or payload.get("exception")
        if not error_val and isinstance(exc_info, Mapping):
            error_val = exc_info.get("exception_type") or exc_info.get("exception_message")
        trials.append(
            {
                "task_name": str(
                    payload.get("task_name")
                    or payload.get("task_id")
                    or payload.get("name")
                    or trial_dir.name
                ),
                "reward": reward_value,
                "passed": bool(reward_value is not None and reward_value >= 1.0),
                "duration_s": _as_float(payload.get("duration_s")),
                "agent_duration_s": _as_float(
                    payload.get("agent_duration_s") or combined.get("duration_s")
                ),
                "error": error_val,
                "escalated": bool(phases_payload.get("escalated")),
                "escalation_reason": phases_payload.get("escalation_reason"),
                "final_phase": phases_payload.get("final_phase"),
                "phases": phases,
                "turns": _as_int(combined.get("turns")),
                "input_tokens": _as_int(combined.get("input_tokens")),
                "output_tokens": _as_int(combined.get("output_tokens")),
                "cache_tokens": _as_int(combined.get("cache_tokens")),
                "cost_usd": float(combined.get("cost_usd") or 0.0),
                "trial_dir": str(trial_dir),
                **escalation,
            }
        )
    return trials


def _find_phase_log(trial_dir: pathlib.Path) -> pathlib.Path | None:
    """The ``howl_phases.json`` a trial wrote, wherever Harbor put the logs."""
    for candidate in (
        trial_dir / "howl_phases.json",
        trial_dir / "agent" / "howl_phases.json",
        trial_dir / "logs" / "howl_phases.json",
    ):
        if candidate.is_file():
            return candidate
    return None


def _escalation_window(phases: Sequence[Any]) -> dict[str, Any]:
    """The Phase 2 time window and token count, for cost attribution."""
    for phase in phases:
        if not isinstance(phase, Mapping):
            continue
        if phase.get("phase") != "escalated":
            continue
        return {
            "escalation_started_at_utc": phase.get("started_at_utc"),
            "escalation_finished_at_utc": phase.get("finished_at_utc"),
            "escalation_tokens": _as_int(phase.get("input_tokens"))
            + _as_int(phase.get("output_tokens")),
        }
    return {
        "escalation_started_at_utc": None,
        "escalation_finished_at_utc": None,
        "escalation_tokens": 0,
    }


def _as_float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


_OPENROUTER_MODEL_ALIASES: dict[str, str] = {
    "antigravity-pro": "google/gemini-4-neon",
    "gemini-4-neon": "google/gemini-4-neon",
    "gemini-pro": "google/gemini-4-neon",
    "qwen4": "qwen/qwen4-35b-a3b",
    "deepseek": "deepseek/deepseek-v4.1-flash",
    "glm": "z-ai/glm-5.3-flash",
}


def _openrouter_model_filter(model_name: str | None) -> str | None:
    """Resolve a WolfePack model alias to its CCR OpenRouter model slug."""
    raw = (model_name or "").strip()
    if not raw or _is_local_model(raw):
        return None
    lowered = raw.lower()
    if lowered in _OPENROUTER_MODEL_ALIASES:
        return _OPENROUTER_MODEL_ALIASES[lowered]
    if lowered.startswith("openrouter/"):
        return raw.split("/", 1)[1]
    if "/" in raw:
        return raw
    return None


def relay_agent_env(relay: ManagedHostRelay) -> dict[str, str]:
    """The relay URLs a container needs, as ``--agent-env`` values."""
    values: dict[str, str] = {}
    if relay.basalt_docker_url:
        values["HOWL_BASALT_RELAY_URL"] = relay.basalt_docker_url
    if relay.ccr_docker_url:
        values["HOWL_CCR_RELAY_URL"] = relay.ccr_docker_url
    return values


def run_resumable_harbor_suite(
    *,
    dataset: str,
    task_ids: Sequence[str],
    jobs_dir: pathlib.Path | str,
    model: str = DEFAULT_MODEL,
    escalate_model: str = DEFAULT_ESCALATE_MODEL,
    enable_escalation: bool = True,
    local_timeout_s: int = DEFAULT_LOCAL_TIMEOUT_S,
    local_max_turns: int = DEFAULT_LOCAL_MAX_TURNS,
    escalate_timeout_s: int = DEFAULT_ESCALATE_TIMEOUT_S,
    escalate_max_turns: int = DEFAULT_ESCALATE_MAX_TURNS,
    max_timeout_sec: int = 900,
    concurrency: int = 2,
    batch_size: int = 5,
    retry_failed: bool = False,
    harbor_bin: str = "harbor",
    ccr_usage_db: pathlib.Path | str | None = None,
    extra_harbor_args: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run a dataset in batches, checkpointing after every batch.

    A batch is one ``harbor run`` under a :class:`ManagedHostRelay`, so the
    containers reach Basalt and CCR without any secret entering them. Tasks
    already recorded as passing in ``checkpoint.json`` are skipped, which is
    what makes a killed suite resumable: re-running picks up where it stopped.
    OpenRouter spend is reconciled from CCR's usage log per batch.
    """
    jobs_path = pathlib.Path(jobs_dir)
    jobs_path.mkdir(parents=True, exist_ok=True)
    checkpoint_path = jobs_path / "checkpoint.json"
    checkpoint = load_checkpoint(checkpoint_path)

    completed: dict[str, Any] = checkpoint["completed_tasks"]
    pending: list[str] = []
    for task_id in task_ids:
        entry = completed.get(task_id)
        if entry is None:
            pending.append(task_id)
        elif retry_failed and not entry.get("passed"):
            pending.append(task_id)

    summary: dict[str, Any] = {
        "jobs_dir": str(jobs_path),
        "checkpoint_path": str(checkpoint_path),
        "dataset": dataset,
        "requested_tasks": list(task_ids),
        "skipped_tasks": [tid for tid in task_ids if tid not in pending],
        "pending_tasks": list(pending),
        "batches": [],
        "ccr_usage_db": str(
            pathlib.Path(ccr_usage_db) if ccr_usage_db is not None else default_ccr_usage_db()
        ),
        "openrouter_cost_usd": 0.0,
        "attributed_costs": {},
    }
    if not pending:
        summary["message"] = "every requested task is already complete"
        return summary

    ccr_db = pathlib.Path(ccr_usage_db) if ccr_usage_db is not None else default_ccr_usage_db()
    total_cost = float(checkpoint.get("openrouter_cost_usd") or 0.0)
    all_events: list[dict[str, Any]] = []

    for start in range(0, len(pending), max(1, batch_size)):
        batch = pending[start : start + max(1, batch_size)]
        watermark = get_ccr_usage_watermark(ccr_db)
        relay = ManagedHostRelay(ccr_token_path=None)
        batch_record: dict[str, Any] = {
            "tasks": list(batch),
            "started_at_utc": _utc_now(),
            "finished_at_utc": None,
            "ccr_watermark_before": watermark,
            "ccr_watermark_after": watermark,
            "openrouter_cost_usd": 0.0,
            "exit_code": None,
            "error": None,
        }
        try:
            relay.start()
            effective_escalate_timeout_s = int(escalate_timeout_s)
            if enable_escalation and int(max_timeout_sec) > int(local_timeout_s) + 90:
                headroom_cap = max(60, int(max_timeout_sec) - int(local_timeout_s) - 30)
                effective_escalate_timeout_s = min(effective_escalate_timeout_s, headroom_cap)
            cmd = build_harbor_command(
                model=model,
                dataset=dataset,
                task_ids=batch,
                limit=None,
                full=False,
                output_dir=jobs_path,
                harbor_bin=harbor_bin,
                extra_agent_env={
                    **relay_agent_env(relay),
                    "HOWL_LOCAL_TIMEOUT_S": str(local_timeout_s),
                    "HOWL_LOCAL_MAX_TURNS": str(local_max_turns),
                    "HOWL_ESCALATE_MODEL": escalate_model,
                    "HOWL_ESCALATE_TIMEOUT_S": str(effective_escalate_timeout_s),
                    "HOWL_ESCALATE_MAX_TURNS": str(escalate_max_turns),
                    "HOWL_ENABLE_ESCALATION": "1" if enable_escalation else "0",
                },
                extra_args=[
                    "-n",
                    str(concurrency),
                    *(list(extra_harbor_args) if extra_harbor_args else []),
                ],
            )
            sub_env = dict(os.environ)
            repo_root_str = str(pathlib.Path(__file__).resolve().parents[2])
            existing_pypath = sub_env.get("PYTHONPATH", "")
            sub_env["PYTHONPATH"] = (
                f"{repo_root_str}{os.pathsep}{existing_pypath}"
                if existing_pypath
                else repo_root_str
            )
            waves = max(1, math.ceil(len(batch) / max(1, int(concurrency))))
            batch_timeout = max(int(max_timeout_sec) * waves + 900, 1800)
            try:
                proc = subprocess.run(
                    cmd,
                    env=sub_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=batch_timeout,
                )
                batch_record["exit_code"] = proc.returncode
                batch_record["command"] = cmd
                if proc.returncode != 0:
                    batch_record["error"] = (proc.stderr or "").strip()[-1000:]
            except subprocess.TimeoutExpired:
                batch_record["exit_code"] = 124
                batch_record["error"] = (
                    f"harbor run timed out after {batch_timeout}s"
                )
            except OSError as exc:
                batch_record["exit_code"] = 127
                batch_record["error"] = f"harbor could not run: {exc}"
        finally:
            relay.stop()

        after = get_ccr_usage_watermark(ccr_db)
        batch_record["ccr_watermark_after"] = after
        batch_record["finished_at_utc"] = _utc_now()
        model_filter_hint = _openrouter_model_filter(
            escalate_model if enable_escalation else model
        )
        reconciliation = reconcile_ccr_openrouter_costs(
            ccr_db,
            since_id=watermark,
            until_id=after or None,
            model_filter=model_filter_hint,
        )
        batch_record["openrouter_cost_usd"] = float(
            reconciliation.get("total_cost_usd") or 0.0
        )
        batch_record["openrouter_requests"] = _as_int(reconciliation.get("requests"))
        total_cost += batch_record["openrouter_cost_usd"]
        all_events.extend(reconciliation.get("events") or [])

        trials = parse_harbor_job_trials(jobs_path)
        attributed = attribute_trial_costs(trials, reconciliation.get("events") or [])
        batch_by_suffix = {tid.split("/")[-1]: tid for tid in batch}
        for trial in trials:
            raw_key = str(trial.get("task_name") or "")
            canonical_key = (
                raw_key
                if raw_key in batch
                else batch_by_suffix.get(raw_key.split("/")[-1], raw_key)
            )
            attributed_cost = attributed.get(
                raw_key, attributed.get(canonical_key, 0.0)
            )
            trial["attributed_openrouter_cost_usd"] = attributed_cost
            if canonical_key in batch or canonical_key in completed:
                completed[canonical_key] = {
                    "passed": bool(trial.get("passed")),
                    "reward": trial.get("reward"),
                    "escalated": bool(trial.get("escalated")),
                    "escalation_reason": trial.get("escalation_reason"),
                    "final_phase": trial.get("final_phase"),
                    "turns": trial.get("turns"),
                    "cost_usd": trial.get("cost_usd"),
                    "attributed_openrouter_cost_usd": attributed_cost,
                    "finished_at_utc": batch_record["finished_at_utc"],
                }
        for task_id in batch:
            completed.setdefault(
                task_id,
                {
                    "passed": False,
                    "reward": None,
                    "escalated": False,
                    "cost_usd": None,
                    "finished_at_utc": batch_record["finished_at_utc"],
                },
            )

        checkpoint["completed_tasks"] = completed
        checkpoint.setdefault("batches", []).append(batch_record)
        checkpoint["openrouter_cost_usd"] = round(total_cost, 6)
        save_checkpoint(checkpoint_path, checkpoint)
        summary["batches"].append(batch_record)

    summary["openrouter_cost_usd"] = round(total_cost, 6)
    summary["completed_tasks"] = completed
    summary["trials"] = parse_harbor_job_trials(jobs_path)
    summary["attributed_costs"] = attribute_trial_costs(summary["trials"], all_events)
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Sequence[str] | None = None) -> int:
    """Operator CLI: ``--preflight`` checks the toolchain, ``--print-cmd``
    shows the harbor invocation (pinned subset by default, capped at the
    subset's ``default_limit``). ``--subset`` selects a named section under
    ``subsets:`` in the pinned-subset YAML (e.g. ``tb21``), resolving its
    dataset, task ids and limit unless ``--dataset``/``--limit`` override.
    With no flags it runs the preflight and then prints the command.
    """
    parser = argparse.ArgumentParser(
        prog="howl_harbor_agent",
        description="Harbor agent adapter for WolfePack's howl harness.",
    )
    parser.add_argument(
        "--preflight", action="store_true",
        help="Check harbor + docker availability and exit",
    )
    parser.add_argument(
        "--print-cmd", action="store_true",
        help="Print the harbor run command and exit",
    )
    parser.add_argument(
        "--model", default=DEFAULT_MODEL,
        help=f"Pup model alias or route (default: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--dataset", default=None,
        help=(
            "Harbor dataset override (default: the selected subset's dataset, "
            f"{DEFAULT_DATASET})"
        ),
    )
    parser.add_argument(
        "--subset", default=None,
        help=(
            "Named subset under 'subsets:' in pinned-subset.yaml "
            "(e.g. tb21); default: the top-level frontier-harness section"
        ),
    )
    parser.add_argument(
        "--harbor-bin", default="harbor",
        help="harbor executable name or path (default: harbor)",
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Task cap (default: the pinned subset's default_limit)",
    )
    parser.add_argument(
        "--full", action="store_true",
        help="Run the whole dataset instead of the pinned subset",
    )
    parser.add_argument(
        "--output-dir", default=None,
        help="Pass --jobs-dir <dir> to harbor",
    )
    parser.add_argument(
        "--run", action="store_true",
        help="Execute the suite under a managed host relay (checkpointed)",
    )
    parser.add_argument(
        "--resume-dir", default=None,
        help=(
            "Jobs dir holding checkpoint.json for --run "
            "(default: --output-dir, else ./harbor-jobs)"
        ),
    )
    parser.add_argument(
        "--concurrency", type=int, default=2,
        help="Parallel harbor tasks per batch (default: 2)",
    )
    parser.add_argument(
        "--batch-size", type=int, default=5,
        help="Tasks per checkpointed batch (default: 5)",
    )
    parser.add_argument(
        "--local-timeout", type=int, default=DEFAULT_LOCAL_TIMEOUT_S,
        help=f"Phase 1 local budget in seconds (default: {DEFAULT_LOCAL_TIMEOUT_S})",
    )
    parser.add_argument(
        "--local-max-turns", type=int, default=DEFAULT_LOCAL_MAX_TURNS,
        help=f"Phase 1 local turn cap (default: {DEFAULT_LOCAL_MAX_TURNS})",
    )
    parser.add_argument(
        "--escalate-model", default=DEFAULT_ESCALATE_MODEL,
        help=f"Cloud model Phase 2 escalates to (default: {DEFAULT_ESCALATE_MODEL})",
    )
    parser.add_argument(
        "--no-escalate", action="store_true",
        help="Disable local-first -> cloud escalation entirely",
    )
    parser.add_argument(
        "--max-timeout-sec", type=int, default=900,
        help="Wall-clock cap for one harbor batch (default: 900)",
    )
    parser.add_argument(
        "--retry-failed", action="store_true",
        help="Re-run tasks the checkpoint recorded as failed",
    )
    args = parser.parse_args(argv)

    metadata = load_subset_metadata(subset=args.subset)
    task_ids = metadata["task_ids"]
    default_limit = metadata["default_limit"]
    dataset = (
        args.dataset
        if args.dataset is not None
        else (metadata["dataset"] or DEFAULT_DATASET)
    )
    limit = args.limit if args.limit is not None else (None if args.full else default_limit)

    if args.preflight:
        report = check_preflight(harbor_bin=args.harbor_bin)
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1

    if args.run:
        return _run_suite_cli(
            args, dataset=dataset, task_ids=task_ids, limit=limit
        )

    cmd = build_harbor_command(
        model=args.model,
        dataset=dataset,
        task_ids=None if args.full else task_ids,
        limit=limit,
        full=args.full,
        output_dir=args.output_dir,
        harbor_bin=args.harbor_bin,
    )

    if args.print_cmd:
        print(" ".join(cmd))
        return 0

    report = check_preflight(harbor_bin=args.harbor_bin)
    print(json.dumps(report, indent=2))
    print(" ".join(cmd))
    return 0 if report["ok"] else 1


def _run_suite_cli(
    args: argparse.Namespace,
    *,
    dataset: str,
    task_ids: Sequence[str],
    limit: int | None,
) -> int:
    """Execute ``--run`` under a managed host relay with checkpointing."""
    jobs_dir = args.resume_dir or args.output_dir or "harbor-jobs"
    if args.full:
        selected = discover_dataset_tasks(dataset)
        if args.limit is not None:
            selected = selected[: args.limit]
    else:
        selected = list(task_ids[:limit]) if limit is not None else list(task_ids)
    summary = run_resumable_harbor_suite(
        dataset=dataset,
        task_ids=selected,
        jobs_dir=jobs_dir,
        model=args.model,
        escalate_model=args.escalate_model,
        enable_escalation=not args.no_escalate,
        local_timeout_s=args.local_timeout,
        local_max_turns=args.local_max_turns,
        max_timeout_sec=args.max_timeout_sec,
        concurrency=args.concurrency,
        batch_size=args.batch_size,
        retry_failed=args.retry_failed,
        harbor_bin=args.harbor_bin,
    )
    print(json.dumps(summary, indent=2, default=str))
    batches = summary.get("batches") or []
    return 0 if all(b.get("exit_code") in (None, 0) for b in batches) else 1


if __name__ == "__main__":
    sys.exit(main())