"""Per-thread FIFO turn serialization for the Codex CLI transport (wp-36c.13).

Codex parity rule: one ``codex_thread_id`` — and one WolfeDen session thread —
must never have two concurrent ``codex exec resume`` writers. Every Codex
spawn entry point in ``server.py`` (reply dispatch, parent-callback drain,
bridge delivery, failover takeover, launch) routes through this queue: the
first turn for a thread's keys acquires them, concurrent turns are queued in
submission order (FIFO), and the lock is released when the running turn's
pump thread ends — crash, cancellation and timeout included — which wakes
the next queued turn.

Design rules (CLAUDE.md §22 Monolith Freeze applies to the ``server.py``
wiring, not to this module):

* **stdlib only, never ``import server``.** ``server.py`` imports this
  module and owns key computation (the session thread id plus, when a turn
  resumes one, the codex thread id).
* Pure in-process state: a server restart starts with an empty queue, so no
  lock can be stuck across restarts; ``reset()`` gives hermetic tests the
  same guarantee.
* ``release()`` is ownership-checked (ticket identity) and idempotent: a
  late release from a superseded generation never frees a newer active
  turn's keys, so a stopped-then-restarted turn cannot poison the next one.
* The guard is held only for short state transitions. Turn work and runner
  thread launches happen outside it, so a hung turn can never block queue
  bookkeeping and bookkeeping can never deadlock a turn.
* Failure never strands a thread: when a queued turn's work raises, the
  queue reports through ``on_error`` and releases, waking the next queued
  turn. Queued replies/callbacks are dropped only by an explicit
  ``cancel_pending``; nothing else loses an item.
"""

from __future__ import annotations

import threading

__all__ = ["CodexTurnQueue", "PendingTurn", "TurnTicket"]


class TurnTicket:
    """Proof that every key of one Codex turn is held exclusively.

    ``transferred`` flips to True when the running turn's background pump
    thread takes over release duty (its ``finally`` block). Until then the
    submitter owns the ticket and must release it on any failure.
    """

    __slots__ = ("keys", "seq", "transferred")

    def __init__(self, keys, seq):
        self.keys = tuple(keys)
        self.seq = seq
        self.transferred = False


class PendingTurn:
    """One serialized turn waiting for its thread's keys to be free."""

    __slots__ = ("keys", "work", "on_error", "label", "seq", "ticket")

    def __init__(self, keys, work, *, on_error=None, label=""):
        self.keys = tuple(keys)
        self.work = work  # work(ticket) -> None; may raise
        self.on_error = on_error  # (label, exc) -> None; failure reporter
        self.label = label
        self.seq = 0
        self.ticket = None


class CodexTurnQueue:
    """FIFO per-thread serialization of Codex turns (wp-36c.13).

    A "thread" here is the tuple of lock keys one turn must hold exclusively
    (normally ``("harness:<run_id>",)`` plus ``("codex:<thread-uuid>",)``
    when resuming). ``try_acquire`` is all-or-nothing across the tuple, so
    two turns can never interleave even when they name the shared codex
    thread through different sessions.
    """

    def __init__(self, *, on_error=None, runner=None):
        self._guard = threading.Lock()
        self._active = {}  # key -> TurnTicket; all keys of a ticket share it
        self._pending = []  # global FIFO of PendingTurn, submission order
        self._seq = 0
        self._on_error = on_error  # default (label, exc) failure reporter
        self._runner = runner  # injectable item launcher (hermetic tests)

    # -- acquisition ---------------------------------------------------------

    def try_acquire(self, keys):
        """Atomically acquire every ``keys`` entry; None when any is busy."""
        keys = tuple(keys)
        if not keys:
            return None
        with self._guard:
            for k in keys:
                if k in self._active:
                    return None
            self._seq += 1
            ticket = TurnTicket(keys, self._seq)
            for k in keys:
                self._active[k] = ticket
            return ticket

    def defer(self, keys, work, *, on_error=None, label=""):
        """Queue ``work(ticket)`` to run exclusively for ``keys``, in FIFO order.

        Never blocks the caller. If the keys are free by the time this runs
        the work starts immediately on a runner thread — still ordered after
        every previously queued turn for the same keys. Returns the
        ``PendingTurn`` (its ``ticket`` is set once the item is kicked).
        """
        item = PendingTurn(keys, work, on_error=on_error, label=label)
        with self._guard:
            self._seq += 1
            item.seq = self._seq
            self._pending.append(item)
            kicked = self._kick_locked()
        self._launch(kicked)
        return item

    def release(self, ticket):
        """Release ``ticket`` and wake the next queued turn for its keys.

        Ownership-checked: frees the keys only while ``ticket`` is still the
        active generation for every one of them, so a late or duplicated
        release is a safe no-op. Returns True when it released. Never raises.
        """
        if ticket is None:
            return False
        with self._guard:
            for k in ticket.keys:
                if self._active.get(k) is not ticket:
                    return False  # stale or already-replaced generation
            for k in ticket.keys:
                self._active.pop(k, None)
            kicked = self._kick_locked()
        self._launch(kicked)
        return True

    def cancel_pending(self, keys=None):
        """Drop queued (not yet running) turns; returns how many were dropped.

        ``keys=None`` drops everything. The active turn is never affected —
        it releases through its own pump. Use when a stop must deterministically
        discard queued work instead of letting it drain.
        """
        with self._guard:
            if keys is None:
                dropped = len(self._pending)
                self._pending = []
                return dropped
            ks = frozenset(keys)
            keep = [it for it in self._pending if not (ks & frozenset(it.keys))]
            dropped = len(self._pending) - len(keep)
            self._pending = keep
            return dropped

    # -- inspection (tests / observability) ------------------------------------

    def is_active(self, keys):
        """True when any of ``keys`` is held by an active turn."""
        with self._guard:
            return any(k in self._active for k in tuple(keys))

    def pending_count(self, keys=None):
        with self._guard:
            if keys is None:
                return len(self._pending)
            ks = frozenset(keys)
            return sum(1 for it in self._pending if ks & frozenset(it.keys))

    def active_count(self):
        """Number of distinct tickets currently held (never > thread groups)."""
        with self._guard:
            return len({id(t) for t in self._active.values()})

    def reset(self):
        """Drop all queue state (server-restart recovery / hermetic tests)."""
        with self._guard:
            self._active.clear()
            self._pending = []
            self._seq = 0

    # -- internals -------------------------------------------------------------

    def _kick_locked(self):
        """Activate every queued turn whose keys are all free, in FIFO order.

        Caller holds ``_guard``. Each kicked item gets a fresh ticket already
        marked active, so no later arrival can slip in before its runner
        thread starts. Returns the kicked items.
        """
        kicked = []
        remaining = []
        for item in self._pending:
            if any(k in self._active for k in item.keys):
                remaining.append(item)
                continue
            self._seq += 1
            item.ticket = TurnTicket(item.keys, self._seq)
            for k in item.keys:
                self._active[k] = item.ticket
            kicked.append(item)
        self._pending = remaining
        return kicked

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
                    name="codex-turn-%s" % (item.label or "queued"),
                    daemon=True,
                ).start()
            except Exception:
                # Cannot start a thread: run inline so the turn is not lost.
                self._run_item(item)

    def _run_item(self, item):
        """Runner body: execute the turn's work; report + release on failure.

        On success the ticket ownership belongs to the running turn (the
        server releases it from the pump ``finally``). On failure the queue
        reports through ``on_error`` and releases here, waking the next
        queued turn, so one bad turn can never strand its thread.
        """
        ticket = item.ticket
        try:
            item.work(ticket)
        except BaseException as exc:
            handler = item.on_error or self._on_error
            if handler is not None:
                try:
                    handler(item.label, exc)
                except Exception:
                    pass
            self.release(ticket)