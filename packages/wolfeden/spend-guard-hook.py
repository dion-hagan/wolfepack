#!/usr/bin/env python3
"""Claude Code UserPromptSubmit hook for WolfeDen Low-Spend & Maintenance Mode.

Reads ~/.claude/wolfeden.json and, when low_spend_mode or maintenance_mode is enabled,
emits additionalContext so Alpha/Beta sessions adapt immediately on their next turn.
Always exits 0 so prompts are never blocked.
"""
import json
import pathlib
import sys

CFG_PATH = pathlib.Path.home() / ".claude" / "wolfeden.json"


def build_notice(cfg):
    if not isinstance(cfg, dict):
        return ""
    low_spend = bool(cfg.get("low_spend_mode", False))
    maint = bool(low_spend and cfg.get("maintenance_mode", False))
    if not low_spend and not maint:
        return ""
    parts = []
    if low_spend:
        parts.append(
            "[WolfeDen Low-Spend Mode ACTIVE — Alpha-Gated] Claude quota reached. "
            "Keep Alpha (Opus) as the sole planner, git operator, final diff reviewer, and merge gate (1 Opus session); "
            "write a handoff file and refresh Alpha context around 45-50% rather than waiting for auto-compact. "
            "Park idle Betas until reset (only message in-flight Betas for a <=10-line handoff). "
            "Route Builder Pups to deepseek (max 2 failed attempts -> 1 retry on glm -> escalate to Alpha; never fetch/commit/merge/push), "
            "Reviewer Pups to glm-pro with -PermissionMode plan (check `git status` for stray/out-of-scope files and return Must-fix / Scope-check / Verified), "
            "and local-vllm (Qwen4) to read-only exploration, summaries, and running tests only (no builds). "
            "Keep <=2-3 cards in flight with -ParentSessionId <Alpha> and -Role pup|reviewer."
        )
    if maint:
        parts.append(
            "[MAINTENANCE MODE — INCIDENT-WATCH ONLY] "
            "Pause all normal feature/task work immediately and only run incident-watch until Maintenance Mode is turned off."
        )
    return " ".join(parts)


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
    msg = build_notice(cfg)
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
