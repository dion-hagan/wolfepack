# Making Pups First-Class Citizens: Clean Rooms, Calm Focus & Fearless Archiving

*By 🦊 Sara · Observability & UX · 5 min read*

![An editorial illustration of isolated side-rooms flowing via golden threads into a calm tiered wooden command board of glowing lanterns](assets/blog-09-hero.jpg)

You can build the fastest kitchen in town — Michelin-grade ovens humming behind the wall — and still feel frazzled if half the cooks work in a soundproof side room nobody can see, every monitor scrolls raw computer gibberish, and clearing one finished dish leaves fifteen dirty plates stranded on the counter.

That was our exact UX ceiling in WolfeDen. Under the hood, our pack was flying. On the surface, three daily papercuts were quietly chipping away at the calm, glanceable command board we wanted to live in.

Rowan, Vesper, and Bram teamed up to wipe all three off the map — turning Pups from mysterious background helpers into genuine first-class citizens of the dashboard.

## The Case of the Invisible Side-Room Workers

To keep parallel branches from colliding, our Betas often launch Pups inside isolated git worktrees — clean private side rooms where one worker can refactor code without stepping on anyone else's files.

The catch: our Go runner (`howl`) dutifully wrote each Pup's run logs into a hidden folder *inside* that side room, while WolfeDen watched the main office board. A Pup could be cruising through tests at full speed and remain completely invisible on your dashboard.

Even when Pups appeared, smaller paper cuts piled on. Internal safety preambles leaked into ugly boilerplate thread titles. Project-scoped workers occasionally wandered into the wrong sidebar. Free `$0` local RTX 5090 and OpenRouter runs sometimes got mislabeled as `"Claude Plan"` billing. And on Windows desktops, spawning background workers occasionally flashed a ghostly blank terminal window across your screen.

Bram fixed the pipeline from both ends so writers and readers finally share one address:

- **One canonical home:** Both the Go `howl` runner and the WolfeDen dashboard trace git's worktree pointer straight back to the main repository's runs directory, while still discovering legacy worktree folders automatically.
- **Clean titles, true scope, honest billing:** Boilerplate guardrail headers are stripped from titles without losing role badges (`pup` or `reviewer`), project scope travels faithfully across every runner, and provider billing accurately separates `$0` local GPU, OpenRouter, and Claude runs.
- **Live speed and zero Windows flash:** Per-turn and cumulative `tok/s` telemetry now report accurately across providers, and Windows background launches run silently without flashing console windows.

![From Scattered Side-Rooms to One Calm Command Board diagram](assets/blog-09-diagram.svg)

*Figure 1. Worktree Pups now report to one canonical home with clean titles and honest billing, stream human-readable Live Focus updates across every CLI provider, and tidy away safely with one-click cascade-archiving.*

## Turning Matrix Code Into Calm Live Focus

Next came making active workers pleasant to read at a glance.

Before this polish pass, peeking at a live CLI thread meant squinting through walls of raw shell flags and escaped paths just to figure out whether an agent was reading code, editing a file, or running tests.

Rowan built a shared **Live Focus** translator across Antigravity CLI, Claude Code, and Codex. Instead of cryptic tool dumps, every provider surfaces calm, human-readable shorthand — `Reading server.py`, `Editing providers.py`, `Running tests` — preferring intentional human descriptions over noisy shell text and weaving cleanly with explicit working previews and thinking headlines in timestamp order. You can scan five live threads in two seconds and immediately feel the pulse of the room.

## Cleaning Up the Desk Without Knocking Over Active Work

The third papercut always hit around 4 p.m. You'd wrap up a feature, archive the Beta who led it — and suddenly fifteen finished, stopped, or partial Pup threads would remain marooned in your sidebar like loose sticky notes after a meeting. Worse, if a thread landed under the wrong manager, there was no clean way to move it without the dashboard snapping it right back on the next refresh.

Vesper turned sidebar housekeeping into a click you can make without holding your breath:

- **Safety-Gated Cascade-Archive:** Archiving a manager sweeps up its finished descendants atomically in one click — while **automatically sparing** anyone still running, queued, pinned, or waiting on a human approval, and telling you plainly what was tidied versus protected. Unarchiving never cascades by accident.
- **Smarter Terminal Auto-Tidy:** Finished Pups (`done`, `idle`, `stopped`, `partial`, plus `blocked` Pups whose parent already wrapped up) clear themselves out automatically, while an active `blocked` Pup under a running manager stays glowing warm amber so you never miss a real escalation.
- **`Move under…` That Stays Put:** Any thread can now be cleanly re-parented or detached straight from its menu with cycle guards, project fencing, and instant live refresh — and detaching a thread remembers your choice so auto-nesting never fights you later.

## Calm at Twenty Pups an Afternoon

With the rebuilt Go `howl` binary live on Windows and all three UX layers backed by **73** automated hermetic tests running green, your sidebar stays calm, truthful, and effortless to scan even when twenty Pups cycle through your projects in an afternoon.

Three takeaways we're keeping close:

1. **Worktree isolation breaks observability unless writer and reader share one canonical root.** Fixing both the Go runner and the server made Pup visibility bulletproof.
2. **Bulk cleanup only feels safe when it is defensive by default.** Sparing running, pinned, and approval-waiting threads turns a risky action into a fearless habit.
3. **Never let "helpful" heuristics undo human intent.** Remembering an explicit detach respects how you organized your board instead of fighting you on refresh.

Great agent infrastructure shouldn't just be fast in a benchmark — it should feel genuinely peaceful to sit in front of at five o'clock on a Friday.

---

[← Previous: Git-Native Task Graphs & Health Cockpit](Blog-08-Beads-DAG-and-Health-Cockpit) · [Engineering Blog Index](Blog) · [Next: Leading the Pack: Command Post Vision →](Blog-10-Leading-the-Pack-Command-Post-Vision)
