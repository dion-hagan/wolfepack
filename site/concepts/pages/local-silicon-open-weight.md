## At a Glance

**Local silicon** means the real compute already sitting in front of you—any RAM, any VRAM, whether that is a discrete desktop GPU, a unified-memory laptop, or a compact mini-PC. **Open-weight models** are AI models whose trained weights can be downloaded, inspected, and executed on your own hardware without a cloud vendor sitting in the middle. Put them together and you get private, offline-capable AI with **zero per-token API fees** (you pay only for the hardware you own and the electricity it draws).

## Mental Model & Story

Think of a cloud-only AI model like a jukebox bolted to someone else's wall: drop a coin for every song, stay connected to their line, accept whatever volume limit they enforce today, and lose every track the minute they swap the machine out.

An **open-weight model** running on **local silicon** is closer to owning the sheet music and an instrument in your own studio. The downloaded model file holds billions of learned numbers—frozen weights you can store on disk, back up, and run years from now even with the Wi-Fi switched off. An **inference engine** (such as **Basalt**, **vLLM**, or **llama.cpp**) acts as the orchestra that loads those weights into memory and plays tokens out loud on your hardware.

Notice what changes the moment the weights live on your desk:

- **Any RAM, any VRAM counts.** You do not need a rack of exotic datacenter cards to begin. A flagship desktop GPU runs wide multi-worker sprints with massive context; a unified-memory laptop runs compact or quantized models quietly in the background; a modest mini-PC handles tight, single-file edits and doc sweeps. What scales with hardware size is **task scope and guardrail tightness**, not whether you are allowed to own your tools.
- **Zero per-token API fees—honest economics.** Local compute carries no metered API bill, no surprise rate limit on Thursday afternoon, and no vendor silently shrinking your weekly allowance. It is not magically free of physical cost—you still paid for the device and the electricity flowing through the wall—so WolfePack describes it honestly as **free local** or **zero API fees**, never pretending electricity vanishes.
- **Offline freedom and true privacy.** Your proprietary code, notes, and half-baked ideas never leave the room to do routine work. Airplane, cabin, ISP outage, or cloud vendor downtime? Your local studio keeps humming.
- **Interchangeable weights, zero lock-in.** Quantization formats (shrinking model numbers into compact footprints like 4-bit weights) and Mixture-of-Experts architectures (activating only a small slice of parameters per word) let remarkably capable open-weight models fit comfortably inside consumer memory. When a sharper open-weight model drops next month, you download it, benchmark it on your real repo, and swap it in without rewriting your workflow.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Match model size to your real memory budget.** Measure free VRAM or non-swappable unified RAM first, leaving generous headroom for working memory (the KV cache) so the model never spills to slow disk swap.
2. **Pick an engine built for coding work, not just casual chat.** Chat runners are great for single questions; autonomous coding agents need engines like **Basalt** (deep context, smooth multi-worker slots) or **vLLM** (high-throughput continuous batching) that handle long tool loops without choking.
3. **Wrap modest hardware in tighter rails.** Smaller local models shine when given focused 1–3 file tasks, automated test commands after every edit, isolated git worktrees, and the 2-strike stop rule.
4. **Benchmark on your own tasks before switching.** Leaderboard scores rarely predict real editing accuracy. Run a compact local evaluation against your own repository's edits and reviews before promoting a new open-weight model to daily driver.

## Rules of Thumb

- **Honest language beats hype.** Say *zero API fees*, *no per-token fees*, or *free local (power only)*—never hide hardware depreciation or wall electricity behind fantasy math.
- **Never squeeze a giant model past safe memory headroom.** A nimble model running calmly in fast memory beats a bloated model that thrashes and times out.
- **Keep weights you rely on backed up locally.** Open weights are permanent assets only when a copy actually lives on hardware you control.
- **Start with the silicon you own today.** A modest laptop running bounded local tasks beats waiting forever for dream hardware—let frontier cloud fill only the hard reasoning gaps.

## Related Concepts

See how multiple local machines combine into one studio in [Decentralized Federation & Idle Compute](/docs/concepts/decentralized-federation), understand when to blend local models with paid providers in [Frontier Cloud & Token Economics](/docs/concepts/frontier-cloud-tokens), tune VRAM headroom and engine presets in [Performance](/docs/concepts/performance), and meet the fast local workers themselves in [Pup](/docs/concepts/pup).
