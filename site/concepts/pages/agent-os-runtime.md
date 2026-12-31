## At a Glance

A cloud chat box traps your intelligence, memory, and workflow inside somebody else's tab. An **Agent OS** flips that relationship: you own the **runtime** and deterministic **harness** living on your machine—task graphs, permissions, memory, verification loops, and plugins—while every AI model (local or frontier cloud) plugs in as an interchangeable engine. That is **sovereignty**: models improve, vendors reprice, and providers swap out in minutes, yet your studio keeps compounding.

## Mental Model & Story

Most people confuse the **model** with the **product**. They think a subscription chat window *is* the workspace—so their project rules, chat history, safety boundaries, and habits all accumulate inside one vendor's walled garden. The morning that vendor changes pricing, tightens rate limits, deprecates a favorite model, or locks down third-party integrations, everything you built feels rented.

Think of the difference between **renting a furnished hotel room** and **owning your own house with swappable appliances**:

- **The model is just an appliance.** Brilliantly engineered, getting better every quarter, and easy to upgrade. You should never bolt your floorplan permanently to one brand of refrigerator.
- **The harness is your wiring, plumbing, and circuit breakers.** It is the deterministic code around the probabilistic model: git-native task queues, write-fenced project folders, Gate 0 permission checkpoints, automated test gates, structured handoffs, and crash-safe recovery. When a model tries to guess its way around a safety rule or lose track of a task across a restart, the harness—not polite prompting—holds the line.
- **The runtime is the living Agent OS.** It keeps threads warm, coordinates parallel workers across local silicon and cloud providers, schedules zero-token background checks, and runs **self-improvement loops**: every retrospective (`/retro`) audits real failures, hardens a harness rule or playbook, and syncs it mechanically across every connected provider so the whole studio gets sharper over time.

And because customization should never fight software updates, WolfeDen separates extensions into a **4-zone Plugin System** (landing in `v1.4.0`):

1. **Zone A — Core Repo:** Tracked platform code and versioned contract registries. Plugins never edit core files.
2. **Zone B — Portable Plugin Package:** Manifest, sandboxed UI slots, isolated subprocess workers, skills, and fixtures—cleanly shareable without touching core.
3. **Zone C — Host-Local State:** Your personal configs, logs, and snapshots—never accidentally exported.
4. **Zone D — OS Secret Vault:** Real keys stay inside your operating system vault, referenced only symbolically and injected once at worker start—never leaked into env vars, args, or logs.

Core updates swap cleanly with A/B rollback and a boot watchdog, while your plugins, rules, and memory stay completely untouched.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Store durable knowledge in files you own, not vendor chat tabs.** Keep rules in `RULES.md`, playbooks in versioned `SKILL.md` files, and tasks in git-native Beads right beside your code.
2. **Enforce safety in the harness, never by hope.** Rely on mechanical fences (Gate 0 checks, isolated git worktrees, and read-only Reviewer runs) rather than begging an LLM in a prompt to *"please be careful."*
3. **Close every sprint with a self-improvement loop.** Run `/retro` after a cohort of tasks to turn recurring friction into concrete harness guardrails, helper scripts, or updated skills.
4. **Extend through isolated plugin zones.** Build custom themes, status pills, inbox cards, or hardware bridges outside core files so upstream upgrades never overwrite your craft.

## Rules of Thumb

- **Own the runtime, rent the models.** Keep your memory, permissions, task graph, and workflow local so any cloud vendor remains an easily replaceable specialist.
- **Deterministic rails beat longer prompts.** If a mistake must never happen twice, enforce it in code or tests—not in a paragraph of instructions a model might forget.
- **Separate core from craft.** Never weld personal customizations into tracked core files when a plugin zone, CSS variable, or standalone skill keeps upgrades effortless.
- **Every failure should harden the harness.** Treat slips as product data for the next retrospective so your Agent OS genuinely improves with every release.

## Related Concepts

Inspect how the deterministic safety fence enforces trust in [Permissions & Guardrails](/docs/concepts/permissions-guardrails), see how playbooks and rules compound across every provider in [Skills & Standing Rules](/docs/concepts/skills-standing-rules), balance local and rented engines in [Frontier Cloud & Token Economics](/docs/concepts/frontier-cloud-tokens), and explore how sovereign nodes link together in [Decentralized Federation & Idle Compute](/docs/concepts/decentralized-federation).
