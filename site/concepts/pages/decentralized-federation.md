## At a Glance

**Decentralized federation** links machines people already own so their **idle compute**—sleeping desktop GPUs, closed laptops, and quiet home workstations—acts as one shared AI studio. Instead of pouring concrete for water-draining hyperscaler mega-datacenters that concentrate control inside a handful of corporate gates, WolfePack builds a populist alternative: private LAN and Tailscale spillover via **PackGrid** ships today, while **PackWire** maps the honest, gated path toward opt-in cooperative federation across friends, guilds, and communities.

## Mental Model & Story

Look around almost any desk or apartment block at midnight. Millions of desktop gaming GPUs, unified-memory laptops, and closet Linux boxes sit completely dark—already mined, already manufactured, already paid for, and often running beneath rooftop solar or residential grids. Meanwhile, frontier AI labs race to build city-scale server farms that gulp freshwater for cooling, strain municipal power grids, and lock serious intelligence behind a few corporate subscriptions that can be repriced or throttled on a whim.

**Idle compute** flips that waste into leverage. Think of a neighborhood tool library or a distributed rooftop-solar microgrid: one house's quiet GPU looks small next to an industrial complex, yet *pooled together*, everyday silicon becomes a resilient, people-owned data center with zero new concrete poured.

WolfePack draws a razor-sharp line between **what ships today** and **our north-star roadmap**:

- **Live today — Private LAN & Tailscale (`PackGrid`):** Pair your own machines (for example, a 32 GB desktop GPU primary plus a 48 GB laptop secondary) over a private encrypted tailnet with zero-flag `howl node` commands, automatic health probes, a 60-second circuit breaker, and strict memory caps so laptops never thrash into swap. Your code, credentials, and repo never leave your private network.
- **In progress — Next-gen fabric (`PackWire`):** A standalone Rust daemon over modern **QUIC** designed to kill stateless HTTP resend bloat, preempt an owner's GPU in milliseconds the moment they launch a game or compile, and unlock cooperative acceleration—like pairing a fast desktop GPU with a high-memory laptop so models too big for one machine run smoothly across two.
- **North star — Opt-in cooperative federation:** Trusted friend and engineering guilds sharing spare night-time capacity under reciprocal credits, followed eventually by strictly sandboxed public open-source co-ops where every node joins by invitation, runs with zero shell or filesystem access, and leaves the instant its owner wants the machine back.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Pool the machines you already own first.** Before renting extra cloud capacity, pair a second laptop, desktop, or closet workstation over your private LAN or Tailscale using `howl node init` and `howl node serve`.
2. **Respect each machine's safe memory ceiling.** Let your fast discrete desktop GPU absorb the primary queue first, and keep unified-memory laptops capped gently (such as 2 concurrent slots) so they stay cool, quiet, and swap-free.
3. **Keep security trust tiers strict.** Today's **PackGrid** binds only to private LAN or tailnet addresses with OS keychain tokens and fails closed on public IPs. Under the **PackWire** roadmap, multi-node tensor or KV sharing stays strictly inside owner-owned devices unless explicitly opted in under strict trust boundaries.
4. **Stay honest about energy and roadmaps.** Local silicon avoids per-token cloud API fees, not physics—you still pay household electricity (or draw from home solar). Label live LAN pooling separately from upcoming cooperative federation features.

## Rules of Thumb

- **Use already-manufactured silicon before demanding more concrete.** Every idle GPU hour reclaimed from a desk or closet saves both cloud cash and unnecessary mega-datacenter buildout.
- **Private LAN first, opt-in co-op second.** Never expose raw inference ports to the public internet; build trust rings outward from your own devices (`T0`) to invited guilds (`T1`) and sandboxed public co-ops (`T3`).
- **Owner preemption is sacred.** A contributor's laptop or gaming rig must yield within moments when the human sits down to work or play—no node is ever conscripted.
- **No silent swap leaks.** Sensitive prompts and caches must stay pinned in real RAM or be rejected before paging to disk; confidential work never rides on an untrusted donor node.

## Related Concepts

See what runs inside each node in [Local Silicon & Open-Weight Models](/docs/concepts/local-silicon-open-weight), compare pooled hardware economics against metered providers in [Frontier Cloud & Token Economics](/docs/concepts/frontier-cloud-tokens), explore multi-project boundaries in [Project Packs & Bridge](/docs/concepts/project-packs-bridge), and tune safe per-device concurrency in [Performance](/docs/concepts/performance).
