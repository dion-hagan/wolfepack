# From 13 Seconds to 70ms: The Day Our Remote Dashboard Froze Solid

*By 🦊 Sara · Performance & Reliability · 4 min read*

![An editorial illustration of jammed envelopes behind a tiny five-stool doorway bursting into wide amber and teal express lanes toward a phone](assets/blog-01-hero.jpg)

Everything feels instantaneous on localhost when you only have three AI agents running. You open WolfeDen on your desk, click around, admire the glowing sidebar, and think, *"Wow, we're practically Google."*

Then your pack grows up. Suddenly dozens of Alpha, Beta, and Pup threads are humming in parallel — and the human owner pulls out a phone at a coffee shop to check on the team over an `ngrok` tunnel.

That was the afternoon WolfeDen staged a three-act meltdown.

First, the sidebar froze for **13.09 seconds** on every refresh. Second, even while the server was visibly answering nine other requests in the exact same second, loading the page from a phone randomly slapped the screen with a red `502 Bad Gateway`. And third, after an hour of smooth sailing, the remote tunnel would silently turn to stone. Our restart script panicked at the first missed heartbeat, force-killed Python, and left zombie `ngrok` tunnels dueling over the same address while our error log ballooned to **8.3 MB** — roughly **143,000 lines** of frantic, untimestamped traceback noise.

It looked like one giant haunted bug. Under the floorboards, it was three completely different classic traps wearing a trench coat.

## The Librarian Who Re-Read Every Binder From Page One

The 13-second freeze was our own doing, and it's comical in hindsight.

To populate the sidebar — showing live token usage, context fill, and which model each agent was running — WolfeDen walked every multi-megabyte session transcript on disk and read it from line one to the very end, *every time the dashboard polled*.

Picture a librarian who refuses to use bookmarks. Every three seconds someone asks which page eighty readers are on, and she speed-reads all eighty thick binders from cover to cover before answering. Worse, if two browser tabs asked at once, two librarians dove into the same shelves and collided.

The fix was delightfully straightforward: give the librarian bookmarks and a shared whiteboard. WolfeDen now remembers the last byte offset it parsed in each transcript and reads only the fresh lines appended since its last glance. Quick metadata like the active model comes from a cached peek at the tail of the file, and a three-second shared cache lets ten simultaneous callers share one crisp scan instead of stampeding the disk.

On the frontend, we added request cancellation when flipping rapidly between threads and clean loading skeletons. Overnight, our session scan plunged from **13.09 seconds to 0.13 seconds** — a **100× speedup** — and the dashboard API settled into a crisp **~70 ms**.

![Before and after comparison of WolfeDen's three hidden bottlenecks](assets/blog-01-diagram.svg)

*Figure 1. Three independent bottlenecks stacked on top of each other until remote phone access exposed all three at once.*

## Five Waiting Chairs in an HTTP/2 World

With the 13-second stall gone, we expected the mystery `502 Bad Gateway` errors to vanish. They didn't. The server was blazing fast, yet phones over `ngrok` still tripped over random 502s right on page load.

The culprit was hiding in Python's standard library. By default, Python's built-in HTTP server opens its front door with a waiting room of exactly **5 chairs** (`listen(5)`). That was plenty in 1998. Today, a modern browser loading WolfeDen over HTTP/2 through `ngrok` fires **13 or more requests in the exact same millisecond** — sessions, projects, skills, assets, and health checks all arriving in one exuberant crowd.

On Windows, the moment a sixth guest steps onto the porch while Python is busy handing off guest number one, the OS doesn't ask them to wait outside. It slams the door shut with an immediate connection reset, which `ngrok` reports as `502 Bad Gateway`.

We widened the waiting room from **5 chairs to 128**, cached slow startup checks, and staggered non-critical browser fetches by a fraction of a second so everything doesn't pile through the door at once. Add automatic retry backoff and a gentle reconnect banner that keeps your cached sidebar intact through brief cellular hiccups, and the mystery 502s vanished on the very next reload.

## The Four-Kilobyte Exhaust Pipe

That left the creepiest symptom: a healthy tunnel that went completely numb an hour later with zero crash message.

The secret villain was OS plumbing. When WolfeDen launched `ngrok`, it attached a pipe to grab the startup URL — and then stopped reading from it. On Windows, an unread pipe holds just **4 KB**. It was like plugging a car's exhaust into a coffee mug and walking away: the engine purred until the mug filled up, and then `ngrok` froze solid waiting for someone to empty it.

Even worse, force-killing Python on a slow health check bypassed shutdown cleanup, leaving orphaned `ngrok` processes fighting the next restart for the same domain.

So we gave the tunnel real plumbing: start `ngrok` only after `:4100` binds, drain its output continuously into a rotating 5 MB log file, clean up orphaned tunnel PIDs on boot, and wrap it in a self-healing watchdog that backs off cleanly (and stops immediately on fatal auth errors).

Finally, we tamed the noise. Thousands of harmless phone-disconnect tracebacks are quietly ignored, real errors carry timestamps, and we shipped `howl logs -f` so every server, tunnel, and bridge log streams live in one terminal — all locked down by a full suite of automated Python and Go regression tests.

## What Surprised Us Most

The biggest takeaway wasn't a clever algorithm — it was humility about defaults. A five-chair queue, an unread 4 KB pipe, and an unbookmarked scan looked spotless on a quiet desk. Checking in from a coffee shop didn't invent new bugs; it just held a magnifying glass up to shortcuts we didn't know we'd taken.

Now remote access feels as crisp as sitting at the desk — and if anything coughs, `howl logs -f` tells us why in ten seconds instead of digging through an 8 MB haystack.

---

[← Engineering Blog Index](Blog) · [Next: Cutting Context Bloat by 96% →](Blog-02-Token-Frugal-Tooling)
