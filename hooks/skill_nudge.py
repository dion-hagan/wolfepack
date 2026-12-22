#!/usr/bin/env python3
"""Deterministic beads-tasks skill nudge for WolfePack sessions (wp-36c.4, Layer 1).

Pups and Betas that ``git commit`` or ``gh pr create`` without referencing the
active Bead break the board <-> PR traceability the team workflow depends on
(every PR links its Bead; a commit message with no Bead ID cannot be joined to
the graph afterwards). This stdlib-only helper is the deterministic trigger for
the ``beads-tasks`` skill: it inspects allowed shell commands, and when a
commit/PR message carries no Bead ID (``wp-36c.4``-style) and no ``Bead:``
marker, it returns a compact non-blocking nudge -- at most ONCE per
``(session_key, kind)`` pair, so it can never loop.

Contract with the caller (``hooks/pretooluse-gate0.py``):

* Pure telemetry / UX: nothing here may raise into, block, or flip a Gate-0
  decision. Every public function swallows all errors and returns ``None``.
* It is only ever consulted on ALLOW verdicts; a ``gh pr create`` that Gate 0
  itself denies (Tier 3) stays denied and untouched.
* State is one tiny JSON file per session under ``WOLFEPACK_SKILL_NUDGE_STATE_DIR``
  (default ``<tempdir>/wolfepack-skill-nudge/``), keyed by a SHA-256-hashed,
  traversal-proof filename. A failed state write only loses the once-per-session
  memory; it never raises.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import re
import tempfile
from typing import Any

__all__ = [
    "NUDGE_TEXT",
    "KIND_GIT_COMMIT",
    "KIND_GH_PR_CREATE",
    "evaluate_bead_ref_nudge",
]

#: The exact non-blocking nudge text attached to ``additionalContext``.
NUDGE_TEXT = (
    "[SKILL NUDGE: beads-tasks] Consider referencing the active Bead ID "
    "(e.g. (wp-xxx) or Bead: wp-xxx) in your commit/PR message and linking it "
    "via POST /api/beads/<id>/links (see skills/beads-tasks/SKILL.md)."
)

#: The two deterministic nudge kinds (one per session, per kind).
KIND_GIT_COMMIT = "git_commit"
KIND_GH_PR_CREATE = "gh_pr_create"

#: Checked in this order when a single command matches both.
_KIND_ORDER = (KIND_GIT_COMMIT, KIND_GH_PR_CREATE)

# Shell tools the nudge inspects (same set Gate 0 treats as shell).
_SHELL_TOOLS = frozenset({"bash", "powershell", "run_command"})

# Command keys seen across Claude Code / Antigravity / Gemini-style shell tools.
_COMMAND_KEYS = ("command", "cmd")

#: ``git commit`` with optional leading git global flags (``git --no-pager commit``,
#: ``& git commit`` in PowerShell). Read-only git inspection (``git status``,
#: ``git log``, ``git diff``) never matches: the subcommand token must be
#: ``commit`` itself.
_GIT_COMMIT_RE = re.compile(r"\bgit(?:\.exe)?\s+(?:-{1,2}\S+\s+)*commit\b")

#: ``gh pr create`` with optional leading gh global flags. Read-only
#: ``gh pr view`` / ``gh pr list`` / ``gh pr checks`` never match.
_GH_PR_CREATE_RE = re.compile(r"\bgh(?:\.exe)?\s+(?:-{1,2}\S+\s+)*pr\s+create\b")

#: A Bead ID as filed on the board: ``wp-36c.4``, ``bs-doa.1``, ``wp-8zf``,
#: ``wp-yjr``, ``proj-1a2``. Requires either a known repo Bead prefix
#: (``wp``/``bs``/``hl``/``bd``), a digit in the short hash, or a ``.<n>``
#: child suffix so ordinary hyphenated English words (``non-blocking``,
#: ``fail-closed``, ``sign-in``, ``read-bloat``) never suppress the nudge.
_BEAD_REF_RE = re.compile(
    r"\b(?:"
    r"(?:wp|bs|hl|bd)-[a-z0-9]{3,5}(?:\.[0-9]+)*"
    r"|[a-z]{2,4}-(?=[a-z0-9]*\d)[a-z0-9]{2,5}(?:\.[0-9]+)*"
    r"|[a-z]{2,4}-[a-z0-9]{2,5}\.[0-9]+(?:\.[0-9]+)*"
    r")\b"
)

#: The explicit ``Bead:`` label line convention (CLAUDE.md section 10).
_BEAD_LABEL = "Bead:"

_DEFAULT_STATE_SUBDIR = "wolfepack-skill-nudge"
_STATE_DIR_ENV = "WOLFEPACK_SKILL_NUDGE_STATE_DIR"


# ---------------------------------------------------------------------------
# Small shared helpers (all fail-safe: the nudge never raises to callers)
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _sanitize_key(session_key: Any) -> str:
    """Normalized readable session key for state metadata."""
    text = str(session_key or "").strip()
    if not text:
        return "default"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", text)
    return safe[:80] or "default"


def _state_filename(session_key: Any) -> str:
    """Collision-free, traversal-proof filename stem for a session's state file."""
    text = str(session_key or "").strip()
    if not text:
        return "default"
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_-")[:60] or "s"
    return f"{safe}-{digest}"


def _resolve_state_dir(state_dir: pathlib.Path | str | None, env: Any) -> pathlib.Path:
    """Explicit argument > ``WOLFEPACK_SKILL_NUDGE_STATE_DIR`` > temp-dir default."""
    if state_dir is not None and str(state_dir).strip():
        try:
            return pathlib.Path(str(state_dir)).expanduser()
        except (OSError, ValueError):
            pass
    source = env if isinstance(env, dict) else os.environ
    raw = str(source.get(_STATE_DIR_ENV) or "").strip()
    if raw:
        try:
            return pathlib.Path(raw).expanduser()
        except (OSError, ValueError):
            pass
    return pathlib.Path(tempfile.gettempdir()) / _DEFAULT_STATE_SUBDIR


def _state_path(session_key: Any, state_dir: pathlib.Path | str | None, env: Any) -> pathlib.Path:
    return _resolve_state_dir(state_dir, env) / f"{_state_filename(session_key)}.json"


def _load_state(path: pathlib.Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(path: pathlib.Path, state: dict[str, Any]) -> None:
    tmp: pathlib.Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except (OSError, ValueError):
        # Best-effort state: a failed write only loses the once-per-session memory.
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _extract_command(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in _COMMAND_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def evaluate_bead_ref_nudge(
    tool_name: str,
    tool_input: Any,
    *,
    session_key: str,
    env: dict[str, str] | None = None,
    state_dir: pathlib.Path | str | None = None,
) -> dict[str, Any] | None:
    """Nudge (once per session per kind) when a commit/PR command drops the Bead ref.

    Only ``bash`` / ``powershell`` / ``run_command`` calls whose command invokes
    ``git commit`` or ``gh pr create`` are inspected; read-only inspection
    (``git status`` / ``git log`` / ``gh pr view`` ...) is ignored. When the
    command text already carries a Bead ID (``\\b[a-z]{2,4}-[a-z0-9]{2,5}
    (?:\\.[0-9]+)?\\b``, e.g. ``wp-36c.4``) or a ``Bead:`` marker, no nudge is
    emitted and no state is written. Otherwise, the first un-nudged kind (in
    ``git_commit``, ``gh_pr_create`` order) yields::

        {"nudge": NUDGE_TEXT, "kind": "git_commit"}

    and is recorded in the per-session state file so the same kind never nudges
    twice. ``None`` in every other case. Never raises: any failure returns
    ``None``.
    """
    try:
        return _evaluate_bead_ref_nudge(
            tool_name,
            tool_input,
            session_key=session_key,
            env=env,
            state_dir=state_dir,
        )
    except Exception:
        return None


def _evaluate_bead_ref_nudge(
    tool_name: str,
    tool_input: Any,
    *,
    session_key: str,
    env: dict[str, str] | None,
    state_dir: pathlib.Path | str | None,
) -> dict[str, Any] | None:
    low_tool = str(tool_name or "").strip().lower()
    if low_tool not in _SHELL_TOOLS:
        return None
    command = _extract_command(tool_input)
    if not command.strip():
        return None
    session = str(session_key or "").strip()
    if not session:
        return None  # nothing to key the per-session state on: skip silently

    detected = []
    if _GIT_COMMIT_RE.search(command):
        detected.append(KIND_GIT_COMMIT)
    if _GH_PR_CREATE_RE.search(command):
        detected.append(KIND_GH_PR_CREATE)
    if not detected:
        return None

    # The message already references the board: nothing to nudge, nothing to record.
    if _BEAD_REF_RE.search(command) or _BEAD_LABEL in command:
        return None

    path = _state_path(session, state_dir, env)
    state = _load_state(path)
    nudged = state.get("nudged_kinds")
    if not isinstance(nudged, list):
        nudged = []
    for kind in _KIND_ORDER:
        if kind not in detected or kind in nudged:
            continue
        nudged.append(kind)
        state["session_key"] = _sanitize_key(session)
        state["updated_at"] = _utc_now_iso()
        state["nudged_kinds"] = nudged
        _save_state(path, state)
        return {"nudge": NUDGE_TEXT, "kind": kind}
    return None