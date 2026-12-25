"""Den Lead post-Pulse resume & #den inbox auto-wake reliability (wp-bl9.13).

Reliability cover for retro incident ``brg_e498f76092``: a 2:01 AM PT
cross-project inbox memo to ``#den`` sat unread until a human nudged the Den
Lead at 3 AM. Two gaps caused it:

1. An ``inbox`` memo never wakes its target (``bridge.py``: "An inbox memo is
   async by design: it never wakes or boots the target Alpha"), so a
   high/urgent memo to ``#den`` waited for the Den Lead seat to happen to look
   at its inbox.
2. After a Pulse checkpoint restart an offline Den Lead seat cannot be woken
   through the parent-callback queue (delivery returns ``parent_missing``), so
   boot auto-resume exhausted its retries and the seat never came back —
   unlike ``dispatch`` mode, which boots an offline Den Lead seat carrying the
   envelope as its first turn.

What this module adds (stdlib only, no new HTTP surface, no server.py logic):

* :func:`maybe_wake_den_inbox_memo` — thin hook from
  ``server._post_project_bridge_inbox``: a ``high``/``urgent`` inbox memo to
  ``#den`` wakes the live Den Lead seat with a compact envelope, or boots a
  fresh seat carrying it. Every other project/mode/priority is untouched and
  stays async by design.
* :func:`sweep and digest carry INBOX-MODE memos only (F1): a ``dispatch``
  memo already rode its own creation-time live wake, so re-sweeping or
  re-digesting one would duplicate that turn.
* :func:`sweep_den_inbox` — a ~60s daemon sweep batches the remaining unread
  ``#den`` inbox-mode memos (low/normal included) into ONE turn, oldest first
  across the whole store (F6), skipping Pulse pause phases, a draining server
  and a busy seat.
* :func:`resume_den_lead_seat_if_offline` — Pulse boot-resume fallback (wired
  into ``pulse.run_boot_auto_resume``): when the manifest lists a ``den_lead``
  seat that is offline at boot, a fresh seat is launched carrying the resume
  message plus a digest of unread memos. The launch path supplies the
  canonical bootstrap context (``inject_pulse_resume_bootstrap_context`` is
  existing-seat-only, so it is deliberately not used here).
* A durable wake ledger (``den-inbox-wakes.json``) is the dedup authority:
  woken memos are never re-woken, failures retry on a backoff schedule via
  the sweeper, and permanent config failures exhaust after
  ``MAX_WAKE_ATTEMPTS``. The ledger survives restarts, so a Pulse cycle
  cannot double-wake. Delivery and the ledger write are not atomic with the
  turn itself, so the honest guarantee is AT-LEAST-ONCE wake with durable
  dedup: a crash between a delivered turn and its ledger save can replay the
  memo once on the next sweep. Exactly-once turn acceptance belongs to
  wp-bl9.7's receipt leg, not to this module.

Coordination boundaries (kept deliberately narrow):

* wp-bl9.7 (transport acceptance receipts) owns the delivery-confirmation
  leg; this module records wake *attempts*, not receipt of the turn.
* wp-bl9.6 (drain/retirement): live-seat resolution goes through
  ``server._find_live_den_lead_seat``, which already excludes archived/dead/
  rotated-superseded seats.
* Permission boundaries are untouched: bridge endpoints keep their Bearer
  auth (the hook runs inside the already-authenticated handler),
  ``/api/den-lead/launch`` stays human-only, and the internal
  ``_boot_den_lead_seat`` call follows the established alpha-triggered
  dispatch precedent (``server._post_project_bridge_dispatch`` /
  ``restart_drain``). Routing gates (``blocked`` / ``requires_confirmation``)
  inside ``_deliver_bridge_message_to_thread`` still apply — never a paid
  fallback bypass.

Env kill-switch: ``WOLFEDEN_DISABLE_DEN_INBOX_WAKE`` (1/true/yes/on).
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import tempfile
import threading
import time

import bridge as _bridge
import projects as _projects

#: Durable wake ledger default location (mirrors ``bridge.BRIDGE_LOG_PATH``).
LEDGER_PATH = pathlib.Path.home() / ".wolfepack" / "den-inbox-wakes.json"
_DEFAULT_LEDGER_PATH = LEDGER_PATH

LEDGER_SCHEMA_VERSION = 1
DISABLE_ENV_VAR = "WOLFEDEN_DISABLE_DEN_INBOX_WAKE"

#: Inbox memos at these priorities wake the Den Lead seat immediately at
#: creation (HTTP hook). Everything else rides the ~60s sweeper.
IMMEDIATE_WAKE_PRIORITIES = frozenset({"high", "urgent"})

#: Mirrors ``ready_queue_watcher.PULSE_PAUSE_PHASES`` — the sweeper and the
#: immediate hook never wake during a checkpoint drain window.
PULSE_PAUSE_PHASES = frozenset({"wind_down", "lock_drain", "restarting"})

#: Backoff schedule keyed by failure count (1-indexed): after the Nth failed
#: wake the next retry is ``RETRY_BACKOFF_SEC[N-1]`` seconds away. The Nth
#: failure itself exhausts the memo (no further auto-wake).
MAX_WAKE_ATTEMPTS = 5
RETRY_BACKOFF_SEC = (60.0, 120.0, 300.0, 600.0)

#: Ledger cap (mirrors ``bridge.MAX_INBOX_MESSAGES``); oldest woken entries
#: are evicted first.
MAX_LEDGER_ENTRIES = 500

#: One sweeper turn carries at most this many memos; the rest ride later turns.
MAX_MEMOS_PER_TURN = 10

#: Sweeper cadence (seconds). Boot auto-resume covers the Den Lead at startup;
#: the sweep is the backstop for memos that arrive while it is offline/busy.
SWEEP_INTERVAL_SEC = 60.0

#: Serializes every wake action (immediate, sweep, pulse-boot resume) so
#: concurrent memos produce ONE boot/turn. The guard is held until the wake
#: outcome is durably saved (F3), so the only replay window left is a crash
#: mid-wake — at-least-once, see the module docstring.
_WAKE_LOCK = threading.RLock()
_WAKE_IN_FLIGHT = {"active": False}


def is_wake_disabled_by_env() -> bool:
    """Return True when the Den inbox wake is disabled via env var."""
    val = str(os.environ.get(DISABLE_ENV_VAR) or "").strip().lower()
    return val in ("1", "true", "yes", "on")


def _utc_iso(epoch: float | None) -> str:
    ts = float(epoch if epoch is not None else time.time())
    dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resolve_ledger_path(ledger_path=None, projects_dir=None) -> pathlib.Path:
    """Resolve the ledger path: explicit arg > env > module global > hermetic guard."""
    if ledger_path is not None:
        return pathlib.Path(ledger_path).expanduser()
    override = os.environ.get("WOLFEPACK_DEN_INBOX_WAKE_PATH", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    if pathlib.Path(LEDGER_PATH) != pathlib.Path(_DEFAULT_LEDGER_PATH):
        return pathlib.Path(LEDGER_PATH)
    # Hermetic-test guard: a caller that only patched ``projects.PROJECTS_DIR``
    # must not write into the real home ledger (same pattern as
    # ``bridge._resolve_bridge_log_path``).
    try:
        resolved_pdir = pathlib.Path(_projects._resolve_projects_dir(projects_dir))
        if resolved_pdir.resolve() != pathlib.Path(_projects._DEFAULT_PROJECTS_DIR).resolve():
            return resolved_pdir.parent / LEDGER_PATH.name
    except (OSError, RuntimeError, ValueError):
        pass
    return pathlib.Path(LEDGER_PATH)


# ---------------------------------------------------------------------------
# Ledger (durable dedup authority)
# ---------------------------------------------------------------------------


def _load_ledger_unlocked(ledger_path=None, projects_dir=None) -> dict:
    """Read the wake ledger; tolerate a missing/corrupt file as a fresh one."""
    target = _resolve_ledger_path(ledger_path, projects_dir)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {"version": LEDGER_SCHEMA_VERSION, "entries": {}}
    entries = raw.get("entries") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        entries = {}
    clean: dict = {}
    for key, value in entries.items():
        if isinstance(key, str) and key.strip() and isinstance(value, dict):
            clean[key.strip()] = value
    return {"version": LEDGER_SCHEMA_VERSION, "entries": clean}


def _evict_ledger_entries(entries: dict) -> dict:
    """Trim to ``MAX_LEDGER_ENTRIES``: oldest woken first, then oldest overall."""
    if len(entries) <= MAX_LEDGER_ENTRIES:
        return dict(entries)
    kept = dict(entries)

    def _age(key: str) -> float:
        value = kept.get(key) or {}
        try:
            return float(value.get("updated_epoch") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    while len(kept) > MAX_LEDGER_ENTRIES:
        candidates = [k for k, v in kept.items() if str(v.get("state") or "") == "woken"]
        if not candidates:
            candidates = list(kept.keys())
        victim = min(candidates, key=_age)
        kept.pop(victim, None)
    return kept


def _save_ledger_unlocked(ledger: dict, ledger_path=None, projects_dir=None) -> None:
    """Atomically write the ledger (mkstemp + os.replace, LF, UTF-8)."""
    target = _resolve_ledger_path(ledger_path, projects_dir)
    data = {
        "version": LEDGER_SCHEMA_VERSION,
        "entries": _evict_ledger_entries(ledger.get("entries") or {}),
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _ledger_entry(ledger: dict, bridge_id: str) -> dict:
    entries = (ledger or {}).get("entries")
    if not isinstance(entries, dict):
        return {}
    value = entries.get(str(bridge_id or "").strip())
    return value if isinstance(value, dict) else {}


def _set_entry_unlocked(
    ledger: dict,
    bridge_id: str,
    *,
    state: str,
    attempts: int,
    seat_tid: str = "",
    source: str = "",
    error: str = "",
    next_retry_epoch: float | None = None,
    now_epoch: float | None = None,
) -> dict:
    entries = ledger.setdefault("entries", {})
    if not isinstance(entries, dict):
        entries = {}
        ledger["entries"] = entries
    prev = _ledger_entry(ledger, bridge_id)
    epoch = float(now_epoch if now_epoch is not None else time.time())
    entry = {
        "state": str(state or ""),
        "attempts": max(0, int(attempts)),
        "seat_tid": str(seat_tid or prev.get("seat_tid") or ""),
        "source": str(source or prev.get("source") or ""),
        "last_error": str(error or "")[:300],
        "next_retry_epoch": float(next_retry_epoch) if next_retry_epoch is not None else 0.0,
        "updated_at": _utc_iso(epoch),
        "updated_epoch": epoch,
    }
    entries[str(bridge_id).strip()] = entry
    return entry


def _record_outcome_unlocked(
    ledger: dict,
    bridge_ids: list,
    *,
    ok: bool,
    seat_tid: str,
    source: str,
    error: str,
    now_epoch: float,
) -> str:
    """Mark each memo woken, or bump attempts into pending/exhausted with backoff."""
    final_state = "woken" if ok else "pending"
    for bid in bridge_ids:
        bid = str(bid or "").strip()
        if not bid:
            continue
        prev = _ledger_entry(ledger, bid)
        if ok:
            _set_entry_unlocked(
                ledger, bid,
                state="woken",
                attempts=int(prev.get("attempts") or 0) + 1,
                seat_tid=seat_tid,
                source=source,
                now_epoch=now_epoch,
            )
            continue
        attempts = int(prev.get("attempts") or 0) + 1
        if attempts >= MAX_WAKE_ATTEMPTS:
            final_state = "exhausted"
            _set_entry_unlocked(
                ledger, bid,
                state="exhausted",
                attempts=attempts,
                seat_tid=seat_tid,
                source=source,
                error=error,
                now_epoch=now_epoch,
            )
            continue
        backoff = RETRY_BACKOFF_SEC[min(attempts - 1, len(RETRY_BACKOFF_SEC) - 1)]
        _set_entry_unlocked(
            ledger, bid,
            state="pending",
            attempts=attempts,
            seat_tid=seat_tid,
            source=source,
            error=error,
            next_retry_epoch=now_epoch + backoff,
            now_epoch=now_epoch,
        )
    return final_state


# ---------------------------------------------------------------------------
# Server-state probes (all best effort; a probe failure never blocks a wake)
# ---------------------------------------------------------------------------


def _is_draining(srv) -> bool:
    try:
        if bool(getattr(srv, "_RESTART_IN_PROGRESS", False)):
            return True
        rd = getattr(srv, "_restart_drain", None)
        if rd is not None and hasattr(rd, "is_draining"):
            return bool(rd.is_draining())
    except Exception:
        pass
    return False


def _pulse_phase(srv) -> str:
    try:
        getter = getattr(srv, "_get_pulse_service", None)
        if not callable(getter):
            return ""
        svc = getter()
        status_fn = getattr(svc, "get_status", None)
        if not callable(status_fn):
            return ""
        snapshot = status_fn(include_active_count=False)
        if isinstance(snapshot, dict):
            return str(snapshot.get("phase") or "").strip().lower()
    except Exception:
        pass
    return ""


def _server_skip_reason(srv) -> str:
    """``""`` when a wake may proceed, else the deferral reason."""
    if srv is None:
        return "no_server"
    if bool(getattr(srv, "DEMO_MODE", False)):
        return "demo_mode"
    if is_wake_disabled_by_env():
        return "disabled_by_env"
    if _is_draining(srv):
        return "draining"
    phase = _pulse_phase(srv)
    if phase in PULSE_PAUSE_PHASES:
        return "pulse_%s" % phase
    return ""


def _den_lead_configured() -> bool:
    try:
        dl = _projects.load_den_lead()
    except Exception:
        return False
    return bool(str(dl.get("alpha_handle") or "").strip())


def _is_inbox_memo(rec) -> bool:
    """True for ``inbox``-mode records only (F1).

    ``dispatch`` memos are delivered at creation by their own live-wake path;
    re-sweeping or re-digesting one would duplicate that turn.
    """
    return isinstance(rec, dict) and str(rec.get("mode") or "").strip().lower() == "inbox"


# ---------------------------------------------------------------------------
# Envelope formatting
# ---------------------------------------------------------------------------


def _sender_label(record: dict) -> str:
    handle = str(record.get("from_alpha_handle") or "").strip()
    name = str(record.get("from_project_name") or record.get("from_project_id") or "").strip()
    alpha_name = str(record.get("from_alpha_name") or "").strip()
    sender = name
    if handle and alpha_name and alpha_name.lower() != handle.lower():
        sender = "%s (%s @%s)" % (sender, alpha_name, handle)
    elif handle:
        sender = "%s (@%s)" % (sender, handle)
    return sender or "unknown"


def format_inbox_memo_envelope(record: dict) -> str:
    """Compact live-wake envelope for ONE ``#den`` inbox memo (immediate path)."""
    bid = str(record.get("id") or "").strip()
    lines = [
        "[Cross-Project Bridge Inbox | #den]",
        "id: %s" % bid,
        "from: %s" % _sender_label(record),
        "kind: %s | priority: %s" % (record.get("kind") or "fyi", record.get("priority") or "normal"),
        "subject: %s" % (record.get("subject") or ""),
        "body: %s" % (record.get("body") or ""),
        "reply: POST /api/projects/%s/bridge/%s/reply" % (record.get("to_project_id") or _bridge.DEN_PROJECT_ID, bid),
        "Note: delivered by Den Inbox Wake (wp-bl9.13). Act or acknowledge "
        "asynchronously via the endpoint above; do not loop-dispatch back to the sender.",
    ]
    return "\n".join(lines)


def format_inbox_memos_envelope(memos: list) -> str:
    """One batched envelope listing several unread ``#den`` memos (sweeper path).

    Every memo rides a single turn, so batching N memos never produces N wakes.
    """
    lines = [
        "[Cross-Project Bridge Inbox Sweep | #den | wp-bl9.13]",
        "Delivered by the Den Inbox Wake sweeper: %d unread memo(s), oldest first. "
        "Each memo is listed once — act or acknowledge via its reply endpoint; "
        "do not loop-dispatch." % len(memos),
    ]
    for record in memos:
        bid = str(record.get("id") or "").strip()
        lines += [
            "",
            "- id: %s" % bid,
            "  from: %s" % _sender_label(record),
            "  kind: %s | priority: %s" % (record.get("kind") or "fyi", record.get("priority") or "normal"),
            "  subject: %s" % (record.get("subject") or ""),
            "  body: %s" % (record.get("body") or ""),
            "  reply: POST /api/projects/%s/bridge/%s/reply"
            % (record.get("to_project_id") or _bridge.DEN_PROJECT_ID, bid),
        ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Wake core
# ---------------------------------------------------------------------------


def _resolve_seat(srv):
    """``(live_session_or_None, seat_status)`` for the configured Den Lead seat.

    ``seat_status`` is ``"running"``/``"idle"`` for a resolved live seat,
    ``"offline"`` only when the configured seat is verifiably down, and
    ``"unknown"`` when the probe itself failed (F2). Callers must treat
    ``unknown`` as "do not act" — never as offline, never as a boot trigger.
    """
    try:
        dl = _projects.load_den_lead()
        live_sess, seat_status = srv._find_live_den_lead_seat(dl)
        return (live_sess if isinstance(live_sess, dict) else None), str(seat_status or "")
    except Exception:
        return None, "unknown"


def _wake_memo_batch(srv, memos: list):
    """Deliver one batch to the live Den Lead seat, or boot an offline one.

    Returns ``(ok, thread_id, error)``. ``error`` of ``"seat_busy"`` or
    ``"seat_resolution_unknown"`` is a DEFERRAL: the caller must not consume a
    ledger attempt (the sweeper retries within a cycle).
    """
    if not memos:
        return False, "", "empty_batch"
    dl = _projects.load_den_lead()
    if len(memos) == 1:
        envelope = format_inbox_memo_envelope(memos[0])
    else:
        envelope = format_inbox_memos_envelope(memos)
    live_sess, seat_status = _resolve_seat(srv)
    if live_sess is not None:
        tid = str(live_sess.get("id") or "").strip()
        if not tid:
            return False, "", "seat_missing_id"
        try:
            busy_fn = getattr(srv, "_is_session_busy", None)
            if callable(busy_fn) and bool(busy_fn(tid)):
                return False, tid, "seat_busy"
        except Exception:
            # F4: the busy probe itself failed — defer rather than deliver into
            # a possibly mid-turn seat (a duplicate send can double-spawn,
            # wp-fat.3). The sweeper retries within one cycle.
            return False, tid, "seat_busy"
        try:
            delivered, err = srv._deliver_bridge_message_to_thread(tid, envelope, is_bridge_reply=False)
        except Exception as exc:
            return False, tid, "delivery_raised: %s" % exc
        return bool(delivered), tid, str(err or "")
    if seat_status != "offline":
        # F2: probe error / ambiguous state — never boot on it (a duplicate
        # seat is worse than one deferred sweep).
        return False, "", "seat_resolution_unknown"
    # Offline: boot a fresh seat carrying the envelope (dispatch-mode precedent).
    try:
        boot_status, boot_resp = srv._boot_den_lead_seat(dl, prompt_text=envelope, payload={})
    except Exception as exc:
        return False, "", "boot_raised: %s" % exc
    if int(boot_status or 0) != 202:
        return False, "", "boot_failed_%s: %s" % (
            boot_status, str((boot_resp or {}).get("error") or ""),
        )
    new_tid = str((boot_resp or {}).get("id") or (boot_resp or {}).get("thread_id") or "")
    return True, new_tid, ""


def maybe_wake_den_inbox_memo(srv, rec: dict, *, ledger_path=None, projects_dir=None, now=None) -> dict:
    """Durable wake hook for ONE freshly created bridge record.

    Called by ``server._post_project_bridge_inbox`` after the record is
    persisted. Only ``#den`` ``inbox`` memos at ``high``/``urgent`` priority
    wake here; everything else returns without touching the ledger (the
    sweeper owns it). An unconfigured Den Lead (F5) defers ledger-clean so the
    memo wakes on the first sweep after one is configured. Never raises.
    """
    report = {"attempted": False, "reason": "", "bridge_id": "", "state": "", "thread_id": ""}
    try:
        if not isinstance(rec, dict):
            report["reason"] = "invalid_record"
            return report
        bid = str(rec.get("id") or "").strip()
        report["bridge_id"] = bid
        if str(rec.get("to_project_id") or "").strip() != _bridge.DEN_PROJECT_ID:
            report["reason"] = "not_den_target"
            return report
        if str(rec.get("mode") or "").strip() != "inbox":
            report["reason"] = "not_inbox_mode"
            return report
        priority = str(rec.get("priority") or "normal").strip().lower()
        if priority not in IMMEDIATE_WAKE_PRIORITIES:
            report["reason"] = "priority_deferred_to_sweep"
            return report
        skip = _server_skip_reason(srv)
        if skip:
            report["reason"] = skip
            return report
        if not _den_lead_configured():
            # F5: nothing to wake. Stay ledger-clean so the memo rides the
            # first sweep after a Den Lead is configured.
            report["reason"] = "den_unconfigured"
            return report
        if not bid:
            report["reason"] = "missing_bridge_id"
            return report
        ts = float(now if now is not None else time.time())
        with _WAKE_LOCK:
            ledger = _load_ledger_unlocked(ledger_path, projects_dir)
            entry = _ledger_entry(ledger, bid)
            state = str(entry.get("state") or "")
            if state == "woken":
                report.update(reason="already_woken", state=state)
                return report
            if state == "exhausted":
                report.update(reason="exhausted", state=state)
                return report
            if state == "pending" and float(entry.get("next_retry_epoch") or 0.0) > ts:
                report.update(reason="retry_scheduled", state=state)
                return report
            if _WAKE_IN_FLIGHT["active"]:
                report["reason"] = "wake_in_flight"
                return report
            _WAKE_IN_FLIGHT["active"] = True
        try:
            ok, tid, err = _wake_memo_batch(srv, [rec])
            # F3: the outcome is durably saved WHILE the in-flight guard is
            # still held, so a concurrent caller can neither start a second
            # wake nor slip past a stale ledger read. The only replay window
            # left is a crash mid-wake (at-least-once, module docstring).
            if err in ("seat_busy", "seat_resolution_unknown"):
                # Deferral, not a failed attempt: the sweeper retries in a cycle.
                report["thread_id"] = tid
                report["reason"] = "seat_busy_deferred" if err == "seat_busy" else err
                return report
            with _WAKE_LOCK:
                ledger = _load_ledger_unlocked(ledger_path, projects_dir)
                final_state = _record_outcome_unlocked(
                    ledger, [bid],
                    ok=ok, seat_tid=tid, source="immediate", error=err, now_epoch=ts,
                )
                _save_ledger_unlocked(ledger, ledger_path, projects_dir)
        finally:
            with _WAKE_LOCK:
                _WAKE_IN_FLIGHT["active"] = False
        report["attempted"] = True
        report["state"] = final_state
        report["thread_id"] = tid
        report["reason"] = "" if ok else (err or "wake_failed")
        return report
    except Exception as exc:
        report["reason"] = "internal_error: %s" % exc
        return report


def sweep_den_inbox(srv, *, ledger_path=None, projects_dir=None, now=None, limit=None) -> dict:
    """Batch-wake unread ``#den`` INBOX-MODE memos that have no durable wake yet.

    One turn carries at most ``limit`` (default ``MAX_MEMOS_PER_TURN``) memos,
    oldest first across the WHOLE store (F6: the read window covers
    ``MAX_INBOX_MESSAGES`` so an old backlog is never starved by newer memos).
    ``dispatch`` memos never ride a sweep (F1). Skips Pulse pause phases, a
    draining server, an unconfigured Den Lead and a busy seat. Never raises.
    """
    report = {"ran": False, "reason": "", "woken": [], "deferred": [], "errors": []}
    try:
        skip = _server_skip_reason(srv)
        if skip:
            report["reason"] = skip
            return report
        if not _den_lead_configured():
            report["reason"] = "den_unconfigured"
            return report
        try:
            unread = _bridge.list_inbox(
                _bridge.DEN_PROJECT_ID, status="unread",
                limit=_bridge.MAX_INBOX_MESSAGES, projects_dir=projects_dir,
            )
        except Exception as exc:
            report["errors"].append("inbox_read_failed: %s" % exc)
            return report
        if not unread:
            report["ran"] = True
            report["reason"] = "nothing_unread"
            return report
        # F1: dispatch-mode memos were delivered at creation by their own
        # live-wake path; re-sweeping one would duplicate that turn.
        inbox_memos = [m for m in unread if _is_inbox_memo(m)]
        if not inbox_memos:
            report["ran"] = True
            report["reason"] = "no_inbox_mode_memos"
            return report
        oldest_first = list(reversed(inbox_memos))
        ts = float(now if now is not None else time.time())
        cap = max(1, int(limit if limit is not None else MAX_MEMOS_PER_TURN))
        with _WAKE_LOCK:
            ledger = _load_ledger_unlocked(ledger_path, projects_dir)
        batch = []
        for memo in oldest_first:
            bid = str(memo.get("id") or "").strip()
            if not bid:
                continue
            entry = _ledger_entry(ledger, bid)
            state = str(entry.get("state") or "")
            if state in ("woken", "exhausted"):
                continue
            if state == "pending" and float(entry.get("next_retry_epoch") or 0.0) > ts:
                continue
            batch.append(memo)
            if len(batch) >= cap:
                break
        if not batch:
            report["ran"] = True
            report["reason"] = "all_ledgered"
            return report
        ids = [str(m.get("id") or "").strip() for m in batch]
        ids = [bid for bid in ids if bid]
        with _WAKE_LOCK:
            if _WAKE_IN_FLIGHT["active"]:
                report["reason"] = "wake_in_flight"
                return report
            _WAKE_IN_FLIGHT["active"] = True
        try:
            ok, tid, err = _wake_memo_batch(srv, batch)
            # F3: record the outcome while the in-flight guard is still held
            # (same race the immediate path closes); deferrals write nothing.
            if err in ("seat_busy", "seat_resolution_unknown"):
                report["ran"] = True
                report["reason"] = err
                report["deferred"] = list(ids)
                return report
            with _WAKE_LOCK:
                ledger = _load_ledger_unlocked(ledger_path, projects_dir)
                final_state = _record_outcome_unlocked(
                    ledger, ids,
                    ok=ok, seat_tid=tid, source="sweep", error=err, now_epoch=ts,
                )
                _save_ledger_unlocked(ledger, ledger_path, projects_dir)
        finally:
            with _WAKE_LOCK:
                _WAKE_IN_FLIGHT["active"] = False
        report["ran"] = True
        if ok:
            report["woken"] = ids
            report["reason"] = "woken"
        else:
            report["errors"].append(err or "wake_failed")
            report["reason"] = "wake_%s" % final_state
        report["thread_id"] = tid
        return report
    except Exception as exc:
        report["errors"].append("internal_error: %s" % exc)
        report["reason"] = "internal_error"
        return report


# ---------------------------------------------------------------------------
# Pulse boot-resume fallback (offline Den Lead seat)
# ---------------------------------------------------------------------------


def _unread_inbox_snapshot() -> list:
    """One consistent oldest-first snapshot of unread ``#den`` INBOX-mode memos.

    F1: ``dispatch`` memos are excluded (they already rode their own
    creation-time wake). F6: the read window covers the whole store
    (``MAX_INBOX_MESSAGES``), so the OLDEST unread memos lead the snapshot
    even when a larger backlog starves the digest cap; callers slice the
    oldest-first list to what fits one turn.
    """
    try:
        unread = _bridge.list_inbox(
            _bridge.DEN_PROJECT_ID, status="unread", limit=_bridge.MAX_INBOX_MESSAGES,
        )
    except Exception:
        return []
    inbox_memos = [m for m in unread if _is_inbox_memo(m)]
    return list(reversed(inbox_memos))  # oldest first


def _unread_memo_digest_lines(unread: list) -> list:
    """Compact ``- [id | priority | from] subject`` lines in the GIVEN order
    (callers pass the oldest-first snapshot, F6)."""
    lines = []
    for memo in list(unread or []):
        lines.append("- [%s | %s | from %s] %s" % (
            memo.get("id") or "?",
            memo.get("priority") or "normal",
            _sender_label(memo),
            memo.get("subject") or "",
        ))
    return lines


def format_pulse_boot_resume_message(srv, entry: dict, manifest: dict, unread: list | None = None) -> str:
    """Resume message for a freshly booted Den Lead seat (mirrors the
    ``[Pulse Auto-Resume]`` header ``server._wake_pulse_auto_resume_thread``
    renders for live seats). The launch path injects the canonical bootstrap;
    unread memos ride as a digest so the boot turn surfaces them exactly once.

    ``unread`` lets the caller pass one consistent inbox snapshot (the same
    list the ledger is marked from afterwards) instead of re-reading here.
    """
    window = str(manifest.get("pulse_window") or manifest.get("saved_at") or "recent")
    drift = int(manifest.get("drift_commits") or 0)
    source = str(manifest.get("source") or "pulse").strip().lower()
    if source == "pulse":
        header = "[Pulse Auto-Resume | window: %s | drift: %d]" % (window, drift)
        detail = "WolfeDen completed its scheduled Pulse checkpoint restart and is back online on the latest HEAD."
    else:
        reason = str(manifest.get("reason") or "Graceful server restart").strip()
        header = "[Pulse Auto-Resume | source: %s | saved_at: %s]" % (source or "api", window)
        detail = "WolfeDen completed a server restart (%s) and is back online." % reason
    lines = [
        header,
        detail,
        "The Den Lead seat was offline at restart, so a fresh seat was booted to "
        "resume cross-project coordination (wp-bl9.13).",
        "Project: Den Lead. Resume any paused work, check `bd ready --json` / "
        "unread inbox, and continue cleanly.",
    ]
    if unread is None:
        unread = _unread_inbox_snapshot()[:MAX_MEMOS_PER_TURN]
    digest = _unread_memo_digest_lines(unread)
    if digest:
        lines.append("")
        lines.append("Unread #den inbox memos at restart:")
        lines.extend(digest)
        lines.append(_bridge.format_unread_inbox_hint(_bridge.DEN_PROJECT_ID, len(digest)))
    return "\n".join(lines)


def resume_den_lead_seat_if_offline(srv, entry: dict, manifest: dict | None = None) -> bool:
    """Pulse boot-resume fallback for an offline Den Lead seat. True when booted.

    Called from ``pulse.run_boot_auto_resume`` for ``role == "den_lead"``
    entries BEFORE the normal wake dispatch: a dead session id cannot be woken
    through the parent-callback queue, so a fresh seat is launched carrying the
    resume message. A live seat returns False and the normal queue wake handles
    it. Never raises.
    """
    try:
        if not isinstance(entry, dict):
            return False
        skip = _server_skip_reason(srv)
        if skip:
            return False
        if not _den_lead_configured():
            return False
        live_sess, seat_status = _resolve_seat(srv)
        if live_sess is not None:
            return False  # normal parent-callback wake handles a live seat
        if seat_status != "offline":
            return False  # F2: never boot on a probe error / ambiguous state
        with _WAKE_LOCK:
            if _WAKE_IN_FLIGHT["active"]:
                return False
            _WAKE_IN_FLIGHT["active"] = True
        try:
            # ONE inbox snapshot feeds both the boot digest and the ledger
            # marking, so a memo created mid-boot is never marked woken
            # without having been digested (it stays un-ledgered and the
            # sweeper delivers it to the now-live seat instead). Oldest-first
            # and inbox-mode only (F1/F6); a backlog beyond the digest cap
            # rides the next sweep turns.
            unread = _unread_inbox_snapshot()[:MAX_MEMOS_PER_TURN]
            msg = format_pulse_boot_resume_message(
                srv, entry, manifest if isinstance(manifest, dict) else {}, unread=unread,
            )
            dl = _projects.load_den_lead()
            try:
                boot_status, boot_resp = srv._boot_den_lead_seat(dl, prompt_text=msg, payload={})
            except Exception:
                return False
            if int(boot_status or 0) != 202:
                return False
            new_tid = str((boot_resp or {}).get("id") or (boot_resp or {}).get("thread_id") or "")
            # The boot digest surfaces the digested memos; ledger exactly those
            # so the sweeper does not re-deliver them in a second turn. A crash
            # mid-boot can still replay a digested memo once (at-least-once,
            # module docstring) — wp-bl9.7's receipt leg owns exactly-once ack.
            unread_ids = [str(m.get("id") or "").strip() for m in unread if isinstance(m, dict)]
            unread_ids = [bid for bid in unread_ids if bid]
            if unread_ids:
                with _WAKE_LOCK:
                    ledger = _load_ledger_unlocked()
                    _record_outcome_unlocked(
                        ledger, unread_ids,
                        ok=True, seat_tid=new_tid, source="pulse_boot", error="",
                        now_epoch=time.time(),
                    )
                    _save_ledger_unlocked(ledger)
            return True
        finally:
            with _WAKE_LOCK:
                _WAKE_IN_FLIGHT["active"] = False
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Daemon loop
# ---------------------------------------------------------------------------


def run_sweeper_loop(srv, *, interval: float | None = None, stop_event=None, shutdown_event=None) -> None:
    """Background sweep loop; respects the server's loop-stop/shutdown events."""
    step = float(interval if interval is not None else SWEEP_INTERVAL_SEC)
    stop = stop_event if stop_event is not None else getattr(srv, "_LOOPS_STOP_EVENT", None)
    shutdown = shutdown_event if shutdown_event is not None else getattr(srv, "_SHUTDOWN_EVENT", None)
    while True:
        if stop is not None:
            if stop.wait(step):
                break
        else:
            time.sleep(step)
        if shutdown is not None and shutdown.is_set():
            break
        try:
            sweep_den_inbox(srv)
        except Exception:
            pass


__all__ = [
    "IMMEDIATE_WAKE_PRIORITIES",
    "PULSE_PAUSE_PHASES",
    "SWEEP_INTERVAL_SEC",
    "format_inbox_memo_envelope",
    "format_inbox_memos_envelope",
    "format_pulse_boot_resume_message",
    "is_wake_disabled_by_env",
    "maybe_wake_den_inbox_memo",
    "resume_den_lead_seat_if_offline",
    "run_sweeper_loop",
    "sweep_den_inbox",
]