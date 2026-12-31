"""Per-thread FIFO turn serialization and burst bridge-reply coalescing for agy_cli (wp-4y0.71).

Design rules (CLAUDE.md §22 Monolith Freeze):
- **stdlib only, never ``import server``.**
- Reuses ``codex_turn_queue.CodexTurnQueue`` / ``TurnTicket`` / ``PendingTurn``
  verbatim so zero queue bookkeeping logic is duplicated.
- Pure in-process state; server restarts start clean and ``reset()`` keeps
  hermetic tests isolated.
"""

from __future__ import annotations

import hashlib
import re
import threading
import uuid
from typing import Any, Callable

try:
    import callback_batching
    from codex_turn_queue import CodexTurnQueue, PendingTurn, TurnTicket
except ImportError:  # pragma: no cover - package-relative import fallback
    from . import callback_batching
    from .codex_turn_queue import CodexTurnQueue, PendingTurn, TurnTicket

__all__ = [
    "AgyTurnQueue",
    "PendingTurn",
    "TurnTicket",
    "agy_turn_keys",
    "spawn_agy_turn_serialized",
    "extract_bridge_reply_id",
    "build_bridge_reply_callback_item",
    "should_coalesce_bridge_reply",
]

_BRIDGE_ID_LINE_RE = re.compile(r"(?im)^\s*id:\s*(brg_[A-Za-z0-9_-]+)\s*$")
_BRIDGE_ID_ANY_RE = re.compile(r"\b(brg_[A-Za-z0-9_-]+)\b")
_BRIDGE_SEQ_LOCK = threading.Lock()
_BRIDGE_SEQ_COUNTER = 0


def _default_is_valid_uuid(val: Any) -> bool:
    s = str(val or "").strip()
    if not s or len(s) != 36:
        return False
    try:
        parsed = uuid.UUID(s)
    except (ValueError, AttributeError, TypeError):
        return False
    return str(parsed) == s.lower()


def _next_bridge_seq() -> int:
    global _BRIDGE_SEQ_COUNTER
    with _BRIDGE_SEQ_LOCK:
        _BRIDGE_SEQ_COUNTER += 1
        return _BRIDGE_SEQ_COUNTER


class AgyTurnQueue(CodexTurnQueue):
    """FIFO per-thread serialization of native Antigravity (``agy``) turns."""

    def _launch(self, items):
        for item in items:
            starter = self._runner
            if starter is not None:
                try:
                    starter(item)
                    continue
                except Exception:
                    pass  # fall through: an item is never lost to a bad hook
            try:
                threading.Thread(
                    target=self._run_item,
                    args=(item,),
                    name="agy-turn-%s" % (item.label or "queued"),
                    daemon=True,
                ).start()
            except Exception:
                # Cannot start a thread: run inline so the turn is not lost.
                self._run_item(item)


def agy_turn_keys(
    run_id: Any,
    existing_conversation_id: Any = None,
    *,
    is_valid_uuid: Callable[[Any], bool] | None = None,
) -> tuple[str, ...]:
    """Return exclusive lock keys: ``("harness:<run_id>",)`` plus ``("agy:<uuid>",)`` when valid."""
    validator = is_valid_uuid or _default_is_valid_uuid
    keys = ["harness:%s" % str(run_id or "").strip()]
    cid = str(existing_conversation_id or "").strip().lower()
    if cid and validator(cid):
        keys.append("agy:%s" % cid)
    return tuple(dict.fromkeys(keys))


def spawn_agy_turn_serialized(
    queue: AgyTurnQueue,
    spawn_fn: Callable[..., Any],
    *,
    run_id: Any,
    existing_conversation_id: Any = None,
    resolve_latest_conv_fn: Callable[[], Any] | None = None,
    on_error: Callable[[str, BaseException], None] | None = None,
    is_valid_uuid: Callable[[Any], bool] | None = None,
    call_args: tuple[Any, ...] = (),
    call_kwargs: dict[str, Any] | None = None,
) -> Any:
    """Serialize ``spawn_fn`` per thread/conversation key tuple in FIFO order.

    Acquires ``keys`` atomically via ``queue.try_acquire(keys)``. When free,
    invokes ``spawn_fn(*call_args, **call_kwargs, _turn_ticket=ticket)`` and
    releases immediately if ``spawn_fn`` raises or returns without setting
    ``ticket.transferred = True``. When busy, queues deferred work in FIFO
    order; if ``existing_conversation_id`` was absent when queued, calls
    ``resolve_latest_conv_fn()`` when the turn wakes so Turn 2 resumes the
    conversation established by Turn 1.
    """
    validator = is_valid_uuid or _default_is_valid_uuid
    kw = dict(call_kwargs or {})
    eff_conv = (
        existing_conversation_id
        if existing_conversation_id is not None
        else kw.get("existing_conversation_id")
    )
    keys = agy_turn_keys(run_id, eff_conv, is_valid_uuid=validator)
    label = "harness:%s" % str(run_id or "").strip()

    ticket = queue.try_acquire(keys)
    if ticket is None:
        def _deferred_work(tk: TurnTicket) -> None:
            run_kw = dict(kw)
            if not (eff_conv and validator(eff_conv)) and callable(resolve_latest_conv_fn):
                try:
                    fresh = resolve_latest_conv_fn()
                except Exception:
                    fresh = None
                if fresh and validator(fresh):
                    run_kw["existing_conversation_id"] = str(fresh).strip()
            spawn_fn(*call_args, **run_kw, _turn_ticket=tk)
            if not tk.transferred:
                queue.release(tk)

        return queue.defer(
            keys,
            _deferred_work,
            label=label,
            on_error=on_error,
        )

    try:
        result = spawn_fn(*call_args, **kw, _turn_ticket=ticket)
    except BaseException:
        queue.release(ticket)
        raise
    if not ticket.transferred:
        queue.release(ticket)
    return result


def extract_bridge_reply_id(message_text: Any) -> str:
    """Extract a ``brg_...`` memo identifier from a formatted bridge reply header line."""
    text = str(message_text or "")
    m = _BRIDGE_ID_LINE_RE.search(text)
    if m:
        return m.group(1)
    return ""


def build_bridge_reply_callback_item(
    target_tid: str,
    message_text: str,
    *,
    sender: str = "bridge_reply",
    sender_meta: dict | None = None,
    finished_at: str = "",
    seq: int = 0,
) -> dict[str, Any]:
    """Build a collision-free callback-queue item for a bridge reply burst.

    Uses the extracted ``brg_...`` id when present, or a deterministic sha256
    prefix paired with a monotonic sequence number so rapid distinct replies
    arriving in the same second never collide on ``_PARENT_WAKE_QUEUED_KEYS``.
    """
    text = str(message_text or "")
    brg_id = extract_bridge_reply_id(text)
    if brg_id:
        child_id = brg_id
    else:
        digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:10]
        eff_seq = int(seq) if seq and int(seq) > 0 else _next_bridge_seq()
        child_id = f"brg_{digest}_{eff_seq}"
    return {
        "parent_id": str(target_tid or "").strip(),
        "child_id": child_id,
        "turn_seq": 0,
        "finished_at": str(finished_at or ""),
        "sender": str(sender or "bridge_reply").strip() or "bridge_reply",
        "sender_meta": sender_meta,
        "message": text,
    }


def should_coalesce_bridge_reply(
    is_bridge_reply: bool,
    *,
    is_busy: bool,
    last_drain_at: float | None = None,
    now_mono: float | None = None,
    window_sec: float | None = None,
) -> bool:
    """Return True when a bridge reply should enter the callback coalescing queue."""
    if not is_bridge_reply:
        return False
    if is_busy:
        return True
    return (
        callback_batching.remaining_burst_delay_sec(
            last_drain_at,
            queued_count=1,
            window_sec=window_sec,
            now_mono=now_mono,
        )
        > 0.0
    )
