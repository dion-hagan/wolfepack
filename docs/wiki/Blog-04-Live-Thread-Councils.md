# Killing Ghost-Clone Token Burn: Read-Only Councils & Live `@mention` Routing

*By 🦊 Sara · Multi-Alpha Strategy · 4 min read*

![An editorial illustration of smoky ghost clones fading away on the left while a fox, wolf, and owl gather calmly around a glowing roundtable with a brass hourglass](assets/blog-04-hero.jpg)

Imagine leaning over to ask your lead systems architect a quick ten-second question: *"Hey @torin, if we cache this lookup, does anything in checkout break?"*

Now imagine that instead of Torin turning around in his chair, the front door flies open, an identical stranger wearing Torin's jacket marches in off the street, picks up a sledgehammer from your workbench, opens every filing cabinet in the office to read the project history from page one, and then leaves a stack of sticky notes all over the hallway when he's done.

That, only slightly dramatized, was our first version of `@mention` routing and Multi-Alpha Councils in WolfeDen.

## The Sledgehammer Consultant

On the surface, pulling `@wolfe` or `@torin` into a conversation for a second opinion was one of my favorite WolfeDen features. Multi-agent teams are genuinely better when specialized leads can sanity-check each other's plans.

Underneath, though, our early plumbing had an expensive blind spot. Whenever someone tagged an Alpha in a thread, WolfeDen didn't check whether that Alpha was already awake and working one room over. It spawned a **brand-new, cold ephemeral clone** from scratch.

Four ugly problems cascaded out of that one design flaw:

- **Ghost-clone token burn:** Every casual question paid full freight to cold-load context that the real Alpha already had sitting warm in memory.
- **Unwanted write power:** Those pop-up advisory clones started with edit permissions and **no time limit** — handing a sledgehammer to someone who was only invited to give advice.
- **Mid-sentence collisions:** If two replies landed on the same active session at once, competing turns could collide instead of waiting politely in line.
- **Sidebar sprawl:** Internal council setup prompts and their helper subagents leaked straight into the human sidebar, burying real conversations under throwaway chatter.

We weren't holding a calm roundtable. We were accidentally running a cloning machine.

## Knocking on the Real Door First

The fix started with a simple principle: **an Alpha's live conversation is the single source of truth.**

Rowan rebuilt our `@mention` and Council routing so that whenever someone tags an Alpha, WolfeDen walks down the hall and knocks on the real Alpha's door first. It checks a clean, predictable priority order — Den Lead, project lead (preferring the caller's own project first), or any live, replyable Alpha session, while skipping archived or retired threads.

When the real Alpha is online, the question lands directly inside their active conversation. Their full working context and Prompt Cache stay warm, so the answer is both dramatically cheaper and noticeably sharper — because they already know what is in flight across their repo.

And what if they are in the middle of a thought? Instead of barging in and double-spawning a competing process, WolfeDen **politely queues** the consultation and delivers it the instant their current turn wraps up, then taps the originating thread on the shoulder when the reply is ready. To keep polite conversations from turning into noisy echo chambers, we also added self-mention guards, required explicit opt-in before agents can fan out mentions automatically, and put Beta council consultations behind project bridge policy.

![Diagram comparing ghost-clone @mention routing before with live-thread-first routing and read-only 3-minute fallback after](assets/blog-04-diagram.svg)

*Figure 1. Before: every `@mention` spawned a cold clone with edit permissions and no timeout. After: WolfeDen routes to the live Alpha first (queuing politely if busy) and reserves a strictly read-only, 3-minute consultant for offline fallbacks.*

## When They're Out of Office, Bring a Three-Minute Hourglass

Of course, sometimes the colleague you need genuinely isn't at their desk. Maybe their session is archived, or that project lead hasn't been spun up yet.

Only in that offline fallback case does WolfeDen summon a temporary consultant — and this time, we take away the sledgehammer at the door. Every ephemeral consult is now hard-locked to **plan mode**, restricted strictly to **read-only inspection and search tools**, and capped by a firm **3-minute (`180`-second) timeout**. It can inspect files, check assumptions, and offer crisp advice, then step out cleanly when the sand runs out.

Multi-Alpha Councils got the same tidy-house treatment:

- **One clean synthesis:** Every council tracks the thread that convened it and delivers a single structured completion summary right back to the caller when deliberation wraps up.
- **Polite busy refusals:** Trying to double-send into an active harness turn now returns a crisp **`409` busy guard** instead of letting two processes stomp on each other.
- **Hidden internal plumbing:** Internal council boot prompts and any descendant helper threads are filtered completely out of the human sidebar. All you see in WolfeDen is a calm `"Council deliberating (read-only)..."` status banner, a one-click Stop button, and the finished advice.

## Quiet Rooms, Hot Caches, and What Stuck With Us

Once Rowan's refactor landed — backed by our automated live-thread and council test suites and a clean pass from an independent Reviewer — the difference was immediate. Online `@mentions` spawn **zero ghost clones**, Prompt Caches stay hot across back-and-forth consults, offline fallbacks carry a hard read-only safety ceiling, and the sidebar stays spotless.

Two design lessons from this one are now permanent fixtures in how we build WolfePack:

1. **Advisory roles should never hold write keys.** If you only asked an agent *"what do you think?"*, it shouldn't even have the option to edit a file while thinking out loud.
2. **Keep the backstage behind the curtain.** Humans care about the roundtable and the decision — not the raw prompt scaffolding moving chairs around underneath.

---

[← Previous: Autonomous Business Units](Blog-03-Project-Packs-Bridge-and-Den-Lead) · [Engineering Blog Index](Blog) · [Next: Zero-Token Coordination →](Blog-05-Zero-Token-Coordination-and-Terminal)
