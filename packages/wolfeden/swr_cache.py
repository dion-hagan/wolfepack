"""Reusable thread-safe Singleflight + Stale-While-Revalidate (SWR) cache.

Shared by WolfeDen analytics, telemetry, fleet snapshot, and quota-enrichment
paths (wp-fat.6) so heavy read endpoints stay sub-300 ms while coalescing
concurrent callers and preventing background stampedes.
"""
from __future__ import annotations

import collections
import copy
import threading
import time
from typing import Any, Callable

_UNSET = object()


class _InflightCall:
    __slots__ = ("event", "result", "error", "has_result")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None
        self.has_result = False


class SingleflightSWRCache:
    """Thread-safe keyed Singleflight + Stale-While-Revalidate (SWR) cache.

    Lookup states at ``now = clock()``:
      - **fresh** (``age < fresh_ttl_s`` and not ``force``): returns cached
        value immediately without invoking ``compute_fn``.
      - **stale** (``fresh_ttl_s <= age < stale_ttl_s`` and not ``force``):
        returns the stale value immediately and spawns at most one daemon
        background refresh thread for that key.
      - **miss** (absent, ``age >= stale_ttl_s``, or ``force=True``):
        coalesces all concurrent cold callers for the same key onto a single
        in-flight computation so ``compute_fn`` executes once for N callers.
    """

    def __init__(
        self,
        *,
        fresh_ttl_s: float = 30.0,
        stale_ttl_s: float = 300.0,
        bg_error_backoff_s: float = 10.0,
        max_entries: int = 64,
        name: str = "swr",
        copy_fn: Callable[[Any], Any] | None = copy.deepcopy,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fresh_ttl_s = max(0.0, float(fresh_ttl_s))
        self._stale_ttl_s = max(self._fresh_ttl_s, float(stale_ttl_s))
        self._bg_error_backoff_s = max(0.0, float(bg_error_backoff_s))
        self._max_entries = max(1, int(max_entries))
        self._name = str(name or "swr")
        self._copy_fn = copy_fn
        self._clock = clock

        self._lock = threading.Lock()
        # key -> (stored_at, value)
        self._entries: collections.OrderedDict[Any, tuple[float, Any]] = collections.OrderedDict()
        self._inflight: dict[Any, _InflightCall] = {}
        self._bg_inflight: dict[Any, object] = {}
        self._bg_error_until: dict[Any, float] = {}
        self._generation = 0
        self._key_generations: dict[Any, int] = {}

        self._hits_fresh = 0
        self._hits_stale = 0
        self._misses = 0
        self._coalesced = 0
        self._bg_refreshes = 0

    def _clone(self, value: Any) -> Any:
        if self._copy_fn is None:
            return value
        return self._copy_fn(value)

    def _store_locked(self, key: Any, value: Any, stored_at: float) -> None:
        self._entries[key] = (stored_at, value)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def _gen_snapshot_locked(self, key: Any) -> tuple[int, int]:
        return (self._generation, self._key_generations.get(key, 0))

    def _spawn_bg_refresh(
        self,
        key: Any,
        compute_fn: Callable[[], Any],
        gen_before: tuple[int, int],
        token: object,
    ) -> None:
        def _worker() -> None:
            try:
                fresh_val = compute_fn()
            except BaseException:
                err_now = self._clock()
                with self._lock:
                    if self._bg_error_backoff_s > 0.0 and self._gen_snapshot_locked(key) == gen_before:
                        self._bg_error_until[key] = err_now + self._bg_error_backoff_s
                    if self._bg_inflight.get(key) is token:
                        self._bg_inflight.pop(key, None)
                return
            now = self._clock()
            with self._lock:
                if self._gen_snapshot_locked(key) == gen_before:
                    self._store_locked(key, fresh_val, now)
                    self._bg_error_until.pop(key, None)
                if self._bg_inflight.get(key) is token:
                    self._bg_inflight.pop(key, None)

        threading.Thread(
            target=_worker,
            name=f"wolfeden-swr-{self._name}",
            daemon=True,
        ).start()

    def get_or_compute(
        self,
        key: Any,
        compute_fn: Callable[[], Any],
        *,
        force: bool = False,
        fresh_ttl_s: float | None = None,
        stale_ttl_s: float | None = None,
    ) -> Any:
        """Return a fresh or stale cached value, or compute once under singleflight."""
        eff_fresh = self._fresh_ttl_s if fresh_ttl_s is None else max(0.0, float(fresh_ttl_s))
        eff_stale = self._stale_ttl_s if stale_ttl_s is None else max(eff_fresh, float(stale_ttl_s))

        bg_spawn: tuple[tuple[int, int], object] | None = None
        fresh_raw: Any = _UNSET
        stale_raw: Any = _UNSET
        wait_call: _InflightCall | None = None
        own_call: _InflightCall | None = None
        gen_before: tuple[int, int] = (0, 0)

        with self._lock:
            now = self._clock()
            if not force:
                cached = self._entries.get(key)
                if cached is not None:
                    stored_at, val = cached
                    age = now - stored_at
                    if age < eff_fresh:
                        self._entries.move_to_end(key)
                        self._hits_fresh += 1
                        fresh_raw = val
                    elif age < eff_stale:
                        self._entries.move_to_end(key)
                        self._hits_stale += 1
                        stale_raw = val
                        backoff_until = self._bg_error_until.get(key, 0.0)
                        if (
                            key not in self._bg_inflight
                            and key not in self._inflight
                            and now >= backoff_until
                        ):
                            token = object()
                            self._bg_inflight[key] = token
                            self._bg_refreshes += 1
                            bg_spawn = (self._gen_snapshot_locked(key), token)
                    else:
                        self._entries.pop(key, None)

            if fresh_raw is _UNSET and stale_raw is _UNSET:
                if force:
                    # A forced refresh must never join an earlier in-flight compute
                    # that started before a mutation; fence prior writers and run fresh.
                    self._key_generations[key] = self._key_generations.get(key, 0) + 1
                    self._bg_error_until.pop(key, None)
                    self._misses += 1
                    own_call = _InflightCall()
                    self._inflight[key] = own_call
                    gen_before = self._gen_snapshot_locked(key)
                else:
                    existing = self._inflight.get(key)
                    if existing is not None:
                        self._coalesced += 1
                        wait_call = existing
                    else:
                        self._misses += 1
                        own_call = _InflightCall()
                        self._inflight[key] = own_call
                        gen_before = self._gen_snapshot_locked(key)

        if fresh_raw is not _UNSET:
            return self._clone(fresh_raw)

        if stale_raw is not _UNSET:
            if bg_spawn is not None:
                self._spawn_bg_refresh(key, compute_fn, bg_spawn[0], bg_spawn[1])
            return self._clone(stale_raw)

        if wait_call is not None:
            wait_call.event.wait()
            if wait_call.error is not None:
                raise wait_call.error
            return self._clone(wait_call.result)

        assert own_call is not None
        try:
            computed = compute_fn()
        except BaseException as exc:
            with self._lock:
                if self._inflight.get(key) is own_call:
                    self._inflight.pop(key, None)
                own_call.error = exc
                own_call.event.set()
            raise

        finished_at = self._clock()
        with self._lock:
            if self._gen_snapshot_locked(key) == gen_before:
                self._store_locked(key, computed, finished_at)
                self._bg_error_until.pop(key, None)
            if self._inflight.get(key) is own_call:
                self._inflight.pop(key, None)
            own_call.result = computed
            own_call.has_result = True
            own_call.event.set()
        return self._clone(computed)

    def peek(self, key: Any, *, allow_stale: bool = True) -> tuple[str, Any]:
        """Inspect cache state without triggering computation or background refresh."""
        state = "miss"
        raw: Any = _UNSET
        with self._lock:
            cached = self._entries.get(key)
            if cached is not None:
                stored_at, val = cached
                age = self._clock() - stored_at
                if age < self._fresh_ttl_s:
                    state = "fresh"
                    raw = val
                elif allow_stale and age < self._stale_ttl_s:
                    state = "stale"
                    raw = val
        if raw is _UNSET:
            return ("miss", None)
        return (state, self._clone(raw))

    def seed(self, key: Any, value: Any) -> None:
        """Directly store a pre-computed value into the cache."""
        cloned = self._clone(value)
        with self._lock:
            self._store_locked(key, cloned, self._clock())
            self._bg_error_until.pop(key, None)

    def invalidate(self, key: Any = _UNSET) -> None:
        """Drop one key or all entries and bump generations to fence stale writers."""
        with self._lock:
            if key is _UNSET:
                self._generation += 1
                self._entries.clear()
                self._key_generations.clear()
                self._bg_error_until.clear()
            else:
                self._key_generations[key] = self._key_generations.get(key, 0) + 1
                self._entries.pop(key, None)
                self._bg_error_until.pop(key, None)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "hits_fresh": self._hits_fresh,
                "hits_stale": self._hits_stale,
                "misses": self._misses,
                "coalesced": self._coalesced,
                "bg_refreshes": self._bg_refreshes,
                "entries": len(self._entries),
                "inflight": len(self._inflight),
                "bg_inflight": len(self._bg_inflight),
            }


__all__ = ["SingleflightSWRCache"]
