## At a Glance

**Threads** is WolfeDen's live conversation workspace—holding persistent, **warm** agent sessions for your Den Lead, Alphas, Betas, and nested Pups alongside a right-hand Workspace Panel (Changes, Console, Search, Artifacts). Every thread displays a 1-line iMessage-style status preview and a live **Context %** meter so you always know what an agent is doing and when it needs a fresh shift.

## Mental Model & Story

Why does a long AI coding chat feel razor-sharp at minute five and sluggish, forgetful, or expensive by hour two? Because of the **context window**—the model's finite short-term working memory holding system rules, file reads, tool outputs, and conversation history combined. As context climbs past 70–80%, attention blurs and every new turn costs more to re-read.

WolfeDen treats threads like engineering shifts rather than infinite scrollback logs:
1. **Warm Streams:** While a thread is active, WolfeDen keeps the underlying session warm so **70–95% of prompt tokens** hit the provider's prompt cache—cutting latency and cloud cost by up to 5–10×.
2. **Live 1-Line Sidebar Previews:** Every Alpha and Beta updates a crisp status subtitle (`Working:`, `Action needed:`, `Blocked:`, `Done:`) so you can scan ten parallel threads in two seconds without opening any of them.
3. **Compaction → Shift Rotation:** When context swells, WolfeDen compresses older turns in place (*Compaction*). After a bounded number of compactions (default `2`) or child runs, WolfeDen automatically hands the baton to a fresh `0%`-context continuation thread (*Shift Rotation*) carrying a structured zero-drop handoff summary plus your live Beads queue.
4. **`/clear` Worktree Rebinding:** When an idle Beta moves to a new branch, Alpha rebinds it cleanly into the new git worktree with `0%` context and archives the finished shift automatically.

## Visual Diagram

[[CONCEPT_VISUAL]]

## How to Use It

1. **Scan the sidebar previews first.** Amber `Action needed` and `Blocked` subtitles tell you immediately where human judgment unblocks the pack.
2. **Watch the `Context %` meter in the thread header.** Peak reasoning lives in the **45–55%** band; let WolfeDen rotate shifts before a thread turns heavy.
3. **Check the Inbox Peek Strip** pinned near the top of the Threads sidebar whenever unread visual reports are waiting for review.
4. **Use the right-hand Workspace Panel** to inspect live git diffs, console output, and thread artifacts without leaving the conversation.
5. **Never fear archiving.** Finished shifts and completed Pups archive cleanly while staying 100% searchable through `Command → Memory` Recall.

## Rules of Thumb

- **Know the three resets:** *Compaction* compresses in place; *Shift Rotation* starts a fresh `0%` continuation automatically; *`/clear`* rebinds an idle Beta to a new worktree `cwd`.
- **Keep active sidebar threads lean.** One live root thread per Project Alpha and one per named Beta makes scanning effortless.
- **Avoid raw whole-file dumps.** Index large files first (`source-index` / `codeexec`), which cut context bloat by **96.2%** (`175k → 6.7k` tokens) in production benchmarks.
- **Clear warm amber flags promptly.** Switching `Action needed` or `Blocked` back to `Working` or `Done` keeps sidebar highlights high-signal.

## Related Concepts

See where rich visual outputs go in [Inbox](/docs/concepts/inbox), how finished shifts survive restarts in [Pulse](/docs/concepts/pulse), and how Betas reuse threads cleanly in [Beta](/docs/concepts/beta).
