# PackGrid: Pooling Every Idle Machine Into One Local AI Studio

*By 🦊 Sara · Vision & Philosophy · 7 min read*

![Bold mid-century constructivist poster illustration: heroic goggled wolves and clever foxes across tiered geometric workshops cooperatively pooling glowing amber and teal compute blocks along golden cable rails into a radiant crystalline PackGrid core above a sunlit neighborhood, framed by crimson-and-gold dawn sunbeams](assets/blog-21-hero.jpg)

It is late in the studio, and the only sound is one tower doing all the work. The RTX 5090 hums through another overnight batch of agent runs, its 32 GB of VRAM fully booked — while on the desk beside it, a 48 GB Apple M4 Pro laptop sits closed and silent, its unified memory completely idle. The home Linux box in the closet is asleep. An old desktop under the table hasn't run anything but a print server in months.

Every builder has this room. The question we kept asking was never "how do we get more compute?" It was "why is most of the compute we already own asleep?"

## The Reflex to Rent

When a local studio hits its ceiling, the industry's default answer is to rent: more cloud GPUs, bigger instances, another meter ticking per token. Renting works — right up until the bill becomes the architecture, and until every prompt, every diff, every secret-adjacent piece of context has to leave the building to do its work.

We wanted the opposite reflex. Before renting a single token, pool what the house already owns — not as an austerity measure, but as studio practice, the same instinct that makes a workshop share one loud table saw instead of buying five.

## A Silent Laptop Joins the Stack

The first brick went in quietly. An M4 Pro with 48 GB of unified memory, paired to the Windows RTX 5090 workstation over a private Tailscale tailnet — no public ports, no exposed IPs, no token in any config file. The whole pairing is a handful of zero-flag commands: `howl node init` detects the tailnet address and local models, `howl node token generate` mints a shared secret straight into the macOS Keychain or Windows HKCU environment (printing only its SHA-256 fingerprint), and `howl node serve --caffeinate` keeps the laptop awake for unattended runs. From there, `howl node probe`, `howl node bench`, and `howl node status` all read their defaults from one non-secret config file, and the token can cross machines with `howl node token send` and `howl node token import` without ever being pasted into a chat window.

![Bold constructivist poster illustration: a monumental charcoal-and-brass four-core desktop GPU tower on the left linked by an arched crimson-and-gold steel truss bridge streaming luminous compute cubes across to a sleek two-core aluminum laptop on the right, guided by a goggled wolf and a clever fox waving signal flags beneath radiating golden sunbeams](assets/blog-21-art-1.jpg)

Then we put both machines through the same exam. `howl node bench` — the matched suite behind `bench-lan-vs-5090.py` — ran the identical Qwen4-35B-A3B model across three coding and review tasks (`short_edit`, `diff_review`, `structured_json`) at one and two concurrent slots, on the desktop GPU and on the laptop over the tailnet. Every run came back **3/3 OK**, on both machines, at both concurrency levels.

The Windows RTX 5090 (`local-basalt`, 32 GB VRAM, 4 slots) served the suite at **358.7 tok/s** at 1 slot (73.1 ms average time to first token, 1,065.0 ms wall) and **528.7 tok/s** at 2 slots (24.0 ms average TTFT, 722.5 ms wall) — a 2-vs-1 degradation ratio of **1.203x**.

The M4 Pro 48 GB over Tailscale (`llama-server` on `:8086`, 65,536 context, Flash Attention on) came back at **40.1 tok/s** at 1 slot (307.5 ms average TTFT, 10,581.7 ms wall) and **64.5 tok/s** at 2 slots (76.1 ms average TTFT, 6,570.3 ms wall) — a degradation ratio of **1.210x**. Zero swap thrash.

| Node | Model | Slots | Pass | Avg TTFT | Decode Speed | Total Wall | 2v1 Ratio |
| --- | --- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Windows RTX 5090** (`local-basalt`) | `Qwen4-35B-A3B` | 1 | 3/3 | 73.1 ms | **358.7 tok/s** | 1,065.0 ms | — |
| **Windows RTX 5090** (`local-basalt`) | `Qwen4-35B-A3B` | 2 | 3/3 | **24.0 ms** | **528.7 tok/s** | 722.5 ms | **1.203x** |
| **Apple M4 Pro 48 GB** (`llama-server` over Tailscale) | `Qwen4-35B-A3B` | 1 | 3/3 | 307.5 ms | **40.1 tok/s** | 10,581.7 ms | — |
| **Apple M4 Pro 48 GB** (`llama-server` over Tailscale) | `Qwen4-35B-A3B` | 2 | 3/3 | **76.1 ms** | **64.5 tok/s** | 6,570.3 ms | **1.210x** |

Read the ratios, not just the speeds. Doubling concurrency cost the laptop's per-request latency nearly the same fraction as the desktop GPU's — 1.210x against 1.203x. On Apple Silicon, unified memory is shared between the OS, the model weights, and the KV cache; the failure mode we were braced for was the machine paging itself to death and collapsing under 5 tok/s. It never came close. A silent 48 GB laptop, reached over an encrypted private tailnet, scaled almost exactly like a 32 GB desktop card.

## Six Free Slots and One Automatic Cascade

That pairing turned a solo studio's capacity from four $0 local slots into six. Dispatch is automatic: the **RTX 5090 [4 slots]** fills first, spills to the **M4 Pro LAN [2 slots]**, then to native **Helium**, then to **OpenRouter** — with rented cloud GPUs strictly spend-locked by default, and P0 and security reviews still routing deliberately to deep reviewers no matter how idle the laptop looks.

![Dark editorial diagram on an espresso-charcoal card: the matched live benchmark receipts for the RTX 5090 and the M4 Pro 48 GB over Tailscale, the shipped 4-to-6 dollar zero-slot spillover cascade, and the future multi-device PackGrid horizon side by side](assets/blog-21-diagram.svg)

*Figure 1. The matched benchmark both machines passed 3/3, the shipped 4-to-6 slot cascade that runs today, and the multi-device horizon we are building toward.*

The safety is built in, not bolted on. A two-second health probe precedes every spillover dispatch; two consecutive failures open a 60-second circuit-breaker so work falls back to $0 Helium instead of stalling. The laptop's concurrency is hard-capped at 2 slots to keep unified memory out of swap. Tokens live only in the OS keychain or environment, are verified by SHA-256 fingerprint, and the node refuses to bind to anything but a private LAN or tailnet address — public IPs fail closed.

## What Shipped, What Is Still a Blueprint

A vision post owes you a clean line between receipts and dreams, so here it is.

**Shipped on main today:** the 2-node private LAN/Tailscale spillover — RTX 5090 primary plus M4 Pro 48 GB secondary; the zero-flag `howl node` CLI (init, token generate/send/import, serve, probe, bench, status); the 60-second circuit-breaker; the hard 2-slot anti-thrash cap; and spend-locked rented cloud GPUs. Every benchmark number above is a live matched receipt, not a projection.

**Still vision:** everything that scales beyond two machines. Treat the next section as a blueprint, not a changelog.

## The Neighborhood Studio

![Bold mid-century constructivist poster illustration: terraced hillside apartments and attic studios at night where silhouetted wolves and foxes work at glowing desktops and laptops, sending luminous golden and teal energy ribbons rising cleanly into a monumental geometric crystal lattice suspended in a crimson-and-gold sky](assets/blog-21-art-2.jpg)

PackGrid — the name for the whole idea — is what happens when you keep pulling that thread. The household mesh comes first: N nodes across desktops, laptops, Mac Studios, and Linux boxes, all joined to the same private tailnet, with capability-aware job routing that sends each task to the machine actually suited for it, not just the first one awake. A job that needs 32 GB of VRAM does not ask a 16 GB laptop; a docs cleanup does not wake the tower.

Then the radius widens. The version of PackGrid we keep sketching is an opt-in compute co-op among trusted friends and neighbors: reciprocal credits (you lend idle hours tonight, you borrow them tomorrow), zero-trust encrypted prompts so no node ever sees more than its job, and automatic standby-degraded grace when a teammate closes their laptop lid — the co-op absorbs the loss instead of stalling anyone's build. Nobody's machine is ever conscripted; every node joins by invitation and leaves by choice.

## Own the Studio

![Bold mid-century constructivist dawn poster illustration: a heroic goggled wolf engineer and a bright-eyed fox architect standing atop a crimson geometric pedestal raising a multifaceted golden-and-teal compute prism together against radiating crimson-and-gold sunbeams and a vast terraced horizon of linked home studios](assets/blog-21-art-3.jpg)

There is a quiet dignity in this. A builder's studio should not need a datacenter to think. The machines in the house — the tower, the laptop, the closet box — were bought, owned, and paid for; pooling them turns a room full of half-sleeping silicon into one local AI studio where the default work is $0 and the data never leaves the building.

We will not pretend the cloud is not useful. It is, and some work belongs there — which is exactly why it should stay a deliberate, spend-locked choice rather than a reflex. Rent when you mean to. Pool what you own first.

The 5090 still hums at night. But now the laptop hums with it — and somewhere out there, a neighbor's Mac Studio is about to join the constellation.

---

[← Previous: The Pack That Optimized Itself: Hybrid Delegation](The-Pack-That-Optimized-Itself-Hybrid-Delegation) · [Engineering Blog Index](Blog) · [Next: The WolfeDen Plugin System (Coming Soon) →](The-WolfeDen-Plugin-System-Coming-Soon)