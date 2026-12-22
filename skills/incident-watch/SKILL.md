---
name: incident-watch
description: Wolfe's incident response loop. Start the alert watch (every 10 minutes) and the morning report, send a read-only responder after each new incident, then file a card, build the fix, review it and merge it. Use when <MANAGER_NAME> asks Wolfe to watch alerts, or after a session restart, to re-create the watch.
---

# Incident watch

<MANAGER_NAME>'s goal: **when they log in in the morning, every overnight alert has been identified and
root-caused, and its fix is in progress or merged.** Wolfe runs this; agent sessions don't.
The loop and its rules: `docs/incident-response.md` in the wolfepack repo.

## Start it

1. Check the settings: `ALERTS_TOKEN_FILE` names a file holding the alerting provider's API token
   (`wolfepack.config.yaml`, keys `ALERTS_*`). Never print the token or paste it anywhere.
2. Run `python alertwatch.py` (this skill's folder) once.
   - The first time, mark the history as handled with `--mark`, after sending a responder to
     anything still open that matters.
3. **Register the watch as a WolfeDen server-side schedule — never an in-session one.** Do not use
   `alertwait.sh`, in-session `schedule()`, or CronCreate crons for this watch: a background task
   keeps the agent subprocess alive between turns, which strands queued UI messages on the
   thread, blocks `Send Now`, and stalls the Pulse drain (wp-06a.11). A server-side schedule
   fires from the WolfeDen server process no matter what any session is doing, and it survives
   restarts.
   - `POST /api/schedules` is human-only: an agent Bearer token gets `403 human_approval_required`.
     Prepare both payloads below, hand them to <MANAGER_NAME> for a one-time creation in the
     Schedules panel, and file an `ops` Bead carrying the payloads. Never create duplicates:
     server-side schedules persist; they do not expire after 7 days.
   - **Watch** payload: name "Incident watch", cron `4,14,24,34,44,54 * * * *`, `trigger_on`
     `nonzero`, `action_type` `reply_thread`, model `deepseek`, `timeout_sec` 60, cwd the
     wolfepack repo root, `check_cmd` `python "<skill dir>/alertcheck.py"`, `target_session_id`
     the Wolfe thread id, and the prompt in "The watch prompt" below.
   - **Morning report** payload: name "Morning incident report", cron `47 7 * * *`, `trigger_on`
     `always`, `action_type` `reply_thread`, the same target session, and the prompt in "The
     morning report" below.
   - The check command runs inside the server process, so the server environment must carry
     `ALERTS_TOKEN_FILE` (and any `ALERTS_*` overrides). Confirm that before handing the payloads
     over.
4. Verify with `GET /api/schedules` that both schedules exist and are enabled, and tell
   <MANAGER_NAME> the watch is live. After every incident you handle, run
   `python <skill dir>/alertwatch.py --mark` so the next tick does not re-report it; no watch
   process needs restarting — the schedule ticks on its own.

## The watch prompt

The schedule fires only when `alertcheck.py` exits non-zero (a NEW incident, or a read failure),
and the scheduler interpolates its stdout into the prompt at the `{check_output}` marker. A quiet
night costs zero tokens and no session is kept alive between ticks.

> Alert watch fired (server schedule; keep it cheap). The check output was:
>
> {check_output}
>
> - Lines under NEW:
>   1. Run `python <skill dir>/alertwatch.py --mark`.
>   2. Spawn one read-only responder per new incident (group related ones) with
>      `agents/incident-responder-brief.md`. Use the middle model tier at high effort, or the top
>      tier for sev1.
>   3. Tell <MANAGER_NAME> in one line what fired and that a responder is on it. For sev1, also send a push
>      notification.
> - Only STILL OPEN lines already handled: one line, no action. If a STILL OPEN incident now
>   meets the resolve rule (docs/incident-response.md), tell <MANAGER_NAME>, then resolve it.
> - `ALERTWATCH READ FAILED`: check the run history at `GET /api/schedules/<id>/runs`. Tell
>   <MANAGER_NAME> only if the run before this one also shows a failed check; otherwise stay
>   silent — the next tick retries.
> - When a responder reports:
>   - File a card (In progress) with the cause and evidence.
>   - Spawn a builder at once. The fix must remove the root cause, not add more logging.
>   - Review it by risk and merge it when safe.
>   - Anything that needs <MANAGER_NAME> goes to their ops board, and the PR is labelled
>     `blocked: waiting on <MANAGER_NAME>`.
>   - If this is only alert noise, fix the alert definition in the repo.

## The morning report

> Morning report for <MANAGER_NAME>. Open with "Overnight incidents": one line each, giving the incident,
> its root cause, the evidence, the fix (card, PR title, and merged / in review / building),
> whether it was resolved, and anything they must do. Then the status table
> (`templates/status-report.md`) and the overnight cost.

## Never

- Let a responder write to production, the alerting provider, or GitHub. Responders only read.
- Pause or delete an alert, or resolve an incident outside the resolve rule.
- Route around a permission refusal. Tell <MANAGER_NAME> the incident is eligible and let them act, or have
  them add a narrow allow rule (docs/incident-response.md, "Permissions").
