#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook for WolfeDen Low-Spend & Maintenance Mode.

Reads ~/.claude/wolfeden.json and, when low_spend_mode or maintenance_mode is enabled,
emits additionalContext so Alpha/Beta sessions adapt immediately on their next turn.
Scope-aware since wp-7q0.1: scoped exhaustion (standby_exhausted / platform:<plat>)
only warns the exhausted platform's own sessions; a healthy platform is never
blocked or warned. Always exits 0 so prompts are never blocked.
"""
import json
import os
import pathlib
import sys

CFG_PATH = pathlib.Path.home() / ".claude" / "wolfeden.json"


def build_notice(cfg, platform="claude"):
    if not isinstance(cfg, dict):
        return ""
    low_spend = bool(cfg.get("low_spend_mode", False))
    scope = str(cfg.get("low_spend_scope") or "").strip().lower()
    exhausted_raw = cfg.get("low_spend_exhausted_platforms")
    exhausted = [str(p).strip().lower() for p in exhausted_raw if str(p).strip()] if isinstance(exhausted_raw, list) else []
    active_platform = str(cfg.get("low_spend_active_platform") or "").strip().lower()
    maint_flag = bool(cfg.get("maintenance_mode", False))
    plat = str(platform or "claude").strip().lower()
    global_low_spend = bool(low_spend and scope in ("", "global"))
    is_plat_exhausted = bool(plat and (plat in exhausted or scope == ("platform:%s" % plat)))
    if global_low_spend:
        if exhausted:
            quota_line = "Exhausted platforms: " + ", ".join(exhausted) + "."
        elif active_platform and active_platform != "claude":
            quota_line = "%s quota reached." % active_platform
        else:
            quota_line = "Claude quota reached."
        parts = [
            "[WolfeDen Low-Spend Mode ACTIVE — Alpha-Gated] " + quota_line + " "
            "Keep Alpha (Opus) as the sole planner, git operator, final diff reviewer, and merge gate (1 Opus session); "
            "write a handoff file and refresh Alpha context around 45-50% rather than waiting for auto-compact. "
            "Park idle Betas until reset (only message in-flight Betas for a <=10-line handoff). "
            "Route Builder Pups to qwen4 / deepseek (max 2 failed attempts -> 1 retry on glm -> escalate to Alpha; never fetch/commit/merge/push), "
            "Reviewer Pups to glm-pro with -PermissionMode plan (check `git status` for stray/out-of-scope files and return Must-fix / Scope-check / Verified), "
            "and local-vllm (Qwen4) to read-only exploration, summaries, and running tests only (no builds). "
            "Keep <=2-3 cards in flight with -ParentSessionId <Alpha> and -Role pup|reviewer."
        ]
        if maint_flag:
            parts.append(
                "[MAINTENANCE MODE — INCIDENT-WATCH ONLY] "
                "Pause all normal feature/task work immediately and only run incident-watch until Maintenance Mode is turned off."
            )
        return " ".join(parts)
    if scope == "standby_exhausted" or scope.startswith("platform:"):
        if is_plat_exhausted:
            primary_ctx = ""
            if active_platform and active_platform != plat and active_platform not in exhausted:
                primary_ctx = "active primary platform %s remains healthy; " % active_platform
            return (
                "[WolfeDen Scoped Quota Notice — %s exhausted] "
                "Quota for %s reached 100%% (%sglobal Low-Spend Mode is OFF). "
                "Avoid launching new %s runs; route work to healthy packs or low-cost Pups "
                "(qwen4 / deepseek / glm / local-basalt)." % (plat, plat, primary_ctx, plat)
            )
        return ""
    return ""


def main():
    try:
        sys.stdin.read()
    except Exception:
        pass
    try:
        if CFG_PATH.is_file():
            cfg = json.loads(CFG_PATH.read_text(encoding="utf-8"))
        else:
            cfg = {}
    except Exception:
        cfg = {}
    plat = os.environ.get("WOLFEDEN_HOOK_PLATFORM", "claude")
    msg = build_notice(cfg, platform=plat)
    if msg:
        out = {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": msg,
            }
        }
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())