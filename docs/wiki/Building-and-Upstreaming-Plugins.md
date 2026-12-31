# Building & Upstreaming Plugins (Desktop → OSS PR)

> **The 5-second version:** build your plugin as a self-contained folder in your user plugin directory, verify it live in WolfeDen, run it through the 3-Gate Export Scrubber, and open a pull request against the upstream repo with **zero tracked-core changes**. Because the scrubbed bundle is one new folder under `plugins/`, it can never conflict with core work — the review is about your plugin and nothing else.

This walkthrough takes you from *"I have an idea for a theme / widget / schedule"* to *"my plugin is an upstream `community.<author>.<slug>` pack that the whole community installs."* For the architecture behind every step — zones, layers, contracts, slots, health states — read the [Plugins Overview & Contract Catalog](Plugins-Overview) first.

**What you need:** a running WolfeDen Desktop install, `git`, Python 3.11+, and a GitHub account.

---

## Before Step 1 — Core vs. Plugin (The 3-Gate Decision Tree)

Before editing any file, run every new feature or customization through the **3-Gate Model**:

1. **Gate 1 — Agent Pre-Build Pushback & Steer:** Decide whether the work belongs in **Core** (Zone A/C shared infrastructure: queues such as the SQLite WAL async job runner, auth/permissions, 4-Zone fence, lifecycle, contract registry) or a **Plugin** (Zone B: themes, saved views, personas, guide extensions, skills, schedules, notifiers, chat cards, cockpit widgets, composer actions, compute providers, companion cards, and `jobs.async@1.0.0` background workers). Whenever an extension point exists, agents push back on Core edits and steer the work into a plugin.
2. **Gate 2 — Local Preflight Hard-Block:** Automated static validation (`plugin_contracts.py`), `scripts/check-monolith-freeze.py --strict`, and the 4-Zone fence hard-block any plugin or edit that violates zone boundaries, injects unsafe CSS/scripts, shadows reserved route prefixes, touches banned L4 paths, or mutates Core secrets/auth.
3. **Gate 3 — Upstream PR Maintainer Call + `GRADUATION_PENDING`:** When a capability genuinely needs a new Core contract or graduates from a local plugin into upstream Core, propose it via an OSS PR. Preflight emits the `GRADUATION_PENDING` verdict for absorbed capabilities so maintainers decide cleanly without breaking user upgrades.

Need background jobs? **Never** add Redis or Postgres as a sidecar. Core owns the embedded **SQLite WAL async job runner** (`packages/wolfeden/job_runner.py`, Zone C `~/.wolfepack/local/jobs.db`, per-lane caps `gpu: 1`, `media: 1`, `io: 4`, `default: 4`, exponential backoff retries, startup crash recovery, SSE progress) — zero external daemon, zero ops overhead, single-file crash safety for local-first desktop/Electron packaging. Plugins declare `contributes.jobs` under **`jobs.async@1.0.0`** (`GET /api/plugins/jobs`), and Core executes each job as an isolated subprocess-RPC call while quarantining `standby_degraded` plugins cleanly.

---

## Step 1 — Scaffold a Local Plugin (Zone B, Zero Core Edits)

Plugin packages live in exactly one place you control: `~/.wolfepack/plugins/<plugin-id>/` (**Zone B**). On Windows the equivalent is `%USERPROFILE%\.wolfepack\plugins\` (PowerShell `mkdir` / `Copy-Item`). Nothing in the tracked core repo is touched at any point in this guide.

1. Copy a reference template into your user plugin directory:

   ```bash
   mkdir -p ~/.wolfepack/plugins/local.my-widget
   cp -r plugins/examples/<template>/ ~/.wolfepack/plugins/local.my-widget/
   ```

   All **12 reference examples** live under `plugins/examples/` (the `community.wolfepack.<slug>/` pattern, covering every contract and slot — including `plugins/examples/community.wolfepack.async-jobs/` for `jobs.async@1.0.0` background jobs). The two bundled first-party plugins are also complete working references:

   - `plugins/local.wolfepack-dev-theme/` — the minimal **L0 declarative** shape (one `plugin.json`, zero code).
   - `plugins/local.hue-alerts/` — the full-stack **L1–L3** shape (worker runtime, fenced routes, `header.status` slot pill, namespaced skill).

2. Edit `plugin.json` and keep the naming rules:
   - `id` must be `local.<slug>` while it is yours. It becomes `community.<author>.<slug>` only at promotion (Step 4).
   - Skills and commands are strictly namespaced `<plugin_id>:<name>` (e.g. `local.my-widget:greet`).
   - Declare only the contracts you use, at the versions listed in the catalog; routes you add must sit under `/api/plugins/local.my-widget/*`.
3. Restart WolfeDen. Discovery scans the bundled `plugins/` root and your user root on every boot — the plugin appears with no core changes, no registration step, no restart of anything else.

---

## Step 2 — Verify It Live (Safe-Mode + Strict CSP)

Before anything leaves your machine, prove the plugin is a good citizen:

| Check | How | Pass condition |
| --- | --- | --- |
| Registry & contributions | Boot WolfeDen; open the relevant surface (theme picker, slot location, schedule list, compute provider card) | Your plugin's contributions render; nothing else moved |
| **Safe-mode hygiene** | Relaunch with `--safe-mode` (bundled plugins only) | Boot is clean and fast; your plugin is skipped without error noise — safe-mode stays a working escape hatch even with your plugin installed |
| **Strict CSP / sandbox** | In devtools, inspect the slot iframe | `sandbox="allow-scripts"` and **no** `allow-same-origin`; strict CSP headers; your UI talks to the shell only over the `ui.bridge@1` `postMessage` channel — no `window.parent`, no `localStorage`, no same-origin shortcuts |
| Theme tokens | Toggle dark/light | Your declarative tokens resolve through both palettes; no hard-coded colors |
| Crash containment | Kill your worker process (or throw inside it) | Core stays healthy: the slot degrades to its placeholder, the pill shows the degraded state, the breaker quarantines **your** plugin only — no cascade |
| Health states | Watch the plugin's state after install, after a simulated contract break, after repeated crashes | `READY` → (break) → `NEEDS_MIGRATION` or `QUARANTINED`, each with plain-English reasons — never a dead install |

Only when every row passes does the bundle deserve to leave your machine.

---

## Step 3 — Run the 3-Gate Export Scrubber

The scrubber is mandatory before any export. It reads **strictly from Zone B**, runs three sequential security gates over every file, and only then writes the exportable bundle:

```bash
python packages/wolfeden/plugin_export.py local.my-widget --output ./my-widget-export
```

Useful flags: `--dry-run` (report without writing), `--plugins-dir DIR` (point at a different Zone B root), or the `WOLFEPACK_HOME` environment override.

| Gate | What it does | Failure behaviour |
| --- | --- | --- |
| **Gate 1 — PII / host-path / LAN-IP / email redaction** | Scrubs user home paths, private RFC1918 LAN IPs (CIDR prefix lengths kept so declarative network scopes stay visible), `*.local` / `*.lan` / `*.home.arpa` hostnames, the machine hostname, and email addresses. Every match lands in a structured scrub-diff report | Redacts and records |
| **Gate 2 — raw secret & high-entropy blocker** | Blocks any raw secret token (`sk-`, `ghp_`, `AIza`, PEM headers, `Bearer ...`, …) or high-entropy literal (≥20 chars, Shannon ≥4.5 bits/char). Only symbolic `{"$secret": "<key>"}` placeholders pass | **FAIL CLOSED** — bundle is never written; the violation report never carries the secret value |
| **Gate 3 — Zone C/D & absolute-path ban** | Blocks references to Zone C (`~/.wolfepack/local`), Zone D vaults, plugin RPC pipes/sockets, and — on the post-scrub text — any absolute local machine path outside the bundle (shebangs and system prefixes allow-listed). Symlinks/junctions escaping Zone B are rejected outright | **FAIL CLOSED** |

Outputs on PASS: a clean bundle directory + zip archive, plus `export-report.json` / `export-report.md` for sign-off. The report carries **no absolute host paths and masks Gate-1 PII — it is designed to be attached to your upstream PR** (Step 6).

Exit codes: `0` = PASS, `1` = BLOCKED by a gate, `2` = usage / Zone-B error. On failure the bundle is never written, but a value-free violation report still is — fix, re-run, repeat until PASS.

---

## Step 4 — Promote to Your Fork (Two-Remote Topology)

Upstreaming uses the classic two-remote layout, with push to upstream deliberately disabled so a stray command can never write to the public repo:

| Remote | Points at | Push? |
| --- | --- | --- |
| `upstream` | The public `dion-hagan/wolfepack` repository | **Disabled** |
| `origin` | Your fork on GitHub | Enabled |

```bash
# 1. Fork the wolfepack repo on GitHub, then clone YOUR fork:
git clone https://github.com/<your-username>/wolfepack.git
cd wolfepack

# 2. Add the public repo as a fetch-only remote:
git remote add upstream https://github.com/<upstream-owner>/wolfepack.git
git remote set-url --push upstream DISABLED

# 3. Branch from the remote main branch — never from a stale local main:
git fetch upstream
git switch -c plugin/community-<author>-<slug> upstream/main
```

Then promote the **scrubbed** bundle (from Step 3's output — never your raw working copy) into the plugins tree as a community pack:

```bash
mkdir -p plugins/community.<author>.<slug>
cp -r ./my-widget-export/bundle/. plugins/community.<author>.<slug>/
git add plugins/community.<author>.<slug>
```

The commit contains exactly one new folder and **zero tracked-core files**. That is the whole conflict story: core work can only ever touch Zone A, your PR only ever adds to Zone B, so the two can never collide. If the base branch moved while you worked, update your branch once (`git fetch upstream` + rebase) rather than carrying a stale base.

---

## Step 5 — Run the Local Checks Before You Push

The co-op contract in `.wolfepack/coop.yaml` (the T3 Public OSS Co-op maintainer opt-in defined in `docs/specs/mode1-pure-inference-relay-rfc.md` §4.3) sets the ground rules for community contributions: which issue labels are eligible (`wolfepack-ready`, `good-first-test`), forbidden paths, a `max_prs_per_day` cap, and an `emergency_stop.pause_label` that halts the flow instantly. Respect it even when working by hand — the caps and the forbidden paths are exactly why your PR stays mergeable.

Run the repo's own gates locally first (CI runs the same checks):

```bash
python scripts/check-generic-copy.py --strict     # no personal machine names, private paths, or vendor-specific claims in copy
python scripts/check-monolith-freeze.py --strict  # no growth in index.html / server.py (a plugin PR should pass trivially)
python -m pytest tests/ -q                        # full suite green
```

Then get a second pair of eyes the way the team does it: a **local read-only Reviewer Pup** on the diff (no edits, no commits, no pushes — reviewers report, they do not fix). Give it the diff and the intent, fix its must-fixes in a separate commit, and note what changed in the PR body. A plugin that never touches the monolith still gets reviewed like any other contribution: structure and runtime behaviour.

---

## Step 6 — Open the Upstream PR

Push your branch to `origin` (your fork) and open a pull request against the upstream repo's main branch:

```bash
git push -u origin plugin/community-<author>-<slug>
```

Your PR body should carry:

- **What it is:** one paragraph — what the plugin does, for whom, and which layer it reaches for (and why not a lower one).
- **Contracts & slots used:** the exact `plugin.json` contract list; any exclusive-slot claims flagged for human binding.
- **Screenshots:** desktop, tablet and phone widths for anything with a UI; say when the data is sample data.
- **`export-report.md` attached:** the scrubber's sign-off report from Step 3, showing all three gates PASS. This is the reviewer's proof that nothing from your machine left with the bundle.
- **Tests:** what you ran and the counts (Step 5).
- **Known limits:** anything you chose not to do, and why.

Because the diff is one new folder under `plugins/`, review is fast and merge is conflict-free. Once merged, your plugin graduates from `local.<slug>` (yours alone) to `community.<author>.<slug>` (everyone's) — installs are a copy into `~/.wolfepack/plugins/`, and the same 3-state health and firmware-grade update machinery from the [Plugins Overview](Plugins-Overview) governs it like any other pack. If the capability later graduates into Core itself, the PR carries a **Gate 3** maintainer decision and preflight marks older local copies `GRADUATION_PENDING` so upgrades pause cleanly rather than silently breaking user state.

---

## The Two Loops

**Loop A — Local → Upstream (this page).** A plugin starts on your machine as a `local.*` pack in Zone B. You build, verify, scrub, and promote it to a `community.*` pack in the upstream repo. Nothing about the loop requires touching Zone A, so it can run in parallel with all core development, forever.

**Loop B — Upstream → Pack (the community flows back).** The same graph works in reverse: community issues labelled `wolfepack-ready` or `good-first-test` are picked up by idle overnight agents under a time-boxed lease (a claim expires after 12 hours so no issue is ever held hostage by a stalled worker), built in isolated worktrees, reviewed, and merged back. The lease-and-dependency machinery is the git-native task graph described in [Git-Native Task Graphs & the Health Cockpit](Git-Native-Task-Graphs-and-the-Health-Cockpit); the co-op agent automation contract is specified in `docs/specs/mode1-pure-inference-relay-rfc.md`. General contribution etiquette — branch from the remote main branch, one change per PR, fill the template — lives in `docs/workflow.md`.

---

## Where to Go Next

- **Learn the machinery:** [Plugins Overview & Contract Catalog](Plugins-Overview) — zones, layers, all 19 contracts and 14 slots, the Core SQLite WAL async job runner, the 3-Gate Core-vs-Plugin decision tree, health states, and atomic updates.
- **The design story:** [The WolfeDen Plugin System](The-WolfeDen-Plugin-System-Coming-Soon) — why physical separation beats smarter merge heuristics.
- **Specs:** `docs/specs/wolfeden-plugin-system-spec.md` (architecture), `docs/specs/mode1-pure-inference-relay-rfc.md` (co-op contract), `docs/workflow.md` (git workflow).