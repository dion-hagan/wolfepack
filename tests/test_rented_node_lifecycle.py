"""Hermetic tests for the rented 5090 pilot lifecycle (wp-1j5.8, Phase 3).

Covers, end to end and with ZERO live provider calls / ZERO money:

* the three-layer $20 enforcement (spec §3.6, @vesper L431):
  (a) ``can_dispatch`` fails closed at the $18/90% breaker (zero breaches
      across simulated accrual ticks), the $20 hard cap, TTL, idle and an
      open circuit;
  (b) ``evaluate_watchdog``/``enforce_watchdog`` deterministically trip on
      $18, the 4h wall-clock TTL and the 15m idle kill, then drain + teardown;
  (c) the 1-command ``teardown`` state machine (drain -> stop -> terminate ->
      revoke -> zero-residual verify): dry-run side-effect-free, execute
      terminates, ANY failure parks the ledger ``tripped`` (alarmed), never
      silently clean;
* ``HealthCircuitBreaker`` opens on consecutive pod failures with an instant
  ``local-basalt`` fallback and a single half-open probe after cooldown;
* ``coop-telemetry.jsonl`` strictly rejects/strips prompts, repo paths and
  secrets (metadata-only, spec §5.2);
* ledger persistence: atomic roundtrips, tamper resistance, corrupt-ledger
  fail-closed everywhere, thread-safe accrual;
* ``GET /api/pilot/rented-5090/status`` through the real WolfeDen HTTP
  dispatcher: fail-closed auth, read-only contract, 404/503 shapes, no
  secrets, and NO mutating spend route;
* ``scripts/rented-5090-teardown.py`` CLI: dry-run default, --execute
  fail-closed without ``--confirm TEARDOWN`` + provider hook, exit codes;
* ``scripts/retro-audit.py`` rented-basalt cohort rollup: backward-compatible
  no-op when absent, allowlisted fields only.

Every state file lives in a ``tempfile``/``tmp_path`` sandbox; the live
``~/.wolfepack`` / ``~/.claude`` are never read or written. The HTTP harness
mirrors ``tests/test_comms_tree_routes.py``.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import importlib.util
import inspect
import io
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
from unittest import mock

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing any wolfeden backend module so
# module-level state paths are redirected away from live ~/.wolfepack,
# ~/.claude, ~/.gemini.
_isolation.install_test_sandbox()

import rented_node_lifecycle as rnl  # noqa: E402
import server as _server  # noqa: E402

TEARDOWN_CLI = ROOT / "scripts" / "rented-5090-teardown.py"
RETRO_AUDIT_SCRIPT = ROOT / "scripts" / "retro-audit.py"
PROVIDER_HOOK_ENV = "WOLFEPACK_RENTED_PROVIDER_HOOK"
PILOT_STATE_ENV = "WOLFEPACK_PILOT_STATE_DIR"

T0 = 1_700_000_000.0  # a fixed, deterministic base epoch for every test


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _Clock:
    """Injectable deterministic clock (``PilotBudgetLedger(clock=...)``)."""

    def __init__(self, t: float = T0):
        self.t = float(t)

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> float:
        self.t += dt
        return self.t


def _mk_ledger(tmp_path, name: str = "pilot", **kw) -> rnl.PilotBudgetLedger:
    """A ledger in a fresh subdirectory of ``tmp_path`` (never live home)."""
    d = pathlib.Path(tmp_path) / name
    kw.setdefault("clock", _Clock(T0))
    return rnl.PilotBudgetLedger(state_dir=d, **kw)


def _active_ledger(tmp_path, name: str = "pilot", *, now: float = T0, **kw) -> rnl.PilotBudgetLedger:
    led = _mk_ledger(tmp_path, name, **kw)
    assert led.activate(now_ts=now)
    return led


def _accrue_to(led: rnl.PilotBudgetLedger, total_usd: float, *, now_ts: float = T0 + 10.0) -> None:
    """Accrue GPU time to an exact total (callers use hourly_rate_usd=1.0)."""
    led.accrue_gpu(total_usd * 3600.0, now_ts=now_ts)
    assert led.snapshot()["total_estimated_usd"] == pytest.approx(total_usd, abs=1e-9)


def _snapshot_files(d: pathlib.Path):
    """(file map, dir listing) fingerprint for read-only assertions."""
    d = pathlib.Path(d)
    if not d.exists():
        return None, None
    files = {}
    for p in sorted(d.rglob("*")):
        rel = str(p.relative_to(d))
        files[rel] = (
            "<dir>" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
        )
    return files, sorted(p.name for p in d.iterdir())


class _StubHandler:
    """Minimal handler stand-in for pure path-shape tests (no HTTP)."""

    def __init__(self, caller=None):
        self.responses: list = []
        self._caller = caller

    def _json(self, status, payload):
        self.responses.append((status, payload))

    def _require_authenticated_caller(self, *, drain_body=False):
        if self._caller is None:
            self.responses.append((401, {"code": "human_auth_required"}))
            return None
        return self._caller


def _run_cli(args, state_dir, env_extra=None, timeout=120):
    """Run the teardown CLI in a subprocess with a hermetic pilot state dir."""
    env = dict(os.environ)
    env[PILOT_STATE_ENV] = str(state_dir)
    env.pop(PROVIDER_HOOK_ENV, None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(TEARDOWN_CLI), *[str(a) for a in args]],
        capture_output=True, text=True, env=env, timeout=timeout, cwd=str(ROOT),
    )


_HOOK_TEMPLATE = '''"""Temp provider-hook module for the CLI execute tests (wp-1j5.8)."""
import json
import pathlib

LOG = pathlib.Path({log_path!r})


class _Hook:
    def _log(self, method, **kwargs):
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8", newline="\\n") as fh:
            fh.write(json.dumps(dict(method=method, **kwargs), sort_keys=True) + "\\n")

    def drain(self, timeout_s=120.0, dry_run=True):
        self._log("drain", timeout_s=timeout_s, dry_run=dry_run)
        return {{"ok": True, "detail": "drained"}}

    def stop_pod(self, dry_run=True):
        self._log("stop_pod", dry_run=dry_run)
        return {{"ok": {stop_ok!r}, "detail": "stopped" if {stop_ok!r} else "provider 500"}}

    def terminate_pod(self, dry_run=True):
        self._log("terminate_pod", dry_run=dry_run)
        return {{"ok": True, "detail": "terminated"}}

    def revoke_token(self, dry_run=True):
        self._log("revoke_token", dry_run=dry_run)
        return {{"ok": True, "detail": "revoked"}}

    def list_residual(self, dry_run=True):
        self._log("list_residual", dry_run=dry_run)
        return {{"ok": True, "residual": [], "detail": "scan clean"}}


def build_provider_hook():
    return _Hook()
'''


def _write_hook_module(tmp_path, *, stop_ok=True) -> pathlib.Path:
    p = pathlib.Path(tmp_path) / "hook_mod.py"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        _HOOK_TEMPLATE.format(log_path=str(pathlib.Path(tmp_path) / "hook-calls.jsonl"),
                              stop_ok=stop_ok),
        encoding="utf-8", newline="\n",
    )
    return p


def _load_retro_audit():
    spec = importlib.util.spec_from_file_location("retro_audit_coop_mod", RETRO_AUDIT_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


retro = _load_retro_audit()


def _tel_record(**over) -> dict:
    base = {
        "timestamp": "2026-12-22T12:00:00Z",
        "node_id": "rented-5090-p0",
        "task_id": "task-1",
        "tokens_in": 1200,
        "tokens_out": 340,
        "prefix_hit_rate": 0.42,
        "ttft_ms": 87.5,
        "tok_per_s": 61.2,
        "cancel_release_ms": 12.0,
        "estimated_cost_usd": 0.0043,
        "status": "done",
    }
    base.update(over)
    return base


# ---------------------------------------------------------------------------
# HTTP harness for GET /api/pilot/rented-5090/status (comms-tree pattern)
# ---------------------------------------------------------------------------


class _PilotStatusHarness:
    """Sandboxed WolfeDen HTTP server + a redirected pilot state dir."""

    ENV_KEYS = (PILOT_STATE_ENV, "WOLFEPACK_RUNTIME_TOKENS_PATH")

    def __init__(self, tmp_path):
        self.tmp = pathlib.Path(tmp_path).resolve() / "pilot-status"
        self._patchers = []
        self._saved_env = {}

    def start(self):
        self.tmp.mkdir(parents=True, exist_ok=True)
        self._saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        self.pilot_dir = self.tmp / "pilot"
        self.pilot_dir.mkdir()
        os.environ[PILOT_STATE_ENV] = str(self.pilot_dir)
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")

        def _patch(target, attr, **kwargs):
            patcher = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(patcher)
            return patcher.start()

        _patch(_server, "WOLFEDEN_CONFIG_PATH", new=self.tmp / "wolfeden.json")
        _patch(_server, "RUNTIME_TOKENS_PATH", new=self.tmp / "runtime-tokens-global.json")
        _patch(_server, "DEMO_MODE", new=False)
        _patch(_server, "_compute_spend_guard", return_value={})
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)

        _server._reset_runtime_tokens_cache()
        rnl.reset_default_breaker()

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()

        self.token = _server._issue_thread_token("harness:pilot-status", tier="pup")

    def stop(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        try:
            self._server_thread.join(timeout=5)
        except Exception:
            pass
        for patcher in reversed(self._patchers):
            try:
                patcher.stop()
            except Exception:
                pass
        try:
            _server._reset_runtime_tokens_cache()
        except Exception:
            pass
        rnl.reset_default_breaker()
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=20)
        try:
            if headers is None:
                hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
            else:
                hdrs = dict(headers)
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
                hdrs["Content-Length"] = str(len(data))
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        finally:
            conn.close()
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = {"_raw": raw.decode("utf-8", "replace")}
        return status, parsed, raw.decode("utf-8", "replace")

    def _agent_headers(self):
        return {"Authorization": "Bearer " + str(self.token)}

    def get_status(self, headers=None):
        return self._req("GET", "/api/pilot/rented-5090/status", headers=headers)

    def seed_active_ledger(self, *, rate: float = 1.0, seconds: float = 3600.0,
                           now: float | None = None) -> rnl.PilotBudgetLedger:
        # The endpoint evaluates the watchdog against the REAL clock, so the
        # seed must be recent (a T0-2023 activation would legitimately trip).
        now = time.time() if now is None else now
        led = rnl.PilotBudgetLedger(state_dir=self.pilot_dir, hourly_rate_usd=rate)
        assert led.activate(now_ts=now)
        led.accrue_gpu(seconds, now_ts=now)
        led.record_dispatch(0.25, task_id="t-seed", now_ts=now)
        rnl.record_coop_telemetry(
            {"node_id": led.node_id, "task_id": "t-seed", "tokens_in": 100,
             "tokens_out": 20, "status": "done"},
            state_dir=self.pilot_dir, now_ts=now,
        )
        return led


@pytest.fixture
def h(tmp_path):
    harness = _PilotStatusHarness(tmp_path)
    harness.start()
    try:
        yield harness
    finally:
        harness.stop()


# ---------------------------------------------------------------------------
# 1. Defaults & state-dir redirection
# ---------------------------------------------------------------------------


class TestDefaults:
    def test_cap_breaker_and_timeouts(self):
        assert rnl.DEFAULT_HARD_CAP_USD == 20.0
        assert rnl.DISPATCH_BREAKER_FRACTION == 0.9
        assert rnl.DEFAULT_DISPATCH_BREAKER_USD == 18.0
        assert rnl.DEFAULT_WALL_CLOCK_TTL_SEC == 14400  # 4h wall clock
        assert rnl.DEFAULT_IDLE_KILL_SEC == 900  # 15m idle
        assert rnl.DEFAULT_DRAIN_TIMEOUT_S == 120.0
        assert rnl.DEFAULT_BREAKER_FAILURE_THRESHOLD == 2

    def test_state_dir_env_redirect(self, tmp_path, monkeypatch):
        monkeypatch.setenv(PILOT_STATE_ENV, str(tmp_path))
        assert rnl.default_state_dir() == pathlib.Path(str(tmp_path))
        assert rnl.default_ledger_path() == tmp_path / rnl.LEDGER_FILENAME
        assert rnl.default_telemetry_path() == tmp_path / rnl.TELEMETRY_FILENAME

    def test_default_state_dir_is_home_wolfepack_pilot(self, monkeypatch):
        monkeypatch.delenv(PILOT_STATE_ENV, raising=False)
        assert rnl.default_state_dir() == pathlib.Path.home() / ".wolfepack" / "pilot"

    def test_files_land_only_in_state_dir_never_live_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv(PILOT_STATE_ENV, str(tmp_path))
        led = rnl.PilotBudgetLedger()
        led.activate(now_ts=T0)
        led.accrue_gpu(60.0, now_ts=T0 + 1)
        rnl.record_coop_telemetry({"node_id": "n", "task_id": "t", "tokens_in": 5},
                                  state_dir=tmp_path, now_ts=T0)
        assert led.path == tmp_path / rnl.LEDGER_FILENAME
        assert led.path.is_file()
        tel = rnl.default_telemetry_path(tmp_path)
        assert tel.is_file()
        for p in (led.path, tel):
            assert not _isolation.is_under_live_home_state(p)
            assert _isolation.get_sandbox_root() is None or p.is_relative_to(
                _isolation.get_sandbox_root()) or pathlib.Path(str(p)).is_relative_to(tmp_path)

    def test_constructor_overrides_apply_to_fresh_ledger(self, tmp_path):
        led = rnl.PilotBudgetLedger(state_dir=tmp_path / "ov", hourly_rate_usd=1.0,
                                    wall_clock_ttl_sec=60.0, idle_kill_sec=30.0)
        assert led.activate(now_ts=T0)
        snap = led.snapshot()
        assert snap["hard_cap_usd"] == 20.0
        assert snap["dispatch_breaker_usd"] == 18.0
        assert snap["hourly_rate_usd"] == 1.0
        assert snap["wall_clock_ttl_sec"] == 60.0
        assert snap["idle_kill_sec"] == 30.0

    def test_disk_values_win_over_constructor_overrides(self, tmp_path):
        d = tmp_path / "disk-wins"
        led1 = rnl.PilotBudgetLedger(state_dir=d, hard_cap_usd=50.0)
        led1.activate(now_ts=T0)
        led2 = rnl.PilotBudgetLedger(state_dir=d, hard_cap_usd=10.0)
        assert led2.snapshot()["hard_cap_usd"] == 50.0


# ---------------------------------------------------------------------------
# 2. Enforcement line (a): can_dispatch — $18 breaker blocks BEFORE $20
# ---------------------------------------------------------------------------


class TestDispatchBreaker:
    def test_zero_cost_allowed_when_active(self, tmp_path):
        led = _active_ledger(tmp_path, hourly_rate_usd=1.0)
        d = led.can_dispatch(now_ts=T0 + 1)
        assert d["allowed"] is True, d
        assert d["reasons"] == []
        assert d["state"] == "active"
        assert d["projected_total_usd"] == 0.0

    def test_blocks_at_exactly_18_allowed_just_below(self, tmp_path):
        led = _active_ledger(tmp_path, hourly_rate_usd=1.0)
        led.accrue_gpu(17.99 * 3600.0, now_ts=T0)
        d = led.can_dispatch(0.0, now_ts=T0 + 1)
        assert d["allowed"] is True, d
        led.accrue_gpu(0.01 * 3600.0, now_ts=T0 + 1)
        assert led.snapshot()["total_estimated_usd"] == pytest.approx(18.0)
        d = led.can_dispatch(0.0, now_ts=T0 + 2)
        assert d["allowed"] is False
        assert d["reasons"] == [rnl.REASON_BREAKER_WOULD_REACH]
        assert d["projected_total_usd"] == pytest.approx(18.0)
        # A dispatch estimate crossing the breaker is blocked even below $18.
        led2 = _active_ledger(tmp_path, "b", hourly_rate_usd=1.0)
        led2.accrue_gpu(17.995 * 3600.0, now_ts=T0)
        d2 = led2.can_dispatch(0.01, now_ts=T0 + 1)
        assert d2["allowed"] is False
        assert rnl.REASON_BREAKER_WOULD_REACH in d2["reasons"]

    def test_no_cap_breach_across_simulated_accrual_ticks(self, tmp_path):
        """Simulated dispatch loop: the $18 breaker stops dispatch BEFORE $20.

        Every tick accrues GPU time and asks the gate. A tick that is allowed
        must have ``total + est < 18`` strictly; the loop ends at the first
        blocked tick and the final total must sit in [$18, $20) — the $20 hard
        cap is never breached by a dispatchable amount.
        """
        led = rnl.PilotBudgetLedger(
            state_dir=tmp_path / "ticks", hourly_rate_usd=1.0, clock=_Clock(T0),
            wall_clock_ttl_sec=1e9, idle_kill_sec=1e9,
        )
        assert led.activate(now_ts=T0)
        est = 0.01
        t = T0
        allowed_ticks = 0
        for i in range(5000):
            t += 3600.0  # one hour of wall clock => exactly $1.00 accrued/tick
            d = led.can_dispatch(est, now_ts=t)
            if not d["allowed"]:
                assert any(r in d["reasons"] for r in (
                    rnl.REASON_BREAKER_WOULD_REACH, rnl.REASON_HARD_CAP_WOULD_BREACH)), d
                break
            # Allowed => projected total is strictly below the $18 breaker.
            assert d["projected_total_usd"] < 18.0, d
            led.record_dispatch(est, task_id=f"task-{i}", now_ts=t)
            led.accrue_gpu(3600.0, now_ts=t)
            allowed_ticks += 1
        else:
            pytest.fail("breaker never fired within 5000 ticks")
        total = led.snapshot()["total_estimated_usd"]
        # Stopped exactly at the breaker: the total sits at $18 and NEVER
        # reaches the $20 hard cap (zero cap breaches across the simulation).
        assert total == pytest.approx(18.0, abs=1e-6), total
        assert total < 20.0
        assert allowed_ticks == 18
        snap = led.snapshot()
        kinds = [e["kind"] for e in snap["audit_events"]]
        assert kinds.count("breach_threshold_crossed") == 1  # audited once
        assert kinds.count("dispatch_recorded") == allowed_ticks
        assert len(snap["rows"]) == allowed_ticks
        assert snap["rows"][0]["kind"] == "accrual"
        assert snap["rows"][0]["task_id"] == "task-0"

    def test_hard_cap_backstop_with_tampered_breaker(self, tmp_path):
        led = _active_ledger(tmp_path, "tamper", hourly_rate_usd=1.0)
        led.accrue_gpu(19.5 * 3600.0, now_ts=T0)
        data = json.loads(led.path.read_text(encoding="utf-8"))
        data["dispatch_breaker_usd"] = 25.0  # tamper: breaker ABOVE the cap
        led.path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        d = led.can_dispatch(1.0, now_ts=T0 + 1)  # projected 20.5
        assert d["allowed"] is False
        assert rnl.REASON_HARD_CAP_WOULD_BREACH in d["reasons"]
        # min(breaker, cap) = 20 => the breaker reason fires too.
        assert rnl.REASON_BREAKER_WOULD_REACH in d["reasons"]
        assert d["dispatch_breaker_usd"] == 25.0  # raw disk value is visible
        assert d["hard_cap_usd"] == 20.0

    def test_state_gate_blocks_every_non_active_state(self, tmp_path):
        led = _mk_ledger(tmp_path, "states", hourly_rate_usd=1.0)
        # inactive
        d = led.can_dispatch(now_ts=T0)
        assert d["allowed"] is False and d["reasons"] == [rnl.REASON_STATE_NOT_ACTIVE]
        assert d["state"] == "inactive"
        # draining
        assert led.activate(now_ts=T0)
        led.begin_drain(["test"], now_ts=T0 + 1)
        d = led.can_dispatch(now_ts=T0 + 2)
        assert not d["allowed"] and rnl.REASON_STATE_NOT_ACTIVE in d["reasons"]
        assert d["state"] == "draining"
        # tripped
        led.mark_alarmed({"failed_step": "stop_pod"}, now_ts=T0 + 3)
        d = led.can_dispatch(now_ts=T0 + 4)
        assert not d["allowed"] and d["state"] == "tripped"
        # terminated (reactivation is refused from every terminal state)
        led2 = _active_ledger(tmp_path, "states2", hourly_rate_usd=1.0)
        rec = led2.teardown(rnl.MockProviderHook(), dry_run=False, now_ts=T0 + 1)
        assert rec["ok"]
        d = led2.can_dispatch(now_ts=T0 + 2)
        assert not d["allowed"] and d["state"] == "terminated"
        assert led2.activate(now_ts=T0 + 3) is False

    def test_invalid_est_cost_fails_closed(self, tmp_path):
        led = _active_ledger(tmp_path, "invalid")
        for bad in (-1.0, "abc", None, float("inf"), float("nan"), True, [0.1]):
            d = led.can_dispatch(bad, now_ts=T0 + 1)
            assert d["allowed"] is False, bad
            assert rnl.REASON_INVALID_COST in d["reasons"], bad

    def test_idle_and_ttl_window_boundaries(self, tmp_path):
        led = _active_ledger(tmp_path, "clocks", hourly_rate_usd=1.0)  # t0 active
        # idle boundary: 899s allowed, 900s blocked
        assert led.can_dispatch(now_ts=T0 + 899.0)["allowed"] is True
        d = led.can_dispatch(now_ts=T0 + 900.0)
        assert d["allowed"] is False and rnl.REASON_IDLE_KILL in d["reasons"]
        # heartbeat resets idle (touch persists now)
        led.touch(now_ts=T0 + 900.0)
        assert led.can_dispatch(now_ts=T0 + 900.0)["allowed"] is True
        # ttl boundary: 14399s fine, 14400s blocked
        led.touch(now_ts=T0 + 14399.0)
        assert led.can_dispatch(now_ts=T0 + 14399.0)["allowed"] is True
        d = led.can_dispatch(now_ts=T0 + 14400.0)
        assert d["allowed"] is False
        # 14400s elapsed since activation trips the TTL; idle is only 1s
        # (touch reset it), far below the 900s idle-kill window.
        assert d["reasons"] == [rnl.REASON_WALL_CLOCK_TTL]

    def test_open_circuit_blocks_dispatch(self, tmp_path):
        led = _active_ledger(tmp_path, "breaker")
        brk = rnl.HealthCircuitBreaker()
        brk.record_failure("pod error", now_ts=T0 + 1)
        assert brk.is_open(now_ts=T0 + 1) is False  # 1 < threshold 2
        brk.record_failure("pod disconnected", now_ts=T0 + 2)
        assert brk.is_open(now_ts=T0 + 2) is True
        d = led.can_dispatch(now_ts=T0 + 2, breaker=brk)
        assert d["allowed"] is False
        assert rnl.REASON_CIRCUIT_OPEN in d["reasons"]

    def test_record_dispatch_does_not_gate_but_tracks(self, tmp_path):
        led = _active_ledger(tmp_path, "rows", hourly_rate_usd=1.0)
        row = led.record_dispatch(0.25, task_id="t9", project_id="p1", run_id="r2",
                                  now_ts=T0 + 5)
        assert row["kind"] == "accrual"
        assert row["node_id"] == led.node_id
        assert row["task_id"] == "t9" and row["project_id"] == "p1" and row["run_id"] == "r2"
        assert row["est_cost_usd"] == 0.25
        snap = led.snapshot()
        assert len(snap["rows"]) == 1
        assert snap["last_active_at"] == T0 + 5  # dispatch resets idle
        kinds = [e["kind"] for e in snap["audit_events"]]
        assert kinds == ["activate", "dispatch_recorded"]

    def test_corrupt_ledger_fails_closed_everywhere(self, tmp_path):
        led = _active_ledger(tmp_path, "corrupt")
        led.path.write_text("{not json", encoding="utf-8", newline="\n")
        d = led.can_dispatch(now_ts=T0 + 1)
        assert d["allowed"] is False
        assert d["reasons"] == [rnl.REASON_LEDGER_UNREADABLE]
        w = led.evaluate_watchdog(now_ts=T0 + 1)
        assert w["unreadable"] is True and w["tripped"] is False and w["actions"] == []
        with pytest.raises(rnl.PilotLedgerError):
            led.enforce_watchdog(now_ts=T0 + 1)
        # A non-object JSON file is corrupt too.
        led.path.write_text("[1, 2, 3]", encoding="utf-8", newline="\n")
        with pytest.raises(rnl.PilotLedgerError):
            led.reload()

    @pytest.mark.parametrize("field,bad_val", [
        ("accrued_gpu_usd", "oops"),
        ("accrued_gpu_usd", None),
        ("accrued_gpu_usd", -50.0),
        ("accrued_gpu_usd", True),
        ("accrued_storage_usd", "bad"),
        ("accrued_storage_usd", -1.0),
        ("accrued_egress_usd", None),
        ("hard_cap_usd", 0.0),
        ("hard_cap_usd", -20.0),
        ("hard_cap_usd", "twenty"),
        ("dispatch_breaker_usd", 0.0),
        ("hourly_rate_usd", -0.5),
        ("wall_clock_ttl_sec", "never"),
        ("idle_kill_sec", -10),
        ("accrued_gpu_usd", 10**400),
        ("hard_cap_usd", 10**400),
    ])
    def test_tampered_numeric_field_fails_closed_never_resets_spend(self, tmp_path, field, bad_val):
        led = _active_ledger(tmp_path, f"tamper-{field}-{type(bad_val).__name__}")
        raw = json.loads(led.path.read_text(encoding="utf-8"))
        raw[field] = bad_val
        led.path.write_text(json.dumps(raw), encoding="utf-8", newline="\n")
        d = led.can_dispatch(now_ts=T0 + 1)
        assert d["allowed"] is False
        assert d["reasons"] == [rnl.REASON_LEDGER_UNREADABLE]
        w = led.evaluate_watchdog(now_ts=T0 + 1)
        assert w["unreadable"] is True and w["tripped"] is False
        with pytest.raises(rnl.PilotLedgerError):
            led.enforce_watchdog(now_ts=T0 + 1)

    @pytest.mark.parametrize("clock_field,bad_val", [
        ("started_at", None),
        ("started_at", "disabled"),
        ("started_at", True),
        ("last_active_at", None),
        ("last_active_at", "x"),
        ("started_at", 10**400),
    ])
    def test_active_ledger_missing_or_corrupt_clock_fails_closed(self, tmp_path, clock_field, bad_val):
        led = _active_ledger(tmp_path, f"clk-{clock_field}-{type(bad_val).__name__}")
        raw = json.loads(led.path.read_text(encoding="utf-8"))
        raw[clock_field] = bad_val
        led.path.write_text(json.dumps(raw), encoding="utf-8", newline="\n")
        d = led.can_dispatch(now_ts=T0 + 1)
        assert d["allowed"] is False
        assert d["reasons"] == [rnl.REASON_LEDGER_UNREADABLE]
        with pytest.raises(rnl.PilotLedgerError):
            led.enforce_watchdog(now_ts=T0 + 1)

    def test_telemetry_rejects_jwt_rpa_base64_and_overlong_id(self, tmp_path):
        jwt_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        b64_blob = "QWxhZGRpbjpvcGVuIHNlc2FtZSB0b2tlbiBwYXlsb2FkMTIzNDU2"
        for bad_rec in [
            {"node_id": "rented-basalt", "task_id": jwt_tok, "status": "ok"},
            {"node_id": "rented-basalt", "task_id": "rpa_1234567890abcdef", "status": "ok"},
            {"node_id": "rented-basalt", "task_id": b64_blob, "status": "ok"},
            {"node_id": "rented-basalt", "task_id": b64_blob + "&b", "status": "ok"},
            {"node_id": "rented-basalt", "task_id": "x" * 120, "status": "ok"},
            {"node_id": "rented-basalt", "task_id": "wp-1", "status": jwt_tok},
            {"node_id": "rented-basalt", "task_id": "wp-1", "status": "a" * 49},
            {"node_id": "rented-basalt", "task_id": "wp-1", "status": "ok/extra"},
        ]:
            assert rnl.record_coop_telemetry(bad_rec, state_dir=tmp_path) is None
        assert not rnl.default_telemetry_path(tmp_path).exists()


# ---------------------------------------------------------------------------
# 3. Enforcement line (b): watchdog triggers + enforce (drain + teardown)
# ---------------------------------------------------------------------------


class TestWatchdog:
    def test_budget_trigger_at_exactly_18(self, tmp_path):
        led = _active_ledger(tmp_path, "wb", hourly_rate_usd=1.0)
        _accrue_to(led, 17.99)
        w = led.evaluate_watchdog(now_ts=T0 + 100.0)
        assert w["tripped"] is False and w["reasons"] == []
        led.accrue_gpu(0.01 * 3600.0, now_ts=T0 + 100.0)
        w = led.evaluate_watchdog(now_ts=T0 + 100.0)
        assert w["tripped"] is True
        assert w["reasons"] == [rnl.TRIGGER_BUDGET]
        assert w["actions"] == ["drain", "teardown"]
        assert w["state"] == "active"
        assert w["unreadable"] is False

    def test_wall_clock_ttl_trigger_boundary(self, tmp_path):
        led = _active_ledger(tmp_path, "ttl")
        led.touch(now_ts=T0 + 14300.0)  # keep idle out of the window
        w = led.evaluate_watchdog(now_ts=T0 + 14399.0)
        assert w["tripped"] is False
        w = led.evaluate_watchdog(now_ts=T0 + 14400.0)
        assert w["tripped"] is True
        assert w["reasons"] == [rnl.TRIGGER_TTL]
        assert w["wall_clock_elapsed_sec"] == 14400.0

    def test_idle_trigger_boundary(self, tmp_path):
        led = _active_ledger(tmp_path, "idle")  # last_active = T0
        w = led.evaluate_watchdog(now_ts=T0 + 899.0)
        assert w["tripped"] is False
        w = led.evaluate_watchdog(now_ts=T0 + 900.0)
        assert w["tripped"] is True
        assert w["reasons"] == [rnl.TRIGGER_IDLE]
        assert w["idle_elapsed_sec"] == 900.0

    def test_combined_triggers(self, tmp_path):
        led = _active_ledger(tmp_path, "combo", hourly_rate_usd=1.0)
        _accrue_to(led, 18.0, now_ts=T0 + 20000.0)
        w = led.evaluate_watchdog(now_ts=T0 + 20000.0)
        assert set(w["reasons"]) == {rnl.TRIGGER_BUDGET, rnl.TRIGGER_TTL, rnl.TRIGGER_IDLE}

    def test_inactive_and_alarmed_ledgers_never_trip(self, tmp_path):
        led = _mk_ledger(tmp_path, "noTrip")
        w = led.evaluate_watchdog(now_ts=T0 + 10**6)
        assert w["tripped"] is False and w["reasons"] == [] and w["state"] == "inactive"
        # An alarmed (tripped) ledger with budget reached: reasons listed but
        # already being handled -> not tripped again, no actions.
        led2 = _active_ledger(tmp_path, "noTrip2", hourly_rate_usd=1.0)
        _accrue_to(led2, 18.0)
        led2.mark_alarmed({"failed_step": "stop_pod"}, now_ts=T0 + 1)
        w = led2.evaluate_watchdog(now_ts=T0 + 2)
        assert w["tripped"] is False and w["actions"] == []
        assert w["reasons"] == [rnl.TRIGGER_BUDGET]  # informational
        assert w["state"] == "tripped"

    def test_enforce_live_drains_and_terminates(self, tmp_path):
        led = _active_ledger(tmp_path, "enforce", hourly_rate_usd=1.0)
        _accrue_to(led, 18.0)
        hook = rnl.MockProviderHook()
        out = led.enforce_watchdog(now_ts=T0 + 100.0, provider_hook=hook, dry_run=False)
        assert out["action"] == "drain_teardown"
        assert out["state_mutated"] is True
        assert out["receipt"]["ok"] is True
        assert out["receipt"]["final_state"] == "terminated"
        assert hook.methods_called() == [
            "drain", "stop_pod", "terminate_pod", "revoke_token", "list_residual"]
        assert led.snapshot()["state"] == "terminated"
        kinds = [e["kind"] for e in led.snapshot()["audit_events"]]
        assert "drain" in kinds and "teardown_complete" in kinds

    def test_enforce_dry_run_mutates_nothing(self, tmp_path):
        led = _active_ledger(tmp_path, "enforceDry", hourly_rate_usd=1.0)
        _accrue_to(led, 18.0)
        hook = rnl.MockProviderHook()
        before_files, _ = _snapshot_files(led.path.parent)
        out = led.enforce_watchdog(now_ts=T0 + 100.0, provider_hook=hook)  # dry default
        assert out["action"] == "drain_teardown"
        assert out["state_mutated"] is False
        assert out["receipt"]["ok"] is True and out["receipt"]["dry_run"] is True
        assert hook.all_dry_run()
        assert led.snapshot()["state"] == "active"  # untouched
        after_files, _ = _snapshot_files(led.path.parent)
        # Only the audit trail grew (teardown_dry_run); the STATE is unchanged.
        assert after_files[led.path.name] != before_files[led.path.name]
        disk = json.loads(led.path.read_text(encoding="utf-8"))
        assert disk["state"] == "active"
        kinds = [e["kind"] for e in led.snapshot()["audit_events"]]
        assert "teardown_dry_run" in kinds and "drain" not in kinds

    def test_enforce_live_without_hook_raises_and_changes_nothing(self, tmp_path):
        led = _active_ledger(tmp_path, "enforceNoHook", hourly_rate_usd=1.0)
        _accrue_to(led, 18.0)
        with pytest.raises(rnl.PilotLifecycleError):
            led.enforce_watchdog(now_ts=T0 + 100.0, dry_run=False)
        # Fail-closed BEFORE any mutation: still active, no drain audit.
        assert led.snapshot()["state"] == "active"
        kinds = [e["kind"] for e in led.snapshot()["audit_events"]]
        assert "drain" not in kinds

    def test_enforce_ttl_and_idle_triggers_terminate_cleanly(self, tmp_path):
        # TTL-driven auto-kill.
        led = _active_ledger(tmp_path, "ttlKill")
        led.touch(now_ts=T0 + 14300.0)
        out = led.enforce_watchdog(now_ts=T0 + 14400.0,
                                   provider_hook=rnl.MockProviderHook(), dry_run=False)
        assert out["action"] == "drain_teardown"
        assert rnl.TRIGGER_TTL in out["decision"]["reasons"]
        assert out["receipt"]["ok"] is True
        assert led.snapshot()["state"] == "terminated"
        # Idle-driven auto-kill: activate at T0, no heartbeat, enforce at
        # T0+900 -> idle elapsed is exactly 900s (TTL is only 900s, fine).
        led2 = _active_ledger(tmp_path, "idleKill")
        out2 = led2.enforce_watchdog(now_ts=T0 + 900.0,
                                     provider_hook=rnl.MockProviderHook(), dry_run=False)
        assert out2["action"] == "drain_teardown"
        assert out2["decision"]["reasons"] == [rnl.TRIGGER_IDLE]
        assert out2["receipt"]["ok"] is True
        assert led2.snapshot()["state"] == "terminated"

    def test_enforce_none_when_healthy_and_idempotent_when_terminated(self, tmp_path):
        led = _active_ledger(tmp_path, "idempotent", hourly_rate_usd=1.0)
        out = led.enforce_watchdog(now_ts=T0 + 10.0, provider_hook=rnl.MockProviderHook())
        assert out["action"] == "none" and out["receipt"] is None
        assert led.snapshot()["state"] == "active"
        _accrue_to(led, 18.0)
        out = led.enforce_watchdog(now_ts=T0 + 20.0, provider_hook=rnl.MockProviderHook(),
                                   dry_run=False)
        assert out["receipt"]["ok"] and led.snapshot()["state"] == "terminated"
        hook2 = rnl.MockProviderHook()
        out2 = led.enforce_watchdog(now_ts=T0 + 30.0, provider_hook=hook2, dry_run=False)
        assert out2["action"] == "none" and out2["receipt"] is None
        assert hook2.calls == []

    def test_enforce_completes_interrupted_drain(self, tmp_path):
        led = _active_ledger(tmp_path, "recover")
        assert led.begin_drain(["manual"], now_ts=T0 + 1)
        w = led.evaluate_watchdog(now_ts=T0 + 2)
        assert w["tripped"] is False and w["state"] == "draining"
        # A draining ledger ALWAYS proceeds to teardown (crash recovery).
        out = led.enforce_watchdog(now_ts=T0 + 2, provider_hook=rnl.MockProviderHook(),
                                   dry_run=False)
        assert out["action"] == "drain_teardown"
        assert out["receipt"]["ok"] is True
        assert led.snapshot()["state"] == "terminated"
        # Dry-run enforcement on a draining ledger also mutates nothing.
        led2 = _active_ledger(tmp_path, "recover2")
        led2.begin_drain(["manual"], now_ts=T0 + 1)
        out2 = led2.enforce_watchdog(now_ts=T0 + 2, provider_hook=rnl.MockProviderHook())
        assert out2["state_mutated"] is False
        assert led2.snapshot()["state"] == "draining"

    def test_unreadable_ledger_enforce_raises(self, tmp_path):
        led = _active_ledger(tmp_path, "unreadableEnforce")
        led.path.write_text("garbage", encoding="utf-8", newline="\n")
        with pytest.raises(rnl.PilotLedgerError):
            led.enforce_watchdog(now_ts=T0 + 1)


# ---------------------------------------------------------------------------
# 4. Enforcement line (c): the 1-command teardown state machine
# ---------------------------------------------------------------------------


class TestTeardown:
    def test_dry_run_full_sequence_zero_side_effects(self, tmp_path):
        led = _active_ledger(tmp_path, "dry")
        hook = rnl.MockProviderHook()
        rec = led.teardown(hook, dry_run=True, now_ts=T0 + 10, reason="pre-test")
        assert rec["schema_version"] == rnl.TEARDOWN_SCHEMA_VERSION
        assert rec["ok"] is True and rec["dry_run"] is True
        assert rec["reason"] == "pre-test"
        assert rec["final_state"] == "terminated"  # what WOULD happen
        assert rec["residual"] == [] and rec["residual_verified"] is True
        assert [s["step"] for s in rec["steps"]] == [
            "drain", "stop_pod", "terminate_pod", "revoke_token", "verify_zero_residual"]
        assert all(s["status"] == "ok" for s in rec["steps"])
        assert hook.methods_called() == [
            "drain", "stop_pod", "terminate_pod", "revoke_token", "list_residual"]
        assert hook.all_dry_run()
        assert hook.calls[0][1]["timeout_s"] == rnl.DEFAULT_DRAIN_TIMEOUT_S
        # ZERO state mutation: disk + memory still active, audited as dry run.
        assert led.snapshot()["state"] == "active"
        disk = json.loads(led.path.read_text(encoding="utf-8"))
        assert disk["state"] == "active"
        kinds = [e["kind"] for e in disk["audit_events"]]
        assert "teardown_dry_run" in kinds and "teardown_complete" not in kinds

    def test_execute_terminates_with_real_calls(self, tmp_path):
        led = _active_ledger(tmp_path, "exec", hourly_rate_usd=1.0)
        _accrue_to(led, 5.0)
        hook = rnl.MockProviderHook()
        rec = led.teardown(hook, dry_run=False, now_ts=T0 + 10, reason="ceo-kill")
        assert rec["ok"] is True and rec["dry_run"] is False
        assert rec["final_state"] == "terminated" and rec["reason"] == "ceo-kill"
        assert hook.methods_called() == [
            "drain", "stop_pod", "terminate_pod", "revoke_token", "list_residual"]
        assert all(kw.get("dry_run") is False for _, kw in hook.calls)
        assert led.snapshot()["state"] == "terminated"
        events = led.snapshot()["audit_events"]
        complete = [e for e in events if e["kind"] == "teardown_complete"]
        assert len(complete) == 1
        detail = complete[0]["detail"]
        assert detail["receipt_ok"] is True
        assert detail["final_totals"]["total_estimated_usd"] == pytest.approx(5.0)
        assert detail["final_totals"]["hard_cap_usd"] == 20.0

    def test_execute_without_hook_raises_fail_closed(self, tmp_path):
        led = _active_ledger(tmp_path, "noHook")
        with pytest.raises(rnl.PilotLifecycleError):
            led.teardown(None, dry_run=False)
        assert led.snapshot()["state"] == "active"
        hook = rnl.MockProviderHook()
        rec = led.teardown(hook, dry_run=True)  # dry-run default needs no hook
        assert rec["ok"] is True

    def test_stop_failure_parks_alarmed_never_clean(self, tmp_path):
        led = _active_ledger(tmp_path, "stopFail")
        hook = rnl.MockProviderHook(fail_on=("stop_pod",))
        rec = led.teardown(hook, dry_run=False, now_ts=T0 + 10)
        assert rec["ok"] is False
        assert rec["final_state"] == "tripped"
        steps = {s["step"]: s for s in rec["steps"]}
        assert steps["drain"]["status"] == "ok"
        assert steps["stop_pod"]["status"] == "failed"
        for name in ("terminate_pod", "revoke_token", "verify_zero_residual"):
            assert steps[name]["status"] == "skipped"
        assert rec["residual_verified"] is False
        assert led.snapshot()["state"] == "tripped"  # alarmed, never silently clean
        events = led.snapshot()["audit_events"]
        failed = [e for e in events if e["kind"] == "teardown_failed"]
        assert len(failed) == 1
        assert failed[0]["detail"]["failed_step"] == "stop_pod"

    def test_revoke_failure_alarms_and_skips_verify(self, tmp_path):
        led = _active_ledger(tmp_path, "revokeFail")
        hook = rnl.MockProviderHook(fail_on=("revoke_token",))
        rec = led.teardown(hook, dry_run=False, now_ts=T0 + 10)
        assert rec["ok"] is False
        steps = {s["step"]: s["status"] for s in rec["steps"]}
        assert steps["terminate_pod"] == "ok"
        assert steps["revoke_token"] == "failed"
        assert steps["verify_zero_residual"] == "skipped"
        assert led.snapshot()["state"] == "tripped"

    def test_residual_resources_alarm(self, tmp_path):
        led = _active_ledger(tmp_path, "residual")
        hook = rnl.MockProviderHook(residual=("vol-5090-data", "pod-xyz"))
        rec = led.teardown(hook, dry_run=False, now_ts=T0 + 10)
        assert rec["ok"] is False
        assert rec["residual"] == ["vol-5090-data", "pod-xyz"]
        assert rec["residual_verified"] is False
        verify_step = rec["steps"][-1]
        assert verify_step["step"] == "verify_zero_residual"
        assert verify_step["status"] == "ok"  # the SCAN ran; the result alarms
        assert verify_step["residual"] == ["vol-5090-data", "pod-xyz"]
        assert led.snapshot()["state"] == "tripped"
        failed = [e for e in led.snapshot()["audit_events"] if e["kind"] == "teardown_failed"]
        assert failed[0]["detail"]["residual"] == ["vol-5090-data", "pod-xyz"]

    def test_dry_run_failure_audits_but_state_unchanged(self, tmp_path):
        led = _active_ledger(tmp_path, "dryFail")
        hook = rnl.MockProviderHook(fail_on=("terminate_pod",))
        rec = led.teardown(hook, dry_run=True, now_ts=T0 + 10)
        assert rec["ok"] is False and rec["dry_run"] is True
        assert led.snapshot()["state"] == "active"  # a dry run never alarms state
        kinds = [e["kind"] for e in led.snapshot()["audit_events"]]
        assert "teardown_dry_run_failed" in kinds
        assert "teardown_failed" not in kinds

    def test_raising_hook_is_a_failed_step_not_silence(self, tmp_path):
        class BoomHook:
            def drain(self, *, timeout_s=120.0, dry_run=True):
                return {"ok": True, "detail": "ok"}

            def stop_pod(self, *, dry_run=True):
                raise RuntimeError("boom")

            def terminate_pod(self, *, dry_run=True):
                raise AssertionError("must not be reached")

            def revoke_token(self, *, dry_run=True):
                raise AssertionError("must not be reached")

            def list_residual(self, *, dry_run=True):
                raise AssertionError("must not be reached")

        led = _active_ledger(tmp_path, "boom")
        rec = led.teardown(BoomHook(), dry_run=False, now_ts=T0 + 10)
        assert rec["ok"] is False
        steps = {s["step"]: s for s in rec["steps"]}
        assert steps["stop_pod"]["status"] == "failed"
        assert "RuntimeError: boom" in steps["stop_pod"]["detail"]
        assert steps["terminate_pod"]["status"] == "skipped"
        assert led.snapshot()["state"] == "tripped"

    def test_missing_hook_method_fails_closed(self, tmp_path):
        class PartialHook:
            def drain(self, *, timeout_s=120.0, dry_run=True):
                return {"ok": True, "detail": "ok"}

            def stop_pod(self, *, dry_run=True):
                return {"ok": True, "detail": "ok"}

            def terminate_pod(self, *, dry_run=True):
                return {"ok": True, "detail": "ok"}

            def revoke_token(self, *, dry_run=True):
                return {"ok": True, "detail": "ok"}
            # no list_residual

        led = _active_ledger(tmp_path, "partial")
        rec = led.teardown(PartialHook(), dry_run=False, now_ts=T0 + 10)
        assert rec["ok"] is False
        verify = rec["steps"][-1]
        assert verify["step"] == "verify_zero_residual"
        assert verify["status"] == "failed"
        assert "AttributeError" in verify["detail"]
        assert rec["residual_verified"] is False
        assert led.snapshot()["state"] == "tripped"

    def test_bare_bool_hook_results_accepted(self, tmp_path):
        class TrueHook:
            def drain(self, *, timeout_s=120.0, dry_run=True):
                return True

            def stop_pod(self, *, dry_run=True):
                return True

            def terminate_pod(self, *, dry_run=True):
                return True

            def revoke_token(self, *, dry_run=True):
                return True

            def list_residual(self, *, dry_run=True):
                return True

        led = _active_ledger(tmp_path, "boolHook")
        rec = led.teardown(TrueHook(), dry_run=False, now_ts=T0 + 10)
        assert rec["ok"] is True and rec["residual"] == []
        assert led.snapshot()["state"] == "terminated"

    def test_already_terminated_is_idempotent(self, tmp_path):
        led = _active_ledger(tmp_path, "twice")
        first = led.teardown(rnl.MockProviderHook(), dry_run=False, now_ts=T0 + 1)
        assert first["ok"] is True
        hook2 = rnl.MockProviderHook()
        second = led.teardown(hook2, dry_run=False, now_ts=T0 + 2, reason="again")
        assert second["ok"] is True
        assert second["reason"] == "again"
        assert all(s["status"] == "skipped" for s in second["steps"])
        assert hook2.calls == []  # no provider work repeated
        kinds = [e["kind"] for e in led.snapshot()["audit_events"]]
        assert kinds.count("teardown_complete") == 1
        assert kinds.count("teardown_already_terminated") == 1

    def test_concurrent_teardown_serializes(self, tmp_path):
        led = _active_ledger(tmp_path, "race")
        barrier = threading.Barrier(2)
        hooks = [rnl.MockProviderHook(), rnl.MockProviderHook()]
        receipts: list = []

        def _worker(hook):
            barrier.wait(timeout=10)
            receipts.append(led.teardown(hook, dry_run=False, now_ts=T0 + 5))

        threads = [threading.Thread(target=_worker, args=(h,)) for h in hooks]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert len(receipts) == 2
        assert all(r["ok"] for r in receipts)
        assert led.snapshot()["state"] == "terminated"
        kinds = [e["kind"] for e in led.snapshot()["audit_events"]]
        assert kinds.count("teardown_complete") == 1
        assert kinds.count("teardown_already_terminated") == 1
        # The provider was torn down exactly once.
        total_calls = sum(len(h.calls) for h in hooks)
        assert total_calls == 5


# ---------------------------------------------------------------------------
# 5. Health circuit breaker (spec §3.7): instant local-basalt fallback
# ---------------------------------------------------------------------------


class TestCircuitBreaker:
    def test_opens_on_two_consecutive_failures(self):
        brk = rnl.HealthCircuitBreaker()
        assert brk.effective_state(T0) == "closed"
        brk.record_failure("probe timeout", now_ts=T0 + 1)
        assert brk.is_open(now_ts=T0 + 1) is False  # 1 < threshold 2
        brk.record_failure("pod disconnected", now_ts=T0 + 2)
        assert brk.is_open(now_ts=T0 + 2) is True
        assert brk.allow_request(now_ts=T0 + 2) is False

    def test_route_decision_fallback_is_instant_and_explicit(self):
        brk = rnl.HealthCircuitBreaker()
        brk.record_failure("pod error", now_ts=T0 + 1)
        brk.record_failure("pod disconnected", now_ts=T0 + 2)
        d = brk.route_decision(now_ts=T0 + 2)
        assert d["allowed"] is False
        assert d["route"] is None
        assert d["fallback_route"] == "local-basalt"  # zero hung slots
        assert d["spillover_reason"] == "rented_node_unhealthy"
        assert d["state"] == "open"
        assert d["consecutive_failures"] == 2
        assert d["last_failure_detail"] == "pod disconnected"

    def test_closed_circuit_routes_to_rented(self):
        brk = rnl.HealthCircuitBreaker()
        d = brk.route_decision(now_ts=T0)
        assert d["allowed"] is True
        assert d["route"] == "rented-basalt"
        assert d["fallback_route"] is None and d["spillover_reason"] is None

    def test_success_resets_consecutive_failures(self):
        brk = rnl.HealthCircuitBreaker()
        brk.record_failure("probe timeout", now_ts=T0 + 1)
        brk.record_success(now_ts=T0 + 2)
        brk.record_failure("probe timeout", now_ts=T0 + 3)
        assert brk.is_open(now_ts=T0 + 3) is False  # back to 1 consecutive
        brk.record_failure("pod disconnected", now_ts=T0 + 4)
        assert brk.is_open(now_ts=T0 + 4) is True

    def test_half_open_allows_exactly_one_probe_then_closes(self):
        brk = rnl.HealthCircuitBreaker(cooldown_sec=60.0)
        brk.record_failure("pod error", now_ts=T0 + 100)
        brk.record_failure("pod error", now_ts=T0 + 101)  # opened_at = T0+101
        assert brk.effective_state(T0 + 160) == "open"  # 59 < 60
        assert brk.effective_state(T0 + 161) == "half_open"
        assert brk.allow_request(now_ts=T0 + 161) is True  # the ONE probe
        assert brk.allow_request(now_ts=T0 + 161) is False  # no second probe
        brk.record_success(now_ts=T0 + 162)
        assert brk.effective_state(T0 + 162) == "closed"
        assert brk.allow_request(now_ts=T0 + 162) is True
        assert brk.snapshot()["consecutive_failures"] == 0

    def test_half_open_failure_reopens_with_fresh_cooldown(self):
        brk = rnl.HealthCircuitBreaker(cooldown_sec=60.0)
        brk.record_failure("pod error", now_ts=T0 + 100)
        brk.record_failure("pod error", now_ts=T0 + 101)
        assert brk.effective_state(T0 + 161) == "half_open"
        assert brk.allow_request(now_ts=T0 + 161) is True
        brk.record_failure("still sick", now_ts=T0 + 162)
        assert brk.effective_state(T0 + 162) == "open"
        assert brk.allow_request(now_ts=T0 + 162) is False
        assert brk.effective_state(T0 + 221) == "open"  # 59s into new cooldown
        assert brk.effective_state(T0 + 222) == "half_open"
        assert brk.allow_request(now_ts=T0 + 222) is True

    def test_custom_threshold(self):
        brk = rnl.HealthCircuitBreaker(failure_threshold=3)
        brk.record_failure("x", now_ts=T0 + 1)
        brk.record_failure("x", now_ts=T0 + 2)
        assert brk.is_open(now_ts=T0 + 2) is False
        brk.record_failure("x", now_ts=T0 + 3)
        assert brk.is_open(now_ts=T0 + 3) is True

    def test_invalid_construction_rejected(self):
        with pytest.raises(ValueError):
            rnl.HealthCircuitBreaker(failure_threshold=0)
        with pytest.raises(ValueError):
            rnl.HealthCircuitBreaker(cooldown_sec=-1.0)

    def test_snapshot_shape(self):
        brk = rnl.HealthCircuitBreaker(name="t", cooldown_sec=30.0)
        brk.record_failure("pod error", now_ts=T0 + 1)
        brk.record_failure("pod disconnected", now_ts=T0 + 2)
        snap = brk.snapshot()
        assert snap["name"] == "t"
        assert snap["state"] == "open"
        assert snap["failure_threshold"] == 2
        assert snap["cooldown_sec"] == 30.0
        assert snap["consecutive_failures"] == 2
        assert snap["opened_at"] == rnl.utc_now_iso(T0 + 2)
        assert snap["last_failure_detail"] == "pod disconnected"
        assert snap["fallback_route"] == "local-basalt"
        assert snap["probe_in_flight"] is False

    def test_default_breaker_is_process_global(self):
        rnl.reset_default_breaker()
        try:
            b1 = rnl.get_default_breaker()
            assert b1 is rnl.get_default_breaker()
            assert b1.name == "rented-basalt"
            b1.record_failure("pod error", now_ts=None)
            b1.record_failure("pod disconnected", now_ts=None)
            assert rnl.get_default_breaker().is_open() is True
        finally:
            rnl.reset_default_breaker()
        assert rnl.get_default_breaker().is_open() is False  # fresh again
        rnl.reset_default_breaker()


# ---------------------------------------------------------------------------
# 6. Metadata-only coop telemetry (spec §5.2): strict rejection + stripping
# ---------------------------------------------------------------------------


class TestTelemetry:
    def test_full_record_written_with_schema(self, tmp_path):
        w = rnl.record_coop_telemetry(_tel_record(), state_dir=tmp_path, now_ts=T0)
        assert w is not None
        assert w["schema_version"] == rnl.TELEMETRY_SCHEMA_VERSION
        assert w["node_id"] == "rented-5090-p0" and w["task_id"] == "task-1"
        assert w["tokens_in"] == 1200.0 and w["tokens_out"] == 340.0
        assert w["prefix_hit_rate"] == 0.42 and w["ttft_ms"] == 87.5
        rows = rnl.read_coop_telemetry(state_dir=tmp_path)
        assert len(rows) == 1 and rows[0] == w
        raw = (tmp_path / rnl.TELEMETRY_FILENAME).read_text(encoding="utf-8")
        assert raw.count("\n") == 1 and raw.endswith("\n") and "\r" not in raw

    def test_timestamp_defaults_to_now_utc(self, tmp_path):
        w = rnl.record_coop_telemetry({"node_id": "n", "task_id": "t"},
                                      state_dir=tmp_path, now_ts=T0)
        assert w["timestamp"] == rnl.utc_now_iso(T0)
        assert w["timestamp"].endswith("Z")

    def test_prompt_response_and_content_keys_rejected(self, tmp_path):
        for i, key in enumerate(("prompt", "prompts", "messages", "message",
                                 "response", "responses", "completion", "content",
                                 "text", "system_prompt")):
            rec = _tel_record()
            rec[key] = "SECRET PROMPT TEXT"
            assert rnl.sanitize_telemetry_record(rec) is None, key
            assert rnl.record_coop_telemetry(rec, state_dir=tmp_path / f"rej{i}") is None, key
        # A rejected record is NEVER written anywhere.
        for i in range(10):
            assert not (tmp_path / f"rej{i}" / rnl.TELEMETRY_FILENAME).exists()

    def test_forbidden_keys_are_case_and_spacing_insensitive(self):
        assert rnl.sanitize_telemetry_record(_tel_record(Prompt="x")) is None
        assert rnl.sanitize_telemetry_record(_tel_record(**{" PROMPT ": "x"})) is None
        assert rnl.sanitize_telemetry_record(_tel_record(**{"tool-input": "x"})) is None
        assert rnl.sanitize_telemetry_record(_tel_record(**{"API-Key": "x"})) is None

    def test_secret_fields_rejected(self):
        for key in ("api_key", "apikey", "token", "password", "secret",
                    "authorization", "bearer", "cookie", "private_key",
                    "credentials", "env", "headers", "session"):
            rec = _tel_record()
            rec[key] = "sk-ant-api03-xxxxxxxxxxxx"
            assert rnl.sanitize_telemetry_record(rec) is None, key

    def test_repo_path_fields_rejected(self):
        for key in ("repo", "repo_path", "repository", "cwd", "path",
                    "file_path", "worktree", "directory", "log", "stdout"):
            rec = _tel_record()
            rec[key] = "C:\\code\\secret-repo"
            assert rnl.sanitize_telemetry_record(rec) is None, key

    def test_secret_shaped_values_rejected_in_allowed_fields(self):
        assert rnl.sanitize_telemetry_record(
            _tel_record(task_id="sk-ant-api03-abcdefgh12345678")) is None
        assert rnl.sanitize_telemetry_record(
            _tel_record(node_id="Bearer abcdefghijklmnopqrstuvwxyz")) is None
        assert rnl.sanitize_telemetry_record(
            _tel_record(status="ghp_" + "a" * 20)) is None
        assert rnl.sanitize_telemetry_record(
            _tel_record(task_id="-----BEGIN OPENSSH PRIVATE KEY-----")) is None

    def test_path_shaped_values_rejected_in_id_fields(self):
        assert rnl.sanitize_telemetry_record(
            _tel_record(task_id="C:\\Users\\Dion\\repo")) is None
        assert rnl.sanitize_telemetry_record(_tel_record(task_id="/home/dion/proj")) is None
        assert rnl.sanitize_telemetry_record(_tel_record(node_id="~/repo")) is None
        assert rnl.sanitize_telemetry_record(_tel_record(status="done/cancelled")) is None

    def test_unknown_keys_stripped(self):
        rec = _tel_record()
        rec["notes"] = "strip me"
        rec["extra_field"] = 1
        w = rnl.sanitize_telemetry_record(rec, now_ts=T0)
        assert w is not None
        assert "notes" not in w and "extra_field" not in w
        assert set(w) == set(rnl.TELEMETRY_ALLOWED_FIELDS)

    def test_numeric_coercion(self):
        w = rnl.sanitize_telemetry_record(
            {"node_id": "n", "tokens_in": "1200", "tokens_out": "abc",
             "ttft_ms": True, "prefix_hit_rate": float("inf"), "tok_per_s": 12.5},
            now_ts=T0,
        )
        assert w["tokens_in"] == 1200.0
        assert w["tokens_out"] is None
        assert w["ttft_ms"] is None  # bool is never a number
        assert w["prefix_hit_rate"] is None  # inf is not finite
        assert w["tok_per_s"] == 12.5

    def test_non_dict_records_rejected(self, tmp_path):
        for bad in ("hello", None, 42, [1, 2], {"node_id": "n", 5: "x"}):
            assert rnl.sanitize_telemetry_record(bad) is None
            assert rnl.record_coop_telemetry(bad, state_dir=tmp_path) is None
        assert not (tmp_path / rnl.TELEMETRY_FILENAME).exists()

    def test_append_only_order_preserved(self, tmp_path):
        for i in range(3):
            w = rnl.record_coop_telemetry(_tel_record(task_id=f"task-{i}"),
                                          state_dir=tmp_path, now_ts=T0 + i)
            assert w is not None
        rows = rnl.read_coop_telemetry(state_dir=tmp_path)
        assert [r["task_id"] for r in rows] == ["task-0", "task-1", "task-2"]
        rows2 = rnl.read_coop_telemetry(state_dir=tmp_path, limit=2)
        assert len(rows2) == 2

    def test_read_tolerates_malformed_lines(self, tmp_path):
        d = tmp_path / "tolerant"
        d.mkdir()
        p = d / rnl.TELEMETRY_FILENAME
        p.write_text(
            json.dumps({"node_id": "n", "task_id": "ok"}) + "\n"
            + "not json{\n"
            + "[1,2]\n"
            + "\n",
            encoding="utf-8", newline="\n",
        )
        rows = rnl.read_coop_telemetry(state_dir=d)
        assert len(rows) == 1 and rows[0]["task_id"] == "ok"

    def test_no_prompt_text_ever_reaches_the_file(self, tmp_path):
        marker = "SUPER-SECRET-PROMPT-TEXT"
        rnl.record_coop_telemetry(_tel_record(task_id="clean-1"), state_dir=tmp_path)
        assert rnl.record_coop_telemetry(
            _tel_record(task_id="dirty", prompt=marker), state_dir=tmp_path) is None
        raw = (tmp_path / rnl.TELEMETRY_FILENAME).read_text(encoding="utf-8")
        assert marker not in raw
        assert '"prompt"' not in raw
        assert raw.count("\n") == 1


# ---------------------------------------------------------------------------
# 7. Ledger persistence, tamper resistance & thread safety
# ---------------------------------------------------------------------------


class TestLedgerPersistence:
    def test_roundtrip_across_instances(self, tmp_path):
        d = pathlib.Path(tmp_path) / "rt"
        led1 = rnl.PilotBudgetLedger(state_dir=d, hourly_rate_usd=1.0)
        led1.activate(now_ts=T0)
        led1.accrue_gpu(3600.0, now_ts=T0)  # 1.0
        led1.record_dispatch(0.5, task_id="t1", now_ts=T0 + 1)
        led1.touch(now_ts=T0 + 1)
        led2 = rnl.PilotBudgetLedger(state_dir=d, hourly_rate_usd=99.0)  # disk wins
        snap = led2.snapshot()
        assert snap["state"] == "active"
        assert snap["hourly_rate_usd"] == 1.0
        assert snap["total_estimated_usd"] == pytest.approx(1.0)
        assert len(snap["rows"]) == 1
        led2.accrue_gpu(3600.0, now_ts=T0 + 2)  # +1.0 at the DISK rate
        assert led2.snapshot()["total_estimated_usd"] == pytest.approx(2.0)

    def test_total_always_recomputed_from_components(self, tmp_path):
        led = _active_ledger(tmp_path, "recompute", hourly_rate_usd=1.0)
        led.accrue_gpu(5.0 * 3600.0, now_ts=T0)
        data = json.loads(led.path.read_text(encoding="utf-8"))
        data["total_estimated_usd"] = 999.0  # tamper with the total
        led.path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        led2 = rnl.PilotBudgetLedger(state_dir=led.path.parent)
        assert led2.snapshot()["total_estimated_usd"] == pytest.approx(5.0)

    def test_unknown_state_normalized_to_inactive(self, tmp_path):
        led = _active_ledger(tmp_path, "bogus")
        data = json.loads(led.path.read_text(encoding="utf-8"))
        data["state"] = "bogus-state"
        led.path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        led2 = rnl.PilotBudgetLedger(state_dir=led.path.parent)
        assert led2.snapshot()["state"] == "inactive"
        assert led2.activate(now_ts=T0) is True

    def test_activate_validates_config(self, tmp_path):
        led = rnl.PilotBudgetLedger(state_dir=tmp_path / "badcfg", hard_cap_usd=5.0,
                                    dispatch_breaker_usd=10.0)
        with pytest.raises(rnl.PilotLifecycleError):
            led.activate(now_ts=T0)
        assert led.snapshot()["state"] == "inactive"

    def test_activate_idempotent_and_state_machine(self, tmp_path):
        led = _active_ledger(tmp_path, "lifecycle")
        started = led.snapshot()["started_at"]
        assert led.activate(now_ts=T0 + 5) is True  # idempotent while active
        assert led.snapshot()["started_at"] == started  # wall clock NOT restarted
        assert led.begin_drain(["x"], now_ts=T0 + 6) is True
        assert led.begin_drain(["y"], now_ts=T0 + 7) is True  # idempotent
        assert led.activate(now_ts=T0 + 8) is False  # draining refuses
        kinds = [e["kind"] for e in led.snapshot()["audit_events"]]
        assert kinds.count("drain") == 1  # second begin_drain audited nothing

    def test_audit_events_are_append_only_and_ordered(self, tmp_path):
        led = _active_ledger(tmp_path, "audit", hourly_rate_usd=1.0)
        led.accrue_gpu(3600.0, now_ts=T0 + 1)
        led.record_dispatch(0.1, task_id="t", now_ts=T0 + 2)
        led.begin_drain(["test"], now_ts=T0 + 3)
        led.teardown(rnl.MockProviderHook(), dry_run=False, now_ts=T0 + 4)
        kinds = [e["kind"] for e in led.snapshot()["audit_events"]]
        assert kinds == ["activate", "accrual", "dispatch_recorded", "drain",
                         "teardown_complete"]
        for e in led.snapshot()["audit_events"]:
            assert set(e) == {"ts", "epoch", "kind", "detail"}
            assert e["ts"].endswith("Z")

    def test_thread_safe_accrual_is_exact(self, tmp_path):
        led = rnl.PilotBudgetLedger(state_dir=tmp_path / "threads",
                                    hourly_rate_usd=3600.0)  # 1s = $1
        assert led.activate(now_ts=T0)
        errors: list = []

        def _worker():
            try:
                for _ in range(25):
                    led.accrue_gpu(1.0, now_ts=T0)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not errors
        assert led.snapshot()["total_estimated_usd"] == pytest.approx(200.0, abs=1e-9)

    def test_storage_and_egress_math(self, tmp_path):
        led = _active_ledger(tmp_path, "storage", storage_gb_rate=0.10,
                             egress_gb_rate=0.05)
        led.accrue_storage(100.0, rnl.SECONDS_PER_GB_MONTH, now_ts=T0)  # 100*0.10
        assert led.snapshot()["accrued_storage_usd"] == pytest.approx(10.0)
        led.accrue_egress(2.0)  # 2 * 0.05
        assert led.snapshot()["accrued_egress_usd"] == pytest.approx(0.1)
        snap = led.snapshot()
        assert snap["total_estimated_usd"] == pytest.approx(10.1)
        assert snap["storage_gb"] == 100.0 and snap["egress_gb"] == 2.0

    def test_accrual_input_validation(self, tmp_path):
        led = _active_ledger(tmp_path, "accrueBad")
        for bad in (-1.0, "x", None, float("inf"), float("nan"), True):
            with pytest.raises(ValueError):
                led.accrue_gpu(bad, now_ts=T0)
            with pytest.raises(ValueError):
                led.accrue_egress(bad, now_ts=T0)
        with pytest.raises(ValueError):
            led.accrue_storage(1.0, -5.0, now_ts=T0)
        assert led.snapshot()["total_estimated_usd"] == 0.0

    def test_snapshot_is_a_defensive_copy(self, tmp_path):
        led = _active_ledger(tmp_path, "copy")
        snap = led.snapshot()
        snap["state"] = "hacked"
        snap["rows"].append({"kind": "fake"})
        assert led.snapshot()["state"] == "active"
        assert led.snapshot()["rows"] == []


# ---------------------------------------------------------------------------
# 8. Status snapshot (pure) + GET endpoint (HTTP), read-only contract
# ---------------------------------------------------------------------------


class TestStatusSnapshot:
    def test_snapshot_contract(self, tmp_path):
        snap_dir = tmp_path / "snap"  # _mk_ledger's subdirectory for name="snap"
        led = _active_ledger(tmp_path, "snap", hourly_rate_usd=1.0)
        assert led.path.parent == snap_dir
        led.accrue_gpu(3600.0, now_ts=T0)  # 1.0
        rnl.record_coop_telemetry({"node_id": "n", "task_id": "t"}, state_dir=snap_dir,
                                  now_ts=T0)
        brk = rnl.HealthCircuitBreaker(name="t")
        snap = rnl.build_status_snapshot(state_dir=snap_dir, breaker=brk, now_ts=T0 + 100)
        assert snap["schema_version"] == rnl.STATUS_SCHEMA_VERSION
        assert snap["node_id"] == rnl.DEFAULT_NODE_ID
        assert snap["provider"] == rnl.DEFAULT_PROVIDER
        assert snap["state"] == "active"
        assert snap["ledger_path"] == str(snap_dir / rnl.LEDGER_FILENAME)
        assert snap["generated_at"] == rnl.utc_now_iso(T0 + 100)
        budget = snap["budget"]
        assert budget["hard_cap_usd"] == 20.0 and budget["dispatch_breaker_usd"] == 18.0
        assert budget["total_estimated_usd"] == pytest.approx(1.0)
        assert budget["utilization_pct_of_hard_cap"] == pytest.approx(5.0)
        assert budget["rows"] == 0 and budget["audit_events"] >= 2
        clock = snap["clock"]
        assert clock["started_at"] == T0 and clock["wall_clock_ttl_sec"] == 14400
        assert clock["idle_kill_sec"] == 900
        assert clock["wall_clock_elapsed_sec"] == 100.0
        assert clock["idle_elapsed_sec"] == 100.0
        assert snap["watchdog"]["tripped"] is False
        assert snap["circuit_breaker"]["name"] == "t"
        assert snap["coop_telemetry"]["records"] == 1
        assert snap["coop_telemetry"]["path"] == str(snap_dir / rnl.TELEMETRY_FILENAME)
        assert snap["secrets_exposed"] is False

    def test_snapshot_is_fresh_from_disk(self, tmp_path):
        d = pathlib.Path(tmp_path) / "fresh"
        led1 = rnl.PilotBudgetLedger(state_dir=d)
        led1.activate(now_ts=T0)
        assert rnl.build_status_snapshot(state_dir=d, now_ts=T0)["state"] == "active"
        led1.teardown(rnl.MockProviderHook(), dry_run=False, now_ts=T0 + 1)
        snap2 = rnl.build_status_snapshot(state_dir=d, now_ts=T0 + 2)
        assert snap2["state"] == "terminated"  # another process wrote; we re-read

    def test_snapshot_reports_default_breaker(self, tmp_path):
        rnl.reset_default_breaker()
        try:
            brk = rnl.get_default_breaker()
            brk.record_failure("pod error", now_ts=None)
            brk.record_failure("pod disconnected", now_ts=None)
            snap = rnl.build_status_snapshot(state_dir=tmp_path / "x", now_ts=None)
            assert snap["circuit_breaker"]["state"] == "open"
            assert snap["circuit_breaker"]["fallback_route"] == "local-basalt"
        finally:
            rnl.reset_default_breaker()

    def test_snapshot_corrupt_ledger_raises(self, tmp_path):
        d = pathlib.Path(tmp_path) / "corrupt"
        d.mkdir()
        (d / rnl.LEDGER_FILENAME).write_text("{oops", encoding="utf-8", newline="\n")
        with pytest.raises(rnl.PilotLedgerError):
            rnl.build_status_snapshot(state_dir=d)


class TestPilotStatusEndpoint:
    def test_unauthenticated_is_401(self, h):
        status, resp, _ = h.get_status(headers={})
        assert status == 401
        assert resp["code"] == "human_auth_required"

    def test_invalid_bearer_is_401(self, h):
        status, resp, _ = h.get_status(headers={"Authorization": "Bearer not-a-real-token"})
        assert status == 401
        assert resp["code"] == "invalid_thread_token"

    def test_agent_token_200_contract(self, h):
        h.seed_active_ledger()
        status, resp, _ = h.get_status(headers=h._agent_headers())
        assert status == 200
        assert resp["ok"] is True
        assert resp["schema_version"] == rnl.STATUS_SCHEMA_VERSION
        assert resp["state"] == "active"
        assert resp["budget"]["total_estimated_usd"] == pytest.approx(1.0)
        assert resp["budget"]["hard_cap_usd"] == 20.0
        assert resp["budget"]["dispatch_breaker_usd"] == 18.0
        assert resp["watchdog"]["tripped"] is False
        assert resp["circuit_breaker"]["fallback_route"] == "local-basalt"
        assert resp["circuit_breaker"]["state"] == "closed"
        assert resp["coop_telemetry"]["records"] == 1
        assert resp["secrets_exposed"] is False
        assert resp["caller"] == {"kind": "agent", "tier": "pup"}
        assert resp["ledger_path"] == str(h.pilot_dir / rnl.LEDGER_FILENAME)

    def test_human_session_header_200(self, h):
        status, resp, _ = h.get_status()  # default headers = human session token
        assert status == 200
        assert resp["ok"] is True
        assert resp["caller"] == {"kind": "human", "tier": "human"}

    def test_get_is_strictly_read_only(self, h):
        h.seed_active_ledger()
        before = _snapshot_files(h.pilot_dir)
        h.get_status(headers=h._agent_headers())
        h.get_status(headers=h._agent_headers())
        after = _snapshot_files(h.pilot_dir)
        assert before == after  # no bytes, no new files, no dir changes

    def test_watchdog_reported_but_never_applied(self, h):
        led = rnl.PilotBudgetLedger(state_dir=h.pilot_dir)
        led.activate(now_ts=T0)
        data = json.loads(led.path.read_text(encoding="utf-8"))
        data["started_at"] = T0 - 200_000  # stale: TTL + idle both exceeded
        data["last_active_at"] = T0 - 200_000
        led.path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
        before = led.path.read_bytes()
        status, resp, _ = h.get_status(headers=h._agent_headers())
        assert status == 200
        assert resp["state"] == "active"  # NOT drained/terminated by a GET
        assert resp["watchdog"]["tripped"] is True
        assert set(resp["watchdog"]["reasons"]) >= {
            rnl.TRIGGER_TTL, rnl.TRIGGER_IDLE}
        assert led.path.read_bytes() == before  # byte-identical

    def test_corrupt_ledger_is_503(self, h):
        (h.pilot_dir / rnl.LEDGER_FILENAME).write_text("{garbage", encoding="utf-8",
                                                       newline="\n")
        status, resp, _ = h.get_status(headers=h._agent_headers())
        assert status == 503
        assert resp["ok"] is False
        assert resp["code"] == rnl.REASON_LEDGER_UNREADABLE

    def test_subpaths_and_neighbors_404(self, h):
        for path in ("/api/pilot/rented-5090/status/extra",
                     "/api/pilot/rented-5090",
                     "/api/pilot/nope",
                     "/api/pilot"):
            status, resp, _ = h._req("GET", path, headers=h._agent_headers())
            assert status == 404, path
            assert resp["code"] == "not_found", path

    def test_no_mutating_spend_route_exists(self, h):
        h.seed_active_ledger()
        before = _snapshot_files(h.pilot_dir)
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            status, resp, _ = h._req(method, "/api/pilot/rented-5090/status",
                                     body={}, headers=h._agent_headers())
            assert status != 200, method
            assert not (isinstance(resp, dict) and resp.get("ok") is True), method
        after = _snapshot_files(h.pilot_dir)
        assert before == after  # nothing mutated by any method

    def test_payload_exposes_no_secrets(self, h):
        h.seed_active_ledger()
        other_token = _server._issue_thread_token("harness:other-thread", tier="pup")
        status, _, raw = h.get_status(headers=h._agent_headers())
        assert status == 200
        for leak in (str(h.token), str(other_token),
                     _server.get_human_session_token(),
                     "api_key", "password", "sk-", "Authorization"):
            assert leak not in raw, leak

    def test_handler_shape_mismatch_returns_false(self):
        stub = _StubHandler(caller={"kind": "agent", "tier": "pup"})
        assert rnl.handle_get_pilot_status(stub, "/api/comms-tree",
                                           ["api", "comms-tree"], {}) is False
        assert rnl.handle_get_pilot_status(stub, "/api/rented-5090",
                                           ["api", "rented-5090"], {}) is False
        assert stub.responses == []

    def test_handler_subpath_404_without_auth(self):
        stub = _StubHandler(caller=None)
        assert rnl.handle_get_pilot_status(stub, "/api/pilot/rented-5090/status/x",
                                           ["api", "pilot", "rented-5090", "status", "x"],
                                           {}) is True
        assert stub.responses == [(404, {"ok": False,
                                         "error": "unknown route: /api/pilot/rented-5090/status/x",
                                         "code": "not_found"})]

    def test_handler_exact_route_unauthenticated_401(self):
        stub = _StubHandler(caller=None)
        assert rnl.handle_get_pilot_status(stub, "/api/pilot/rented-5090/status",
                                           ["api", "pilot", "rented-5090", "status"],
                                           {}) is True
        assert stub.responses == [(401, {"code": "human_auth_required"})]


# ---------------------------------------------------------------------------
# 9. scripts/rented-5090-teardown.py CLI (subprocess, hermetic state dirs)
# ---------------------------------------------------------------------------


class TestTeardownCLI:
    def test_status_json_on_fresh_dir(self, tmp_path):
        d = tmp_path / "cli-status"
        r = _run_cli(["--status", "--json"], d)
        assert r.returncode == 0, r.stderr
        snap = json.loads(r.stdout)
        assert snap["ok"] is True
        assert snap["schema_version"] == rnl.STATUS_SCHEMA_VERSION
        assert snap["state"] == "inactive"
        assert snap["budget"]["total_estimated_usd"] == 0.0
        # --status NEVER writes the ledger file.
        assert not (d / rnl.LEDGER_FILENAME).exists()

    def test_status_human_output(self, tmp_path):
        d = tmp_path / "cli-status-human"
        _seed_active_cli(d)
        r = _run_cli(["--status"], d)
        assert r.returncode == 0, r.stderr
        assert "state=active" in r.stdout
        assert "of $20.00" in r.stdout
        assert "watchdog: tripped=False" in r.stdout

    def test_status_corrupt_ledger_exit_2(self, tmp_path):
        d = tmp_path / "cli-corrupt"
        d.mkdir()
        (d / rnl.LEDGER_FILENAME).write_text("{garbage", encoding="utf-8", newline="\n")
        r = _run_cli(["--status", "--json"], d)
        assert r.returncode == 2
        assert "rented-5090-teardown" in r.stderr

    def test_default_mode_is_dry_run(self, tmp_path):
        d = tmp_path / "cli-dry"
        led = _seed_active_cli(d)
        r = _run_cli(["--json"], d)
        assert r.returncode == 0, r.stderr
        receipt = json.loads(r.stdout)
        assert receipt["dry_run"] is True and receipt["ok"] is True
        assert [s["step"] for s in receipt["steps"]] == [
            "drain", "stop_pod", "terminate_pod", "revoke_token", "verify_zero_residual"]
        assert all(s["dry_run"] is True for s in receipt["steps"])
        # The ledger state is untouched; only the audit trail grew.
        disk = json.loads(led.path.read_text(encoding="utf-8"))
        assert disk["state"] == "active"
        kinds = [e["kind"] for e in disk["audit_events"]]
        assert "teardown_dry_run" in kinds and "teardown_complete" not in kinds

    def test_explicit_dry_run_flag_matches_default(self, tmp_path):
        d = tmp_path / "cli-dry2"
        _seed_active_cli(d)
        r = _run_cli(["--dry-run", "--json", "--reason", "manual-pretest"], d)
        assert r.returncode == 0, r.stderr
        receipt = json.loads(r.stdout)
        assert receipt["dry_run"] is True and receipt["ok"] is True
        assert receipt["reason"] == "manual-pretest"

    def test_execute_without_confirm_refuses(self, tmp_path):
        d = tmp_path / "cli-nocfm"
        led = _seed_active_cli(d)
        r = _run_cli(["--execute", "--json"], d)
        assert r.returncode == 2
        assert "TEARDOWN" in r.stderr
        disk = json.loads(led.path.read_text(encoding="utf-8"))
        assert disk["state"] == "active"  # nothing happened on disk either

    def test_execute_wrong_confirm_refuses(self, tmp_path):
        d = tmp_path / "cli-badcfm"
        led = _seed_active_cli(d)
        r = _run_cli(["--execute", "--confirm", "YES", "--json"], d)
        assert r.returncode == 2
        disk = json.loads(led.path.read_text(encoding="utf-8"))
        assert disk["state"] == "active"

    def test_confirm_without_execute_refuses(self, tmp_path):
        d = tmp_path / "cli-cfm-only"
        r = _run_cli(["--confirm", "TEARDOWN", "--json"], d)
        assert r.returncode == 2
        assert "--execute" in r.stderr

    def test_status_with_confirm_refuses(self, tmp_path):
        d = tmp_path / "cli-status-cfm"
        r = _run_cli(["--status", "--confirm", "TEARDOWN"], d)
        assert r.returncode == 2

    def test_execute_without_provider_hook_fails_closed(self, tmp_path):
        d = tmp_path / "cli-nohook"
        led = _seed_active_cli(d)
        r = _run_cli(["--execute", "--confirm", "TEARDOWN", "--json"], d)
        assert r.returncode == 2
        assert PROVIDER_HOOK_ENV in r.stderr
        # Fail-closed: no teardown, ledger untouched on disk, no audit of one.
        disk = json.loads(led.path.read_text(encoding="utf-8"))
        assert disk["state"] == "active"
        kinds = [e["kind"] for e in disk["audit_events"]]
        assert "teardown_dry_run" not in kinds and "teardown_complete" not in kinds

    def test_execute_unknown_hook_module_fails_closed(self, tmp_path):
        d = tmp_path / "cli-badhook"
        r = _run_cli(["--execute", "--confirm", "TEARDOWN", "--json"], d,
                     env_extra={PROVIDER_HOOK_ENV: "definitely_not_a_module_xyz"})
        assert r.returncode == 2
        assert "provider hook" in r.stderr.lower()

    def test_execute_hook_module_without_builder_fails_closed(self, tmp_path):
        d = tmp_path / "cli-nobuilder"
        hook = tmp_path / "no_builder.py"
        hook.write_text("def something_else():\n    return 1\n", encoding="utf-8",
                        newline="\n")
        r = _run_cli(["--execute", "--confirm", "TEARDOWN", "--json"], d,
                     env_extra={PROVIDER_HOOK_ENV: str(hook)})
        assert r.returncode == 2
        assert "build_provider_hook" in r.stderr

    def test_execute_with_provider_hook_terminates(self, tmp_path):
        d = tmp_path / "cli-exec"
        led = _seed_active_cli(d)
        hook_file = _write_hook_module(tmp_path / "exec-hooks", stop_ok=True)
        log_path = tmp_path / "exec-hooks" / "hook-calls.jsonl"
        r = _run_cli(["--execute", "--confirm", "TEARDOWN", "--json",
                      "--reason", "ceo-kill"], d,
                     env_extra={PROVIDER_HOOK_ENV: str(hook_file)})
        assert r.returncode == 0, r.stderr
        receipt = json.loads(r.stdout)
        assert receipt["ok"] is True and receipt["dry_run"] is False
        assert receipt["reason"] == "ceo-kill"
        assert all(s["status"] == "ok" and s["dry_run"] is False for s in receipt["steps"])
        # The CLI ran in a SUBPROCESS: assert the state it wrote to disk.
        disk = json.loads(led.path.read_text(encoding="utf-8"))
        assert disk["state"] == "terminated"
        # The 1-command teardown audits completion directly (the drain step is
        # evidenced by the receipt + hook log; begin_drain is the watchdog path).
        kinds = [e["kind"] for e in disk["audit_events"]]
        assert "teardown_complete" in kinds and "teardown_failed" not in kinds
        # The hook ran the exact 1-command sequence, real mode, in order.
        calls = [json.loads(line) for line in
                 log_path.read_text(encoding="utf-8").splitlines()]
        assert [c["method"] for c in calls] == [
            "drain", "stop_pod", "terminate_pod", "revoke_token", "list_residual"]
        assert all(c["dry_run"] is False for c in calls)
        # --status afterwards reports the terminal state.
        r2 = _run_cli(["--status", "--json"], d)
        assert r2.returncode == 0
        assert json.loads(r2.stdout)["state"] == "terminated"

    def test_execute_hook_failure_alarms_exit_3(self, tmp_path):
        d = tmp_path / "cli-exec-fail"
        led = _seed_active_cli(d)
        hook_file = _write_hook_module(tmp_path / "fail-hooks", stop_ok=False)
        r = _run_cli(["--execute", "--confirm", "TEARDOWN", "--json"], d,
                     env_extra={PROVIDER_HOOK_ENV: str(hook_file)})
        assert r.returncode == 3
        receipt = json.loads(r.stdout)
        assert receipt["ok"] is False
        steps = {s["step"]: s["status"] for s in receipt["steps"]}
        assert steps["stop_pod"] == "failed" and steps["terminate_pod"] == "skipped"
        assert "FAILED" in r.stderr  # never silently clean
        # The CLI ran in a SUBPROCESS: the alarmed state must be on disk.
        disk = json.loads(led.path.read_text(encoding="utf-8"))
        assert disk["state"] == "tripped"

    def test_modes_are_mutually_exclusive(self, tmp_path):
        d = tmp_path / "cli-modes"
        r = _run_cli(["--status", "--dry-run"], d)
        assert r.returncode == 2  # argparse usage error

    def test_cli_never_touches_live_home(self, tmp_path):
        d = tmp_path / "cli-live"
        _seed_active_cli(d)
        r = _run_cli(["--json"], d)
        assert r.returncode == 0, r.stderr
        assert not _isolation.is_under_live_home_state(d)


def _seed_active_cli(state_dir) -> rnl.PilotBudgetLedger:
    # Recent activation: the CLI's --status evaluates the watchdog against the
    # real clock, and a stale seed would legitimately report tripped=True.
    now = time.time()
    led = rnl.PilotBudgetLedger(state_dir=state_dir, hourly_rate_usd=1.0)
    assert led.activate(now_ts=now)
    led.accrue_gpu(3600.0, now_ts=now)  # $1.00 spent
    return led


# ---------------------------------------------------------------------------
# 10. scripts/retro-audit.py rented-basalt cohort (backward-compatible)
# ---------------------------------------------------------------------------


class TestRetroAuditCoopCohort:
    def test_signature_keeps_positional_compat(self):
        params = list(inspect.signature(retro.audit_runs).parameters)
        assert params == [
            "runs_dir", "since", "until", "model", "parent", "role", "now",
            "read_bloat_log", "mtime_slack_sec", "coop_telemetry",
        ]

    def test_absent_file_is_noop(self, tmp_path):
        assert retro.aggregate_coop_telemetry(tmp_path / "absent.jsonl") is None

    def test_empty_and_malformed_only_file_is_noop(self, tmp_path):
        p = tmp_path / "coop-telemetry.jsonl"
        p.write_text("", encoding="utf-8", newline="\n")
        assert retro.aggregate_coop_telemetry(p) is None
        p.write_text("not json{\n[1,2]\n\n", encoding="utf-8", newline="\n")
        assert retro.aggregate_coop_telemetry(p) is None  # no records -> None

    def test_aggregate_groups_by_node_with_averages(self, tmp_path):
        p = tmp_path / "coop-telemetry.jsonl"
        lines = [
            {"node_id": "rented-5090-p0", "task_id": "a", "tokens_in": 100,
             "tokens_out": 50, "prefix_hit_rate": 0.4, "ttft_ms": 80,
             "tok_per_s": 60, "cancel_release_ms": 10, "estimated_cost_usd": 0.01,
             "status": "done"},
            {"node_id": "rented-5090-p0", "task_id": "b", "tokens_in": 200,
             "tokens_out": 70, "prefix_hit_rate": 0.6, "ttft_ms": 120,
             "tok_per_s": 40, "cancel_release_ms": 20, "estimated_cost_usd": 0.02,
             "status": "done"},
            {"node_id": "local-basalt", "task_id": "c", "tokens_in": 50,
             "tokens_out": 10, "status": "cancelled"},
            "not json{",
            "[1, 2]",
        ]
        p.write_text("".join(
            json.dumps(x) + "\n" if isinstance(x, dict) else x + "\n" for x in lines
        ), encoding="utf-8", newline="\n")
        s = retro.aggregate_coop_telemetry(p)
        assert s is not None
        assert s["schema_version"] == "coop_telemetry_summary.v1"
        assert s["records"] == 3 and s["skipped_lines"] == 2
        assert set(s["nodes"]) == {"rented-5090-p0", "local-basalt"}
        n = s["nodes"]["rented-5090-p0"]
        assert n["records"] == 2
        assert n["tokens_in"] == 300 and n["tokens_out"] == 120
        assert n["estimated_cost_usd_total"] == pytest.approx(0.03)
        assert n["prefix_hit_rate_avg"] == pytest.approx(0.5)
        assert n["ttft_ms_avg"] == pytest.approx(100.0)
        assert n["tok_per_s_avg"] == pytest.approx(50.0)
        assert n["cancel_release_ms_avg"] == pytest.approx(15.0)
        assert n["statuses"] == {"done": 2}
        assert s["totals"]["records"] == 3
        assert s["totals"]["tokens_in"] == 350

    def test_auto_detect_via_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv(PILOT_STATE_ENV, str(tmp_path))
        assert retro._default_coop_telemetry_path() == tmp_path / "coop-telemetry.jsonl"
        p = tmp_path / "coop-telemetry.jsonl"
        p.write_text(json.dumps({"node_id": "n1", "tokens_in": 5}) + "\n",
                     encoding="utf-8", newline="\n")
        s = retro.aggregate_coop_telemetry()  # no arg: auto-detect
        assert s is not None and s["records"] == 1

    def test_audit_runs_embeds_summary(self, tmp_path):
        runs_dir = tmp_path / "runs"
        runs_dir.mkdir()
        tel = tmp_path / "coop.jsonl"
        tel.write_text(json.dumps({"node_id": "n1", "task_id": "t",
                                   "tokens_in": 7, "status": "done"}) + "\n",
                       encoding="utf-8", newline="\n")
        report = retro.audit_runs(runs_dir=runs_dir, coop_telemetry=str(tel))
        assert report["coop_telemetry"] is not None
        assert report["coop_telemetry"]["records"] == 1

    def test_audit_runs_disable_and_absent_are_none(self, tmp_path, monkeypatch):
        runs_dir = tmp_path / "runs"
        runs_dir.mkdir()
        tel = tmp_path / "coop.jsonl"
        tel.write_text(json.dumps({"node_id": "n1"}) + "\n", encoding="utf-8",
                       newline="\n")
        report_off = retro.audit_runs(runs_dir=runs_dir, coop_telemetry=False)
        assert report_off["coop_telemetry"] is None
        monkeypatch.setenv(PILOT_STATE_ENV, str(tmp_path / "absent-dir"))
        report_auto = retro.audit_runs(runs_dir=runs_dir)
        assert report_auto["coop_telemetry"] is None
        # Backward-compatible no-op: absent == disabled. generated_at and the
        # resolved filter timestamps legitimately differ between the two runs.
        _volatile = ("generated_at", "filters")
        assert ({k: v for k, v in report_auto.items() if k not in _volatile}
                == {k: v for k, v in report_off.items() if k not in _volatile})

    def test_markdown_renders_cohort_section(self, tmp_path):
        runs_dir = tmp_path / "runs"
        runs_dir.mkdir()
        p = tmp_path / "coop-telemetry.jsonl"
        p.write_text("".join(
            json.dumps({"node_id": "rented-5090-p0", "task_id": "a",
                        "tokens_in": 100, "tokens_out": 50,
                        "prefix_hit_rate": 0.4, "ttft_ms": 80, "tok_per_s": 60,
                        "cancel_release_ms": 10, "estimated_cost_usd": 0.03,
                        "status": "done"}) + "\n"
            for _ in range(3)
        ), encoding="utf-8", newline="\n")
        report = retro.audit_runs(runs_dir=runs_dir, coop_telemetry=str(p))
        md = retro.render_markdown(report)
        assert "## Rented-node (rented-basalt) cohort" in md
        assert "`rented-5090-p0`" in md
        assert "Records: 3 across 1 node(s)" in md
        assert "prefix hit 40.0%" in md
        assert "TTFT 80.0ms" in md
        assert "60.0 tok/s" in md
        # The per-node line shows the TOTAL estimated cost: 3 x $0.03 = $0.09.
        assert "est. cost $0.09" in md
        assert "statuses: done 3" in md

    def test_markdown_without_records_has_no_section(self, tmp_path):
        runs_dir = tmp_path / "runs"
        runs_dir.mkdir()
        report = retro.audit_runs(runs_dir=runs_dir, coop_telemetry=False)
        md = retro.render_markdown(report)
        assert "Rented-node" not in md

    def test_main_json_and_markdown_flags(self, tmp_path, monkeypatch):
        runs_dir = tmp_path / "runs"
        runs_dir.mkdir()
        p = tmp_path / "coop.jsonl"
        p.write_text(json.dumps({"node_id": "n9", "tokens_in": 12,
                                 "estimated_cost_usd": 0.5, "status": "done"}) + "\n",
                     encoding="utf-8", newline="\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = retro.main(["--runs-dir", str(runs_dir), "--coop-telemetry", str(p),
                             "--json"])
        assert rc == 0
        report = json.loads(buf.getvalue())
        assert report["coop_telemetry"]["nodes"]["n9"]["records"] == 1
        # --no-coop-telemetry disables even when the file exists.
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = retro.main(["--runs-dir", str(runs_dir), "--coop-telemetry", str(p),
                              "--no-coop-telemetry", "--json"])
        assert rc2 == 0
        assert json.loads(buf2.getvalue())["coop_telemetry"] is None
        # Auto-detect through the CLI default path.
        monkeypatch.setenv(PILOT_STATE_ENV, str(tmp_path / "absent"))
        buf3 = io.StringIO()
        with contextlib.redirect_stdout(buf3):
            rc3 = retro.main(["--runs-dir", str(runs_dir), "--json"])
        assert rc3 == 0
        assert json.loads(buf3.getvalue())["coop_telemetry"] is None

    def test_off_allowlist_fields_never_surface(self, tmp_path):
        p = tmp_path / "coop.jsonl"
        rec = {"node_id": "n1", "task_id": "t1", "tokens_in": 5, "status": "done",
               "prompt": "SECRET-PROMPT-XYZ", "repo_path": "C:\\code\\secret",
               "api_key": "sk-ant-abcdef123456"}
        p.write_text(json.dumps(rec) + "\n", encoding="utf-8", newline="\n")
        s = retro.aggregate_coop_telemetry(p)
        assert s is not None
        blob = json.dumps(s)
        for leak in ("SECRET-PROMPT-XYZ", "sk-ant", "secret"):
            assert leak not in blob
        assert set(s["nodes"]["n1"]) == {
            "records", "statuses", "tokens_in", "tokens_out",
            "estimated_cost_usd_total", "prefix_hit_rate_avg", "ttft_ms_avg",
            "tok_per_s_avg", "cancel_release_ms_avg",
        }