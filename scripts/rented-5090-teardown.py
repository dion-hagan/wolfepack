#!/usr/bin/env python3
"""rented-5090-teardown.py — the pre-tested 1-command rented 5090 pilot teardown.

wp-1j5.8 (Phase 3, bead B5) of the $20 Rented 5090 Pilot
(``docs/specs/rented-5090-inference-pilot-spec.md`` §3.6 kill switch;
@vesper sign-off L431 layer 3; seam memo S10/D8). Thin CLI over
``packages/wolfeden/rented_node_lifecycle.py`` — all state-machine logic
lives there (Monolith Freeze: ``server.py`` only delegates the read-only
status route).

Modes (exactly one per invocation):

    (default) or --dry-run
        Run the FULL teardown state machine — drain -> stop/terminate pod ->
        revoke ephemeral token -> verify zero residual volume/pod — against
        the built-in recording mock with ZERO external side effects. The
        ledger state is left untouched; the receipt is appended to the local
        audit trail. This is the pre-test the spec requires before any real
        teardown gate is trusted.

    --status
        Read-only snapshot of the pilot budget ledger, watchdog evaluation
        and (this process's) circuit breaker. Never mutates anything. The
        live breaker state belongs to the WolfeDen/router process; a CLI
        process starts with a fresh (closed) breaker.

    --execute --confirm TEARDOWN
        The real thing. FAIL-CLOSED in this phase: no live provider calls
        exist here (zero money / zero pods / zero RunPod API calls), so
        ``--execute`` additionally requires ``WOLFEPACK_RENTED_PROVIDER_HOOK``
        to name an importable module (or a ``.py`` file path) exposing
        ``build_provider_hook()`` returning a hook with the ProviderHook
        surface (drain/stop_pod/terminate_pod/revoke_token/list_residual —
        see ``rented_node_lifecycle.MockProviderHook``). Without it the CLI
        refuses with exit 2. A mid-teardown provider failure parks the
        ledger ``tripped`` (alarmed) and exits 3 — it never reports clean.

Options:

    --state-dir PATH     pilot state dir (default: $WOLFEPACK_PILOT_STATE_DIR
                         or ~/.wolfepack/pilot) holding
                         rented-5090-pilot.json / coop-telemetry.jsonl
    --reason TEXT        reason recorded in the teardown audit trail
    --json               machine-readable output (receipt or status)

Exit codes: 0 = success / clean dry-run · 2 = usage or config error
(fail-closed) · 3 = teardown failed (ledger alarmed).

Secrets: the CLI prints step statuses, details and totals only — never a
key, token or credential (the hook receives none from here; the ledger and
receipt carry ids and numbers).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import sys

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
WOLFEDEN_DIR = REPO_DIR / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import rented_node_lifecycle as rnl  # noqa: E402

PROVIDER_HOOK_ENV = "WOLFEPACK_RENTED_PROVIDER_HOOK"
CONFIRM_PHRASE = "TEARDOWN"

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_TEARFAILED = 3


class CliError(RuntimeError):
    """Usage/configuration error; the CLI exits 2 (fail-closed)."""


def _load_provider_hook(spec: str):
    """Build the provider hook from ``WOLFEPACK_RENTED_PROVIDER_HOOK``.

    Accepts an importable module name or a ``.py`` file path; the module must
    expose ``build_provider_hook()``. Any failure is a ``CliError`` — a
    teardown never proceeds on a half-configured hook.
    """
    spec = (spec or "").strip()
    if not spec:
        raise CliError(
            f"{PROVIDER_HOOK_ENV} is not set: this phase makes no live "
            "provider calls, so --execute requires an explicit provider hook "
            "module exposing build_provider_hook()"
        )
    candidate = pathlib.Path(spec)
    try:
        if candidate.is_file():
            mod_name = f"rented_provider_hook_{abs(hash(str(candidate)))}"
            spec_loader = importlib.util.spec_from_file_location(mod_name, candidate)
            if spec_loader is None or spec_loader.loader is None:
                raise CliError(f"cannot load provider hook file: {spec}")
            module = importlib.util.module_from_spec(spec_loader)
            spec_loader.loader.exec_module(module)
        else:
            module = importlib.import_module(spec)
    except CliError:
        raise
    except Exception as exc:
        raise CliError(f"cannot import provider hook {spec!r}: {type(exc).__name__}: {exc}") from exc
    builder = getattr(module, "build_provider_hook", None)
    if not callable(builder):
        raise CliError(f"provider hook module {spec!r} has no callable build_provider_hook()")
    try:
        hook = builder()
    except Exception as exc:
        raise CliError(f"build_provider_hook() failed: {type(exc).__name__}: {exc}") from exc
    if hook is None:
        raise CliError("build_provider_hook() returned None")
    return hook


def _make_ledger(state_dir: str | None) -> rnl.PilotBudgetLedger:
    try:
        return rnl.PilotBudgetLedger(state_dir=state_dir)
    except rnl.PilotLedgerError as exc:
        raise CliError(str(exc)) from exc


def _print_json(payload) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _render_receipt_human(receipt: dict) -> None:
    mode = "DRY RUN (zero external side effects)" if receipt.get("dry_run") else "EXECUTE"
    print(f"rented-5090 teardown [{mode}] -> ok={receipt.get('ok')} "
          f"final_state={receipt.get('final_state')}")
    for step in receipt.get("steps", []):
        print(f"  - {step.get('step')}: {step.get('status')}"
              + (f" ({step.get('detail')})" if step.get("detail") else ""))
    if receipt.get("residual"):
        print(f"  residual resources: {receipt['residual']}")
    print(f"  residual_verified={receipt.get('residual_verified')} "
          f"reason={receipt.get('reason')}")


def _cmd_status(args) -> int:
    ledger = _make_ledger(args.state_dir)
    try:
        snapshot = rnl.build_status_snapshot(state_dir=args.state_dir,
                                             breaker=rnl.HealthCircuitBreaker(name="cli-status"))
    except rnl.PilotLedgerError as exc:
        print(f"rented-5090-teardown: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.as_json:
        _print_json({"ok": True, **snapshot})
        return EXIT_OK
    budget = snapshot["budget"]
    clock = snapshot["clock"]
    watchdog = snapshot["watchdog"]
    print(f"node {snapshot['node_id']} ({snapshot['provider']}) state={snapshot['state']}")
    print(f"  spent: ${budget['total_estimated_usd']:.4f} of ${budget['hard_cap_usd']:.2f} "
          f"(dispatch breaker ${budget['dispatch_breaker_usd']:.2f}; "
          f"{budget['utilization_pct_of_hard_cap']}% of cap)")
    print(f"  clock: ttl {clock['wall_clock_ttl_sec']}s "
          f"(elapsed {clock['wall_clock_elapsed_sec']}), "
          f"idle kill {clock['idle_kill_sec']}s "
          f"(idle {clock['idle_elapsed_sec']})")
    print(f"  watchdog: tripped={watchdog['tripped']} reasons={watchdog['reasons']} "
          f"actions={watchdog['actions']}")
    cb = snapshot.get("circuit_breaker") or {}
    print(f"  breaker (this process): {cb.get('state')} "
          f"failures={cb.get('consecutive_failures')}")
    print(f"  ledger: {snapshot['ledger_path']} "
          f"rows={budget['rows']} audit_events={budget['audit_events']} "
          f"telemetry_records={snapshot['coop_telemetry']['records']}")
    return EXIT_OK


def _cmd_teardown(args, *, execute: bool) -> int:
    ledger = _make_ledger(args.state_dir)
    provider_hook = None
    if execute:
        provider_hook = _load_provider_hook(os.environ.get(PROVIDER_HOOK_ENV, ""))
    try:
        receipt = ledger.teardown(
            provider_hook,
            dry_run=not execute,
            reason=args.reason,
        )
    except rnl.PilotLifecycleError as exc:
        print(f"rented-5090-teardown: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.as_json:
        _print_json(receipt)
    else:
        _render_receipt_human(receipt)
    if not receipt.get("ok"):
        print("rented-5090-teardown: teardown FAILED — ledger parked alarmed "
              "(tripped); investigate before any retry", file=sys.stderr)
        return EXIT_TEARFAILED
    return EXIT_OK


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rented-5090-teardown.py",
        description=("1-command rented 5090 pilot teardown (wp-1j5.8): "
                     "dry-run by default; --execute --confirm TEARDOWN for real."),
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true",
                      help="read-only ledger/watchdog/breaker snapshot")
    mode.add_argument("--dry-run", action="store_true",
                      help="full teardown state machine against the built-in "
                           "mock, zero external side effects (default)")
    mode.add_argument("--execute", action="store_true",
                      help="REAL teardown; requires --confirm TEARDOWN and "
                           f"{PROVIDER_HOOK_ENV} (fail-closed this phase)")
    parser.add_argument("--confirm", default=None,
                        help=f"required exact confirmation phrase for --execute: {CONFIRM_PHRASE}")
    parser.add_argument("--state-dir", default=None,
                        help="pilot state dir (default: $WOLFEPACK_PILOT_STATE_DIR "
                             "or ~/.wolfepack/pilot)")
    parser.add_argument("--reason", default=None,
                        help="reason recorded in the teardown audit trail")
    parser.add_argument("--json", action="store_true", dest="as_json",
                        help="machine-readable JSON output")
    return parser


def _dispatch(args) -> int:
    if args.execute:
        if (args.confirm or "") != CONFIRM_PHRASE:
            print(f"rented-5090-teardown: --execute requires --confirm {CONFIRM_PHRASE} "
                  "(exact); refusing (fail-closed)", file=sys.stderr)
            return EXIT_USAGE
        return _cmd_teardown(args, execute=True)

    if args.status:
        if args.confirm:
            print("rented-5090-teardown: --confirm is only meaningful with --execute",
                  file=sys.stderr)
            return EXIT_USAGE
        return _cmd_status(args)

    # default / --dry-run
    if args.confirm:
        print("rented-5090-teardown: --confirm is only meaningful with --execute",
              file=sys.stderr)
        return EXIT_USAGE
    return _cmd_teardown(args, execute=False)


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except CliError as exc:
        # Every usage/configuration failure exits 2 with a plain message —
        # never a traceback, never a half-configured teardown.
        print(f"rented-5090-teardown: {exc}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())