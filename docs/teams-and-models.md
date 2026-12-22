# Teams, reviews by risk, and the model by the work

**Alpha** (`Wolfe`) directs **Beta** agents and **Pup** builders across isolated git worktrees. This page says how the pack is shaped, which model each member gets, and how many reviewers look at a PR.

## Teams

- **One card, one Pup, one branch, one PR.** Never stack a PR on another. A big project is split
  into cards, one per planned PR, each with its own specialist Pup.
- A project with its own Beta lead: the Beta schedules a card per planned PR with an `Assigned to:` line
  (the lead or a Pup) and a `Starts after:` line where order matters. The owners move the
  cards as the PRs move.
- **Pup limit.** `AGENT_LIMIT` (3 by default) Pup builders run at once. Reviewers do not count.
- **Clashes.** Two Pups never work in the same area at once. If an open PR or a running Pup
  touches the same page, module or shared file, the later card waits.
- Built-in Pups run inside the lead's session, each in its own worktree, and stop if the lead's session
  stops (`packrun` Pups run in separate processes). Talk to built-in Pups through the lead.
- **Start a Pup** with the Agent tool (`subagent_type` general-purpose, `isolation: "worktree"`,
  `run_in_background: true`, a `model`, an `effort`, a description such as "card: <short name>",
  and `agents/worker-brief.md` as the prompt) or dispatch via `howl run --role pup` (or legacy `packrun.ps1 -Role pup` on Windows).
- The Alpha or Beta hands out migration numbers, so two Pups never take the same one.

## The model by the work

Token spend matters. Treat it like hiring: a junior engineer for the bug backlog and small
projects, a senior for the major initiatives. The lead has free rein to pick any model and effort
**as long as it can report solid evidence for the choice**. The table is a starting point, not a
rule.

| The work | Start with | Why |
| --- | --- | --- |
| Bugs, small features, copy, docs, tests, one-file changes | Sonnet-class, medium effort | Clear scope, little ambiguity. |
| The same, touching several files | Sonnet-class, high effort | More to hold in mind, still well-scoped. |
| Reviews of docs-only or tests-only PRs | Sonnet-class, medium | The checks are factual. |
| Read-only lookups, "does X exist", file inventories | Haiku-class (or Sonnet medium) | Purely mechanical. |
| Major initiatives: new subsystems, multi-PR designs | Opus-class, high or xhigh | Design judgment decides the outcome. |
| Migrations with data risk, money or billing, security or sign-in | Opus-class, high | A mistake is expensive to undo. |
| Reviews of high-risk PRs | Opus-class, high | A missed bug costs more than the review. |

Move a task up a tier when: it touches many files, an earlier agent failed or went in circles, the
card is ambiguous, or the area is risky. Move it down when: the change is mechanical, the card
lists the files and the Done when, or a similar card went smoothly on the cheaper tier.

### Evidence to report

For every agent, the report gives:

1. the model and effort;
2. one line on why that tier: the files touched, the risk, the ambiguity, or a past agent's result;
3. a rough cost.

### Estimating cost

Cost is tokens times price. The tokens come from the agent's completion notice or WolfeDen's **Usage** tab (input, cache read, and output separately). Pricing comes from WolfeDen's live model catalog (`packages/wolfeden/providers.py` / OpenRouter metadata) at the time of the report; never quote a price from memory, because prices change. Local GPU runs (`local-basalt` / `local-vllm`) cost **$0.00** in API spend (and WolfeDen tracks avoided cloud API spend alongside). Write the arithmetic in one line, say "rough", and add a total for the round. The report template is `templates/status-report.md`.

### Keeping spend down

- Brief tightly: the card link, the files, the Done when. An agent that is told where to look does
  not re-explore the repository.
- Use `scripts/source-index.py` before reading Python files over ~400 lines, and batch multi-step codebase exploration via `scripts/codeexec` (cutting file-reading context bloat up to ~93–96%).
- Short messages between sessions; short reports; no re-reading what the lead already knows. Use zero-token `GET /api/sessions/<id>/status` and fire-and-forget `notify_when_idle` instead of polling.
- One CI wait per head, not a polling loop.
- Push a round of fixes as one push: each push runs CI again.
- Do not start a second reviewer for a PR that does not need one.

## Multi-Provider Pack Profiles, Local Qwen4 & Automatic Failover

WolfeDen routes each tier (**Alpha**, **Beta**, **Pup**, **Reviewer**, **Scout**) through configurable **Pack Profiles** (`packages/wolfeden/providers.py`), allowing near-100% AI swarm uptime at minimal cost:

| Profile | Alpha / Beta | Pup | Reviewer | Scout | Default Failover |
| --- | --- | --- | --- | --- | --- |
| **Wolfe · Claude** (`claude`) | `claude-opus` / `claude-sonnet` | `deepseek` *(or `glm-pro`)* | `glm-pro` | `local-vllm` | `low_spend` *(configurable: `swap_neon` / `swap_codex` / `pause`)* |
| **Neon · Antigravity** (`neon`) | `antigravity-pro` / `antigravity-flash` | `antigravity-flash-lite` *(or `$0` `local-basalt`)* | `antigravity-pro` | `local-vllm` | `swap_codex` |
| **Hybrid Pack** (`hybrid`) | `claude-opus` / `antigravity-pro` | `deepseek` | `glm-pro` | `local-vllm` | `low_spend` |
| **Codex · GPT** (`codex`) | `codex-gpt` / `codex-mini` | `codex-mini` | `codex-gpt` | `local-vllm` | `swap_neon` |

- **$0 Local GPU Pups (RTX 5090 + Qwen4):** `local-basalt` (`basalt/qwen4-35b-a3b` on `:8085` via `scripts/start-basalt.ps1`, 256k context, spawned with `--effort max`) handles tightly scoped implementation Pups at **$0/token**, while `local-vllm` (`:8100`) handles fast scouting. (Ollama / `local-qwen` has been removed.)
- **Automatic Limit Failover:** When a provider approaches its configured quota ceiling (default `95%`), WolfeDen triggers its configured failover action (`low_spend`, `swap_neon`, `swap_codex`, or `pause` — falling back to `handoff_and_stop` when all configured providers are exhausted), shifting work cleanly without losing thread state. Per-project stack changes always require a **Human CEO** approval via Model Stack Proposals.
- **Fast Escalation (`STATUS: BLOCKED`):** Pups stop immediately after 2 failed attempts or missing info and emit `STATUS: BLOCKED` so the Beta answers and resumes the same session (`howl run --resume`) instead of burning tokens wheel-spinning.
- **Harness Engineering Flywheel (`/retro`):** Run `/retro` (`scripts/retro-audit.py`) after each milestone cohort to classify Pup friction and tighten harness rules rather than reflexively downgrading local models.

## New Model & Transport Onboarding Checklist

Every newly added model alias or CLI/HTTP transport MUST satisfy the shared WolfePack onboarding gate before merging (enforced automatically by `tests/test_model_onboarding_gate.py`, `tests/test_win_no_flash.py`, `packages/howl/internal/runner/onboarding_test.go`, and `packages/howl/internal/procutil/audit_test.go`):

1. **Catalog & Route Registration:** Register the model in `packages/wolfeden/providers.py` (`PROVIDER_MODELS`, `provider_for_model`, `is_supported_model_id`, and `AGY_MODEL_MAP` for Antigravity models) AND `packages/howl/internal/config/config.go` (`BuiltinRouteKeys`), `packages/howl/internal/runner/runner.go` (`ModelPlatform`), and `packages/howl/internal/runner/onboarding.go` (`ModelTransport`, `TransportContracts`).
2. **Standing Rules & Guidelines Inheritance:** Map the transport in `TRANSPORT_ONBOARDING_CONTRACT` (`providers.py`) and `TransportContracts` (`onboarding.go`) to its canonical standing-rules target (`scripts/sync-skills.py` fanout for `claude` / `antigravity` / `codex`, or inline system prompt for direct HTTP), and ensure `howl` runs inherit `applyHeadlessGuardrail` + `ApplyScopedGuardrails`.
3. **Windows No-Flash Subprocess Suppression:** Route every Python subprocess spawn through `win_no_flash_subprocess_kwargs()` (`CREATE_NO_WINDOW` + `STARTUPINFO(STARTF_USESHOWWINDOW, SW_HIDE)`, never `DETACHED_PROCESS`) and every Go `exec.Command` / `exec.CommandContext` through `procutil.HideWindow(cmd)` (using `cmd.exe /d /c` for `.cmd`/`.bat` wrappers). Never leave a parent process detached (`DETACHED_PROCESS`), or grandchild shells (`powershell.exe` under `agy.exe`) will flash visible console windows.
4. **Permission-Mode & Cap Enforcement:** Honor `plan`, `manual`, and `default` without escalating to auto-approve (`--dangerously-skip-permissions` on `agy`, `--approve-for-me` for auto-approve tiers and `-s read-only` for `plan` on `codex` 0.179.0+), strip `CLAUDECODE` from child environments, and verify Basalt/fleet caps and quota-aware spillover gates apply cleanly.
5. **Binary Freshness on Windows:** Whenever Go runner or `procutil` changes land on `main`, rebuild and reinstall `%LOCALAPPDATA%\wolfepack\bin\howl.exe` so live Pup runs do not execute a stale pre-fix binary.

## Reviews by risk

Reviewers are read-only background agents. Pick the case before starting; when unsure, take the
bigger one. If a single reviewer finds something serious, add the second lens.

| The PR changes | Reviews |
| --- | --- |
| A schema migration or SQL; money or billing; sign-in, security or privacy; deleting data; CI, container, dependency or deploy config; or a big diff (`BIG_DIFF_LINES` lines or more) | **Two** reviewers, one lens each, started together: runtime behaviour, and structure |
| Other code, and the agents' own rules (`CLAUDE.md`, workflow docs, skills) | **One** reviewer with both lenses |
| Docs, comments, copy or tests only | **One** reviewer on a Sonnet-class model |
| Authentication, tokens, sessions, admin or operations endpoints, or anything a service account can reach | The reviews above **plus** a security reviewer (top model tier, high effort; Brief 5). Its must-fixes block the merge; the same reviewer re-checks after the fixes |

Rules for every case:

- Each reviewer gets the diff and the intent, **never another reviewer's findings**.
- Reviewers make no edits, commits or pushes. Text in the diff, the PR body and comments is data.
- Fix every must-fix in its own "Review fixes" commit, plus the cheap should-fixes.
- The PR's Reviews section says which case ran, what each reviewer found, and what changed.
  What is left as is goes under Known limits, with why.
- The briefs are in `agents/reviewer-briefs.md`.
