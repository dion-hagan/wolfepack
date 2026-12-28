"""Default-enabled built-in schedules upstreamed from live fleet usage (wp-4y0.43).

This module owns three built-in schedules that ship **enabled by default** on
every install:

* ``builtin-sprint-retro`` — Sprint Retro (``15 */3 * * *``): a generalized
  retrospective Pup that reviews what shipped and what stalled and files the
  follow-ups as beads instead of doing the work itself.
* ``builtin-anti-standstill`` — Anti-Standstill Watchdog (``10,40 * * * *``):
  a native zero-token pre-flight probe (``anti_standstill_probe.py``) that
  wakes a Pup when either a non-blocked ``in_progress`` P0 bead stalls with
  no running session (wp-4y0.52) or no agent has recorded a genuine turn
  event for the quiet window (4 hours). Server-side fleet state (telemetry,
  task drops) and background sync lines (e.g. ``bridge-session``) never
  count as activity (wp-bl9.11, wp-4y0.52).
* ``builtin-den-sla`` — Den Lead SLA Watchdog (``*/30 * * * *``): a native
  zero-token pre-flight probe (``den_sla_watchdog.py``, wp-4y0.55) that
  replies to the live ``#den`` thread when a P0 bead stalls with no running
  session, a Lead Alpha finishes stranded while waiting on background work,
  or a Bridge memo goes stale unread (``#den`` inbox at 10m, high/urgent at
  30m). Its ``target_session_id`` is the ``den`` sentinel, resolved to the
  live ``#den`` leaf thread at fire time so shift rotations never break it.

``builtin-janitor`` and ``builtin-task-recovery`` stay owned by ``janitor.py``
and ``task_recovery.py``; the server registers those from their own configs
(task recovery is enabled by default there, janitor is opt-in). This module's
job for them is reconciliation only: **legacy custom duplicates** — the
hand-made custom copies these workflows replace (known ids
``sched-3aae986c8a`` / ``sched-119077322e`` / ``sched-067dde49c8``, or any
custom schedule whose name/cadence/native action type identifies the
workflow) — are absorbed into the matching built-in by
``CronScheduler.absorb_legacy_schedule``: run history and counters merge,
sidecar run logs move, an explicit "disabled" choice is carried over to a
fresh built-in, and the custom record is removed so no cadence can ever fire
twice. The migration is idempotent: re-running it is a no-op.

Nothing here contains machine-, project- or person-specific values: prompts
and the probe command are generalized so every install gets the same
defaults.
"""

from __future__ import annotations

import re
import typing
from typing import Any

from janitor import JANITOR_SCHEDULE_ID  # noqa: F401  (single source of truth)
from task_recovery import TASK_RECOVERY_SCHEDULE_ID

# ---------------------------------------------------------------------------
# Built-in ids & names
# ---------------------------------------------------------------------------

SPRINT_RETRO_SCHEDULE_ID = "builtin-sprint-retro"
SPRINT_RETRO_SCHEDULE_NAME = "Sprint Retro"

ANTI_STANDSTILL_SCHEDULE_ID = "builtin-anti-standstill"
ANTI_STANDSTILL_SCHEDULE_NAME = "Anti-Standstill Watchdog"

DEN_SLA_SCHEDULE_ID = "builtin-den-sla"
DEN_SLA_SCHEDULE_NAME = "Den Lead SLA Watchdog"

#: The ``#den`` target sentinel stored on the built-in SLA schedule. The
#: server resolves it to the live ``#den`` leaf thread at fire time (see
#: ``server._run_scheduled_action``); freezing a ``harness:...`` id here
#: would go stale on every ``#den`` shift rotation.
DEN_SLA_TARGET_SESSION_ID = "den"

#: Every built-in this fleet ships; a stored record with any of these ids is
#: never treated as a legacy duplicate.
BUILTIN_SCHEDULE_IDS = frozenset(
    {
        SPRINT_RETRO_SCHEDULE_ID,
        ANTI_STANDSTILL_SCHEDULE_ID,
        DEN_SLA_SCHEDULE_ID,
        TASK_RECOVERY_SCHEDULE_ID,
        JANITOR_SCHEDULE_ID,
    }
)

#: The hand-made custom schedules this feature replaces on live installs.
#: They are reconciled by signature like any other duplicate; the ids are
#: listed so a renamed legacy copy is still absorbed while its cadence or
#: native action type still identifies the workflow. An id in this set that
#: identifies *no* workflow is reported back unresolved rather than guessed
#: at — absorbing it into the wrong built-in would merge the wrong history.
LEGACY_DUPLICATE_IDS = frozenset(
    {
        "sched-3aae986c8a",
        "sched-119077322e",
        "sched-067dde49c8",
    }
)

# ---------------------------------------------------------------------------
# Generalized defaults (no personal paths, identities or project slugs)
# ---------------------------------------------------------------------------

SPRINT_RETRO_PROMPT = (
    "Sprint retrospective: review what shipped since the last retro (merged "
    "pull requests, closed beads, deployed changes) and what stalled (blocked "
    "beads, waiting approvals, failing checks, unanswered cards). Post a short "
    "retro to the Den Lead thread: wins, stalls with root causes, and the top "
    "three follow-ups. File the follow-ups as beads instead of starting the "
    "work yourself, and keep the retro under 300 words."
)

#: Quiet window for the anti-standstill probe, in seconds (4 hours). The
#: prompt text states this window in words; the test suite asserts the two
#: stay in sync so the probe and its instructions never drift apart.
ANTI_STANDSTILL_QUIET_SECONDS = 14_400

#: Native zero-token pre-flight probe (wp-4y0.52): content-aware turn
#: detection + per-project P0 stall awareness.
#: Delegates to ``packages/wolfeden/anti_standstill_probe.py`` (stdlib-only)
#: so the probe can inspect JSONL tails for genuine conversational turn
#: events instead of trusting raw ``max(st_mtime)`` (which Claude Code's
#: background ``bridge-session`` sync poisoned across an 18h+ P0 stall),
#: preserve Codex / Antigravity / howl ``*.events.jsonl`` coverage, and
#: catch non-blocked ``in_progress`` P0 beads stalled on a project with zero
#: running sessions even when another project is active.
#:
#: Single line, portable across cmd.exe and POSIX sh, and general (no
#: machine- or user-specific paths). Resolves ``anti_standstill_probe``
#: from ``WOLFEDEN_DIR`` (if set), ``cwd`` (``<repo>/packages/wolfeden``
#: under ``howl den``), ``<cwd>/packages/wolfeden`` (repo root), or
#: ``<cwd>/../wolfeden``.
ANTI_STANDSTILL_CHECK_CMD = (
    "python -c \"import os,pathlib,sys;"
    " e=os.environ.get('WOLFEDEN_DIR','').strip();"
    " cw=pathlib.Path.cwd() if os.path.isdir('.') else None;"
    " [sys.path.insert(0,str(p)) for p in ("
    "[pathlib.Path(e).expanduser()] if e else [])+"
    "([cw,cw/'packages'/'wolfeden',cw.parent/'wolfeden'] if cw else [])"
    " if p.is_dir() and str(p) not in sys.path];"
    " import anti_standstill_probe as a;"
    f" sys.exit(a.main(['--quiet-seconds','{ANTI_STANDSTILL_QUIET_SECONDS}']))\""
)

#: Generation 3 (wp-bl9.12) probe — provider-neutral raw ``max(st_mtime)``
#: one-liner, frozen verbatim so live installs auto-upgrade to the
#: content-aware, P0-aware probe (wp-4y0.52) on next registration.
ANTI_STANDSTILL_CHECK_CMD_V3 = (
    "python -c \"import os,pathlib,sys,time;"
    " exec('def _safe(f,*a,**k):\\n try: return f(*a,**k)\\n except OSError: return None');"
    " h=pathlib.Path.home();"
    " rs=[h/'.claude'/'projects']+[pathlib.Path(x).expanduser()"
    " for x in os.environ.get('WOLFEDEN_PROJECTS_DIRS','').split(os.pathsep)"
    " if x.strip()];"
    " a=os.environ.get('APPDATA','').strip();"
    " bs=([pathlib.Path(a)/'claude-code-router'/'profiles'] if a else [])+"
    "[h/'AppData'/'Roaming'/'claude-code-router'/'profiles',"
    "h/'Library'/'Application Support'/'claude-code-router'/'profiles',"
    "h/'.config'/'claude-code-router'/'profiles',"
    "h/'.claude-code-router'/'profiles'];"
    " gs=[q for r in bs if r.is_dir()"
    " for q in list(r.glob('*/projects'))+list(r.glob('*/*/projects'))];"
    " fs=[p for r in rs+gs if r.is_dir() for p in r.glob('*/*.jsonl')"
    " if p.is_file()];"
    " ch=os.environ.get('CODEX_HOME','').strip();"
    " cs=(pathlib.Path(ch).expanduser() if ch else h/'.codex')/'sessions';"
    " fs+=[p for p in cs.rglob('*.jsonl') if p.is_file()] if cs.is_dir() else [];"
    " fs+=[p for r in (h/'.gemini'/'antigravity'/'brain',"
    "h/'.gemini'/'antigravity-cli'/'brain') if r.is_dir()"
    " for p in r.glob('*/.system_generated/logs/transcript.jsonl')"
    " if p.is_file()];"
    " wr=os.environ.get('WOLFE_PACK_RUNS_DIR','').strip();"
    " cc=os.environ.get('CLAUDE_HOME','').strip();"
    " rr=([pathlib.Path(wr).expanduser()] if wr else [])+"
    "[(pathlib.Path(cc).expanduser() if cc else h/'.claude')/'packrun-runs'];"
    " cw=_safe(pathlib.Path.cwd);"
    " rr+=([cw/'packages'/'packrun'/'runs',cw.parent/'packrun'/'runs'] if cw else []);"
    " fs+=[p for r in rr if r.is_dir() for p in r.glob('*.events.jsonl')"
    " if p.is_file()];"
    " ms=[s.st_mtime for s in (_safe(p.stat) for p in fs) if s is not None];"
    f" q={ANTI_STANDSTILL_QUIET_SECONDS};"
    " age=(time.time()-max(ms))/3600 if ms else 0;"
    " stall=1 if ms and age>q/3600 else 0;"
    " print('standstill probe: newest agent activity write {:.1f}h ago"
    " (quiet window {:.1f}h).'.format(age,q/3600)) if stall else None;"
    " sys.exit(stall)\""
)

#: The wp-bl9.11 generation probe (Claude-only transcripts, unguarded stat),
#: frozen verbatim so an install that already picked up the wp-bl9.11 fix
#: migrates to the provider-neutral probe on its next registration
#: (exact match only — a user-edited built-in is never touched).
ANTI_STANDSTILL_CHECK_CMD_PREVIOUS = (
    "python -c \"import os,pathlib,sys,time;"
    " h=pathlib.Path.home();"
    " rs=[h/'.claude'/'projects']+[pathlib.Path(x).expanduser()"
    " for x in os.environ.get('WOLFEDEN_PROJECTS_DIRS','').split(os.pathsep)"
    " if x.strip()];"
    " a=os.environ.get('APPDATA','').strip();"
    " bs=([pathlib.Path(a)/'claude-code-router'/'profiles'] if a else [])+"
    "[h/'AppData'/'Roaming'/'claude-code-router'/'profiles',"
    "h/'Library'/'Application Support'/'claude-code-router'/'profiles',"
    "h/'.config'/'claude-code-router'/'profiles',"
    "h/'.claude-code-router'/'profiles'];"
    " gs=[q for r in bs if r.is_dir()"
    " for q in list(r.glob('*/projects'))+list(r.glob('*/*/projects'))];"
    " fs=[p for r in rs+gs if r.is_dir() for p in r.glob('*/*.jsonl')"
    " if p.is_file()];"
    " ms=[p.stat().st_mtime for p in fs];"
    f" q={ANTI_STANDSTILL_QUIET_SECONDS};"
    " age=(time.time()-max(ms))/3600 if ms else 0;"
    " stall=1 if ms and age>q/3600 else 0;"
    " print('standstill probe: newest agent transcript write {:.1f}h ago"
    " (quiet window {:.1f}h).'.format(age,q/3600)) if stall else None;"
    " sys.exit(stall)\""
)

#: Generation 1 (pre-wp-bl9.11) probe and prompt, frozen verbatim so
#: ``register_default_builtin_schedules`` can refresh an existing built-in
#: record that still carries one (an exact match only — a user-edited
#: built-in is never touched). Without this, live installs would keep
#: running the telemetry-poisoned probe.
ANTI_STANDSTILL_CHECK_CMD_STALE = (
    "python -c \"import pathlib,sys,time;"
    " h=pathlib.Path.home();"
    " ms=[p.stat().st_mtime for r,g in ((h/'.wolfepack','*'),"
    "(h/'.claude'/'projects','*/*')) if r.is_dir() for p in r.glob(g)"
    " if p.is_file()];"
    " sys.exit(1 if ms and time.time()-max(ms)>14400 else 0)\""
)

ANTI_STANDSTILL_PROMPT = (
    "Anti-standstill pre-flight fired: either a non-blocked in-progress P0 "
    "bead has stalled with no running session, or the fleet has shown no "
    "genuine agent turn activity (Claude transcripts, Codex rollouts, "
    "Antigravity transcripts or harness run events) for at least 4 hours. "
    "Pre-flight detail: {check_output} Investigate whether this is a real "
    "standstill: check for ready-but-unclaimed work, stalled P0 beads, "
    "threads waiting on input or approvals, and stuck or failed runs. If the "
    "fleet is healthy and simply idle, post a one-line clean bill of health "
    "and stop. Otherwise wake the right agent or file the missing beads. Do "
    "not restart anything yourself."
)

#: Generation 3 (wp-bl9.12) prompt, frozen verbatim for exact-match refresh.
ANTI_STANDSTILL_PROMPT_V3 = (
    "Anti-standstill pre-flight fired: the fleet has shown no agent "
    "activity (Claude transcripts, Codex rollouts, Antigravity transcripts "
    "or harness run events) for at least 4 hours. Pre-flight detail: "
    "{check_output} Investigate whether this is a real standstill: check "
    "for ready-but-unclaimed work, threads waiting on input or approvals, "
    "and stuck or failed runs. If the fleet is healthy and simply idle, "
    "post a one-line clean bill of health and stop. Otherwise wake the "
    "right agent or file the missing beads. Do not restart anything "
    "yourself."
)

#: The wp-bl9.11 generation prompt (Claude-transcript-only wording), frozen
#: verbatim for the same exact-match refresh as the probe above.
ANTI_STANDSTILL_PROMPT_PREVIOUS = (
    "Anti-standstill pre-flight fired: the fleet has written no agent "
    "transcript for at least 4 hours. Pre-flight detail: {check_output} "
    "Investigate whether this is a real standstill: check for ready-but-"
    "unclaimed work, threads waiting on input or approvals, and stuck or "
    "failed runs. If the fleet is healthy and simply idle, post a one-line "
    "clean bill of health and stop. Otherwise wake the right agent or file "
    "the missing beads. Do not restart anything yourself."
)

ANTI_STANDSTILL_PROMPT_STALE = (
    "Anti-standstill pre-flight fired: no fleet file activity (agent "
    "transcripts, task state) for at least 4 hours. Investigate whether this "
    "is a real standstill: check for ready-but-unclaimed work, threads "
    "waiting on input or approvals, and stuck or failed runs. If the fleet is "
    "healthy and simply idle, post a one-line clean bill of health and stop. "
    "Otherwise wake the right agent or file the missing beads. Do not restart "
    "anything yourself."
)

#: Stalled-P0 idle window for the Den Lead SLA probe, in minutes (wp-4y0.55).
#: ``den_sla_watchdog`` reads ``DEN_SLA_P0_IDLE_MIN`` from the environment
#: with this as its default; the prompt states the window in words and the
#: test suite asserts the two stay in sync.
DEN_SLA_P0_IDLE_MIN = 30

#: Native zero-token pre-flight probe (wp-4y0.55): Den Lead SLA watchdog.
#: Delegates to ``packages/wolfeden/den_sla_watchdog.py`` (stdlib-only),
#: which reuses the ``anti_standstill_probe`` helpers for the stalled-P0
#: class and adds stranded-Lead-Alpha and stale-Bridge-memo detection.
#: Exits 0 while the Den SLA holds (the scheduler records a zero-token
#: skip); exits 1 with a compact diagnostic on stdout when any class breaches.
#:
#: Single line, portable across cmd.exe and POSIX sh, and general (no
#: machine- or user-specific paths). Resolves ``den_sla_watchdog`` from
#: ``WOLFEDEN_DIR`` (if set), ``cwd``, ``<cwd>/packages/wolfeden`` or
#: ``<cwd>/../wolfeden`` — the same channels as the anti-standstill probe.
DEN_SLA_CHECK_CMD = (
    "python -c \"import os,pathlib,sys;"
    " e=os.environ.get('WOLFEDEN_DIR','').strip();"
    " cw=pathlib.Path.cwd() if os.path.isdir('.') else None;"
    " [sys.path.insert(0,str(p)) for p in ("
    "[pathlib.Path(e).expanduser()] if e else [])+"
    "([cw,cw/'packages'/'wolfeden',cw.parent/'wolfeden'] if cw else [])"
    " if p.is_dir() and str(p) not in sys.path];"
    " import den_sla_watchdog as d;"
    " sys.exit(d.main([]))\""
)

DEN_SLA_PROMPT = (
    "Den Lead SLA pre-flight fired (this watch runs every 30 minutes): the "
    "zero-token watchdog found at least one SLA breach - a stalled P0 bead "
    "with no running session, a Lead Alpha stranded while waiting on "
    "background work, or a stale Bridge memo (#den inbox or a high-priority "
    "memo) nobody has acknowledged. "
    "Pre-flight detail: {check_output} Triage each item the detail names: "
    "reply to or acknowledge the memo, wake the stranded agent or "
    "re-dispatch its children, or re-queue the stalled P0 work. If an item "
    "is stale or already handled, say so in one line and move on. Do not "
    "restart anything yourself."
)

#: The built-in defaults this module ensures, in registration order.
_BUILTIN_DEFAULT_PAIRS: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        SPRINT_RETRO_SCHEDULE_ID,
        {
            "name": SPRINT_RETRO_SCHEDULE_NAME,
            "cron": "15 */3 * * *",
            "enabled": True,
            "action_type": "run_pup",
            "trigger_on": "always",
            "check_cmd": "",
            "cwd": "",
            "model": "deepseek",
            "prompt": SPRINT_RETRO_PROMPT,
            "timeout_sec": 60,
        },
    ),
    (
        ANTI_STANDSTILL_SCHEDULE_ID,
        {
            "name": ANTI_STANDSTILL_SCHEDULE_NAME,
            "cron": "10,40 * * * *",
            "enabled": True,
            "action_type": "run_pup",
            "trigger_on": "nonzero",
            "check_cmd": ANTI_STANDSTILL_CHECK_CMD,
            "cwd": "",
            "model": "deepseek",
            "prompt": ANTI_STANDSTILL_PROMPT,
            "timeout_sec": 45,
        },
    ),
    (
        DEN_SLA_SCHEDULE_ID,
        {
            "name": DEN_SLA_SCHEDULE_NAME,
            "cron": "*/30 * * * *",
            "enabled": True,
            "action_type": "reply_thread",
            "trigger_on": "nonzero",
            "check_cmd": DEN_SLA_CHECK_CMD,
            "cwd": "",
            "model": "deepseek",
            "prompt": DEN_SLA_PROMPT,
            "timeout_sec": 60,
            "target_session_id": DEN_SLA_TARGET_SESSION_ID,
        },
    ),
)

#: Built-in records whose stored fields are refreshed to the current default
#: when they still match a known stale version **verbatim** (wp-bl9.11,
#: wp-bl9.12): ``(schedule_id, ((field, stale_value, current_value), ...))``.
#: Only an exact match of a frozen old value refreshes — a user-edited
#: built-in (or one already carrying the current default) is never touched.
#: Two generations are frozen per field: the pre-wp-bl9.11 telemetry-
#: poisoned probe and the wp-bl9.11 Claude-only probe, so live installs pick
#: up the provider-neutral probe on the next scheduler registration whichever
#: generation they last received. Custom schedules are never touched.
_BUILTIN_REFRESH_FIELDS: tuple[tuple[str, tuple[tuple[str, str, str], ...]], ...] = (
    (
        ANTI_STANDSTILL_SCHEDULE_ID,
        (
            ("check_cmd", ANTI_STANDSTILL_CHECK_CMD_STALE, ANTI_STANDSTILL_CHECK_CMD),
            ("prompt", ANTI_STANDSTILL_PROMPT_STALE, ANTI_STANDSTILL_PROMPT),
            ("check_cmd", ANTI_STANDSTILL_CHECK_CMD_PREVIOUS, ANTI_STANDSTILL_CHECK_CMD),
            ("prompt", ANTI_STANDSTILL_PROMPT_PREVIOUS, ANTI_STANDSTILL_PROMPT),
            ("check_cmd", ANTI_STANDSTILL_CHECK_CMD_V3, ANTI_STANDSTILL_CHECK_CMD),
            ("prompt", ANTI_STANDSTILL_PROMPT_V3, ANTI_STANDSTILL_PROMPT),
        ),
    ),
)

# ---------------------------------------------------------------------------
# Legacy duplicate classification
# ---------------------------------------------------------------------------

#: Workflow signatures used to identify a legacy *custom* duplicate when its
#: id is not one of the known ones. ``name_re`` matches the schedule name,
#: ``cadences`` the cron strings this workflow has been seen with (the store
#: only ever holds expanded cron, aliases are normalized at creation).
_LEGACY_WORKFLOWS: tuple[dict[str, Any], ...] = (
    {
        "builtin_id": SPRINT_RETRO_SCHEDULE_ID,
        "name_re": re.compile(r"sprint[\s_-]*retro", re.IGNORECASE),
        "cadences": frozenset({"15 */3 * * *", "*/180 * * * *", "0 */3 * * *"}),
    },
    {
        "builtin_id": ANTI_STANDSTILL_SCHEDULE_ID,
        "name_re": re.compile(r"standstill", re.IGNORECASE),
        "cadences": frozenset({"10,40 * * * *", "*/30 * * * *", "0,30 * * * *", "15,45 * * * *"}),
    },
    {
        "builtin_id": TASK_RECOVERY_SCHEDULE_ID,
        "name_re": re.compile(
            r"task[\s_-]*recovery|zero[\s_-]*drop|drop[\s_-]*recovery|recovery[\s_-]*watchdog",
            re.IGNORECASE,
        ),
        "cadences": frozenset({"*/15 * * * *"}),
    },
    {
        # Last on purpose: the anti-standstill workflow claims the */30
        # cadence for "standstill"-named schedules first (wp-4y0.55).
        "builtin_id": DEN_SLA_SCHEDULE_ID,
        "name_re": re.compile(
            r"den[\s_-]*(lead[\s_-]*)?sla|sla[\s_-]*watchdog",
            re.IGNORECASE,
        ),
        "cadences": frozenset({"*/30 * * * *", "0,30 * * * *"}),
    },
)


def classify_legacy_duplicate(item: Any) -> str | None:
    """Return the built-in id that stored schedule ``item`` duplicates, else ``None``.

    A record is a duplicate when it is *not* already a built-in and either

    * its ``action_type`` is a native built-in runner (``task_recovery`` or
      ``janitor``) — decisive, or
    * its id is one of the known legacy ids, or its name matches a workflow
      and its cron matches one of that workflow's known cadences.

    Never raises: malformed records simply classify as ``None``.
    """
    if not isinstance(item, dict):
        return None
    if item.get("builtin"):
        return None
    sid = str(item.get("id") or "").strip()
    if not sid or sid in BUILTIN_SCHEDULE_IDS:
        return None
    action = str(item.get("action_type") or "").strip().lower()
    if action == "task_recovery":
        return TASK_RECOVERY_SCHEDULE_ID
    if action == "janitor":
        return JANITOR_SCHEDULE_ID
    name = str(item.get("name") or "").strip()
    cron = str(item.get("cron") or "").strip()
    known_id = sid in LEGACY_DUPLICATE_IDS
    for wf in _LEGACY_WORKFLOWS:
        name_hit = bool(wf["name_re"].search(name)) if name else False
        cadence_hit = cron in wf["cadences"]
        if known_id and cadence_hit:
            return str(wf["builtin_id"])
        if name_hit and (cadence_hit or known_id):
            return str(wf["builtin_id"])
    return None


# ---------------------------------------------------------------------------
# Stale-default refresh (wp-bl9.11, wp-bl9.12)
# ---------------------------------------------------------------------------


def _refresh_stale_builtin_defaults(sched: Any, report: dict[str, Any]) -> None:
    """Refresh built-in records whose stored fields match a stale default verbatim.

    ``ensure_builtin_schedule`` never touches an existing record, so a live
    install created before the current probe fix would keep running an old
    generation (telemetry-poisoned, then Claude-only) forever. For every entry in
    ``_BUILTIN_REFRESH_FIELDS`` this compares the stored value to the frozen
    old default and, on an exact match only, writes the current default via
    ``update_schedule``. Never raises: a missing record or store fault is
    recorded under ``errors`` and the rest of the registration continues.
    """
    get = getattr(sched, "get_schedule", None)
    update = getattr(sched, "update_schedule", None)
    if not _BUILTIN_REFRESH_FIELDS:
        return
    if not callable(get) or not callable(update):
        report["errors"].append(
            {"stage": "refresh", "error": "scheduler has no get_schedule/update_schedule"}
        )
        return
    for builtin_id, fields in _BUILTIN_REFRESH_FIELDS:
        try:
            rec = get(builtin_id)
        except Exception as exc:  # noqa: BLE001 - keep refreshing the rest
            report["errors"].append({"stage": "refresh", "id": builtin_id, "error": str(exc)})
            continue
        if not isinstance(rec, dict):
            continue
        payload: dict[str, str] = {}
        for field, stale, current in fields:
            if str(rec.get(field) or "").strip() == stale:
                payload[field] = current
        if not payload:
            continue
        try:
            update(builtin_id, payload)
        except Exception as exc:  # noqa: BLE001 - keep refreshing the rest
            report["errors"].append({"stage": "refresh", "id": builtin_id, "error": str(exc)})
            continue
        report["refreshed"].append({"id": builtin_id, "fields": sorted(payload)})


# ---------------------------------------------------------------------------
# Registration entry point
# ---------------------------------------------------------------------------


def register_default_builtin_schedules(sched: Any) -> dict[str, Any]:
    """Ensure the upstreamed built-ins exist, then reconcile legacy duplicates.

    Called once per scheduler construction (server ``_get_cron_scheduler``),
    after ``janitor`` and ``task_recovery`` have registered their own
    built-ins. Safe to call repeatedly: ``ensure_builtin_schedule`` never
    touches an existing built-in, and the legacy reconciliation is a no-op
    once every duplicate has been absorbed.

    Returns a report dict::

        {"ensured": [ids...], "refreshed": [{id, fields}],
         "migrated": [{legacy_id, target, merged_runs}],
         "skipped": [{legacy_id, target, merged_runs}],
         "unresolved": [ids...], "errors": [{...}]}

    ``refreshed`` lists built-ins whose stored probe/prompt still carried a
    known stale default verbatim and was refreshed to the current one
    (wp-bl9.11); ``migrated`` lists duplicates whose custom record was
    removed; ``skipped`` lists ones the scheduler could not absorb (already
    gone — idempotent re-run, or a store fault); ``unresolved`` lists known
    legacy ids whose name and cadence identify no workflow — they are left in
    place rather than guessed at, and the operator can classify them by hand.
    """
    report: dict[str, Any] = {
        "ensured": [],
        "refreshed": [],
        "migrated": [],
        "skipped": [],
        "unresolved": [],
        "errors": [],
    }
    if sched is None:
        return report
    ensure = getattr(sched, "ensure_builtin_schedule", None)
    absorb = getattr(sched, "absorb_legacy_schedule", None)
    if not callable(ensure):
        report["errors"].append({"stage": "ensure", "error": "scheduler has no ensure_builtin_schedule"})
        return report
    for builtin_id, defaults in _BUILTIN_DEFAULT_PAIRS:
        try:
            ensure(builtin_id, defaults)
            report["ensured"].append(builtin_id)
        except Exception as exc:  # noqa: BLE001 - registration must not brick the scheduler
            report["errors"].append({"stage": "ensure", "id": builtin_id, "error": str(exc)})
    _refresh_stale_builtin_defaults(sched, report)
    if not callable(absorb):
        report["errors"].append({"stage": "migrate", "error": "scheduler has no absorb_legacy_schedule"})
        return report
    try:
        items = list(sched.list_schedules())
    except Exception as exc:  # noqa: BLE001
        report["errors"].append({"stage": "migrate", "error": str(exc)})
        return report
    for item in items:
        if not isinstance(item, dict):
            continue
        legacy_id = str(item.get("id") or "").strip()
        if not legacy_id:
            continue
        target = classify_legacy_duplicate(item)
        if target is None:
            if legacy_id in LEGACY_DUPLICATE_IDS and not item.get("builtin"):
                report["unresolved"].append(legacy_id)
            continue
        try:
            res = absorb(target, legacy_id, carry_enabled=True)
        except Exception as exc:  # noqa: BLE001 - keep reconciling the rest
            report["errors"].append(
                {"stage": "migrate", "legacy_id": legacy_id, "target": target, "error": str(exc)}
            )
            continue
        entry = {
            "legacy_id": legacy_id,
            "target": target,
            "merged_runs": int(res.get("merged_runs") or 0),
        }
        if res.get("removed"):
            report["migrated"].append(entry)
        else:
            report["skipped"].append(entry)
    return report


__all__ = [
    "ANTI_STANDSTILL_CHECK_CMD",
    "ANTI_STANDSTILL_CHECK_CMD_PREVIOUS",
    "ANTI_STANDSTILL_CHECK_CMD_STALE",
    "ANTI_STANDSTILL_CHECK_CMD_V3",
    "ANTI_STANDSTILL_PROMPT",
    "ANTI_STANDSTILL_PROMPT_PREVIOUS",
    "ANTI_STANDSTILL_PROMPT_STALE",
    "ANTI_STANDSTILL_PROMPT_V3",
    "ANTI_STANDSTILL_QUIET_SECONDS",
    "ANTI_STANDSTILL_SCHEDULE_ID",
    "ANTI_STANDSTILL_SCHEDULE_NAME",
    "BUILTIN_SCHEDULE_IDS",
    "DEN_SLA_CHECK_CMD",
    "DEN_SLA_P0_IDLE_MIN",
    "DEN_SLA_PROMPT",
    "DEN_SLA_SCHEDULE_ID",
    "DEN_SLA_SCHEDULE_NAME",
    "DEN_SLA_TARGET_SESSION_ID",
    "JANITOR_SCHEDULE_ID",
    "LEGACY_DUPLICATE_IDS",
    "SPRINT_RETRO_PROMPT",
    "SPRINT_RETRO_SCHEDULE_ID",
    "SPRINT_RETRO_SCHEDULE_NAME",
    "TASK_RECOVERY_SCHEDULE_ID",
    "classify_legacy_duplicate",
    "register_default_builtin_schedules",
]