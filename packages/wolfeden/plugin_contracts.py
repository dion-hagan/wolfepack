"""WolfeDen v1 plugin contract registries, static manifest validator, preflight
classifier, and atomic Zone C slot-bindings manager.

Python stdlib only. Evaluates ``plugin.json`` (``wolfeden-plugin.v1``) purely
statically against ``core-contracts.json`` and ``core-symbol-moves.json``
without importing or executing any plugin code.
"""

from __future__ import annotations

import datetime as _datetime
import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

MANIFEST_SCHEMA = "wolfeden-plugin.v1"
CORE_CONTRACTS_SCHEMA = "core-contracts.v1"
SYMBOL_MOVES_SCHEMA = "core-symbol-moves.v1"
UPDATE_GATE_SCHEMA = "update-gate.v1"
SLOT_BINDINGS_SCHEMA = "slot-bindings.v1"

DEFAULT_CORE_CONTRACTS_PATH = Path(__file__).resolve().parent / "core-contracts.json"
DEFAULT_SYMBOL_MOVES_PATH = Path(__file__).resolve().parent / "core-symbol-moves.json"
DEFAULT_SLOT_BINDINGS_PATH = Path.home() / ".wolfepack" / "local" / "slot-bindings.json"

REQUIRED_CONTRACT_SURFACES: tuple[str, ...] = (
    "ui.slots",
    "ui.bridge",
    "http.plugin_router",
    "events.schema",
    "skills.manifest",
    "hooks.runtime",
    "backend.sdk",
)

VALID_ORIGINS: frozenset[str] = frozenset({"core", "community", "local"})
VALID_TRUST_TIERS: frozenset[str] = frozenset({"sandboxed_rpc", "local_trusted"})
# wp-3qi.8: v1 runtimes. 'declarative' plugins are metadata-only (themes):
# no worker entry required, no routes/commands, zero code execution.
VALID_RUNTIME_KINDS: frozenset[str] = frozenset({"subprocess_rpc", "declarative"})
VALID_VERDICTS: tuple[str, ...] = (
    "READY",
    "AUTO_MIGRATABLE",
    "GRADUATION_PENDING",
    "BLOCKED",
)
_VERDICT_RANK: dict[str, int] = {
    "READY": 0,
    "AUTO_MIGRATABLE": 1,
    "GRADUATION_PENDING": 2,
    "BLOCKED": 3,
}

DEFAULT_L4_MAX_TTL_RELEASES = 3
IMMUTABLE_GATE0_HOOKS: frozenset[str] = frozenset({
    "pretooluse-gate0.py",
    "project-fence-hook.py",
})

_KEBAB_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_PLUGIN_ID_RE = re.compile(
    r"^(?:"
    r"(?:core|local)\.[a-z0-9]+(?:-[a-z0-9]+)*"
    r"|community\.[a-z0-9]+(?:-[a-z0-9]+)*\.[a-z0-9]+(?:-[a-z0-9]+)*"
    r")$"
)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SEMVER_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)"
    r"(?:\.(?P<minor>0|[1-9]\d*)(?:\.(?P<patch>0|[1-9]\d*))?)?"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_COMPARATOR_RE = re.compile(r"^(?P<op>>=|<=|>|<|=|~|\^)?(?P<ver>[^\s,]+)$")
_SECRET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WINDOWS_ABS_RE = re.compile(r"^[A-Za-z]:[/\\]")
# wp-3qi.2: percent-encoded traversal characters (%2e %2f %5c %00, any hex case).
_PERCENT_TRAVERSAL_RE = re.compile(r"%2e|%2f|%5c|%00", re.IGNORECASE)

# ---------------------------------------------------------------------------
# wp-3qi.8: declarative theme plugins (contributes.themes) — strict allowlists
# ---------------------------------------------------------------------------

MAX_THEMES_PER_PLUGIN = 16

# Built-in palette ids that a plugin theme must never claim (css/themes.css).
RESERVED_THEME_IDS: frozenset[str] = frozenset({
    "default",
    "green-day",
    "green-night",
    "pink-room",
    "hacker",
    "christmas",
    "kanagawa",
})

# Allowed theme token names -> CSS custom property + value type. The
# camelCase keys are canonical in the wolfeden-plugin-themes.v1 payload;
# '--kebab-case' manifest keys normalise to them before lookup.
ALLOWED_THEME_TOKENS: dict[str, dict[str, str]] = {
    "bg": {"var": "--bg", "type": "color"},
    "sidebar": {"var": "--sidebar", "type": "color"},
    "surface": {"var": "--surface", "type": "color"},
    "surface2": {"var": "--surface-2", "type": "color"},
    "elevated": {"var": "--elevated", "type": "color"},
    "hover": {"var": "--hover", "type": "color"},
    "border": {"var": "--border", "type": "color"},
    "borderStrong": {"var": "--border-strong", "type": "color"},
    "text": {"var": "--text", "type": "color"},
    "muted": {"var": "--muted", "type": "color"},
    "dim": {"var": "--dim", "type": "color"},
    "accent": {"var": "--accent", "type": "color"},
    "claude": {"var": "--claude", "type": "color"},
    "accent2": {"var": "--accent-2", "type": "color"},
    "ok": {"var": "--ok", "type": "color"},
    "warn": {"var": "--warn", "type": "color"},
    "danger": {"var": "--danger", "type": "color"},
    "accentSoft": {"var": "--accent-soft", "type": "color"},
    "accentLine": {"var": "--accent-line", "type": "color"},
    "bgRail": {"var": "--bg-rail", "type": "color"},
    "zoneRail": {"var": "--zone-rail", "type": "color"},
    "zoneControls": {"var": "--zone-controls", "type": "color"},
    "zoneList": {"var": "--zone-list", "type": "color"},
    "zoneCanvas": {"var": "--zone-canvas", "type": "color"},
    "radiusSm": {"var": "--radius-sm", "type": "length"},
    "radiusMd": {"var": "--radius-md", "type": "length"},
    "radiusLg": {"var": "--radius-lg", "type": "length"},
    "cardRadius": {"var": "--theme-card-radius", "type": "length"},
}

# Minimum colour tokens every contributed theme must define.
REQUIRED_THEME_COLOR_TOKENS: tuple[str, ...] = (
    "bg",
    "sidebar",
    "surface",
    "surface2",
    "border",
    "borderStrong",
    "text",
    "muted",
    "dim",
    "accent",
    "ok",
    "warn",
    "danger",
)

_THEME_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")
_THEME_META_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
# Strict colour allowlist: #RGB / #RRGGBB / #RRGGBBAA, or rgb()/rgba()/hsl()/
# hsla() whose arguments are numbers or percentages only. No functions,
# no nesting, no keywords, no var().
_HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_FUNC_COLOR_RE = re.compile(r"^(?:rgb|rgba|hsl|hsla)\(([^()]*)\)$")
_FUNC_COLOR_ARG_RE = re.compile(r"^\d{1,3}(?:\.\d+)?%?$")
_THEME_LENGTH_RE = re.compile(r"^\d{1,3}(?:\.\d{1,2})?(?:px|rem|em)$")
# Control characters (incl. NUL, CR, LF) are never legitimate inside a value.
_THEME_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# Substrings that turn a colour-looking value into a CSS/JS injection attempt.
_THEME_FORBIDDEN_SUBSTRINGS = (
    "url(",
    "expression(",
    "var(",
    "@import",
    "javascript:",
    "<script",
    ";",
    "{",
    "}",
    "/*",
    "*/",
    "<",
    ">",
    "\\",
)
_GRADIENT_STOP_POS_RE = re.compile(r"^(.*?)\s+(\d{1,3}(?:\.\d+)?(?:%|px))$")
_GRADIENT_ANGLE_RE = re.compile(r"^\d{1,3}(?:\.\d+)?deg$")
_GRADIENT_DIRECTION_RE = re.compile(
    r"^to\s+(?:top|bottom|left|right)(?:\s+(?:top|bottom|left|right))?$"
)
_THEME_TOKEN_KEY_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")

# ---------------------------------------------------------------------------
# wp-3qi.9: Wave 1 shared contract expansion (chatCards, schedules,
# notifiers, savedViews) — strict allowlists
# ---------------------------------------------------------------------------

MAX_CHAT_CARDS_PER_PLUGIN = 16
RESERVED_CHAT_CARD_FENCES: frozenset[str] = frozenset({
    "html",
    "svg",
    "mermaid",
    "dispatch-card",
    "action-card",
    "decision-card",
    "json",
    "markdown",
    "md",
    "text",
    "bash",
    "sh",
    "python",
    "js",
    "ts",
    "css",
    "yaml",
    "toml",
    "sql",
    "diff",
})

MAX_SCHEDULES_PER_PLUGIN = 32
SCHEDULE_OFFLINE_POLICIES: frozenset[str] = frozenset({
    "standby_degraded",
    "skip",
    "pause",
})

MAX_NOTIFIERS_PER_PLUGIN = 16
VALID_NOTIFIER_SIGNALS: frozenset[str] = frozenset({
    "incident",
    "attention",
    "celebrate",
    "calm",
})
NOTIFIER_OFFLINE_POLICIES: frozenset[str] = frozenset({
    "standby_degraded",
    "drop",
    "queue",
})

# wp-3qi.18: jobs.async — background jobs executed by the Core job runner
# through scoped ``rpc:<method>`` worker calls (plugin_jobs.py).
MAX_JOBS_PER_PLUGIN = 16
JOB_LANES: frozenset[str] = frozenset({
    "default",
    "io",
    "media",
    "gpu",
})

MAX_SAVED_VIEWS_PER_PLUGIN = 32
RESERVED_SAVED_VIEW_IDS: frozenset[str] = frozenset({
    "all",
    "open",
    "ready",
    "in-progress",
    "blocked",
    "closed",
    "my-work",
    "default",
})
SAVED_VIEW_LAYOUTS: frozenset[str] = frozenset({
    "lanes",
    "list",
    "timeline",
    "kanban",
})
SAVED_VIEW_GROUP_BY: frozenset[str] = frozenset({
    "status",
    "priority",
    "epic",
    "assignee",
    "label",
    "none",
})
SAVED_VIEW_SORT_BY: frozenset[str] = frozenset({
    "priority",
    "updated",
    "created",
    "title",
})
SAVED_VIEW_STATUSES: frozenset[str] = frozenset({
    "open",
    "in_progress",
    "blocked",
    "closed",
})
SAVED_VIEW_ISSUE_TYPES: frozenset[str] = frozenset({
    "task",
    "bug",
    "feature",
    "epic",
})
SAVED_VIEW_FILTER_KEYS: frozenset[str] = frozenset({
    "status",
    "priority",
    "labels",
    "issueTypes",
    "search",
    "hasParent",
})

_WAVE1_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")
_RPC_ACTION_RE = re.compile(r"^rpc:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}$")
# wp-3qi.18: async job ids allow ``_`` (job_runner kind charset) and the rpc
# action cap is 80 chars total (``rpc:`` + a 1..76-char method name).
_JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_JOB_RPC_ACTION_RE = re.compile(r"^rpc:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,75}$")
_CRON_FIELD_RE = re.compile(r"^[0-9*/,-]+$")
_SAVED_VIEW_LABEL_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,63}$")
_URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")

# ---------------------------------------------------------------------------
# wp-3qi.14: Wave 2 shared contract expansion (cockpitWidgets,
# composerActions, personas) — strict allowlists
# ---------------------------------------------------------------------------

MAX_COCKPIT_WIDGETS_PER_PLUGIN = 12
COCKPIT_WIDGET_SIZES: frozenset[str] = frozenset({
    "sm",
    "md",
    "lg",
})

MAX_COMPOSER_ACTIONS_PER_PLUGIN = 24
RESERVED_SLASH_COMMANDS: frozenset[str] = frozenset({
    "/clear",
    "/compact",
    "/plan",
    "/goal",
    "/swarm",
    "/triage",
    "/retro",
    "/init",
    "/alias",
    "/teach-me",
    "/learn",
    "/boost",
    "/browser",
    "/schedule",
    "/teamwork",
    "/grill-me",
    "/faq",
    "/glossary",
    "/help",
    "/status",
    "/reset",
    "/recall",
    "/propose-skill",
})
COMPOSER_ACTION_PLACEMENTS: frozenset[str] = frozenset({
    "composer",
    "palette",
    "both",
})
COMPOSER_ACTION_KINDS: frozenset[str] = frozenset({
    "prompt_template",
    "rpc",
})

MAX_PERSONAS_PER_PLUGIN = 24
RESERVED_PERSONA_IDS: frozenset[str] = frozenset({
    "torin",
    "sara",
    "wolfe",
    "sable",
    "vesper",
    "wren",
    "lux",
    "rook",
    "den",
    "human",
    "system",
    "all",
})
ALLOWED_PERSONA_AVATAR_EXTS: tuple[str, ...] = (".png", ".webp", ".jpg", ".jpeg")

_WAVE2_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")
_SLASH_COMMAND_RE = re.compile(r"^/[a-z][a-z0-9-]{1,31}$")
_PROMPT_TEMPLATE_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

# ---------------------------------------------------------------------------
# wp-3qi.15: Wave 3 shared contract expansion (computeProviders,
# guideSections, onboardingSteps, trayItems, mobileCards) — strict allowlists
# ---------------------------------------------------------------------------

MAX_COMPUTE_PROVIDERS_PER_PLUGIN = 16
COMPUTE_PROVIDER_TRANSPORTS: frozenset[str] = frozenset({"http", "quic", "stdio"})
COMPUTE_PROVIDER_BASE_URL_POLICIES: frozenset[str] = frozenset({
    "localhost_only",
    "lan_private",
    "https_only",
})
COMPUTE_PROVIDER_CAPABILITIES: frozenset[str] = frozenset({
    "build",
    "review",
    "chat",
    "embed",
})

MAX_GUIDE_SECTIONS_PER_PLUGIN = 32
GUIDE_SECTION_KINDS: frozenset[str] = frozenset({"guide", "glossary", "faq"})

MAX_ONBOARDING_STEPS_PER_PLUGIN = 16

MAX_TRAY_ITEMS_PER_PLUGIN = 16
TRAY_ITEM_ACTION_KINDS: frozenset[str] = frozenset({"open_path", "rpc"})

MAX_MOBILE_CARDS_PER_PLUGIN = 16
MOBILE_CARD_SLOT_ID = "mobile.card"

# Wave 3 contribution ids: lowercase alphanumerics plus '_' and '-', starting
# with an alphanumeric, 1..48 chars total.
_WAVE3_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
# Compute-provider health-check target: 'rpc:<method>', 5..80 chars total.
_WAVE3_HEALTH_RPC_RE = re.compile(r"^rpc:[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,75}$")
# In-app navigation targets (tray openPath / onboarding actionHref) are capped
# well above any real route length.
_WAVE3_NAV_HREF_MAX_LEN = 500

# wp-3qi.2: RLock so the slot-bindings read-modify-write helpers can hold the
# store lock across load()/save() (which also acquire it) without self-deadlock.
_FILE_LOCK = threading.RLock()


class ContractRegistryError(ValueError):
    """Raised when a core contract or symbol-move registry file is invalid."""


class SlotBindingsError(ValueError):
    """Raised when Zone C slot-bindings persistence or validation fails."""


def _utc_now_iso() -> str:
    return (
        _datetime.datetime.now(_datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _read_json_object(path: Path, *, label: str, reject_symlink: bool = False) -> dict[str, Any]:
    if reject_symlink and path.is_symlink():
        raise SlotBindingsError(f"{label} must not be a symlink: {path}")
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError(f"{label} must be UTF-8 without BOM: {path}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} is not valid UTF-8 JSON ({exc}): {path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{label} root must be a JSON object: {path}")
    return data


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write UTF-8 LF JSON via sibling temp file + fsync + os.replace."""
    if path.exists() and path.is_symlink():
        raise SlotBindingsError(f"Refusing to write through symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise SlotBindingsError(f"Refusing to write into symlink directory: {path.parent}")
    content = (json.dumps(payload, indent=2, sort_keys=False) + "\n").encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    if tmp.is_symlink():
        raise SlotBindingsError(f"Refusing to write through symlink temp file: {tmp}")
    try:
        with open(tmp, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            if tmp.exists() and not tmp.is_symlink():
                tmp.unlink()
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# SemVer parsing & range evaluation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: str = ""

    def _core(self) -> tuple[int, int, int]:
        return (self.major, self.minor, self.patch)

    def _compare(self, other: SemVer) -> int:
        if self._core() != other._core():
            return -1 if self._core() < other._core() else 1
        if not self.prerelease and not other.prerelease:
            return 0
        if not self.prerelease:
            return 1
        if not other.prerelease:
            return -1
        for a, b in zip(self.prerelease, other.prerelease):
            if a == b:
                continue
            a_num = a.isdigit()
            b_num = b.isdigit()
            if a_num and b_num:
                ai, bi = int(a), int(b)
                return -1 if ai < bi else 1
            if a_num != b_num:
                return -1 if a_num else 1
            return -1 if a < b else 1
        if len(self.prerelease) == len(other.prerelease):
            return 0
        return -1 if len(self.prerelease) < len(other.prerelease) else 1

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._compare(other) < 0

    def __le__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._compare(other) <= 0

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._compare(other) > 0

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._compare(other) >= 0

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._compare(other) == 0


def parse_semver(version: str, *, require_full: bool = False) -> tuple[SemVer, int] | None:
    """Parse a SemVer string into ``(SemVer, component_count)``, or ``None`` if invalid."""
    if not isinstance(version, str):
        return None
    s = version.strip()
    if s.startswith("v") and len(s) > 1 and s[1].isdigit():
        s = s[1:]
    m = _SEMVER_RE.match(s)
    if not m:
        return None
    major = int(m.group("major"))
    minor_s = m.group("minor")
    patch_s = m.group("patch")
    if require_full and (minor_s is None or patch_s is None):
        return None
    if minor_s is None:
        parts_count = 1
        minor, patch = 0, 0
    elif patch_s is None:
        parts_count = 2
        minor, patch = int(minor_s), 0
    else:
        parts_count = 3
        minor, patch = int(minor_s), int(patch_s)
    pre_s = m.group("prerelease")
    pre = tuple(pre_s.split(".")) if pre_s else ()
    build = m.group("build") or ""
    return SemVer(major, minor, patch, pre, build), parts_count


def _parse_range_clauses(spec: str) -> list[list[tuple[str, SemVer]]] | None:
    """Parse a SemVer range into OR-groups of AND-comparators.

    Supports exact (``1.2.3``, ``=1.2.3``), ``^``, ``~``, ``>=``, ``<=``,
    ``>``, ``<``, whitespace/comma AND groups, and ``||`` OR groups.
    """
    if not isinstance(spec, str):
        return None
    text = spec.strip()
    if not text:
        return None

    or_groups: list[list[tuple[str, SemVer]]] = []
    for raw_group in text.split("||"):
        group_str = raw_group.strip()
        if not group_str:
            return None
        tokens = [tok for tok in re.split(r"[\s,]+", group_str) if tok]
        # Re-merge space-separated operator tokens such as ">= 1.0.0".
        merged: list[str] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if tok in (">=", "<=", ">", "<", "=", "~", "^"):
                if i + 1 >= len(tokens):
                    return None
                merged.append(tok + tokens[i + 1])
                i += 2
            else:
                merged.append(tok)
                i += 1
        if not merged:
            return None

        clause: list[tuple[str, SemVer]] = []
        for tok in merged:
            cm = _COMPARATOR_RE.match(tok)
            if not cm:
                return None
            op = cm.group("op") or "="
            parsed = parse_semver(cm.group("ver"), require_full=False)
            if parsed is None:
                return None
            ver, parts_count = parsed
            if op == "^":
                clause.append((">=", ver))
                if ver.major > 0:
                    upper = SemVer(ver.major + 1, 0, 0)
                elif parts_count == 1:
                    upper = SemVer(1, 0, 0)
                elif ver.minor > 0 or parts_count == 2:
                    upper = SemVer(0, ver.minor + 1, 0)
                else:
                    upper = SemVer(0, 0, ver.patch + 1)
                clause.append(("<", upper))
            elif op == "~":
                clause.append((">=", ver))
                if parts_count == 1:
                    upper = SemVer(ver.major + 1, 0, 0)
                else:
                    upper = SemVer(ver.major, ver.minor + 1, 0)
                clause.append(("<", upper))
            else:
                clause.append((op, ver))
        or_groups.append(clause)
    return or_groups


def validate_semver_range(spec: str) -> bool:
    """Return ``True`` if ``spec`` is a valid SemVer constraint string."""
    return _parse_range_clauses(spec) is not None


def semver_satisfies(version: str, spec: str) -> bool:
    """Return ``True`` if ``version`` satisfies the SemVer constraint ``spec``."""
    parsed = parse_semver(version, require_full=False)
    clauses = _parse_range_clauses(spec)
    if parsed is None or clauses is None:
        return False
    ver, _ = parsed
    for clause in clauses:
        matched = True
        for op, target in clause:
            if op == "=" and not (ver == target):
                matched = False
            elif op == ">=" and not (ver >= target):
                matched = False
            elif op == "<=" and not (ver <= target):
                matched = False
            elif op == ">" and not (ver > target):
                matched = False
            elif op == "<" and not (ver < target):
                matched = False
            if not matched:
                break
        if matched:
            return True
    return False


# ---------------------------------------------------------------------------
# Registry loaders & path/namespace helpers
# ---------------------------------------------------------------------------


def load_core_contracts(path: Path | str | None = None) -> dict[str, Any]:
    """Load and validate ``core-contracts.json``."""
    target = Path(path) if path is not None else DEFAULT_CORE_CONTRACTS_PATH
    try:
        data = _read_json_object(target, label="core-contracts.json")
    except ValueError as exc:
        raise ContractRegistryError(str(exc)) from exc

    if data.get("schema") != CORE_CONTRACTS_SCHEMA:
        raise ContractRegistryError(
            f"core-contracts.json schema must be '{CORE_CONTRACTS_SCHEMA}', got {data.get('schema')!r}"
        )
    contracts = data.get("contracts")
    if not isinstance(contracts, dict) or not contracts:
        raise ContractRegistryError("core-contracts.json must define a non-empty 'contracts' object")
    for surface, ver in contracts.items():
        if not isinstance(surface, str) or not isinstance(ver, str) or parse_semver(ver, require_full=True) is None:
            raise ContractRegistryError(
                f"core-contracts.json surface {surface!r} must map to a full SemVer string, got {ver!r}"
            )
    if not isinstance(data.get("v1UiSlots"), dict):
        raise ContractRegistryError("core-contracts.json must define 'v1UiSlots' as an object")
    if not isinstance(data.get("bannedL4Paths"), list) or not all(
        isinstance(p, str) and p.strip() for p in data["bannedL4Paths"]
    ):
        raise ContractRegistryError("core-contracts.json must define 'bannedL4Paths' as a list of non-empty strings")
    if not isinstance(data.get("absorbedCapabilities"), list):
        raise ContractRegistryError("core-contracts.json must define 'absorbedCapabilities' as a list")
    return data


def load_symbol_moves(path: Path | str | None = None) -> dict[str, Any]:
    """Load and validate ``core-symbol-moves.json``."""
    target = Path(path) if path is not None else DEFAULT_SYMBOL_MOVES_PATH
    try:
        data = _read_json_object(target, label="core-symbol-moves.json")
    except ValueError as exc:
        raise ContractRegistryError(str(exc)) from exc

    if data.get("schema") != SYMBOL_MOVES_SCHEMA:
        raise ContractRegistryError(
            f"core-symbol-moves.json schema must be '{SYMBOL_MOVES_SCHEMA}', got {data.get('schema')!r}"
        )
    moves = data.get("moves")
    if not isinstance(moves, list):
        raise ContractRegistryError("core-symbol-moves.json must define 'moves' as a list")
    for idx, entry in enumerate(moves):
        if not isinstance(entry, dict):
            raise ContractRegistryError(f"core-symbol-moves.json moves[{idx}] must be an object")
        for side in ("from", "to"):
            ref = entry.get(side)
            if not isinstance(ref, dict):
                raise ContractRegistryError(
                    f"core-symbol-moves.json moves[{idx}].{side} must be an object with 'file' and 'symbol'"
                )
            if not isinstance(ref.get("file"), str) or not ref["file"].strip():
                raise ContractRegistryError(f"core-symbol-moves.json moves[{idx}].{side}.file must be non-empty")
            if not isinstance(ref.get("symbol"), str) or not ref["symbol"].strip():
                raise ContractRegistryError(f"core-symbol-moves.json moves[{idx}].{side}.symbol must be non-empty")
    return data


def is_valid_plugin_id(plugin_id: str) -> bool:
    """Return ``True`` if ``plugin_id`` matches ``core.<slug>``, ``local.<slug>``, or ``community.<author>.<slug>``."""
    return isinstance(plugin_id, str) and bool(_PLUGIN_ID_RE.match(plugin_id))


def is_valid_namespaced_skill(skill_id: str, expected_plugin_id: str | None = None) -> bool:
    """Return ``True`` if ``skill_id`` is ``<plugin_id>:<kebab-name>``."""
    if not isinstance(skill_id, str) or skill_id.count(":") != 1:
        return False
    pid, name = skill_id.split(":", 1)
    if not is_valid_plugin_id(pid) or not _KEBAB_RE.match(name):
        return False
    if expected_plugin_id is not None and pid != expected_plugin_id:
        return False
    return True


def normalize_repo_rel_path(path: str) -> str | None:
    """Normalize a repo-relative POSIX path, returning ``None`` on absolute paths or traversal."""
    if not isinstance(path, str):
        return None
    raw = path.strip()
    if not raw or "\x00" in raw:
        return None
    if raw.startswith("/") or raw.startswith("\\") or _WINDOWS_ABS_RE.match(raw):
        return None
    posix = raw.replace("\\", "/")
    while posix.startswith("./"):
        posix = posix[2:]
    parts: list[str] = []
    for part in posix.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            return None
        parts.append(part)
    if not parts:
        return None
    return "/".join(parts)


def is_banned_l4_path(target_file: str, core_contracts: dict[str, Any]) -> tuple[bool, str | None]:
    """Return ``(is_banned, matched_rule)`` for an L4 patch target path."""
    norm = normalize_repo_rel_path(target_file)
    if norm is None:
        return True, "<invalid_or_traversal_path>"
    norm_cf = norm.lower()
    banned_list = core_contracts.get("bannedL4Paths", [])
    for rule in banned_list:
        if not isinstance(rule, str):
            continue
        rule_posix = rule.strip().replace("\\", "/")
        while rule_posix.startswith("./"):
            rule_posix = rule_posix[2:]
        is_dir = rule_posix.endswith("/")
        rule_norm = rule_posix.rstrip("/").lower()
        if not rule_norm:
            continue
        if is_dir:
            if norm_cf == rule_norm or norm_cf.startswith(rule_norm + "/"):
                return True, rule
        else:
            if norm_cf == rule_norm:
                return True, rule
            # Also block bare basename shorthand (e.g. "permissions.py") for banned core files.
            rule_base = rule_norm.rsplit("/", 1)[-1]
            if norm_cf == rule_base:
                return True, rule
    return False, None


def match_v1_ui_slot(slot_name: str, core_contracts: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Match a concrete UI slot name against ``core-contracts.json['v1UiSlots']``.

    Supports exact names (e.g. ``header.status``) and ``<mime>`` wildcard slots
    (e.g. ``inbox.card.image/png`` matching ``inbox.card.<mime>``).
    """
    if not isinstance(slot_name, str) or not slot_name.strip():
        return None, None
    slots = core_contracts.get("v1UiSlots", {})
    if slot_name in slots and isinstance(slots[slot_name], dict):
        return slot_name, slots[slot_name]
    for pattern, spec in slots.items():
        if "<mime>" not in pattern or not isinstance(spec, dict):
            continue
        prefix, suffix = pattern.split("<mime>", 1)
        if slot_name.startswith(prefix) and slot_name.endswith(suffix):
            end_idx = len(slot_name) - len(suffix) if suffix else len(slot_name)
            mime_val = slot_name[len(prefix):end_idx]
            if mime_val and ".." not in mime_val and not mime_val.startswith("/"):
                return pattern, spec
    return None, None


def _is_slot_exclusive(slot_entry: dict[str, Any], core_contracts: dict[str, Any]) -> bool:
    if slot_entry.get("exclusive") is True:
        return True
    _, spec = match_v1_ui_slot(str(slot_entry.get("slot", "")), core_contracts)
    if spec is not None and spec.get("exclusive") is True:
        return True
    return False


def _validate_route(route: str, plugin_id: str, reserved_prefixes: list[str]) -> str | None:
    """Return an error message if ``route`` escapes ``/api/plugins/<plugin_id>/*``, else ``None``.

    wp-3qi.2 hardening: percent-encoded traversal (``%2e`` ``%2f`` ``%5c`` ``%00``,
    any hex case) is rejected outright, and the decoded form — up to 3 rounds, so
    double encoding cannot slip through — is re-checked for literal traversal and
    query/fragment characters.
    """
    if not isinstance(route, str) or not route.strip():
        return "route must be a non-empty string"
    if "\x00" in route:
        return f"route {route!r} contains a NUL byte"
    if "\\" in route or ".." in route or "?" in route or "#" in route:
        return f"route {route!r} contains disallowed traversal or query/fragment characters"
    current = route
    for _ in range(3):
        if _PERCENT_TRAVERSAL_RE.search(current):
            return f"route {route!r} contains percent-encoded traversal characters"
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
        if "\x00" in current or ".." in current or "\\" in current or "?" in current or "#" in current:
            return f"route {route!r} decodes to disallowed traversal or query/fragment characters"
    for reserved in reserved_prefixes:
        res_clean = reserved.rstrip("/")
        if route == res_clean or route.startswith(res_clean + "/"):
            return f"route {route!r} shadows reserved core prefix '{res_clean}'"
    fence = f"/api/plugins/{plugin_id}/"
    if not route.startswith(fence) or len(route) <= len(fence):
        return f"route {route!r} must be fenced under '{fence}*'"
    return None


def resolve_symbol_move(
    target_file: str,
    anchor_symbol: str,
    symbol_moves: dict[str, Any],
) -> dict[str, Any]:
    """Deterministically remap an L4 ``(file, symbol)`` anchor using ``core-symbol-moves.json``.

    Follows multi-hop move chains with cycle detection.
    """
    norm_file = normalize_repo_rel_path(target_file) or target_file.replace("\\", "/")
    orig = {"file": norm_file, "symbol": anchor_symbol}
    moves = symbol_moves.get("moves", []) if isinstance(symbol_moves, dict) else []

    index: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in moves:
        if not isinstance(entry, dict):
            continue
        frm = entry.get("from")
        to = entry.get("to")
        if not isinstance(frm, dict) or not isinstance(to, dict):
            continue
        f_file = normalize_repo_rel_path(str(frm.get("file", ""))) or str(frm.get("file", "")).replace("\\", "/")
        f_sym = str(frm.get("symbol", ""))
        if f_file and f_sym:
            index[(f_file.lower(), f_sym)] = entry

    cur_file = norm_file
    cur_sym = anchor_symbol
    visited: set[tuple[str, str]] = {(cur_file.lower(), cur_sym)}
    hops: list[dict[str, Any]] = []
    cycle_detected = False

    while True:
        key = (cur_file.lower(), cur_sym)
        entry = index.get(key)
        if entry is None:
            break
        to = entry["to"]
        next_file = normalize_repo_rel_path(str(to.get("file", ""))) or str(to.get("file", "")).replace("\\", "/")
        next_sym = str(to.get("symbol", ""))
        next_key = (next_file.lower(), next_sym)
        hops.append(entry)
        if next_key in visited:
            cycle_detected = True
            cur_file, cur_sym = next_file, next_sym
            break
        visited.add(next_key)
        cur_file, cur_sym = next_file, next_sym

    return {
        "moved": bool(hops),
        "original": orig,
        "resolved": {"file": cur_file, "symbol": cur_sym},
        "hops": hops,
        "cycle_detected": cycle_detected,
    }


# ---------------------------------------------------------------------------
# wp-3qi.8: theme token/swatch validators (strict CSS-injection rejection)
# ---------------------------------------------------------------------------


def normalize_theme_token_key(key: Any) -> str | None:
    """Map a manifest token key to its canonical camelCase allowlist name.

    Accepts ``camelCase`` (``borderStrong``) and ``--kebab-case``
    (``--border-strong``, ``--surface-2``) spellings. Returns ``None`` when
    the key is not a plausible token name at all; callers still verify the
    result against :data:`ALLOWED_THEME_TOKENS`.
    """
    if not isinstance(key, str):
        return None
    raw = key.strip()
    if raw.startswith("--"):
        raw = raw[2:]
    if not raw or not _THEME_TOKEN_KEY_RE.match(raw):
        return None
    if "-" not in raw:
        return raw
    parts = [p for p in raw.split("-") if p]
    if not parts:
        return None
    return parts[0].lower() + "".join(p[:1].upper() + p[1:].lower() for p in parts[1:])


def is_safe_css_color(value: Any) -> bool:
    """True only for strict ``#RGB``/``#RRGGBB``/``#RRGGBBAA`` or
    ``rgb()/rgba()/hsl()/hsla()`` values with numeric/percentage arguments."""
    if not isinstance(value, str):
        return False
    v = value.strip()
    if not v:
        return False
    if _HEX_COLOR_RE.match(v):
        return True
    m = _FUNC_COLOR_RE.match(v)
    if m is None:
        return False
    args = [tok for tok in re.split(r"[,\s]+", m.group(1).strip()) if tok]
    if len(args) not in (3, 4):
        return False
    return all(_FUNC_COLOR_ARG_RE.match(a) for a in args)


def is_safe_theme_length(value: Any) -> bool:
    """True only for ``0`` or a strict ``<number>px|rem|em`` length."""
    if not isinstance(value, str):
        return False
    return value == "0" or bool(_THEME_LENGTH_RE.match(value))


def _has_forbidden_css_payload(value: str) -> bool:
    """True when *value* carries control characters or injection substrings."""
    if not isinstance(value, str):
        return True
    if _THEME_CONTROL_RE.search(value):
        return True
    lowered = value.lower()
    return any(tok in lowered for tok in _THEME_FORBIDDEN_SUBSTRINGS)


def _split_top_level_commas(text: str) -> list[str] | None:
    """Split on commas outside parentheses; ``None`` on unbalanced parens."""
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return None
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if depth != 0:
        return None
    parts.append("".join(cur).strip())
    return [p for p in parts if p]


def is_safe_theme_swatch(value: Any) -> bool:
    """True only for a solid allowlisted colour or a
    ``linear-gradient(<angle|to-direction>, <colour stop>, ...)`` built only
    from allowlisted colours. ``url()``, ``expression()``, ``var()``, ``;``,
    braces, angle brackets and comment markers are rejected anywhere."""
    if not isinstance(value, str):
        return False
    v = value.strip()
    if not v or _has_forbidden_css_payload(v):
        return False
    if is_safe_css_color(v):
        return True
    prefix = "linear-gradient("
    if not v.startswith(prefix) or not v.endswith(")"):
        return False
    parts = _split_top_level_commas(v[len(prefix):-1])
    if parts is None or len(parts) < 2:
        return False
    head = parts[0]
    if not (_GRADIENT_ANGLE_RE.match(head) or _GRADIENT_DIRECTION_RE.match(head)):
        return False
    for stop in parts[1:]:
        m = _GRADIENT_STOP_POS_RE.match(stop)
        colour = m.group(1) if m else stop
        if not is_safe_css_color(colour):
            return False
    return True


def _validate_themes(themes: Any, field: str, err) -> None:
    """Validate ``contributes.themes`` against the strict token allowlist.

    Emits granular error codes (``INVALID_THEME_ID``, ``RESERVED_THEME_ID``,
    ``INVALID_THEME_TOKEN_VALUE``, ``INVALID_THEME_SWATCH``, ...) through the
    caller's ``err(code, field, message)`` sink. Zero plugin code runs here.
    """
    if not isinstance(themes, list):
        err("INVALID_THEMES", field, "contributes.themes must be a list of theme objects")
        return
    if not themes:
        err("INVALID_THEMES", field, "contributes.themes must be a non-empty list when present")
        return
    if len(themes) > MAX_THEMES_PER_PLUGIN:
        err(
            "TOO_MANY_THEMES",
            field,
            f"a plugin may contribute at most {MAX_THEMES_PER_PLUGIN} themes, got {len(themes)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, theme in enumerate(themes):
        tfield = f"{field}[{idx}]"
        if not isinstance(theme, dict):
            err("INVALID_THEME", tfield, "theme entry must be an object")
            continue

        # id: kebab-case slug, not reserved, unique within the manifest.
        tid = theme.get("id")
        if not isinstance(tid, str) or not _THEME_ID_RE.match(tid):
            err(
                "INVALID_THEME_ID",
                f"{tfield}.id",
                f"theme id {tid!r} must match '^[a-z0-9][a-z0-9-]{{1,47}}$'",
            )
        elif tid in RESERVED_THEME_IDS:
            err(
                "RESERVED_THEME_ID",
                f"{tfield}.id",
                f"theme id {tid!r} is a reserved built-in palette id",
            )
        elif tid in seen_ids:
            err(
                "DUPLICATE_THEME_ID",
                f"{tfield}.id",
                f"theme id {tid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(tid)

        # label: required, bounded, no angle brackets.
        label = theme.get("label")
        if (
            not isinstance(label, str)
            or not label.strip()
            or len(label) > 64
            or "<" in label
            or ">" in label
        ):
            err(
                "INVALID_THEME_LABEL",
                f"{tfield}.label",
                "label must be a non-empty string <= 64 chars without '<' or '>'",
            )

        # blurb: optional, bounded, no angle brackets.
        if "blurb" in theme:
            blurb = theme["blurb"]
            if not isinstance(blurb, str) or len(blurb) > 140 or "<" in blurb or ">" in blurb:
                err(
                    "INVALID_THEME_BLURB",
                    f"{tfield}.blurb",
                    "blurb must be a string <= 140 chars without '<' or '>'",
                )

        # scheme: strictly dark|light.
        scheme = theme.get("scheme")
        if scheme not in ("dark", "light"):
            err(
                "INVALID_THEME_SCHEME",
                f"{tfield}.scheme",
                f"scheme must be 'dark' or 'light', got {scheme!r}",
            )

        # pairId: optional kebab-case partner theme id.
        if "pairId" in theme:
            pair = theme["pairId"]
            if not isinstance(pair, str) or not _THEME_ID_RE.match(pair):
                err(
                    "INVALID_THEME_PAIR_ID",
                    f"{tfield}.pairId",
                    "pairId must be a kebab-case theme id slug",
                )

        # metaColor: optional strict hex.
        if "metaColor" in theme:
            meta = theme["metaColor"]
            if not isinstance(meta, str) or not _THEME_META_COLOR_RE.match(meta):
                err(
                    "INVALID_THEME_META_COLOR",
                    f"{tfield}.metaColor",
                    "metaColor must be a strict hex color (#RGB/#RRGGBB/#RRGGBBAA)",
                )

        # swatch: optional solid colour or restricted linear-gradient.
        if "swatch" in theme and not is_safe_theme_swatch(theme["swatch"]):
            err(
                "INVALID_THEME_SWATCH",
                f"{tfield}.swatch",
                "swatch must be a solid allowlisted colour or linear-gradient(...) "
                "of allowlisted colours; url()/expression()/var()/; < > are rejected",
            )

        # tokens: required, allowlisted names, typed values, injection-free.
        tokens = theme.get("tokens")
        if not isinstance(tokens, dict) or not tokens:
            err(
                "INVALID_THEME_TOKENS",
                f"{tfield}.tokens",
                "tokens must be a non-empty object of allowlisted token names",
            )
            continue
        present: set[str] = set()
        for key, value in tokens.items():
            canon = normalize_theme_token_key(key)
            if canon is None or canon not in ALLOWED_THEME_TOKENS:
                err(
                    "INVALID_THEME_TOKEN_NAME",
                    f"{tfield}.tokens.{key}",
                    f"theme token {key!r} is not in the allowed token allowlist",
                )
                continue
            spec = ALLOWED_THEME_TOKENS[canon]
            if not isinstance(value, str):
                err(
                    "INVALID_THEME_TOKEN_VALUE",
                    f"{tfield}.tokens.{key}",
                    "token value must be a string",
                )
                continue
            if _has_forbidden_css_payload(value):
                err(
                    "INVALID_THEME_TOKEN_VALUE",
                    f"{tfield}.tokens.{key}",
                    f"token value for {key!r} contains forbidden CSS payload characters",
                )
                continue
            if spec["type"] == "color":
                if not is_safe_css_color(value):
                    err(
                        "INVALID_THEME_TOKEN_VALUE",
                        f"{tfield}.tokens.{key}",
                        f"token value {value!r} is not a strict hex/rgb/rgba/hsl/hsla colour",
                    )
                    continue
            elif not is_safe_theme_length(value):
                err(
                    "INVALID_THEME_TOKEN_VALUE",
                    f"{tfield}.tokens.{key}",
                    f"token value {value!r} is not a strict length (px/rem/em) or 0",
                )
                continue
            present.add(canon)
        for req in REQUIRED_THEME_COLOR_TOKENS:
            if req not in present:
                err(
                    "MISSING_THEME_TOKEN",
                    f"{tfield}.tokens",
                    f"required theme token {req!r} is missing",
                )


def _is_safe_bounded_text(
    value: Any,
    *,
    max_len: int,
    allow_empty: bool = False,
    forbid_angles: bool = True,
) -> bool:
    if not isinstance(value, str):
        return False
    if not allow_empty and not value.strip():
        return False
    if len(value) > max_len:
        return False
    if _THEME_CONTROL_RE.search(value):
        return False
    if forbid_angles and ("<" in value or ">" in value):
        return False
    return True


def _validate_safe_rel_asset_path(
    entry: Any,
    *,
    label: str,
    allowed_exts: tuple[str, ...],
) -> str | None:
    """Validate a safe relative asset path (no scheme, query/fragment, or traversal)."""
    if not isinstance(entry, str):
        return f"{label} must be a string"
    if _THEME_CONTROL_RE.search(entry):
        return f"{label} {entry!r} must not contain control characters"
    raw = entry.strip()
    if not raw:
        return f"{label} {entry!r} must be a non-empty relative path"
    if _URI_SCHEME_RE.match(raw):
        return f"{label} {entry!r} must not include a URI scheme"
    if "?" in raw or "#" in raw:
        return f"{label} {entry!r} must not include query or fragment characters"
    current = raw
    for _ in range(3):
        if _PERCENT_TRAVERSAL_RE.search(current):
            return f"{label} {entry!r} contains percent-encoded traversal characters"
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
        if ".." in current or "\\" in current or _THEME_CONTROL_RE.search(current):
            return f"{label} {entry!r} decodes to disallowed traversal characters"
    norm = normalize_repo_rel_path(raw)
    if norm is None:
        return f"{label} {entry!r} must be a safe relative path without '..'"
    if not norm.lower().endswith(allowed_exts):
        ext_list = ", ".join(repr(ext) for ext in allowed_exts)
        return f"{label} {entry!r} must end with one of {ext_list}"
    return None


def _validate_chat_card_entry(entry: Any) -> str | None:
    """Validate a ``contributes.chatCards[].entry`` path (relative ``.html``, no scheme/traversal)."""
    return _validate_safe_rel_asset_path(entry, label="chatCard entry", allowed_exts=(".html",))


def _validate_chat_cards(chat_cards: Any, field: str, err) -> None:
    """Validate ``contributes.chatCards`` (sandboxed iframe thread card renderers)."""
    if not isinstance(chat_cards, list):
        err("INVALID_CHAT_CARDS", field, "contributes.chatCards must be a list")
        return
    if len(chat_cards) > MAX_CHAT_CARDS_PER_PLUGIN:
        err(
            "TOO_MANY_CHAT_CARDS",
            field,
            f"a plugin may contribute at most {MAX_CHAT_CARDS_PER_PLUGIN} chatCards, got {len(chat_cards)}",
        )
        return

    seen_ids: set[str] = set()
    seen_fences: set[str] = set()
    for idx, card in enumerate(chat_cards):
        cfield = f"{field}[{idx}]"
        if not isinstance(card, dict):
            err("INVALID_CHAT_CARD", cfield, "chatCard entry must be an object")
            continue

        cid = card.get("id")
        if not isinstance(cid, str) or not _WAVE1_ID_RE.fullmatch(cid):
            err(
                "INVALID_CHAT_CARD_ID",
                f"{cfield}.id",
                f"chatCard id {cid!r} must match '^[a-z0-9][a-z0-9-]{{1,47}}$'",
            )
        elif cid in seen_ids:
            err(
                "DUPLICATE_CHAT_CARD_ID",
                f"{cfield}.id",
                f"chatCard id {cid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(cid)

        fence = card.get("fence")
        if not isinstance(fence, str) or not _WAVE1_ID_RE.fullmatch(fence):
            err(
                "INVALID_CHAT_CARD_FENCE",
                f"{cfield}.fence",
                f"chatCard fence {fence!r} must match '^[a-z0-9][a-z0-9-]{{1,47}}$'",
            )
        elif fence in RESERVED_CHAT_CARD_FENCES:
            err(
                "RESERVED_CHAT_CARD_FENCE",
                f"{cfield}.fence",
                f"chatCard fence {fence!r} collides with a reserved built-in fence tag",
            )
        elif fence in seen_fences:
            err(
                "DUPLICATE_CHAT_CARD_FENCE",
                f"{cfield}.fence",
                f"chatCard fence {fence!r} is declared more than once in this manifest",
            )
        else:
            seen_fences.add(fence)

        if "slot" in card and card["slot"] != "thread.card":
            err(
                "INVALID_CHAT_CARD_SLOT",
                f"{cfield}.slot",
                f"chatCard slot must be 'thread.card', got {card['slot']!r}",
            )

        if "mode" in card and card["mode"] != "sandboxed-iframe":
            err(
                "INVALID_CHAT_CARD_MODE",
                f"{cfield}.mode",
                f"chatCard mode must be 'sandboxed-iframe', got {card['mode']!r}",
            )

        entry_err = _validate_chat_card_entry(card.get("entry"))
        if entry_err is not None:
            err("INVALID_CHAT_CARD_ENTRY", f"{cfield}.entry", entry_err)

        if "title" in card and not _is_safe_bounded_text(card["title"], max_len=80):
            err(
                "INVALID_CHAT_CARD_TITLE",
                f"{cfield}.title",
                "title must be a non-empty string <= 80 chars without '<', '>', or control characters",
            )

        if "maxHeightPx" in card:
            mh = card["maxHeightPx"]
            if isinstance(mh, bool) or not isinstance(mh, int) or mh < 60 or mh > 2400:
                err(
                    "INVALID_CHAT_CARD_MAX_HEIGHT",
                    f"{cfield}.maxHeightPx",
                    f"maxHeightPx must be an integer between 60 and 2400, got {mh!r}",
                )


def _is_valid_cron_5field(cron: Any) -> bool:
    if not isinstance(cron, str) or _THEME_CONTROL_RE.search(cron):
        return False
    parts = cron.strip().split()
    if len(parts) != 5:
        return False
    return all(_CRON_FIELD_RE.fullmatch(part) is not None for part in parts)


def _validate_schedules(schedules: Any, field: str, err) -> None:
    """Validate ``contributes.schedules`` (declarative cron entries targeting RPC methods)."""
    if not isinstance(schedules, list):
        err("INVALID_SCHEDULES", field, "contributes.schedules must be a list")
        return
    if len(schedules) > MAX_SCHEDULES_PER_PLUGIN:
        err(
            "TOO_MANY_SCHEDULES",
            field,
            f"a plugin may contribute at most {MAX_SCHEDULES_PER_PLUGIN} schedules, got {len(schedules)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, sched in enumerate(schedules):
        sfield = f"{field}[{idx}]"
        if not isinstance(sched, dict):
            err("INVALID_SCHEDULE", sfield, "schedule entry must be an object")
            continue

        sid = sched.get("id")
        if not isinstance(sid, str) or not _WAVE1_ID_RE.fullmatch(sid):
            err(
                "INVALID_SCHEDULE_ID",
                f"{sfield}.id",
                f"schedule id {sid!r} must match '^[a-z0-9][a-z0-9-]{{1,47}}$'",
            )
        elif sid in seen_ids:
            err(
                "DUPLICATE_SCHEDULE_ID",
                f"{sfield}.id",
                f"schedule id {sid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(sid)

        cron = sched.get("cron")
        if not _is_valid_cron_5field(cron):
            err(
                "INVALID_SCHEDULE_CRON",
                f"{sfield}.cron",
                f"schedule cron {cron!r} must be a valid 5-field cron expression using [0-9*/,-]+ only",
            )

        action = sched.get("action")
        if not isinstance(action, str) or not _RPC_ACTION_RE.fullmatch(action):
            err(
                "INVALID_SCHEDULE_ACTION",
                f"{sfield}.action",
                f"schedule action {action!r} must match '^rpc:[a-zA-Z0-9_][a-zA-Z0-9_.-]{{0,63}}$'",
            )

        if "description" in sched and not _is_safe_bounded_text(
            sched["description"], max_len=200, allow_empty=True, forbid_angles=False
        ):
            err(
                "INVALID_SCHEDULE_DESCRIPTION",
                f"{sfield}.description",
                "description must be a string <= 200 chars without control characters",
            )

        if "enabledByDefault" in sched and not isinstance(sched["enabledByDefault"], bool):
            err(
                "INVALID_SCHEDULE_ENABLED",
                f"{sfield}.enabledByDefault",
                "enabledByDefault must be a boolean",
            )

        if "offlinePolicy" in sched and (
            not isinstance(sched["offlinePolicy"], str)
            or sched["offlinePolicy"] not in SCHEDULE_OFFLINE_POLICIES
        ):
            err(
                "INVALID_SCHEDULE_OFFLINE_POLICY",
                f"{sfield}.offlinePolicy",
                f"offlinePolicy must be one of {sorted(SCHEDULE_OFFLINE_POLICIES)}, got {sched['offlinePolicy']!r}",
            )

        if "minGapSec" in sched:
            gap = sched["minGapSec"]
            if isinstance(gap, bool) or not isinstance(gap, int) or gap < 0 or gap > 86400:
                err(
                    "INVALID_SCHEDULE_MIN_GAP",
                    f"{sfield}.minGapSec",
                    f"minGapSec must be an integer between 0 and 86400, got {gap!r}",
                )


def _validate_jobs(jobs: Any, field: str, err) -> None:
    """Validate ``contributes.jobs`` (wp-3qi.18 ``jobs.async`` background jobs).

    Every job is a scoped ``rpc:<method>`` call the Core job runner enqueues as
    ``plugin:<plugin_id>:<job_id>``. Type guards short-circuit on ``isinstance``
    first so unhashable values (list/dict) can never raise ``TypeError`` in the
    membership tests, and ``bool`` is rejected wherever an ``int`` is required
    (``True`` is not a timeout budget).
    """
    if not isinstance(jobs, list):
        err("INVALID_JOBS", field, "contributes.jobs must be a list")
        return
    if len(jobs) > MAX_JOBS_PER_PLUGIN:
        err(
            "TOO_MANY_JOBS",
            field,
            f"a plugin may contribute at most {MAX_JOBS_PER_PLUGIN} jobs, got {len(jobs)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, job in enumerate(jobs):
        jfield = f"{field}[{idx}]"
        if not isinstance(job, dict):
            err("INVALID_JOB", jfield, "job entry must be an object")
            continue

        jid = job.get("id")
        if not isinstance(jid, str) or not _JOB_ID_RE.fullmatch(jid):
            err(
                "INVALID_JOB_ID",
                f"{jfield}.id",
                f"job id {jid!r} must match '^[a-z0-9][a-z0-9_-]{{0,47}}$'",
            )
        elif jid in seen_ids:
            err(
                "DUPLICATE_JOB_ID",
                f"{jfield}.id",
                f"job id {jid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(jid)

        action = job.get("action")
        if not isinstance(action, str) or not _JOB_RPC_ACTION_RE.fullmatch(action):
            err(
                "INVALID_JOB_ACTION",
                f"{jfield}.action",
                f"job action {action!r} must match '^rpc:[a-zA-Z0-9_][a-zA-Z0-9_.-]{{0,75}}$' (5..80 chars)",
            )

        # ``isinstance`` first: an unhashable lane must fail the check, not raise.
        if "lane" in job:
            lane = job["lane"]
            if not isinstance(lane, str) or lane not in JOB_LANES:
                err(
                    "INVALID_JOB_LANE",
                    f"{jfield}.lane",
                    f"lane must be one of {sorted(JOB_LANES)}, got {lane!r}",
                )

        for key, low, high, code in (
            ("timeoutSec", 1, 3600, "INVALID_JOB_TIMEOUT"),
            ("maxRetries", 0, 10, "INVALID_JOB_MAX_RETRIES"),
            ("concurrency", 1, 4, "INVALID_JOB_CONCURRENCY"),
        ):
            if key in job:
                val = job[key]
                if isinstance(val, bool) or not isinstance(val, int) or val < low or val > high:
                    err(
                        code,
                        f"{jfield}.{key}",
                        f"{key} must be an integer between {low} and {high}, got {val!r}",
                    )

        if "description" in job and not _is_safe_bounded_text(
            job["description"], max_len=200, allow_empty=False, forbid_angles=False
        ):
            err(
                "INVALID_JOB_DESCRIPTION",
                f"{jfield}.description",
                "description must be a non-empty string <= 200 chars without control characters",
            )


def _validate_signal_list(signals: Any, field: str, code: str, err, *, require_non_empty: bool) -> None:
    if not isinstance(signals, list) or (require_non_empty and not signals):
        err(
            code,
            field,
            f"must be a {'non-empty ' if require_non_empty else ''}list of signals in {sorted(VALID_NOTIFIER_SIGNALS)}",
        )
        return
    seen: set[str] = set()
    for sidx, sig in enumerate(signals):
        if not isinstance(sig, str) or sig not in VALID_NOTIFIER_SIGNALS:
            err(
                code,
                f"{field}[{sidx}]",
                f"signal {sig!r} must be one of {sorted(VALID_NOTIFIER_SIGNALS)}",
            )
        elif sig in seen:
            err(
                code,
                f"{field}[{sidx}]",
                f"signal {sig!r} is duplicated",
            )
        else:
            seen.add(sig)


def _validate_notifiers(notifiers: Any, field: str, err) -> None:
    """Validate ``contributes.notifiers`` (unified ``notifier.v1`` alert sinks)."""
    if not isinstance(notifiers, list):
        err("INVALID_NOTIFIERS", field, "contributes.notifiers must be a list")
        return
    if len(notifiers) > MAX_NOTIFIERS_PER_PLUGIN:
        err(
            "TOO_MANY_NOTIFIERS",
            field,
            f"a plugin may contribute at most {MAX_NOTIFIERS_PER_PLUGIN} notifiers, got {len(notifiers)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, notif in enumerate(notifiers):
        nfield = f"{field}[{idx}]"
        if not isinstance(notif, dict):
            err("INVALID_NOTIFIER", nfield, "notifier entry must be an object")
            continue

        nid = notif.get("id")
        if not isinstance(nid, str) or not _WAVE1_ID_RE.fullmatch(nid):
            err(
                "INVALID_NOTIFIER_ID",
                f"{nfield}.id",
                f"notifier id {nid!r} must match '^[a-z0-9][a-z0-9-]{{1,47}}$'",
            )
        elif nid in seen_ids:
            err(
                "DUPLICATE_NOTIFIER_ID",
                f"{nfield}.id",
                f"notifier id {nid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(nid)

        if not _is_safe_bounded_text(notif.get("name"), max_len=64):
            err(
                "INVALID_NOTIFIER_NAME",
                f"{nfield}.name",
                "name must be a non-empty string <= 64 chars without '<', '>', or control characters",
            )

        _validate_signal_list(
            notif.get("signals"),
            f"{nfield}.signals",
            "INVALID_NOTIFIER_SIGNALS",
            err,
            require_non_empty=True,
        )

        action = notif.get("action")
        if not isinstance(action, str) or not _RPC_ACTION_RE.fullmatch(action):
            err(
                "INVALID_NOTIFIER_ACTION",
                f"{nfield}.action",
                f"notifier action {action!r} must match '^rpc:[a-zA-Z0-9_][a-zA-Z0-9_.-]{{0,63}}$'",
            )

        if "cooldownSec" in notif:
            cd = notif["cooldownSec"]
            if isinstance(cd, bool) or not isinstance(cd, int) or cd < 0 or cd > 86400:
                err(
                    "INVALID_NOTIFIER_COOLDOWN",
                    f"{nfield}.cooldownSec",
                    f"cooldownSec must be an integer between 0 and 86400, got {cd!r}",
                )

        if "quietHours" in notif:
            qh = notif["quietHours"]
            qh_field = f"{nfield}.quietHours"
            if not isinstance(qh, dict):
                err("INVALID_NOTIFIER_QUIET_HOURS", qh_field, "quietHours must be an object")
            else:
                for hour_key in ("startHour", "endHour"):
                    hr = qh.get(hour_key)
                    if isinstance(hr, bool) or not isinstance(hr, int) or hr < 0 or hr > 23:
                        err(
                            "INVALID_NOTIFIER_QUIET_HOURS",
                            f"{qh_field}.{hour_key}",
                            f"{hour_key} must be an integer between 0 and 23, got {hr!r}",
                        )
                if "bypassSignals" in qh:
                    _validate_signal_list(
                        qh["bypassSignals"],
                        f"{qh_field}.bypassSignals",
                        "INVALID_NOTIFIER_QUIET_HOURS",
                        err,
                        require_non_empty=False,
                    )

        if "offlinePolicy" in notif and (
            not isinstance(notif["offlinePolicy"], str)
            or notif["offlinePolicy"] not in NOTIFIER_OFFLINE_POLICIES
        ):
            err(
                "INVALID_NOTIFIER_OFFLINE_POLICY",
                f"{nfield}.offlinePolicy",
                f"offlinePolicy must be one of {sorted(NOTIFIER_OFFLINE_POLICIES)}, got {notif['offlinePolicy']!r}",
            )


def _validate_saved_views(saved_views: Any, field: str, err) -> None:
    """Validate ``contributes.savedViews`` (pure declarative Beads/Tasks view presets)."""
    if not isinstance(saved_views, list):
        err("INVALID_SAVED_VIEWS", field, "contributes.savedViews must be a list")
        return
    if len(saved_views) > MAX_SAVED_VIEWS_PER_PLUGIN:
        err(
            "TOO_MANY_SAVED_VIEWS",
            field,
            f"a plugin may contribute at most {MAX_SAVED_VIEWS_PER_PLUGIN} savedViews, got {len(saved_views)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, view in enumerate(saved_views):
        vfield = f"{field}[{idx}]"
        if not isinstance(view, dict):
            err("INVALID_SAVED_VIEW", vfield, "savedView entry must be an object")
            continue

        vid = view.get("id")
        if not isinstance(vid, str) or not _WAVE1_ID_RE.fullmatch(vid):
            err(
                "INVALID_SAVED_VIEW_ID",
                f"{vfield}.id",
                f"savedView id {vid!r} must match '^[a-z0-9][a-z0-9-]{{1,47}}$'",
            )
        elif vid in RESERVED_SAVED_VIEW_IDS:
            err(
                "RESERVED_SAVED_VIEW_ID",
                f"{vfield}.id",
                f"savedView id {vid!r} collides with a reserved built-in view id",
            )
        elif vid in seen_ids:
            err(
                "DUPLICATE_SAVED_VIEW_ID",
                f"{vfield}.id",
                f"savedView id {vid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(vid)

        if not _is_safe_bounded_text(view.get("label"), max_len=64):
            err(
                "INVALID_SAVED_VIEW_LABEL",
                f"{vfield}.label",
                "label must be a non-empty string <= 64 chars without '<', '>', or control characters",
            )

        if "description" in view and not _is_safe_bounded_text(
            view["description"], max_len=160, allow_empty=True
        ):
            err(
                "INVALID_SAVED_VIEW_DESCRIPTION",
                f"{vfield}.description",
                "description must be a string <= 160 chars without '<', '>', or control characters",
            )

        if "layout" in view and (
            not isinstance(view["layout"], str) or view["layout"] not in SAVED_VIEW_LAYOUTS
        ):
            err(
                "INVALID_SAVED_VIEW_LAYOUT",
                f"{vfield}.layout",
                f"layout must be one of {sorted(SAVED_VIEW_LAYOUTS)}, got {view['layout']!r}",
            )

        if "groupBy" in view and (
            not isinstance(view["groupBy"], str) or view["groupBy"] not in SAVED_VIEW_GROUP_BY
        ):
            err(
                "INVALID_SAVED_VIEW_GROUP_BY",
                f"{vfield}.groupBy",
                f"groupBy must be one of {sorted(SAVED_VIEW_GROUP_BY)}, got {view['groupBy']!r}",
            )

        if "sortBy" in view and (
            not isinstance(view["sortBy"], str) or view["sortBy"] not in SAVED_VIEW_SORT_BY
        ):
            err(
                "INVALID_SAVED_VIEW_SORT_BY",
                f"{vfield}.sortBy",
                f"sortBy must be one of {sorted(SAVED_VIEW_SORT_BY)}, got {view['sortBy']!r}",
            )

        filters = view.get("filters")
        ffield = f"{vfield}.filters"
        if not isinstance(filters, dict):
            err("INVALID_SAVED_VIEW_FILTERS", ffield, "filters must be an object")
            continue
        for fkey, fval in filters.items():
            if fkey not in SAVED_VIEW_FILTER_KEYS:
                err(
                    "UNKNOWN_SAVED_VIEW_FILTER_KEY",
                    f"{ffield}.{fkey}",
                    f"unknown filter key {fkey!r}; allowed keys: {sorted(SAVED_VIEW_FILTER_KEYS)}",
                )
                continue
            if fkey == "status":
                if not isinstance(fval, list) or not all(
                    isinstance(s, str) and s in SAVED_VIEW_STATUSES for s in fval
                ):
                    err(
                        "INVALID_SAVED_VIEW_FILTER",
                        f"{ffield}.status",
                        f"status must be a list of values in {sorted(SAVED_VIEW_STATUSES)}",
                    )
            elif fkey == "priority":
                if not isinstance(fval, list) or not all(
                    not isinstance(p, bool) and isinstance(p, int) and 0 <= p <= 4 for p in fval
                ):
                    err(
                        "INVALID_SAVED_VIEW_FILTER",
                        f"{ffield}.priority",
                        "priority must be a list of integers between 0 and 4",
                    )
            elif fkey == "labels":
                if not isinstance(fval, list) or not all(
                    isinstance(lbl, str) and _SAVED_VIEW_LABEL_RE.fullmatch(lbl) is not None for lbl in fval
                ):
                    err(
                        "INVALID_SAVED_VIEW_FILTER",
                        f"{ffield}.labels",
                        "labels must be a list of safe label strings matching '^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,63}$'",
                    )
            elif fkey == "issueTypes":
                if not isinstance(fval, list) or not all(
                    isinstance(it, str) and it in SAVED_VIEW_ISSUE_TYPES for it in fval
                ):
                    err(
                        "INVALID_SAVED_VIEW_FILTER",
                        f"{ffield}.issueTypes",
                        f"issueTypes must be a list of values in {sorted(SAVED_VIEW_ISSUE_TYPES)}",
                    )
            elif fkey == "search":
                if not _is_safe_bounded_text(fval, max_len=120, allow_empty=True):
                    err(
                        "INVALID_SAVED_VIEW_FILTER",
                        f"{ffield}.search",
                        "search must be a string <= 120 chars without '<', '>', or control characters",
                    )
            elif fkey == "hasParent":
                if not isinstance(fval, bool):
                    err(
                        "INVALID_SAVED_VIEW_FILTER",
                        f"{ffield}.hasParent",
                        "hasParent must be a boolean",
                    )


def _is_safe_prompt_template(value: Any, *, max_len: int = 2000) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    if len(value) > max_len:
        return False
    if _PROMPT_TEMPLATE_CONTROL_RE.search(value):
        return False
    return True


def _validate_cockpit_widgets(cockpit_widgets: Any, field: str, err) -> None:
    """Validate ``contributes.cockpitWidgets`` (sandboxed iframe Cockpit widgets)."""
    if not isinstance(cockpit_widgets, list):
        err("INVALID_COCKPIT_WIDGETS", field, "contributes.cockpitWidgets must be a list")
        return
    if len(cockpit_widgets) > MAX_COCKPIT_WIDGETS_PER_PLUGIN:
        err(
            "TOO_MANY_COCKPIT_WIDGETS",
            field,
            f"a plugin may contribute at most {MAX_COCKPIT_WIDGETS_PER_PLUGIN} cockpitWidgets, got {len(cockpit_widgets)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, widget in enumerate(cockpit_widgets):
        wfield = f"{field}[{idx}]"
        if not isinstance(widget, dict):
            err("INVALID_COCKPIT_WIDGET", wfield, "cockpitWidget entry must be an object")
            continue

        wid = widget.get("id")
        if not isinstance(wid, str) or not _WAVE2_ID_RE.fullmatch(wid):
            err(
                "INVALID_COCKPIT_WIDGET_ID",
                f"{wfield}.id",
                f"cockpitWidget id {wid!r} must match '^[a-z0-9][a-z0-9-]{{1,47}}$'",
            )
        elif wid in seen_ids:
            err(
                "DUPLICATE_COCKPIT_WIDGET_ID",
                f"{wfield}.id",
                f"cockpitWidget id {wid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(wid)

        if not _is_safe_bounded_text(widget.get("title"), max_len=64):
            err(
                "INVALID_COCKPIT_WIDGET_TITLE",
                f"{wfield}.title",
                "title must be a non-empty string <= 64 chars without '<', '>', or control characters",
            )

        entry_err = _validate_safe_rel_asset_path(
            widget.get("entry"),
            label="cockpitWidget entry",
            allowed_exts=(".html",),
        )
        if entry_err is not None:
            err("INVALID_COCKPIT_WIDGET_ENTRY", f"{wfield}.entry", entry_err)

        if "slot" in widget and (
            not isinstance(widget["slot"], str) or widget["slot"] != "cockpit.widget"
        ):
            err(
                "INVALID_COCKPIT_WIDGET_SLOT",
                f"{wfield}.slot",
                f"cockpitWidget slot must be 'cockpit.widget', got {widget['slot']!r}",
            )

        if "mode" in widget and (
            not isinstance(widget["mode"], str) or widget["mode"] != "sandboxed-iframe"
        ):
            err(
                "INVALID_COCKPIT_WIDGET_MODE",
                f"{wfield}.mode",
                f"cockpitWidget mode must be 'sandboxed-iframe', got {widget['mode']!r}",
            )

        if "size" in widget and (
            not isinstance(widget["size"], str) or widget["size"] not in COCKPIT_WIDGET_SIZES
        ):
            err(
                "INVALID_COCKPIT_WIDGET_SIZE",
                f"{wfield}.size",
                f"size must be one of {sorted(COCKPIT_WIDGET_SIZES)}, got {widget['size']!r}",
            )

        if "priority" in widget:
            prio = widget["priority"]
            if isinstance(prio, bool) or not isinstance(prio, int) or prio < 0 or prio > 1000:
                err(
                    "INVALID_COCKPIT_WIDGET_PRIORITY",
                    f"{wfield}.priority",
                    f"priority must be an integer between 0 and 1000, got {prio!r}",
                )

        if "refreshSec" in widget:
            rsec = widget["refreshSec"]
            if isinstance(rsec, bool) or not isinstance(rsec, int) or rsec < 5 or rsec > 3600:
                err(
                    "INVALID_COCKPIT_WIDGET_REFRESH_SEC",
                    f"{wfield}.refreshSec",
                    f"refreshSec must be an integer between 5 and 3600, got {rsec!r}",
                )


def _validate_composer_actions(composer_actions: Any, field: str, runtime_kind: Any, err) -> None:
    """Validate ``contributes.composerActions`` (composer/palette actions & slash commands)."""
    if not isinstance(composer_actions, list):
        err("INVALID_COMPOSER_ACTIONS", field, "contributes.composerActions must be a list")
        return
    if len(composer_actions) > MAX_COMPOSER_ACTIONS_PER_PLUGIN:
        err(
            "TOO_MANY_COMPOSER_ACTIONS",
            field,
            f"a plugin may contribute at most {MAX_COMPOSER_ACTIONS_PER_PLUGIN} composerActions, got {len(composer_actions)}",
        )
        return

    seen_ids: set[str] = set()
    seen_slash: set[str] = set()
    for idx, item in enumerate(composer_actions):
        afield = f"{field}[{idx}]"
        if not isinstance(item, dict):
            err("INVALID_COMPOSER_ACTION", afield, "composerAction entry must be an object")
            continue

        aid = item.get("id")
        if not isinstance(aid, str) or not _WAVE2_ID_RE.fullmatch(aid):
            err(
                "INVALID_COMPOSER_ACTION_ID",
                f"{afield}.id",
                f"composerAction id {aid!r} must match '^[a-z0-9][a-z0-9-]{{1,47}}$'",
            )
        elif aid in seen_ids:
            err(
                "DUPLICATE_COMPOSER_ACTION_ID",
                f"{afield}.id",
                f"composerAction id {aid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(aid)

        if not _is_safe_bounded_text(item.get("label"), max_len=48):
            err(
                "INVALID_COMPOSER_ACTION_LABEL",
                f"{afield}.label",
                "label must be a non-empty string <= 48 chars without '<', '>', or control characters",
            )

        if "description" in item and not _is_safe_bounded_text(
            item["description"], max_len=140, allow_empty=True
        ):
            err(
                "INVALID_COMPOSER_ACTION_DESCRIPTION",
                f"{afield}.description",
                "description must be a string <= 140 chars without '<', '>', or control characters",
            )

        if "slashCommand" in item:
            sc = item["slashCommand"]
            if not isinstance(sc, str) or not _SLASH_COMMAND_RE.fullmatch(sc):
                err(
                    "INVALID_COMPOSER_ACTION_SLASH_COMMAND",
                    f"{afield}.slashCommand",
                    f"slashCommand {sc!r} must match '^/[a-z][a-z0-9-]{{1,31}}$'",
                )
            elif sc in RESERVED_SLASH_COMMANDS:
                err(
                    "RESERVED_SLASH_COMMAND",
                    f"{afield}.slashCommand",
                    f"slashCommand {sc!r} collides with a reserved built-in slash command",
                )
            elif sc in seen_slash:
                err(
                    "DUPLICATE_SLASH_COMMAND",
                    f"{afield}.slashCommand",
                    f"slashCommand {sc!r} is declared more than once in this manifest",
                )
            else:
                seen_slash.add(sc)

        if "placement" in item and (
            not isinstance(item["placement"], str)
            or item["placement"] not in COMPOSER_ACTION_PLACEMENTS
        ):
            err(
                "INVALID_COMPOSER_ACTION_PLACEMENT",
                f"{afield}.placement",
                f"placement must be one of {sorted(COMPOSER_ACTION_PLACEMENTS)}, got {item['placement']!r}",
            )

        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in COMPOSER_ACTION_KINDS:
            err(
                "INVALID_COMPOSER_ACTION_KIND",
                f"{afield}.kind",
                f"kind must be one of {sorted(COMPOSER_ACTION_KINDS)}, got {kind!r}",
            )
            continue

        if kind == "prompt_template":
            if not _is_safe_prompt_template(item.get("promptTemplate"), max_len=2000):
                err(
                    "INVALID_COMPOSER_ACTION_PROMPT_TEMPLATE",
                    f"{afield}.promptTemplate",
                    "promptTemplate must be a non-empty string <= 2000 chars without control chars except '\\n'/'\\t'",
                )
            if "action" in item:
                err(
                    "INVALID_COMPOSER_ACTION_FORBIDDEN_ACTION",
                    f"{afield}.action",
                    "composerAction with kind 'prompt_template' must not define 'action'",
                )
        elif kind == "rpc":
            if runtime_kind == "declarative":
                err(
                    "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                    f"{afield}.kind",
                    "declarative runtime plugins execute no code and cannot contribute composerActions with kind 'rpc'",
                )
            action = item.get("action")
            if not isinstance(action, str) or not _RPC_ACTION_RE.fullmatch(action):
                err(
                    "INVALID_COMPOSER_ACTION_RPC",
                    f"{afield}.action",
                    f"composerAction action {action!r} must match '^rpc:[a-zA-Z0-9_][a-zA-Z0-9_.-]{{0,63}}$'",
                )


def _validate_personas(personas: Any, field: str, err) -> None:
    """Validate ``contributes.personas`` (pure declarative persona & avatar packs)."""
    if not isinstance(personas, list):
        err("INVALID_PERSONAS", field, "contributes.personas must be a list")
        return
    if len(personas) > MAX_PERSONAS_PER_PLUGIN:
        err(
            "TOO_MANY_PERSONAS",
            field,
            f"a plugin may contribute at most {MAX_PERSONAS_PER_PLUGIN} personas, got {len(personas)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, persona in enumerate(personas):
        pfield = f"{field}[{idx}]"
        if not isinstance(persona, dict):
            err("INVALID_PERSONA", pfield, "persona entry must be an object")
            continue

        pid = persona.get("id")
        if not isinstance(pid, str) or not _WAVE2_ID_RE.fullmatch(pid):
            err(
                "INVALID_PERSONA_ID",
                f"{pfield}.id",
                f"persona id {pid!r} must match '^[a-z0-9][a-z0-9-]{{1,47}}$'",
            )
        elif pid in RESERVED_PERSONA_IDS:
            err(
                "RESERVED_PERSONA_ID",
                f"{pfield}.id",
                f"persona id {pid!r} collides with a reserved built-in Alpha/persona id",
            )
        elif pid in seen_ids:
            err(
                "DUPLICATE_PERSONA_ID",
                f"{pfield}.id",
                f"persona id {pid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(pid)

        if not _is_safe_bounded_text(persona.get("name"), max_len=48):
            err(
                "INVALID_PERSONA_NAME",
                f"{pfield}.name",
                "name must be a non-empty string <= 48 chars without '<', '>', or control characters",
            )

        if "tagline" in persona and not _is_safe_bounded_text(
            persona["tagline"], max_len=120, allow_empty=True
        ):
            err(
                "INVALID_PERSONA_TAGLINE",
                f"{pfield}.tagline",
                "tagline must be a string <= 120 chars without '<', '>', or control characters",
            )

        if "traits" in persona:
            traits = persona["traits"]
            if (
                not isinstance(traits, list)
                or not (1 <= len(traits) <= 8)
                or not all(_is_safe_bounded_text(t, max_len=32) for t in traits)
            ):
                err(
                    "INVALID_PERSONA_TRAITS",
                    f"{pfield}.traits",
                    "traits must be a list of 1..8 non-empty strings <= 32 chars without '<', '>', or control characters",
                )

        if "accentColor" in persona:
            ac = persona["accentColor"]
            if not isinstance(ac, str) or not _THEME_META_COLOR_RE.fullmatch(ac):
                err(
                    "INVALID_PERSONA_ACCENT_COLOR",
                    f"{pfield}.accentColor",
                    f"accentColor {ac!r} must match '^#[0-9a-fA-F]{{3,8}}$'",
                )

        if "avatarEmoji" in persona and not _is_safe_bounded_text(
            persona["avatarEmoji"], max_len=16
        ):
            err(
                "INVALID_PERSONA_AVATAR_EMOJI",
                f"{pfield}.avatarEmoji",
                "avatarEmoji must be a non-empty string <= 16 chars without '<', '>', or control characters",
            )

        if "avatarAsset" in persona:
            asset_err = _validate_safe_rel_asset_path(
                persona["avatarAsset"],
                label="persona avatarAsset",
                allowed_exts=ALLOWED_PERSONA_AVATAR_EXTS,
            )
            if asset_err is not None:
                err("INVALID_PERSONA_AVATAR_ASSET", f"{pfield}.avatarAsset", asset_err)

        if "promptStyle" in persona and not _is_safe_bounded_text(
            persona["promptStyle"], max_len=600, allow_empty=True
        ):
            err(
                "INVALID_PERSONA_PROMPT_STYLE",
                f"{pfield}.promptStyle",
                "promptStyle must be a string <= 600 chars without '<', '>', or control characters",
            )


# ---------------------------------------------------------------------------
# wp-3qi.15: Wave 3 contribution validators (computeProviders, guideSections,
# onboardingSteps, trayItems, mobileCards). Every enum membership check is
# guarded by isinstance(..., str) first so unhashable list/dict JSON payloads
# can never raise TypeError, and every integer field rejects bool.
# ---------------------------------------------------------------------------


def _is_safe_wave3_markdown(value: Any, *, max_len: int) -> bool:
    """Plain-text markdown guard: bounded length, no HTML angle brackets, and
    control characters limited to '\\n' and '\\t' (NUL, CR and other C0 control
    characters rejected)."""
    if not isinstance(value, str) or not value.strip():
        return False
    if len(value) > max_len:
        return False
    if "<" in value or ">" in value:
        return False
    if _PROMPT_TEMPLATE_CONTROL_RE.search(value):
        return False
    return True


def _validate_wave3_rel_path(entry: Any, *, label: str, allowed_exts: tuple[str, ...]) -> str | None:
    """Validate a Wave 3 safe relative file path (``.md``/``.html`` assets):
    no scheme/drive, no backslash, no '..' traversal, no query/fragment, no
    percent-encoded traversal, and a required file extension."""
    if not isinstance(entry, str):
        return f"{label} must be a string"
    if _THEME_CONTROL_RE.search(entry):
        return f"{label} {entry!r} must not contain control characters"
    raw = entry.strip()
    if not raw:
        return f"{label} {entry!r} must be a non-empty relative path"
    if "\\" in raw:
        return f"{label} {entry!r} must not contain backslashes"
    if _URI_SCHEME_RE.match(raw):
        return f"{label} {entry!r} must not include a URI scheme or drive prefix"
    if "?" in raw or "#" in raw:
        return f"{label} {entry!r} must not include query or fragment characters"
    current = raw
    for _ in range(3):
        if _PERCENT_TRAVERSAL_RE.search(current):
            return f"{label} {entry!r} contains percent-encoded traversal characters"
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
        if ".." in current or "\\" in current or _THEME_CONTROL_RE.search(current):
            return f"{label} {entry!r} decodes to disallowed traversal characters"
    norm = normalize_repo_rel_path(raw)
    if norm is None:
        return f"{label} {entry!r} must be a safe relative path without '..'"
    if not norm.lower().endswith(allowed_exts):
        ext_list = ", ".join(repr(ext) for ext in allowed_exts)
        return f"{label} {entry!r} must end with one of {ext_list}"
    return None


def _validate_internal_nav_href(value: Any, *, label: str, allow_fragment: bool) -> str | None:
    """Validate an in-app navigation target: starts with '/' (or '#' when
    ``allow_fragment``), never '//', '..', a backslash, a URI scheme or
    percent-encoded traversal, and stays bounded in length."""
    if not isinstance(value, str):
        return f"{label} must be a string"
    if _THEME_CONTROL_RE.search(value):
        return f"{label} {value!r} must not contain control characters"
    raw = value.strip()
    if not raw:
        return f"{label} {value!r} must be a non-empty in-app path"
    if len(raw) > _WAVE3_NAV_HREF_MAX_LEN:
        return f"{label} {value!r} must be at most {_WAVE3_NAV_HREF_MAX_LEN} chars"
    if raw.startswith("#"):
        if not allow_fragment:
            return f"{label} {value!r} must start with '/'"
        if len(raw) < 2:
            return f"{label} {value!r} must name a fragment target"
    elif not raw.startswith("/"):
        suffix = " or '#'" if allow_fragment else ""
        return f"{label} {value!r} must start with '/'{suffix}"
    if "//" in raw:
        return f"{label} {value!r} must not contain '//'"
    if ".." in raw:
        return f"{label} {value!r} must not contain '..'"
    if "\\" in raw:
        return f"{label} {value!r} must not contain backslashes"
    if _PERCENT_TRAVERSAL_RE.search(raw):
        return f"{label} {value!r} contains percent-encoded traversal characters"
    return None


def _validate_compute_providers(providers: Any, field: str, err) -> None:
    """Validate ``contributes.computeProviders`` (compute engine adapters).
    The whole array is gated by the caller on runtime.kind == 'subprocess_rpc'
    and the 'compute.provider' contract surface."""
    if not isinstance(providers, list):
        err("INVALID_COMPUTE_PROVIDERS", field, "contributes.computeProviders must be a list")
        return
    if len(providers) > MAX_COMPUTE_PROVIDERS_PER_PLUGIN:
        err(
            "TOO_MANY_COMPUTE_PROVIDERS",
            field,
            f"a plugin may contribute at most {MAX_COMPUTE_PROVIDERS_PER_PLUGIN} computeProviders, got {len(providers)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, provider in enumerate(providers):
        pfield = f"{field}[{idx}]"
        if not isinstance(provider, dict):
            err("INVALID_COMPUTE_PROVIDER", pfield, "computeProvider entry must be an object")
            continue

        pid = provider.get("id")
        if not isinstance(pid, str) or not _WAVE3_ID_RE.fullmatch(pid):
            err(
                "INVALID_COMPUTE_PROVIDER_ID",
                f"{pfield}.id",
                f"computeProvider id {pid!r} must match '^[a-z0-9][a-z0-9_-]{{0,47}}$'",
            )
        elif pid in seen_ids:
            err(
                "DUPLICATE_COMPUTE_PROVIDER_ID",
                f"{pfield}.id",
                f"computeProvider id {pid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(pid)

        if not _is_safe_bounded_text(provider.get("label"), max_len=60):
            err(
                "INVALID_COMPUTE_PROVIDER_LABEL",
                f"{pfield}.label",
                "label must be a non-empty string <= 60 chars without '<', '>', or control characters",
            )

        transport = provider.get("transport")
        if not isinstance(transport, str) or transport not in COMPUTE_PROVIDER_TRANSPORTS:
            err(
                "INVALID_COMPUTE_PROVIDER_TRANSPORT",
                f"{pfield}.transport",
                f"transport must be one of {sorted(COMPUTE_PROVIDER_TRANSPORTS)}, got {transport!r}",
            )

        if "baseUrlPolicy" in provider:
            policy = provider["baseUrlPolicy"]
            if not isinstance(policy, str) or policy not in COMPUTE_PROVIDER_BASE_URL_POLICIES:
                err(
                    "INVALID_COMPUTE_PROVIDER_BASE_URL_POLICY",
                    f"{pfield}.baseUrlPolicy",
                    f"baseUrlPolicy must be one of {sorted(COMPUTE_PROVIDER_BASE_URL_POLICIES)} (default 'localhost_only'), got {policy!r}",
                )

        if "capabilities" not in provider:
            err(
                "INVALID_COMPUTE_PROVIDER_CAPABILITIES",
                f"{pfield}.capabilities",
                f"capabilities must be a non-empty list of unique strings from {sorted(COMPUTE_PROVIDER_CAPABILITIES)}",
            )
        else:
            capabilities = provider["capabilities"]
            if not isinstance(capabilities, list) or not capabilities:
                err(
                    "INVALID_COMPUTE_PROVIDER_CAPABILITIES",
                    f"{pfield}.capabilities",
                    f"capabilities must be a non-empty list of unique strings from {sorted(COMPUTE_PROVIDER_CAPABILITIES)}",
                )
            else:
                seen_caps: set[str] = set()
                for cidx, cap in enumerate(capabilities):
                    if not isinstance(cap, str) or cap not in COMPUTE_PROVIDER_CAPABILITIES:
                        err(
                            "INVALID_COMPUTE_PROVIDER_CAPABILITIES",
                            f"{pfield}.capabilities[{cidx}]",
                            f"capability {cap!r} must be one of {sorted(COMPUTE_PROVIDER_CAPABILITIES)}",
                        )
                    elif cap in seen_caps:
                        err(
                            "DUPLICATE_COMPUTE_PROVIDER_CAPABILITY",
                            f"{pfield}.capabilities[{cidx}]",
                            f"capability {cap!r} is duplicated",
                        )
                    else:
                        seen_caps.add(cap)

        if "maxConcurrency" in provider:
            conc = provider["maxConcurrency"]
            if isinstance(conc, bool) or not isinstance(conc, int) or conc < 1 or conc > 16:
                err(
                    "INVALID_COMPUTE_PROVIDER_MAX_CONCURRENCY",
                    f"{pfield}.maxConcurrency",
                    f"maxConcurrency must be an integer between 1 and 16 (default 2), got {conc!r}",
                )

        hc = provider.get("healthCheckRpc")
        if not isinstance(hc, str) or not _WAVE3_HEALTH_RPC_RE.fullmatch(hc):
            err(
                "INVALID_COMPUTE_PROVIDER_HEALTH_CHECK_RPC",
                f"{pfield}.healthCheckRpc",
                "healthCheckRpc must be an 'rpc:<method>' string of 5..80 chars",
            )


def _validate_guide_sections(guide_sections: Any, field: str, err) -> None:
    """Validate ``contributes.guideSections`` (Living Guide / Glossary / FAQ
    sections). Pure declarative metadata: allowed on both runtimes."""
    if not isinstance(guide_sections, list):
        err("INVALID_GUIDE_SECTIONS", field, "contributes.guideSections must be a list")
        return
    if len(guide_sections) > MAX_GUIDE_SECTIONS_PER_PLUGIN:
        err(
            "TOO_MANY_GUIDE_SECTIONS",
            field,
            f"a plugin may contribute at most {MAX_GUIDE_SECTIONS_PER_PLUGIN} guideSections, got {len(guide_sections)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, section in enumerate(guide_sections):
        sfield = f"{field}[{idx}]"
        if not isinstance(section, dict):
            err("INVALID_GUIDE_SECTION", sfield, "guideSection entry must be an object")
            continue

        sid = section.get("id")
        if not isinstance(sid, str) or not _WAVE3_ID_RE.fullmatch(sid):
            err(
                "INVALID_GUIDE_SECTION_ID",
                f"{sfield}.id",
                f"guideSection id {sid!r} must match '^[a-z0-9][a-z0-9_-]{{0,47}}$'",
            )
        elif sid in seen_ids:
            err(
                "DUPLICATE_GUIDE_SECTION_ID",
                f"{sfield}.id",
                f"guideSection id {sid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(sid)

        if not _is_safe_bounded_text(section.get("title"), max_len=80):
            err(
                "INVALID_GUIDE_SECTION_TITLE",
                f"{sfield}.title",
                "title must be a non-empty string <= 80 chars without '<', '>', or control characters",
            )

        if "section" in section:
            kind = section["section"]
            if not isinstance(kind, str) or kind not in GUIDE_SECTION_KINDS:
                err(
                    "INVALID_GUIDE_SECTION_KIND",
                    f"{sfield}.section",
                    f"section must be one of {sorted(GUIDE_SECTION_KINDS)} (default 'guide'), got {kind!r}",
                )

        if "order" in section:
            order = section["order"]
            if isinstance(order, bool) or not isinstance(order, int) or order < 0 or order > 10000:
                err(
                    "INVALID_GUIDE_SECTION_ORDER",
                    f"{sfield}.order",
                    f"order must be an integer between 0 and 10000 (default 100), got {order!r}",
                )

        if "summary" in section and not _is_safe_bounded_text(section["summary"], max_len=240):
            err(
                "INVALID_GUIDE_SECTION_SUMMARY",
                f"{sfield}.summary",
                "summary must be a non-empty string <= 240 chars without '<', '>', or control characters",
            )

        has_markdown = "markdown" in section
        has_entry = "entry" in section
        if not has_markdown and not has_entry:
            err(
                "INVALID_GUIDE_SECTION_CONTENT",
                sfield,
                "guideSection must define at least one of 'markdown' or 'entry'",
            )
        if has_markdown and not _is_safe_wave3_markdown(section["markdown"], max_len=16000):
            err(
                "INVALID_GUIDE_SECTION_MARKDOWN",
                f"{sfield}.markdown",
                "markdown must be a plain-text string <= 16000 chars without '<', '>', NUL or control characters except '\\n'/'\\t'",
            )
        if has_entry:
            entry_err = _validate_wave3_rel_path(
                section["entry"],
                label="guideSection entry",
                allowed_exts=(".md",),
            )
            if entry_err is not None:
                err("INVALID_GUIDE_SECTION_ENTRY", f"{sfield}.entry", entry_err)


def _validate_onboarding_steps(steps: Any, field: str, err) -> None:
    """Validate ``contributes.onboardingSteps`` (guided onboarding checklists).
    Pure declarative metadata: allowed on both runtimes."""
    if not isinstance(steps, list):
        err("INVALID_ONBOARDING_STEPS", field, "contributes.onboardingSteps must be a list")
        return
    if len(steps) > MAX_ONBOARDING_STEPS_PER_PLUGIN:
        err(
            "TOO_MANY_ONBOARDING_STEPS",
            field,
            f"a plugin may contribute at most {MAX_ONBOARDING_STEPS_PER_PLUGIN} onboardingSteps, got {len(steps)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, step in enumerate(steps):
        stfield = f"{field}[{idx}]"
        if not isinstance(step, dict):
            err("INVALID_ONBOARDING_STEP", stfield, "onboardingStep entry must be an object")
            continue

        sid = step.get("id")
        if not isinstance(sid, str) or not _WAVE3_ID_RE.fullmatch(sid):
            err(
                "INVALID_ONBOARDING_STEP_ID",
                f"{stfield}.id",
                f"onboardingStep id {sid!r} must match '^[a-z0-9][a-z0-9_-]{{0,47}}$'",
            )
        elif sid in seen_ids:
            err(
                "DUPLICATE_ONBOARDING_STEP_ID",
                f"{stfield}.id",
                f"onboardingStep id {sid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(sid)

        if not _is_safe_bounded_text(step.get("title"), max_len=80):
            err(
                "INVALID_ONBOARDING_STEP_TITLE",
                f"{stfield}.title",
                "title must be a non-empty string <= 80 chars without '<', '>', or control characters",
            )

        if not _is_safe_bounded_text(step.get("description"), max_len=320):
            err(
                "INVALID_ONBOARDING_STEP_DESCRIPTION",
                f"{stfield}.description",
                "description must be a non-empty string <= 320 chars without '<', '>', or control characters",
            )

        if "order" in step:
            order = step["order"]
            if isinstance(order, bool) or not isinstance(order, int) or order < 0 or order > 10000:
                err(
                    "INVALID_ONBOARDING_STEP_ORDER",
                    f"{stfield}.order",
                    f"order must be an integer between 0 and 10000 (default 100), got {order!r}",
                )

        if "actionLabel" in step and not _is_safe_bounded_text(step["actionLabel"], max_len=40):
            err(
                "INVALID_ONBOARDING_STEP_ACTION_LABEL",
                f"{stfield}.actionLabel",
                "actionLabel must be a non-empty string <= 40 chars without '<', '>', or control characters",
            )

        if "actionHref" in step:
            href_err = _validate_internal_nav_href(
                step["actionHref"],
                label="onboardingStep actionHref",
                allow_fragment=True,
            )
            if href_err is not None:
                err("INVALID_ONBOARDING_STEP_ACTION_HREF", f"{stfield}.actionHref", href_err)


def _validate_tray_items(tray_items: Any, field: str, runtime_kind: Any, err) -> None:
    """Validate ``contributes.trayItems`` (desktop tray items). 'open_path'
    items are declarative-safe; 'rpc' items strictly require subprocess_rpc."""
    if not isinstance(tray_items, list):
        err("INVALID_TRAY_ITEMS", field, "contributes.trayItems must be a list")
        return
    if len(tray_items) > MAX_TRAY_ITEMS_PER_PLUGIN:
        err(
            "TOO_MANY_TRAY_ITEMS",
            field,
            f"a plugin may contribute at most {MAX_TRAY_ITEMS_PER_PLUGIN} trayItems, got {len(tray_items)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, item in enumerate(tray_items):
        ifield = f"{field}[{idx}]"
        if not isinstance(item, dict):
            err("INVALID_TRAY_ITEM", ifield, "trayItem entry must be an object")
            continue

        iid = item.get("id")
        if not isinstance(iid, str) or not _WAVE3_ID_RE.fullmatch(iid):
            err(
                "INVALID_TRAY_ITEM_ID",
                f"{ifield}.id",
                f"trayItem id {iid!r} must match '^[a-z0-9][a-z0-9_-]{{0,47}}$'",
            )
        elif iid in seen_ids:
            err(
                "DUPLICATE_TRAY_ITEM_ID",
                f"{ifield}.id",
                f"trayItem id {iid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(iid)

        if not _is_safe_bounded_text(item.get("label"), max_len=48):
            err(
                "INVALID_TRAY_ITEM_LABEL",
                f"{ifield}.label",
                "label must be a non-empty string <= 48 chars without '<', '>', or control characters",
            )

        if "order" in item:
            order = item["order"]
            if isinstance(order, bool) or not isinstance(order, int) or order < 0 or order > 10000:
                err(
                    "INVALID_TRAY_ITEM_ORDER",
                    f"{ifield}.order",
                    f"order must be an integer between 0 and 10000 (default 100), got {order!r}",
                )

        action_kind = item.get("actionKind")
        if not isinstance(action_kind, str) or action_kind not in TRAY_ITEM_ACTION_KINDS:
            err(
                "INVALID_TRAY_ITEM_ACTION_KIND",
                f"{ifield}.actionKind",
                f"actionKind must be one of {sorted(TRAY_ITEM_ACTION_KINDS)}, got {action_kind!r}",
            )
            continue

        if action_kind == "open_path":
            if "rpcMethod" in item:
                err(
                    "INVALID_TRAY_ITEM_FORBIDDEN_RPC_METHOD",
                    f"{ifield}.rpcMethod",
                    "trayItem with actionKind 'open_path' must not define 'rpcMethod'",
                )
            path_err = _validate_internal_nav_href(
                item.get("openPath"),
                label="trayItem openPath",
                allow_fragment=False,
            )
            if path_err is not None:
                err("INVALID_TRAY_ITEM_OPEN_PATH", f"{ifield}.openPath", path_err)
        else:  # action_kind == 'rpc'
            if runtime_kind == "declarative":
                err(
                    "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                    f"{ifield}.actionKind",
                    "declarative runtime plugins execute no code and cannot contribute trayItems with actionKind 'rpc'",
                )
            if "openPath" in item:
                err(
                    "INVALID_TRAY_ITEM_FORBIDDEN_OPEN_PATH",
                    f"{ifield}.openPath",
                    "trayItem with actionKind 'rpc' must not define 'openPath'",
                )
            method = item.get("rpcMethod")
            if not isinstance(method, str) or not _RPC_ACTION_RE.fullmatch(method):
                err(
                    "INVALID_TRAY_ITEM_RPC_METHOD",
                    f"{ifield}.rpcMethod",
                    f"trayItem rpcMethod {method!r} must match '^rpc:[a-zA-Z0-9_][a-zA-Z0-9_.-]{{0,63}}$'",
                )


def _validate_mobile_cards(mobile_cards: Any, field: str, err) -> None:
    """Validate ``contributes.mobileCards`` (mobile companion cards). The whole
    array is gated by the caller on runtime.kind == 'subprocess_rpc' and the
    'ui.companion_cards' contract surface."""
    if not isinstance(mobile_cards, list):
        err("INVALID_MOBILE_CARDS", field, "contributes.mobileCards must be a list")
        return
    if len(mobile_cards) > MAX_MOBILE_CARDS_PER_PLUGIN:
        err(
            "TOO_MANY_MOBILE_CARDS",
            field,
            f"a plugin may contribute at most {MAX_MOBILE_CARDS_PER_PLUGIN} mobileCards, got {len(mobile_cards)}",
        )
        return

    seen_ids: set[str] = set()
    for idx, card in enumerate(mobile_cards):
        cfield = f"{field}[{idx}]"
        if not isinstance(card, dict):
            err("INVALID_MOBILE_CARD", cfield, "mobileCard entry must be an object")
            continue

        cid = card.get("id")
        if not isinstance(cid, str) or not _WAVE3_ID_RE.fullmatch(cid):
            err(
                "INVALID_MOBILE_CARD_ID",
                f"{cfield}.id",
                f"mobileCard id {cid!r} must match '^[a-z0-9][a-z0-9_-]{{0,47}}$'",
            )
        elif cid in seen_ids:
            err(
                "DUPLICATE_MOBILE_CARD_ID",
                f"{cfield}.id",
                f"mobileCard id {cid!r} is declared more than once in this manifest",
            )
        else:
            seen_ids.add(cid)

        if not _is_safe_bounded_text(card.get("title"), max_len=60):
            err(
                "INVALID_MOBILE_CARD_TITLE",
                f"{cfield}.title",
                "title must be a non-empty string <= 60 chars without '<', '>', or control characters",
            )

        entry_err = _validate_wave3_rel_path(
            card.get("entry"),
            label="mobileCard entry",
            allowed_exts=(".html",),
        )
        if entry_err is not None:
            err("INVALID_MOBILE_CARD_ENTRY", f"{cfield}.entry", entry_err)

        if "priority" in card:
            prio = card["priority"]
            if isinstance(prio, bool) or not isinstance(prio, int) or prio < 0 or prio > 1000:
                err(
                    "INVALID_MOBILE_CARD_PRIORITY",
                    f"{cfield}.priority",
                    f"priority must be an integer between 0 and 1000 (default 100), got {prio!r}",
                )

        if "refreshSec" in card:
            rsec = card["refreshSec"]
            if isinstance(rsec, bool) or not isinstance(rsec, int) or rsec < 0 or rsec > 3600:
                err(
                    "INVALID_MOBILE_CARD_REFRESH_SEC",
                    f"{cfield}.refreshSec",
                    f"refreshSec must be an integer between 0 and 3600 (default 60), got {rsec!r}",
                )

        if "slot" in card and (
            not isinstance(card["slot"], str) or card["slot"] != MOBILE_CARD_SLOT_ID
        ):
            err(
                "INVALID_MOBILE_CARD_SLOT",
                f"{cfield}.slot",
                f"mobileCard slot must be {MOBILE_CARD_SLOT_ID!r}, got {card['slot']!r}",
            )


# ---------------------------------------------------------------------------
# Static manifest validator (zero plugin code execution)
# ---------------------------------------------------------------------------


def validate_manifest(
    manifest: dict[str, Any],
    *,
    core_contracts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Statically validate a ``plugin.json`` dict against ``wolfeden-plugin.v1``."""
    contracts_reg = core_contracts if core_contracts is not None else load_core_contracts()
    core_surfaces = contracts_reg.get("contracts", {})
    reserved_prefixes = list(contracts_reg.get("reservedRoutePrefixes", []))
    max_ttl = int(contracts_reg.get("l4MaxTtlReleases", DEFAULT_L4_MAX_TTL_RELEASES))

    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    def err(code: str, field: str, message: str) -> None:
        errors.append({"code": code, "field": field, "message": message})

    if not isinstance(manifest, dict):
        err("INVALID_ROOT", "$", "plugin.json root must be a JSON object")
        return {"ok": False, "pluginId": "", "errors": errors, "warnings": warnings}

    schema = manifest.get("schema")
    if schema != MANIFEST_SCHEMA:
        err("INVALID_SCHEMA", "schema", f"schema must be '{MANIFEST_SCHEMA}', got {schema!r}")

    plugin_id = manifest.get("id", "")
    if not is_valid_plugin_id(plugin_id):
        err(
            "INVALID_PLUGIN_ID",
            "id",
            f"id {plugin_id!r} must match 'core.<slug>', 'local.<slug>', or 'community.<author>.<slug>'",
        )
        plugin_id = str(plugin_id) if plugin_id is not None else ""

    name = manifest.get("name")
    if not isinstance(name, str) or not name.strip():
        err("INVALID_NAME", "name", "name must be a non-empty string")

    version = manifest.get("version")
    if not isinstance(version, str) or parse_semver(version, require_full=True) is None:
        err("INVALID_VERSION", "version", f"version {version!r} must be a valid full SemVer string (X.Y.Z)")

    origin = manifest.get("origin")
    if origin is not None:
        if origin not in VALID_ORIGINS:
            err("INVALID_ORIGIN", "origin", f"origin {origin!r} must be one of {sorted(VALID_ORIGINS)}")
        elif is_valid_plugin_id(plugin_id) and plugin_id.startswith("core.") and origin != "core":
            err("CORE_NAMESPACE_SPOOF", "id", "only origin 'core' may use the 'core.*' plugin namespace")

    trust_tier = manifest.get("trustTier")
    if trust_tier not in VALID_TRUST_TIERS:
        err(
            "INVALID_TRUST_TIER",
            "trustTier",
            f"trustTier {trust_tier!r} must be one of {sorted(VALID_TRUST_TIERS)}",
        )

    # Contracts: every declared surface must exist in core-contracts.json and have a valid range.
    contracts = manifest.get("contracts")
    if not isinstance(contracts, dict) or not contracts:
        err("MISSING_CONTRACTS", "contracts", "contracts must be a non-empty object of surface SemVer ranges")
    else:
        for surface, req_range in contracts.items():
            if surface not in core_surfaces:
                err(
                    "UNKNOWN_CONTRACT_SURFACE",
                    f"contracts.{surface}",
                    f"unknown contract surface {surface!r}",
                )
            elif not validate_semver_range(req_range):
                err(
                    "INVALID_SEMVER_RANGE",
                    f"contracts.{surface}",
                    f"invalid SemVer range {req_range!r} for surface {surface!r}",
                )

    # Runtime: v1 allows 'subprocess_rpc' (worker process) or 'declarative'
    # (metadata-only theme plugins, wp-3qi.8: no entry, no executable
    # contributions, zero code execution).
    runtime = manifest.get("runtime")
    runtime_kind: Any = None
    if not isinstance(runtime, dict):
        err(
            "INVALID_RUNTIME",
            "runtime",
            "runtime must be an object with kind 'subprocess_rpc' or 'declarative'",
        )
    else:
        runtime_kind = runtime.get("kind")
        if runtime_kind not in VALID_RUNTIME_KINDS:
            err(
                "INVALID_RUNTIME_KIND",
                "runtime.kind",
                f"runtime.kind must be one of {sorted(VALID_RUNTIME_KINDS)} in v1, got {runtime_kind!r}",
            )
        entry = runtime.get("entry")
        if runtime_kind == "declarative":
            if entry is not None and entry != "":
                err(
                    "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                    "runtime.entry",
                    "declarative runtime plugins execute no code and cannot specify runtime.entry",
                )
        elif entry is not None or runtime_kind == "subprocess_rpc":
            # Required for worker plugins; optional (but still safe) otherwise.
            if not isinstance(entry, str) or normalize_repo_rel_path(entry) is None:
                err(
                    "INVALID_RUNTIME_ENTRY",
                    "runtime.entry",
                    f"runtime.entry {entry!r} must be a safe relative path",
                )
        for num_field in ("startupTimeoutMs", "timeoutMs", "maxRssMb", "maxInFlight"):
            if num_field in runtime:
                val = runtime[num_field]
                if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                    err(
                        "INVALID_RUNTIME_LIMIT",
                        f"runtime.{num_field}",
                        f"runtime.{num_field} must be a positive integer",
                    )

    # Permissions (optional).
    perms = manifest.get("permissions")
    if perms is not None:
        if not isinstance(perms, dict):
            err("INVALID_PERMISSIONS", "permissions", "permissions must be an object")
        else:
            for list_key in ("fsZoneC", "network", "secrets", "coreReadScopes", "coreWriteScopes"):
                if list_key in perms:
                    vals = perms[list_key]
                    if not isinstance(vals, list) or not all(isinstance(v, str) and v.strip() for v in vals):
                        err(
                            "INVALID_PERMISSIONS",
                            f"permissions.{list_key}",
                            f"permissions.{list_key} must be a list of non-empty strings",
                        )
            for idx, secret_name in enumerate(perms.get("secrets", []) if isinstance(perms.get("secrets"), list) else []):
                if isinstance(secret_name, str) and not _SECRET_NAME_RE.match(secret_name):
                    err(
                        "INVALID_SECRET_NAME",
                        f"permissions.secrets[{idx}]",
                        f"secret reference {secret_name!r} must be a symbolic key name",
                    )

    # Contributes (optional).
    contributes = manifest.get("contributes")
    if contributes is not None:
        if not isinstance(contributes, dict):
            err("INVALID_CONTRIBUTES", "contributes", "contributes must be an object")
        else:
            # Skills: <plugin_id>:<kebab-name>
            skills = contributes.get("skills")
            if skills is not None:
                if not isinstance(skills, list):
                    err("INVALID_SKILLS", "contributes.skills", "contributes.skills must be a list")
                else:
                    for idx, skill_id in enumerate(skills):
                        expected = plugin_id if is_valid_plugin_id(plugin_id) else None
                        if not is_valid_namespaced_skill(skill_id, expected_plugin_id=expected):
                            err(
                                "INVALID_SKILL_NAMESPACE",
                                f"contributes.skills[{idx}]",
                                f"skill {skill_id!r} must be namespaced as '{plugin_id or '<plugin_id>'}:<kebab-name>'",
                            )

            # Commands: <plugin_id>:<kebab-name> (string or dict with id/name)
            commands = contributes.get("commands")
            if commands is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.commands",
                        "declarative runtime plugins execute no code and cannot contribute commands",
                    )
                elif not isinstance(commands, list):
                    err("INVALID_COMMANDS", "contributes.commands", "contributes.commands must be a list")
                else:
                    for idx, cmd in enumerate(commands):
                        cmd_id = cmd if isinstance(cmd, str) else (cmd.get("id") if isinstance(cmd, dict) else None)
                        expected = plugin_id if is_valid_plugin_id(plugin_id) else None
                        if not is_valid_namespaced_skill(cmd_id, expected_plugin_id=expected):
                            err(
                                "INVALID_COMMAND_NAMESPACE",
                                f"contributes.commands[{idx}]",
                                f"command {cmd_id!r} must be namespaced as '{plugin_id or '<plugin_id>'}:<kebab-name>'",
                            )

            # Routes: strictly fenced under /api/plugins/<plugin_id>/*
            routes = contributes.get("routes")
            if routes is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.routes",
                        "declarative runtime plugins execute no code and cannot contribute routes",
                    )
                elif not isinstance(routes, list):
                    err("INVALID_ROUTES", "contributes.routes", "contributes.routes must be a list")
                else:
                    for idx, route in enumerate(routes):
                        route_err = _validate_route(route, plugin_id, reserved_prefixes)
                        if route_err is not None:
                            err("INVALID_ROUTE_FENCE", f"contributes.routes[{idx}]", route_err)

            # Core routes: disallowed for declarative plugins (executable endpoints).
            core_routes = contributes.get("coreRoutes")
            if core_routes is not None and runtime_kind == "declarative":
                err(
                    "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                    "contributes.coreRoutes",
                    "declarative runtime plugins execute no code and cannot contribute coreRoutes",
                )

            # Themes (wp-3qi.8): declarative palette contributions with a strict
            # token allowlist and CSS-injection rejection.
            themes = contributes.get("themes")
            if themes is not None:
                _validate_themes(themes, "contributes.themes", err)

            # Saved views (wp-3qi.9): pure declarative Beads/Tasks view presets
            # (allowed on both declarative and subprocess_rpc runtimes).
            saved_views = contributes.get("savedViews")
            if saved_views is not None:
                _validate_saved_views(saved_views, "contributes.savedViews", err)

            # Chat cards (wp-3qi.9): sandboxed iframe thread card renderers.
            chat_cards = contributes.get("chatCards")
            if chat_cards is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.chatCards",
                        "declarative runtime plugins execute no code and cannot contribute chatCards",
                    )
                else:
                    _validate_chat_cards(chat_cards, "contributes.chatCards", err)

            # Schedules (wp-3qi.9): declarative cron entries invoking RPC methods.
            schedules = contributes.get("schedules")
            if schedules is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.schedules",
                        "declarative runtime plugins execute no code and cannot contribute schedules",
                    )
                else:
                    _validate_schedules(schedules, "contributes.schedules", err)

            # Async jobs (wp-3qi.18): background jobs the Core job runner
            # executes as scoped worker RPC methods. Strictly subprocess_rpc;
            # requires the 'jobs.async' surface.
            jobs = contributes.get("jobs")
            if jobs is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.jobs",
                        "declarative runtime plugins execute no code and cannot contribute jobs",
                    )
                elif not isinstance(contracts, dict) or "jobs.async" not in contracts:
                    err(
                        "MISSING_REQUIRED_CONTRACT",
                        "contracts.jobs.async",
                        "contributes.jobs requires the 'jobs.async' contract surface in contracts",
                    )
                elif runtime_kind != "subprocess_rpc":
                    err(
                        "INVALID_RUNTIME_FOR_JOBS",
                        "runtime.kind",
                        f"contributes.jobs requires runtime.kind 'subprocess_rpc', got {runtime_kind!r}",
                    )
                else:
                    _validate_jobs(jobs, "contributes.jobs", err)

            # Notifiers (wp-3qi.9): unified notifier.v1 alert sinks invoking RPC methods.
            notifiers = contributes.get("notifiers")
            if notifiers is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.notifiers",
                        "declarative runtime plugins execute no code and cannot contribute notifiers",
                    )
                else:
                    _validate_notifiers(notifiers, "contributes.notifiers", err)

            # Cockpit widgets (wp-3qi.14): sandboxed iframe Cockpit widgets.
            cockpit_widgets = contributes.get("cockpitWidgets")
            if cockpit_widgets is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.cockpitWidgets",
                        "declarative runtime plugins execute no code and cannot contribute cockpitWidgets",
                    )
                else:
                    _validate_cockpit_widgets(cockpit_widgets, "contributes.cockpitWidgets", err)

            # Composer actions & slash commands (wp-3qi.14): prompt_template allowed on
            # declarative; kind='rpc' strictly requires subprocess_rpc.
            composer_actions = contributes.get("composerActions")
            if composer_actions is not None:
                _validate_composer_actions(
                    composer_actions,
                    "contributes.composerActions",
                    runtime_kind,
                    err,
                )

            # Personas & avatar packs (wp-3qi.14): pure declarative metadata
            # (allowed on both declarative and subprocess_rpc runtimes).
            personas = contributes.get("personas")
            if personas is not None:
                _validate_personas(personas, "contributes.personas", err)

            # Compute providers (wp-3qi.15): local/LAN/remote compute engine
            # adapters. Strictly subprocess_rpc (a provider is an RPC endpoint
            # this session dials); requires the 'compute.provider' surface.
            compute_providers = contributes.get("computeProviders")
            if compute_providers is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.computeProviders",
                        "declarative runtime plugins execute no code and cannot contribute computeProviders",
                    )
                elif not isinstance(contracts, dict) or "compute.provider" not in contracts:
                    err(
                        "MISSING_REQUIRED_CONTRACT",
                        "contracts.compute.provider",
                        "contributes.computeProviders requires the 'compute.provider' contract surface in contracts",
                    )
                else:
                    _validate_compute_providers(compute_providers, "contributes.computeProviders", err)

            # Living guide sections & onboarding steps (wp-3qi.15): plain
            # declarative metadata (allowed on both runtimes); requires the
            # 'ui.guide_extensions' surface.
            guide_sections = contributes.get("guideSections")
            if guide_sections is not None:
                if not isinstance(contracts, dict) or "ui.guide_extensions" not in contracts:
                    err(
                        "MISSING_REQUIRED_CONTRACT",
                        "contracts.ui.guide_extensions",
                        "contributes.guideSections requires the 'ui.guide_extensions' contract surface in contracts",
                    )
                else:
                    _validate_guide_sections(guide_sections, "contributes.guideSections", err)

            onboarding_steps = contributes.get("onboardingSteps")
            if onboarding_steps is not None:
                if not isinstance(contracts, dict) or "ui.guide_extensions" not in contracts:
                    err(
                        "MISSING_REQUIRED_CONTRACT",
                        "contracts.ui.guide_extensions",
                        "contributes.onboardingSteps requires the 'ui.guide_extensions' contract surface in contracts",
                    )
                else:
                    _validate_onboarding_steps(onboarding_steps, "contributes.onboardingSteps", err)

            # Desktop tray items (wp-3qi.15): 'open_path' items are
            # declarative-safe; actionKind 'rpc' strictly requires
            # subprocess_rpc. Requires the 'ui.companion_cards' surface.
            tray_items = contributes.get("trayItems")
            if tray_items is not None:
                if not isinstance(contracts, dict) or "ui.companion_cards" not in contracts:
                    err(
                        "MISSING_REQUIRED_CONTRACT",
                        "contracts.ui.companion_cards",
                        "contributes.trayItems requires the 'ui.companion_cards' contract surface in contracts",
                    )
                else:
                    _validate_tray_items(tray_items, "contributes.trayItems", runtime_kind, err)

            # Mobile companion cards (wp-3qi.15): sandboxed iframe card
            # renderers; strictly subprocess_rpc. Requires the
            # 'ui.companion_cards' surface.
            mobile_cards = contributes.get("mobileCards")
            if mobile_cards is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.mobileCards",
                        "declarative runtime plugins execute no code and cannot contribute mobileCards",
                    )
                elif not isinstance(contracts, dict) or "ui.companion_cards" not in contracts:
                    err(
                        "MISSING_REQUIRED_CONTRACT",
                        "contracts.ui.companion_cards",
                        "contributes.mobileCards requires the 'ui.companion_cards' contract surface in contracts",
                    )
                else:
                    _validate_mobile_cards(mobile_cards, "contributes.mobileCards", err)

            # Hooks: cannot weaken or claim immutable Gate 0 hooks / priority 0.
            hooks = contributes.get("hooks")
            if hooks is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.hooks",
                        "declarative runtime plugins execute no code and cannot contribute hooks",
                    )
                elif not isinstance(hooks, list):
                    err("INVALID_HOOKS", "contributes.hooks", "contributes.hooks must be a list")
                else:
                    for idx, hook in enumerate(hooks):
                        if not isinstance(hook, dict):
                            err("INVALID_HOOK", f"contributes.hooks[{idx}]", "hook entry must be an object")
                            continue
                        if hook.get("priority") == 0:
                            err(
                                "IMMUTABLE_HOOK_PRIORITY",
                                f"contributes.hooks[{idx}].priority",
                                "priority 0 is reserved for immutable Gate 0 hooks",
                            )
                        target_name = str(hook.get("target") or hook.get("entry") or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
                        if target_name in IMMUTABLE_GATE0_HOOKS:
                            err(
                                "IMMUTABLE_HOOK_TARGET",
                                f"contributes.hooks[{idx}]",
                                f"plugins cannot replace or override immutable Gate 0 hook {target_name!r}",
                            )

            # UI slots: must match v1UiSlots and use sandboxed-iframe in v1.
            ui_slots = contributes.get("uiSlots")
            if ui_slots is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.uiSlots",
                        "declarative runtime plugins execute no code and cannot contribute uiSlots",
                    )
                elif not isinstance(ui_slots, list):
                    err("INVALID_UI_SLOTS", "contributes.uiSlots", "contributes.uiSlots must be a list")
                else:
                    for idx, slot_entry in enumerate(ui_slots):
                        if not isinstance(slot_entry, dict):
                            err("INVALID_UI_SLOT", f"contributes.uiSlots[{idx}]", "uiSlot entry must be an object")
                            continue
                        slot_name = slot_entry.get("slot")
                        matched_pat, _ = match_v1_ui_slot(slot_name, contracts_reg)
                        if matched_pat is None:
                            err(
                                "UNKNOWN_UI_SLOT",
                                f"contributes.uiSlots[{idx}].slot",
                                f"slot {slot_name!r} is not a registered v1 UI slot",
                            )
                        slot_id = slot_entry.get("id")
                        if not isinstance(slot_id, str) or not _KEBAB_RE.match(slot_id):
                            err(
                                "INVALID_UI_SLOT_ID",
                                f"contributes.uiSlots[{idx}].id",
                                f"uiSlot id {slot_id!r} must be lowercase kebab-case",
                            )
                        mode = slot_entry.get("mode")
                        if mode != "sandboxed-iframe":
                            err(
                                "INVALID_UI_SLOT_MODE",
                                f"contributes.uiSlots[{idx}].mode",
                                f"v1 UI slot mode must be 'sandboxed-iframe', got {mode!r}",
                            )
                        entry = slot_entry.get("entry")
                        if not isinstance(entry, str) or normalize_repo_rel_path(entry) is None:
                            err(
                                "INVALID_UI_SLOT_ENTRY",
                                f"contributes.uiSlots[{idx}].entry",
                                f"uiSlot entry {entry!r} must be a safe relative path",
                            )

            # L4 patches: banned path guard + anchor fields + 3-release TTL ceiling.
            l4_patches = contributes.get("l4Patches")
            if l4_patches is not None:
                if runtime_kind == "declarative":
                    err(
                        "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED",
                        "contributes.l4Patches",
                        "declarative runtime plugins execute no code and cannot contribute l4Patches",
                    )
                elif not isinstance(l4_patches, list):
                    err("INVALID_L4_PATCHES", "contributes.l4Patches", "contributes.l4Patches must be a list")
                else:
                    for idx, patch in enumerate(l4_patches):
                        if not isinstance(patch, dict):
                            err("INVALID_L4_PATCH", f"contributes.l4Patches[{idx}]", "l4Patch entry must be an object")
                            continue
                        target_file = patch.get("targetFile")
                        if not isinstance(target_file, str) or not target_file.strip():
                            err(
                                "INVALID_L4_TARGET",
                                f"contributes.l4Patches[{idx}].targetFile",
                                "l4Patch targetFile must be a non-empty relative path",
                            )
                        else:
                            banned, rule = is_banned_l4_path(target_file, contracts_reg)
                            if banned:
                                err(
                                    "BANNED_L4_PATH",
                                    f"contributes.l4Patches[{idx}].targetFile",
                                    f"L4 patch target {target_file!r} is hard-banned (rule: {rule})",
                                )
                        for req_key in ("anchorType", "anchorSymbol", "intent"):
                            val = patch.get(req_key)
                            if not isinstance(val, str) or not val.strip():
                                err(
                                    "MISSING_L4_ANCHOR_FIELD",
                                    f"contributes.l4Patches[{idx}].{req_key}",
                                    f"l4Patch {req_key} must be a non-empty string",
                                )
                        sha = patch.get("expectedAnchorSha256")
                        if not isinstance(sha, str) or not _SHA256_RE.match(sha):
                            err(
                                "INVALID_L4_SHA256",
                                f"contributes.l4Patches[{idx}].expectedAnchorSha256",
                                "expectedAnchorSha256 must be a 64-character hex SHA-256 digest",
                            )
                        ttl = patch.get("ttlReleases", max_ttl)
                        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1 or ttl > max_ttl:
                            err(
                                "INVALID_L4_TTL",
                                f"contributes.l4Patches[{idx}].ttlReleases",
                                f"l4Patch ttlReleases must be an integer between 1 and {max_ttl}, got {ttl!r}",
                            )
                        if "releasesSinceAdded" in patch:
                            elapsed = patch["releasesSinceAdded"]
                            if isinstance(elapsed, bool) or not isinstance(elapsed, int) or elapsed < 0:
                                err(
                                    "INVALID_L4_TTL",
                                    f"contributes.l4Patches[{idx}].releasesSinceAdded",
                                    "releasesSinceAdded must be a non-negative integer",
                                )
                            elif isinstance(ttl, int) and not isinstance(ttl, bool) and elapsed >= ttl:
                                err(
                                    "L4_TTL_EXPIRED",
                                    f"contributes.l4Patches[{idx}].releasesSinceAdded",
                                    f"L4 patch TTL expired ({elapsed} >= {ttl} releases); graduate to a core slot",
                                )

    # Graduation (optional).
    graduation = manifest.get("graduation")
    if graduation is not None:
        if not isinstance(graduation, dict):
            err("INVALID_GRADUATION", "graduation", "graduation must be an object")
        else:
            tags = graduation.get("capabilityTags")
            if tags is not None and (
                not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags)
            ):
                err(
                    "INVALID_GRADUATION",
                    "graduation.capabilityTags",
                    "graduation.capabilityTags must be a list of non-empty strings",
                )
            if "partialAbsorb" in graduation and not isinstance(graduation["partialAbsorb"], bool):
                err(
                    "INVALID_GRADUATION",
                    "graduation.partialAbsorb",
                    "graduation.partialAbsorb must be a boolean",
                )

    return {
        "ok": len(errors) == 0,
        "pluginId": plugin_id,
        "errors": errors,
        "warnings": warnings,
    }


def validate_manifest_file(
    manifest_path: Path | str,
    *,
    core_contracts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read and statically validate a ``plugin.json`` file without executing plugin code."""
    path = Path(manifest_path)
    try:
        data = _read_json_object(path, label="plugin.json")
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "pluginId": "",
            "errors": [{"code": "MANIFEST_READ_ERROR", "field": "$", "message": str(exc)}],
            "warnings": [],
        }
    return validate_manifest(data, core_contracts=core_contracts)


# ---------------------------------------------------------------------------
# Preflight classifier & update-gate.v1 condition builder
# ---------------------------------------------------------------------------


def _absorbed_capability_tags(core_contracts: dict[str, Any]) -> set[str]:
    tags: set[str] = set()
    for item in core_contracts.get("absorbedCapabilities", []):
        if isinstance(item, str) and item.strip():
            tags.add(item.strip())
        elif isinstance(item, dict):
            tag = item.get("tag") or item.get("capabilityTag") or item.get("id")
            if isinstance(tag, str) and tag.strip():
                tags.add(tag.strip())
    return tags


def _make_condition(
    *,
    cond_id: str,
    plugin_id: str,
    verdict_class: str,
    mode: str,
    reason: str,
    can_agent_resolve: bool,
    actions: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "id": cond_id,
        "pluginId": plugin_id,
        "state": "open",
        "class": verdict_class,
        "mode": mode,
        "reason": reason,
        "canAgentResolve": can_agent_resolve,
        "actions": actions,
    }


def _minor_releases_elapsed(introduced_ver: str | None, target_ver: str | None) -> int | None:
    if not introduced_ver or not target_ver:
        return None
    p_intro = parse_semver(introduced_ver, require_full=False)
    p_target = parse_semver(target_ver, require_full=False)
    if p_intro is None or p_target is None:
        return None
    v_intro, _ = p_intro
    v_target, _ = p_target
    if v_target.major > v_intro.major:
        # Major bump counts as exceeding the 3-release TTL unless explicitly tracked otherwise.
        return DEFAULT_L4_MAX_TTL_RELEASES + 1
    if v_target.major == v_intro.major and v_target.minor >= v_intro.minor:
        return v_target.minor - v_intro.minor
    return 0


def preflight_plugin(
    manifest: dict[str, Any],
    *,
    core_contracts: dict[str, Any] | None = None,
    symbol_moves: dict[str, Any] | None = None,
    slot_bindings: dict[str, Any] | None = None,
    installed_plugins: list[dict[str, Any]] | None = None,
    current_anchors: dict[tuple[str, str], str] | None = None,
    target_core_version: str | None = None,
    tx_id: str = "tx_pending",
    cond_start_index: int = 1,
    releases_elapsed_by_patch: dict[str, int] | None = None,
    pending_state_migration: bool = False,
) -> dict[str, Any]:
    """Classify a plugin manifest deterministically without executing plugin code.

    Verdict precedence: ``BLOCKED`` > ``GRADUATION_PENDING`` > ``AUTO_MIGRATABLE`` > ``READY``.
    """
    contracts_reg = core_contracts if core_contracts is not None else load_core_contracts()
    moves_reg = symbol_moves if symbol_moves is not None else load_symbol_moves()
    core_surfaces = contracts_reg.get("contracts", {})
    max_ttl = int(contracts_reg.get("l4MaxTtlReleases", DEFAULT_L4_MAX_TTL_RELEASES))
    core_ver = target_core_version or str(contracts_reg.get("coreVersion", ""))

    validation = validate_manifest(manifest, core_contracts=contracts_reg)
    plugin_id = validation["pluginId"] or (str(manifest.get("id", "")) if isinstance(manifest, dict) else "")

    verdict = "READY"
    quarantined = False
    reasons: list[dict[str, Any]] = []
    conditions: list[dict[str, Any]] = []
    remapped_anchors: list[dict[str, Any]] = []
    absorbed_tags: list[str] = []
    slot_collisions: list[dict[str, Any]] = []
    next_cond = cond_start_index

    def bump(new_verdict: str) -> None:
        nonlocal verdict
        if _VERDICT_RANK[new_verdict] > _VERDICT_RANK[verdict]:
            verdict = new_verdict

    def add_reason(code: str, vclass: str, message: str, details: dict[str, Any] | None = None) -> None:
        entry: dict[str, Any] = {"code": code, "class": vclass, "message": message}
        if details:
            entry["details"] = details
        reasons.append(entry)

    def add_cond(vclass: str, mode: str, reason: str, can_agent: bool, actions: list[dict[str, Any]]) -> None:
        nonlocal next_cond
        conditions.append(
            _make_condition(
                cond_id=f"cond_{next_cond}",
                plugin_id=plugin_id or "<unknown>",
                verdict_class=vclass,
                mode=mode,
                reason=reason,
                can_agent_resolve=can_agent,
                actions=actions,
            )
        )
        next_cond += 1

    quarantine_action = {
        "label": "Quarantine & Proceed",
        "api": f"/api/updates/tx/{tx_id}/quarantine/{plugin_id or 'unknown'}",
        "tier": 3,
    }

    # 1. Static validation failures -> BLOCKED.
    if not validation["ok"]:
        bump("BLOCKED")
        for verr in validation["errors"]:
            add_reason(verr["code"], "BLOCKED", f"{verr['field']}: {verr['message']}", verr)
        summary = validation["errors"][0]["message"]
        add_cond(
            "BLOCKED",
            "human_only",
            f"Manifest validation failed ({len(validation['errors'])} error(s)): {summary}",
            False,
            [
                quarantine_action,
                {"label": "Stay Pinned on Current Version", "api": f"/api/updates/tx/{tx_id}/cancel", "tier": 2},
            ],
        )
        return {
            "pluginId": plugin_id,
            "verdict": verdict,
            "blocksUpdate": True,
            "quarantined": False,
            "reasons": reasons,
            "conditions": conditions,
            "remappedAnchors": remapped_anchors,
            "absorbedTags": absorbed_tags,
            "slotCollisions": slot_collisions,
            "validation": validation,
        }

    # 2. Surface-scoped SemVer compatibility checks.
    for surface, req_range in sorted(manifest.get("contracts", {}).items()):
        available_ver = str(core_surfaces.get(surface, ""))
        if not semver_satisfies(available_ver, req_range):
            bump("BLOCKED")
            msg = (
                f"Contract mismatch on '{surface}': plugin requires {req_range!r}, "
                f"core provides {available_ver!r}."
            )
            add_reason(
                "CONTRACT_MISMATCH",
                "BLOCKED",
                msg,
                {"surface": surface, "required": req_range, "available": available_ver},
            )
            add_cond(
                "BLOCKED",
                "human_only",
                msg,
                False,
                [
                    quarantine_action,
                    {"label": "Stay Pinned on Current Version", "api": f"/api/updates/tx/{tx_id}/cancel", "tier": 2},
                ],
            )

    # 3. Upstream capability graduation detection.
    core_absorbed = _absorbed_capability_tags(contracts_reg)
    graduation = manifest.get("graduation") if isinstance(manifest.get("graduation"), dict) else {}
    plugin_tags = graduation.get("capabilityTags") if isinstance(graduation.get("capabilityTags"), list) else []
    absorbed_tags = sorted(tag for tag in plugin_tags if tag in core_absorbed)
    if absorbed_tags:
        bump("GRADUATION_PENDING")
        tags_str = ", ".join(repr(t) for t in absorbed_tags)
        ver_label = core_ver or "target"
        msg = (
            f"{ver_label} includes built-in {tags_str}. "
            "Migrate settings into Core and retire overlapping slots?"
        )
        add_reason("CAPABILITY_ABSORBED", "GRADUATION_PENDING", msg, {"tags": absorbed_tags})
        actions: list[dict[str, Any]] = [
            {
                "label": "Graduate State to Core",
                "api": f"/api/updates/tx/{tx_id}/graduate/{plugin_id}",
                "tier": 3,
            }
        ]
        if graduation.get("partialAbsorb"):
            actions.append({
                "label": "Keep Custom Slots Only (Partial)",
                "api": f"/api/updates/tx/{tx_id}/graduate/{plugin_id}?partial=1",
                "tier": 3,
            })
        actions.append({
            "label": "Stay Pinned on Current Version",
            "api": f"/api/updates/tx/{tx_id}/cancel",
            "tier": 2,
        })
        actions.append(quarantine_action)
        add_cond("GRADUATION_PENDING", "human_only", msg, False, actions)

    # 4. Pending Zone C config/state schema migration.
    if pending_state_migration:
        bump("AUTO_MIGRATABLE")
        msg = f"Plugin '{plugin_id}' requires a Zone C config/state schema migration."
        add_reason("STATE_MIGRATION_PENDING", "AUTO_MIGRATABLE", msg)
        cid = f"cond_{next_cond}"
        add_cond(
            "AUTO_MIGRATABLE",
            "auto_dryrun",
            msg,
            True,
            [
                {
                    "label": "Run Staging Migration",
                    "api": f"/api/updates/tx/{tx_id}/migrate/{cid}",
                    "tier": 2,
                },
                quarantine_action,
            ],
        )

    # 5. L4 patch anchor remapping (core-symbol-moves.json), SHA-256 drift & TTL expiry.
    contributes = manifest.get("contributes") if isinstance(manifest.get("contributes"), dict) else {}
    for patch in contributes.get("l4Patches") or []:
        patch_name = str(patch.get("id") or patch.get("name") or patch.get("anchorSymbol"))
        target_file = normalize_repo_rel_path(patch["targetFile"]) or patch["targetFile"]
        anchor_symbol = patch["anchorSymbol"]
        expected_sha = patch["expectedAnchorSha256"].lower()
        raw_ttl = patch.get("ttlReleases", max_ttl)
        if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, int):
            bump("BLOCKED")
            msg = f"L4 overlay '{patch_name}' has invalid ttlReleases (must be an integer)."
            add_reason("INVALID_L4_TTL", "BLOCKED", msg, {"patch": patch_name})
            add_cond("BLOCKED", "human_only", msg, False, [quarantine_action])
            continue
        ttl = raw_ttl

        # TTL expiry check via override, patch field, or minor-release delta.
        elapsed: int | None = None
        if releases_elapsed_by_patch and patch_name in releases_elapsed_by_patch:
            elapsed = releases_elapsed_by_patch[patch_name]
        elif "releasesSinceAdded" in patch:
            raw_elapsed = patch["releasesSinceAdded"]
            if isinstance(raw_elapsed, bool) or not isinstance(raw_elapsed, int) or raw_elapsed < 0:
                bump("BLOCKED")
                msg = (
                    f"L4 overlay '{patch_name}' has invalid releasesSinceAdded "
                    "(must be a non-negative integer)."
                )
                add_reason("INVALID_L4_TTL", "BLOCKED", msg, {"patch": patch_name})
                add_cond("BLOCKED", "human_only", msg, False, [quarantine_action])
                continue
            elapsed = raw_elapsed
        else:
            elapsed = _minor_releases_elapsed(patch.get("introducedInCore"), core_ver)

        if elapsed is not None and elapsed >= ttl:
            bump("BLOCKED")
            msg = f"L4 overlay '{patch_name}' exceeded its {ttl}-release TTL ({elapsed} releases elapsed)."
            add_reason(
                "L4_TTL_EXPIRED",
                "BLOCKED",
                msg,
                {"patch": patch_name, "elapsed": elapsed, "ttlReleases": ttl},
            )
            add_cond(
                "BLOCKED",
                "human_only",
                msg,
                False,
                [
                    quarantine_action,
                    {"label": "Stay Pinned on Current Version", "api": f"/api/updates/tx/{tx_id}/cancel", "tier": 2},
                ],
            )

        move_res = resolve_symbol_move(target_file, anchor_symbol, moves_reg)
        if move_res["cycle_detected"]:
            bump("BLOCKED")
            msg = f"L4 overlay '{patch_name}' hit a cycle in core-symbol-moves.json for '{target_file}#{anchor_symbol}'."
            add_reason("L4_SYMBOL_MOVE_CYCLE", "BLOCKED", msg, move_res)
            add_cond("BLOCKED", "human_only", msg, False, [quarantine_action])
            continue

        resolved_file = move_res["resolved"]["file"]
        resolved_sym = move_res["resolved"]["symbol"]
        if move_res["moved"]:
            remapped_anchors.append({
                "patch": patch_name,
                "from": move_res["original"],
                "to": move_res["resolved"],
                "hops": len(move_res["hops"]),
            })
            bump("AUTO_MIGRATABLE")
            msg = (
                f"L4 overlay '{patch_name}' anchor moved from {target_file}#{anchor_symbol} "
                f"to {resolved_file}#{resolved_sym} (mapped in core-symbol-moves.json)."
            )
            add_reason("L4_ANCHOR_MOVED", "AUTO_MIGRATABLE", msg, move_res)
            cid = f"cond_{next_cond}"
            add_cond(
                "AUTO_MIGRATABLE",
                "pup_worktree_tier3",
                msg,
                True,
                [
                    {
                        "label": "Let Agent Migrate in Sandbox",
                        "api": f"/api/updates/tx/{tx_id}/migrate/{cid}",
                        "tier": 2,
                    },
                    quarantine_action,
                ],
            )

        if current_anchors is not None:
            norm_lookup = {
                (
                    (normalize_repo_rel_path(f) or f).lower(),
                    sym,
                ): sha.lower()
                for (f, sym), sha in current_anchors.items()
            }
            actual_sha = norm_lookup.get((resolved_file.lower(), resolved_sym))
            if actual_sha is None:
                bump("AUTO_MIGRATABLE")
                msg = (
                    f"L4 overlay '{patch_name}' anchor {resolved_file}#{resolved_sym} "
                    "was not found in target core snapshot."
                )
                add_reason(
                    "L4_ANCHOR_MISSING",
                    "AUTO_MIGRATABLE",
                    msg,
                    {"patch": patch_name, "file": resolved_file, "symbol": resolved_sym},
                )
                cid = f"cond_{next_cond}"
                add_cond(
                    "AUTO_MIGRATABLE",
                    "pup_worktree_tier3",
                    msg,
                    True,
                    [
                        {
                            "label": "Let Agent Migrate in Sandbox",
                            "api": f"/api/updates/tx/{tx_id}/migrate/{cid}",
                            "tier": 2,
                        },
                        quarantine_action,
                    ],
                )
            elif actual_sha != expected_sha:
                bump("AUTO_MIGRATABLE")
                msg = (
                    f"L4 overlay '{patch_name}' anchor SHA-256 drifted at {resolved_file}#{resolved_sym} "
                    f"(expected {expected_sha[:12]}..., found {actual_sha[:12]}...)."
                )
                add_reason(
                    "L4_ANCHOR_SHA_DRIFT",
                    "AUTO_MIGRATABLE",
                    msg,
                    {
                        "patch": patch_name,
                        "file": resolved_file,
                        "symbol": resolved_sym,
                        "expectedSha256": expected_sha,
                        "actualSha256": actual_sha,
                    },
                )
                cid = f"cond_{next_cond}"
                add_cond(
                    "AUTO_MIGRATABLE",
                    "pup_worktree_tier3",
                    msg,
                    True,
                    [
                        {
                            "label": "Let Agent Migrate in Sandbox",
                            "api": f"/api/updates/tx/{tx_id}/migrate/{cid}",
                            "tier": 2,
                        },
                        quarantine_action,
                    ],
                )

    # 6. Exclusive UI slot collision detection (zero silent last-write-wins).
    bindings_map = slot_bindings.get("bindings", {}) if isinstance(slot_bindings, dict) else {}
    for slot_entry in contributes.get("uiSlots") or []:
        if not _is_slot_exclusive(slot_entry, contracts_reg):
            continue
        slot_name = str(slot_entry["slot"])
        bound_rec = bindings_map.get(slot_name) if isinstance(bindings_map, dict) else None
        bound_owner = bound_rec.get("owner") if isinstance(bound_rec, dict) else None

        others: list[str] = []
        for other in installed_plugins or []:
            if not isinstance(other, dict):
                continue
            other_id = str(other.get("id", ""))
            if not other_id or other_id == plugin_id:
                continue
            other_slots = (other.get("contributes") or {}).get("uiSlots") or []
            if any(isinstance(oslot, dict) and oslot.get("slot") == slot_name for oslot in other_slots):
                others.append(other_id)
        others = sorted(set(others))

        if bound_owner is not None and bound_owner != plugin_id:
            bump("BLOCKED")
            quarantined = True
            collision = {
                "slot": slot_name,
                "owner": bound_owner,
                "competing": sorted(set(others + [plugin_id])),
                "reason": "explicit_binding_owned_by_other",
            }
            slot_collisions.append(collision)
            msg = (
                f"Exclusive UI slot '{slot_name}' is bound to '{bound_owner}'; "
                f"plugin '{plugin_id}' is quarantined until rebound."
            )
            add_reason("SLOT_COLLISION", "BLOCKED", msg, collision)
            add_cond(
                "BLOCKED",
                "human_only",
                msg,
                False,
                [
                    {
                        "label": f"Bind Slot to {plugin_id}",
                        "api": f"/api/updates/tx/{tx_id}/bind-slot?slot={slot_name}&owner={plugin_id}",
                        "tier": 3,
                    },
                    quarantine_action,
                ],
            )
        elif bound_owner is None and others:
            bump("BLOCKED")
            quarantined = True
            claimants = sorted(set(others + [plugin_id]))
            collision = {
                "slot": slot_name,
                "owner": None,
                "claimants": claimants,
                "reason": "unresolved_exclusive_slot_clash",
            }
            slot_collisions.append(collision)
            msg = (
                f"Exclusive UI slot '{slot_name}' clash between {', '.join(claimants)}; "
                "explicit binding required (no silent last-write-wins)."
            )
            add_reason("SLOT_COLLISION", "BLOCKED", msg, collision)
            actions = [
                {
                    "label": f"Bind Slot to {cid_owner}",
                    "api": f"/api/updates/tx/{tx_id}/bind-slot?slot={slot_name}&owner={cid_owner}",
                    "tier": 3,
                }
                for cid_owner in claimants
            ]
            actions.append(quarantine_action)
            add_cond("BLOCKED", "human_only", msg, False, actions)

    return {
        "pluginId": plugin_id,
        "verdict": verdict,
        "blocksUpdate": verdict != "READY",
        "quarantined": quarantined,
        "reasons": reasons,
        "conditions": conditions,
        "remappedAnchors": remapped_anchors,
        "absorbedTags": absorbed_tags,
        "slotCollisions": slot_collisions,
        "validation": validation,
    }


def build_update_gate(
    *,
    tx_id: str,
    target_version: str,
    target_core_sha: str,
    preflight_results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble an ``update-gate.v1`` payload from plugin preflight results."""
    conditions: list[dict[str, Any]] = []
    idx = 1
    for res in preflight_results:
        for cond in res.get("conditions", []):
            cloned = dict(cond)
            cloned["id"] = f"cond_{idx}"
            idx += 1
            conditions.append(cloned)
    count = len(conditions)
    if count == 0:
        status = "STAGED"
        headline = f"Update to {target_version} is ready to stage"
    else:
        status = "GATE_BLOCKED"
        noun = "condition is" if count == 1 else "conditions are"
        headline = f"Update to {target_version} is paused until {count} {noun} met"
    return {
        "schema": UPDATE_GATE_SCHEMA,
        "txId": tx_id,
        "status": status,
        "target": {"version": target_version, "coreSha": target_core_sha},
        "headline": headline,
        "conditions": conditions,
    }


# ---------------------------------------------------------------------------
# Atomic Zone C slot-bindings.json manager
# ---------------------------------------------------------------------------


def _empty_slot_bindings() -> dict[str, Any]:
    return {
        "schema": SLOT_BINDINGS_SCHEMA,
        "bindings": {},
        "quarantined": {},
    }


class SlotBindingsStore:
    """Atomic, symlink-free Zone C ``slot-bindings.json`` collision resolver.

    Never applies silent last-write-wins for exclusive UI slots.
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else DEFAULT_SLOT_BINDINGS_PATH

    def load(self) -> dict[str, Any]:
        with _FILE_LOCK:
            if not self.path.exists() and not self.path.is_symlink():
                return _empty_slot_bindings()
            try:
                data = _read_json_object(self.path, label="slot-bindings.json", reject_symlink=True)
            except ValueError as exc:
                raise SlotBindingsError(str(exc)) from exc
            if data.get("schema") != SLOT_BINDINGS_SCHEMA:
                raise SlotBindingsError(
                    f"slot-bindings.json schema must be '{SLOT_BINDINGS_SCHEMA}', got {data.get('schema')!r}"
                )
            if not isinstance(data.get("bindings"), dict) or not isinstance(data.get("quarantined"), dict):
                raise SlotBindingsError("slot-bindings.json must contain 'bindings' and 'quarantined' objects")
            return data

    def save(self, data: dict[str, Any]) -> dict[str, Any]:
        with _FILE_LOCK:
            if not isinstance(data, dict) or data.get("schema") != SLOT_BINDINGS_SCHEMA:
                raise SlotBindingsError(f"slot-bindings.json schema must be '{SLOT_BINDINGS_SCHEMA}'")
            _atomic_write_json(self.path, data)
            return data

    def get_owner(self, slot: str) -> str | None:
        data = self.load()
        rec = data["bindings"].get(slot)
        if isinstance(rec, dict) and isinstance(rec.get("owner"), str):
            return rec["owner"]
        return None

    def bind_slot(
        self,
        slot: str,
        owner_plugin_id: str,
        *,
        bound_by: str = "human",
        competing: list[str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(slot, str) or not slot.strip():
            raise SlotBindingsError("slot must be a non-empty string")
        if not is_valid_plugin_id(owner_plugin_id):
            raise SlotBindingsError(f"Invalid owner plugin ID: {owner_plugin_id!r}")
        # wp-3qi.2: hold the store lock across the whole read-modify-write so
        # concurrent binders cannot interleave load/save (last-write-wins).
        with _FILE_LOCK:
            data = self.load()
            clean_competing = sorted({c for c in (competing or []) if c != owner_plugin_id})
            data["bindings"][slot] = {
                "owner": owner_plugin_id,
                "competing": clean_competing,
                "boundBy": bound_by,
                "updatedAt": _utc_now_iso(),
            }
            # Remove the newly bound winner from quarantine; keep any competing losers quarantined.
            existing_q = data["quarantined"].get(slot, [])
            if isinstance(existing_q, list):
                kept = [entry for entry in existing_q if isinstance(entry, dict) and entry.get("pluginId") != owner_plugin_id]
                if kept:
                    data["quarantined"][slot] = kept
                else:
                    data["quarantined"].pop(slot, None)
            return self.save(data)

    def unbind_slot(self, slot: str) -> dict[str, Any]:
        # wp-3qi.2: lock held across the read-modify-write (see bind_slot).
        with _FILE_LOCK:
            data = self.load()
            data["bindings"].pop(slot, None)
            return self.save(data)

    def resolve_exclusive_slot(
        self,
        slot: str,
        claimants: list[str],
        *,
        tx_id: str = "tx_pending",
        cond_id: str = "cond_1",
    ) -> dict[str, Any]:
        """Resolve ownership for an exclusive UI slot without silent last-write-wins.

        If multiple plugins claim an unbound exclusive slot, ALL claimants are
        quarantined in ``slot-bindings.json`` and a ``BLOCKED`` ``update-gate.v1``
        condition is returned.
        """
        if not isinstance(slot, str) or not slot.strip():
            raise SlotBindingsError("slot must be a non-empty string")
        unique_claimants = sorted({c for c in claimants if c})
        for pid in unique_claimants:
            if not is_valid_plugin_id(pid):
                raise SlotBindingsError(f"Invalid claimant plugin ID: {pid!r}")
        # wp-3qi.2: hold the store lock across the whole read-modify-write so
        # concurrent resolvers cannot interleave load/save and silently
        # last-write-win an exclusive slot.
        with _FILE_LOCK:
            return self._resolve_exclusive_slot_locked(
                slot, unique_claimants, tx_id=tx_id, cond_id=cond_id
            )

    def _resolve_exclusive_slot_locked(
        self,
        slot: str,
        unique_claimants: list[str],
        *,
        tx_id: str = "tx_pending",
        cond_id: str = "cond_1",
    ) -> dict[str, Any]:
        """Read-modify-write body of ``resolve_exclusive_slot``; the caller must hold ``_FILE_LOCK``."""
        data = self.load()
        rec = data["bindings"].get(slot)
        bound_owner = rec.get("owner") if isinstance(rec, dict) and isinstance(rec.get("owner"), str) else None

        if not unique_claimants:
            return {
                "slot": slot,
                "status": "bound" if bound_owner else "unbound",
                "owner": bound_owner,
                "claimants": [],
                "quarantined": [],
                "verdict": "READY",
                "condition": None,
            }

        now = _utc_now_iso()

        # Single claimant with no conflicting explicit binding.
        if len(unique_claimants) == 1 and (bound_owner is None or bound_owner == unique_claimants[0]):
            owner = unique_claimants[0]
            return {
                "slot": slot,
                "status": "bound" if bound_owner == owner else "resolved",
                "owner": owner,
                "claimants": unique_claimants,
                "quarantined": [],
                "verdict": "READY",
                "condition": None,
            }

        # Explicit binding matches one of the claimants: losers are quarantined.
        if bound_owner is not None and bound_owner in unique_claimants:
            losers = [c for c in unique_claimants if c != bound_owner]
            data["quarantined"][slot] = [
                {
                    "pluginId": loser,
                    "reason": f"Exclusive slot '{slot}' is explicitly bound to '{bound_owner}'.",
                    "recordedAt": now,
                }
                for loser in losers
            ]
            data["bindings"][slot]["competing"] = losers
            data["bindings"][slot]["updatedAt"] = now
            self.save(data)
            cond = None
            if losers:
                cond = _make_condition(
                    cond_id=cond_id,
                    plugin_id=losers[0],
                    verdict_class="BLOCKED",
                    mode="human_only",
                    reason=(
                        f"Exclusive slot '{slot}' is bound to '{bound_owner}'; "
                        f"competing plugin(s) {', '.join(losers)} quarantined."
                    ),
                    can_agent_resolve=False,
                    actions=[
                        {
                            "label": f"Bind Slot to {loser}",
                            "api": f"/api/updates/tx/{tx_id}/bind-slot?slot={slot}&owner={loser}",
                            "tier": 3,
                        }
                        for loser in losers
                    ]
                    + [
                        {
                            "label": "Quarantine & Proceed",
                            "api": f"/api/updates/tx/{tx_id}/quarantine/{losers[0]}",
                            "tier": 3,
                        }
                    ],
                )
            return {
                "slot": slot,
                "status": "bound",
                "owner": bound_owner,
                "claimants": unique_claimants,
                "quarantined": losers,
                "verdict": "BLOCKED" if losers else "READY",
                "condition": cond,
            }

        # Unresolved clash (either unbound with >=2 claimants, or bound to a non-claimant).
        data["quarantined"][slot] = [
            {
                "pluginId": pid,
                "reason": (
                    f"Exclusive slot '{slot}' is bound to '{bound_owner}'."
                    if bound_owner is not None
                    else f"Unresolved exclusive slot '{slot}' clash among {', '.join(unique_claimants)}."
                ),
                "recordedAt": now,
            }
            for pid in unique_claimants
        ]
        self.save(data)
        reason = (
            f"Exclusive slot '{slot}' is bound to '{bound_owner}', conflicting with {', '.join(unique_claimants)}."
            if bound_owner is not None
            else (
                f"Exclusive slot '{slot}' clash among {', '.join(unique_claimants)}; "
                "explicit binding required (no silent last-write-wins)."
            )
        )
        cond = _make_condition(
            cond_id=cond_id,
            plugin_id=unique_claimants[0],
            verdict_class="BLOCKED",
            mode="human_only",
            reason=reason,
            can_agent_resolve=False,
            actions=[
                {
                    "label": f"Bind Slot to {pid}",
                    "api": f"/api/updates/tx/{tx_id}/bind-slot?slot={slot}&owner={pid}",
                    "tier": 3,
                }
                for pid in unique_claimants
            ]
            + [
                {
                    "label": "Quarantine & Proceed",
                    "api": f"/api/updates/tx/{tx_id}/quarantine/{unique_claimants[0]}",
                    "tier": 3,
                }
            ],
        )
        return {
            "slot": slot,
            "status": "quarantined",
            "owner": bound_owner,
            "claimants": unique_claimants,
            "quarantined": unique_claimants,
            "verdict": "BLOCKED",
            "condition": cond,
        }


__all__ = [
    "MANIFEST_SCHEMA",
    "CORE_CONTRACTS_SCHEMA",
    "SYMBOL_MOVES_SCHEMA",
    "UPDATE_GATE_SCHEMA",
    "SLOT_BINDINGS_SCHEMA",
    "REQUIRED_CONTRACT_SURFACES",
    "VALID_ORIGINS",
    "VALID_TRUST_TIERS",
    "VALID_RUNTIME_KINDS",
    "VALID_VERDICTS",
    "MAX_THEMES_PER_PLUGIN",
    "RESERVED_THEME_IDS",
    "ALLOWED_THEME_TOKENS",
    "REQUIRED_THEME_COLOR_TOKENS",
    "MAX_CHAT_CARDS_PER_PLUGIN",
    "RESERVED_CHAT_CARD_FENCES",
    "MAX_SCHEDULES_PER_PLUGIN",
    "SCHEDULE_OFFLINE_POLICIES",
    "MAX_NOTIFIERS_PER_PLUGIN",
    "VALID_NOTIFIER_SIGNALS",
    "NOTIFIER_OFFLINE_POLICIES",
    "MAX_JOBS_PER_PLUGIN",
    "JOB_LANES",
    "MAX_SAVED_VIEWS_PER_PLUGIN",
    "RESERVED_SAVED_VIEW_IDS",
    "SAVED_VIEW_LAYOUTS",
    "SAVED_VIEW_GROUP_BY",
    "SAVED_VIEW_SORT_BY",
    "SAVED_VIEW_STATUSES",
    "SAVED_VIEW_ISSUE_TYPES",
    "SAVED_VIEW_FILTER_KEYS",
    "MAX_COCKPIT_WIDGETS_PER_PLUGIN",
    "COCKPIT_WIDGET_SIZES",
    "MAX_COMPOSER_ACTIONS_PER_PLUGIN",
    "RESERVED_SLASH_COMMANDS",
    "COMPOSER_ACTION_PLACEMENTS",
    "COMPOSER_ACTION_KINDS",
    "MAX_PERSONAS_PER_PLUGIN",
    "RESERVED_PERSONA_IDS",
    "ALLOWED_PERSONA_AVATAR_EXTS",
    "MAX_COMPUTE_PROVIDERS_PER_PLUGIN",
    "COMPUTE_PROVIDER_TRANSPORTS",
    "COMPUTE_PROVIDER_BASE_URL_POLICIES",
    "COMPUTE_PROVIDER_CAPABILITIES",
    "MAX_GUIDE_SECTIONS_PER_PLUGIN",
    "GUIDE_SECTION_KINDS",
    "MAX_ONBOARDING_STEPS_PER_PLUGIN",
    "MAX_TRAY_ITEMS_PER_PLUGIN",
    "TRAY_ITEM_ACTION_KINDS",
    "MAX_MOBILE_CARDS_PER_PLUGIN",
    "MOBILE_CARD_SLOT_ID",
    "normalize_theme_token_key",
    "is_safe_css_color",
    "is_safe_theme_length",
    "is_safe_theme_swatch",
    "DEFAULT_CORE_CONTRACTS_PATH",
    "DEFAULT_SYMBOL_MOVES_PATH",
    "DEFAULT_SLOT_BINDINGS_PATH",
    "ContractRegistryError",
    "SlotBindingsError",
    "SemVer",
    "parse_semver",
    "validate_semver_range",
    "semver_satisfies",
    "load_core_contracts",
    "load_symbol_moves",
    "is_valid_plugin_id",
    "is_valid_namespaced_skill",
    "normalize_repo_rel_path",
    "is_banned_l4_path",
    "match_v1_ui_slot",
    "resolve_symbol_move",
    "validate_manifest",
    "validate_manifest_file",
    "preflight_plugin",
    "build_update_gate",
    "SlotBindingsStore",
]
