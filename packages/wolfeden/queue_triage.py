"""Server-backed Smart Queue Triage for WolfeDen (wp-06a.6 Phase 1).

Gives the browser composer queue and the server-side ``_PARENT_WAKE_QUEUES``
callback deques a peek / batch-claim / defer-undefer surface plus a zero-token
queue-context preamble, replacing the old strictly-FIFO 1-by-1 pop.

Design rules (CLAUDE.md §22 Monolith Freeze applies to the wiring in
``server.py``, not to this module):

* **stdlib only, never ``import server``.** ``server.py`` imports this module and
  passes itself in as ``srv`` so the callback deques can be read/mutated.
* Composer items are persisted **atomically** (temp file + ``os.fsync`` +
  ``os.replace``) at ``WOLFEPACK_THREAD_QUEUES_PATH`` (default
  ``~/.wolfepack/thread-queues.json``). The path is resolved at *call* time so
  the test sandbox can redirect it.
* Callback items live in ``srv._PARENT_WAKE_QUEUES`` (deques of raw dicts). This
  module mutates those dicts in place (assigning a stable ``queue_id``) and never
  persists them -- the wake queue is ephemeral server state.
* **Lock order:** ``_QUEUE_LOCK`` then ``srv._PARENT_WAKE_LOCK``, never the
  reverse. ``select_next_ready_callback`` is lock-free so the drain path (which
  already holds the reentrant wake lock) can call it without deadlock.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import pathlib
import re
import secrets
import tempfile
import threading
from typing import Any

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

#: Default on-disk location of the persisted composer queue store. Redirected by
#: the test sandbox (``tests/_isolation.py``) and by ``WOLFEPACK_THREAD_QUEUES_PATH``.
DEFAULT_QUEUE_PATH = pathlib.Path.home() / ".wolfepack" / "thread-queues.json"
QUEUE_PATH_ENV = "WOLFEPACK_THREAD_QUEUES_PATH"
BOOT_ID_ENV = "WOLFEPACK_SERVER_BOOT_ID"
CLAIM_GRACE_SEC_ENV = "WOLFEPACK_CLAIM_GRACE_SEC"
DEFAULT_CLAIM_GRACE_SEC = 120.0
_PROCESS_BOOT_ID = f"{os.getpid()}:{secrets.token_hex(4)}"

SCHEMA_VERSION = 1

#: Hard cap on stored items per thread (composer). Enqueue prunes delivered /
#: claimed items first, then refuses with ``ValueError`` when still full.
MAX_THREAD_QUEUE_ITEMS = 100
#: ``batch_claim`` window: clamp ``max_items`` into ``[1, MAX_BATCH_CLAIM]``.
MAX_BATCH_CLAIM = 20
DEFAULT_BATCH_CLAIM = 5

MAX_TEXT_LEN = 32_000
MAX_SENDER_LEN = 128
MAX_REASON_LEN = 500
MAX_LAST_ERROR_LEN = 300
MAX_METADATA_BYTES = 8_192
MAX_THREAD_ID_LEN = 512

#: Default number of items previewed in the zero-token context preamble.
MAX_PREVIEW_ITEMS = 5
PREVIEW_TEXT_LEN = 80

VALID_PRIORITIES = frozenset({"high", "normal", "low"})
#: Lower rank == claimed first.
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}
VALID_STATUSES = frozenset({"queued", "deferred", "claimed", "delivered", "cancelled"})
VALID_DELIVERY_MODES = frozenset({"send_now", "send_later"})
DEFAULT_DELIVERY_MODE = "send_now"
DELIVERY_STATE_LABELS = {
    "queued_next_turn": "Sending on next turn",
    "held_send_later": "Held (Send Later)",
    "delivering": "Sending now...",
    "delivered": "Delivered",
    "cancelled": "Cancelled",
}


class QueueConflictError(RuntimeError):
    """Raised when editing a queue item that is already claimed, delivered, or cancelled."""

_ITEM_ID_RE = re.compile(r"^q_[0-9a-f]{12}$")
_CALLBACK_ID_RE = re.compile(r"^cb_[0-9a-f]{12}$")
#: wp-d62: durable outbox triage records are addressed as ``ob_<12 hex>``.
_OUTBOX_ID_RE = re.compile(r"^ob_[0-9a-f]{12}$")

#: wp-d62: unified triage ordering. Lower rank sorts first within each key.
#: ``status_rank`` -- actionable work precedes parked work; deferred last.
STATUS_RANK = {
    "queued": 0,
    "pending": 0,
    "delivering": 0,
    "claimed": 0,
    "held": 1,
    "blocked": 1,
    "deferred": 2,
}
#: ``record_class_rank`` bands (see docs/specs/queue-triage-outbox-ordering.md §2.1).
_RECORD_CLASS_ATTENTION = 0   # held outbox needing a decision / high composer
_RECORD_CLASS_ROUTINE = 1     # normal composer / active callback / deliverable outbox
_RECORD_CLASS_AUDIT = 2       # skip / acked audit-only outbox

#: wp-d62: outbox decisions that map onto triage status / priority / class band.
_OUTBOX_DELIVER_DECISIONS = frozenset(
    {"deliver_original", "deliver_verified_leaf", "deliver_successor"}
)
_OUTBOX_HOLD_DECISION = "hold"
_OUTBOX_DEFER_DECISION = "defer"
_OUTBOX_SKIP_DECISION = "skip"
#: wp-4y0.80: held outbox records older than this are flagged stale and hidden
#: from the default Up Next view (still visible via ``include_stale=1`` or
#: ``callback_wiring.audit_view``; never mutates ``callback-outbox.json``).
DEFAULT_OUTBOX_HOLD_STALE_SEC = 48 * 3600.0

# --------------------------------------------------------------------------
# In-memory state (guarded by _QUEUE_LOCK)
# --------------------------------------------------------------------------

MAX_REORDER_IDS = 500
_SOURCE_ORDER_RANK = {
    "composer": 0,
    "callback": 1,
    "outbox": 2,
}
_GENERIC_BETA_NAMES = frozenset({"beta", "beta callback", "beta_callback", "agent", "child", "callback"})

_QUEUE_LOCK = threading.RLock()
#: thread_id -> list[composer item dict]
_thread_queues: dict[str, list[dict]] = {}
#: wp-ef7.1: thread_id -> persisted user drag order of queue item IDs (q_*, cb_*, ob_*).
_custom_orders: dict[str, list[str]] = {}
#: wp-d62: user overlay for durable outbox (``ob_*``) triage records --
#: ``ob_id -> {deferred, dismissed, defer_until, defer_reason, updated_at}``.
#: Persisted alongside composer items in ``thread-queues.json`` under the
#: ``outbox_overlay`` key; NEVER written back to ``callback-outbox.json``.
_outbox_overlay: dict[str, dict] = {}
#: Once True the in-memory store is authoritative; False forces a disk reload.
_loaded = False


# --------------------------------------------------------------------------
# Time helpers (mirror beads_initiatives.py / task_ledger.py)
# --------------------------------------------------------------------------


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _iso_utc(dt: datetime.datetime) -> str:
    """Format an aware datetime as ``YYYY-MM-DDTHH:MM:SSZ`` (UTC)."""
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: Any) -> datetime.datetime | None:
    """Parse an ISO-8601 timestamp (``Z``/``z``/offset tolerant) to aware UTC.

    Returns ``None`` when the value is empty or unparseable.
    """
    text = str(raw or "").strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.datetime.fromisoformat(candidate)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _coerce_now(now: Any = None) -> datetime.datetime:
    """Normalise a ``now`` argument (None / datetime / ISO string) to aware UTC."""
    if now is None:
        return _utc_now()
    if isinstance(now, datetime.datetime):
        dt = now
    elif isinstance(now, str):
        dt = _parse_iso_utc(now)
        if dt is None:
            raise ValueError(f"invalid now timestamp: {now!r}")
    else:
        raise ValueError("now must be None, a datetime, or an ISO-8601 string")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


# --------------------------------------------------------------------------
# Path resolution (explicit arg -> env var -> module default, read at call time)
# --------------------------------------------------------------------------


def resolve_queue_path(path: Any = None) -> pathlib.Path:
    """Resolve the persisted queue-store path: explicit arg, env var, or default."""
    if path is not None and str(path).strip():
        return pathlib.Path(str(path).strip())
    env_val = os.environ.get(QUEUE_PATH_ENV, "").strip()
    if env_val:
        return pathlib.Path(env_val)
    return DEFAULT_QUEUE_PATH


def get_boot_id() -> str:
    """Return the current server boot identifier (env-overridable for tests)."""
    env_val = os.environ.get(BOOT_ID_ENV, "").strip()
    return env_val if env_val else _PROCESS_BOOT_ID


def get_claim_grace_sec(default: float = DEFAULT_CLAIM_GRACE_SEC) -> float:
    """Return the grace window (seconds) before an unconfirmed idle claim re-queues."""
    raw = os.environ.get(CLAIM_GRACE_SEC_ENV, "").strip()
    if raw:
        try:
            val = float(raw)
            if val >= 0:
                return val
        except ValueError:
            pass
    return max(0.0, float(default))


# --------------------------------------------------------------------------
# id + field normalisation helpers
# --------------------------------------------------------------------------


def _new_item_id() -> str:
    return "q_" + secrets.token_hex(6)


def callback_item_id(item: dict) -> str:
    """Return the stable queue id of a callback dict, assigning one if needed.

    Preserves an existing valid ``item["queue_id"]``; otherwise assigns a fresh
    ``cb_<12 hex>`` **onto the live dict** so later defer/cancel/claim calls can
    match the same callback. Never raises.
    """
    if not isinstance(item, dict):
        return ""
    qid = str(item.get("queue_id") or "").strip()
    if not _CALLBACK_ID_RE.match(qid):
        qid = "cb_" + secrets.token_hex(6)
        item["queue_id"] = qid
    return qid


def _normalize_thread_id(raw: Any) -> str:
    tid = str(raw or "").strip()
    if not tid:
        raise ValueError("thread_id is required")
    if len(tid) > MAX_THREAD_ID_LEN:
        raise ValueError(f"thread_id exceeds {MAX_THREAD_ID_LEN} characters")
    return tid


def _normalize_priority(raw: Any) -> str:
    p = str(raw or "").strip().lower()
    return p if p in VALID_PRIORITIES else "normal"


def _normalize_delivery_mode(raw: Any, *, strict: bool = False) -> str:
    if raw is None:
        return DEFAULT_DELIVERY_MODE
    if not isinstance(raw, str):
        if strict:
            raise ValueError("delivery_mode must be 'send_now' or 'send_later'")
        return DEFAULT_DELIVERY_MODE
    mode = raw.strip().lower()
    if mode in VALID_DELIVERY_MODES:
        return mode
    if strict:
        raise ValueError("delivery_mode must be 'send_now' or 'send_later'")
    return DEFAULT_DELIVERY_MODE


def _compute_delivery_state(item: dict) -> tuple[str, str]:
    """Return ``(delivery_state, delivery_label)`` for a composer queue item."""
    status = str(item.get("status") or "queued").strip().lower()
    mode = _normalize_delivery_mode(item.get("delivery_mode"), strict=False)
    if status == "cancelled":
        state = "cancelled"
    elif status == "delivered":
        state = "delivered"
    elif status == "claimed":
        state = "delivering"
    elif status == "deferred" or mode == "send_later":
        state = "held_send_later"
    else:
        state = "queued_next_turn"
    return state, DELIVERY_STATE_LABELS[state]


def _normalize_text(raw: Any) -> str:
    text = str(raw or "")
    if not text.strip():
        raise ValueError("text is required")
    if len(text) > MAX_TEXT_LEN:
        text = text[:MAX_TEXT_LEN]
    return text


def _normalize_sender(raw: Any) -> str:
    sender = str(raw or "").strip()
    return sender[:MAX_SENDER_LEN] if sender else "human"


def _normalize_reason(raw: Any) -> str:
    return str(raw or "").strip()[:MAX_REASON_LEN]


def _normalize_metadata(raw: Any) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("metadata must be a JSON object")
    try:
        blob = json.dumps(raw, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        raise ValueError("metadata must be JSON-serializable")
    if len(blob.encode("utf-8")) > MAX_METADATA_BYTES:
        raise ValueError(f"metadata exceeds {MAX_METADATA_BYTES} bytes")
    return dict(raw)


def _normalize_limit(raw: Any) -> int:
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        limit = DEFAULT_BATCH_CLAIM
    return max(1, min(limit, MAX_BATCH_CLAIM))


# --------------------------------------------------------------------------
# Composer item construction / display / sanitisation
# --------------------------------------------------------------------------


def _make_item(
    thread_id: str,
    text: str,
    *,
    source: str,
    sender: str,
    priority: str,
    metadata: dict,
    now_dt: datetime.datetime,
    delivery_mode: str = DEFAULT_DELIVERY_MODE,
) -> dict:
    stamp = _iso_utc(now_dt)
    mode = _normalize_delivery_mode(delivery_mode, strict=False)
    status = "deferred" if mode == "send_later" else "queued"
    return {
        "id": _new_item_id(),
        "thread_id": thread_id,
        "source": source,
        "sender": sender,
        "text": text,
        "priority": priority,
        "status": status,
        "delivery_mode": mode,
        "defer_reason": "",
        "defer_until": None,
        "metadata": metadata,
        "created_at": stamp,
        "updated_at": stamp,
        "claimed_at": None,
        "claimed_boot_id": None,
        "claimed_pid": None,
        "delivered_at": None,
        "dispatched_turn_seq": None,
        "requeue_count": 0,
        "last_requeue_reason": "",
    }


def _order_index_map_locked(thread_id: str) -> dict[str, int]:
    """Return ``{item_id: 0-based index}`` for ``thread_id``'s custom drag order."""
    order = _custom_orders.get(str(thread_id or ""))
    if not order:
        return {}
    return {item_id: idx for idx, item_id in enumerate(order)}


def _remove_from_custom_order_locked(thread_id: str, item_ids: set[str]) -> bool:
    """Remove delivered/cancelled/transferred IDs from ``thread_id``'s custom order."""
    tid = str(thread_id or "")
    order = _custom_orders.get(tid)
    if not order or not item_ids:
        return False
    filtered = [iid for iid in order if iid not in item_ids]
    if len(filtered) == len(order):
        return False
    if filtered:
        _custom_orders[tid] = filtered
    else:
        _custom_orders.pop(tid, None)
    return True


def _validate_id_list(raw: Any, field_name: str) -> list[str]:
    """Validate a reorder/resume/hold ID list (must be list[str], <= MAX_REORDER_IDS)."""
    if not isinstance(raw, list):
        raise ValueError(f"{field_name} must be a list of strings")
    if len(raw) > MAX_REORDER_IDS:
        raise ValueError(f"{field_name} exceeds maximum of {MAX_REORDER_IDS} items")
    out: list[str] = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str):
            raise ValueError(f"{field_name} entries must be strings")
        clean = entry.strip()
        if not clean:
            raise ValueError(f"{field_name} entries must be non-empty strings")
        if clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _classify_callback_source(item: dict) -> tuple[str, str]:
    """Return ``(source_kind, source_label)`` for a callback wake item."""
    sender = str(item.get("sender") or "beta_callback").strip().lower()
    meta = item.get("sender_meta") if isinstance(item.get("sender_meta"), dict) else {}
    meta_kind = str(meta.get("kind") or "").strip().lower()
    is_bridge = (
        sender in ("bridge", "bridge_reply", "bridge_dispatch", "alpha_bridge")
        or sender.startswith("bridge")
        or meta_kind.startswith("bridge")
        or bool(meta.get("bridge_id") or meta.get("from_handle") or meta.get("from_project_slug"))
    )
    if is_bridge:
        handle = str(meta.get("from_handle") or meta.get("handle") or "").strip().lstrip("@")
        proj = str(meta.get("from_project_slug") or meta.get("project") or "").strip().lstrip("#")
        if handle:
            return "bridge", f"Bridge · @{handle}"
        if proj:
            return "bridge", f"Bridge · #{proj}"
        return "bridge", "Bridge"
    raw_name = str(
        meta.get("beta_label")
        or meta.get("name")
        or item.get("agent")
        or item.get("label")
        or ""
    ).strip()
    if raw_name and raw_name.lower() not in _GENERIC_BETA_NAMES:
        if raw_name.lower().startswith(("beta ", "beta·", "beta ·")):
            return "beta_callback", raw_name
        return "beta_callback", f"Beta · {raw_name}"
    return "beta_callback", "Beta"


def _composer_display(item: dict, *, order_index: int | None = None) -> dict:
    """Shallow copy of a composer item for API responses (no store aliasing)."""
    out = dict(item)
    out.setdefault("record_class", "composer")
    mode = _normalize_delivery_mode(out.get("delivery_mode"), strict=False)
    if str(out.get("status") or "") == "deferred" and "delivery_mode" not in item:
        mode = "send_later"
    out["delivery_mode"] = mode
    delivery_state, delivery_label = _compute_delivery_state(out)
    out["delivery_state"] = delivery_state
    out["delivery_label"] = delivery_label
    out["source_kind"] = "human"
    out["source_label"] = "You"
    out["can_edit"] = True
    out["can_interrupt_send"] = True
    out["can_defer"] = True
    out["can_dismiss"] = True
    out["order_index"] = order_index
    return out


def _sanitize_item(raw: Any, thread_id: str) -> dict | None:
    """Rebuild a persisted item with valid schema keys, or ``None`` if unusable."""
    if not isinstance(raw, dict):
        return None
    item_id = str(raw.get("id") or "").strip()
    if not item_id:
        return None
    text = raw.get("text")
    text = str(text) if isinstance(text, str) else ""
    if not text.strip():
        return None
    status = str(raw.get("status") or "queued")
    if status not in VALID_STATUSES:
        status = "queued"
    raw_mode = raw.get("delivery_mode")
    if raw_mode is not None:
        delivery_mode = _normalize_delivery_mode(raw_mode, strict=False)
    else:
        delivery_mode = "send_later" if status == "deferred" else DEFAULT_DELIVERY_MODE
    if delivery_mode == "send_later" and status == "queued":
        status = "deferred"
    metadata = raw.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    defer_until = raw.get("defer_until")
    defer_until = str(defer_until) if defer_until else None
    claimed_at = str(raw.get("claimed_at") or "").strip() or None
    claimed_boot_id = str(raw.get("claimed_boot_id") or "").strip() or None
    raw_cpid = raw.get("claimed_pid")
    claimed_pid = raw_cpid if isinstance(raw_cpid, int) and not isinstance(raw_cpid, bool) else None
    delivered_at = str(raw.get("delivered_at") or "").strip() or None
    raw_tseq = raw.get("dispatched_turn_seq")
    dispatched_turn_seq = raw_tseq if isinstance(raw_tseq, int) and not isinstance(raw_tseq, bool) else None
    try:
        requeue_count = max(0, int(raw.get("requeue_count") or 0))
    except (TypeError, ValueError):
        requeue_count = 0
    last_error = str(raw.get("last_error") or "").strip()[:MAX_LAST_ERROR_LEN]
    out = {
        "id": item_id,
        "thread_id": thread_id,
        "source": "composer" if str(raw.get("source")) != "callback" else "callback",
        "sender": str(raw.get("sender") or "human")[:MAX_SENDER_LEN] or "human",
        "text": text,
        "priority": _normalize_priority(raw.get("priority")),
        "status": status,
        "delivery_mode": delivery_mode,
        "defer_reason": str(raw.get("defer_reason") or "")[:MAX_REASON_LEN],
        "defer_until": defer_until,
        "metadata": metadata,
        "created_at": str(raw.get("created_at") or "") or _iso_utc(_utc_now()),
        "updated_at": str(raw.get("updated_at") or "") or _iso_utc(_utc_now()),
        "claimed_at": claimed_at,
        "claimed_boot_id": claimed_boot_id,
        "claimed_pid": claimed_pid,
        "delivered_at": delivered_at,
        "dispatched_turn_seq": dispatched_turn_seq,
        "requeue_count": requeue_count,
        "last_requeue_reason": str(raw.get("last_requeue_reason") or "")[:MAX_REASON_LEN],
    }
    if last_error:
        out["last_error"] = last_error
    return out


# --------------------------------------------------------------------------
# Deferral expiry helpers
# --------------------------------------------------------------------------


def _composer_expired(item: dict, now_dt: datetime.datetime) -> bool:
    """True when a deferred composer item's ``defer_until`` has passed."""
    if item.get("status") != "deferred":
        return False
    du_dt = _parse_iso_utc(item.get("defer_until"))
    if du_dt is None:
        return False  # indefinite (None) or unparseable -> still deferred
    return du_dt <= now_dt


def _revive_composer_item(item: dict, now_dt: datetime.datetime) -> bool:
    """Auto-revive an expired deferred composer item. True when mutated."""
    if not _composer_expired(item, now_dt):
        return False
    item["status"] = "queued"
    item["delivery_mode"] = "send_now"
    item["defer_until"] = None
    item["defer_reason"] = ""
    item["updated_at"] = _iso_utc(now_dt)
    return True


def _callback_is_deferred(item: dict, now_dt: datetime.datetime) -> bool:
    """True when a callback dict is currently deferred (expiry-aware)."""
    du = item.get("defer_until")
    if du:
        du_dt = _parse_iso_utc(du)
        if du_dt is None:
            return True  # unparseable -> treat as still deferred (safe)
        return du_dt > now_dt
    return bool(item.get("deferred"))


def _revive_callback_item(item: dict, now_dt: datetime.datetime) -> bool:
    """Auto-clear an expired callback deferral on the live dict. True if mutated."""
    du = item.get("defer_until")
    if not du:
        return False
    du_dt = _parse_iso_utc(du)
    if du_dt is None or du_dt > now_dt:
        return False
    item["defer_until"] = None
    item["deferred"] = False
    item["defer_reason"] = ""
    return True


def _callback_display(item: dict, thread_id: str, *, order_index: int | None = None) -> dict:
    """Normalise a raw callback dict into the shared queue-item shape."""
    qid = callback_item_id(item)
    deferred = bool(item.get("deferred")) or bool(item.get("defer_until"))
    source_kind, source_label = _classify_callback_source(item)
    meta = dict(item["sender_meta"]) if isinstance(item.get("sender_meta"), dict) else {}
    return {
        "id": qid,
        "thread_id": thread_id,
        "source": "callback",
        "record_class": "callback",
        "source_kind": source_kind,
        "source_label": source_label,
        "sender": str(item.get("sender") or "beta_callback")[:MAX_SENDER_LEN],
        "sender_meta": meta,
        "text": str(item.get("message") or ""),
        "priority": _normalize_priority(item.get("priority")),
        "status": "deferred" if deferred else "queued",
        "defer_reason": str(item.get("defer_reason") or "")[:MAX_REASON_LEN],
        "defer_until": item.get("defer_until"),
        "child_id": str(item.get("child_id") or ""),
        "turn_seq": item.get("turn_seq"),
        "created_at": str(item.get("finished_at") or ""),
        "metadata": {},
        "can_edit": False,
        "can_interrupt_send": True,
        "can_defer": True,
        "can_dismiss": True,
        "order_index": order_index,
    }


# --------------------------------------------------------------------------
# wp-d62: durable outbox (ob_*) projection + unified triage ordering
# --------------------------------------------------------------------------


def _outbox_item_id(dedup_id: Any) -> str:
    """Deterministic ``ob_<12 hex>`` triage id derived from an outbox dedup id.

    A pure function of the record's stable ``dedup_id``: the same dedup id always
    maps to the same ``ob_`` id, so the user overlay stays addressable across
    restarts and parent reroutes. Empty dedup id -> empty string.
    """
    did = str(dedup_id or "").strip()
    if not did:
        return ""
    return "ob_" + hashlib.sha256(did.encode("utf-8")).hexdigest()[:12]


def _record_class_of(item: Any) -> str:
    """Derive the record class (``outbox`` / ``callback`` / ``composer``)."""
    if not isinstance(item, dict):
        return "composer"
    cls = str(item.get("record_class") or "").strip().lower()
    if cls in ("composer", "callback", "outbox"):
        return cls
    item_id = str(item.get("id") or "")
    if item_id.startswith("ob_"):
        return "outbox"
    if item_id.startswith("cb_"):
        return "callback"
    return "composer"


def _triage_status(item: dict) -> str:
    return str(item.get("status") or "queued").strip().lower()


def _status_rank(item: dict) -> int:
    return STATUS_RANK.get(_triage_status(item), 0)


def _priority_rank(item: dict) -> int:
    return PRIORITY_RANK.get(_normalize_priority(item.get("priority")), 1)


def _record_class_rank(item: dict) -> int:
    """Class/actionability band used as the third ordering key (spec §2.1)."""
    cls = _record_class_of(item)
    if cls == "outbox":
        decision = str(item.get("decision") or "").strip()
        state = str(item.get("state") or "").strip()
        if decision == _OUTBOX_HOLD_DECISION:
            return _RECORD_CLASS_ATTENTION
        if decision == _OUTBOX_SKIP_DECISION or state == "acked":
            return _RECORD_CLASS_AUDIT
        return _RECORD_CLASS_ROUTINE
    if cls == "composer":
        if _normalize_priority(item.get("priority")) == "high":
            return _RECORD_CLASS_ATTENTION
        return _RECORD_CLASS_ROUTINE
    return _RECORD_CLASS_ROUTINE  # callback


def _manual_order_rank(item: dict) -> tuple[int, int]:
    """``(0, order_index)`` when user dragged an explicit order, else ``(1, 0)``."""
    raw = item.get("order_index")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return (0, raw)
    return (1, 0)


def _source_rank(item: dict) -> int:
    """Human-first default tie-break: composer(0) < callback(1) < outbox(2)."""
    return _SOURCE_ORDER_RANK.get(_record_class_of(item), 1)


def _triage_sort_key(item: dict):
    """Full deterministic sort key: status, manual_order, priority, source, class, created_at, id."""
    created = str(item.get("created_at") or "")
    # An empty/missing stamp sorts last within its band.
    created_key = created if created else "￿"
    return (
        _status_rank(item),
        _manual_order_rank(item),
        _priority_rank(item),
        _source_rank(item),
        _record_class_rank(item),
        created_key,
        str(item.get("id") or ""),
    )


def order_triage_items(items: Any, *, now: Any = None) -> list[dict]:
    """Return a NEW deterministically ordered list of triage items (pure).

    Never mutates ``items``. Ordering (wp-ef7.1 human-first unified queue):
    ``status_rank`` (active 0 < held/blocked 1 < deferred 2), then
    ``manual_order_rank`` (persisted drag ``order_index`` if set), then
    ``priority_rank`` (high/normal/low), then ``source_rank`` (composer 0 <
    callback 1 < outbox 2), then ``record_class_rank``, then ``created_at``
    ascending, then ``id``. ``now`` is accepted for symmetry with the other
    helpers; ordering itself is time-free.
    """
    if not isinstance(items, (list, tuple)):
        return []
    return sorted((it for it in items if isinstance(it, dict)), key=_triage_sort_key)


def _outbox_base_priority(decision: str, state: str) -> str:
    if decision == _OUTBOX_HOLD_DECISION:
        return "high"
    if decision == _OUTBOX_SKIP_DECISION or state == "acked":
        return "low"
    return "normal"


def _overlay_defer_active(entry: Any, now_dt: datetime.datetime) -> bool:
    """True when an overlay entry is deferred and its ``defer_until`` has not passed."""
    if not isinstance(entry, dict) or not entry.get("deferred"):
        return False
    du = entry.get("defer_until")
    if du is None:
        return True  # indefinite
    du_dt = _parse_iso_utc(du)
    if du_dt is None:
        return True  # unparseable -> stay deferred (safe)
    return du_dt > now_dt


def _outbox_display_state(rec: dict, overlay_entry: Any, now_dt: datetime.datetime):
    """Return ``(status, priority, dismissed)`` for an outbox record + overlay."""
    dismissed = bool(isinstance(overlay_entry, dict) and overlay_entry.get("dismissed"))
    decision = str(rec.get("decision") or "").strip()
    state = str(rec.get("state") or "").strip()
    base_priority = _outbox_base_priority(decision, state)
    if _overlay_defer_active(overlay_entry, now_dt):
        return "deferred", base_priority, dismissed
    if decision == _OUTBOX_HOLD_DECISION:
        return "held", base_priority, dismissed
    return "queued", base_priority, dismissed


def _outbox_summary_text(rec: dict) -> str:
    message = str(rec.get("message") or "").strip()
    if message:
        return message
    decision = str(rec.get("decision") or "").strip()
    reason = str(rec.get("reason") or "").strip()
    child = str(rec.get("child_id") or "").strip()
    label = " / ".join(p for p in (decision, reason) if p) or "outbox record"
    if child:
        label = f"{label} ({child})"
    return label


def _resolve_thread_lineage_ids(
    thread_id: Any,
    *,
    srv: Any = None,
    lineage_ids: Any = None,
) -> set[str]:
    """Return ``thread_id`` plus its verified alias and rotation-ancestor IDs.

    wp-4y0.80: used to scope durable outbox projections strictly to the owning
    thread (including pre-rotation shifts whose callbacks still cite an older
    ``original_parent_id``). Ambiguous alias keys matching multiple distinct
    sessions fail closed (never expanded).
    """
    tid = str(thread_id or "").strip()
    allowed: set[str] = set()
    if tid:
        allowed.add(tid)
    if lineage_ids:
        for raw in lineage_ids:
            val = str(raw or "").strip()
            if val:
                allowed.add(val)
    if not tid or srv is None:
        return allowed

    sessions, by_id = _safe_list_sessions(srv)
    if not isinstance(sessions, list):
        return allowed

    by_alias: dict[str, list[str]] = {}
    rotated_to_sources: dict[str, list[str]] = {}
    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        sid = str(sess.get("id") or "").strip()
        if not sid:
            continue
        for aid in (sess.get("alias_ids") or ()):
            alias = str(aid or "").strip()
            if alias and alias != sid:
                by_alias.setdefault(alias, []).append(sid)
        rot_to = str(sess.get("rotated_to") or "").strip()
        if rot_to and rot_to != sid:
            rotated_to_sources.setdefault(rot_to, []).append(sid)

    frontier = list(allowed)
    visited: set[str] = set()
    while frontier:
        cur = frontier.pop()
        if not cur or cur in visited:
            continue
        visited.add(cur)
        meta = by_id.get(cur)
        if isinstance(meta, dict):
            for aid in (meta.get("alias_ids") or ()):
                alias = str(aid or "").strip()
                if alias and alias not in allowed:
                    allowed.add(alias)
                    frontier.append(alias)
            rot_from = str(meta.get("rotated_from") or "").strip()
            if rot_from and rot_from not in allowed:
                allowed.add(rot_from)
                frontier.append(rot_from)
        # Only follow an alias back to its owning session when unambiguous.
        alias_owners = by_alias.get(cur) or []
        if len(alias_owners) == 1:
            owner_id = alias_owners[0]
            if owner_id not in allowed:
                allowed.add(owner_id)
                frontier.append(owner_id)
        for old_sid in rotated_to_sources.get(cur) or ():
            if old_sid not in allowed:
                allowed.add(old_sid)
                frontier.append(old_sid)
    return allowed


def _outbox_record_age_sec(rec: dict, now_dt: datetime.datetime) -> float | None:
    """Age in seconds of an outbox record from ``created_at`` or ``finished_at``.

    Uses creation/completion stamps rather than ``updated_at`` because periodic
    watcher sweeps refresh ``updated_at`` on held records.
    """
    for field in ("created_at", "finished_at"):
        dt = _parse_iso_utc(rec.get(field))
        if dt is not None:
            return max(0.0, (now_dt - dt).total_seconds())
    return None


def _outbox_record_is_stale_hold(
    rec: dict,
    now_dt: datetime.datetime,
    *,
    stale_hold_sec: float | None = DEFAULT_OUTBOX_HOLD_STALE_SEC,
) -> tuple[bool, float | None]:
    """Return ``(is_stale, age_seconds)`` for an outbox record."""
    age_sec = _outbox_record_age_sec(rec, now_dt)
    decision = str(rec.get("decision") or "").strip()
    if (
        decision != _OUTBOX_HOLD_DECISION
        or stale_hold_sec is None
        or stale_hold_sec <= 0
        or age_sec is None
    ):
        return False, age_sec
    return age_sec >= float(stale_hold_sec), age_sec


def project_outbox_records(
    audit_records: Any,
    *,
    thread_id: Any = "",
    now: Any = None,
    overlay: Any = None,
    lineage_ids: Any = None,
    stale_hold_sec: float | None = DEFAULT_OUTBOX_HOLD_STALE_SEC,
    include_stale: bool = True,
) -> list[dict]:
    """Pure projection of durable outbox records into ``ob_*`` triage items.

    READ-ONLY: never writes ``callback-outbox.json`` and never mutates the
    immutable dedup record. Accepts ``callback_wiring.audit_view`` ``undelivered``
    entries or full ``CallbackOutbox.pending()``/``snapshot()`` records; missing
    fields fall back to safe defaults. Dismissed records (overlay) are filtered
    out. ``overlay`` defaults to the module store (caller should hold
    ``_QUEUE_LOCK``); pass an explicit dict for a side-effect-free projection.

    wp-4y0.80: when ``thread_id`` is non-empty, strictly filters to records whose
    ``target_id`` or ``original_parent_id`` matches ``thread_id`` or one of its
    verified ``lineage_ids`` (rotation ancestors / aliases). Records belonging
    to other threads (or lacking any matching owner) are never returned.
    Held records aged ``>= stale_hold_sec`` are flagged ``is_stale=True`` and
    excluded when ``include_stale=False``.
    """
    now_dt = _coerce_now(now)
    tid = str(thread_id or "").strip()
    allowed_ids = (
        _resolve_thread_lineage_ids(tid, lineage_ids=lineage_ids) if tid else set()
    )
    src = overlay if isinstance(overlay, dict) else _outbox_overlay
    out: list[dict] = []
    for rec in audit_records or []:
        if not isinstance(rec, dict):
            continue
        if tid:
            rec_target = str(rec.get("target_id") or "").strip()
            rec_orig = str(rec.get("original_parent_id") or "").strip()
            if rec_target not in allowed_ids and rec_orig not in allowed_ids:
                continue
        dedup_id = str(rec.get("dedup_id") or "").strip()
        ob_id = _outbox_item_id(dedup_id)
        if not ob_id:
            continue
        is_stale, age_sec = _outbox_record_is_stale_hold(
            rec, now_dt, stale_hold_sec=stale_hold_sec
        )
        if is_stale and not include_stale:
            continue
        entry = src.get(ob_id)
        status, priority, dismissed = _outbox_display_state(rec, entry, now_dt)
        if dismissed:
            continue
        out.append({
            "id": ob_id,
            "thread_id": tid,
            "source": "outbox",
            "record_class": "outbox",
            "source_kind": "outbox",
            "source_label": "Child update",
            "sender": str(rec.get("sender") or "callback_outbox")[:MAX_SENDER_LEN],
            "text": _outbox_summary_text(rec),
            "priority": priority,
            "status": status,
            "defer_reason": str((entry or {}).get("defer_reason") or "")[:MAX_REASON_LEN]
            if isinstance(entry, dict) else "",
            "defer_until": entry.get("defer_until") if isinstance(entry, dict) else None,
            "dedup_id": dedup_id,
            "decision": str(rec.get("decision") or ""),
            "reason": str(rec.get("reason") or ""),
            "original_parent_id": str(rec.get("original_parent_id") or ""),
            "state": str(rec.get("state") or ""),
            "delivery_audit": rec.get("delivery_audit") if isinstance(rec.get("delivery_audit"), list) else [],
            "child_id": str(rec.get("child_id") or ""),
            "turn_seq": rec.get("turn_seq"),
            "target_id": str(rec.get("target_id") or ""),
            "attempts": rec.get("attempts") or 0,
            "finished_at": str(rec.get("finished_at") or ""),
            "created_at": str(rec.get("created_at") or ""),
            "is_stale": is_stale,
            "age_seconds": int(age_sec) if age_sec is not None else None,
            "metadata": {},
            "can_edit": False,
            "can_interrupt_send": False,
            "can_defer": True,
            "can_dismiss": True,
            "order_index": None,
        })
    return out


def dismiss_stale_outbox_holds(
    audit_records: Any,
    *,
    now: Any = None,
    stale_hold_sec: float = DEFAULT_OUTBOX_HOLD_STALE_SEC,
    dry_run: bool = False,
) -> dict:
    """Mark stale held outbox records dismissed in the overlay (never mutates outbox).

    wp-4y0.80: clean operator/janitor path so ancient orphan holds stop
    cluttering Up Next views while ``callback-outbox.json`` remains immutable.
    """
    now_dt = _coerce_now(now)
    stale_ids: list[str] = []
    dismissed_ids: list[str] = []
    for rec in audit_records or []:
        if not isinstance(rec, dict):
            continue
        is_stale, _age = _outbox_record_is_stale_hold(
            rec, now_dt, stale_hold_sec=stale_hold_sec
        )
        if not is_stale:
            continue
        ob_id = _outbox_item_id(rec.get("dedup_id"))
        if not ob_id:
            continue
        stale_ids.append(ob_id)
    if stale_ids and not dry_run:
        with _QUEUE_LOCK:
            _ensure_loaded_locked()
            for ob_id in stale_ids:
                existing = _outbox_overlay.get(ob_id)
                if isinstance(existing, dict) and existing.get("dismissed"):
                    continue
                _overlay_set(
                    ob_id,
                    now_dt,
                    dismissed=True,
                    dismissed_reason="stale_hold_expired",
                )
                dismissed_ids.append(ob_id)
            if dismissed_ids:
                _persist_locked()
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "stale_count": len(stale_ids),
        "stale_ids": stale_ids,
        "dismissed_count": len(dismissed_ids),
        "dismissed_ids": dismissed_ids,
    }


def _revive_outbox_overlays(now_dt: datetime.datetime) -> bool:
    """Clear expired overlay deferrals so the record returns to its derived status.

    Callers hold ``_QUEUE_LOCK``. Returns True when the overlay was mutated.
    """
    revived = False
    for ob_id, entry in list(_outbox_overlay.items()):
        if not isinstance(entry, dict) or not entry.get("deferred"):
            continue
        du = entry.get("defer_until")
        if du is None:
            continue  # indefinite deferral stays
        du_dt = _parse_iso_utc(du)
        if du_dt is not None and du_dt <= now_dt:
            entry["deferred"] = False
            entry["defer_until"] = None
            entry["defer_reason"] = ""
            entry["updated_at"] = _iso_utc(now_dt)
            revived = True
    return revived


def _overlay_set(ob_id: str, now_dt: datetime.datetime, **fields) -> dict:
    """Merge ``fields`` into the overlay entry for ``ob_id`` (caller holds lock)."""
    entry = dict(_outbox_overlay.get(ob_id) or {})
    entry.update(fields)
    entry["updated_at"] = _iso_utc(now_dt)
    _outbox_overlay[ob_id] = entry
    return entry


def _outbox_display(ob_id: str, thread_id: str, entry: Any, *, rec: Any = None) -> dict:
    """Minimal triage-shaped response for an ``ob_*`` defer/dismiss operation."""
    rec = rec if isinstance(rec, dict) else {}
    dismissed = bool(isinstance(entry, dict) and entry.get("dismissed"))
    deferred = bool(isinstance(entry, dict) and entry.get("deferred"))
    status = "deferred" if deferred else ("dismissed" if dismissed else "queued")
    return {
        "id": ob_id,
        "thread_id": thread_id,
        "source": "outbox",
        "record_class": "outbox",
        "source_kind": "outbox",
        "source_label": "Child update",
        "sender": str(rec.get("sender") or "callback_outbox"),
        "text": _outbox_summary_text(rec),
        "priority": _outbox_base_priority(str(rec.get("decision") or ""), str(rec.get("state") or "")),
        "status": status,
        "defer_reason": str((entry or {}).get("defer_reason") or "") if isinstance(entry, dict) else "",
        "defer_until": entry.get("defer_until") if isinstance(entry, dict) else None,
        "dedup_id": str(rec.get("dedup_id") or ""),
        "dismissed": dismissed,
        "can_edit": False,
        "can_interrupt_send": False,
        "can_defer": True,
        "can_dismiss": True,
        "order_index": None,
    }


# --------------------------------------------------------------------------
# Persistence (atomic, best-effort) -- callers hold _QUEUE_LOCK
# --------------------------------------------------------------------------


def _mark_item_claimed(item: dict, now_dt: datetime.datetime) -> None:
    """Transition an item to ``claimed`` with explicit boot & timestamp metadata."""
    stamp = _iso_utc(now_dt)
    item["status"] = "claimed"
    item["claimed_at"] = stamp
    item["claimed_boot_id"] = get_boot_id()
    item["claimed_pid"] = os.getpid()
    item["updated_at"] = stamp


def _item_match_keys(item: dict) -> set[str]:
    """Return non-empty match keys (id, metadata.local_id, metadata.client_msg_id)."""
    keys: set[str] = set()
    iid = str(item.get("id") or "").strip()
    if iid:
        keys.add(iid)
    meta = item.get("metadata")
    if isinstance(meta, dict):
        for field in ("local_id", "client_msg_id"):
            val = str(meta.get(field) or "").strip()
            if val:
                keys.add(val)
    return keys


def _item_matches_target(item: dict, target: str) -> bool:
    if not target:
        return False
    return target in _item_match_keys(item)


def _metadata_dedup_keys(metadata: dict) -> set[str]:
    keys: set[str] = set()
    for field in ("client_msg_id", "local_id"):
        val = str(metadata.get(field) or "").strip()
        if val:
            keys.add(val)
    return keys


def _item_delivery_confirmed(item: dict) -> bool:
    """True when prompt delivery has been durably confirmed on the item."""
    if str(item.get("status") or "") == "delivered":
        return True
    if str(item.get("delivered_at") or "").strip():
        return True
    tseq = item.get("dispatched_turn_seq")
    return isinstance(tseq, int) and not isinstance(tseq, bool) and tseq > 0


def _requeue_stale_claimed_item_locked(
    item: dict,
    thread_id: str,
    now_dt: datetime.datetime,
    *,
    boot_id: str,
    grace_sec: float,
    is_boot_recovery: bool,
    srv: Any,
) -> str:
    """Re-queue an unconfirmed ``claimed`` item if stranded by restart/idle timeout.

    Returns the non-empty recovery reason string when re-queued, else ``""``.
    Caller holds ``_QUEUE_LOCK``.
    """
    if str(item.get("status") or "") != "claimed":
        return ""
    if _item_delivery_confirmed(item):
        return ""

    reason = ""
    item_boot = str(item.get("claimed_boot_id") or "").strip()
    if item_boot and item_boot != boot_id:
        reason = "server_restart"
    elif is_boot_recovery and not item_boot:
        reason = "legacy_claimed_on_boot"
    else:
        claimed_dt = (
            _parse_iso_utc(item.get("claimed_at"))
            or _parse_iso_utc(item.get("updated_at"))
            or _parse_iso_utc(item.get("created_at"))
        )
        if claimed_dt is not None:
            age_sec = max(0.0, (now_dt - claimed_dt).total_seconds())
            if age_sec >= grace_sec:
                thread_busy = False
                if srv is not None:
                    busy_fn = getattr(srv, "_is_session_busy", None)
                    if callable(busy_fn):
                        try:
                            thread_busy = bool(busy_fn(thread_id))
                        except Exception:
                            thread_busy = False
                if not thread_busy:
                    reason = "stale_claim_unconfirmed"

    if not reason:
        return ""
    item["status"] = "queued"
    item["delivery_mode"] = "send_now"
    item["claimed_at"] = None
    item["claimed_boot_id"] = None
    item["claimed_pid"] = None
    item["requeue_count"] = max(0, int(item.get("requeue_count") or 0)) + 1
    item["last_requeue_reason"] = reason
    item["updated_at"] = _iso_utc(now_dt)
    return reason


def recover_stale_claims(
    thread_id: Any = None,
    *,
    srv: Any = None,
    now: Any = None,
    grace_sec: float | None = None,
    is_boot_recovery: bool = False,
) -> dict:
    """Re-queue unconfirmed ``claimed`` items stranded by restart or preemption.

    Safe to call on server boot, on ``GET /api/sessions/<id>/queue``, and
    before ``batch_claim``. Preserves original ``created_at`` and queue order
    and increments ``requeue_count``. Never drops an item.
    """
    now_dt = _coerce_now(now)
    eff_grace = get_claim_grace_sec() if grace_sec is None else max(0.0, float(grace_sec))
    boot_id = get_boot_id()
    target_tid = _normalize_thread_id(thread_id) if thread_id is not None and str(thread_id).strip() else None
    recovered: list[dict] = []

    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        tids = [target_tid] if target_tid is not None else list(_thread_queues.keys())
        mutated = False
        for tid in tids:
            items = _thread_queues.get(tid) or []
            for item in items:
                reason = _requeue_stale_claimed_item_locked(
                    item,
                    tid,
                    now_dt,
                    boot_id=boot_id,
                    grace_sec=eff_grace,
                    is_boot_recovery=bool(is_boot_recovery),
                    srv=srv,
                )
                if reason:
                    mutated = True
                    recovered.append({
                        "id": str(item.get("id") or ""),
                        "thread_id": tid,
                        "reason": reason,
                        "requeue_count": item["requeue_count"],
                    })
        if mutated:
            _persist_locked()

    return {
        "ok": True,
        "recovered_count": len(recovered),
        "recovered": recovered,
        "boot_id": boot_id,
    }


def confirm_delivered(
    thread_id: Any,
    item_id: Any,
    *,
    turn_seq: int | None = None,
    now: Any = None,
) -> dict:
    """Durably confirm that a claimed/queued composer item was delivered to a turn.

    Only items confirmed via this transition are exempt from restart recovery.
    Matches by server ``id`` or ``metadata.local_id`` / ``metadata.client_msg_id``.
    """
    thread_id = _normalize_thread_id(thread_id)
    target = str(item_id or "").strip()
    if not target:
        raise ValueError("item_id is required")
    now_dt = _coerce_now(now)
    stamp = _iso_utc(now_dt)

    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        items = _thread_queues.get(thread_id, [])
        for item in items:
            meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            if (
                str(item.get("id") or "") == target
                or str(meta.get("local_id") or "") == target
                or str(meta.get("client_msg_id") or "") == target
            ):
                item["status"] = "delivered"
                item["delivered_at"] = stamp
                if isinstance(turn_seq, int) and not isinstance(turn_seq, bool) and turn_seq > 0:
                    item["dispatched_turn_seq"] = turn_seq
                item["updated_at"] = stamp
                _remove_from_custom_order_locked(thread_id, {str(item.get("id") or "")})
                _persist_locked()
                return {"ok": True, "thread_id": thread_id, "item": _composer_display(item)}
    raise LookupError(f"queue item {target!r} not found")


def has_ready_composer_items(thread_id: Any, *, now: Any = None) -> bool:
    """Cheap check: True when ``thread_id`` has a ready non-deferred composer item."""
    tid = str(thread_id or "").strip()
    if not tid:
        return False
    now_dt = _coerce_now(now)
    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        items = _thread_queues.get(tid) or []
        for item in items:
            if str(item.get("source") or "composer") != "composer":
                continue
            status = str(item.get("status") or "queued")
            mode = _normalize_delivery_mode(item.get("delivery_mode"), strict=False)
            if status == "queued" and mode != "send_later":
                return True
            if status == "deferred" and _composer_expired(item, now_dt):
                return True
    return False


def claim_next_for_drain(
    thread_id: Any,
    *,
    srv: Any = None,
    now: Any = None,
) -> dict | None:
    """Atomically claim the next ready composer item under strict FIFO protection.

    Returns ``None`` if ANY unconfirmed composer item on ``thread_id`` is
    currently ``claimed`` (in-flight), preventing newer items from leapfrogging.
    """
    thread_id = _normalize_thread_id(thread_id)
    now_dt = _coerce_now(now)
    boot_id = get_boot_id()
    grace_sec = get_claim_grace_sec()
    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        items = _thread_queues.get(thread_id)
        if not items:
            return None
        mutated = False
        for item in items:
            if _revive_composer_item(item, now_dt):
                mutated = True
            if _requeue_stale_claimed_item_locked(
                item,
                thread_id,
                now_dt,
                boot_id=boot_id,
                grace_sec=grace_sec,
                is_boot_recovery=False,
                srv=srv,
            ):
                mutated = True
        for item in items:
            if str(item.get("source") or "composer") != "composer":
                continue
            if str(item.get("status") or "") == "claimed" and not _item_delivery_confirmed(item):
                if mutated:
                    _persist_locked()
                return None
        order_map = _order_index_map_locked(thread_id)
        candidates: list[tuple[tuple[int, int], int, str, int, dict]] = []
        for idx, item in enumerate(items):
            if str(item.get("source") or "composer") != "composer":
                continue
            status = str(item.get("status") or "queued")
            mode = _normalize_delivery_mode(item.get("delivery_mode"), strict=False)
            if status != "queued" or mode == "send_later":
                continue
            rank = PRIORITY_RANK.get(str(item.get("priority")) or "normal", 1)
            oidx = order_map.get(str(item.get("id") or ""))
            manual_key = (0, oidx) if oidx is not None else (1, 0)
            candidates.append((manual_key, rank, str(item.get("created_at") or ""), idx, item))
        if not candidates:
            if mutated:
                _persist_locked()
            return None
        candidates.sort(key=lambda t: (t[0], t[1], t[2], t[3]))
        head = candidates[0][4]
        _mark_item_claimed(head, now_dt)
        _persist_locked()
        head_id = str(head.get("id") or "")
        return _composer_display(head, order_index=order_map.get(head_id))


def claim_for_reply(
    thread_id: Any,
    item_or_msg_id: Any,
    *,
    srv: Any = None,
    now: Any = None,
) -> dict:
    """Atomically claim a specific composer item for ``/api/sessions/<id>/reply``.

    Matches by ``id``, ``metadata.local_id``, or ``metadata.client_msg_id``.
    Returns ``{"state": "not_found"|"already_delivered"|"already_claimed"|"claimed", "item": ...}``.
    """
    thread_id = _normalize_thread_id(thread_id)
    target = str(item_or_msg_id or "").strip()
    if not target:
        return {"state": "not_found", "item": None}
    now_dt = _coerce_now(now)
    boot_id = get_boot_id()
    grace_sec = get_claim_grace_sec()
    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        items = _thread_queues.get(thread_id) or []
        matched = None
        for item in reversed(items):
            if _item_matches_target(item, target):
                matched = item
                break
        if matched is None:
            return {"state": "not_found", "item": None}
        status = str(matched.get("status") or "queued")
        if status == "delivered" or _item_delivery_confirmed(matched):
            return {"state": "already_delivered", "item": _composer_display(matched)}
        if status == "claimed":
            reason = _requeue_stale_claimed_item_locked(
                matched,
                thread_id,
                now_dt,
                boot_id=boot_id,
                grace_sec=grace_sec,
                is_boot_recovery=False,
                srv=srv,
            )
            if not reason:
                return {"state": "already_claimed", "item": _composer_display(matched)}
            status = str(matched.get("status") or "queued")
        if status in ("queued", "deferred"):
            _mark_item_claimed(matched, now_dt)
            _persist_locked()
            return {"state": "claimed", "item": _composer_display(matched)}
        return {"state": "not_found", "item": None}


def release_claim(
    thread_id: Any,
    item_or_msg_id: Any,
    *,
    error: Any = "",
    now: Any = None,
) -> dict | None:
    """Release an unconfirmed ``claimed`` item back to ``queued`` preserving FIFO order."""
    thread_id = _normalize_thread_id(thread_id)
    target = str(item_or_msg_id or "").strip()
    if not target:
        return None
    now_dt = _coerce_now(now)
    err_s = str(error or "").strip()[:MAX_LAST_ERROR_LEN]
    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        items = _thread_queues.get(thread_id) or []
        for item in items:
            if not _item_matches_target(item, target):
                continue
            if str(item.get("status") or "") != "claimed" or _item_delivery_confirmed(item):
                return None
            item["status"] = "queued"
            item["claimed_at"] = None
            item["claimed_boot_id"] = None
            item["claimed_pid"] = None
            item["requeue_count"] = max(0, int(item.get("requeue_count") or 0)) + 1
            if err_s:
                item["last_error"] = err_s
            item["updated_at"] = _iso_utc(now_dt)
            _persist_locked()
            return _composer_display(item)
    return None


def claim_item_by_id(
    thread_id: Any,
    item_id: Any,
    *,
    srv: Any = None,
    now: Any = None,
) -> dict:
    """Atomically claim one exact composer item (``queued`` or ``deferred``) by id.

    Used by ``POST /api/sessions/<id>/queue/<item_id>/send-now`` (wp-ef7.2).
    Returns ``{"state": "not_found"|"already_delivered"|"already_claimed"|"claimed", "item": ...}``.
    """
    return claim_for_reply(thread_id, item_id, srv=srv, now=now)


def release_claim_to_front(
    thread_id: Any,
    item_id: Any,
    *,
    error: Any = "",
    now: Any = None,
) -> dict | None:
    """Roll back an unconfirmed ``claimed`` item to ``queued`` at rank ``#1``."""
    thread_id = _normalize_thread_id(thread_id)
    target = str(item_id or "").strip()
    if not target:
        return None
    now_dt = _coerce_now(now)
    err_s = str(error or "").strip()[:MAX_LAST_ERROR_LEN]
    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        items = _thread_queues.get(thread_id) or []
        for item in items:
            if not _item_matches_target(item, target):
                continue
            if str(item.get("status") or "") != "claimed" or _item_delivery_confirmed(item):
                return None
            iid = str(item.get("id") or "")
            item["status"] = "queued"
            item["delivery_mode"] = "send_now"
            item["defer_reason"] = ""
            item["defer_until"] = None
            item["claimed_at"] = None
            item["claimed_boot_id"] = None
            item["claimed_pid"] = None
            item["requeue_count"] = max(0, int(item.get("requeue_count") or 0)) + 1
            if err_s:
                item["last_error"] = err_s
            item["updated_at"] = _iso_utc(now_dt)
            cur_order = [x for x in (_custom_orders.get(thread_id) or []) if x != iid]
            _custom_orders[thread_id] = [iid] + cur_order
            _persist_locked()
            return _composer_display(item, order_index=0)
    return None


def transfer_thread_queue(
    old_thread_id: Any,
    new_thread_id: Any,
    *,
    item_id: Any = None,
    now: Any = None,
) -> dict:
    """Atomically transfer actionable composer items from one thread to another."""
    old_tid = _normalize_thread_id(old_thread_id)
    new_tid = _normalize_thread_id(new_thread_id)
    if old_tid == new_tid:
        return {
            "ok": True,
            "from_thread_id": old_tid,
            "to_thread_id": new_tid,
            "moved_count": 0,
            "items": [],
        }
    target_item = str(item_id or "").strip() or None
    now_dt = _coerce_now(now)
    stamp = _iso_utc(now_dt)
    moved_display: list[dict] = []
    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        src_items = _thread_queues.get(old_tid)
        if not src_items:
            return {
                "ok": True,
                "from_thread_id": old_tid,
                "to_thread_id": new_tid,
                "moved_count": 0,
                "items": [],
            }
        dest_items = _thread_queues.get(new_tid) or []
        dest_keys: set[str] = set()
        for existing in dest_items:
            dest_keys.update(_item_match_keys(existing))
        to_keep: list[dict] = []
        removed_ids: set[str] = set()
        mutated = False
        for item in src_items:
            status = str(item.get("status") or "queued")
            actionable = status in ("queued", "claimed", "deferred") and not _item_delivery_confirmed(item)
            selected = actionable and (target_item is None or _item_matches_target(item, target_item))
            if not selected:
                to_keep.append(item)
                continue
            item_keys = _item_match_keys(item)
            if item_keys & dest_keys:
                removed_ids.add(str(item.get("id") or ""))
                mutated = True
                continue
            if status == "claimed":
                item["status"] = "queued"
                item["claimed_at"] = None
                item["claimed_boot_id"] = None
                item["claimed_pid"] = None
                item["requeue_count"] = max(0, int(item.get("requeue_count") or 0)) + 1
                item["last_requeue_reason"] = "thread_transfer"
            item["thread_id"] = new_tid
            item["updated_at"] = stamp
            dest_items.append(item)
            dest_keys.update(item_keys)
            removed_ids.add(str(item.get("id") or ""))
            moved_display.append(_composer_display(item))
            mutated = True
        if mutated:
            if to_keep:
                _thread_queues[old_tid] = to_keep
            else:
                _thread_queues.pop(old_tid, None)
            if dest_items:
                _thread_queues[new_tid] = dest_items
            _remove_from_custom_order_locked(old_tid, removed_ids)
            _persist_locked()
    return {
        "ok": True,
        "from_thread_id": old_tid,
        "to_thread_id": new_tid,
        "moved_count": len(moved_display),
        "items": moved_display,
    }


def _safe_list_sessions(srv: Any) -> tuple[list | None, dict[str, dict]]:
    if srv is None:
        return None, {}
    list_fn = getattr(srv, "_list_sessions", None)
    if not callable(list_fn):
        return None, {}
    try:
        rows = list_fn()
    except Exception:
        return None, {}
    if not isinstance(rows, (list, tuple)):
        return None, {}
    by_id: dict[str, dict] = {}
    for s in rows:
        if isinstance(s, dict) and s.get("id"):
            by_id[str(s["id"]).strip()] = s
    return list(rows), by_id


def _safe_is_archived(srv: Any, meta: dict | None) -> bool:
    if not isinstance(meta, dict):
        return False
    if bool(meta.get("archived")):
        return True
    arch_fn = getattr(srv, "_is_parent_archived", None)
    if callable(arch_fn):
        try:
            return bool(arch_fn(meta))
        except Exception:
            return False
    return False


def _safe_is_busy(srv: Any, tid: str, meta: dict | None) -> bool:
    busy_fn = getattr(srv, "_is_session_busy", None)
    if not callable(busy_fn):
        return False
    try:
        return bool(busy_fn(tid, meta))
    except TypeError:
        try:
            return bool(busy_fn(tid))
        except Exception:
            return False
    except Exception:
        return False


def _safe_resolve_rotation(srv: Any, tid: str, meta: dict, sessions: list | None) -> str:
    rot = str(meta.get("rotated_to") or "").strip()
    if not rot:
        return ""
    res_fn = getattr(srv, "_resolve_live_shift_leaf_for_session", None)
    if callable(res_fn):
        try:
            leaf = res_fn(tid, initial_meta=meta, sessions=sessions)
            if isinstance(leaf, dict) and leaf.get("is_live"):
                live = str(leaf.get("target_id") or "").strip()
                if live and live != tid:
                    return live
            return ""
        except Exception:
            pass
    return rot if rot != tid else ""


def audit_orphaned_items(
    *,
    srv: Any = None,
    now: Any = None,
    stale_age_sec: float = 3600.0,
) -> dict:
    """Inspect all actionable composer items across threads and classify orphans."""
    now_dt = _coerce_now(now)
    eff_stale = max(0.0, float(stale_age_sec))
    boot_id = get_boot_id()
    grace_sec = get_claim_grace_sec()
    sessions, by_id = _safe_list_sessions(srv)
    has_sessions = sessions is not None

    entries: list[dict] = []
    counts: dict[str, int] = {
        "ready_idle": 0,
        "thread_busy": 0,
        "shift_rotated": 0,
        "thread_missing_or_archived": 0,
        "deferred_send_later": 0,
        "stale_claimed": 0,
    }
    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        snapshot = [(tid, list(items)) for tid, items in _thread_queues.items()]

    for tid, items in snapshot:
        meta = by_id.get(tid) if has_sessions else None
        is_rotated = bool(isinstance(meta, dict) and str(meta.get("rotated_to") or "").strip())
        live_target_id = _safe_resolve_rotation(srv, tid, meta, sessions) if is_rotated else ""
        is_missing_or_archived = has_sessions and (meta is None or _safe_is_archived(srv, meta))
        is_busy = _safe_is_busy(srv, tid, meta) if (has_sessions and meta is not None and not is_missing_or_archived) else False

        for item in items:
            if str(item.get("source") or "composer") != "composer":
                continue
            status = str(item.get("status") or "queued")
            if status not in ("queued", "claimed", "deferred") or _item_delivery_confirmed(item):
                continue
            created_dt = _parse_iso_utc(item.get("created_at"))
            age_sec = max(0.0, (now_dt - created_dt).total_seconds()) if created_dt is not None else 0.0
            mode = _normalize_delivery_mode(item.get("delivery_mode"), strict=False)

            is_stale_claimed = False
            if status == "claimed":
                item_boot = str(item.get("claimed_boot_id") or "").strip()
                claimed_dt = (
                    _parse_iso_utc(item.get("claimed_at"))
                    or _parse_iso_utc(item.get("updated_at"))
                    or created_dt
                )
                claim_age = max(0.0, (now_dt - claimed_dt).total_seconds()) if claimed_dt is not None else 0.0
                if (item_boot and item_boot != boot_id) or (claim_age >= grace_sec and not is_busy):
                    is_stale_claimed = True

            if is_stale_claimed:
                cls = "stale_claimed"
                is_orphaned = True
            elif is_rotated:
                cls = "shift_rotated"
                is_orphaned = True
            elif is_missing_or_archived:
                cls = "thread_missing_or_archived"
                is_orphaned = True
            elif status == "deferred" or mode == "send_later":
                cls = "deferred_send_later"
                is_orphaned = age_sec >= eff_stale
            elif is_busy:
                cls = "thread_busy"
                is_orphaned = age_sec >= eff_stale
            else:
                cls = "ready_idle"
                is_orphaned = age_sec >= eff_stale

            counts[cls] = counts.get(cls, 0) + 1
            entry = {
                "id": str(item.get("id") or ""),
                "thread_id": tid,
                "status": status,
                "delivery_mode": mode,
                "priority": _normalize_priority(item.get("priority")),
                "created_at": str(item.get("created_at") or ""),
                "age_sec": round(age_sec, 1),
                "classification": cls,
                "is_orphaned": is_orphaned,
                "preview": _one_line(str(item.get("text") or ""), PREVIEW_TEXT_LEN),
            }
            if live_target_id:
                entry["live_target_id"] = live_target_id
            entries.append(entry)

    return {
        "ok": True,
        "checked_at": _iso_utc(now_dt),
        "stale_age_sec": eff_stale,
        "total_actionable": len(entries),
        "orphaned_count": sum(1 for e in entries if e["is_orphaned"]),
        "counts": counts,
        "items": entries,
    }


def reconcile_orphaned_items(
    *,
    srv: Any = None,
    dry_run: bool = True,
    now: Any = None,
    stale_age_sec: float = 3600.0,
) -> dict:
    """Plan or apply safe reconciliation for orphaned items (never deletes messages)."""
    now_dt = _coerce_now(now)
    audit = audit_orphaned_items(srv=srv, now=now_dt, stale_age_sec=stale_age_sec)
    actions: list[dict] = []
    for entry in audit["items"]:
        cls = entry["classification"]
        if cls == "shift_rotated" and entry.get("live_target_id"):
            actions.append({
                "action": "transfer",
                "item_id": entry["id"],
                "from_thread_id": entry["thread_id"],
                "to_thread_id": entry["live_target_id"],
            })
        elif cls == "stale_claimed":
            actions.append({
                "action": "recover_stale_claim",
                "item_id": entry["id"],
                "thread_id": entry["thread_id"],
            })
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "audit": audit,
            "actions": actions,
            "transferred_count": 0,
            "recovered_count": 0,
        }
    transferred_count = 0
    recovered_count = 0
    results: list[dict] = []
    for act in actions:
        if act["action"] == "transfer":
            res = transfer_thread_queue(
                act["from_thread_id"],
                act["to_thread_id"],
                item_id=act["item_id"],
                now=now_dt,
            )
            transferred_count += int(res.get("moved_count") or 0)
            results.append({"action": "transfer", "result": res})
        elif act["action"] == "recover_stale_claim":
            res = recover_stale_claims(
                act["thread_id"],
                srv=srv,
                now=now_dt,
            )
            recovered_count += int(res.get("recovered_count") or 0)
            results.append({"action": "recover_stale_claim", "result": res})
    return {
        "ok": True,
        "dry_run": False,
        "audit": audit,
        "actions": actions,
        "transferred_count": transferred_count,
        "recovered_count": recovered_count,
        "results": results,
    }


def _ensure_loaded_locked() -> None:
    """Lazy-load the store from disk once per process (or after a reset)."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    path = resolve_queue_path()
    if not path.exists():
        _thread_queues.clear()
        _outbox_overlay.clear()
        return
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return  # missing/unreadable/corrupt: start empty, do not clobber yet
    if not isinstance(blob, dict):
        return
    threads = blob.get("threads")
    recovered_on_load = False
    if isinstance(threads, dict):
        now_dt = _utc_now()
        boot_id = get_boot_id()
        grace_sec = get_claim_grace_sec()
        store: dict[str, list[dict]] = {}
        for tid, items in threads.items():
            if not isinstance(items, list):
                continue
            clean_tid = str(tid)
            cleaned = []
            for raw in items:
                item = _sanitize_item(raw, clean_tid)
                if item is not None:
                    if _requeue_stale_claimed_item_locked(
                        item,
                        clean_tid,
                        now_dt,
                        boot_id=boot_id,
                        grace_sec=grace_sec,
                        is_boot_recovery=True,
                        srv=None,
                    ):
                        recovered_on_load = True
                    cleaned.append(item)
            if cleaned:
                store[clean_tid] = cleaned
        _thread_queues.clear()
        _thread_queues.update(store)
    # wp-d62: user overlay for durable outbox records (backward compatible: a
    # pre-wp-d62 file without the key loads as an empty overlay).
    overlay_raw = blob.get("outbox_overlay")
    overlay: dict[str, dict] = {}
    if isinstance(overlay_raw, dict):
        for ob_id, entry in overlay_raw.items():
            if not isinstance(entry, dict):
                continue
            key = str(ob_id).strip()
            if not _OUTBOX_ID_RE.match(key):
                continue
            overlay[key] = {
                "deferred": bool(entry.get("deferred")),
                "dismissed": bool(entry.get("dismissed")),
                "defer_until": str(entry["defer_until"]) if entry.get("defer_until") else None,
                "defer_reason": str(entry.get("defer_reason") or "")[:MAX_REASON_LEN],
                "updated_at": str(entry.get("updated_at") or ""),
            }
    _outbox_overlay.clear()
    _outbox_overlay.update(overlay)
    # wp-ef7.1: persisted per-thread custom drag order (backward compatible).
    orders_raw = blob.get("custom_orders")
    orders: dict[str, list[str]] = {}
    if isinstance(orders_raw, dict):
        for tid, raw_ids in orders_raw.items():
            if not isinstance(raw_ids, list):
                continue
            clean_tid = str(tid)
            cleaned_ids: list[str] = []
            seen_ids: set[str] = set()
            for entry in raw_ids[:MAX_REORDER_IDS]:
                if not isinstance(entry, str):
                    continue
                iid = entry.strip()
                if iid and iid not in seen_ids:
                    seen_ids.add(iid)
                    cleaned_ids.append(iid)
            if cleaned_ids:
                orders[clean_tid] = cleaned_ids
    _custom_orders.clear()
    _custom_orders.update(orders)
    if recovered_on_load:
        _persist_locked()


def _persist_locked() -> None:
    """Atomically write the whole store to disk. Best effort: never raises."""
    path = resolve_queue_path()
    payload = {
        "version": SCHEMA_VERSION,
        "threads": {tid: list(items) for tid, items in _thread_queues.items()},
    }
    # wp-d62: persist the user overlay only when non-empty so a store with no
    # outbox deferrals/dismissals keeps the exact pre-wp-d62 file shape.
    if _outbox_overlay:
        payload["outbox_overlay"] = {
            ob_id: dict(entry) for ob_id, entry in _outbox_overlay.items()
        }
    # wp-ef7.1: persist custom drag orders only when non-empty.
    if _custom_orders:
        payload["custom_orders"] = {
            tid: list(ids) for tid, ids in _custom_orders.items() if ids
        }
    tmp_path: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(path.parent),
            prefix=f"{path.name}.",
            suffix=".tmp",
            delete=False,
        )
        tmp_path = fh.name
        try:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            fh.close()
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# --------------------------------------------------------------------------
# srv callback-queue collection access
# --------------------------------------------------------------------------


def _wake_collections(srv: Any):
    """Return ``(lock, queues, dedup_keys)`` from the server module, or Nones."""
    if srv is None:
        return None, None, None
    lock = getattr(srv, "_PARENT_WAKE_LOCK", None)
    queues = getattr(srv, "_PARENT_WAKE_QUEUES", None)
    keys = getattr(srv, "_PARENT_WAKE_QUEUED_KEYS", None)
    return lock, queues, keys


def _wake_lock_ctx(lock: Any):
    return lock if lock is not None else contextlib.nullcontext()


def _dedup_key_for(thread_id: str, item: dict):
    """Mirror ``_enqueue_parent_callback``'s dedup tuple for a popped item."""
    if not isinstance(item, dict):
        return None
    return (
        thread_id,
        item.get("child_id"),
        item.get("turn_seq"),
        item.get("finished_at"),
    )


def _discard_callback_key(keys: Any, thread_id: str, item: dict) -> None:
    if not isinstance(keys, set):
        return
    key = _dedup_key_for(thread_id, item)
    if key is not None:
        keys.discard(key)


# --------------------------------------------------------------------------
# Public: select_next_ready_callback (lock-free; drain path holds the wake lock)
# --------------------------------------------------------------------------


def select_next_ready_callback(queue_deque: Any, *, now: Any = None):
    """Pop and return the first callback that is not currently deferred.

    Deferred callbacks stay in the deque so they never block the ready callbacks
    behind them. A ``defer_until`` at or before ``now`` is expired: its deferral
    is auto-cleared on the live dict and the item becomes the next ready one.
    Returns ``None`` when every callback is currently deferred (or the deque is
    empty). Non-dict legacy items are treated as ready.

    Not internally synchronised: callers that mutate ``queue_deque`` must hold
    ``srv._PARENT_WAKE_LOCK`` (a reentrant lock, so the drain path can call this
    while already holding it).
    """
    now_dt = _coerce_now(now)
    for idx in range(len(queue_deque)):
        item = queue_deque[idx]
        if not isinstance(item, dict):
            del queue_deque[idx]
            return item
        _revive_callback_item(item, now_dt)
        if _callback_is_deferred(item, now_dt):
            continue
        del queue_deque[idx]
        return item
    return None


# --------------------------------------------------------------------------
# Public: peek_queue
# --------------------------------------------------------------------------


def peek_queue(
    thread_id: Any,
    *,
    srv: Any = None,
    include_deferred: bool = True,
    include_claimed: bool = False,
    include_delivered: bool = False,
    include_outbox: bool = False,
    include_stale_outbox: bool = False,
    outbox_records: Any = None,
    stale_hold_sec: float | None = DEFAULT_OUTBOX_HOLD_STALE_SEC,
    lineage_ids: Any = None,
    now: Any = None,
) -> dict:
    """Read-only view of a thread's composer + callback (+ optional outbox) queues.

    Auto-revives expired deferrals (persisting composer and outbox-overlay
    changes). Returns the filtered item lists, aggregate counts and a zero-token
    context preamble.

    ``include_outbox`` merges durable outbox records -- supplied via
    ``outbox_records`` (typically ``callback_wiring.audit_view``'s ``undelivered``
    list) -- as ``ob_*`` triage items. The unified ``items`` list is
    deterministically ordered by :func:`order_triage_items` (see
    ``docs/specs/queue-triage-outbox-ordering.md`` §2). Without ``include_outbox``
    the response shape and counts are unchanged.
    """
    thread_id = _normalize_thread_id(thread_id)
    now_dt = _coerce_now(now)

    composer_out: list[dict] = []
    boot_id = get_boot_id()
    grace_sec = get_claim_grace_sec()
    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        order_map = _order_index_map_locked(thread_id)
        items = _thread_queues.get(thread_id, [])
        revived = False
        for item in items:
            if _revive_composer_item(item, now_dt):
                revived = True
            if _requeue_stale_claimed_item_locked(
                item,
                thread_id,
                now_dt,
                boot_id=boot_id,
                grace_sec=grace_sec,
                is_boot_recovery=False,
                srv=srv,
            ):
                revived = True
        if revived:
            _persist_locked()
        for item in items:
            status = str(item.get("status") or "queued")
            if status in ("delivered", "cancelled") and not include_delivered:
                continue
            if status == "claimed" and not include_claimed:
                continue
            if status == "deferred" and not include_deferred:
                continue
            composer_out.append(
                _composer_display(item, order_index=order_map.get(str(item.get("id") or "")))
            )

    callbacks_out: list[dict] = []
    if srv is not None:
        lock, queues, _keys = _wake_collections(srv)
        if queues is not None:
            with _wake_lock_ctx(lock):
                q = queues.get(thread_id)
                if q:
                    for item in list(q):
                        if not isinstance(item, dict):
                            raw_cb = _callback_display({"message": str(item)}, thread_id)
                            raw_cb["order_index"] = order_map.get(raw_cb["id"])
                            callbacks_out.append(raw_cb)
                            continue
                        _revive_callback_item(item, now_dt)
                        if _callback_is_deferred(item, now_dt) and not include_deferred:
                            continue
                        cb_id = callback_item_id(item)
                        callbacks_out.append(
                            _callback_display(item, thread_id, order_index=order_map.get(cb_id))
                        )

    outbox_out: list[dict] = []
    if include_outbox:
        records = outbox_records if isinstance(outbox_records, (list, tuple)) else []
        if records:
            resolved_lineage = _resolve_thread_lineage_ids(
                thread_id, srv=srv, lineage_ids=lineage_ids
            )
            with _QUEUE_LOCK:
                _ensure_loaded_locked()
                if _revive_outbox_overlays(now_dt):
                    _persist_locked()
                outbox_out = project_outbox_records(
                    records,
                    thread_id=thread_id,
                    now=now_dt,
                    lineage_ids=resolved_lineage,
                    stale_hold_sec=stale_hold_sec,
                    include_stale=include_stale_outbox,
                )
            for ob_item in outbox_out:
                ob_item["order_index"] = order_map.get(str(ob_item.get("id") or ""))
            if not include_deferred:
                outbox_out = [it for it in outbox_out if it.get("status") != "deferred"]

    items_out = order_triage_items(composer_out + callbacks_out + outbox_out)
    counts = {
        "total": len(items_out),
        "queued": sum(1 for it in items_out if str(it.get("status")) == "queued"),
        "deferred": sum(1 for it in items_out if str(it.get("status")) == "deferred"),
        "composer": len(composer_out),
        "callbacks": len(callbacks_out),
    }
    if include_outbox:
        counts["outbox"] = len(outbox_out)
    result = {
        "ok": True,
        "thread_id": thread_id,
        "composer": composer_out,
        "callbacks": callbacks_out,
        "items": items_out,
        "counts": counts,
        "preamble": build_queue_context_preamble(items_out),
    }
    if include_outbox:
        result["outbox"] = outbox_out
    return result


def is_interrupt_reserved(thread_id: Any, *, srv: Any = None) -> bool:
    """Return True when ``srv`` reports an active interrupt reservation for ``thread_id``."""
    tid = str(thread_id or "").strip()
    if not tid or srv is None:
        return False
    res_fn = getattr(srv, "_is_interrupt_reserved", None)
    if not callable(res_fn):
        return False
    try:
        return bool(res_fn(tid))
    except Exception:
        return False


def peek_next_drain_candidate(
    thread_id: Any,
    *,
    srv: Any = None,
    now: Any = None,
) -> dict | None:
    """Return the #1 ready drain candidate (composer or callback) or ``None``.

    Honors an active ``srv._is_interrupt_reserved(tid)`` hook (returning ``None``
    immediately), persisted ``custom_order``, explicit ``high``-priority
    escalations, and human-first default ordering. Outbox (``ob_*``) records are
    audit projections and are never auto-drained.
    """
    tid = str(thread_id or "").strip()
    if not tid:
        return None
    if is_interrupt_reserved(tid, srv=srv):
        return None
    peeked = peek_queue(
        tid,
        srv=srv,
        include_deferred=False,
        include_claimed=False,
        include_delivered=False,
        include_outbox=False,
        now=now,
    )
    for item in peeked.get("items") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "queued") != "queued":
            continue
        src = str(item.get("source") or "composer")
        if src not in ("composer", "callback"):
            continue
        if src == "composer" and _normalize_delivery_mode(item.get("delivery_mode"), strict=False) == "send_later":
            continue
        out = dict(item)
        out["kind"] = src
        return out
    return None


def pop_ready_callback_batch_before_human(
    thread_id: Any,
    queue_deque: Any,
    *,
    now: Any = None,
    max_batch: int = 20,
) -> list[dict]:
    """Pop ready callbacks ranked strictly ahead of the first ready human item.

    Caller must hold ``srv._PARENT_WAKE_LOCK``. Deferred callbacks stay in
    ``queue_deque``. Preserves batching for consecutive callbacks ahead of the
    first ready human message while preventing lower-ranked callbacks from
    jumping ahead of a human message.
    """
    if queue_deque is None or not len(queue_deque):
        return []
    tid = str(thread_id or "").strip()
    now_dt = _coerce_now(now)
    cap = max(1, int(max_batch or 20))

    human_key = None
    order_map: dict[str, int] = {}
    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        order_map = _order_index_map_locked(tid)
        items = _thread_queues.get(tid) or []
        revived_comp = False
        for it in items:
            if _revive_composer_item(it, now_dt):
                revived_comp = True
            if str(it.get("source") or "composer") != "composer":
                continue
            status = str(it.get("status") or "queued")
            mode = _normalize_delivery_mode(it.get("delivery_mode"), strict=False)
            if status != "queued" or mode == "send_later":
                continue
            disp = _composer_display(it, order_index=order_map.get(str(it.get("id") or "")))
            k = _triage_sort_key(disp)
            if human_key is None or k < human_key:
                human_key = k
        if revived_comp:
            _persist_locked()

    candidates: list[tuple[tuple, int, Any]] = []
    for idx in range(len(queue_deque)):
        raw = queue_deque[idx]
        if not isinstance(raw, dict):
            disp = _callback_display({"message": str(raw)}, tid)
            disp["order_index"] = order_map.get(disp["id"])
            candidates.append((_triage_sort_key(disp), idx, raw))
            continue
        _revive_callback_item(raw, now_dt)
        if _callback_is_deferred(raw, now_dt):
            continue
        cb_id = callback_item_id(raw)
        disp = _callback_display(raw, tid, order_index=order_map.get(cb_id))
        candidates.append((_triage_sort_key(disp), idx, raw))

    if not candidates:
        return []
    candidates.sort(key=lambda t: (t[0], t[1]))
    selected: list[tuple[tuple, int, Any]] = []
    for entry in candidates:
        if human_key is not None and not (entry[0] < human_key):
            break
        selected.append(entry)
        if len(selected) >= cap:
            break
    if not selected:
        return []
    for idx in sorted((e[1] for e in selected), reverse=True):
        del queue_deque[idx]
    return [e[2] for e in selected]


def reorder_queue(
    thread_id: Any,
    item_ids: Any,
    *,
    resume_ids: Any = None,
    hold_ids: Any = None,
    srv: Any = None,
    outbox_records: Any = None,
    now: Any = None,
) -> dict:
    """Persist unified drag order and atomically apply resume/hold transitions."""
    thread_id = _normalize_thread_id(thread_id)
    cleaned_ids = _validate_id_list(item_ids, "item_ids")
    cleaned_resume = _validate_id_list(resume_ids, "resume_ids") if resume_ids is not None else []
    cleaned_hold = _validate_id_list(hold_ids, "hold_ids") if hold_ids is not None else []
    overlap = set(cleaned_resume) & set(cleaned_hold)
    if overlap:
        raise ValueError(f"item(s) cannot be in both resume_ids and hold_ids: {sorted(overlap)}")

    now_dt = _coerce_now(now)
    stamp = _iso_utc(now_dt)
    active_ob_ids: set[str] | None = None
    if isinstance(outbox_records, (list, tuple)):
        resolved_lineage = _resolve_thread_lineage_ids(thread_id, srv=srv)
        with _QUEUE_LOCK:
            _ensure_loaded_locked()
            active_ob_ids = {
                str(it.get("id") or "")
                for it in project_outbox_records(
                    outbox_records,
                    thread_id=thread_id,
                    now=now_dt,
                    lineage_ids=resolved_lineage,
                )
            }

    lock, queues, _keys = _wake_collections(srv) if srv is not None else (None, None, None)
    with _wake_lock_ctx(lock):
        with _QUEUE_LOCK:
            _ensure_loaded_locked()
            comp_items = _thread_queues.get(thread_id, [])
            active_comp_ids = {
                str(it.get("id") or "")
                for it in comp_items
                if str(it.get("status") or "queued") not in ("delivered", "cancelled")
            }
            comp_by_id = {str(it.get("id") or ""): it for it in comp_items}

            active_cb_ids: set[str] | None = None
            cb_by_id: dict[str, dict] = {}
            if srv is not None and queues is not None:
                active_cb_ids = set()
                q = queues.get(thread_id)
                if q:
                    for cb_item in q:
                        if not isinstance(cb_item, dict):
                            continue
                        cb_id = callback_item_id(cb_item)
                        active_cb_ids.add(cb_id)
                        cb_by_id[cb_id] = cb_item

            pruned_order: list[str] = []
            for iid in cleaned_ids:
                if _ITEM_ID_RE.match(iid):
                    if iid in active_comp_ids:
                        pruned_order.append(iid)
                elif _CALLBACK_ID_RE.match(iid):
                    if active_cb_ids is None or iid in active_cb_ids:
                        pruned_order.append(iid)
                elif _OUTBOX_ID_RE.match(iid):
                    if active_ob_ids is None or iid in active_ob_ids:
                        pruned_order.append(iid)

            if pruned_order:
                _custom_orders[thread_id] = pruned_order
            else:
                _custom_orders.pop(thread_id, None)

            for rid in cleaned_resume:
                if rid in comp_by_id:
                    it = comp_by_id[rid]
                    if str(it.get("status") or "queued") not in ("claimed", "delivered", "cancelled"):
                        it["status"] = "queued"
                        it["delivery_mode"] = "send_now"
                        it["defer_reason"] = ""
                        it["defer_until"] = None
                        it["updated_at"] = stamp
                elif rid in cb_by_id:
                    cb = cb_by_id[rid]
                    cb["deferred"] = False
                    cb["defer_reason"] = ""
                    cb["defer_until"] = None
                elif _OUTBOX_ID_RE.match(rid) and (active_ob_ids is None or rid in active_ob_ids):
                    _overlay_set(
                        rid, now_dt,
                        deferred=False, dismissed=False, defer_reason="", defer_until=None,
                    )

            for hid in cleaned_hold:
                if hid in comp_by_id:
                    it = comp_by_id[hid]
                    if str(it.get("status") or "queued") not in ("claimed", "delivered", "cancelled"):
                        it["status"] = "deferred"
                        it["delivery_mode"] = "send_later"
                        it["defer_until"] = None
                        it["updated_at"] = stamp
                elif hid in cb_by_id:
                    cb = cb_by_id[hid]
                    cb["deferred"] = True
                    cb["defer_until"] = None
                elif _OUTBOX_ID_RE.match(hid) and (active_ob_ids is None or hid in active_ob_ids):
                    _overlay_set(
                        hid, now_dt,
                        deferred=True, dismissed=False, defer_until=None,
                    )

            _persist_locked()

    return peek_queue(
        thread_id,
        srv=srv,
        include_deferred=True,
        include_claimed=True,
        include_outbox=True,
        outbox_records=outbox_records,
        now=now_dt,
    )


# --------------------------------------------------------------------------
# Public: enqueue_message
# --------------------------------------------------------------------------


def enqueue_message(
    thread_id: Any,
    text: Any,
    *,
    sender: Any = "human",
    priority: Any = "normal",
    metadata: Any = None,
    delivery_mode: Any = None,
    now: Any = None,
) -> dict:
    """Append a composer message to the thread queue and persist it.

    When ``delivery_mode="send_later"`` the item is stored held
    (``status="deferred"``) so auto-claim skips it until promoted via
    :func:`update_item` or :func:`defer_item`. Raises ``ValueError`` for
    empty/oversized text, bad priority/delivery_mode/metadata, or a full
    per-thread queue (after pruning already-claimed items).
    """
    thread_id = _normalize_thread_id(thread_id)
    now_dt = _coerce_now(now)
    text = _normalize_text(text)
    sender = _normalize_sender(sender)
    priority = _normalize_priority(priority)
    metadata = _normalize_metadata(metadata)
    mode = DEFAULT_DELIVERY_MODE if delivery_mode is None else _normalize_delivery_mode(delivery_mode, strict=True)

    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        items = _thread_queues.setdefault(thread_id, [])
        dedup_keys = _metadata_dedup_keys(metadata)
        if dedup_keys:
            for existing in items:
                if str(existing.get("status") or "") not in ("queued", "claimed", "deferred"):
                    continue
                if _metadata_dedup_keys(existing.get("metadata") if isinstance(existing.get("metadata"), dict) else {}) & dedup_keys:
                    return _composer_display(existing)
        if len(items) >= MAX_THREAD_QUEUE_ITEMS:
            pruned = [it for it in items if str(it.get("status")) not in ("delivered", "cancelled")]
            if len(pruned) >= MAX_THREAD_QUEUE_ITEMS:
                pruned = [it for it in items if str(it.get("status")) not in ("delivered", "cancelled", "claimed")]
            if len(pruned) >= MAX_THREAD_QUEUE_ITEMS:
                raise ValueError(
                    f"thread queue is full ({MAX_THREAD_QUEUE_ITEMS} items)"
                )
            items[:] = pruned
        item = _make_item(
            thread_id,
            text,
            source="composer",
            sender=sender,
            priority=priority,
            metadata=metadata,
            now_dt=now_dt,
            delivery_mode=mode,
        )
        items.append(item)
        _persist_locked()
        return _composer_display(item)


# --------------------------------------------------------------------------
# Public: batch_claim
# --------------------------------------------------------------------------


def _claim_next_composer(items: list[dict], limit: int, now_dt: datetime.datetime) -> list[dict]:
    """Claim up to ``limit`` non-deferred composer items in priority/FIFO order."""
    if limit <= 0:
        return []
    candidates: list[tuple[int, str, int, dict]] = []
    for idx, item in enumerate(items):
        status = str(item.get("status") or "queued")
        mode = _normalize_delivery_mode(item.get("delivery_mode"), strict=False)
        if status in ("claimed", "deferred", "delivered", "cancelled") or mode == "send_later":
            continue
        rank = PRIORITY_RANK.get(str(item.get("priority")) or "normal", 1)
        candidates.append((rank, str(item.get("created_at") or ""), idx, item))
    candidates.sort(key=lambda t: (t[0], t[1], t[2]))
    claimed: list[dict] = []
    for _rank, _created, idx, item in candidates[:limit]:
        _mark_item_claimed(item, now_dt)
        claimed.append(_composer_display(item))
    return claimed


def _claim_composer_by_ids(
    items: list[dict], wanted: list[str], limit: int, now_dt: datetime.datetime
) -> list[dict]:
    """Claim the specified composer ids (skipping missing / already-claimed)."""
    claimed: list[dict] = []
    if limit <= 0 or not wanted:
        return claimed
    index_by_id: dict[str, int] = {}
    for idx, item in enumerate(items):
        iid = str(item.get("id") or "")
        if iid and iid not in index_by_id:
            index_by_id[iid] = idx
    for iid in wanted:
        if len(claimed) >= limit:
            break
        idx = index_by_id.get(iid)
        if idx is None:
            continue
        item = items[idx]
        if str(item.get("status") or "") in ("claimed", "delivered", "cancelled"):
            continue
        _mark_item_claimed(item, now_dt)
        claimed.append(_composer_display(item))
    return claimed


def _pop_ready_callbacks(
    q: Any, keys: Any, limit: int, thread_id: str, now_dt: datetime.datetime
) -> list[dict]:
    """Pop up to ``limit`` ready callbacks from the wake deque (discard dedup keys)."""
    popped: list[dict] = []
    if limit <= 0 or q is None:
        return popped
    while len(popped) < limit and len(q) > 0:
        before = len(q)
        item = select_next_ready_callback(q, now=now_dt)
        if item is None or len(q) == before:
            break  # all deferred, empty, or no progress
        _discard_callback_key(keys, thread_id, item)
        popped.append(item)
    return popped


def _pop_callbacks_by_ids(
    q: Any, keys: Any, wanted: list[str], limit: int, thread_id: str
) -> list[dict]:
    """Pop the callbacks whose ``queue_id`` is in ``wanted`` (explicit claim)."""
    popped: list[dict] = []
    if limit <= 0 or q is None or not wanted:
        return popped
    wanted_set = set(wanted)
    idx = 0
    while idx < len(q) and len(popped) < limit:
        item = q[idx]
        idx += 1
        if not isinstance(item, dict):
            continue
        if str(item.get("queue_id") or "") not in wanted_set:
            continue
        del q[idx - 1]
        _discard_callback_key(keys, thread_id, item)
        popped.append(item)
    return popped


def batch_claim(
    thread_id: Any,
    *,
    item_ids: Any = None,
    max_items: Any = DEFAULT_BATCH_CLAIM,
    include_callbacks: bool = False,
    srv: Any = None,
    now: Any = None,
) -> dict:
    """Atomically claim up to ``max_items`` queued items for combined delivery.

    Without ``item_ids`` the next non-deferred composer items are claimed in
    priority (high->normal->low) then FIFO order, followed by ready callbacks
    (deque order) when ``include_callbacks`` is set. With ``item_ids`` the listed
    ids are claimed (missing / already-claimed ids are skipped). Claimed callbacks
    are popped from ``srv._PARENT_WAKE_QUEUES`` and their dedup keys discarded.
    """
    thread_id = _normalize_thread_id(thread_id)
    now_dt = _coerce_now(now)
    limit = _normalize_limit(max_items)

    wanted: list[str] | None = None
    if item_ids is not None:
        if not isinstance(item_ids, (list, tuple)):
            raise ValueError("item_ids must be a list")
        wanted = []
        for raw in item_ids:
            iid = str(raw or "").strip()
            if iid and iid not in wanted:
                wanted.append(iid)

    composer_claimed: list[dict] = []
    callback_raw: list[dict] = []
    cb_remaining = 0
    boot_id = get_boot_id()
    grace_sec = get_claim_grace_sec()
    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        items = _thread_queues.setdefault(thread_id, [])
        revived = False
        for item in items:
            if _revive_composer_item(item, now_dt):
                revived = True
            if _requeue_stale_claimed_item_locked(
                item,
                thread_id,
                now_dt,
                boot_id=boot_id,
                grace_sec=grace_sec,
                is_boot_recovery=False,
                srv=srv,
            ):
                revived = True
        if wanted is not None:
            composer_claimed = _claim_composer_by_ids(items, wanted, limit, now_dt)
        else:
            composer_claimed = _claim_next_composer(items, limit, now_dt)
        if revived or composer_claimed:
            _persist_locked()

        if srv is not None:
            lock, queues, keys = _wake_collections(srv)
            if queues is not None:
                with _wake_lock_ctx(lock):
                    q = queues.get(thread_id)
                    if include_callbacks:
                        room = limit - len(composer_claimed)
                        if q and room > 0:
                            if wanted is not None:
                                callback_raw = _pop_callbacks_by_ids(q, keys, wanted, room, thread_id)
                            else:
                                callback_raw = _pop_ready_callbacks(q, keys, room, thread_id, now_dt)
                    cb_remaining = len(q) if q is not None else 0

        comp_remaining = sum(
            1 for it in items
            if str(it.get("status") or "") in ("queued", "deferred")
        )

    claimed_out = composer_claimed + [_callback_display(it, thread_id) for it in callback_raw]
    combined_text = "\n\n".join(
        str(it.get("text") or "") for it in claimed_out if str(it.get("text") or "").strip()
    )

    remaining_counts = {
        "composer": comp_remaining,
        "callbacks": cb_remaining,
        "total": comp_remaining + cb_remaining,
    }
    return {
        "ok": True,
        "thread_id": thread_id,
        "claimed": claimed_out,
        "claimed_count": len(claimed_out),
        "combined_text": combined_text,
        "remaining_counts": remaining_counts,
    }


# --------------------------------------------------------------------------
# Public: defer_item / cancel_item
# --------------------------------------------------------------------------


def _resolve_defer_until(
    *, undefer: bool, defer_seconds: Any, defer_until: Any, now_dt: datetime.datetime
) -> str | None:
    if undefer:
        return None
    if defer_seconds is not None:
        try:
            secs = float(defer_seconds)
        except (TypeError, ValueError):
            raise ValueError("defer_seconds must be a number")
        if secs <= 0:
            raise ValueError("defer_seconds must be greater than zero")
        return _iso_utc(now_dt + datetime.timedelta(seconds=secs))
    if defer_until is not None:
        du_dt = _parse_iso_utc(defer_until)
        if du_dt is None:
            raise ValueError(f"invalid defer_until: {defer_until!r}")
        return _iso_utc(du_dt)
    return None  # indefinite


def defer_item(
    thread_id: Any,
    item_id: Any,
    *,
    reason: Any = "",
    defer_seconds: Any = None,
    defer_until: Any = None,
    undefer: bool = False,
    srv: Any = None,
    now: Any = None,
) -> dict:
    """Defer (or undefer) a composer item, an in-memory callback or a durable
    outbox (``ob_*``) record.

    ``defer_seconds`` (relative) wins over ``defer_until`` (absolute); neither
    means an indefinite defer. Raises ``LookupError`` when the item is not found
    and ``ValueError`` on an invalid ``defer_until`` / ``defer_seconds``.

    wp-d62: an ``ob_<12 hex>`` id is handled through the durable user overlay in
    ``thread-queues.json`` -- it NEVER mutates ``callback-outbox.json``.
    ``undefer=True`` on an ``ob_*`` id clears both the deferral and any dismissal
    (restoring the record to the triage view).
    """
    thread_id = _normalize_thread_id(thread_id)
    item_id = str(item_id or "").strip()
    if not item_id:
        raise ValueError("item_id is required")
    now_dt = _coerce_now(now)
    reason = _normalize_reason(reason)
    undefer = bool(undefer)
    target_until = _resolve_defer_until(
        undefer=undefer, defer_seconds=defer_seconds, defer_until=defer_until, now_dt=now_dt
    )

    # wp-d62: durable outbox records defer/dismiss via the user overlay only.
    if _OUTBOX_ID_RE.match(item_id):
        with _QUEUE_LOCK:
            _ensure_loaded_locked()
            if undefer:
                entry = _overlay_set(
                    item_id, now_dt,
                    deferred=False, dismissed=False, defer_reason="", defer_until=None,
                )
            else:
                entry = _overlay_set(
                    item_id, now_dt,
                    deferred=True, dismissed=False,
                    defer_reason=reason, defer_until=target_until,
                )
            _persist_locked()
            return {
                "ok": True,
                "thread_id": thread_id,
                "item": _outbox_display(item_id, thread_id, entry),
                "undefered": undefer,
                "record_class": "outbox",
            }

    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        items = _thread_queues.get(thread_id, [])
        for item in items:
            if str(item.get("id") or "") == item_id:
                if undefer:
                    item["status"] = "queued"
                    item["delivery_mode"] = "send_now"
                    item["defer_reason"] = ""
                    item["defer_until"] = None
                else:
                    item["status"] = "deferred"
                    item["delivery_mode"] = "send_later"
                    item["defer_reason"] = reason
                    item["defer_until"] = target_until
                item["updated_at"] = _iso_utc(now_dt)
                _persist_locked()
                return {
                    "ok": True,
                    "thread_id": thread_id,
                    "item": _composer_display(item),
                    "undefered": undefer,
                }

        if srv is not None:
            lock, queues, _keys = _wake_collections(srv)
            if queues is not None:
                with _wake_lock_ctx(lock):
                    q = queues.get(thread_id)
                    if q:
                        for item in q:
                            if not isinstance(item, dict):
                                continue
                            if callback_item_id(item) != item_id:
                                continue
                            if undefer:
                                item["deferred"] = False
                                item["defer_reason"] = ""
                                item["defer_until"] = None
                            else:
                                item["deferred"] = True
                                item["defer_reason"] = reason
                                item["defer_until"] = target_until
                            return {
                                "ok": True,
                                "thread_id": thread_id,
                                "item": _callback_display(item, thread_id),
                                "undefered": undefer,
                            }

    raise LookupError(f"queue item {item_id!r} not found")


def update_item(
    thread_id: Any,
    item_id: Any,
    *,
    prompt: Any = None,
    delivery_mode: Any = None,
    defer_seconds: Any = None,
    now: Any = None,
) -> dict:
    """Edit a queued composer item's prompt text and/or Send Now / Send Later mode.

    * ``prompt`` edits the item text (must be a non-empty string).
    * ``delivery_mode="send_now"`` clears any hold/deferral so the item dispatches
      on the next safe turn.
    * ``delivery_mode="send_later"`` holds the item (``status="deferred"``) so
      auto-claim skips it until promoted; optional ``defer_seconds`` sets a timed hold.
    * Raises ``ValueError`` for invalid inputs, ``LookupError`` when missing, and
      ``QueueConflictError`` when the item is already ``claimed``, ``delivered``,
      or ``cancelled``.
    """
    thread_id = _normalize_thread_id(thread_id)
    item_id = str(item_id or "").strip()
    if not item_id:
        raise ValueError("item_id is required")
    now_dt = _coerce_now(now)

    if prompt is None and delivery_mode is None and defer_seconds is None:
        raise ValueError("at least one of prompt, delivery_mode, or defer_seconds is required")

    normalized_prompt: str | None = None
    if prompt is not None:
        if not isinstance(prompt, str):
            raise ValueError("prompt must be a non-empty string")
        normalized_prompt = _normalize_text(prompt)

    normalized_mode: str | None = None
    if delivery_mode is not None:
        normalized_mode = _normalize_delivery_mode(delivery_mode, strict=True)

    target_defer_until: str | None = None
    if defer_seconds is not None:
        if normalized_mode == "send_now":
            raise ValueError("defer_seconds cannot be combined with delivery_mode='send_now'")
        target_defer_until = _resolve_defer_until(
            undefer=False, defer_seconds=defer_seconds, defer_until=None, now_dt=now_dt
        )

    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        items = _thread_queues.get(thread_id, [])
        for item in items:
            if str(item.get("id") or "") != item_id:
                continue
            status = str(item.get("status") or "queued").strip().lower()
            if status in ("claimed", "delivered", "cancelled"):
                raise QueueConflictError(
                    f"cannot update queue item {item_id!r} in status {status!r}"
                )
            if normalized_prompt is not None:
                item["text"] = normalized_prompt
            if normalized_mode == "send_now":
                item["delivery_mode"] = "send_now"
                item["status"] = "queued"
                item["defer_until"] = None
                item["defer_reason"] = ""
            elif normalized_mode == "send_later":
                item["delivery_mode"] = "send_later"
                item["status"] = "deferred"
                item["defer_until"] = target_defer_until
            elif defer_seconds is not None:
                item["delivery_mode"] = "send_later"
                item["status"] = "deferred"
                item["defer_until"] = target_defer_until
            item["updated_at"] = _iso_utc(now_dt)
            _persist_locked()
            return {
                "ok": True,
                "thread_id": thread_id,
                "item": _composer_display(item),
            }

    raise LookupError(f"queue item {item_id!r} not found")


def cancel_item(thread_id: Any, item_id: Any, *, srv: Any = None) -> dict:
    """Remove (dismiss) a composer item, callback or durable outbox record.

    ``LookupError`` if a ``q_*`` / ``cb_*`` item is absent. wp-d62: an
    ``ob_<12 hex>`` id is **dismissed** through the durable user overlay in
    ``thread-queues.json`` -- the immutable ``callback-outbox.json`` record is
    never mutated or deleted, so a dismissal is a view-layer hide only.
    """
    thread_id = _normalize_thread_id(thread_id)
    item_id = str(item_id or "").strip()
    if not item_id:
        raise ValueError("item_id is required")

    # wp-d62: dismissing a durable outbox record is an overlay hide, never a
    # mutation of the dedup record.
    if _OUTBOX_ID_RE.match(item_id):
        now_dt = _coerce_now(None)
        with _QUEUE_LOCK:
            _ensure_loaded_locked()
            _overlay_set(item_id, now_dt, dismissed=True, deferred=False)
            _persist_locked()
            return {
                "ok": True,
                "thread_id": thread_id,
                "cancelled": item_id,
                "source": "outbox",
                "record_class": "outbox",
                "dismissed": True,
            }

    with _QUEUE_LOCK:
        _ensure_loaded_locked()
        items = _thread_queues.get(thread_id)
        if items is not None:
            for idx, item in enumerate(items):
                if str(item.get("id") or "") == item_id:
                    del items[idx]
                    if not items:
                        _thread_queues.pop(thread_id, None)
                    _remove_from_custom_order_locked(thread_id, {item_id})
                    _persist_locked()
                    return {
                        "ok": True,
                        "thread_id": thread_id,
                        "cancelled": item_id,
                        "source": "composer",
                    }

        if srv is not None:
            lock, queues, keys = _wake_collections(srv)
            if queues is not None:
                with _wake_lock_ctx(lock):
                    q = queues.get(thread_id)
                    if q:
                        for idx in range(len(q)):
                            item = q[idx]
                            if not isinstance(item, dict):
                                continue
                            if callback_item_id(item) != item_id:
                                continue
                            del q[idx]
                            _discard_callback_key(keys, thread_id, item)
                            return {
                                "ok": True,
                                "thread_id": thread_id,
                                "cancelled": item_id,
                                "source": "callback",
                            }

    raise LookupError(f"queue item {item_id!r} not found")


# --------------------------------------------------------------------------
# Public: build_queue_context_preamble
# --------------------------------------------------------------------------


def _one_line(text: str, limit: int) -> str:
    flat = " ".join(str(text).split())
    if len(flat) > limit:
        flat = flat[: max(0, limit - 3)].rstrip() + "..."
    return flat


def build_queue_context_preamble(items: Any, *, max_preview_items: int = MAX_PREVIEW_ITEMS) -> str:
    """Compact zero-token preamble listing pending/deferred queue items.

    Returns ``""`` when nothing is queued or deferred. Preview lines are capped
    at ``max_preview_items`` with a trailing ``... and N more`` when truncated.
    """
    if not isinstance(items, (list, tuple)):
        return ""
    actionable = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if str(it.get("status") or "") in ("claimed", "delivered", "cancelled"):
            continue
        actionable.append(it)
    queued = [
        it for it in actionable
        if str(it.get("status")) != "deferred" and not it.get("deferred")
    ]
    deferred = [
        it for it in actionable
        if str(it.get("status")) == "deferred" or it.get("deferred")
    ]
    if not queued and not deferred:
        return ""
    try:
        cap = int(max_preview_items)
    except (TypeError, ValueError):
        cap = MAX_PREVIEW_ITEMS
    cap = max(0, cap)

    lines = [f"[Queue Triage: {len(queued)} queued, {len(deferred)} deferred]"]
    preview = (queued + deferred)[:cap]
    for it in preview:
        source = str(it.get("source") or "composer")
        status = "deferred" if (str(it.get("status")) == "deferred" or it.get("deferred")) else "queued"
        priority = str(it.get("priority") or "normal")
        sender = str(it.get("sender") or "human")
        text = _one_line(str(it.get("text") or ""), PREVIEW_TEXT_LEN)
        lines.append(f"- [{source}/{status}/{priority}/{sender}] {text}")
    remaining = len(queued) + len(deferred) - len(preview)
    if remaining > 0:
        lines.append(f"... and {remaining} more")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Test-isolation reset hook (wired into tests/_isolation.py _SERVER_CACHE_RESETS)
# --------------------------------------------------------------------------


def _reset_queue_triage_state() -> None:
    """Clear the in-memory store and the on-disk file (hermetic test hook)."""
    global _loaded
    with _QUEUE_LOCK:
        _thread_queues.clear()
        _custom_orders.clear()
        _outbox_overlay.clear()
        _loaded = True  # start empty; do not auto-reload stale disk state
        try:
            path = resolve_queue_path()
            if path.exists():
                path.unlink()
        except OSError:
            pass


__all__ = [
    "DEFAULT_QUEUE_PATH",
    "QUEUE_PATH_ENV",
    "MAX_THREAD_QUEUE_ITEMS",
    "MAX_BATCH_CLAIM",
    "MAX_REORDER_IDS",
    "STATUS_RANK",
    "VALID_DELIVERY_MODES",
    "DEFAULT_DELIVERY_MODE",
    "DELIVERY_STATE_LABELS",
    "QueueConflictError",
    "resolve_queue_path",
    "get_boot_id",
    "get_claim_grace_sec",
    "callback_item_id",
    "select_next_ready_callback",
    "pop_ready_callback_batch_before_human",
    "is_interrupt_reserved",
    "peek_next_drain_candidate",
    "reorder_queue",
    "peek_queue",
    "enqueue_message",
    "update_item",
    "batch_claim",
    "has_ready_composer_items",
    "claim_next_for_drain",
    "claim_for_reply",
    "claim_item_by_id",
    "release_claim",
    "release_claim_to_front",
    "transfer_thread_queue",
    "audit_orphaned_items",
    "reconcile_orphaned_items",
    "confirm_delivered",
    "recover_stale_claims",
    "defer_item",
    "cancel_item",
    "build_queue_context_preamble",
    "DEFAULT_OUTBOX_HOLD_STALE_SEC",
    "order_triage_items",
    "project_outbox_records",
    "dismiss_stale_outbox_holds",
    "_outbox_item_id",
    "_reset_queue_triage_state",
]