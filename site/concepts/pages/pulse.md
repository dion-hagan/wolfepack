## At a Glance

**Pulse** is WolfeDen's clock-aligned self-restart and release checkpoint protocol. On a predictable **hourly `:00`** cadence (the shipped default; configurable from 10 to 60 minutes)—with a **5-minute Wind-Down**, a **+3-minute Lock Drain grace**, **skip-if-clean** logic, and **7.4-second zero-force restart**—Pulse upgrades your running studio onto the latest merged `HEAD` without ever dropping active work or killing mid-turn agents.

## Mental Model & Story

WolfeDen is a *co-evolving studio*: your agents routinely improve WolfeDen itself, landing fixes to `main` while other threads are actively shipping features. Without a graceful checkpoint rhythm, you face an ugly choice: either never restart (running hours behind `main` on stale server code) or kill the server mid-flight (severing active Betas, losing in-progress streams, and corrupting half-written state).

Pulse solves this the way modern production infrastructure handles rolling deploys—with a predictable timetable everyone can read. Every hour (at `:00` by default), Pulse inspects `git HEAD` against the running build:
- **If nothing merged (`drift = 0`), Pulse does nothing (`skip-if-clean`).** Zero disruption, zero restart.
- **If `main` advanced (`drift >= 1`),** Pulse enters **Wind-Down** 5 minutes before the top of the hour (`:55`), injecting a crisp 1-line `[Pulse: 4m to lock | drift: 2 commits | phase: wind_down]` banner into active turns. Agents finish their current edit, commit/checkpoint WIP, and hold new Pup spawns.
- **At `:00` (Lock Drain, `+3m` soft grace),** active turns wrap cleanly, the server checkpoints live Lead Alpha seats, restarts onto the new `HEAD` in **7.4 seconds**, and **auto-resumes** Lead Alphas seamlessly on fresh code.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Check live status anytime** via `GET /api/pulse/status` or the compact Pulse indicator in WolfeDen's top bar.
2. **During `sprint` (`:00–:55`):** Build, spawn Betas/Pups, and merge normally—full speed ahead.
3. **During `wind_down` (`:55–:00`, `-5m`):** Commit or cleanly park in-progress edits and hold launching brand-new long-running Pups until the window clears.
4. **During `lock_drain` (`:00–:03`, `+3m` grace):** Finish your current turn cleanly so WolfeDen executes a zero-force restart and auto-resumes on the new build.

## Rules of Thumb

- **No drift = no restart.** Pulse skips cleanly whenever `main` has not moved, so idle or docs-free windows stay untouched.
- **Never force-kill an active agent just to reload UI changes.** Let the next `:00` Pulse window drain turns cleanly in 7.4 seconds.
- **Hold new Pup spawns during the final 5 minutes.** A Pup started at `:58` would immediately collide with `:00` Lock Drain; queuing it for `:01` gives it a full 54-minute sprint runway.
- **Trust the checkpoint + auto-resume loop.** Because Beads, git worktrees, and shift checkpoints persist on disk, Lead Alphas pick right back up after restart with zero lost context.

## Related Concepts

See how Pulse anchors sustainable delivery cadence in [Pack Sprint](/docs/concepts/pack-sprint), how threads preserve state across restarts in [Threads](/docs/concepts/threads), and how Betas wrap branches before lock in [Beta](/docs/concepts/beta).