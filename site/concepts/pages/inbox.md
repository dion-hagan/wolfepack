## At a Glance

The **Inbox** is WolfeDen's dedicated **"For Your Eyes"** visual review queue. Whenever Alphas or the Den Lead produce rich deliverables meant for human reading—theme-safe **HTML report cards**, **SVG diagrams**, **images**, **PDFs**, or **Markdown specs & retros**—the Inbox extracts them with zero LLM tokens and surfaces them in one calm, filterable stage with a one-click **Jump to Source Thread** button.

## Mental Model & Story

When three parallel branches are humming at once, the best outputs your agents create—benchmark comparisons, UI audit mockups, release checklists, architecture diagrams—easily get buried under forty lines of test logs and tool call chatter in thread scrollback. Checking progress starts feeling like excavating a chat archive.

The Visual Output Inbox separates **signal meant for the Human CEO** from **working chatter meant for agents**. Think of it as the executive reading folder on your desk. A fast, mtime-cached local indexer watches transcripts and recorded artifacts across your project (or across the whole Den), pulls every visual deliverable into a scannable queue with type badges (`HTML`, `IMG`, `PDF`, `MD`) and unread dots, and renders each one cleanly inside a strictly sandboxed preview frame. Opening an item marks it read automatically; if a chart or spec sparks a follow-up, **Jump to Source Thread** drops you right into the exact conversation that produced it.

## Visual Diagram

[[CONCEPT_VISUAL]]

## How to Use It

1. **Glance at the Inbox Peek Strip** inside [Threads](/docs/concepts/threads) to see how many new visual deliverables arrived while you were away.
2. **Switch to the `Inbox` page** and filter by deliverable type (`All`, `HTML`, `Images`, `PDF`, `Markdown`) or toggle `Unread only`.
3. **Inspect safely in Dark or Light mode.** HTML and SVG report cards inherit WolfeDen's live theme variables (`--bg`, `--surface`, `--text`, `--accent`) inside a sandboxed iframe (`sandbox="allow-scripts"`, no `allow-same-origin`, zero external CDNs).
4. **Toggle `Preview | Source` or `Expand`** when you want to inspect raw markup or view a wide benchmark table full-screen.
5. **Click `Jump to Source Thread`** to reply directly to the Alpha who authored the deliverable, or click `Mark all read` once you have reviewed the wave.

## Rules of Thumb

- **Alphas & Den Lead emit HTML report cards; Betas & Pups stay plain Markdown.** Keeping visual cards at the leadership layer prevents low-level build chatter from cluttering your Inbox.
- **Every local file stays workspace-fenced.** Markdown, image, and PDF previews only serve paths strictly inside your project's configured `root_cwd` and allowed `extra_dirs`.
- **Zero extra token burn.** Inbox extraction runs deterministically on local files and transcript indexes—never invoking an LLM just to build your reading list.
- **Pair Inbox review with Action Cards.** Use Inbox to review reports and specs, and click interactive Action Cards inside threads whenever an Alpha needs a crisp decision.

## Related Concepts

Learn how Inbox sits beside [Threads](/docs/concepts/threads) and [Command](/docs/concepts/command), and how the [Den Lead](/docs/concepts/den-lead) uses Inbox to deliver portfolio-wide rollups.
