# Day-to-Day Operations & Safety

Shipping fast with AI agents is easy. Shipping fast **for months without breaking production for thousands of live users** takes mechanical guardrails, not hopeful prompts.

This page shows how a WolfePack team operates day-to-day — from opening a PR to watching overnight alerts — and why you can step away from your desk without worrying that an agent is going to do something reckless.

---

## 1. Reviews by Risk (Independent, Read-Only Eyes)

Every PR gets reviewed by at least one **read-only Reviewer** who receives the diff and intent, **never another reviewer's notes**, and can never edit code or push commits:

| Change Risk Level | Examples | Independent Reviewers Required |
| --- | --- | --- |
| **Low** | Docs, comments, copy, unit-test-only PRs | **1** fast reviewer |
| **Standard** | Normal feature/bugfix code, agent rules & skills | **1** reviewer checking both runtime behavior & code structure |
| **High** | DB migrations/SQL, billing, sign-in/security, data deletion, CI/Docker/dependencies, large diffs | **2** independent reviewers in parallel (runtime lens + structure lens) |
| **Security-Critical** | Auth, tokens, sessions, admin/ops endpoints, service accounts | All reviews above **+ 1 dedicated top-tier Security Reviewer** whose must-fixes block the merge |

---

## 2. The Safe-to-Merge Checklist (No Shortcuts)

Even on repositories without GitHub branch protection, every Alpha and Beta verifies seven hard gates before merging — and **never** uses `--admin` or `--auto`:

1. **Base is `main`** (no un-rebased stacked PRs).
2. **Up to date with `origin/main`** (`git rev-list --count HEAD..origin/main` is `0`).
3. **Every CI check is green on that exact commit SHA** (merged via `gh pr merge --squash --match-head-commit <sha>` so a sneaky late push is impossible).
4. **Risk-appropriate independent reviews ran** and every must-fix is resolved.
5. **Migration numbers are verified free** across `origin/main` and all open PRs.
6. **Zero Human-CEO-only items inside:** secrets, DNS, billing/pricing, live-user feature switches, destructive migrations, or security/auth changes always stay open with `blocked: waiting on <owner>` until you explicitly sign off.
7. **Other affected PRs warned first** so teams don't waste CI runs rebuilding after every merge.

---

## 3. Shared Terminal & Background Task Manager

Long-running builds, full test suites (`pytest`, `cargo test`), and dev servers shouldn't freeze your chat turns.

WolfeDen's **Shared Terminal Drawer** (`/api/tasks/*`) gives both you and your agents one clean, live view of every background process:
- **Oneshots (`pytest`, builds):** Run in the background inside the project's fenced directory, stream output live over SSE to the Terminal drawer, and wake the owning agent once when done (`[Background Task Completed]`).
- **Daemons (dev servers, log watchers):** Stay alive with optional **debounced regex alerts** (`notify_on_match: "ERROR|Traceback"`) — if 50 error lines burst in two seconds, the agent gets *one* clean wake instead of 50!
- **Safe process-tree stop:** Clicking **Stop** terminates gracefully first, then cleanly reaps the whole process tree so no zombie processes linger on Windows or Linux.
- **Graceful Self-Restart (`POST /api/server/restart`):** Upgrading WolfeDen itself drains safely (refusing with `409` if active runs are in flight unless forced), spawns the updated server, and reconnects your browser automatically.

---

## 4. 24/7 Incident Watch & Absence Mode

Running a live product means alerts don't wait for business hours. WolfePack's **Incident Watch** and **Absence Mode** are built for one promise:

> *When you wake up in the morning, every alert from overnight has been identified, its root cause isolated, and its fix either merged safely or waiting cleanly on your one decision.*

```mermaid
flowchart LR
  AL["Alert Fires"] --> W["Watch Loop (10m)<br/>or Daemon Regex Match"]
  W --> R["Read-Only Responder<br/>Root Cause + Evidence + Severity"]
  R --> B["Builder Pup in Worktree<br/>Fix + Tests + PR"]
  B --> RV["Independent Risk Review"]
  RV --> M["Safe Merge + 30m Metric Watch"]
  M --> PM["Short Phone-Friendly Postmortem<br/>+ Morning Report"]
```

- **Strict Resolve Rule:** An Alpha may only resolve an alert once (1) a merged fix removes the root cause, (2) you have been notified first, (3) metrics stay clean for 30+ minutes, and (4) the alert itself has recovered.
- **Phone Remote Control:** Pair WolfeDen's **ngrok OAuth remote tunnel**, **Tier 1/2/3 delegated permissions**, and **`howl logs -f`** to monitor and steer your packs from your phone while away.
- **Never-allow floor:** Even in Absence Mode, agents can **never** delete production databases/apps/storage zones, empty backups, move money, or echo raw secret values.

---

## 5. Continuous Improvement: `/retro` & Pre-Release Benchmarks

Great teams don't just ship code — they tune their own factory:

- **Harness Engineering Retros (`/retro` + `scripts/retro-audit.py`):** After every milestone, we audit our Pup runs (speed, context peak, tool error rate, edit retries, avoided cloud spend), classify any friction into a 5-bucket taxonomy, and fix the *harness* (allowlists, brief templates, `source-index`/`codeexec`, turn budgets) so every model tier gets more reliable.
- **Dual-Tier Pre-Release Benchmark Gate (`scripts/benchmark.py` + `scripts/release.py`):** Before cutting a SemVer release tag (`stable`, `beta`, `latest`), WolfePack runs deterministic coding tasks (**Tier 1: CoderEval**) plus containerized SWE tasks (**Tier 2: FrontierHarness**) and enforces a mechanical **Standing Rule #7 live-state purity check** (zero leaked test fixtures in your live WolfeDen state).

---

Want to pop the hood and inspect the exact modules, APIs, token fencing, and concurrency primitives behind all of this? Head into **[Under the Hood: Harness Architecture](Harness-Architecture)** — or jump straight to our real engineering war stories in the **[Engineering Blog](Blog)**.
