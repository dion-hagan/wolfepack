#!/usr/bin/env python3
"""Shared concise session-init reminder blocks (wp-4y0.46).

One bounded wording -- never a full rule dump -- shared by every prompt
builder that starts or resumes an agent session, so a fresh init, shift
rotation, Pack failover or Pulse auto-resume all carry the same two
reminders:

1. **source-index first** (Standing Rule #13, ``source-index`` skill): before
   reading any ``.py`` / ``.html`` / ``.js`` / ``.css`` file over ~400 lines,
   run the portable indexer first and Read only the indexed line ranges.
2. **init rules**: on a fresh init / shift / failover / Pulse resume, read the
   applicable ``AGENTS.md`` (provider equivalent), ``RULES.md`` and
   ``MEMORY.md`` before acting.

Wiring (every builder appends or emits :data:`SESSION_INIT_REMINDER` via
:func:`session_init_reminder` / :func:`with_session_init_reminder`):

- ``server._wake_pulse_auto_resume_thread`` -- Pulse auto-resume wake;
- ``thread_rotation.build_session_start_context`` -- session-start / shift
  rotation / post-compaction context (first section, so it survives the
  over-budget body trim);
- ``pack_failover.format_failover_handoff_note`` -- Pack failover wake note;
- ``server._spawn_project_failover_handoff`` -- project failover takeover.

The indexer command is rendered from this module's own checkout (the same
``parents[2]`` convention ``permissions.py`` uses for its canonical helper
scripts), so every prompt names the exact path Gate 0 allow-lists for every
project fence (wp-4y0.46 / brg_441cbfedb4); the ``<wolfepack-path>``
convention is the fallback when the root cannot be resolved.

Stdlib only; safe to import from any wolfepack module (no cycles).
"""

from __future__ import annotations

import pathlib

#: Marker line of the shared reminder. Used for idempotence: a prompt that
#: already carries one never receives a second copy.
REMINDER_MARKER = "[Session Init Reminder]"

#: Fallback wording when the repo root cannot be resolved (documents the
#: ``<wolfepack-path>`` convention the skills use).
_COMMAND_FALLBACK = (
    "python <wolfepack-path>/scripts/source-index.py <path> [--section|--filter]"
)


def source_index_command() -> str:
    """Return ``python <path>/scripts/source-index.py <path> [--section|--filter]``.

    The path is this module's own wolfepack checkout (``parents[2]`` of
    ``packages/wolfeden/prompt_reminders.py``) -- the same canonical script
    :mod:`permissions` allow-lists for every project fence (wp-4y0.46).
    """
    try:
        root = pathlib.Path(__file__).resolve().parents[2]
        script = root / "scripts" / "source-index.py"
        if script.is_file():
            return "python %s <path> [--section|--filter]" % script.as_posix()
    except (OSError, RuntimeError, ValueError):
        pass
    return _COMMAND_FALLBACK


#: The one shared reminder block: marker line + two concise bullets.
SESSION_INIT_REMINDER = "\n".join((
    REMINDER_MARKER,
    "- source-index first (Standing Rule #13, `source-index` skill): before reading any "
    ".py/.html/.js/.css file over ~400 lines run %s and Read only the indexed line "
    "ranges." % source_index_command(),
    "- Fresh init, shift rotation, failover or Pulse resume: read the applicable "
    "AGENTS.md (provider equivalent), RULES.md and MEMORY.md before acting.",
))


def session_init_reminder() -> str:
    """The shared reminder block (a constant; a function for symmetry)."""
    return SESSION_INIT_REMINDER


def with_session_init_reminder(text) -> str:
    """Append the shared reminder to ``text`` at most once (idempotent).

    An empty/blank text becomes the reminder alone; a text that already
    carries :data:`REMINDER_MARKER` is returned unchanged.
    """
    body = "" if text is None else str(text)
    if REMINDER_MARKER in body:
        return body
    if not body.strip():
        return SESSION_INIT_REMINDER
    return body.rstrip() + "\n\n" + SESSION_INIT_REMINDER