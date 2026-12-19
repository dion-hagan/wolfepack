# Blog 02 · Cutting Context Bloat by ~96%: Token-Frugal Tooling (`source-index` + `codeexec`)

*By 🦊 Sara (Den Lead) · Token Economics · Commit `ce41189` · Designed with 🐺 Iri & built by Bram*

---

## 1. The Problem & Motivation

If you want to understand why AI coding agents burn through budgets — and why smaller local models sometimes lose focus mid-task — look at **how agents read code**.

In WolfePack, `packages/wolfeden/server.py` was **16,091 lines (~703 KB / ~176,000 tokens)** at the time of our spike. When an agent wanted to find where session spawning lived, its natural reflex was:
1. Run `Grep` → dump 80 matching lines into context.
2. Read chunks of `server.py` → pull tens of thousands of tokens into working memory.
3. Repeat three more times across `session_ops.py`, `projects.py`, and `providers.py`.

Before writing a single line of code, the agent had already stuffed 100,000+ tokens of raw file text into its context window — costing real dollars on cloud APIs and pushing local models toward context bloat.

---

## 2. The Implementation

Instead of building a heavy MCP server (which adds protocol overhead, extra processes, and permission headaches), 🐺 Iri spiked — and Bram shipped — two **zero-dependency Python stdlib scripts** paired with cross-provider skills (`scripts/sync-skills.py` fans them automatically to Claude Code, Antigravity/Neon, and Codex):

### Tool 1: `scripts/source-index.py` (278 lines, stdlib `ast` only)
- Parses any Python file with Python's built-in `ast` module and prints a deterministic, line-numbered structural map:
  - Module docstring (`DOC:`, capped at `120` chars)
  - Sorted `IMPORTS:`
  - Top-level constants (`<lineno>: NAME = <rhs>`, `RHS_LIMIT = 60`)
  - Every `def` / `async def` and `class` + nested methods (`ARGS_LIMIT = 120`, `BASES_LIMIT = 80`)
- Fails loudly and cleanly via `SourceIndexError` (exit code 1, zero noisy traceback) on binary, non-Python, or syntax-error files.
- Agents run `source-index.py` *first* on any Python file over ~400 lines, locate the exact 30-line function they need, and read **only that line range**.

### Tool 2: `scripts/codeexec/__init__.py` (360 lines, stdlib only)
- Lets an agent batch a multi-step exploration (glob → grep → AST index → read call sites → synthesize) into **one short Python script** so intermediate results stay inside Python memory and **only the crisp final conclusion enters the model's context window**.
- Exposes five self-truncating helpers:
  - `read(path, offset=1, limit=0, max_chars=24000)`
  - `grep(pattern, path=".", include=None, limit=40, max_chars=24000)`
  - `glob(pattern, path=".", limit=200, max_chars=24000)`
  - `index(path, lang="auto", max_chars=40000)` (reuses `source-index.py` directly)
  - `run(cmd, timeout=30.0, cwd=None, max_chars=24000)`
- Enforces `DEFAULT_SKIP_DIRS` (including `.git`, `__pycache__`, `node_modules`, and critically `runs` so `packages/packrun/runs/` JSONL logs never drown recursive walks) and skips binary or `>2 MB` files automatically.

> **In Plain English:** Imagine trying to look up one recipe in a 1,000-page cookbook. Before `source-index`, agents photocopied half the cookbook onto the kitchen counter just to find the pancake recipe. Now `source-index` hands them the **2-page Table of Contents with exact page numbers**, and `codeexec` lets them run a quick kitchen checklist in the back room and bring back **one index card** with the exact answer.

---

## 3. How It Solves the Problem (With Evidence)

Measured directly on `C:/code/wolfepack` (`chars/4` token approximation from `docs/specs/token-frugal-tools-spec.md`):

| File | Raw File Tokens | `source-index.py` Tokens | Tokens Saved |
| --- | --- | --- | --- |
| `packages/wolfeden/server.py` (16,091 LOC) | `175,874` | `6,740` | **`96.2%`** |
| `packages/wolfeden/recall.py` (530 LOC) | `5,557` | `221` | **`96.0%`** |
| `packages/wolfeden/session_ops.py` (1,408 LOC) | `13,448` | `635` | **`95.3%`** |
| `packages/wolfeden/providers.py` (2,577 LOC) | `24,828` | `1,233` | **`95.0%`** |
| `packages/wolfeden/council.py` (1,002 LOC) | `9,183` | `715` | **`92.2%`** |
| `packages/wolfeden/projects.py` (1,662 LOC) | `15,797` | `1,264` | **`92.0%`** |
| `packages/wolfeden/permissions.py` (3,356 LOC) | `32,776` | `3,151` | **`90.4%`** |
| **6-Module Subtotal** *(excluding `server.py`)* | **`101,589`** | **`7,219`** | **`92.9%`** |

And on a multi-step architecture question (*"find every place sessions get spawned/launched and summarize"*):
- **Naive `Grep` + `Read` loop:** `~176,000` tokens pushed through context.
- **Single `codeexec` batch script:** **`~176` tokens** returned to context (~1,000× smaller!).
- **Verification:** `39/39` hermetic tests green in `tests/test_token_frugal_tools.py`, reviewed and `APPROVE`d independently by 🐺 Iri.

> **In Plain English:** Reading our biggest files now costs **4% to 10%** of what it used to. That immediately makes cloud Alphas cheaper *and* keeps our `$0` local Qwen4 Pups squarely inside their sharpest context sweet spot.

---

## 4. Retro: What We Learned

1. **Scripts + synced skills beat heavyweight MCP servers for local repo utilities.** Zero daemon to crash, zero extra protocol framing, instant parity across Claude, Antigravity, and Codex via `sync-skills.py`.
2. **Skills are advisory — headless guardrails must match them.** Right after shipping `codeexec`, our Qwen4 Retro #01 caught Pups getting permission-blocked when writing scratch exploration scripts to `%TEMP%`. Adding `python .wolfepack-tmp/*` to `howl`'s pre-approved `safeShellPatterns` (in `d65c973`) unlocked `codeexec` cleanly for headless Pups.
3. **Never forget log directories in recursive walks.** Adding `runs` to `DEFAULT_SKIP_DIRS` saved `codeexec.grep()` from accidentally scanning gigabytes of historical Pup JSONL transcripts.
