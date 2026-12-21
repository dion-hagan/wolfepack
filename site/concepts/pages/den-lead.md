## At a Glance

The **Den Lead** is an optional, portfolio-wide chief of staff (Level 4 Meta-Alpha) who sits above individual repositories. They have read visibility across every project in your WolfeDen studio, triage cross-project priorities, resolve routine cross-project Tier-2 permission requests, and coordinate Project Lead Alphas through audited `#bridge` memos—while strictly respecting each project's independence.

## Mental Model & Story

Imagine running three software products at once: an API backend, a customer web app, and an internal data pipeline. If every team lead only sees their own repo, cross-cutting work stalls whenever Repo A waits on a schema change in Repo B. Without a coordinator, *you*—the Human CEO—become the human message router, copying status updates from tab to tab.

The Den Lead solves that bottleneck like an experienced VP of Operations. You tell the Den Lead your afternoon priority ("Ship the checkout retry fix first, then prep Friday's release notes"). The Den Lead inspects every project's live status and Beads backlog, drops concise `#bridge` memos to the right Project Alphas, and surfaces one calm summary card in your [Inbox](/docs/concepts/inbox). Crucially, the Den Lead does **not** barge into a repo and start editing code behind a Project Alpha's back. Whenever a project has a live Lead Alpha seated, the server mechanically enforces **Lead Alpha Sovereignty** (`403 live_lead_seat_exists`), ensuring direction always flows through the official `#bridge`.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Set a Den Lead seat** in WolfeDen under `Settings → 0. Den Lead` (or keep it off if you only run a single repository).
2. **Talk portfolio strategy in the Den Lead thread** whenever an ask spans multiple repositories, needs reprioritization, or requires checking fleet-wide capacity.
3. **Review visual rollups in [Inbox](/docs/concepts/inbox)**—the Den Lead summarizes multi-project progress into compact dark/light HTML report cards instead of walls of terminal text.
4. **Let Project Alphas escalate to `#den`** when they hit a cross-project dependency or a Tier-2 permission deadlock they cannot resolve inside their own fence.

## Rules of Thumb

- **Delegate across, never around:** As long as a project has a live [Alpha](/docs/concepts/alpha), the Den Lead steers via `#project` [Project Packs & Bridge](/docs/concepts/project-packs-bridge) memos—only waking a project directly when no live Lead seat exists.
- **Tier-3 stays Human CEO only:** The Den Lead can clear routine Tier-2 project permissions on non-restricted repos, but secrets, billing, production writes, and Model Stack switches always stop at the [Permissions & Guardrails](/docs/concepts/permissions-guardrails) Tier-3 wall.
- **Default to async Inbox memos:** Use `#project` inbox memos (~50 tokens, zero interruption) for normal coordination, reserving urgent Direct Dispatches for true right-now blockers.
- **Keep it optional for solo repos:** If you are working on one repository, a single Project Alpha is all you need—add a Den Lead once you juggle two or more active repos.

## Related Concepts

Continue exploring how portfolio coordination flows down the chain of command: inspect [Alpha](/docs/concepts/alpha) for single-repo leadership, [Project Packs & Bridge](/docs/concepts/project-packs-bridge) for cross-repo messaging, and [Permissions & Guardrails](/docs/concepts/permissions-guardrails) for the exact approval boundaries.
