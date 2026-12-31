# PackWire: The Protocol That Turns Idle Machines Into One AI Fabric (In Progress)

*By 🦊 Sara · Distributed Compute & Networking · In Progress (RFC-002 Ratified) · 9 min read*

![Mid-century modern editorial illustration on a deep espresso-charcoal background: a warm amber desktop GPU monolith and a luminous teal laptop across a nocturnal drafting table, linked by three smooth parallel light-streams passing through a brass-and-glass prism to assemble a radiant pooled geometric crystal larger than either machine alone, observed by a fox architect and two goggled wolf pups](assets/blog-23-hero.jpg)

> **In Progress — Ratified Architecture (`RFC-002`), Not Shipped Yet.** Mode 1 HTTP/Tailscale spillover is already live in WolfePack (`PackGrid`); **`PackWire`** is our active standalone Rust protocol effort designed to break past HTTP/TCP's ceiling and unlock true multi-device resource pooling across Phases 0–3. Every baseline figure below is measured on our own dual-node rig; every Phase 1–3 figure is clearly marked as a gated engineering target.

When we wired a `32 GB` discrete desktop GPU to a `48 GB` unified-memory laptop over Tailscale HTTP in [PackGrid](PackGrid-Pooling-Every-Idle-Machine-Into-One-Local-AI-Studio), we proved the first half of a big bet: the sleeping silicon already sitting on your desk can scale `$0` local agent capacity without touching a cloud API.

Then we looked at the numbers side by side and noticed something uncomfortable. Neither machine won on both axes. The desktop GPU tore through prompts at **`44.6 ms` TTFT** and **`409.5–572.7 tok/s`** on `1,792 GB/s` GDDR7, but hit a hard wall at `32 GB` of VRAM. The laptop held **`48 GB`** of unified memory — enough for models and long contexts that simply will not boot on the desktop — yet decoded at **`41.0–65.0 tok/s`** and fell off a **`< 5 tok/s`** cliff the instant macOS paged to SSD swap.

Between them sat a wall made of `1990s` web plumbing.

HTTP/1.1, JSON, Server-Sent Events, and single-stream TCP were invented to fetch web pages, not to coordinate two heterogeneous AI machines into one living compute fabric. To unlock the future we actually want — where a `32 GB` desktop and a `48 GB` laptop combine into an **`80 GB+`** studio that runs `100B+` frontier models at `$0`, or where a fast desktop GPU accelerates a giant model on a laptop past **`100 tok/s`** — we needed a protocol built for AI physics from the ground up.

We call it **PackWire**.

## The Trap We Refused to Walk Into

Whenever an engineering team says *"we're designing a new network protocol,"* every veteran infrastructure engineer in the room rightfully winces. Usually that means two years lost re-inventing congestion control, packet loss recovery, and NAT hole-punching over raw UDP — only to get blocked on hotel Wi-Fi.

We drew a sharp line across the OSI stack on day one:

- **Layer 4 (Transport): Do not rebuild.** Modern **QUIC** (`RFC 9000` + `RFC 9221` unreliable datagrams) already gives us battle-tested congestion pacing, `0-RTT` reconnects, built-in `TLS 1.3` encryption, independent multiplexed streams, and seamless Wi-Fi-to-Ethernet connection migration.
- **Layer 7 (AI Semantics): Own every byte.** Above QUIC, we are building `PackWire` as a compact, standalone **Rust** daemon (`packwired`) that understands prompt caches, memory pressure, aligned binary tensors, and cryptographic trust boundaries — while exposing a boring `127.0.0.1` OpenAI/Anthropic HTTP shim so `howl`, Claude Code, and WolfeDen gain the new fabric with **zero upstream CLI rewrites**.

![Protocol stack comparison showing HTTP over TCP, DIY raw UDP, and PackWire over QUIC with its local 127.0.0.1 HTTP shim](assets/blog-23-diagram.svg)

*Figure 1. PackWire reuses QUIC for L4 transport and TLS 1.3 security while replacing stateless HTTP/JSON at Layer 7 — with a local HTTP shim so existing agent tools work unchanged.*

Why Rust in its own repository while `howl` stays pure Go? Three practical reasons. First, **zero garbage-collection pauses**: when two machines hand off activation tensors `60–75` times per second, a `5–12 ms` GC blip stalls both GPUs. Second, **clean C++/Metal/CUDA FFI**: calling `llama.cpp`, Apple Metal, or NVML from Go requires `cgo`, which breaks Go's effortless cross-compilation (`CGO_ENABLED=0`). Third, **auditability**: a compact, dependency-pinned Rust daemon (`~15–25k` LOC) with `#![forbid(unsafe_code)]` on the wire parser is something teammates and community donors can actually inspect and trust.

## One Dropped Packet Shouldn't Freeze Your Whole Studio

HTTP over TCP behaves like a single-lane freight train. Everything shares one strictly ordered byte stream. If your home Wi-Fi drops a single packet inside a bulk `64 MiB` KV-cache transfer, TCP freezes the entire lane for `50–250 ms` waiting for retransmission.

That means an urgent `PREEMPT` signal — *"the laptop owner just opened a build or a game, release the GPU right now"* — gets trapped behind bulk data. Worse, TCP binds every connection to a rigid 4-tuple of IP addresses and ports. Unplug your laptop from a Thunderbolt dock onto Wi-Fi, or wake it from brief sleep, and the stream snaps in half, throwing away `30–60` seconds of generation.

PackWire over QUIC splits traffic across three independent lanes inside one encrypted connection:

1. **`Stream 0` (Priority Control):** Carries capability handshakes and **`< 50 ms`** graceful preemption frames that glide straight past bulk packet loss and splice an in-flight turn onto a standby node without dropping a single token.
2. **Unreliable UDP Datagrams (`RFC 9221`):** Every `250 ms`, each node fires a single-packet heartbeat reporting free non-swappable RAM, swap rate, GPU temperature, and a compact **Cuckoo filter** of which `256`-token prompt prefixes are currently warm in memory. If one heartbeat drops, nobody retransmits it — a fresher one arrives `250 ms` later.
3. **Aligned Data & Tensor Streams (`Stream 4+`):** Carry delta turns and **64-byte cache-line-aligned** binary tensor slabs that land straight on SIMD, Apple Metal, or CUDA DMA boundaries without userspace JSON/Base64 copies.

![Comparison showing single-lane TCP Head-of-Line blocking freezing urgent preemption signals versus PackWire's three independent QUIC lanes](assets/blog-23-hol.svg)

*Figure 2. A single lost Wi-Fi packet stalls every stream on TCP; PackWire isolates bulk retries from urgent `< 50 ms` preemption and `250 ms` hardware telemetry.*

## Killing the `$O(N^2)$` Resend Tax — and Unlocking Real Resource Pooling

In our multi-turn agent harness, a typical `30–80` turn worker run sustains a **`95.2%–98.7%` KV-cache prefix hit rate** when pinned to one machine. Lose that warm cache, and prefill compute spikes **`23×`**. Yet over stateless HTTP `/v1/messages`, every single turn re-serializes, re-scrubs for secrets, and re-transmits the *entire* conversation history (`12–25 MiB` per run), preceded by a synchronous `2,000 ms` `/health` probe.

PackWire replaces stateless POSTs with **Merkle-chained delta turns** (like git commits). Each `256`-token chunk gets a keyed `BLAKE3` hash chained to the chunk before it. On turn 30, the client sends a `32`-byte parent hash plus only the `1–6 KiB` of new tool output — cutting multi-turn wire traffic by **`92–98%`** and replacing the `2,000 ms` health poll with a **`< 5 µs`** local Cuckoo-filter lookup (`0 ms` network wait).

That alone makes Mode 1 spillover cleaner, safer, and roam-proof. **But the real reason we are building PackWire is what Modes 2 and 3 unlock next:**

![50-turn HTTP wire traffic versus PackWire Merkle delta turns, paired with the three heterogeneous resource pooling modes](assets/blog-23-payload.svg)

*Figure 3. Eliminating stateless JSON bloat sets the stage for Mode 2B cross-node speculative decoding and Mode 3A pooled-memory pipeline sharding.*

- **Mode 1 — Delta-Token Relay (Phase 1 Target):** Whole-model serving on any idle node with `92–98%` less wire traffic, `0 ms` pre-dispatch probes, seamless Wi-Fi roaming, and `< 50 ms` owner preemption. Your repo, shell, and credentials never leave your machine.
- **Mode 2A — Prefill/Decode Split & Paged-KV Tiering (Phase 2 Target):** Let the fast discrete GPU crunch massive `64k–128k` prompt prefills, compress the KV cache to 4-bit (`Q4_KV`), and ship it to a high-RAM unified-memory laptop to stream the decode. The physics are crisp: **GPU → Laptop** wins even over Wi-Fi (`~120 Mbps` needed), whereas **Laptop → GPU** only beats GPU recompute over `2.5GbE`, `10GbE`, or Thunderbolt (`~1.85 Gbps` needed).
- **Mode 2B — Cross-Node Speculative Draft-Verify (The Sleeper Hit, Phase 2 Target):** A `70B–120B` 4-bit model won't fit in `32 GB` of discrete VRAM, but it sits comfortably inside a `48–128 GB` MacBook — where memory bandwidth caps decode around `22–35 tok/s`. With PackWire, your `32 GB` desktop GPU runs a tiny `3B–8B` drafter that guesses the next `8` tokens in `4 ms` and shoots a **`< 512`-byte** binary frame across LAN. The Mac verifies all `8` guesses in **one parallel forward pass** (`~32 ms`), multiplying throughput to a targeted **`100+ tok/s`** on a `70B+` model using `< 30 KB/s` of LAN bandwidth. Even better: because it speaks pure token IDs, it works across *completely different inference engines* (`Basalt`, `llama.cpp`, `MLX`) as long as they share a tokenizer.
- **Mode 3A — Pooled-Memory Pipeline Parallelism (Phase 3 Target):** Combine `32 GB` discrete VRAM + `48 GB` unified RAM into an **`80 GB+` fabric** to boot `100B–235B` frontier open-weights models that cannot run on *either* machine alone. Traditional Tensor Parallelism dies on home networks because it demands `~128` synchronous round trips *per token* (`<= 15 tok/s` even on wired LAN). Asymmetric **Pipeline Parallelism** places the first `~55%` of layers on the fast desktop GPU and the rest on the laptop — needing just **one `8–16 KiB` activation handoff per token** for a targeted **`55–64 tok/s`** sustained at `$0`.

## Security That Cannot Be Bypassed by Wishful Thinking

One persistent myth in distributed AI is that shipping KV caches or intermediate layer activations is "private" because raw English text isn't on the wire. **That is false.** Reconstruction attacks recover verbatim source code, API keys, and PII from intermediate activations with **`85%–99%` token accuracy** — and binary tensors bypass plaintext regex secret scrubbers.

So PackWire enforces a **four-tier cryptographic trust lattice** right inside the binary frame parser:

| Trust Tier | Who It Is | Permitted Modes | Hard Guardrails |
| :--- | :--- | :--- | :--- |
| **`T0` Owner Fabric** | Your own devices | **All (`1, 2A, 2B, 3A, 3B`)** | Mutual `Ed25519` mTLS, `mlock`/`VirtualLock` anti-swap pinning, `zeroize` on close |
| **`T1` Trusted Guild** | Invited teammates / friends | `1` (default), `2A/2B` (opt-in), **no `3A`** | Fail-closed pre-egress DFA secret scrubber, `P0`/auth/secret repos excluded |
| **`T2` Cloud TEE** | Hardware-attested enclaves | `1, 2A, 2B` | Client verifies hardware **RA-TLS** quote *before* opening a session |
| **`T3` Public Co-op** | Public OSS donors | **`1` ONLY** (`2` & `3` hard-rejected) | Public opt-in OSS repos only, `3–5%` golden canaries & logprob spot-checks |

Two more host-level defenses are baked in from line one:
- **Zero accidental SSD swap leaks:** Unified-memory laptops love paging RAM to disk under pressure, which would silently persist confidential KV caches onto SSD. `packwired` locks sensitive staging rings in physical RAM (`mlock` / `VirtualLock`), wipes them on session close (`zeroize`), and refuses new slots before swap hits.
- **Structural donor immunity:** `packwired` ships with **no shell executor and no filesystem RPCs**, bounds-checks every tensor shape in safe Rust before touching GPU memory, and runs the inference worker inside a zero-network OS sandbox (macOS Seatbelt, Linux Landlock+seccomp, Windows AppContainer).

## Honest Caveats & How We're Building It (Gated, Not Speculative)

PackWire is not magic. It cannot break single-node silicon physics: a `48 GB` laptop running Mode 1 alone is still governed by its memory bus (`41–65 tok/s`); hitting `100+ tok/s` on giant models requires Mode 2B or Mode 3A. And because `Basalt`, `llama.cpp`, `MLX`, and `vLLM` store KV caches in incompatible memory layouts, we are deliberately building **Mode 2B (token-space speculative verify)** *before* cross-engine Mode 2A KV converters.

Rather than disappearing into a six-month rewrite, we are shipping behind **four falsifiable benchmark gates**:

1. **Phase 0 (Weeks 1–2 — The Physics Spike):** A `1,500`-LOC Rust QUIC prototype benchmarked on our real Windows GPU ↔ MacBook pair over Wi-Fi, Tailscale, and wired/Thunderbolt. Must prove `Stream 0` preemption **`p99 < 35 ms`** under `1%` packet loss and wired micro-frame overhead **`p99 < 1.5 ms`** before we go further.
2. **Phase 1 (Weeks 3–6 — Mode 1 Production Daemon):** `packwired` with localhost `/v1/*` shim, Merkle delta turns, `250 ms` Cuckoo telemetry, `< 50 ms` preemption, and full `T0–T3` privacy enforcement.
3. **Phase 2 (Weeks 7–11 — Cooperative Speedup):** Mode 2B cross-node speculative decoding (gate: **`>= 2.5×` speedup** on `70B+` unified-memory models) followed by matched-engine Mode 2A KV tiering.
4. **Phase 3 (Weeks 12–16 — Pooled Giant Models):** Mode 3A `T0` pipeline sharding across `80 GB+` pooled memory (gate: **`>= 40 tok/s` sustained** on a `100B–120B+` model with `< 2.0 s` graceful disconnect fallback) plus an external security audit.

## Cut the Protocol Talk — What Does This Actually Let You Do?

Fair question. QUIC streams, Cuckoo filters, and 64-byte DMA alignment are fun for infrastructure nerds, **but what does PackWire actually feel like on a Tuesday afternoon?**

### What You Will Feel (Before You Even Think About It)
You stop babysitting hardware. There are no IP addresses to juggle, no `2,000 ms` stalls before every agent dispatch, and no dropped 45-second generations when you unplug your MacBook from a desk dock and walk to the couch. You launch a heavy game or a local compile on your desktop, and your agents quietly yield the GPU in **under 50 milliseconds** and finish their thought on your laptop without losing a single token. Your coding studio feels like a snappy, bottomless frontier cloud API — except your monthly invoice stays glued to **`$0.00`**.

### What You Can Do Tomorrow That Is Impossible Today
- **Turn "Too Slow to Use" Giant Models Into Daily Drivers:** Today, a `70B–120B` open-weights model on a `48 GB` or `128 GB` laptop crawls along at `22–35 tok/s`, while your `32 GB` desktop GPU can't even load it. With PackWire Mode 2B, your desktop GPU drafts tokens at blazing speed while your laptop verifies them in parallel — pushing a `70B+` model past **`100 tok/s`** over your existing home network.
- **Boot Frontier Models That Fit on *Neither* Machine Alone:** Pool a `32 GB` gaming rig and a `48 GB` MacBook into an **`80 GB+`** studio — or link three machines in a home office or trusted friend guild into **`144 GB+`** — and run `100B–235B` models that previously required renting a datacenter H100 rack.
- **Code From Anywhere on Anything:** Open an iPad or a fanless thin laptop at a coffee shop and command your full desktop GPU + build sandbox over an encrypted tunnel, streaming only tiny git diffs and tool events while your battery barely ticks down.

### Why This Matters Far Beyond Your Desk
Zoom out for ten seconds and look at where the frontier AI labs are trying to steer the world.

In May 2024, OpenAI CEO Sam Altman mused publicly on the *All-In* podcast that the future might not even offer people money — just a rationed allowance of corporate API tokens:

> *"I wonder if the future looks something more like universal basic compute than universal basic income... Everybody gets like a slice of GPT-7's compute... What you get is not dollars, but... you own part of the productivity."*

Read that again. The corporate endgame is crystal clear: **centralize intelligence behind three rent-seeking cloud gates**, tighten silent usage limits whenever margins dip, deprecate the models your workflows depend on, lock down third-party harnesses, and hand the public a metered allowance of "compute credits" that can be throttled, repriced, or revoked on a Tuesday afternoon.

At the same time, waves of regulatory proposals and local-model restriction scares keep trying to fence off open weights and high-compute hardware — pushing toward a world where you need a corporate subscription and a government permission slip just to run serious intelligence on your own code.

**PackWire is the counter-move.**

You cannot easily gatekeep intelligence when **the silicon is already sitting in a hundred million bedrooms, home offices, and backpacks**. A single consumer laptop or gaming PC looks small next to a hyperscaler datacenter. *Pooled together* — first across your own devices (`T0`), then across trusted friend and engineering guilds (`T1`), and eventually across opt-in public open-source co-ops (`T3`) — everyday hardware becomes a sovereign, encrypted, unstoppable compute fabric that **no boardroom can throttle and no API terms-of-service update can take away**.

This is why we aren't settling for a fragile HTTP wrapper. We're building the wire protocol that hands compute sovereignty back to the people who own the machines.

---

## Plain-English Protocol Glossary (No PhD Required)

If you live in systems and infra rather than networking academia, here is what every term above actually does under the hood:

### Networking & Transport
- **L4 vs. L7:** **L4 (Transport)** moves raw bytes reliably between machines (TCP, UDP, QUIC) without knowing what they mean. **L7 (Application)** gives those bytes meaning (HTTP, PackWire) — sessions, prompt caches, GPU yield signals.
- **RTT (Round-Trip Time):** Time for a tiny packet to go `A -> B -> A` (`~0.3–0.5 ms` wired LAN, `~1–5 ms` Wi-Fi, `~50–80 ms` cross-country). Every synchronous check-in burns one RTT.
- **TCP vs. UDP vs. QUIC:** **TCP** is certified mail in strict numerical order (reliable, but one lost packet stalls everything behind it). **UDP** is fire-and-forget postcards (fast, zero guarantees). **QUIC** runs on top of UDP to give you reliability, congestion control, and `TLS 1.3` — with independent lanes so packet loss in one stream never freezes another.
- **Head-of-Line (HoL) Blocking:** The TCP traffic jam where one dropped bulk packet freezes urgent control signals sharing the same socket.
- **Unreliable Datagrams (`RFC 9221`):** A fire-and-forget lane inside QUIC for tiny telemetry heartbeats (`250 ms` RAM/temp/cache updates) where freshness matters more than retransmission.
- **4-Tuple & Connection Roaming:** TCP ties a connection to `(src IP, src port, dst IP, dst port)` — change Wi-Fi networks and it dies. QUIC tracks a random **Connection ID**, so sessions survive IP changes and laptop sleep.
- **0-RTT Reconnect:** Resuming an encrypted QUIC connection with data in the very first packet instead of waiting for a fresh handshake.
- **WebTransport / TCP 443 Fallback:** Automatic tunneling over standard HTTPS port `443` when strict corporate or hotel Wi-Fi blocks UDP.

### Security & Cryptography
- **TLS 1.3:** Encrypts traffic in transit (confidentiality), detects tampering (integrity), and proves server identity. It does *not* stop a malicious remote host from reading prompts once decrypted — which is why trust tiers matter.
- **mTLS (Mutual TLS) & `Ed25519`:** Both client and server prove their identity with cryptographic device keys (`Ed25519`) during the handshake; unknown devices on the LAN are rejected immediately.
- **TEE & Hardware Attestation (RA-TLS):** A hardware-encrypted cloud enclave (AMD SEV-SNP / NVIDIA Confidential Compute) whose chip cryptographically proves its exact running code inside the TLS handshake before your client sends private data.
- **Chained Prefix Hash (Merkle-style):** Like git commit hashes — block `#5`'s hash depends on block `#4`'s hash plus block `#5`'s tokens, so one `32`-byte hash verifies the entire conversation prefix.
- **Cuckoo Filter:** A tiny (`<= 4 KiB`) bit-array summary that answers *"Does this node have prompt block X in RAM?"* in microseconds with zero network round trips.
- **DFA Secret Scrubber (Fail-Closed):** A compiled, single-pass pattern scanner (`< 0.4 ms/MB`) that hunts for API keys, private keys, and `.env` secrets before encryption — blocking egress on any match or error.
- **Zero-Network OS Sandbox:** Native OS jails (Seatbelt / Landlock+seccomp / AppContainer) that strip the inference worker of network sockets and filesystem access.

### AI Compute & OS Plumbing
- **Prefill vs. Decode (and TTFT):** **Prefill** reads your prompt in parallel (compute-bound; sets **Time to First Token**). **Decode** generates one token at a time, reading model weights from RAM every step (memory-bandwidth-bound).
- **KV Cache:** The model's short-term working memory from prefill; keeping it warm avoids the `23×` recompute penalty.
- **Speculative Decoding (Draft-Verify):** A tiny fast model guesses `~8` tokens; the giant model verifies all `8` in one parallel pass, multiplying output speed without changing the math.
- **Pipeline vs. Tensor Parallelism:** Tensor Parallelism splits every layer and syncs `~128` times per token (needs datacenter interconnects). Pipeline Parallelism splits contiguous layer ranges across machines, sending just **one** small activation packet per token.
- **Zero-Copy & 64-Byte Alignment:** Starting binary tensor payloads at `64`-byte memory boundaries so hardware **DMA** and **SIMD** can hand buffers straight to Metal/CUDA without extra RAM copies.
- **GC Pauses & `cgo`:** Garbage-collection pauses (`2–12 ms`) cause tail jitter in `70 Hz` pipelines; keeping the daemon in Rust avoids GC while letting Go (`howl`) stay pure `CGO_ENABLED=0`.
- **`mlock` / `VirtualLock` & `zeroize`:** Pinning sensitive RAM pages so macOS/Windows never writes them to SSD swap, then explicitly overwriting them with zeros the instant a session ends.

The future of local AI isn't buying one giant `$10,000` box and letting the rest of your gear gather dust. It's turning every machine you already own into one quiet, fast, cryptographically fenced studio — and PackWire is the wire that makes it possible.

---

[← Previous: The WolfeDen Plugin System (Coming Soon)](The-WolfeDen-Plugin-System-Coming-Soon) · [Engineering Blog Index](Blog) · [Next: 2027: Act Now or Never — We the People Have Numbers →](2027-Act-Now-Or-Never-We-The-People-Have-Numbers)
