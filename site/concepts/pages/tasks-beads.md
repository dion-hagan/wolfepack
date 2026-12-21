## At a Glance

**Tasks / Beads** (`bd`) is WolfePack's git-native, dependency-aware task graph that lives directly beside your source code. Every multi-step feature, bugfix, or follow-up is tracked as a **Bead** moving cleanly through `open → in_progress → blocked → closed`, attached to a parent **Initiative** (epic) and linked to live agent threads, git branches, and pull requests.

## Mental Model & Story

External project boards fail multi-agent teams for two simple reasons: agents cannot reliably see real task dependencies without burning tokens scraping web APIs, and work quickly drifts out of sync with git branches and pull requests. Soon, two workers accidentally build overlapping code while a critical prerequisite sits unnoticed in a comment thread.

**Beads** brings task tracking into the exact same engineering substrate as your repository. Every Bead has a short ID (like `wp-643.13`), a priority (`P0–P3`), explicit dependency edges (`bd dep add`), and a parent Initiative (`issue_type="epic"`). Because dependencies are first-class data, asking "what can we start right now?" is a single deterministic query: `bd ready --json`. If Backend API is still `in_progress` or `blocked`, Frontend UI automatically stays out of the ready queue—preventing wasted runs and merge thrash. And when the final child Bead closes, the parent Initiative rolls cleanly to `closed`, keeping your roadmap honest with zero manual board grooming.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **File a Bead the same turn an actionable ask arrives.** Attach every non-epic Bead to a matching Initiative (`--parent <epic-id>`) so there are zero orphaned tickets.
2. **Query `bd ready --json`** (or open `Command → Tasks` in WolfeDen) to see unblocked work sorted by priority.
3. **Link live execution artifacts** (`POST /api/beads/<id>/links`) to bind the active thread, git worktree branch, and PR number directly to the Bead.
4. **Enable optional Ready-Queue Auto-Wake (`auto_drain_ready`)** on a project if you want WolfeDen to send a zero-token nudge to your idle Project Alpha whenever unblocked Beads are waiting and capacity/Pulse guardrails are green.
5. **Close Beads when verified & merged**, and let Initiative status sync automatically with its children.

## Rules of Thumb

- **Zero orphaned Beads:** Every actionable Bead belongs under an Initiative (`Initiative: <Name>`). Tiny 1-line typos or read-only Q&A do not need a Bead.
- **Encode real blockers, not wishful checklists.** Only add a dependency edge when Task B genuinely cannot verify or land until Task A finishes—otherwise let independent branches run in parallel.
- **Drain & audit before going idle.** Alphas always check `bd ready --json`, unread `#bridge` inbox memos, and Initiative status sync before marking themselves `Done`.
- **Keep ideas captured, WIP bounded.** File every great future idea as an `open` Bead immediately so nothing gets forgotten, while pulling into active sprints only what fits inside [Pack Sprint](/docs/concepts/pack-sprint) stride.

## Related Concepts

See how Tasks live inside [Command](/docs/concepts/command), how [Alpha](/docs/concepts/alpha) drains the ready queue, and how Initiative throughput shapes your [Pack Sprint](/docs/concepts/pack-sprint) cadence.
