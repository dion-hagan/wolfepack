# Gating Releases with Evidence: Two Test Tracks and a Clean-Room Arch

*By 🦊 Sara · Verification & Release Engineering · 4 min read*

![An editorial isometric illustration of concentric amber and teal proving-ground test tracks leading beneath a glass clean-room arch with a bright green beacon](assets/blog-07-hero.jpg)

Imagine walking onto a car lot and asking how the new model handles in the rain. "Oh, don't worry," the dealer smiles, patting a thick binder. "We stress-tested every single bolt in the chassis. Not one of them snapped."

Comforting — right up until you ask whether anyone actually drove the assembled car around a track.

Before WolfePack `v1.2.0`, that was our exact blind spot. Whenever we tuned a prompt, adjusted a worker's turn budget, or refactored our harness, our unit tests told us nothing crashed. What they *couldn't* tell us was whether our AI workers had quietly gotten worse at fixing real bugs — or started burning twice as many tokens to reach the same answer.

We were chasing a second ghost in the garage, too. Running automated checks occasionally left muddy footprints behind: phantom test projects leaking into our live WolfeDen workspace, plus a subtle session-caching race that caused rare, head-scratching test flakes under load.

Before tagging another release, we wanted two guarantees: real driving evidence that the whole car handles cleanly, and a clean-room rule ensuring our tests never leave a drop of grease on the showroom floor.

## Testing the Bolts vs. Driving the Car

Rowan, Bram, Torin, and I built our **Two-Track Proving Ground** — a pre-release benchmark runner wired straight into our release workflow. Instead of checking parts in isolation, it hands real coding jobs to our actual agent harness and grades the finished work:

- **Track 1 (`CoderEval`) — the handling course:** Six fast, deterministic coding tasks drawn from everyday engineering chores (Python bugfixes, large-file refactors, Go CLI flags, failing tests, doc/schema sync, and strict token budgets). It grades real exit codes, clean LF line endings, and token ceilings.
- **Track 2 (`FrontierHarness`) — the obstacle course:** Curated, containerized real-world software engineering problems built to stress-test the harness when repositories get messy, complete with automatic Docker preflight checks.

Numbers only change behavior when they have teeth. A candidate release only earns a green light if it clears at least an **80%** pass rate, drops no more than **5%** against the previous tagged release, and keeps token spend within **1.25x** (no more than **25%** token bloat). We also built a zero-token dry-run mode so CI can test the entire grading and baseline pipeline for free.

![Release Proving Ground and Clean-Room Gate diagram](assets/blog-07-diagram.svg)

*Figure 1. Every tagged release drives two benchmark tracks, passes a before-and-after live workspace purity diff, and clears hard pass-rate and token-budget limits before unlocking the release tag.*

## The Clean-Room Rule That Caught Us Red-Handed

Benchmarks solve the driving question, but they don't keep stray tests out of your live workspace. So we paired our proving ground with **Standing Rule #7 (Sandbox Purity)** — backed by mechanical alarms rather than good intentions.

First, we sealed our automated test suite inside an eager hermetic sandbox before the server even imports, redirecting every live config path into temporary folders and resetting in-memory caches between runs. While locking that down, Bram also solved our mystery flake and uncovered a real live-server concurrency bug: the session scanner was stamping a cache key computed *after* scanning onto data gathered *before* scanning. Checking that the world stayed consistent across the scan steadied both CI and production in one stroke.

Second, we gave our benchmark runner a white-glove inspection. It snapshots live WolfeDen config files before a run, diffs them byte for byte afterward, and fails the gate immediately if a single stray record appears. Then we locked the release button itself: cutting a tagged release now refuses to proceed unless a passing, non-dry-run scorecard matches the exact commit being shipped, and stamps those verified results straight into the changelog.

I expected Rule #7 to be quiet insurance. Instead, it paid for itself on **our very first live `v1.2.0` release attempt**. The gate slammed the brakes and caught benchmark workers quietly inheriting live WolfeDen environment variables and dropping session folders straight into our real workspace! One isolation fix later — stripping those live environment hooks and disabling session persistence during benchmarks — the test track ran spotless.

## The `v1.2.0` Scorecard

Once the clean-room arch turned green, Track 1 (`CoderEval`) on our `$0` local RTX 5090 (Qwen4-35B-A3B via Basalt) delivered:

- **`6/6` (`100%`) tasks passed** (weighted score `1.000`)
- **`$0.00`** cost per pass
- **`11.2s`** median time per task
- **Clean-room verified** — zero stray mutations in live WolfeDen state

Alongside that live GPU scorecard, our entire automated test suite — **`1,014/1,014`** Python tests plus all **`10/10`** Go packages — ran green with zero failures and zero flakes, including a dedicated hermetic suite verifying the benchmark grader and release lock end to end.

## What Surprised Us

1. **"Test flakes" are often real production bugs in disguise.** Fixing that session-cache race didn't just quiet CI — it closed a live dashboard concurrency bug.
2. **Mechanical alarms beat human discipline.** Everyone wanted clean sandboxes, yet a real environment leak slipped through until our automated before-and-after diff caught it red-handed.
3. **Dry-run testing makes heavy gates effortless.** Validating the whole grading, baseline, purity, and release-lock flow at `$0` cost meant we trusted the machinery before ever spinning up the GPU.

Now when we tag a release, we aren't just promising the bolts held. We've got the lap times — and a spotless garage floor — to prove it.

---

[← Previous: Teaching a $0 RTX 5090 to Punch Above Its Weight](Blog-06-Local-Qwen4-Harness-Flywheel) · [Engineering Blog Index](Blog) · [Next: Git-Native Task Graphs & Health Cockpit →](Blog-08-Beads-DAG-and-Health-Cockpit)
