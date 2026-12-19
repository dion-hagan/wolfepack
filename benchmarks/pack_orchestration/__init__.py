"""Layer 2 multi-agent pack orchestration eval suite.

Benchmarks whether the WolfePack agent team (Alpha -> Beta -> Pup, reviewers,
escalation/resume, async callbacks and shift rotation) orchestrates end-to-end
against a real, hermetic WolfeDen HTTP server on an ephemeral ``:0`` port inside
a throwaway sandbox, asserting zero live-state mutation (Standing Rule #7).
"""

from __future__ import annotations

from benchmarks.pack_orchestration.runner import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_LIVE_STATE_WATCH_PATHS,
    DEFAULT_SCENARIOS_DIR,
    SUITE_NAME,
    HermeticWolfeDenSandbox,
    build_summary,
    diff_live_state,
    extract_blocked_summary,
    load_config,
    load_scenarios,
    main,
    run_suite,
    snapshot_live_state,
    validate_scenario,
)

__all__ = [
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_LIVE_STATE_WATCH_PATHS",
    "DEFAULT_SCENARIOS_DIR",
    "HermeticWolfeDenSandbox",
    "SUITE_NAME",
    "build_summary",
    "diff_live_state",
    "extract_blocked_summary",
    "load_config",
    "load_scenarios",
    "main",
    "run_suite",
    "snapshot_live_state",
    "validate_scenario",
]
