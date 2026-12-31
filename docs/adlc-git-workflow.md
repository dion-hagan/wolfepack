# WolfePack Multi-User OSS ADLC & Git Workflow Plan

> **Goal:** Make `dion-hagan/wolfepack` **Patient Zero** for a multi-user, community-powered Agentic Development Lifecycle (ADLC) — where humans and idle overnight agent packs fork, claim issues, build safely in isolated worktrees (or Zone B plugins), verify locally, and upstream PRs without colliding on git state, leaking host PII/secrets, or drowning maintainers in unreviewed AI slop.

---

## 1. Implementation Status vs. Multi-User OSS Target

Auditing `<repo-root>` shows that the L0 declarative theme engine, Waves 1–3 (all 10 plugin surfaces), and the Gap 3 OSS GitHub workflow rails are now shipped. One final flip remains once `.github/workflows/ci.yml` passes live on GitHub:

| Dimension | Current State (`dion-hagan/wolfepack`) | Final Flip / Target |
| :--- | :--- | :--- |
| **Landing Mode** | Local/git-ignored `wolfepack.config.yaml` (override of [config.example.yaml](../config.example.yaml)) remains on `LANDING_MODE: direct`, `CI_MODE: manual` until live CI is green | Flip to `LANDING_MODE: pr`, `CI_MODE: github` + GitHub branch protection on `main` (everyone — including maintainers — lands via PR) |
| **GitHub CI** | **SHIPPED:** [ci.yml](../.github/workflows/ci.yml) alongside [copy-hygiene.yml](../.github/workflows/copy-hygiene.yml) and [release-howl.yml](../.github/workflows/release-howl.yml) (`py_compile`, `node --check`, core `pytest`, `plugin_contracts` + `plugin_export` dry-run, copy-hygiene, monolith-freeze, and fork `.beads/` + banned-path guard) | Mark `core-tests`, `plugin-contracts`, `external-hygiene`, and `copy-hygiene` as required checks on `main` |
| **Public Work Queue** | **SHIPPED:** GitHub Issues templates ([agent-task.yml](../.github/ISSUE_TEMPLATE/agent-task.yml), [PULL_REQUEST_TEMPLATE.md](../.github/PULL_REQUEST_TEMPLATE.md)) as the public intake plane; `.beads/` stays maintainer-internal | External PRs leave `.beads/` untouched (enforced by `ci.yml` `external-hygiene`) |
| **Overnight / Co-op Intake** | **SHIPPED:** Committed [coop.yaml](../.wolfepack/coop.yaml) (matching `PackWire RFC-002 §4.1`) + optimistic 12h claim bot ([agent-claim.yml](../.github/workflows/agent-claim.yml)) + hourly sweeper ([lease-reaper.yml](../.github/workflows/lease-reaper.yml)); [ready_queue_watcher.py](../packages/wolfeden/ready_queue_watcher.py) continues draining local `.beads/` | Ready for pilot dry-run and future PackWire `T3` peers |
| **L0 Theme Plugins & Waves 1–3** | **SHIPPED:** [plugin_contracts.py](../packages/wolfeden/plugin_contracts.py) supports `runtime.kind: "declarative"` + `contributes.themes`, [plugin_themes.py](../packages/wolfeden/plugin_themes.py) & [themes.js](../packages/wolfeden/js/themes.js) hydrate `/api/plugins/themes` dynamically, and Waves 1–3 cover all 10 plugin surfaces | Zero Zone A edits per new theme or community plugin |

### Flipping `wolfepack.config.yaml` After Live CI Turns Green

Keep `LANDING_MODE: direct` and `CI_MODE: manual` in your local `wolfepack.config.yaml` until `.github/workflows/ci.yml` has passed live on GitHub. Once green, enable branch protection on `main` and flip those two keys:

```yaml
LANDING_MODE: pr
CI_MODE: github
```

---

## 2. Two Concentric Contribution Loops

WolfePack's OSS ecosystem has **two distinct ways** users contribute code and idle compute, converging onto the exact same GitHub PR & review gate:

```mermaid
flowchart LR
    subgraph LoopA["Loop A: Local Plugin -> Upstream (Zone B)"]
        A1["Build locally in ~/.wolfepack/plugins/local.slug/"]
        A2["Verify live in WolfeDen (Zero Core Edits)"]
        A3["Run 3-Gate Scrubber (plugin_export.py)"]
        A4["Promote to plugins/community.author.slug/"]
        A1 --> A2 --> A3 --> A4
    end

    subgraph LoopB["Loop B: Overnight Idle Agent -> Issue Fix"]
        B1["Pick open agent-ready GitHub Issue"]
        B2["Post /claim-agent lease comment"]
        B3["Cut worktree from upstream/main"]
        B4["Build + Local CI + Reviewer Pup (local GPU / free tier)"]
        B1 --> B2 --> B3 --> B4
    end

    A4 --> PR["Push to Fork (origin) -> Open PR to upstream/main"]
    B4 --> PR
    PR --> CI["Fork-Safe GitHub Actions CI + Contract Checks"]
    CI --> Rev["Maintainer Morning Triage + Upstream Reviewer"]
    Rev --> Merge["Squash Merge (--match-head-commit) + Close Issue"]
```

---

## 3. Git Topology, Remotes & Branching Rules

To battle-test what real users experience, **every contributor — and our own dogfooding workflow — uses the exact same fork-and-upstream topology**:

### 3.1 Canonical Two-Remote Setup

Every contributor clone uses two named remotes:

| Remote | URL | Push Policy | Purpose |
| :--- | :--- | :--- | :--- |
| `upstream` | `https://github.com/dion-hagan/wolfepack.git` | **Disabled locally** (`git remote set-url --push upstream DISABLED`) | Canonical source of truth; read-only fetch base for every worktree |
| `origin` | `https://github.com/<github-user>/wolfepack.git` | Enabled | Contributor's personal fork; target for all agent branch pushes |

> [!TIP]
> **Why disable push on `upstream` locally?** Even when an autonomous Pup or Beta runs overnight, a git misconfiguration can never accidentally push a branch or commit directly to `dion-hagan/wolfepack`.

### 3.2 Branch & Worktree Discipline

1. **One Issue = One Worktree = One Fork Branch = One PR.** Never stack PRs from external forks.
2. **Always branch from `upstream/main`** (never local `main`, never `origin/main`):
   ```bash
   git fetch upstream
   git worktree add ../wolfepack-wt/gh-42-nord-theme -b contrib/<user>/gh-42-nord-theme upstream/main
   ```
3. **Branch Naming Convention:**
   - External human / contributor pack: `contrib/<github-user>/gh-<issue>-<slug>`
   - Overnight idle agent run: `bot/<github-user>/<agent>-gh-<issue>-<slug>`
   - Maintainer internal PRs: `<agent-handle>/gh-<issue>-<slug>` or `<agent-handle>/<bead-id>-<slug>`
4. **Fork `main` Stays a Pure Mirror:** Never commit to `main` on a fork. Sync periodically with:
   ```bash
   git fetch upstream
   git push origin refs/remotes/upstream/main:refs/heads/main
   ```
5. **Rebase Once, Push Cleanly:** Update a PR branch from `upstream/main` once before marking ready (or on conflict) using `git rebase upstream/main` + `git push --force-with-lease origin <branch>`.
6. **Squash-Merge Only on `upstream/main`:** Every merged PR becomes one atomic, revertible commit referencing `(#PR)` and `Fixes #<issue>`.

### 3.3 Branch Protection on `dion-hagan/wolfepack:main`

Turn on GitHub Branch Protection (or Ruleset) on `main`:
- Require pull requests before merging (no direct pushes).
- Require status checks to pass on the exact head SHA: `core-tests`, `plugin-contracts`, `external-hygiene`, `copy-hygiene`.
- Require linear history (squash merge only) and auto-delete head branches where applicable.
- Keep `gh pr merge --squash --match-head-commit <sha>` as the sole merge command (never `--admin`, never `--auto`).

---

## 4. Solving Multi-User Task State: GitHub Issues vs. `.beads/`

A critical design boundary for multi-user OSS:

> [!IMPORTANT]
> **Why external forks MUST NOT mutate `.beads/`:**
> `.beads/` is git-native inside the repo. That is ideal for a single team's pack, but if 10 external forks edit `.beads/` to claim or close tasks, every PR will merge-conflict on `.beads/` and forks cannot see each other's live claims in real time.

### Clean Split of Responsibilities

| Plane | Tool | Audience | What Lives Here |
| :--- | :--- | :--- | :--- |
| **Public OSS Queue** | **GitHub Issues** | All contributors, overnight agents, PackWire `T3` peers | Structured issue specs, `agent-ready` queue, active 12h claim leases, PR links (`Fixes #N`) |
| **Maintainer Portfolio** | **Local `.beads/` + WolfeDen** | Core maintainer pack (`#den`, Alpha, Betas) | Multi-PR Initiatives (`wp-*`), internal roadmap dependencies, release trains; optionally mirrors `gh_issue: #N` in WolfeDen sidecar (`beads-links.json`) |
| **CI Enforcement** | [ci.yml](../.github/workflows/ci.yml) (`external-hygiene`) | Every fork PR | Fails CI if a fork PR modifies `.beads/**` or `wolfepack.config.yaml` (unless maintainer-approved label `allow-beads-edit` is set) or any banned path in [coop.yaml](../.wolfepack/coop.yaml) |

### Structured Issue Template ([agent-task.yml](../.github/ISSUE_TEMPLATE/agent-task.yml))

Every issue eligible for overnight autonomous pickup carries machine-readable fields so agents never guess scope:
- **Summary (Plain English):** User-visible outcome.
- **Layer / Scope:** `L0 Theme/Declarative` | `L1 Skill/Hook` | `L2 UI Slot` | `L3 Plugin Route` | `Core Bugfix` | `Docs/Tests`.
- **Allowed Paths / Files:** Explicit glob boundary (e.g., `plugins/community.<author>.<slug>/**` or `packages/wolfeden/js/themes.js`).
- **Done-When Checklist:** Concrete checkable acceptance criteria.
- **Verification Command:** Exact local command that must exit `0`.
- **Risk Tier:** `low` (1 reviewer) | `medium` (1–2 reviewers) | `high` (**human-gated, excluded from overnight auto-claim**).

### Label Taxonomy for GitHub Issues

| Label | Meaning |
| :--- | :--- |
| `agent-ready` | Triaged by maintainer; clear scope, verification command, and non-security risk; eligible for overnight pickup |
| `plugin` / `theme` | Scoped to Zone B plugin contribution (`plugins/community.<author>.<slug>/`) |
| `claimed:agent` | Actively leased by an agent (applied automatically by `agent-claim.yml`, 12h TTL) |
| `needs-human-decision` | Ambiguous design/product/security call; overnight agents MUST skip |
| `size:S` / `size:M` | Sized for 1 Pup session (`S`) or 1 Beta + 1–2 Pups (`M`) |
| `good-first-agent-task` | Ideal smoke-test / starter task for new contributors testing their local GPU/pack |

---

## 5. Overnight Idle-Agent Intake & Optimistic Leasing

How a contributor's idle overnight pack (running on their own local GPU, unified-memory Mac, or later PackWire `T3` Co-op) picks up issues cleanly without duplicate work or runaway spam:

### 5.1 Repository Opt-In Manifest ([coop.yaml](../.wolfepack/coop.yaml))

Aligning directly with **`PackWire RFC-002 §4.1`** (`T3` Public Co-op requires `.wolfepack/coop.yaml` on the default branch):

```yaml
schema: wolfepack-coop.v1
repo: dion-hagan/wolfepack
default_branch: main
accept_external_agents: true

intake:
  required_labels: ["agent-ready"]
  excluded_labels:
    - "claimed:agent"
    - "needs-human-decision"
    - "security"
    - "auth"
    - "billing"
    - "p0"
  max_open_prs_per_contributor: 2
  lease_ttl_hours: 12

fences:
  banned_paths:
    - "hooks/**"
    - "packages/wolfeden/permissions.py"
    - "packages/wolfeden/pulse.py"
    - "packages/wolfeden/update_tx.py"
    - ".github/workflows/**"
    - ".beads/**"
  plugin_contrib_root: "plugins/"

verification:
  required_local_checks:
    - "python scripts/check-generic-copy.py --strict"
    - "python scripts/check-monolith-freeze.py --strict --base upstream/main"
    - "python -m pytest tests/test_plugin_contracts.py tests/test_plugin_zone_fence_and_export.py tests/test_oss_adlc_rails.py"
  require_local_reviewer_pup: true
  require_plugin_export_scrubber: true   # whenever plugins/** is touched
```

### 5.2 Optimistic Claim Protocol (Works Without Write Access!)

External fork contributors do **not** have GitHub write permissions to add labels directly on `dion-hagan/wolfepack`. Instead, we use a tiny, safe comment-triggered workflow ([agent-claim.yml](../.github/workflows/agent-claim.yml)):

```mermaid
sequenceDiagram
    participant Agent as Contributor Idle Agent
    participant GH as GitHub Issues (upstream)
    participant Bot as agent-claim.yml Workflow
    participant Fork as Contributor Fork (origin)

    Agent->>GH: Query open issues (label:agent-ready -label:claimed:agent)
    Agent->>GH: Comment "/claim-agent" + JSON metadata (model, lease_hours=12, fork_branch)
    GH->>Bot: issue_comment event (no untrusted code checkout!)
    alt Issue not yet claimed AND author open PRs < 2
        Bot->>GH: Apply label "claimed:agent" + post wolfepack-lease/v1 ACK with ISO-8601 UTC expiry
    else Already claimed or rate-limited
        Bot->>GH: Post REJECT (already claimed by @other until UTC)
        Agent->>Agent: Abort cleanly and pick next issue
    end
    Agent->>Fork: Cut worktree from upstream/main, build, test, run Reviewer Pup
    Agent->>Fork: Push branch to origin
    Agent->>GH: Open PR ("Fixes #N" + Tests + Reviewer Verdict + Scrubber Report)
    Note over GH,Bot: Hourly lease-reaper.yml releases expired claims with no linked PR
```

Contributors (or maintainers) can also release a lease early by commenting `/release-claim` on the issue.

> [!CAUTION]
> **Fork PR Security Rule:**
> - `agent-claim.yml` and `lease-reaper.yml` run ONLY trusted inline `actions/github-script@v7` API calls and **never check out repository or PR code**.
> - `ci.yml` triggers strictly on `pull_request` (read-only `GITHUB_TOKEN`, zero repository secrets exposed to fork code) — **never** `pull_request_target` with PR checkout.
> - First-time contributors use GitHub's native "Require approval for first-time contributors" workflow gate until approved.

### 5.3 Anti-Slop Quality Bar (Before Any PR Opens)

An overnight agent is forbidden from opening a "draft dump" PR. Before `gh pr create`, the contributor's pack must verify:
1. **Scoped Diff:** Only touches paths permitted by `.wolfepack/coop.yaml` and the Issue spec (0 `.beads/` changes, 0 unrelated drive-by refactors).
2. **Local CI Green:** Runs every check in `.wolfepack/coop.yaml` + feature-specific tests with exact command + pass counts recorded in the PR body.
3. **Independent Local Reviewer Pup (local GPU / free tier):** Read-only diff review run locally; all `must-fix` findings resolved in a clean commit before opening the PR.
4. **3-Gate Export Scrubber (for Plugin PRs):** `python packages/wolfeden/plugin_export.py <id>` exits `0` (`PASS`) and its sanitized `export-report.md` is pasted into the PR description.
5. **Visual Proof (for UI/Theme PRs):** Desktop + mobile screenshots and an HTML Report Card token-propagation screenshot attached to the PR.

---

## 6. Plugin Upstreaming & Graduation Lifecycle

Bridging the 4-Zone Plugin Architecture ([wolfeden-plugin-system-spec.md](specs/wolfeden-plugin-system-spec.md)) directly into our OSS Git workflow:

1. **Author Locally in Zone B (`<user-home>/.wolfepack/plugins/local.<slug>/`):**
   - Zero edits to tracked core files (`Zone A`).
   - Host config/state stays in `Zone C` (`<user-home>/.wolfepack/local/`); secrets stay in `Zone D` (OS Vault).
2. **Scrub & Export (`plugin_export.py`):**
   - Runs Gate 1 (PII / `<user-home>/*` / LAN IP / email redaction), Gate 2 (fail-closed raw secret & high-entropy blocker), and Gate 3 (Zone C/D & absolute path ban).
   - Outputs a clean, portable bundle + `export-report.md` (safe to attach to a public PR).
3. **Upstream as a Community Plugin (`plugins/community.<author>.<slug>/`):**
   - Rename plugin ID in `plugin.json` from `local.<slug>` -> `community.<author>.<slug>` (`origin: "community"`, `trustTier: "sandboxed_rpc"` or `"declarative"`).
   - Commit the scrubbed bundle into the fork's feature branch under `plugins/community.<author>.<slug>/` and open an upstream PR.
   - **Zero Core Diff:** The PR touches **only** `plugins/community.<author>.<slug>/**` (plus optional screenshot assets). That means **zero merge conflicts** across dozens of parallel community plugin PRs!
4. **Optional Core Graduation (Later):**
   - If maintainers adopt a popular community plugin into Core, upstream adds its capability tag to `core-contracts.json`'s `absorbedCapabilities[]`. Existing users transition automatically via the `GRADUATION_PENDING` Update Readiness Gate without losing Zone C state.

---

## 7. Shipped Prerequisite Gaps (Phase 0 Complete)

All three Phase 0 prerequisite gaps identified in the initial audit are now **shipped**:

### Gap 1 (SHIPPED): L0 Declarative Plugins in `plugin_contracts.py` & `core-contracts.json`
- `"ui.themes": "1.0.0"` is declared in [core-contracts.json](../packages/wolfeden/core-contracts.json).
- [plugin_contracts.py](../packages/wolfeden/plugin_contracts.py) supports `runtime.kind: "declarative"` (zero subprocess/RSS overhead) and validates `contributes.themes[]` statically (required tokens, scheme, safe swatch/CSS/asset checks, and contrast sanity).

### Gap 2 (SHIPPED): Dynamic L0 Theme Discovery & Waves 1–3 Plugin Surfaces
- [plugin_themes.py](../packages/wolfeden/plugin_themes.py) discovers and serves validated L0 plugin themes from bundled `plugins/` and user Zone B `<user-home>/.wolfepack/plugins/` (skipping quarantined plugins and `--safe-mode`), and [themes.js](../packages/wolfeden/js/themes.js) hydrates `/api/plugins/themes` dynamically with zero `index.html` bloat.
- Waves 1–3 ship all 10 plugin surfaces, covered by `tests/test_plugin_wave{1,2,3}_{contracts,routes}.py`.

### Gap 3 (SHIPPED): OSS GitHub Workflow Rails
- [ci.yml](../.github/workflows/ci.yml) — fork-safe `pull_request` + `push` to `main` + `workflow_dispatch` gate (`core-tests`, `plugin-contracts`, `external-hygiene`).
- [agent-claim.yml](../.github/workflows/agent-claim.yml) — optimistic `/claim-agent` and `/release-claim` 12h lease bot using pure `actions/github-script@v7` API calls (zero checkout).
- [lease-reaper.yml](../.github/workflows/lease-reaper.yml) — hourly sweeper releasing expired `claimed:agent` leases with no active linked PR.
- [agent-task.yml](../.github/ISSUE_TEMPLATE/agent-task.yml) & [PULL_REQUEST_TEMPLATE.md](../.github/PULL_REQUEST_TEMPLATE.md) — structured intake and PR quality templates.
- [coop.yaml](../.wolfepack/coop.yaml) — canonical `wolfepack-coop.v1` opt-in manifest.
- [test_oss_adlc_rails.py](../tests/test_oss_adlc_rails.py) — hermetic verification of file hygiene, YAML structure, fork-safety invariants, and doc links.
- **Pending live switch:** Flip local `wolfepack.config.yaml` from `LANDING_MODE: direct` / `CI_MODE: manual` to `LANDING_MODE: pr` / `CI_MODE: github` and enable GitHub branch protection on `main` once `ci.yml` passes live on GitHub.

---

## 8. The Battle-Test Pilot: End-to-End Theme Plugin Upstreaming

Now that Phase 0 is shipped, run **one complete live dry-run** exercising every single step of the multi-user ADLC using a brand-new L0 Theme Plugin (for example, **`Nordic Frost`** — crisp Arctic slate/ice-blue dark theme, or **`Amber Hearth`** — warm mid-century studio theme):

### Pilot Execution Script (9 Checkpoints)

| Step | Actor | Action | Verified Artifact / Exit Criterion |
| :--- | :--- | :--- | :--- |
| **1. File Public Issue** | Maintainer / Lead Alpha | Open GitHub Issue `#N` on `dion-hagan/wolfepack` using `agent-task.yml`: *"Add `<Theme Name>` as an L0 declarative theme plugin"* labeled `agent-ready`, `plugin`, `theme`, `size:S`, `good-first-agent-task` | Public issue visible with explicit Done-When & verification command |
| **2. Configure Fork Topology** | Pilot Contributor Setup | Set up a real fork (`origin` -> fork repo, `upstream` -> `dion-hagan/wolfepack` with push `DISABLED`) and a clean worktree | `git remote -v` proves contributor cannot push to `upstream` |
| **3. Autonomous Claim** | Idle Overnight Agent | Agent queries `agent-ready` issues, posts `/claim-agent` JSON lease comment on `#N`; `agent-claim.yml` applies `claimed:agent` + 12h expiry | Issue `#N` carries `claimed:agent` + `wolfepack-lease/v1` ACK comment |
| **4. Build Locally in Zone B** | Pup / Beta Agent | Creates `<user-home>/.wolfepack/plugins/local.<slug>/` containing `plugin.json` (`declarative`, `contributes.themes`), optional `assets/<slug>-bg.webp`, and `fixtures.json` — **0 edits to Core** | Live WolfeDen renders the theme in Theme Picker, Settings, and HTML Report Cards; `--safe-mode` cleanly hides it |
| **5. Run 3-Gate Export Scrubber** | Pup / Beta Agent | Runs `python packages/wolfeden/plugin_export.py local.<slug> --output <dir>` (including a deliberate negative test with a fake `<user-home>/...` path first to verify Gate 1 catches it!) | Exit `0` (`PASS`), clean bundle + `export-report.md` with 0 PII, 0 secrets, 0 Zone C/D refs |
| **6. Promote & Verify in Fork Worktree** | Pup / Beta Agent | Copies scrubbed bundle into fork worktree at `plugins/community.<author>.<slug>/` (updating `id` & `origin: "community"`), runs all `.wolfepack/coop.yaml` checks + local Reviewer Pup | `git diff --stat upstream/main` shows **100% files under `plugins/community.<author>.<slug>/`**; local CI + Reviewer Pup `APPROVE` |
| **7. Open Upstream PR** | Pup / Beta Agent | Pushes branch to fork (`origin`), opens PR to `dion-hagan/wolfepack:main` with `Fixes #N`, filled PR template, `export-report.md`, and Desktop/Mobile/Report-Card screenshots | PR opens cleanly from fork; GitHub Actions `ci.yml` + `copy-hygiene.yml` turn green |
| **8. Maintainer Morning Triage & Merge** | Lead Alpha + Maintainer | Verifies CI green, runs independent upstream Reviewer Pup, verifies zero Zone A edits, squash-merges via `gh pr merge <pr> --squash --match-head-commit <sha>` | PR merged; Issue `#N` auto-closed; new theme loads automatically on next `git pull` |
| **9. Friction Retro** | Lead Alpha + Maintainer | Capture every snag hit (GitHub fork UX, `agent-claim.yml` permissions, Windows LF/BOM, scrubber edge cases, CI speed) into `docs/retros/` + `docs/contributing-agents.md` | Hardened OSS contributor guide & updated workflow ready for first external users |

---

## 9. Shipped Files & Pilot Scope

### Phase 0 — Multi-User ADLC & L0 Theme Plugin Rails (SHIPPED)
- **L0 Declarative Theme Plugin Engine & Waves 1–3:**
  - [core-contracts.json](../packages/wolfeden/core-contracts.json), [plugin_contracts.py](../packages/wolfeden/plugin_contracts.py), [plugin_themes.py](../packages/wolfeden/plugin_themes.py), [themes.js](../packages/wolfeden/js/themes.js), plus Wave 1–3 plugin surface modules and tests.
- **OSS GitHub Workflow & Co-op Intake Rails (Gap 3):**
  - [.github/workflows/ci.yml](../.github/workflows/ci.yml)
  - [.github/workflows/agent-claim.yml](../.github/workflows/agent-claim.yml)
  - [.github/workflows/lease-reaper.yml](../.github/workflows/lease-reaper.yml)
  - [.github/ISSUE_TEMPLATE/agent-task.yml](../.github/ISSUE_TEMPLATE/agent-task.yml)
  - [.github/PULL_REQUEST_TEMPLATE.md](../.github/PULL_REQUEST_TEMPLATE.md)
  - [.wolfepack/coop.yaml](../.wolfepack/coop.yaml)
  - [tests/test_oss_adlc_rails.py](../tests/test_oss_adlc_rails.py)
- **Remaining Operational Flip (Post-Live-CI):**
  - Update local `wolfepack.config.yaml` (`LANDING_MODE: pr`, `CI_MODE: github`) and enable branch protection on `dion-hagan/wolfepack:main`.

### Phase 1 — Pilot PR (From Fork!)
- `plugins/community.<author>.<theme-slug>/plugin.json`
- `plugins/community.<author>.<theme-slug>/fixtures.json`
- `plugins/community.<author>.<theme-slug>/assets/<theme-slug>-bg.webp` (optional wallpaper)
- **Zero edits to Zone A Core files.**

---

## 10. Open Decisions Before Running the Pilot

1. **Fork Account for the Pilot Dry Run:** Test the fork flow with a secondary GitHub account (most authentic — exercises external fork permissions & first-time contributor CI gating) or with an org/temporary test fork first?
2. **Branch Protection Strictness on `dion-hagan/wolfepack:main`:** Flip `wolfepack.config.yaml` to `LANDING_MODE: pr` + `CI_MODE: github` immediately after `ci.yml` turns green on GitHub, or keep a temporary maintainer fast-lane during Phase 1?
3. **Pilot Theme Concept:** Choose the vibe for the pilot plugin (e.g., **Nordic Frost**, **Solarized Warm**, **Tokyo Midnight**, or **Espresso Studio**).
4. **Community Plugins Directory Policy:** Keep upstream community plugins directly in `dion-hagan/wolfepack` under `plugins/community.<author>.<slug>/` for v1 (simplest single-repo ADLC testbed) before spinning out a separate `wolfepack-plugins` registry repo in v3?
