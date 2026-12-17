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
            "[WolfeDen Low-Spend Mode ACTIVE] Claude usage budget reached. "
            "Route Betas to glm-pro (GLM-5.4) and Pups to local-vllm (Qwen4). "
            "Warning: code quality may suffer; double-check diffs carefully."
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
