#!/usr/bin/env python3
"""3-gate upstream plugin export scrubber (wp-3qi.5, wolfeden-plugin-system-spec §9).

Reads STRICTLY from Zone B (``~/.wolfepack/plugins/<id>/``, or the ``WOLFEPACK_HOME``
override) and runs the mandatory sequential security gates over every file before
anything is written:

* **Gate 1 — PII / host-path / LAN-IP / email redaction.** Scrubs user home paths
  (``C:\\Users\\<name>``, ``/Users/<name>``, ``/home/<name>``), private RFC1918 LAN
  IPs (``10.*``, ``172.16-31.*``, ``192.168.*`` — CIDR prefix lengths are kept so
  declarative network scopes stay structurally visible), ``*.local`` / ``*.lan`` /
  ``*.home.arpa`` hostnames, the current machine hostname, and email addresses.
  Every match is recorded in a structured scrub diff report.
* **Gate 2 — raw secret & high-entropy blocker (FAIL CLOSED).** Blocks the export
  with a structured violation report when any raw secret token (``sk-``,
  ``sk-ant-``, ``sk-or-``, ``ghp_``, ``github_pat_``, ``AIza``, ``AKIA``/``ASIA``,
  ``xox[baprs]-``, ``Bearer ...``, PEM private-key headers) or high-entropy secret
  literal (config/JSON/env values: >=20 chars, no whitespace, Shannon entropy
  >=4.5 bits/char) is present. Only symbolic ``{"$secret": "..."}`` placeholders
  are permitted. Violation records NEVER carry the secret value.
* **Gate 3 — Zone C/D reference ban (FAIL CLOSED).** Blocks the export when any
  file references Zone C (``~/.wolfepack/local``), Zone D (``~/.wolfepack/vault``,
  ``plugin-vault*``, ``plugin-secrets*``), plugin RPC pipes/sockets
  (``\\\\.\\pipe\\wolfepack-plugin-*``, ``//./pipe/wolfepack-plugin-*``,
  ``wolfepack-plugin-*.sock``), or — on the post-scrub text — any absolute local
  machine path outside the plugin bundle (Windows drive/UNC paths, non-system
  POSIX paths; shebang lines and standard system prefixes are allow-listed).

Human review output (spec §9.3): a clean bundle directory + zip archive plus
``export-report.json`` / ``export-report.md`` for Human CEO sign-off. The report
carries no absolute host paths and masks Gate-1 PII, so it is safe to attach to
an upstream PR. Symlinks/junctions that escape Zone B are rejected outright. On
a gate failure the bundle is NEVER written, but the value-free violation report
still is, so the reviewer has the structured record.

CLI::

    python packages/wolfeden/plugin_export.py <plugin-id> [--output DIR]
        [--plugins-dir DIR] [--dry-run]

Exit codes: 0 = PASS, 1 = BLOCKED by a gate, 2 = usage/Zone-B error.
Stdlib-only; ``server.py`` is never touched (Monolith Freeze).
"""

from __future__ import annotations

import argparse
import codecs
import json
import math
import os
import pathlib
import re
import shutil
import socket
import sys
import zipfile
from datetime import datetime, timezone
from typing import Any

_HERE = pathlib.Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

try:
    import plugin_contracts as _contracts
except ImportError:  # pragma: no cover - defensive
    _contracts = None  # type: ignore[assignment]
try:
    import zone_fence as _zone_fence
except ImportError:  # pragma: no cover - defensive
    _zone_fence = None  # type: ignore[assignment]

REPORT_SCHEMA = "plugin-export-report.v1"


class ExportError(ValueError):
    """Usage / Zone-B error (invalid plugin id, missing plugin dir). Exit code 2."""


# --------------------------------------------------------------------------
# Zone B resolution & bundle walking
# --------------------------------------------------------------------------
def _plugins_root(plugins_dir: Any = None, env: dict[str, str] | None = None) -> pathlib.Path:
    if plugins_dir is not None and str(plugins_dir).strip():
        return pathlib.Path(str(plugins_dir)).expanduser().resolve(strict=False)
    if _zone_fence is not None:
        return _zone_fence.zone_b_root(env)
    hr = pathlib.Path(
        str((env or os.environ).get("WOLFEPACK_HOME") or "").strip()
        or (pathlib.Path.home() / ".wolfepack")
    )
    return hr / "plugins"


def _norm(p: Any) -> str:
    t = str(p or "").replace("\\", "/")
    return t.lower() if os.name == "nt" else t


def _within(child: Any, parent: Any) -> bool:
    c, p = _norm(child), _norm(parent).rstrip("/")
    if not p or p == "/":
        return False
    return c == p or c.startswith(p + "/")


def _validate_plugin_id(plugin_id: Any) -> str:
    pid = str(plugin_id or "").strip()
    if not pid:
        raise ExportError("plugin id must be a non-empty string")
    if len(pid) > 200:
        raise ExportError("plugin id too long")
    for bad in ("\x00", "/", "\\", "%", "..", "~", ":"):
        if bad in pid:
            raise ExportError(f"plugin id {pid!r} contains a disallowed character")
    if _contracts is None or not _contracts.is_valid_plugin_id(pid):
        raise ExportError(
            f"plugin id {pid!r} is invalid; expected core.<slug>, local.<slug> "
            "or community.<author>.<slug>"
        )
    return pid


def _resolve_plugin_dir(plugin_id: str, plugins_dir: Any, env: dict[str, str] | None) -> pathlib.Path:
    root = _plugins_root(plugins_dir, env)
    if not root.is_dir():
        raise ExportError(f"Zone B plugins root not found: {root}")
    plugin_dir = root / plugin_id
    if not plugin_dir.exists():
        raise ExportError(f"Zone B plugin directory not found for {plugin_id!r}")
    if not plugin_dir.is_dir():
        raise ExportError(f"Zone B plugin path for {plugin_id!r} is not a directory")
    # Symlink/junction escape at the root: the resolved dir must sit inside the
    # resolved plugins root.
    real_plugin = pathlib.Path(os.path.realpath(str(plugin_dir)))
    real_root = pathlib.Path(os.path.realpath(str(root)))
    if not _within(real_plugin, real_root):
        raise ExportError(
            f"Zone B plugin directory for {plugin_id!r} resolves outside the plugins root (symlink escape)"
        )
    return plugin_dir


def _decode_content(raw: bytes) -> tuple[str | None, bool]:
    """Return (text, is_binary). BOM-aware; falls back to a latin-1 binary view."""
    if raw.startswith(codecs.BOM_UTF8):
        try:
            return raw.decode("utf-8-sig"), False
        except UnicodeDecodeError:
            pass
    if raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        try:
            return raw.decode("utf-16"), False
        except UnicodeDecodeError:
            pass
    try:
        return raw.decode("utf-8"), False
    except UnicodeDecodeError:
        pass
    return raw.decode("latin-1"), True


def _collect_bundle(plugin_dir: pathlib.Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Walk Zone B (never following symlinks); return (files, violations).

    Every visited directory and every file is containment-checked against the
    resolved bundle root via ``os.path.realpath``, which catches Windows
    junctions (``os.walk(followlinks=False)`` descends into junctions because
    they are not symlinks) as well as POSIX symlinks.
    """
    root_real = pathlib.Path(os.path.realpath(str(plugin_dir)))
    files: list[dict[str, Any]] = []
    violations: list[dict[str, Any]] = []

    def _rel(path: str) -> str:
        try:
            return os.path.relpath(path, str(plugin_dir)).replace("\\", "/")
        except ValueError:
            return str(path)

    for dirpath, dirnames, filenames in os.walk(str(plugin_dir), followlinks=False):
        dp_real = pathlib.Path(os.path.realpath(dirpath))
        if not _within(dp_real, root_real):
            violations.append(
                {
                    "kind": "symlink_escape",
                    "file": _rel(dirpath),
                    "detail": "directory resolves outside the Zone B bundle root",
                }
            )
            dirnames.clear()
            continue
        keep: list[str] = []
        for d in dirnames:
            full = os.path.join(dirpath, d)
            if os.path.islink(full):
                d_real = pathlib.Path(os.path.realpath(full))
                if not _within(d_real, root_real):
                    violations.append(
                        {
                            "kind": "symlink_escape",
                            "file": _rel(full),
                            "detail": "symlinked directory resolves outside the Zone B bundle root",
                        }
                    )
                    continue
                # Internal symlinked dir: contents are already covered through
                # the real path; do not descend twice.
                continue
            keep.append(d)
        dirnames[:] = keep
        for name in filenames:
            full = os.path.join(dirpath, name)
            rel = _rel(full)
            if os.path.islink(full):
                f_real = pathlib.Path(os.path.realpath(full))
                if not _within(f_real, root_real):
                    violations.append(
                        {
                            "kind": "symlink_escape",
                            "file": rel,
                            "detail": "symlink resolves outside the Zone B bundle root",
                        }
                    )
                    continue
                # Internal symlink: export the resolved content (still Zone B).
                full = str(f_real)
            try:
                raw = pathlib.Path(full).read_bytes()
            except OSError as exc:
                violations.append({"kind": "unreadable_file", "file": rel, "detail": str(exc)})
                continue
            files.append({"rel": rel, "abs": full, "raw": raw, "size": len(raw)})
    files.sort(key=lambda item: item["rel"])
    return files, violations


# --------------------------------------------------------------------------
# Gate 1 — PII / host path / LAN IP / email redaction
# --------------------------------------------------------------------------
_RE_HOME_WIN = re.compile(r"[A-Za-z]:[/\\]+Users[/\\]+[^/\\\s\"'`<>|)\]},;]+")
_RE_HOME_POSIX = re.compile(r"/(?:Users|home)/[^/\s\"'`<>|)\]},;]+")
_RE_LAN_IP = re.compile(
    r"\b(10(?:\.\d{1,3}){3}"
    r"|172(?:\.(?:1[6-9]|2\d|3[01]))(?:\.\d{1,3}){2}"
    r"|192\.168(?:\.\d{1,3}){2})"
    r"(/\d{1,2})?\b"
)
_RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_RE_LOCAL_HOST = re.compile(
    r"\b[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*"
    r"\.(?:local|lan|home\.arpa)\b",
    re.IGNORECASE,
)


def _machine_hostnames(env: dict[str, str] | None = None) -> set[str]:
    e = os.environ if env is None else env
    names: set[str] = set()
    for key in ("COMPUTERNAME", "HOSTNAME"):
        val = str(e.get(key) or "").strip()
        if val:
            names.add(val)
    try:
        hn = socket.gethostname().strip()
        if hn:
            names.add(hn)
    except OSError:
        pass
    return {n for n in names if len(n) >= 4 and n.lower() != "localhost"}


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for idx, ch in enumerate(text):
        if ch == "\n":
            starts.append(idx + 1)
    return starts


def _offset_linecol(starts: list[int], offset: int) -> tuple[int, int]:
    lo, hi = 0, len(starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if starts[mid] <= offset:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1, offset - starts[lo] + 1


_RE_HOME_WIN_MASK = re.compile(r"([A-Za-z]:[/\\]+Users[/\\]+)([^/\\\s\"'`<>|)\]},;]+)")
_RE_HOME_POSIX_MASK = re.compile(r"(/(?:Users|home)/)([^/\s\"'`<>|)\]},;]+)")


def _mask_home(original: str) -> str:
    """Keep the home-root prefix, mask only the username segment."""
    m = _RE_HOME_WIN_MASK.match(original)
    if m:
        return m.group(1) + "[MASKED]"
    m = _RE_HOME_POSIX_MASK.match(original)
    if m:
        return m.group(1) + "[MASKED]"
    return "[MASKED_HOME_PATH]"


def _mask_ip(original: str) -> str:
    core, _, suffix = original.partition("/")
    parts = core.split(".")
    parts[1:] = ["*"] * max(0, len(parts) - 1)
    return ".".join(parts) + (("/" + suffix) if suffix else "")


def _mask_email(original: str) -> str:
    local, _, domain = original.partition("@")
    labels = domain.split(".")
    masked_domain = ".".join(["***"] * max(0, len(labels) - 1) + [labels[-1]]) if len(labels) > 1 else "***"
    first = local[0] if local else "*"
    return f"{first}***@{masked_domain}"


def _mask_hostname(original: str) -> str:
    m = re.match(r".*\.(local|lan|home\.arpa)$", original, re.IGNORECASE)
    if m:
        return "[MASKED]." + m.group(1)
    return "[MASKED]"


def _gate1_scrub(
    text: str,
    rel: str,
    matches_out: list[dict[str, Any]],
    machine_names: set[str],
) -> str:
    """Run the Gate-1 passes in priority order; record masked diff entries."""
    current = text
    passes: list[tuple[str, re.Pattern, Any]] = [
        ("home_path", _RE_HOME_WIN, lambda m: "[REDACTED_HOME]"),
        ("home_path", _RE_HOME_POSIX, lambda m: "[REDACTED_HOME]"),
    ]
    if machine_names:
        alt = "|".join(re.escape(n) for n in sorted(machine_names, key=len, reverse=True))
        passes.append(
            ("machine_hostname", re.compile(rf"\b(?:{alt})\b", re.IGNORECASE), lambda m: "[REDACTED_HOSTNAME]")
        )
    passes.append(("email", _RE_EMAIL, lambda m: "[REDACTED_EMAIL]"))
    passes.append(("lan_ip", _RE_LAN_IP, lambda m: "[REDACTED_LAN_IP]" + (m.group(2) or "")))
    passes.append(("hostname", _RE_LOCAL_HOST, lambda m: "[REDACTED_HOSTNAME]"))

    for kind, regex, repl in passes:
        found: list[tuple[re.Match, str]] = []

        def _sub(m: re.Match, _kind: str = kind, _repl: Any = repl) -> str:
            out = _repl(m)
            found.append((m, out))
            return out

        replaced = regex.sub(_sub, current)
        if found:
            starts = _line_starts(current)
            for m, out in found:
                line, col = _offset_linecol(starts, m.start())
                original = m.group(0)
                if kind == "home_path":
                    masked = _mask_home(original)
                elif kind == "lan_ip":
                    masked = _mask_ip(original)
                elif kind == "email":
                    masked = _mask_email(original)
                else:
                    masked = _mask_hostname(original)
                matches_out.append(
                    {
                        "file": rel,
                        "line": line,
                        "column": col,
                        "kind": kind,
                        "original_masked": masked,
                        "replacement": out,
                    }
                )
        current = replaced
    return current


# --------------------------------------------------------------------------
# Gate 2 — raw secret & high-entropy blocker (fail closed)
# --------------------------------------------------------------------------
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("anthropic_api_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}")),
    ("openrouter_api_key", re.compile(r"\bsk-or-[A-Za-z0-9_-]{16,}")),
    ("secret_key_literal", re.compile(r"\bsk-(?!(?:ant|or)-)[A-Za-z0-9_-]{20,}")),
    ("github_classic_pat", re.compile(r"\bghp_[A-Za-z0-9]{36}\b")),
    ("github_fine_grained_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("aws_access_key_id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}")),
    ("bearer_token", re.compile(r"\bBearer[ \t]+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)),
    (
        "pem_private_key_header",
        re.compile(
            r"-----BEGIN[ \t]+(?:RSA[ \t]+|EC[ \t]+|OPENSSH[ \t]+|DSA[ \t]+|PGP[ \t]+)?PRIVATE[ \t]+KEY-----"
        ),
    ),
)

_RE_SECRET_REF = re.compile(r'\{\s*"\$secret"\s*:\s*"[^"]*"\s*\}')
_ENTROPY_MIN_LEN = 20
_ENTROPY_MIN_BITS = 4.5
_RE_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_RE_YAML_LINE = re.compile(r"^\s*[A-Za-z0-9_.$-]+\s*:\s+(.+)$")


def _shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(value)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def _looks_like_secret_literal(value: str) -> bool:
    """High-entropy heuristic for config/JSON/env values (no whitespace, >=20 chars)."""
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1].strip()
    if len(v) < _ENTROPY_MIN_LEN:
        return False
    if re.search(r"\s", v):
        return False  # prose / descriptions are not secret literals
    if "://" in v or v.startswith(("/", "./", "~")):
        return False  # URLs and filesystem paths are not secret literals
    return _shannon_entropy(v) >= _ENTROPY_MIN_BITS


def _strip_secret_refs(text: str) -> str:
    """Blank out symbolic {"$secret": "..."} placeholders so entropy sees nothing."""
    return _RE_SECRET_REF.sub(lambda m: "X" * len(m.group(0)), text)


def _iter_json_strings(node: Any, path: str = "$") -> Any:
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        if any(k == "$secret" for k in node):
            return  # symbolic secret reference — permitted by spec §9 Gate 2
        for k, v in node.items():
            yield from _iter_json_strings(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _iter_json_strings(v, f"{path}[{i}]")


def _env_yaml_values(rel: str, text: str) -> list[str]:
    low = rel.lower()
    values: list[str] = []
    for line in text.splitlines():
        if low.endswith(".yaml") or low.endswith(".yml"):
            m = _RE_YAML_LINE.match(line)
            if m:
                val = m.group(1)
                if val and not val.startswith("#"):
                    val = val.split(" #", 1)[0].strip()
                    values.append(val)
        else:
            m = _RE_ENV_LINE.match(line)
            if m:
                values.append(m.group(2))
    return values


def _gate2_scan(
    text: str,
    rel: str,
    violations_out: list[dict[str, Any]],
    *,
    scan_entropy: bool,
) -> None:
    """Record raw-secret pattern hits and (for config/JSON/env) entropy hits."""
    starts = _line_starts(text)
    for name, regex in _SECRET_PATTERNS:
        for m in regex.finditer(text):
            line, col = _offset_linecol(starts, m.start())
            violations_out.append(
                {
                    "file": rel,
                    "line": line,
                    "column": col,
                    "kind": name,
                    "detail": "raw secret token (value never recorded)",
                }
            )
    if not scan_entropy:
        return
    low = rel.lower()
    if low.endswith(".json"):
        # Parse the ORIGINAL text: _iter_json_strings skips {"$secret": ...}
        # dicts itself, and blanking spans would break JSON validity.
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            data = None
        if data is not None:
            for _path, value in _iter_json_strings(data):
                if _looks_like_secret_literal(value):
                    violations_out.append(
                        {
                            "file": rel,
                            "line": 0,
                            "column": 0,
                            "kind": "high_entropy_value",
                            "detail": f"json path {_path}: len={len(value.strip())}, "
                            f"entropy={_shannon_entropy(value.strip()):.2f} (value never recorded)",
                        }
                    )
            return
    for value in _env_yaml_values(rel, _strip_secret_refs(text)):
        if _looks_like_secret_literal(value):
            violations_out.append(
                {
                    "file": rel,
                    "line": 0,
                    "column": 0,
                    "kind": "high_entropy_value",
                    "detail": f"config/env literal: len={len(value.strip())}, "
                    f"entropy={_shannon_entropy(value.strip()):.2f} (value never recorded)",
                }
            )


# --------------------------------------------------------------------------
# Gate 3 — Zone C/D reference ban + absolute machine path audit (fail closed)
# --------------------------------------------------------------------------
_ZONE_C_REF_RE = re.compile(r"\.wolfepack[/\\]local(?=[/\\\s\"')\]},;]|$)", re.IGNORECASE)
_ZONE_D_REF_RE = re.compile(r"\.wolfepack[/\\]vault(?=[/\\\s\"')\]},;]|$)", re.IGNORECASE)
_VAULT_NAME_RE = re.compile(r"\bplugin-(?:vault|secrets)[A-Za-z0-9._-]*", re.IGNORECASE)
_RPC_PIPE_REF_RE = re.compile(
    r"pipe[/\\]+wolfepack-plugin-[A-Za-z0-9._-]*"
    r"|wolfepack-plugin-[A-Za-z0-9._-]*\.sock\b",
    re.IGNORECASE,
)
_RE_WIN_DRIVE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[/\\]")
_RE_UNC = re.compile(r"(?<![A-Za-z0-9])\\\\[^\\\s]|(?<![A-Za-z0-9])//\./")
# Two-plus segments only: a lone ``/fragment`` is almost always a scrubbed-home
# artifact or prose, not a machine path.
_RE_POSIX_ABS = re.compile(r"(?<![:\w/.])/[A-Za-z0-9._-]+/[^\s\"'`<>|)\]},;]+")
_POSIX_ALLOW_PREFIXES = (
    # Standard system prefixes.
    "/dev/", "/tmp/", "/proc/", "/sys/", "/usr/", "/bin/", "/sbin/", "/etc/",
    "/var/", "/opt/", "/lib/", "/lib64/", "/cores/", "/private/tmp/", "/private/var/",
    # Web/URL roots plugins legitimately reference (relative route strings in
    # code and manifests). Human reviewers can extend this list per bundle.
    "/api/", "/assets/", "/static/", "/public/", "/js/", "/css/", "/img/",
    "/images/", "/fonts/", "/ui/", "/web/", "/docs/", "/plugins/", "/skills/",
    "/hooks/", "/media/",
)

# MF-5 (review Topaz): zone-shaped token fragments checked BEFORE the allow-list
# in 3b, so an allow-listed prefix can never shield a zone reference (e.g.
# /var/lib/wolfepack/local/... or /tmp/wolfepack-plugin-x.sock never pass Gate
# 3b). The local/vault lookaheads mirror _ZONE_C_REF_RE so sibling names
# (local-dev, locality) pass.
_ZONE_SHAPE_PATTERNS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"wolfepack[/\\]local(?=[/\\\s\"')\]},;]|$)", re.IGNORECASE), "zone_c_reference"),
    (re.compile(r"wolfepack[/\\]vault(?=[/\\\s\"')\]},;]|$)", re.IGNORECASE), "zone_d_reference"),
    (re.compile(r"wolfepack-plugin-", re.IGNORECASE), "rpc_pipe_reference"),
    (re.compile(r"plugin-vault", re.IGNORECASE), "zone_d_reference"),
    (re.compile(r"plugin-secrets", re.IGNORECASE), "zone_d_reference"),
)


def _zone_root_literals(env: dict[str, str] | None) -> list[str]:
    """Absolute Zone C/D roots (covers a custom WOLFEPACK_HOME name)."""
    if _zone_fence is None:
        return []
    try:
        return [str(_zone_fence.zone_c_root(env)), str(_zone_fence.zone_d_root(env))]
    except (OSError, RuntimeError, ValueError):
        return []


def _gate3_scan(
    original_text: str,
    scrubbed_text: str,
    rel: str,
    violations_out: list[dict[str, Any]],
    env: dict[str, str] | None,
) -> None:
    """3a: Zone C/D + RPC references on the ORIGINAL text. 3b: residual absolute
    machine paths on the SCRUBBED text (home paths are placeholders by then)."""
    starts_orig = _line_starts(original_text)
    literals = [lit for lit in _zone_root_literals(env) if lit]

    def _record(line_text: str, starts: list[int], offset: int, kind: str, detail: str) -> None:
        line, col = _offset_linecol(starts, offset)
        violations_out.append({"file": rel, "line": line, "column": col, "kind": kind, "detail": detail})

    for regex, kind in (
        (_ZONE_C_REF_RE, "zone_c_reference"),
        (_ZONE_D_REF_RE, "zone_d_reference"),
        (_VAULT_NAME_RE, "zone_d_reference"),
        (_RPC_PIPE_REF_RE, "rpc_pipe_reference"),
    ):
        for m in regex.finditer(original_text):
            _record(original_text, starts_orig, m.start(), kind, "Zone C/D or RPC reference (spec §9 Gate 3)")
    for lit in literals:
        hay = original_text.lower() if os.name == "nt" else original_text
        needle = lit.lower() if os.name == "nt" else lit
        start = 0
        while True:
            idx = hay.find(needle, start)
            if idx < 0:
                break
            _record(original_text, starts_orig, idx, "zone_root_reference", "absolute zone root path (spec §9 Gate 3)")
            start = idx + len(needle)

    # 3b — absolute machine paths outside the bundle, on the scrubbed text.
    starts_scrub = _line_starts(scrubbed_text)
    for line_no, line_text in enumerate(scrubbed_text.splitlines(), start=1):
        if line_text.lstrip().startswith("#!"):
            continue  # shebang interpreter paths are portable
        for m in _RE_WIN_DRIVE.finditer(line_text):
            violations_out.append(
                {"file": rel, "line": line_no, "column": m.start() + 1, "kind": "absolute_machine_path",
                 "detail": "Windows drive path outside the plugin bundle (spec §9 Gate 3)"}
            )
        for m in _RE_UNC.finditer(line_text):
            violations_out.append(
                {"file": rel, "line": line_no, "column": m.start() + 1, "kind": "absolute_machine_path",
                 "detail": "UNC path outside the plugin bundle (spec §9 Gate 3)"}
            )
        for m in _RE_POSIX_ABS.finditer(line_text):
            token = m.group(0)
            # MF-5 (review Topaz): zone-shaped tokens are checked BEFORE every
            # skip, so neither the allow-list nor a scrubbed-home tail can
            # shield them (3a already covers zone refs in the ORIGINAL text;
            # a zone-shaped scrubbed tail is flagged here too — fail closed).
            _zone_kind = None
            for _zrx, _zkind in _ZONE_SHAPE_PATTERNS:
                if _zrx.search(token):
                    _zone_kind = _zkind
                    break
            if _zone_kind:
                violations_out.append(
                    {"file": rel, "line": line_no, "column": m.start() + 1, "kind": _zone_kind,
                     "detail": f"zone-shaped token '{token[:48]}' in absolute path; "
                               "allow-list never shields zone refs (spec §9 Gate 3)"}
                )
                continue
            if token.startswith(_POSIX_ALLOW_PREFIXES):
                continue
            if line_text[: m.start()].endswith("[REDACTED_HOME]"):
                # Scrubbed-home tail: Gate 1 already redacted the machine-path
                # prefix; the remainder is not a standalone absolute path.
                # (Zone references under a home path are caught on the
                # ORIGINAL text by 3a, so nothing slips through here.)
                continue
            violations_out.append(
                {"file": rel, "line": line_no, "column": m.start() + 1, "kind": "absolute_machine_path",
                 "detail": f"absolute POSIX path '{token[:48]}' outside allow-list (spec §9 Gate 3)"}
            )


# --------------------------------------------------------------------------
# Report rendering
# --------------------------------------------------------------------------
def _render_markdown(report: dict[str, Any]) -> str:
    verdict = report.get("verdict", "?")
    lines = [
        f"# Plugin export report — {report.get('plugin_id', '?')}",
        "",
        f"- **Verdict:** {verdict}",
        f"- **Generated:** {report.get('generated_at', '?')}",
        f"- **Dry run:** {report.get('dry_run', False)}",
        "",
    ]
    g1 = report.get("gates", {}).get("gate1_pii_redaction", {})
    lines += ["## Gate 1 — PII / host-path / LAN-IP / email redaction", ""]
    matches = g1.get("matches", [])
    if matches:
        lines += [f"{len(matches)} match(es) scrubbed:", "", "| File | Line | Kind | Was | Now |", "| --- | --- | --- | --- | --- |"]
        for m in matches:
            lines.append(
                f"| {m.get('file')} | {m.get('line')} | {m.get('kind')} "
                f"| `{m.get('original_masked')}` | `{m.get('replacement')}` |"
            )
    else:
        lines.append("No PII matches — file contents clean.")
    lines += ["", "## Gate 2 — raw secret & high-entropy blocker", ""]
    g2 = report.get("gates", {}).get("gate2_secret_blocker", {})
    viol2 = g2.get("violations", [])
    if viol2:
        lines += [f"**BLOCKED — {len(viol2)} violation(s).** Replace with `{{\"$secret\": \"<key>\"}}` placeholders:", "",
                  "| File | Line | Kind | Detail |", "| --- | --- | --- | --- |"]
        for v in viol2:
            lines.append(f"| {v.get('file')} | {v.get('line')} | {v.get('kind')} | {v.get('detail')} |")
    else:
        lines.append("Pass — no raw secrets or high-entropy literals.")
    lines += ["", "## Gate 3 — Zone C/D reference ban", ""]
    g3 = report.get("gates", {}).get("gate3_zone_audit", {})
    viol3 = g3.get("violations", [])
    if viol3:
        lines += [f"**BLOCKED — {len(viol3)} violation(s).** Decouple the plugin from host-local state before export:", "",
                  "| File | Line | Kind | Detail |", "| --- | --- | --- | --- |"]
        for v in viol3:
            lines.append(f"| {v.get('file')} | {v.get('line')} | {v.get('kind')} | {v.get('detail')} |")
    else:
        lines.append("Pass — no Zone C/D, RPC pipe, or stray absolute machine path references.")
    bi = report.get("bundle_integrity", {})
    lines += ["", "## Bundle integrity (symlink escape / unreadable files)", ""]
    viol_bi = bi.get("violations", [])
    if viol_bi:
        lines += [f"**BLOCKED — {len(viol_bi)} violation(s).** The bundle must resolve entirely inside Zone B:", "",
                  "| File | Kind | Detail |", "| --- | --- | --- |"]
        for v in viol_bi:
            lines.append(f"| {v.get('file')} | {v.get('kind')} | {v.get('detail')} |")
    else:
        lines.append("Pass — every file resolved inside the Zone B bundle root.")
    lines += ["", "## Files", ""]
    for f in report.get("files", []):
        flags = []
        if f.get("binary"):
            flags.append("binary")
        if f.get("scrubbed"):
            flags.append("scrubbed")
        flag_txt = f" ({', '.join(flags)})" if flags else ""
        lines.append(f"- `{f.get('path')}` — {f.get('size_bytes', 0)} bytes{flag_txt}")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Export orchestration
# --------------------------------------------------------------------------
def export_plugin(
    plugin_id: Any,
    *,
    plugins_dir: Any = None,
    output_dir: Any = None,
    dry_run: bool = False,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Export one Zone B plugin through the 3-gate scrubber; return the report.

    Raises :class:`ExportError` for usage/Zone-B errors (invalid id, missing dir).
    Gate failures do NOT raise — the returned report carries ``verdict``
    ``BLOCKED`` plus the structured violations, and nothing is written.
    """
    eff_env = dict(os.environ) if env is None else dict(env)
    pid = _validate_plugin_id(plugin_id)
    plugin_dir = _resolve_plugin_dir(pid, plugins_dir, eff_env)

    if output_dir is None:
        out = pathlib.Path.cwd() / "plugin-exports"
    else:
        out = pathlib.Path(str(output_dir)).expanduser()
    archive_name = f"{pid}.zip"

    machine_names = _machine_hostnames(eff_env)
    files, bundle_violations = _collect_bundle(plugin_dir)

    gate1_matches: list[dict[str, Any]] = []
    gate2_violations: list[dict[str, Any]] = []
    gate3_violations: list[dict[str, Any]] = []
    file_entries: list[dict[str, Any]] = []
    prepared: list[tuple[str, bytes]] = []  # (rel, bytes-to-write)

    for entry in files:
        rel = entry["rel"]
        raw = entry["raw"]
        text, is_binary = _decode_content(raw)
        scan_view = text if text is not None else raw.decode("latin-1")
        # Entropy scan for structured config/JSON/env files and code/config
        # literals (Gate 2 scope; SF-2, review Topaz, adds .py/.toml/.ini/.cfg —
        # symbolic {"$secret": "..."} refs and normal code identifiers stay
        # false-positive-free via _strip_secret_refs + _looks_like_secret_literal).
        _low_rel = rel.lower()
        scan_entropy = _low_rel.endswith(
            (".json", ".yaml", ".yml", ".env", ".py", ".toml", ".ini", ".cfg")
        ) or ".env." in _low_rel

        # Gate 2 runs on the ORIGINAL text (secrets are judged as shipped).
        _gate2_scan(scan_view, rel, gate2_violations, scan_entropy=scan_entropy)
        # Gate 3a runs on the ORIGINAL text (Zone references are never scrubbed away).
        scrubbed_text = scan_view
        if not is_binary:
            scrubbed_text = _gate1_scrub(scan_view, rel, gate1_matches, machine_names)
        _gate3_scan(scan_view, scrubbed_text, rel, gate3_violations, eff_env)

        file_entries.append(
            {
                "path": rel,
                "size_bytes": entry["size"],
                "binary": is_binary,
                "scrubbed": (not is_binary) and any(m["file"] == rel for m in gate1_matches),
            }
        )
        if not is_binary:
            prepared.append((rel, scrubbed_text.replace("\r\n", "\n").encode("utf-8")))
        else:
            prepared.append((rel, raw))

    blocked = bool(bundle_violations or gate2_violations or gate3_violations)
    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "plugin_id": pid,
        "plugin_version": _manifest_version(plugin_dir),
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "dry_run": bool(dry_run),
        "verdict": "BLOCKED" if blocked else "PASS",
        "gates": {
            "gate1_pii_redaction": {"status": "blocked" if blocked else ("scrubbed" if gate1_matches else "clean"),
                                    "matches": gate1_matches},
            "gate2_secret_blocker": {"status": "blocked" if gate2_violations else "pass",
                                     "violations": gate2_violations},
            "gate3_zone_audit": {"status": "blocked" if gate3_violations else "pass",
                                 "violations": gate3_violations},
        },
        "bundle_integrity": {"status": "blocked" if bundle_violations else "pass",
                             "violations": bundle_violations},
        "files": file_entries,
        "output": {"written": False},
    }

    if dry_run:
        # Zero writes: the report (in memory) is the dry-run deliverable.
        return report

    out.mkdir(parents=True, exist_ok=True)
    if blocked:
        # Never write the bundle on a gate failure; still write the value-free
        # violation reports so the human reviewer has the structured record.
        _write_reports(out, report, pid, wrote_bundle=False)
        return report

    # PASS: write the clean bundle + archive + reports (Human sign-off artifacts).
    bundle_dir = out / pid
    for rel, data in prepared:
        dest = bundle_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    archive_path = out / archive_name
    with zipfile.ZipFile(str(archive_path), "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, data in prepared:
            zf.writestr(f"{pid}/{rel}", data)
    _write_reports(out, report, pid, wrote_bundle=True)
    return report


def _write_reports(out: pathlib.Path, report: dict[str, Any], pid: str, *, wrote_bundle: bool) -> None:
    """Write export-report.json / export-report.md at the output root."""
    report["output"] = {
        "written": True,
        "bundle_dir": pid if wrote_bundle else None,
        "archive": f"{pid}.zip" if wrote_bundle else None,
        "reports": ["export-report.json", "export-report.md"],
    }
    (out / "export-report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=True) + "\n", encoding="utf-8"
    )
    (out / "export-report.md").write_text(_render_markdown(report), encoding="utf-8")


def _manifest_version(plugin_dir: pathlib.Path) -> str | None:
    try:
        raw = (plugin_dir / "plugin.json").read_bytes()
        text, _ = _decode_content(raw)
        if text is None:
            return None
        data = json.loads(text)
        version = data.get("version") if isinstance(data, dict) else None
        return str(version) if version else None
    except (OSError, ValueError):
        return None


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="plugin_export.py",
        description="Export a Zone B plugin upstream through the mandatory 3-gate scrubber (spec §9).",
    )
    parser.add_argument("plugin_id", help="Plugin id (core.<slug>, local.<slug>, community.<author>.<slug>)")
    parser.add_argument("--output", "--output-dir", dest="output_dir", default=None,
                        help="Output directory (default: ./plugin-exports/<id>)")
    parser.add_argument("--plugins-dir", default=None,
                        help="Zone B plugins root (default: ~/.wolfepack/plugins or $WOLFEPACK_HOME/plugins)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Evaluate the gates without writing anything")
    args = parser.parse_args(argv)

    try:
        report = export_plugin(
            args.plugin_id,
            plugins_dir=args.plugins_dir,
            output_dir=args.output_dir,
            dry_run=args.dry_run,
        )
    except ExportError as exc:
        print(f"plugin export error: {exc}", file=sys.stderr)
        return 2

    verdict = report.get("verdict")
    g1 = report["gates"]["gate1_pii_redaction"]
    g2 = report["gates"]["gate2_secret_blocker"]
    g3 = report["gates"]["gate3_zone_audit"]
    print(f"plugin {report.get('plugin_id')} export: {verdict}")
    print(f"  Gate 1 (PII redaction):   {g1['status']} ({len(g1['matches'])} match(es))")
    print(f"  Gate 2 (secret blocker):  {g2['status']} ({len(g2['violations'])} violation(s))")
    print(f"  Gate 3 (zone audit):      {g3['status']} ({len(g3['violations'])} violation(s))")
    if verdict == "BLOCKED":
        bi = report.get("bundle_integrity", {})
        for v in (bi.get("violations", []) + g2["violations"] + g3["violations"])[:20]:
            print(f"  - {v.get('file')}:{v.get('line')} {v.get('kind')}: {v.get('detail')}", file=sys.stderr)
        print(
            "Export blocked — fix the violations and re-run. The bundle was NOT written; "
            "see export-report.json / export-report.md for the structured record.",
            file=sys.stderr,
        )
        return 1
    if report.get("dry_run"):
        print("Dry run — nothing written.")
    else:
        print(f"Bundle ready for Human sign-off: {report['output']['bundle_dir']}/ + {report['output']['archive']}")
        print("Reports: export-report.json / export-report.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())