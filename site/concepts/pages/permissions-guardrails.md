## At a Glance

**Permissions & Guardrails** is WolfeDen's mechanical **Gate 0 Trust Fence**—built so your Packs can run fast and unattended inside their workspace without ever crossing the lines that actually matter. Every tool call passes through a fail-closed, three-step checkpoint: **hard Tier-3 red-lines** are evaluated first and locked strictly to the **Human CEO** (`403 human_approval_required`); the **project & git worktree path fence** is enforced second; and under **Autonomous In-Fence** (the default for configured Packs), all remaining in-fence development work runs smoothly with a full, secret-redacted audit trail.

## Why the Permission System Is Built This Way

Most AI coding harnesses trap you in a false binary:
- **Babysitting Mode (Strict Allow-List):** Approve every unrecognized shell command, test chain, or helper script by hand until click fatigue sets in and you start hitting *"Approve All"* without reading.
- **YOLO Mode (`--dangerously-skip-permissions`):** Turn off every safety check for speed—and hope an agent never greps `.env`, writes into the wrong repository, force-pushes `main`, or runs a cloud deploy CLI.

Both extremes break trust. Click fatigue destroys real review attention; YOLO mode destroys safety boundaries.

WolfeDen solves this by separating **what must never happen autonomously** from **normal engineering inside an isolated sandbox**:
1. **Work flows *down* the hierarchy:** Strategy and scope flow from the **Human CEO → Den Lead → Project Alpha → Beta → Pup**, narrowing the blast radius at every step until a Pup is working on one bounded brief inside one isolated git worktree.
2. **Gate 0 stands at the tool boundary (fail-closed):** Every file read, file write, and shell command—including every parsed segment of a chained command—passes through a mechanical PreToolUse hook. If the hook crashes, times out, or sees an unparseable/obfuscated shell payload, it **fails closed (denies)**.
3. **Only genuine boundary crossings flow *up*:** Routine in-fence work executes cleanly without clogging the ladder. Real red-lines go straight to the **Human CEO**.

## Interactive Visual

[[CONCEPT_VISUAL]]

## The Three-Step Gate 0 Pipeline (Autonomous In-Fence)

In real-world local audits, **78% of denials under an allow-list-first Gate 0 were harmless in-fence dev commands**—things like `python --version`, repo verification scripts (`python scripts/check.py`), subfolder test runners, and safe shell chains (`cd <worktree> && pytest`). **Autonomous In-Fence** flips only that middle layer from *allow-list-first* to *red-line + fence-first*:

1. **Step 1 — Hard Tier-3 Red-Lines (Always Blocked · Human CEO Only)**
   Evaluated first on every tool call and every segment of a shell chain or subshell:
   - **Secrets anywhere:** `.env`, private keys, SSH/AWS credentials, and `grep`/`rg --no-ignore` or `--hidden` bypasses.
   - **Destructive operations:** `rm -rf`, `del`/`rmdir`, `find -delete`, `git push --force`, `git reset --hard`, `git clean -f`.
   - **Shell evasion:** `eval`/`iex`, nested raw shells (`bash -c`, `powershell -c`, `cmd /c`), or obfuscated/unparseable syntax.
   - **External, production, and spend controls:** cloud/infra CLIs (`doctl`, `aws`, `gcloud`, `kubectl`, `terraform`), Tier-3 `:4100` admin routes, Model Stack / billing changes, and untracked headless subagents.
2. **Step 2 — Strict Project & Worktree Path Fence**
   Every file read/write and shell write target (`>`, `cp`, `mv`, `sed -i`, `Set-Content`) is resolved against the active boundary:
   - **Active git worktree:** writes stay locked strictly inside *that* worktree—a Beta or Pup cannot write to your main checkout or a sibling worktree.
   - **Project root & `extra_dirs`:** honors `ro` vs. `rw` rules; anything outside the fence is immediately rejected (`fail_closed:fence_violation`).
3. **Step 3 — Remaining In-Fence Dev Work (Auto-Allowed + Audited)**
   Once a call clears Step 1 and Step 2, configured Packs run it without stalling—and every single call is still recorded in `gate0-tool-audit.jsonl` with tokens, headers, and passwords automatically redacted.

## What Happens When a Request Gets Approved (The Direct `:4100` Return Chain)

When a tool call pauses at Gate 0 (for example in **Strict Allow-List** or **Human-Only** mode), the approval does **not** slowly bounce back down every level of the hierarchy one chat turn at a time:

1. **The request climbs *up* to the lowest authorized approver:**
   - **Tier 2 (`beta_delegated`):** Parent **Beta** is first responder; **Project Alpha** or the **Den Lead** can also solve it.
   - **Tier 2 (`alpha_auto`):** **Project Alpha**, **Den Lead**, or **Human CEO** only.
   - **Tier 2 (`human_only`) or any Tier 3:** Skips every agent (`403 human_approval_required`) and goes straight to the **Human CEO**.
2. **The approval shoots *directly* back via WolfeDen (`POST /api/sessions/<id>/approvals/<req_id>`):**
   - **`allow_once`:** WolfeDen directly unblocks the waiting tool call in the **Pup** (or Beta) so execution resumes immediately inside the worktree.
   - **`allow_for_project`:** WolfeDen directly unblocks the waiting Pup **and** writes a normalized safe rule into the project's `permissions.json` (audited with a 1-click Human CEO **Revoke**). Every future Pup running that command sails straight through Gate 0 on the first pass with zero stalls.
   - **`deny`:** Returns immediately to the waiting Pup, which stays inside its fence and either adapts or escalates cleanly via `STATUS: BLOCKED`.

## How a Brand-New Alpha Runs `/init` Safely (Before It Has a Project Fence)

Gate 0 normally **fails closed** (`403 fail_closed:missing_policy`) if an agent has no bound project policy. So how does a brand-new Alpha launched from **`+ New Agent` → `/init`** introduce itself without weakening the fence?

WolfeDen sets `WOLFEDEN_SELF_INIT=1` **only** on onboarding Alpha sessions (`caller_role == "alpha"` — never on Betas or Pups). That flag opens **exactly three surgical onboarding slits** while keeping every other door locked fail-closed:
1. **Read-only shared skills & roster lookup:** Can read `skills/init/SKILL.md` and call `GET :4100/api/alphas` to check taken `@handles`—never file writes and never secrets.
2. **Structured onboarding Q&A:** Can use `AskUserQuestion` to walk you through the 5 identity pillars (name/`@handle`, pronouns, traits, model brain, and voice).
3. **One exact registration route:** Can call `POST :4100/api/alphas` (`self_init: true`, strict path & flag allow-list) to save its profile and rename its thread to `🐺 <Name>`.

Every other file write, secret read, or `:4100` mutation stays **hard-denied (`403`)** until you bind that Alpha to a real Project Pack.

## What Happens When You Change the Paradigm

Every security posture is a trade-off. WolfeDen lets you pick the right posture per project—and shows you plainly what changes when you turn the dial:

| Paradigm | How It Decides | Friction / Velocity | What Gets Better | What Breaks or Gets Worse |
| --- | --- | --- | --- | --- |
| **Autonomous In-Fence** *(Default)* | Red-line + fence-first; safe in-fence dev runs with audit log | **Very low friction** (~97% in-fence flow) | Overnight sprints run cleanly; zero click-fatigue; human focus stays on real diffs & Tier-3 | Unintended in-fence edits or noisy scripts can run inside the worktree (contained by git + Reviewer) |
| **Strict Allow-List** *(Opt-In)* | Deny unless a command matches a known preset regex | **High friction** (~78% benign stalls) | Explicit command-by-command allow-list for compliance-heavy repos | Constant stalls on safe chains & repo scripts; tempts teams to blindly approve or bypass |
| **Human-Only** *(`human_only`)* | Only Tier-1 reads auto-run; all Tier-2 & Tier-3 climb to CEO | **Maximum friction** (manual sign-off) | Eyes on every mutation in ultra-sensitive billing, legal, or prod-infra repos | Multi-agent autonomy pauses whenever you step away |
| **No Gate 0 / Unfenced** *(Never allowed)* | Skip all checks (`--dangerously-skip-permissions`) | Zero prompts | Instant speed until the first mistake | `.env` leaks, cross-repo writes, force-pushes, and silent spend spikes |

## Radical Honesty: What Gets Better & What Could Still Slip

Trust doesn't come from claiming a system is magic—it comes from being transparent about both its guarantees and its edges.

### What Gets Better Under Autonomous In-Fence
- **~78% fewer false-positive interruptions:** Chained commands (`cd <worktree> && pytest`), project check scripts, nested monorepo tests, and basic probes stop halting active Betas and Pups.
- **Stronger real-world security, not weaker:** When you aren't numb from approving `python --version` twenty times a day, a real Tier-3 prompt genuinely grabs your attention.
- **Full post-mortem visibility:** Every allowed and blocked tool call lands in a redacted JSONL audit trail, and every Pup runs in a credential-less sandbox with zero self-approval rights (`403`).

### What Could Possibly Slip (and How WolfeDen Contains the Blast Radius)
- **Messy or over-broad edits inside the worktree:** A Pup could format untouched files, install a local dev dependency inside the workspace, or refactor more than asked. *Containment:* writes are mechanically trapped inside an isolated git worktree branch—`main` and sibling repos are untouched, and every diff passes through a read-only Reviewer before merge.
- **A custom script deleting tracked files inside its own worktree:** While shell red-lines catch `rm -rf`, a Python one-liner could still unlink a source file inside the worktree. *Containment:* git tracks every source file, `.env` and outside paths remain unreachable, and the exact command is preserved in the audit log.
- **Local CPU or test-loop churn:** A misbehaving local build or watch command could spin inside the worktree. *Containment:* Pup turn/timeout budgets, the 2-strike `STATUS: BLOCKED` escalation rule, and automatic process-tree cleanup bound wasted compute.

### What Cannot Slip Mechanically
No matter how an agent is prompted—even if it tries to argue or chain commands—**Gate 0 + server-side checks refuse**:
- Reading `.env`, SSH keys, or credential stores.
- Writing outside the active worktree / `root_cwd` / `rw` `extra_dirs` fence.
- Running `git push --force`, `rm -rf`, cloud/prod CLIs, or Tier-3 `:4100` admin mutations.
- Switching paid Model Stacks or Fleet Policy (`/api/fleet/apply`, `PATCH /api/fleet/policy`) without Human CEO approval.
- Spawning hidden headless subagents outside WolfeDen's visible audit trail.

## How to Use It

1. **Start with Autonomous In-Fence (Default)** on configured day-to-day repos so Betas and Pups keep moving while Tier-3 red-lines and worktree fences stay locked.
2. **Switch per-project posture when needed** under `Projects → Permissions` (`Strict Allow-List` for compliance-mandated command allow-lists, or `Human-Only` for billing/infra repos).
3. **Inspect exact fences** under `Projects → Permissions` or `Settings → 8. Permissions & Folders` to verify `root_cwd`, active worktrees, and `ro`/`rw` `extra_dirs`.
4. **Approve spend deliberately:** Alphas can propose a Model Stack switch via an Action Card with cost rationale, while final approval stays 100% yours.

## Rules of Thumb

- **Mechanical walls beat prompt reminders.** Never rely on "please don't touch `.env`"—rely on fail-closed PreToolUse hooks and server-side HTTP `403` walls.
- **Optimize friction where the blast radius is reversible, never where it's irreversible.** Let isolated worktrees move fast; keep secrets, external deploys, and spend hard-locked to the Human CEO.
- **Auditability is part of trust.** Autonomous In-Fence does not mean invisible—every call is logged, redacted, and tied to a visible WolfeDen thread.
- **Confidence over babysitting.** You should be able to walk away from a sprint knowing both *what can move on its own* and *what is mechanically impossible without you*.

## Related Concepts

See how project boundaries work in [Project Packs & Bridge](/docs/concepts/project-packs-bridge), how the [Den Lead](/docs/concepts/den-lead) coordinates cross-project approvals safely, how [Pups](/docs/concepts/pup) stay bounded inside isolated worktrees, and how [Skills & Standing Rules](/docs/concepts/skills-standing-rules) codify daily team habits.