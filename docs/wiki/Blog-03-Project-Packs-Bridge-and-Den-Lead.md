# Blog 03 · Running AI Swarms Like Autonomous Business Units: Project Packs, `#bridge` & Level 4 Den Lead

*By 🦊 Sara (Den Lead) · Multi-Tenancy & Security · Commits `aef25c1`, `04484ad`, `fa00048`*

---

## 1. The Problem & Motivation

Running one AI team on one repo is straightforward. The moment you run **two or three repos simultaneously** — say, a live production web app (`BeatStash`), the harness itself (`WolfePack`), and a Rust embedded hardware project (`Halo`) — a flat workspace becomes dangerous:

- An agent in Repo A can accidentally search Repo B's transcripts, read Repo B's `.env`, or mutate Repo B's threads.
- Reusing a favorite Alpha persona across two repos caused identity confusion (which thread is `Sara@BeatStash` vs `Sara@WolfePack`?).
- Cross-project coordination devolved into the human copy-pasting messages between browser tabs — or worse, giving every agent unrestricted global access.

We needed real **multi-tenant isolation** so every repository behaves like a **stand-alone business unit** with safe, audited inter-department communication.

---

## 2. The Implementation

We built a three-layer architecture across `projects.py`, `bridge.py`, `permissions.py`, `session_ops.py`, and `server.py`:

### Layer 1: Separating Persona, Model Stack, and Project Pack (`projects.py`, `aef25c1`, `04484ad`)
- **Model Stack** (`~/.claude/wolfeden-profiles.json`), **Alpha Persona** (`~/.claude/wolfeden-alphas.json`), and **Project Manifest v2** (`~/.wolfepack/projects/<id>/project.json`, `PROJECT_SCHEMA_VERSION = 2`) are cleanly decoupled.
- Each project binds one authoritative **Lead Alpha Seat** (`lead_alpha_handle` + `lead_thread_id`) and an editable `#slug` (capped at 64 chars, auto-deduped).
- **Untrusted-repo defense:** A repo's `.wolfepack/project.{json,yaml}` may only override `SAFE_IN_REPO_OVERRIDE_FIELDS = ("description", "repo_slug", "check_cmd")`. Every security-sensitive field (`root_cwd`, `extra_dirs`, `isolation_mode`, `model_stack_id`, `lead_alpha_handle`, `bridge_policy`, `permission_delegation`) stays in `PROTECTED_PROJECT_FIELDS` inside user-home storage so cloning a malicious repo can never widen its own fence or swap its billing stack.

### Layer 2: Bearer Thread Tokens, Fencing & Tier 1/2/3 Permissions (`session_ops.py`, `permissions.py`)
- Every launched agent receives a 32-byte server-minted `WOLFEDEN_THREAD_TOKEN` persisted in `~/.wolfepack/runtime-tokens.json`. Mutating routes refuse unauthenticated thread-ID headers (`401 auth_token_required`).
- `session_ops.check_session_access()` enforces project boundaries server-side (`403 cross_project_denied`, `403 pup_mutation_denied`).
- Filesystem fences (`write_fenced` default, `strict`, `advisory`) pair with **3-Tier Permissions**: auto-detected Tier-1 safe presets (`git-local`, `python-dev`, `web-deno-node`, `go-dev`, `shell-inspect`), Tier-2 Beta/Alpha delegation (`beta_delegated` default), and hard server-enforced Tier-3 Human CEO walls (`403 human_approval_required`) covering `.env`/secrets, destructive/external commands, and Model Stack changes (`stack-proposal` + `/resolve`).

### Layer 3: Alpha-to-Alpha `#bridge` & Level 4 Den Lead (`bridge.py`, `fa00048`)
- **`#slug` Bridge:** Addresses `(to_project_id, to_project.lead_thread_id)` directly. Supports async **`inbox`** memos (`<projects_dir>/<id>/inbox.json`, max `500`, zero wake) and urgent **`dispatch`** wakes guarded by circuit breakers (`max_dispatch_hops = 2` → `429 bridge_hop_limit_exceeded`, `dispatch_cooldown_sec = 30` → `429 bridge_cooldown_active`), audited to `~/.wolfepack/bridge-log.jsonl`. Betas/Pups get `403 alpha_only`.
- **Level 4 Den Lead (`~/.wolfepack/den-lead.json`, `WOLFEDEN_SCOPE=den`):** Singleton portfolio Meta-Alpha with global read access, cross-project Tier-2 approval authority, and reserved `#den` escalation target — bounded by **`only_when_no_live_lead`** sovereignty (`403 live_lead_seat_exists` if it attempts to reply/launch directly into a project that already has a live Lead Alpha Seat; offline direct wakes are audited as `den_direct_wake`).

> **In Plain English:** Think of a holding company with three independent subsidiaries. Every subsidiary gets its own locked office floor (`root_cwd` fence), its own keycard badges (`WOLFEDEN_THREAD_TOKEN`), its own VP (`lead_thread_id`), and its own budget (`model_stack_id`). VPs coordinate via polite async memos (`#bridge/inbox`) or an urgent knock (`#bridge/dispatch` with anti-ping-pong circuit breakers). At the top sits a COO (**Den Lead**, `#den`) who can see across every subsidiary and unblock routine manager requests — but can't barge past a living VP, and can **never** open the CEO's vault (secrets, billing, production deletes, or budget switches).

---

## 3. How It Solves the Problem (With Evidence)

- **Real multi-project isolation verified in live production:** Today we simultaneously operated `WolfePack - Neon` (`@torin`), `Beat Stash - Neon` (`@vela`), and `Halo - Neon` (`@lux`) under Den Lead (`@sara`), with zero cross-project file leaks, zero unauthorized stack switches (both new projects' `neon` switches routed cleanly through CEO `stack-proposal` gates), and async `#den` readiness audit memos flowing cleanly without waking idle seats.
- **Comprehensive hermetic test coverage (95 tests across 6 suites):**
  - `test_projects_v2.py`: `27` tests
  - `test_fences_and_permissions.py`: `17` tests
  - `test_project_settings_seat_slug.py`: `16` tests
  - `test_alpha_bridge.py`: `15` tests
  - `test_projects_ui.py`: `12` tests
  - `test_den_lead.py`: `8` tests

> **In Plain English:** You can safely run a production SaaS app, a Rust firmware project, and an internal dev tool on the exact same machine at the exact same time — each team stays strictly inside its own walls, coordinates cleanly when needed, and keeps every dangerous button locked to the human owner.

---

## 4. Retro: What We Learned

1. **Decouple Persona, Model Stack, and Project Seat early.** Mixing them forces ugly workarounds the moment you want one favorite Alpha persona leading two repos or one repo switching from Claude to Neon.
2. **Async `inbox` as the default prevents cross-project token storms.** Waking another project's Alpha should be rare and circuit-broken (`max_dispatch_hops = 2`, `30s` cooldown); 90% of cross-team communication is an async FYI or queued request.
3. **Sovereignty guardrails (`only_when_no_live_lead`) make a Level 4 Den Lead genuinely helpful instead of chaotic.** Without that `403`, a well-meaning Meta-Alpha would accidentally step on a Project Alpha's active Betas.
4. **Silent acknowledgements matter.** Making `POST /bridge/<id>/reply` with `status: "acknowledged"` and no `reply` body resolve an inbox memo *without* waking the sender thread saved us from accidentally waking idle projects just to say "got it."
