"""Batched agent-callback delivery & coalescing helpers (wp-06a.81).

Coalesces rapid bursts of agent callbacks (`beta_callback`, `bridge_reply`,
etc.) targeting the same parent thread into ONE structured summary envelope:

    [Batched Agent Updates (N)]

    1. Alpha Beta (harness:...) · beta_callback · done · 12s
       Summary line...

    2. ...

Design rules:
- **stdlib only, never ``import server``.**
- Single callbacks pass through **completely unchanged** (exact message and
  sender preserved so all existing single-callback contracts stay green).
- Bounds both per-item summary length and total envelope length so a large
  burst can never blow up the parent thread's context window.
- Preserves original item list (`batched_items`) and idle-waiter tuples so
  retry/re-queue on `parent_busy` never drops a callback.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Callable

CALLBACK_BATCH_WINDOW_ENV = "WOLFEPACK_CALLBACK_BATCH_WINDOW_SEC"
DEFAULT_BATCH_WINDOW_SEC = 2.5
MAX_BATCH_SIZE = 20
MAX_ITEM_SUMMARY_LEN = 600
MAX_BATCH_ENVELOPE_LEN = 8_000


def get_batch_window_sec(default: float = DEFAULT_BATCH_WINDOW_SEC) -> float:
    """Resolve the rapid-burst coalescing window (seconds) from env or default."""
    raw = os.environ.get(CALLBACK_BATCH_WINDOW_ENV, "").strip()
    if raw:
        try:
            val = float(raw)
            if val >= 0:
                return min(val, 30.0)
        except ValueError:
            pass
    return max(0.0, float(default))


def _clip(text: str, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    if limit <= 3:
        return flat[: max(0, limit)]
    return flat[: limit - 3].rstrip() + "..."


def _extract_field(msg: str, label: str) -> str:
    m = re.search(rf"(?im)^\s*-\s*{re.escape(label)}:\s*(.+?)\s*$", msg)
    return m.group(1).strip() if m else ""


def extract_callback_meta(item: dict) -> dict[str, str]:
    """Extract compact display metadata from a queued callback dict."""
    if not isinstance(item, dict):
        return {
            "agent": "Agent",
            "sender": "beta_callback",
            "status": "",
            "duration": "",
            "summary": _clip(str(item or ""), MAX_ITEM_SUMMARY_LEN),
        }
    msg = str(item.get("message") or "").strip()
    sender = str(item.get("sender") or "beta_callback").strip() or "beta_callback"
    agent = (
        str(item.get("agent") or item.get("label") or "").strip()
        or _extract_field(msg, "Beta")
        or _extract_field(msg, "From")
        or str(item.get("child_id") or "").strip()
        or sender
    )
    status = str(item.get("status") or "").strip() or _extract_field(msg, "Status")
    duration = str(item.get("duration") or "").strip() or _extract_field(msg, "Duration")
    summary = _extract_field(msg, "Summary")
    if not summary:
        # Fallback: strip boilerplate header lines if present, else compact message
        lines = [
            ln.strip()
            for ln in msg.splitlines()
            if ln.strip()
            and not ln.strip().startswith(("[Beta Completed]", "- Beta:", "- Status:", "- Duration:"))
        ]
        summary = " ".join(lines) if lines else msg
    summary = _clip(summary or "(no output captured)", MAX_ITEM_SUMMARY_LEN)
    return {
        "agent": _clip(agent, 120),
        "sender": _clip(sender, 48),
        "status": _clip(status, 40),
        "duration": _clip(duration, 32),
        "summary": summary,
    }


def pop_ready_callback_batch(
    queue_deque: Any,
    select_ready_fn: Callable[..., Any],
    *,
    now: Any = None,
    max_batch: int = MAX_BATCH_SIZE,
) -> list[dict]:
    """Pop all currently ready callbacks (up to ``max_batch``), leaving deferred ones.

    Caller must hold ``srv._PARENT_WAKE_LOCK``.
    """
    if queue_deque is None or not len(queue_deque):
        return []
    cap = max(1, int(max_batch or MAX_BATCH_SIZE))
    batch: list[dict] = []
    while len(batch) < cap and len(queue_deque) > 0:
        before = len(queue_deque)
        item = select_ready_fn(queue_deque, now=now)
        if item is None or len(queue_deque) == before:
            break
        batch.append(item)
    return batch


def format_batched_envelope(
    items: list[dict],
    *,
    max_item_len: int = MAX_ITEM_SUMMARY_LEN,
    max_total_len: int = MAX_BATCH_ENVELOPE_LEN,
) -> str:
    """Format 2+ callback dicts into ONE bounded summary envelope."""
    total = len(items)
    header = f"[Batched Agent Updates ({total})]"
    blocks: list[str] = [header]
    used_len = len(header)
    truncated_count = 0

    for idx, item in enumerate(items, start=1):
        meta = extract_callback_meta(item)
        parts = [meta["agent"]]
        if meta["sender"] and meta["sender"] != meta["agent"]:
            parts.append(f"({meta['sender']})")
        meta_bits = []
        if meta["status"]:
            meta_bits.append(f"status: {meta['status']}")
        if meta["duration"]:
            meta_bits.append(f"duration: {meta['duration']}")
        title = " ".join(parts)
        if meta_bits:
            title += " · " + " · ".join(meta_bits)
        summary = _clip(meta["summary"], max_item_len)
        entry = f"{idx}. {title}\n   {summary}"
        sep = "\n\n"
        projected = used_len + len(sep) + len(entry)
        reserve = 64  # room for truncation footer if needed
        if idx > 1 and projected + reserve > max_total_len:
            truncated_count = total - idx + 1
            break
        blocks.append(entry)
        used_len = projected

    if truncated_count > 0:
        blocks.append(
            f"... (+{truncated_count} more update{'s' if truncated_count != 1 else ''} truncated)"
        )
    text = "\n\n".join(blocks)
    if len(text) > max_total_len:
        text = text[: max(0, max_total_len - 3)].rstrip() + "..."
    return text


def coalesce_callback_batch(
    items: list[dict],
    *,
    max_item_len: int = MAX_ITEM_SUMMARY_LEN,
    max_total_len: int = MAX_BATCH_ENVELOPE_LEN,
) -> dict | None:
    """Return a single unchanged item if len==1, or a coalesced batch envelope if len>=2."""
    clean = [it for it in (items or ()) if it is not None]
    if not clean:
        return None
    if len(clean) == 1:
        single = clean[0]
        if isinstance(single, dict):
            return single
        return {"message": str(single), "sender": "beta_callback"}

    dict_items = [it if isinstance(it, dict) else {"message": str(it), "sender": "beta_callback"} for it in clean]
    senders = {str(it.get("sender") or "beta_callback").strip() or "beta_callback" for it in dict_items}
    eff_sender = next(iter(senders)) if len(senders) == 1 else "beta_callback"
    waiters = []
    for it in dict_items:
        wt = str(it.get("register_idle_waiter_for") or "").strip()
        if wt:
            waiters.append((wt, str(it.get("caller_thread_id") or "").strip()))

    return {
        "parent_id": str(dict_items[0].get("parent_id") or "").strip(),
        "child_id": str(dict_items[0].get("child_id") or "").strip(),
        "sender": eff_sender,
        "message": format_batched_envelope(
            dict_items, max_item_len=max_item_len, max_total_len=max_total_len
        ),
        "batched": True,
        "batched_count": len(dict_items),
        "batched_items": dict_items,
        "register_idle_waiter_list": waiters,
    }


def remaining_burst_delay_sec(
    last_drain_at: float | None,
    *,
    queued_count: int,
    window_sec: float | None = None,
    now_mono: float | None = None,
) -> float:
    """Compute how long (in seconds) to wait before draining to coalesce a rapid burst.

    Returns ``0.0`` when no delay is needed (first single callback with an empty
    recent burst history, or window disabled). When ``queued_count >= 1`` and
    another callback was just delivered within ``window_sec``, returns the
    remaining window so back-to-back callbacks arriving seconds apart coalesce
    into ONE batched wake envelope.
    """
    win = get_batch_window_sec() if window_sec is None else max(0.0, float(window_sec))
    if win <= 0.0 or queued_count <= 0 or last_drain_at is None:
        return 0.0
    now = time.monotonic() if now_mono is None else float(now_mono)
    elapsed = max(0.0, now - float(last_drain_at))
    if elapsed >= win:
        return 0.0
    return max(0.0, win - elapsed)


def dedup_key_for_item(parent_id: str, item: dict) -> tuple[Any, ...]:
    """Stable dedup tuple matching ``server._enqueue_parent_callback``."""
    if not isinstance(item, dict):
        return (parent_id, None, None, None)
    return (
        parent_id,
        item.get("child_id"),
        item.get("turn_seq"),
        item.get("finished_at"),
    )


__all__ = [
    "CALLBACK_BATCH_WINDOW_ENV",
    "DEFAULT_BATCH_WINDOW_SEC",
    "MAX_BATCH_SIZE",
    "MAX_ITEM_SUMMARY_LEN",
    "MAX_BATCH_ENVELOPE_LEN",
    "get_batch_window_sec",
    "extract_callback_meta",
    "pop_ready_callback_batch",
    "format_batched_envelope",
    "coalesce_callback_batch",
    "remaining_burst_delay_sec",
    "dedup_key_for_item",
]
