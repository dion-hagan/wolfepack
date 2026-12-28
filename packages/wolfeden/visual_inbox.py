"""Visual Output Inbox backend for WolfeDen.

Stdlib-only scanner and review-state store that extracts visual deliverables
(inline HTML/SVG report cards, workspace-fenced images, PDFs, and Markdown
previews) from recent assistant transcripts, enforces ``server.py`` workspace
path fencing, persists reviewed state atomically, and serves thin HTTP routes.
"""

from __future__ import annotations

import collections
import datetime as _datetime
import hashlib
import html as _html
import json
import os
import pathlib
import re
import threading
import urllib.parse
from typing import Any

DEFAULT_INBOX_STATE_PATH = pathlib.Path.home() / ".wolfepack" / "visual-inbox-state.json"

IMAGE_EXTS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"})
PDF_EXTS: frozenset[str] = frozenset({".pdf"})
MARKDOWN_EXTS: frozenset[str] = frozenset({".md", ".markdown", ".mdx"})
VALID_KINDS: frozenset[str] = frozenset({"html", "image", "pdf", "markdown"})

MAX_SESSIONS_TO_SCAN = 40
MAX_EXTRACT_CACHE_ENTRIES = 128
MAX_HARNESS_READ_BYTES = 1_500_000
MAX_HTML_CONTENT_BYTES = 256 * 1024
MAX_MD_CONTENT_BYTES = 131_072
MAX_LOCAL_PDF_BYTES = 25 * 1024 * 1024
DEFAULT_LIST_LIMIT = 60
MAX_LIST_LIMIT = 500
MAX_TITLE_LEN = 120
MAX_SUMMARY_LEN = 160

_STATE_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_EXTRACT_CACHE: collections.OrderedDict[tuple[str, str, Any], list[dict[str, Any]]] = collections.OrderedDict()
_DEMO_REVIEWED: set[str] = set()
_DEMO_SAVED: dict[str, dict[str, Any]] = {}

_OUTPUT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ARTIFACT_KEY_RE = re.compile(r"^[A-Za-z0-9._:@=-]{1,160}$")
MAX_SAVED_ARTIFACTS = 2000
MAX_SAVED_TITLE_LEN = 160
MAX_SAVED_PATH_LEN = 1024
MAX_SAVED_META_BYTES = 16_384
VALID_SAVED_TYPES: frozenset[str] = frozenset({
    "html", "svg", "card", "code", "image", "pdf", "markdown", "doc", "other",
})
_FENCE_BLOCK_RE = re.compile(
    r"(?P<prefix>^|\n)[ \t]*(?P<ticks>`{3,})[ \t]*(?P<lang>[A-Za-z0-9_+-]*)[ \t]*(?P<info>[^\n]*)\n(?P<body>.*?)(?:\n[ \t]*(?P=ticks)[ \t]*(?=\n|$)|[ \t]*(?P=ticks)[ \t]*(?=\n|$))",
    re.DOTALL,
)
_MD_HEADING_LINE_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")
_MD_H1_RE = re.compile(r"^[ \t]{0,3}#[ \t]+(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)
_HTML_TAG_CHECK_RE = re.compile(r"<[a-zA-Z]")
_HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_HTML_HEADING_RE = re.compile(r"<h([1-4])[^>]*>(.*?)</h\1>", re.DOTALL | re.IGNORECASE)
_STYLE_SCRIPT_RE = re.compile(r"<(style|script)\b[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_MD_IMAGE_RE = re.compile(r"!\[(?P<alt>[^\]]*)\]\((?P<target>[^)\n]+)\)")
_MD_LINK_RE = re.compile(r"(?<!!)\[(?P<label>[^\]]*)\]\((?P<target>[^)\n]+)\)")
_BARE_FILE_URL_RE = re.compile(r"file://[^\s<>()\[\]\"'`]+", re.IGNORECASE)
_LOCAL_API_PREFIXES = ("/api/local-image?", "/api/local-file?", "/api/local-pdf?")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_LINE_ANCHOR_RE = re.compile(r"#L?\d+(?:-L?\d+)?$", re.IGNORECASE)
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MD_DECORATION_RE = re.compile(r"^(?:>+\s*|[-*+]\s+|\d+\.\s+)")

# --- Styled-title probes (wp-e3l.19) ---------------------------------------------
# Run over <style>/<script>-stripped code, first ~3000 chars; captures stay bounded
# (leaf/inline text only, max 120 chars) so no pattern can backtrack catastrophically.
_HTML_ROLE_HEADING_RE = re.compile(r"<[^>]*\srole\s*=\s*[\"']?heading[\"']?[^>]*>([^<]{3,120})", re.IGNORECASE)
_HTML_CLASS_TITLE_RE = re.compile(
    r"<(?:div|span|p|header|strong|caption|figcaption)(?=[^>]*\sclass\s*=\s*[\"'][^\"']*(?:title|heading|hdr)[^\"']*[\"'])[^>]*>([^<]{3,120})<",
    re.IGNORECASE,
)
_HTML_STYLE_EL_RE = re.compile(r"<(div|span|p|strong|header)\b([^>]*)>([^<]{3,120})<", re.IGNORECASE)
_HTML_ARIA_LABEL_RE = re.compile(
    r"<(?:svg|section|article|div)\b[^>]*\saria-label\s*=\s*(?:\"([^\"]{3,120})\"|'([^']{3,120})')",
    re.IGNORECASE,
)
_FONT_SIZE_RE = re.compile(r"font-size\s*:\s*([\d.]+)\s*(px|rem|em)\b", re.IGNORECASE)
_FONT_WEIGHT_RE = re.compile(r"font-weight\s*:\s*(bold|[6-9]00)\b", re.IGNORECASE)
_SVG_TEXT_RE = re.compile(r"<text\b[^>]*>([^<]{3,120})", re.IGNORECASE)
_STYLED_TITLE_WINDOW = 3000

# --- Curated inbox contract (wp-e3l.19) -------------------------------------------
# Explicit markers on a fence info string or its HTML/SVG body win over every
# heuristic; untagged HTML/SVG cards are curated from the triggering turn's context.
_INBOX_EXCLUDE_INFO_TOKENS = frozenset({"status", "no-inbox", "bead"})
_INBOX_INCLUDE_INFO_TOKENS = frozenset({"inbox", "mockup", "design", "summary", "audit", "decision"})
_INBOX_EXCLUDE_COMMENT_RE = re.compile(r"<!--\s*inbox\s*:\s*exclude\s*-->", re.IGNORECASE)
_INBOX_INCLUDE_COMMENT_RE = re.compile(r"<!--\s*inbox\s*:\s*include\s*-->", re.IGNORECASE)
_INBOX_EXCLUDE_ATTR_RE = re.compile(r"data-inbox\s*=\s*[\"']?exclude[\"']?(?![A-Za-z0-9_-])", re.IGNORECASE)
_INBOX_INCLUDE_ATTR_RE = re.compile(r"data-inbox\s*=\s*[\"']?include[\"']?(?![A-Za-z0-9_-])", re.IGNORECASE)

_ACTION_CARD_LANGS = frozenset({"action-card", "decision-card", "dispatch-card"})
_NON_HUMAN_SENDER_TYPES = frozenset({
    "beta_callback", "bridge_reply", "bridge_dispatch", "pulse_resume",
    "cron", "system", "agent", "mention_consult",
})
# Word boundaries sit inside each letter-ending alternative: a trailing \b after
# the group would never match the real "[Pulse: LOCK DRAIN | ...]" envelopes
# (pulse.py), where ":" is followed by a space. Bare "[Pulse:" is the prefix
# convention pulse.py itself uses, so the colon variant needs no boundary.
_AUTOMATED_PROMPT_RE = re.compile(
    r"^\s*\[(?:Pulse(?:\s+Auto-Resume\b|\s+Lock\b|\s+Wind-Down\b|:)"
    r"|Beta\s+Completed\b|Ready\s+Queue\s+Auto-Wake\b|Cross-Project\s+Bridge\b|Bridge\s+(?:Inbox|Dispatch|Reply)\b"
    r"|Cron\b|Watchdog\b|Auto-Resume\b|Shift\s+Rotation\b|System\s+Notice\b)"
    r"|^\s*This is a fresh shift automatically rotated\b",
    re.IGNORECASE,
)
_BEAD_ID_RE = re.compile(r"\b(?:wp|bd|bs|wd)-[a-z0-9]{2,6}(?:\.\d+)?\b", re.IGNORECASE)
_BEAD_STATUS_TITLE_RE = re.compile(
    r"(?:\bbeads?\s+(?:filed|created|closed|updated|claimed|ledger|queue|backlog|status|rollup|hygiene|cleanup|list|summary|report|triage)"
    r"|\b(?:filed|created|closed|updated|new|open|ready)\s*\d*\s*beads?"
    r"|\bclosed[\s-]+epic"
    r"|\b(?:epic|initiative)\s+(?:closed|rollup|status|hygiene))\b",
    re.IGNORECASE,
)
_BEAD_STATUS_WORD_RE = re.compile(r"\b(?:open|closed|in_progress|ready|filed|backlog|epic)\b", re.IGNORECASE)
_DESIGN_EXEMPT_TITLE_RE = re.compile(r"\b(?:design|mockup|explainer|comparison|guide|audit)\b", re.IGNORECASE)
_PULSE_STATUS_TITLE_RE = re.compile(
    r"\bpulse\s+(?:sprint|checkpoint|wind[\s-]?down|lock|drain|resume|auto[\s-]?resume|window|status|clear(?:ed)?|gate|check|countdown|heartbeat)\b"
    r"|^(?:\d{1,2}:\d{2}\s*(?:am|pm)?\s*(?:pt|pst|pdt|utc)?\s*)?pulse\b",
    re.IGNORECASE,
)
_BETA_PUP_STATUS_RE = re.compile(
    r"\b(?:beta|pup)s?\s+(?:completed|complete|landed|merged|shipped|drained|wave|shift|status|rebound|dispatched|spawned|launched|check[\s-]?in|update|ack)\b"
    r"|\bwave\s+\d+\s+(?:complete|completed|landed|shipped|status|update|summary)\b"
    r"|\b(?:ready\s+)?queue\s+(?:drained|cleared|empty|status|sweep)\b",
    re.IGNORECASE,
)
_BRIDGE_STATUS_RE = re.compile(
    r"\bbridge\s+(?:ack|acknowledged|dispatch|dispatched|inbox|memo|reply|handoff|status)\b"
    r"|\bcross[\s-]project\s+bridge\b",
    re.IGNORECASE,
)
_SCALE_STATUS_RE = re.compile(
    r"\b(?:scale[\s-]?up|heartbeat|standby|going\s+idle|idle\s+check|shift\s+(?:handoff|rotation|status|check)"
    r"|inbox\s+(?:drained|cleared|zero)|wind[\s-]?down\s+(?:wrap|status|checkpoint)|status\s+(?:rollup|update|ping|check|ack)"
    r"|all\s+clear|standing\s+by)\b",
    re.IGNORECASE,
)
_ROUTINE_ACK_RE = re.compile(
    r"\b(?:acked|queued|dispatched|standing\s+by|idle|merged|closed|drained|resumed)\b",
    re.IGNORECASE,
)
_COMPLETION_STATUS_TITLE_RE = re.compile(
    r"^(?:done|complete|completed|finished|applied|updated|fixed|merged|shipped|ready|ok|ack(?:ed)?|task\s+update|status(?:\s+update)?)\b",
    re.IGNORECASE,
)
_ACTION_REQUIRED_RE = re.compile(
    r"\b(?:action\s+(?:required|needed)|decision\s+(?:required|needed)|approval\s+(?:required|needed)"
    r"|needs\s+(?:your|approval|decision)|your\s+(?:call|decision)|choose\s+an?\s+option|pick\s+an?\s+option"
    r"|awaiting\s+approval|waiting\s+on\s+(?:ceo|user|human|owner|you))\b",
    re.IGNORECASE,
)
_ACTION_NEG_PREFIX_RE = re.compile(
    r"\b(?:no|none|not|never|zero|without|neither|nor|don['’]?t|doesn['’]?t|didn['’]?t|won['’]?t|nothing)\b"
    r"(?:\s+(?:further|more|extra|additional|human|user|ceo|immediate|pending))?\s*$",
    re.IGNORECASE,
)
_ACTION_NEG_SUFFIX_RE = re.compile(
    r"^\s*(?:[:—–-]\s*(?:none|no|n/a|nothing|0|zero)\b|(?:by|from)\s+(?:nobody|no\s+one|none)\b"
    r"|is\s+(?:not\s+(?:needed|required)|unnecessary)\b)",
    re.IGNORECASE,
)
_ACTION_CLAUSE_BREAK_RE = re.compile(r"[.!?\n;]")
_DELIVERABLE_REQUEST_RE = re.compile(
    r"\b(?:mockup|mock-up|wireframe|prototype|architecture|blueprint|rfc|proposal|comparison"
    r"|tradeoff|trade-off|matrix|diagram|flowchart|chart|graph|svg|plot|sparkline|dashboard"
    r"|benchmark|forecast|roadmap|explainer|walkthrough|spec|specification|breakdown|digest|recap"
    r"|summarize|visualize)\b"
    r"|\b(?:give\s+me|write|build|create|make|generate|draft|produce|prepare|run|do)\s+"
    r"(?:(?:a|an|the)\s+)?(?:(?:concise|quick|full|detailed|visual|brief|short)\s+)?"
    r"(?:summary|audit|report|review|analysis|guide|plan|table|layout|visual|design|card)\b"
    r"|\b(?:show\s+me|draw|render)\s+(?:(?:a|an|the)\s+)?"
    r"(?:visual|chart|diagram|graph|mockup|wireframe|table|comparison|breakdown|layout|preview|summary|dashboard)\b"
    r"|\b(?:ui/ux|ux)\s+(?:audit|review|mockup|design|deep\s+dive|spec|critique)\b",
    re.IGNORECASE,
)
_DELIVERABLE_TITLE_RE = re.compile(
    r"\b(?:mockup|wireframe|design|spec|comparison|vs|audit|explainer|guide|benchmark|report|summary"
    r"|architecture|forecast|roadmap|diagram|chart|visual|sparkline|proposal|analysis|breakdown"
    r"|decision|scope|math|matrix|review)\b",
    re.IGNORECASE,
)
_STRUCTURAL_CARD_RE = re.compile(r"<(?:svg|table|canvas|figure)\b", re.IGNORECASE)
_FENCE_QUOTED_ATTR_RE = re.compile(r"""[a-z0-9_-]+\s*=\s*(?:"[^"]*"|'[^']*')""", re.IGNORECASE)
_FENCE_TOKEN_SPLIT_RE = re.compile(r"[\s,;]+")
_PLAIN_TEXT_WINDOW = 800
_ACTION_TEXT_WINDOW = 8000

_DEMO_ITEMS: tuple[dict[str, Any], ...] = (
    {
        "id": "demo-html-report-01",
        "kind": "html",
        "lang": "html",
        "title": "Release Readiness Summary",
        "summary": "All core checks green across backend, frontend, and isolation suites. Zero blockers remaining for ship window.",
        "curated": True,
        "filter_reason": "demo",
        "project_id": "demo-acme-api",
        "project_name": "Acme API",
        "project_slug": "acme-api",
        "thread_id": "claude:demo-wolfe-main",
        "thread_title": "Release Readiness Audit",
        "agent_name": "Wolfe",
        "role": "alpha",
        "created_at": "2026-12-20T22:45:00Z",
        "preview_url": "",
        "html_content": (
            "<div style=\"font-family:system-ui,sans-serif;padding:16px;background:var(--surface,#18181b);"
            "color:var(--text,#f4f4f5);border-radius:10px;border:1px solid rgba(128,128,128,.25)\">"
            "<h2 style=\"margin:0 0 8px\">Release Readiness Summary</h2>"
            "<p style=\"margin:0 0 12px;color:var(--muted,#a1a1aa)\">All core checks green across backend, frontend, and isolation suites.</p>"
            "<div style=\"display:grid;grid-template-columns:repeat(3,1fr);gap:8px\">"
            "<div style=\"padding:10px;border-radius:8px;background:var(--bg,#09090b)\"><strong>Tests</strong><div style=\"color:var(--ok,#22c55e)\">100% Pass</div></div>"
            "<div style=\"padding:10px;border-radius:8px;background:var(--bg,#09090b)\"><strong>Blockers</strong><div>0 Open</div></div>"
            "<div style=\"padding:10px;border-radius:8px;background:var(--bg,#09090b)\"><strong>Status</strong><div>Ready</div></div>"
            "</div></div>"
        ),
        "markdown_content": "",
        "file_path": "",
        "file_name": "",
    },
    {
        "id": "demo-md-preview-01",
        "kind": "markdown",
        "lang": "markdown",
        "title": "Visual Inbox Architecture Notes",
        "summary": "Summary of workspace-fenced deliverable extraction, deterministic IDs, and atomic review-state persistence.",
        "curated": True,
        "filter_reason": "demo",
        "project_id": "demo-acme-web",
        "project_name": "Acme Web",
        "project_slug": "acme-web",
        "thread_id": "claude:demo-beta-ui",
        "thread_title": "Inbox Design Review",
        "agent_name": "Beta UI",
        "role": "beta",
        "created_at": "2026-12-20T22:15:00Z",
        "preview_url": "",
        "html_content": "",
        "markdown_content": (
            "# Visual Inbox Architecture Notes\n\n"
            "Summary of workspace-fenced deliverable extraction, deterministic IDs, "
            "and atomic review-state persistence.\n\n"
            "- Extracts inline HTML/SVG report cards, images, PDFs, and Markdown previews.\n"
            "- Validates every local path against allowed workspace roots.\n"
            "- Persists reviewed state atomically with ISO-8601 UTC timestamps.\n"
        ),
        "file_path": "",
        "file_name": "visual-inbox-notes.md",
    },
)


def _now_iso_utc() -> str:
    return _datetime.datetime.now(_datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_utc(val: Any) -> str:
    """Normalize an epoch timestamp or ISO string to ``YYYY-MM-DDTHH:MM:SSZ``."""
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        try:
            dt = _datetime.datetime.fromtimestamp(float(val), tz=_datetime.timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except (OSError, OverflowError, ValueError):
            return _now_iso_utc()
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return _now_iso_utc()
        norm = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = _datetime.datetime.fromisoformat(norm)
        except ValueError:
            try:
                dt = _datetime.datetime.fromtimestamp(float(text), tz=_datetime.timezone.utc)
            except (OSError, OverflowError, ValueError):
                return _now_iso_utc()
        else:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_datetime.timezone.utc)
            dt = dt.astimezone(_datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return _now_iso_utc()


def _resolve_state_path() -> pathlib.Path:
    env_file = (os.environ.get("WOLFEPACK_VISUAL_INBOX_STATE_FILE") or "").strip()
    if env_file:
        return pathlib.Path(env_file)
    data_dir = (os.environ.get("WOLFEDEN_DATA_DIR") or "").strip()
    if data_dir:
        return pathlib.Path(data_dir) / "visual-inbox-state.json"
    return pathlib.Path(DEFAULT_INBOX_STATE_PATH)


def is_valid_artifact_key(key: Any) -> bool:
    """True when ``key`` is a safe, bounded, URL-segment-friendly artifact key."""
    if not isinstance(key, str):
        return False
    text = key.strip()
    if not text or text != key:
        return False
    if ".." in text or "/" in text or "\\" in text:
        return False
    return bool(_ARTIFACT_KEY_RE.fullmatch(text))


def _normalize_saved_record(artifact_key: str, raw: dict[str, Any], *, saved_at: str | None = None) -> dict[str, Any]:
    raw_type = str(raw.get("type") or raw.get("kind") or "other").strip().lower()
    if raw_type not in VALID_SAVED_TYPES:
        raw_type = "other"
    meta_raw = raw.get("meta")
    meta: dict[str, Any] = {}
    if isinstance(meta_raw, dict):
        try:
            encoded = json.dumps(meta_raw, ensure_ascii=False)
            if len(encoded.encode("utf-8")) <= MAX_SAVED_META_BYTES:
                meta = dict(meta_raw)
        except (TypeError, ValueError):
            meta = {}
    ts = _iso_utc(saved_at if saved_at is not None else raw.get("saved_at"))
    path_val = str(raw.get("path") or "").strip()[:MAX_SAVED_PATH_LEN]
    return {
        "artifact_key": artifact_key,
        "title": _truncate_text(str(raw.get("title") or artifact_key), MAX_SAVED_TITLE_LEN),
        "type": raw_type,
        "session_id": str(raw.get("session_id") or "").strip()[:256],
        "project_id": str(raw.get("project_id") or "").strip()[:128],
        "path": path_val,
        "meta": meta,
        "saved_at": ts,
    }


def _load_state_unlocked(state_path: pathlib.Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {"version": 1, "reviewed": {}, "saved_artifacts": {}}
    try:
        raw = state_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return {"version": 1, "reviewed": {}, "saved_artifacts": {}}
    if not isinstance(data, dict):
        return {"version": 1, "reviewed": {}, "saved_artifacts": {}}
    reviewed_raw = data.get("reviewed")
    reviewed: dict[str, str] = {}
    if isinstance(reviewed_raw, dict):
        for k, v in reviewed_raw.items():
            if isinstance(k, str) and _OUTPUT_ID_RE.fullmatch(k):
                reviewed[k] = _iso_utc(v) if v else _now_iso_utc()
    saved_raw = data.get("saved_artifacts")
    saved: dict[str, dict[str, Any]] = {}
    if isinstance(saved_raw, dict):
        for k, v in saved_raw.items():
            if isinstance(k, str) and is_valid_artifact_key(k) and isinstance(v, dict):
                saved[k] = _normalize_saved_record(k, v)
    return {"version": 1, "reviewed": reviewed, "saved_artifacts": saved}


def _save_state_unlocked(state_path: pathlib.Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_name(f".{state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    payload = {
        "version": 1,
        "reviewed": dict(state.get("reviewed") or {}),
        "saved_artifacts": dict(state.get("saved_artifacts") or {}),
    }
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(encoded)
            fh.flush()
        os.replace(tmp_path, state_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _load_reviewed_map() -> dict[str, str]:
    with _STATE_LOCK:
        state_path = _resolve_state_path()
        return dict(_load_state_unlocked(state_path)["reviewed"])


def load_saved_artifacts_map(*, demo_mode: bool = False) -> dict[str, dict[str, Any]]:
    """Return a copy of the unified durable saved-artifacts map keyed by artifact_key."""
    with _STATE_LOCK:
        if demo_mode:
            return {k: dict(v) for k, v in _DEMO_SAVED.items()}
        state_path = _resolve_state_path()
        return {k: dict(v) for k, v in _load_state_unlocked(state_path)["saved_artifacts"].items()}


def get_saved_artifact(artifact_key: str, *, demo_mode: bool = False) -> dict[str, Any] | None:
    """Return a single saved artifact record, or ``None`` if absent."""
    if not is_valid_artifact_key(artifact_key):
        return None
    with _STATE_LOCK:
        if demo_mode:
            found = _DEMO_SAVED.get(artifact_key)
            return dict(found) if found is not None else None
        state_path = _resolve_state_path()
        found = _load_state_unlocked(state_path)["saved_artifacts"].get(artifact_key)
        return dict(found) if found is not None else None


def list_saved_artifacts(*, project_id: str = "", demo_mode: bool = False) -> list[dict[str, Any]]:
    """Return saved artifacts sorted newest-first, optionally filtered by project_id."""
    saved_map = load_saved_artifacts_map(demo_mode=demo_mode)
    target_pid = str(project_id or "").strip()
    items = [
        rec for rec in saved_map.values()
        if not target_pid or str(rec.get("project_id") or "").strip() == target_pid
    ]
    items.sort(key=lambda r: r.get("artifact_key", ""))
    items.sort(key=lambda r: r.get("saved_at", ""), reverse=True)
    return items


def save_artifact(record: dict[str, Any], *, demo_mode: bool = False) -> tuple[dict[str, Any], bool]:
    """Idempotently save/favorite an artifact in the shared visual-inbox state store.

    Returns ``(normalized_record, created)``. Preserves original ``saved_at`` on
    idempotent re-save of an existing ``artifact_key``.
    """
    if not isinstance(record, dict):
        raise ValueError("artifact record must be an object")
    raw_key = record.get("artifact_key")
    if not is_valid_artifact_key(raw_key):
        raise ValueError("invalid artifact_key")
    key = raw_key
    with _STATE_LOCK:
        if demo_mode:
            existing = _DEMO_SAVED.get(key)
            saved_at = existing["saved_at"] if existing is not None else _now_iso_utc()
            normalized = _normalize_saved_record(key, record, saved_at=saved_at)
            if existing is None and len(_DEMO_SAVED) >= MAX_SAVED_ARTIFACTS:
                raise ValueError(f"maximum of {MAX_SAVED_ARTIFACTS} saved artifacts reached")
            _DEMO_SAVED[key] = normalized
            return dict(normalized), existing is None
        state_path = _resolve_state_path()
        state = _load_state_unlocked(state_path)
        saved_map = state["saved_artifacts"]
        existing = saved_map.get(key)
        if existing is None and len(saved_map) >= MAX_SAVED_ARTIFACTS:
            raise ValueError(f"maximum of {MAX_SAVED_ARTIFACTS} saved artifacts reached")
        saved_at = existing["saved_at"] if existing is not None else _now_iso_utc()
        normalized = _normalize_saved_record(key, record, saved_at=saved_at)
        saved_map[key] = normalized
        _save_state_unlocked(state_path, state)
        return dict(normalized), existing is None


def delete_saved_artifact(artifact_key: str, *, demo_mode: bool = False) -> dict[str, Any] | None:
    """Delete a saved artifact by key and return the removed record, or ``None`` if absent."""
    if not is_valid_artifact_key(artifact_key):
        raise ValueError("invalid artifact_key")
    with _STATE_LOCK:
        if demo_mode:
            return _DEMO_SAVED.pop(artifact_key, None)
        state_path = _resolve_state_path()
        state = _load_state_unlocked(state_path)
        saved_map = state["saved_artifacts"]
        removed = saved_map.pop(artifact_key, None)
        if removed is None:
            return None
        _save_state_unlocked(state_path, state)
        return dict(removed)


def clear_inbox_cache() -> None:
    """Drop all cached transcript extraction results."""
    with _CACHE_LOCK:
        _EXTRACT_CACHE.clear()
    with _STATE_LOCK:
        _DEMO_REVIEWED.clear()
        _DEMO_SAVED.clear()


def _cache_get(key: tuple[str, str, Any]) -> list[dict[str, Any]] | None:
    with _CACHE_LOCK:
        entry = _EXTRACT_CACHE.get(key)
        if entry is None:
            return None
        _EXTRACT_CACHE.move_to_end(key)
        return entry


def _cache_put(key: tuple[str, str, Any], items: list[dict[str, Any]]) -> None:
    with _CACHE_LOCK:
        _EXTRACT_CACHE[key] = items
        _EXTRACT_CACHE.move_to_end(key)
        while len(_EXTRACT_CACHE) > MAX_EXTRACT_CACHE_ENTRIES:
            _EXTRACT_CACHE.popitem(last=False)


def _has_dotdot_segment(path_str: str) -> bool:
    for part in re.split(r"[\\/]", path_str):
        if part == "..":
            return True
    return False


def _unwrap_local_api_path(raw: str) -> str | None:
    """Unwrap ``/api/local-{image,file,pdf}?path=...`` to its underlying path."""
    lower = raw.lower()
    if any(lower.startswith(prefix) for prefix in _LOCAL_API_PREFIXES):
        parsed = urllib.parse.urlparse(raw)
        qs = urllib.parse.parse_qs(parsed.query)
        vals = qs.get("path")
        if vals and vals[0]:
            return vals[0]
        return None
    return raw


def _clean_md_link_target(raw: str) -> str:
    target = raw.strip()
    if target.startswith("<") and ">" in target:
        return target[1:target.index(">")].strip()
    # Strip optional markdown link title: path "title" or path 'title'
    m = re.match(r'^(\S+)\s+["\'].*["\']$', target)
    if m:
        return m.group(1).strip()
    return target


def validate_workspace_file_path(
    raw_path: str,
    srv: Any,
    allowed_exts: frozenset[str],
    session_cwd: str = "",
) -> str | None:
    """Validate and resolve a local workspace deliverable path.

    Reuses ``server.py`` parsing, sensitive-file denial, and allowed-root checks
    both before and after ``os.path.realpath`` so symlinks and traversal cannot
    escape workspace boundaries.
    """
    if not isinstance(raw_path, str):
        return None
    p = raw_path.strip()
    if not p or "\x00" in p or "%00" in p.lower():
        return None

    unwrapped = _unwrap_local_api_path(p)
    if unwrapped is None:
        return None
    p = unwrapped.strip()
    if not p or "\x00" in p or "%00" in p.lower():
        return None

    low = p.lower()
    if low.startswith(("http://", "https://", "mailto:", "javascript:", "data:", "#")):
        return None

    if not low.startswith("file://"):
        p = _LINE_ANCHOR_RE.sub("", p)
        if not p:
            return None

    # Reject path traversal in both raw and single-unquoted forms.
    if _has_dotdot_segment(p):
        return None
    if "%" in p and _has_dotdot_segment(urllib.parse.unquote(p)):
        return None

    candidate = p
    is_relative = (
        not low.startswith("file://")
        and not p.startswith(("/", "\\"))
        and not _WIN_DRIVE_RE.match(p)
    )
    if is_relative:
        cwd_str = str(session_cwd or "").strip()
        if not cwd_str or not os.path.isdir(cwd_str):
            return None
        candidate = os.path.join(cwd_str, p)
        if _has_dotdot_segment(candidate):
            return None

    try:
        parsed_path = srv._parse_local_file_path(candidate)
    except (ValueError, PermissionError, OSError):
        return None

    if srv._is_sensitive_local_file(parsed_path):
        return None
    req_ext = pathlib.Path(parsed_path).suffix.lower()
    if not req_ext or req_ext not in allowed_exts:
        return None

    try:
        real_target = os.path.realpath(parsed_path)
    except OSError:
        return None

    if not srv._is_path_within_roots(real_target, srv._local_file_allowed_roots()):
        return None
    if srv._is_sensitive_local_file(real_target):
        return None
    real_ext = pathlib.Path(real_target).suffix.lower()
    if not real_ext or real_ext not in allowed_exts:
        return None
    if not os.path.isfile(real_target):
        return None
    return real_target


def _strip_html_text(snippet: str, *, drop_code_blocks: bool = True) -> str:
    txt = _STYLE_SCRIPT_RE.sub(" ", snippet) if drop_code_blocks else snippet
    txt = _TAG_STRIP_RE.sub(" ", txt)
    txt = _html.unescape(txt)
    return _WS_RE.sub(" ", txt).strip()


def _truncate_text(text: str, max_len: int) -> str:
    cleaned = _WS_RE.sub(" ", text or "").strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(0, max_len - 1)].rstrip() + "\u2026"


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _extract_preceding_heading(text_before: str) -> str:
    lines = text_before.splitlines()
    non_empty_seen = 0
    for line in reversed(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("```"):
            break
        m = _MD_HEADING_LINE_RE.match(stripped)
        if m:
            return _strip_html_text(m.group(1), drop_code_blocks=False)
        non_empty_seen += 1
        if non_empty_seen >= 3:
            break
    return ""


def _style_is_prominent(style: str) -> bool:
    """True when an inline style declares a prominent font-size or font-weight."""
    m = _FONT_SIZE_RE.search(style or "")
    if m:
        try:
            value = float(m.group(1))
        except ValueError:
            value = 0.0
        threshold = 15.0 if m.group(2).lower() == "px" else 1.05
        if value >= threshold:
            return True
    return bool(_FONT_WEIGHT_RE.search(style or ""))


def _extract_style_prominent_title(window: str) -> str:
    """First prominent-styled leaf text; all-caps single-word badges only when nothing better."""
    candidates: list[tuple[str, bool]] = []
    for m in _HTML_STYLE_EL_RE.finditer(window):
        if not _style_is_prominent(m.group(2) or ""):
            continue
        text = _strip_html_text(m.group(3), drop_code_blocks=False)
        if not 3 <= len(text) <= 120:
            continue
        is_badge = text.isupper() and len(text.split()) == 1 and len(text) <= 10
        candidates.append((text, is_badge))
    for text, is_badge in candidates:
        if not is_badge:
            return text
    for text, is_badge in candidates:
        if len(text) >= 4:
            return text
    return ""


def _extract_styled_title(window: str) -> str:
    """Probe role=heading, title-ish classes, prominent inline styles, then aria-label."""
    m = _HTML_ROLE_HEADING_RE.search(window)
    if m:
        cand = _strip_html_text(m.group(1), drop_code_blocks=False)
        if 3 <= len(cand) <= 120:
            return cand
    m = _HTML_CLASS_TITLE_RE.search(window)
    if m:
        cand = _strip_html_text(m.group(1), drop_code_blocks=False)
        if 3 <= len(cand) <= 120:
            return cand
    cand = _extract_style_prominent_title(window)
    if cand:
        return cand
    m = _HTML_ARIA_LABEL_RE.search(window)
    if m:
        cand = _strip_html_text(m.group(1) or m.group(2) or "", drop_code_blocks=False)
        if 3 <= len(cand) <= 120:
            return cand
    return ""


def _extract_html_title_and_summary(code: str, lang: str, text_before: str) -> tuple[str, str]:
    title = ""
    tm = _HTML_TITLE_RE.search(code)
    if tm:
        cand = _strip_html_text(tm.group(1), drop_code_blocks=False)
        if cand and cand.lower() not in ("document", "untitled"):
            title = cand
    if not title:
        hm = _HTML_HEADING_RE.search(code)
        if hm:
            cand = _strip_html_text(hm.group(2), drop_code_blocks=False)
            if cand:
                title = cand
    if not title:
        clean_code = _STYLE_SCRIPT_RE.sub(" ", code)
        title = _extract_styled_title(clean_code[:_STYLED_TITLE_WINDOW])
    if not title:
        title = _extract_preceding_heading(text_before)
    if not title and lang == "svg":
        sm = _SVG_TEXT_RE.search(code)
        if sm:
            cand = _strip_html_text(sm.group(1), drop_code_blocks=False)
            if len(cand) >= 3:
                title = cand
    if not title:
        title = "SVG Visual" if lang == "svg" else "HTML Report Card"
    title = _truncate_text(title, MAX_TITLE_LEN)
    summary = _truncate_text(_strip_html_text(code, drop_code_blocks=True), MAX_SUMMARY_LEN)
    return title, summary


def _read_bounded_markdown(real_target: str) -> tuple[str, str, str] | None:
    """Return ``(content, title, summary)`` for a markdown file, or ``None`` if unreadable/binary."""
    try:
        with open(real_target, "rb") as fh:
            raw = fh.read(MAX_MD_CONTENT_BYTES + 1)
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    truncated = len(raw) > MAX_MD_CONTENT_BYTES
    if truncated:
        raw = raw[:MAX_MD_CONTENT_BYTES]
    content = raw.decode("utf-8", errors="replace")

    title = ""
    h1m = _MD_H1_RE.search(content)
    if h1m:
        title = _truncate_text(h1m.group(1), MAX_TITLE_LEN)

    summary = ""
    in_fence = False
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not stripped:
            continue
        if _MD_HEADING_LINE_RE.match(stripped):
            continue
        if set(stripped) <= {"-", "=", "*", "_", "|", " ", ":"}:
            continue
        plain = _MD_DECORATION_RE.sub("", stripped)
        plain = re.sub(r"[`*_~]+", "", plain)
        plain = _WS_RE.sub(" ", plain).strip()
        if plain:
            summary = _truncate_text(plain, MAX_SUMMARY_LEN)
            break
    return content, title, summary


def _display_rel_or_name(real_target: str, session_cwd: str) -> str:
    file_name = os.path.basename(real_target)
    cwd_str = str(session_cwd or "").strip()
    if cwd_str:
        try:
            cwd_real = os.path.realpath(cwd_str)
            if os.path.commonpath([os.path.normcase(real_target), os.path.normcase(cwd_real)]) == os.path.normcase(cwd_real):
                rel = os.path.relpath(real_target, cwd_real).replace("\\", "/")
                if rel and not rel.startswith(".."):
                    return rel
        except ValueError:
            pass
    return file_name


def _make_output_id(thread_id: str, kind: str, dedup_key: str) -> str:
    raw = f"{thread_id}|{kind}|{dedup_key}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _explicit_inbox_marker(info: str, body: str) -> bool | None:
    """Return True (include), False (exclude), or None when no explicit marker is present.

    Opt-out signals win over opt-in signals. Bare fence info tokens (ignoring
    quoted key=value attributes) and body markers outside ``<script>``/``<style>``
    blocks (HTML comments, ``data-inbox`` attributes) are both inspected.
    """
    cleaned_info = _FENCE_QUOTED_ATTR_RE.sub(" ", (info or "").lower())
    tokens = {tok for tok in _FENCE_TOKEN_SPLIT_RE.split(cleaned_info) if tok}
    body_clean = _STYLE_SCRIPT_RE.sub("", body or "")
    if tokens & _INBOX_EXCLUDE_INFO_TOKENS:
        return False
    if _INBOX_EXCLUDE_COMMENT_RE.search(body_clean) or _INBOX_EXCLUDE_ATTR_RE.search(body_clean):
        return False
    if tokens & _INBOX_INCLUDE_INFO_TOKENS:
        return True
    if _INBOX_INCLUDE_COMMENT_RE.search(body_clean) or _INBOX_INCLUDE_ATTR_RE.search(body_clean):
        return True
    return None


def _trigger_kind(prev_user: dict[str, Any] | None) -> str:
    """Classify the transcript turn that triggered an assistant message."""
    if prev_user is None:
        return "unknown"
    if prev_user.get("explicit_human") is False:
        return "automated"
    sender = str(prev_user.get("sender_type") or "").strip().lower()
    if sender in _NON_HUMAN_SENDER_TYPES:
        return "automated"
    if _AUTOMATED_PROMPT_RE.search(str(prev_user.get("text") or "")):
        return "automated"
    if prev_user.get("explicit_human") is True or sender in ("", "user"):
        return "human"
    return "automated"


def _is_bead_status_card(title: str, plain_text: str) -> bool:
    """Bead filing/ledger/rollup cards are routine; design/explainer cards are not."""
    if _BEAD_STATUS_TITLE_RE.search(title or ""):
        return True
    if _DESIGN_EXEMPT_TITLE_RE.search(title or ""):
        return False
    body = plain_text or ""
    return len(_BEAD_ID_RE.findall(body)) >= 3 and bool(_BEAD_STATUS_WORD_RE.search(body))


_FALLBACK_TITLES = frozenset({"HTML Report Card", "SVG Visual"})


def _is_routine_status_card(title: str, plain_text: str, code: str, action_cue: bool) -> bool:
    """Pulse/beta/bridge/scale-up status cards, completion titles, and short acks are routine."""
    t = "" if (title or "") in _FALLBACK_TITLES else (title or "")
    if (
        _PULSE_STATUS_TITLE_RE.search(t)
        or _BETA_PUP_STATUS_RE.search(t)
        or _BRIDGE_STATUS_RE.search(t)
        or _SCALE_STATUS_RE.search(t)
    ):
        return True
    if action_cue or _DELIVERABLE_TITLE_RE.search(t):
        return False
    code_l = (code or "").lower()
    if "<svg" in code_l or "<table" in code_l:
        return False
    if t and _COMPLETION_STATUS_TITLE_RE.search(t):
        return True
    pt = plain_text or ""
    return len(pt) < 220 and bool(_ROUTINE_ACK_RE.search(pt))


def _prompt_requests_deliverable(prompt_text: str) -> bool:
    return bool(_DELIVERABLE_REQUEST_RE.search(prompt_text or ""))


def _is_deliverable_card(code: str, lang: str, title: str, summary: str) -> bool:
    if lang == "svg" or _STRUCTURAL_CARD_RE.search(code or ""):
        return True
    t = "" if (title or "") in _FALLBACK_TITLES else (title or "")
    return bool(_DELIVERABLE_TITLE_RE.search(t))


def _has_action_required_cue(has_action_card: bool, title: str, text: str) -> bool:
    if has_action_card:
        return True
    haystack = f"{title or ''}\n{text or ''}"
    for m in _ACTION_REQUIRED_RE.finditer(haystack):
        prefix_raw = haystack[max(0, m.start() - 40):m.start()]
        prefix_clause = _ACTION_CLAUSE_BREAK_RE.split(prefix_raw)[-1]
        if _ACTION_NEG_PREFIX_RE.search(prefix_clause):
            continue
        suffix_raw = haystack[m.end():m.end() + 36]
        suffix_clause = _ACTION_CLAUSE_BREAK_RE.split(suffix_raw)[0]
        if _ACTION_NEG_SUFFIX_RE.search(suffix_clause):
            continue
        return True
    return False


def _classify_untagged_html_card(
    code: str,
    lang: str,
    title: str,
    summary: str,
    prev_user: dict[str, Any] | None,
    has_action_card: bool,
) -> tuple[bool, str]:
    """Curated-default decision for an untagged HTML/SVG card.

    Decision order: bead-status and routine-status exclusions first, then the
    action-required cue, then the triggering turn (human request / deliverable
    shape / automated turn) decides the rest.
    """
    full_plain_text = _strip_html_text(code)[:_ACTION_TEXT_WINDOW]
    plain_text = full_plain_text[:_PLAIN_TEXT_WINDOW]
    action_cue = _has_action_required_cue(has_action_card, title, full_plain_text)

    if _is_bead_status_card(title, plain_text):
        return False, "bead_status"
    if _is_routine_status_card(title, plain_text, code, action_cue):
        return False, "routine_status"

    if action_cue:
        return True, "action_required"
    trigger = _trigger_kind(prev_user)
    if trigger == "automated":
        return False, "automated_turn"
    if trigger == "human" and prev_user is not None and _prompt_requests_deliverable(str(prev_user.get("text") or "")):
        return True, "human_requested"
    if _is_deliverable_card(code, lang, title, summary):
        return True, "deliverable_card"
    return False, "unrequested_status"


def _extract_deliverables_from_items(
    items: list[dict[str, Any]],
    thread_id: str,
    session_cwd: str,
    fallback_ts: str,
    srv: Any,
) -> list[dict[str, Any]]:
    """Extract deduplicated raw deliverable records from normalized transcript items."""
    by_id: dict[str, dict[str, Any]] = {}

    def _record(entry: dict[str, Any]) -> None:
        oid = entry["id"]
        prev = by_id.get(oid)
        if prev is None or entry["created_at"] > prev["created_at"]:
            by_id[oid] = entry

    prev_user: dict[str, Any] | None = None
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("kind") == "user":
            prev_user = item
            continue
        if item.get("kind") != "assistant":
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text:
            continue
        ts = _iso_utc(item.get("timestamp") or fallback_ts)

        # 1. Extract inline HTML / SVG report cards and collect non-fence ranges.
        fence_matches = list(_FENCE_BLOCK_RE.finditer(text))
        fence_langs = [(m.group("lang") or "").strip().lower() for m in fence_matches]
        outside_chunks: list[str] = []
        cursor = 0
        for idx, match in enumerate(fence_matches):
            before = text[cursor:match.start()]
            outside_chunks.append(before)
            cursor = match.end()

            fence_lang = fence_langs[idx]
            if fence_lang not in ("html", "htm", "svg"):
                continue
            body = match.group("body") or ""
            stripped_body = body.strip()
            if len(stripped_body) < 24 or not _HTML_TAG_CHECK_RE.search(stripped_body):
                continue
            lang = "svg" if fence_lang == "svg" else "html"
            html_content = _truncate_utf8_bytes(stripped_body, MAX_HTML_CONTENT_BYTES)
            title, summary = _extract_html_title_and_summary(html_content, lang, text[:match.start()])
            marker = _explicit_inbox_marker(match.group("info") or "", stripped_body)
            fence_has_action_card = (
                (idx > 0 and fence_langs[idx - 1] in _ACTION_CARD_LANGS)
                or (idx + 1 < len(fence_langs) and fence_langs[idx + 1] in _ACTION_CARD_LANGS)
            )
            if marker is False:
                curated, filter_reason = False, "explicit_exclude"
            elif marker is True:
                curated, filter_reason = True, "explicit_include"
            else:
                curated, filter_reason = _classify_untagged_html_card(
                    html_content, lang, title, summary, prev_user, fence_has_action_card
                )
            dedup_key = hashlib.sha256(stripped_body.encode("utf-8")).hexdigest()[:24]
            oid = _make_output_id(thread_id, "html", dedup_key)
            _record({
                "id": oid,
                "kind": "html",
                "lang": lang,
                "title": title,
                "summary": summary,
                "curated": curated,
                "filter_reason": filter_reason,
                "created_at": ts,
                "preview_url": "",
                "html_content": html_content,
                "markdown_content": "",
                "file_path": "",
                "file_name": "",
            })
        outside_chunks.append(text[cursor:])
        outside_text = "\n".join(outside_chunks)

        # 2. Extract file references outside fenced code blocks.
        candidates: list[tuple[str, str, str]] = []  # (hint_kind, label, raw_target)
        for m in _MD_IMAGE_RE.finditer(outside_text):
            raw_t = _clean_md_link_target(m.group("target"))
            candidates.append(("image", (m.group("alt") or "").strip(), raw_t))
        for m in _MD_LINK_RE.finditer(outside_text):
            raw_t = _clean_md_link_target(m.group("target"))
            candidates.append(("link", (m.group("label") or "").strip(), raw_t))
        for m in _BARE_FILE_URL_RE.finditer(outside_text):
            raw_t = m.group(0).rstrip(".,;:!?")
            candidates.append(("bare", "", raw_t))

        for hint_kind, label, raw_target in candidates:
            if not raw_target:
                continue
            unwrapped = _unwrap_local_api_path(raw_target)
            if not unwrapped:
                continue
            probe = _LINE_ANCHOR_RE.sub("", unwrapped) if not unwrapped.lower().startswith("file://") else unwrapped
            ext_probe = pathlib.Path(urllib.parse.urlparse(probe).path if probe.lower().startswith("file://") else probe).suffix.lower()

            if ext_probe in IMAGE_EXTS or (hint_kind == "image" and not ext_probe):
                real_target = validate_workspace_file_path(raw_target, srv, IMAGE_EXTS, session_cwd=session_cwd)
                if not real_target:
                    continue
                file_name = os.path.basename(real_target)
                display_loc = _display_rel_or_name(real_target, session_cwd)
                dedup_key = os.path.normcase(real_target)
                oid = _make_output_id(thread_id, "image", dedup_key)
                _record({
                    "id": oid,
                    "kind": "image",
                    "lang": pathlib.Path(real_target).suffix.lower().lstrip("."),
                    "title": _truncate_text(label or file_name, MAX_TITLE_LEN),
                    "summary": _truncate_text(f"{display_loc} \u00b7 Image deliverable", MAX_SUMMARY_LEN),
                    "curated": True,
                    "filter_reason": "deliverable_file",
                    "created_at": ts,
                    "preview_url": "/api/local-image?path=" + urllib.parse.quote(real_target, safe=""),
                    "html_content": "",
                    "markdown_content": "",
                    "file_path": real_target,
                    "file_name": file_name,
                })
            elif ext_probe in PDF_EXTS:
                real_target = validate_workspace_file_path(raw_target, srv, PDF_EXTS, session_cwd=session_cwd)
                if not real_target:
                    continue
                file_name = os.path.basename(real_target)
                display_loc = _display_rel_or_name(real_target, session_cwd)
                dedup_key = os.path.normcase(real_target)
                oid = _make_output_id(thread_id, "pdf", dedup_key)
                _record({
                    "id": oid,
                    "kind": "pdf",
                    "lang": "pdf",
                    "title": _truncate_text(label or file_name, MAX_TITLE_LEN),
                    "summary": _truncate_text(f"{display_loc} \u00b7 PDF document", MAX_SUMMARY_LEN),
                    "curated": True,
                    "filter_reason": "deliverable_file",
                    "created_at": ts,
                    "preview_url": "/api/local-pdf?path=" + urllib.parse.quote(real_target, safe=""),
                    "html_content": "",
                    "markdown_content": "",
                    "file_path": real_target,
                    "file_name": file_name,
                })
            elif ext_probe in MARKDOWN_EXTS:
                real_target = validate_workspace_file_path(raw_target, srv, MARKDOWN_EXTS, session_cwd=session_cwd)
                if not real_target:
                    continue
                md_info = _read_bounded_markdown(real_target)
                if md_info is None:
                    continue
                md_content, md_title, md_summary = md_info
                file_name = os.path.basename(real_target)
                display_loc = _display_rel_or_name(real_target, session_cwd)
                dedup_key = os.path.normcase(real_target)
                oid = _make_output_id(thread_id, "markdown", dedup_key)
                _record({
                    "id": oid,
                    "kind": "markdown",
                    "lang": "markdown",
                    "title": _truncate_text(md_title or label or file_name, MAX_TITLE_LEN),
                    "summary": md_summary or _truncate_text(f"{display_loc} \u00b7 Markdown preview", MAX_SUMMARY_LEN),
                    "curated": True,
                    "filter_reason": "deliverable_file",
                    "created_at": ts,
                    "preview_url": "/api/local-file?path=" + urllib.parse.quote(real_target, safe=""),
                    "html_content": "",
                    "markdown_content": md_content,
                    "file_path": real_target,
                    "file_name": file_name,
                })

    return list(by_id.values())


def _load_harness_items_bounded(events_path: pathlib.Path, file_size: int, srv: Any) -> list[dict[str, Any]]:
    if file_size <= MAX_HARNESS_READ_BYTES:
        return srv._load_harness_items_cached(events_path)
    try:
        with open(events_path, "rb") as fh:
            fh.seek(max(0, file_size - MAX_HARNESS_READ_BYTES))
            raw = fh.read(MAX_HARNESS_READ_BYTES)
    except OSError:
        return []
    if b"\n" in raw:
        raw = raw.split(b"\n", 1)[1]
    items: list[dict[str, Any]] = []
    for obj in srv._iter_json_lines(raw):
        items.extend(srv._normalize_harness_event(obj))
    return items


def _extract_session_deliverables(sess: dict[str, Any], srv: Any) -> list[dict[str, Any]]:
    thread_id = str(sess.get("id") or "").strip()
    if not thread_id or ":" not in thread_id:
        return []
    source, key = thread_id.split(":", 1)
    if not key:
        return []
    session_cwd = str(sess.get("cwd") or "")
    fallback_ts = _iso_utc(sess.get("updated_at") or sess.get("started_at"))

    try:
        if source == "harness":
            _meta_path, events_path = srv._find_harness_files(key)
            if not events_path or not events_path.is_file():
                return []
            st = events_path.stat()
            cache_key = (source, thread_id, (str(events_path), st.st_mtime_ns, st.st_size))
            cached = _cache_get(cache_key)
            if cached is not None:
                return cached
            items = _load_harness_items_bounded(events_path, st.st_size, srv)
            extracted = _extract_deliverables_from_items(items, thread_id, session_cwd, fallback_ts, srv)
            _cache_put(cache_key, extracted)
            return extracted

        if source == "claude":
            path = srv._resolve_claude_path(key)
            st = path.stat()
            cache_key = (source, thread_id, (str(path), st.st_mtime_ns, st.st_size))
            cached = _cache_get(cache_key)
            if cached is not None:
                return cached
            items, _skipped = srv._load_claude_items(path)
            extracted = _extract_deliverables_from_items(items, thread_id, session_cwd, fallback_ts, srv)
            _cache_put(cache_key, extracted)
            return extracted

        if source == "antigravity":
            updated_sig = str(sess.get("updated_at") or "")
            cache_key = (source, thread_id, (key, updated_sig))
            cached = _cache_get(cache_key)
            if cached is not None:
                return cached
            _meta, items, _total = srv._agy_store.read_antigravity_items(
                key,
                after=0,
                include_desktop=srv._mirror_antigravity_desktop_enabled(),
            )
            extracted = _extract_deliverables_from_items(items, thread_id, session_cwd, fallback_ts, srv)
            _cache_put(cache_key, extracted)
            return extracted
    except Exception:
        return []
    return []


def _build_project_lookup(srv: Any) -> tuple[dict[str, dict[str, str]], dict[str, str], list[tuple[str, dict[str, str]]]]:
    by_id: dict[str, dict[str, str]] = {}
    thread_projects: dict[str, str] = {}
    cwd_roots: list[tuple[str, dict[str, str]]] = []
    try:
        state = srv._projects.load_projects_state() or {}
    except Exception:
        return by_id, thread_projects, cwd_roots

    raw_tp = state.get("thread_projects")
    if isinstance(raw_tp, dict):
        for k, v in raw_tp.items():
            if k and v:
                thread_projects[str(k)] = str(v)

    for proj in state.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        pid = str(proj.get("id") or "").strip()
        if not pid:
            continue
        slug = str(proj.get("slug") or "").strip()
        name = str(proj.get("name") or slug or pid).strip()
        info = {"id": pid, "name": name, "slug": slug}
        by_id[pid] = info
        for cwd_key in ("root_cwd", "cwd"):
            raw_cwd = proj.get(cwd_key)
            if isinstance(raw_cwd, str) and raw_cwd.strip():
                try:
                    real = os.path.normcase(os.path.realpath(os.path.expanduser(raw_cwd.strip())))
                except OSError:
                    continue
                if real:
                    cwd_roots.append((real, info))

    cwd_roots.sort(key=lambda pair: len(pair[0]), reverse=True)
    return by_id, thread_projects, cwd_roots


def _resolve_project_info(
    sess: dict[str, Any],
    by_id: dict[str, dict[str, str]],
    thread_projects: dict[str, str],
    cwd_roots: list[tuple[str, dict[str, str]]],
) -> dict[str, str]:
    tid = str(sess.get("id") or "").strip()
    pid = str(sess.get("project_id") or "").strip()
    if not pid and tid:
        pid = thread_projects.get(tid, "")
    if not pid:
        for aid in sess.get("alias_ids") or ():
            mapped = thread_projects.get(str(aid), "")
            if mapped:
                pid = mapped
                break
    if pid and pid in by_id:
        return by_id[pid]
    if pid:
        return {"id": pid, "name": pid, "slug": pid}

    raw_cwd = str(sess.get("cwd") or "").strip()
    if raw_cwd and cwd_roots:
        try:
            sess_real = os.path.normcase(os.path.realpath(raw_cwd))
        except OSError:
            sess_real = ""
        if sess_real:
            for root_norm, info in cwd_roots:
                try:
                    if os.path.commonpath([sess_real, root_norm]) == root_norm:
                        return info
                except ValueError:
                    continue
    return {"id": "", "name": "", "slug": ""}


def _matches_project_filter(item: dict[str, Any], project_filter: str) -> bool:
    if not project_filter:
        return True
    target = project_filter.strip().lower()
    if not target:
        return True
    return (
        str(item.get("project_id") or "").lower() == target
        or str(item.get("project_slug") or "").lower() == target
    )


def _matches_search(item: dict[str, Any], needle: str) -> bool:
    if not needle:
        return True
    haystack = " ".join(
        str(item.get(field) or "")
        for field in ("title", "summary", "thread_title", "agent_name", "project_name", "file_name", "kind")
    ).lower()
    return needle in haystack


def _latest_unread_summary(item: dict[str, Any] | None) -> dict[str, Any] | None:
    if item is None:
        return None
    return {
        "id": item["id"],
        "kind": item["kind"],
        "title": item["title"],
        "summary": item["summary"],
        "project_id": item["project_id"],
        "project_name": item["project_name"],
        "thread_id": item["thread_id"],
        "thread_title": item["thread_title"],
        "agent_name": item["agent_name"],
        "created_at": item["created_at"],
    }


def _collect_all_items(srv: Any) -> list[dict[str, Any]]:
    if getattr(srv, "DEMO_MODE", False):
        with _STATE_LOCK:
            demo_reviewed = set(_DEMO_REVIEWED)
            demo_saved = set(_DEMO_SAVED.keys())
        items = []
        for demo in _DEMO_ITEMS:
            is_rev = demo["id"] in demo_reviewed
            rec = dict(demo)
            rec["artifact_key"] = demo["id"]
            rec["saved"] = demo["id"] in demo_saved
            rec["reviewed"] = is_rev
            rec["read"] = is_rev
            items.append(rec)
        items.sort(key=lambda r: (r["thread_id"], r["id"]))
        items.sort(key=lambda r: r["created_at"], reverse=True)
        return items

    reviewed_map = _load_reviewed_map()
    saved_map = load_saved_artifacts_map()

    try:
        sessions = list(srv._list_sessions(use_cache=True) or [])
    except Exception:
        sessions = []

    sessions.sort(key=lambda s: _iso_utc(s.get("updated_at") or s.get("started_at")), reverse=True)
    by_id, thread_projects, cwd_roots = _build_project_lookup(srv)

    collected: list[dict[str, Any]] = []
    scanned = 0
    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        if sess.get("is_subagent"):
            continue
        if scanned >= MAX_SESSIONS_TO_SCAN:
            break
        scanned += 1
        extracted = _extract_session_deliverables(sess, srv)
        if not extracted:
            continue
        thread_id = str(sess.get("id") or "")
        thread_title = str(sess.get("display_title") or sess.get("title") or sess.get("label") or thread_id)
        agent_name = str(sess.get("agent_name") or sess.get("display_name") or sess.get("alpha_name") or sess.get("label") or "")
        role = str(sess.get("role") or sess.get("tier") or "")
        proj = _resolve_project_info(sess, by_id, thread_projects, cwd_roots)

        for raw in extracted:
            oid = raw["id"]
            is_rev = oid in reviewed_map
            item = dict(raw)
            item["artifact_key"] = oid
            item["saved"] = oid in saved_map
            item["project_id"] = proj["id"]
            item["project_name"] = proj["name"]
            item["project_slug"] = proj["slug"]
            item["thread_id"] = thread_id
            item["thread_title"] = thread_title
            item["agent_name"] = agent_name
            item["role"] = role
            item["reviewed"] = is_rev
            item["read"] = is_rev
            collected.append(item)

    collected.sort(key=lambda r: (r["thread_id"], r["id"]))
    collected.sort(key=lambda r: r["created_at"], reverse=True)
    return collected


def _filter_items_for_list(
    all_items: list[dict[str, Any]],
    project_id: str = "",
    kind: str = "all",
    status: str = "all",
    search: str = "",
    limit: int = DEFAULT_LIST_LIMIT,
    include_all: bool = False,
) -> dict[str, Any]:
    project_scoped_all = [item for item in all_items if _matches_project_filter(item, project_id)]
    project_scoped_curated = [item for item in project_scoped_all if item.get("curated", True)]
    counts_by_type = {"html": 0, "image": 0, "pdf": 0, "markdown": 0}
    unread_count = 0
    latest_unread: dict[str, Any] | None = None
    # Sidebar badges and the peek strip stay high-signal: counts, unread, and
    # latest_unread come strictly from the curated pool even when include_all=1.
    for item in project_scoped_curated:
        k = item.get("kind")
        if k in counts_by_type:
            counts_by_type[k] += 1
        if not item.get("reviewed"):
            unread_count += 1
            if latest_unread is None:
                latest_unread = _latest_unread_summary(item)

    kind_norm = (kind or "all").strip().lower()
    status_norm = (status or "all").strip().lower()
    search_norm = (search or "").strip().lower()
    try:
        eff_limit = int(limit)
    except (TypeError, ValueError):
        eff_limit = DEFAULT_LIST_LIMIT
    eff_limit = max(1, min(eff_limit, MAX_LIST_LIMIT))

    source_pool = project_scoped_all if include_all else project_scoped_curated
    filtered: list[dict[str, Any]] = []
    for item in source_pool:
        if kind_norm and kind_norm != "all" and item.get("kind") != kind_norm:
            continue
        if status_norm == "unread" and item.get("reviewed"):
            continue
        if search_norm and not _matches_search(item, search_norm):
            continue
        filtered.append(item)

    total_count = len(filtered)
    return {
        "ok": True,
        "items": filtered[:eff_limit],
        "unread_count": unread_count,
        "total_count": total_count,
        "counts_by_type": counts_by_type,
        "counts_by_kind": dict(counts_by_type),
        "latest_unread": latest_unread,
        "include_all": bool(include_all),
        "curated_count": len(project_scoped_curated),
        "filtered_out_count": len(project_scoped_all) - len(project_scoped_curated),
        "all_total_count": len(project_scoped_all),
    }


def list_inbox_outputs(
    srv: Any,
    project_id: str = "",
    kind: str = "all",
    status: str = "all",
    search: str = "",
    limit: int = DEFAULT_LIST_LIMIT,
    summary_only: bool = False,
    include_all: bool = False,
) -> dict[str, Any]:
    """List extracted Visual Output Inbox items with counts and filters."""
    all_items = _collect_all_items(srv)
    result = _filter_items_for_list(
        all_items,
        project_id=project_id,
        kind=kind,
        status=status,
        search=search,
        limit=limit,
        include_all=include_all,
    )
    if summary_only:
        result["items"] = []
    return result


def set_output_reviewed(
    srv: Any,
    output_id: str,
    reviewed: bool | None = None,
    project_id: str = "",
) -> dict[str, Any]:
    """Set or toggle the reviewed state of a single deliverable ID."""
    oid = str(output_id or "").strip()
    if not _OUTPUT_ID_RE.fullmatch(oid):
        raise ValueError("invalid output id")

    if getattr(srv, "DEMO_MODE", False):
        with _STATE_LOCK:
            if reviewed is None:
                next_val = oid not in _DEMO_REVIEWED
            else:
                next_val = bool(reviewed)
            if next_val:
                _DEMO_REVIEWED.add(oid)
            else:
                _DEMO_REVIEWED.discard(oid)
    else:
        with _STATE_LOCK:
            state_path = _resolve_state_path()
            state = _load_state_unlocked(state_path)
            rev_map = state["reviewed"]
            if reviewed is None:
                next_val = oid not in rev_map
            else:
                next_val = bool(reviewed)
            if next_val:
                rev_map[oid] = _now_iso_utc()
            else:
                rev_map.pop(oid, None)
            _save_state_unlocked(state_path, state)

    summary = list_inbox_outputs(srv, project_id=project_id, limit=1)
    return {
        "ok": True,
        "id": oid,
        "reviewed": bool(next_val),
        "read": bool(next_val),
        "unread_count": summary["unread_count"],
        "latest_unread": summary["latest_unread"],
    }


def mark_all_reviewed(srv: Any, project_id: str = "", kind: str = "all", include_all: bool = False) -> dict[str, Any]:
    """Mark all matching curated unread deliverables as reviewed atomically.

    Unread badges and the mark-all-read action are scoped strictly to the
    curated pool (``include_all`` is accepted for caller compatibility and
    ignored) so routine status cards are never silently consumed and the
    returned ``marked_count`` / ``unread_count`` stay consistent.
    """
    _ = include_all
    snapshot = list_inbox_outputs(
        srv,
        project_id=project_id,
        kind=kind,
        status="unread",
        limit=MAX_LIST_LIMIT,
        include_all=False,
    )
    target_ids = [item["id"] for item in snapshot["items"] if item.get("id")]

    marked_count = 0
    if target_ids:
        if getattr(srv, "DEMO_MODE", False):
            with _STATE_LOCK:
                for oid in target_ids:
                    if _OUTPUT_ID_RE.fullmatch(oid) and oid not in _DEMO_REVIEWED:
                        _DEMO_REVIEWED.add(oid)
                        marked_count += 1
        else:
            now_ts = _now_iso_utc()
            with _STATE_LOCK:
                state_path = _resolve_state_path()
                state = _load_state_unlocked(state_path)
                rev_map = state["reviewed"]
                for oid in target_ids:
                    if _OUTPUT_ID_RE.fullmatch(oid) and oid not in rev_map:
                        rev_map[oid] = now_ts
                        marked_count += 1
                _save_state_unlocked(state_path, state)

    summary = list_inbox_outputs(srv, project_id=project_id, limit=1)
    return {
        "ok": True,
        "marked_count": marked_count,
        "unread_count": summary["unread_count"],
        "latest_unread": summary["latest_unread"],
    }


def serve_local_pdf(handler: Any, query: dict[str, list[str]], srv: Any) -> None:
    """Serve a workspace-fenced local PDF inline with defense-in-depth checks."""
    if getattr(srv, "DEMO_MODE", False):
        handler._json(403, {"error": "local PDF preview is disabled in demo mode"})
        return
    raw_path = (query.get("path") or [""])[0]
    try:
        parsed_path = srv._parse_local_file_path(raw_path)
    except ValueError as exc:
        handler._json(400, {"error": str(exc)})
        return
    except PermissionError as exc:
        handler._json(403, {"error": str(exc)})
        return
    if srv._is_sensitive_local_file(parsed_path):
        handler._json(403, {"error": "access to sensitive or secret files is forbidden"})
        return
    if pathlib.Path(parsed_path).suffix.lower() not in PDF_EXTS:
        handler._json(403, {"error": "file type is not an allowed PDF"})
        return
    try:
        real_target = os.path.realpath(parsed_path)
    except OSError:
        handler._json(403, {"error": "invalid PDF path"})
        return
    if not srv._is_path_within_roots(real_target, srv._local_file_allowed_roots()):
        handler._json(403, {"error": "path is outside allowed roots"})
        return
    if srv._is_sensitive_local_file(real_target):
        handler._json(403, {"error": "access to sensitive or secret files is forbidden"})
        return
    if pathlib.Path(real_target).suffix.lower() not in PDF_EXTS:
        handler._json(403, {"error": "file type is not an allowed PDF"})
        return
    if not os.path.exists(real_target):
        handler._json(404, {"error": "PDF not found"})
        return
    if not os.path.isfile(real_target):
        handler._json(403, {"error": "path is not a regular file"})
        return
    try:
        size = os.path.getsize(real_target)
    except OSError:
        handler._json(404, {"error": "PDF not found"})
        return
    if size > MAX_LOCAL_PDF_BYTES:
        handler._json(413, {"error": "PDF exceeds 25 MB limit"})
        return
    try:
        with open(real_target, "rb") as fh:
            body = fh.read()
    except FileNotFoundError:
        handler._json(404, {"error": "PDF not found"})
        return
    except OSError:
        handler._json(403, {"error": "PDF could not be read"})
        return

    raw_name = pathlib.Path(real_target).name
    safe_name = _SAFE_FILENAME_RE.sub("_", raw_name).strip("._") or "document.pdf"
    if not safe_name.lower().endswith(".pdf"):
        safe_name += ".pdf"
    handler._send(
        200,
        body,
        "application/pdf",
        cache_control="private, max-age=60",
        extra_headers={"Content-Disposition": f'inline; filename="{safe_name}"'},
    )


def _read_optional_json_body(handler: Any) -> dict[str, Any]:
    raw_len = handler.headers.get("Content-Length") if getattr(handler, "headers", None) else None
    try:
        content_len = int(raw_len or 0)
    except ValueError:
        content_len = 0
    if content_len <= 0:
        return {}
    return handler._read_json_body(max_bytes=16_384)


def handle_get_inbox(handler: Any, path: str, parts: list[str], query: dict[str, list[str]], srv: Any) -> bool:
    """Handle GET routes for the Visual Output Inbox and local PDF streaming."""
    if path == "/api/local-pdf" and len(parts) == 2:
        serve_local_pdf(handler, query, srv)
        return True
    if path in ("/api/inbox/outputs", "/api/inbox/artifacts") and len(parts) == 3:
        kind = (query.get("kind") or query.get("type") or ["all"])[0]
        status = (query.get("status") or ["all"])[0]
        unread_only = (query.get("unread_only") or [""])[0].strip().lower()
        if unread_only in ("1", "true", "yes"):
            status = "unread"
        project_id = (query.get("project_id") or [""])[0]
        search = (query.get("search") or query.get("q") or [""])[0]
        raw_limit = (query.get("limit") or [str(DEFAULT_LIST_LIMIT)])[0]
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            limit = DEFAULT_LIST_LIMIT
        summary_only = (query.get("summary_only") or [""])[0].strip().lower() in ("1", "true", "yes")
        include_all = (query.get("include_all") or [""])[0].strip().lower() in ("1", "true", "yes")
        payload = list_inbox_outputs(
            srv,
            project_id=project_id,
            kind=kind,
            status=status,
            search=search,
            limit=limit,
            summary_only=summary_only,
            include_all=include_all,
        )
        handler._json(200, payload)
        return True
    return False


def handle_post_inbox(handler: Any, path: str, parts: list[str], query: dict[str, list[str]], srv: Any) -> bool:
    """Handle POST routes for marking Visual Output Inbox items reviewed."""
    if path in ("/api/inbox/outputs/mark-all-read", "/api/inbox/artifacts/read-all") and len(parts) == 4:
        try:
            body = _read_optional_json_body(handler)
        except (ValueError, UnicodeDecodeError):
            handler._json(400, {"ok": False, "error": "invalid JSON body"})
            return True
        project_id = str(body.get("project_id") or (query.get("project_id") or [""])[0] or "")
        kind = str(body.get("kind") or body.get("type") or (query.get("kind") or query.get("type") or ["all"])[0] or "all")
        raw_include_all = body.get("include_all")
        if raw_include_all is None:
            raw_include_all = (query.get("include_all") or [""])[0]
        include_all = str(raw_include_all or "").strip().lower() in ("1", "true", "yes")
        try:
            res = mark_all_reviewed(srv, project_id=project_id, kind=kind, include_all=include_all)
        except Exception as exc:
            handler._json(500, {"ok": False, "error": str(exc)})
            return True
        handler._json(200, res)
        return True

    is_output_review = len(parts) == 5 and parts[:3] == ["api", "inbox", "outputs"] and parts[4] == "review"
    is_artifact_read = len(parts) == 5 and parts[:3] == ["api", "inbox", "artifacts"] and parts[4] == "read"
    if is_output_review or is_artifact_read:
        output_id = urllib.parse.unquote(parts[3])
        try:
            body = _read_optional_json_body(handler)
        except (ValueError, UnicodeDecodeError):
            handler._json(400, {"ok": False, "error": "invalid JSON body"})
            return True
        reviewed: bool | None = None
        if "reviewed" in body and body["reviewed"] is not None:
            reviewed = bool(body["reviewed"])
        elif "read" in body and body["read"] is not None:
            reviewed = bool(body["read"])
        project_id = str(body.get("project_id") or (query.get("project_id") or [""])[0] or "")
        try:
            res = set_output_reviewed(srv, output_id=output_id, reviewed=reviewed, project_id=project_id)
        except ValueError as exc:
            handler._json(400, {"ok": False, "error": str(exc)})
            return True
        except Exception as exc:
            handler._json(500, {"ok": False, "error": str(exc)})
            return True
        handler._json(200, res)
        return True

    return False
