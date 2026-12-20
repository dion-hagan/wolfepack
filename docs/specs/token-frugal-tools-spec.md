# Token-Frugal Tooling — `index` + `code_execution` PoC Spec

> Spike by 🐺 Iri (Alpha, claude pack), 2026-12-19. Source of inspiration: [maki.sh/docs/tools](https://maki.sh/docs/tools/) — 23 built-in tools.
> **Goal:** tooling that consumes **less token spend with equal or better results**. We are not adopting Maki; we are replicating its two highest-leverage ideas in our own harness.

## 1. Why these two

Of Maki's 23 tools, most are things we already have. Two are genuine gaps, and they are the two that move the token needle:

| Maki tool | Our current state | Why it matters |
| --- | --- | --- |
| `index` | **Missing.** We `Read` whole files. | `server.py` is 703 KB / ~176k tokens / 16,091 lines. Reading it to find one function is the single biggest token sink we have. |
| `code_execution` | **Missing as a discipline.** We can run Python, but nothing tells agents to batch multi-step exploration into one script. | Every intermediate file read round-trips through context. Batching keeps it out. |

Everything else on Maki's list is either already covered (`batch`, `question`, `todo_write`, `memory`, `skill`, `webfetch`, `websearch`, `list`, `glob`, `grep`, `read`, `write`, `edit`, `view_image`, `task`/`task_stop`/`task_message`) or low-leverage. See §6.

## 2. Measured receipts (this spike, on our own repo)

Both prototypes were built and run against `C:\code\wolfepack` on 2026-12-19. Numbers are `chars/4` approximations — **not** a real tokenizer — so treat them as order-of-magnitude, not exact.

### `index` — stdlib `ast` only, no new dependencies

| file | full read | compact index | saved |
| --- | --- | --- | --- |
| **`server.py` (16,091 lines)** | **175,874** | **6,740** | **96.2%** |
| `session_ops.py` (1,408 lines) | 13,448 | 635 | 95.3% |
| `permissions.py` (3,356) | 32,776 | 3,151 | 90.4% |
| `projects.py` (1,662) | 15,797 | 1,264 | 92.0% |
| `providers.py` (2,577) | 24,828 | 1,233 | 95.0% |
| `council.py` (1,002) | 9,183 | 715 | 92.2% |
| `recall.py` (530) | 5,557 | 221 | 96.0% |
| **total** | **101,589** | **7,219** | **92.9%** |

Maki claims "roughly 70–90% more efficient than reading the whole file." We measured **92.9%** across six files and **96.2%** on `server.py` alone — our worst offender at 16,091 lines — using only the stdlib `ast` module. The claim holds, and our biggest file benefits most.

### `code_execution` — one script, one result

Task: *"find every place sessions get spawned/launched and summarize."*

- Naive path: `Grep` → then `Read` chunks of `server.py` (**~176k tokens** for the whole file) to understand each hit.
- Spike path: one Python script that calls `grep()` → `index()` on only the files that matter → prints a summary. **Returned ~176 tokens to context.**

The saving is not in the tool. It is in **what never enters the context window**.

## 3. Mechanism: tools or skills?

Dion's question — and the answer decides whether we save anything at all.

**Recommendation: ship both as `script + skill`, not as MCP tools.**

Reasoning:

1. **Cross-provider reach is the whole point of WolfePack.** We already fan skills out to Claude Code, Antigravity (`~/.gemini/config/plugins/wolfepack/`) and Codex (`~/.codex/skills/`) via `scripts/sync-skills.py`. An MCP server would have to be registered separately per provider. A script + skill works everywhere we already work.
2. **We have no MCP infra today.** `~/.claude/settings.json` has `mcpServers: null`. Standing up an MCP server is a new subsystem — heavier than the problem.
3. **`code_execution` needs no new tool surface at all.** We already permit `Bash`. The delta is a *discipline* plus a tiny helper library — not a new privilege, so no new security review surface.
4. **Skills are already our idiom.** 11 skills exist; `create-skill` and `propose-skill` are the authored pattern.

The one case for MCP: first-class discoverability, so the model *prefers* `index` over `Read` without being told. That is a later optimization, not the PoC. Keep the door open — a script can be wrapped in an MCP tool later without rewriting it.

## 4. PoC 1 — `index`

**What it does:** returns a compact structural overview of a source file — imports, class/function signatures with line numbers, module docstring first line — instead of the file body.

**Design:**
- `scripts/source-index.py <path> [--lang python|go|auto]` — prints the compact index. Exit non-zero on parse failure with a clear message.
- **Python: stdlib `ast`** (proven above, zero deps). Emits `lineno: def name(args) -> ret`, `lineno: class Name(bases)` plus nested methods, top-level assignments truncated, and an `IMPORTS:` line.
- **Go / other languages: defer.** Maki uses Wasm grammars (tree-sitter). We should not take that dependency for a PoC. Ship Python-only first; `--lang go` can fall back to a regex signature extractor or simply refuse with a clear "not supported yet".
- Output must be **stable and diffable** (sorted, deterministic) so it can be cached.

**How agents learn to use it:** a skill (`skills/source-index/SKILL.md`) stating the rule — *before `Read`ing a file over ~400 lines, run `source-index.py` first; then `Read` with `offset`/`limit` only around the line numbers you need.* The skill is the token-efficient half; the script is the mechanism.

**Done when:**
- `python scripts/source-index.py packages/wolfeden/server.py` returns a usable index in well under a second.
- Parse failure on a non-Python file degrades gracefully, not with a traceback.
- Hermetic test: index a fixture file, assert expected signatures present and that output is materially smaller than the source.
- Skill authored in `<wolfepack-path>/skills/source-index/SKILL.md` (LF, no BOM) and fanned out via `scripts/sync-skills.py --check`.

## 5. PoC 2 — `code_execution`

**What it does:** gives agents a small Python module whose functions *are* our tools (`read`, `grep`, `glob`, `index`, `run`), so a multi-step exploration becomes **one script that prints one answer**. Intermediate results never touch context.

**Design:**
- `scripts/codeexec/__init__.py` — the helper library. Functions return **strings**, mirroring Maki's contract, so output is directly printable.
  - `read(path, offset=1, limit=0)` — `limit=0` means "to end of file".
  - `grep(pattern, path='.', include=None, limit=40)` — regex, glob `include`, hard result cap.
  - `glob(pattern, path='.')` — recursive.
  - `index(path)` — reuses PoC 1's extractor (single source of truth).
  - `run(cmd)` — subprocess with timeout, stdout+stderr truncated.
- **Skip/ignore lists are mandatory** (`.git`, `__pycache__`, `node_modules`, `runs/`) — our `packages/packrun/runs/` directory is full of large event logs and will otherwise dominate any walk.
- Every function truncates its own output. A helper that can return 500 KB defeats the purpose.
- **No new permissions.** Runs under the existing `Bash` allowance.

**How agents learn to use it:** a skill (`skills/code-execution/SKILL.md`) teaching the pattern — *when a question needs more than ~2 lookups, write one script that does all of them and prints only the conclusion. Do not chain tool calls that each dump file contents.*

**Done when:**
- The spike task above reproduces from a clean checkout and returns a compact answer.
- Hermetic test: `grep`/`glob`/`read` on a fixture tree return expected strings; skip-lists honoured; truncation caps enforced.
- Skill authored and fanned out like PoC 1.

## 6. What we should NOT build

Saving these is the cheaper half of the spec:

- `batch` — Claude Code already runs independent tool calls concurrently in one message.
- `question`, `todo_write`, `memory`, `skill`, `list`, `glob`, `grep`, `read`, `write`, `edit`, `view_image`, `webfetch`, `websearch` — all already present.
- `multiedit` / `edit_lines` / `insert_lines` — **worth a second look later.** `edit_lines` with its `expect` guard (refuse the edit if the start line does not match) is genuinely safer than blind string replace, and would cut mis-edits on large files. Not in the PoC.
- `task` / `task_stop` / `task_message` — we have `Agent` / `SendMessage` / `TaskStop`. Maki's `output_schema` (JSON-Schema-validated subagent results) is the one idea worth borrowing into `howl run` later.

## 7. Suggested backlog order

1. **`index` script + skill** — biggest single win, zero deps, ~1 day. Unblocks everything else.
2. **`code_execution` helper + skill** — depends on (1) for `index()`; ~1 day.
3. **Measure it.** Add a before/after token comparison to the PR body using WolfeDen's existing usage fields (`input_tokens`, `cache_read_tokens`, `cache_creation_input_tokens` in `packages/wolfeden/server.py`). The claim in §2 is a spike; the PR should carry real numbers from a real run.
4. *(Later)* `edit_lines` with `expect` guard; `output_schema` on `howl run`; MCP wrapper for `index` if discoverability matters.

## 8. Risks / known limits

- **Tokenizer approximation.** §2 uses `chars/4`. Real Anthropic tokenization differs; the ratio should hold but the absolute numbers will not.
- **Python-only `index`.** Go and other languages are out of scope for the PoC. Do not let a partial index silently return empty — fail loudly.
- **Skill compliance.** A skill is advice, not enforcement. Agents may still `Read` whole files. If adoption stalls, the escalation path is a `PreToolUse` hook that rewrites large `Read` calls — invasive, so not the PoC.
- **`runs/` blowup.** Any recursive walk must skip `packages/packrun/runs/`; those event logs are huge and would drown results.
- **Not a security review.** `code_execution` runs under the existing `Bash` permission and adds no new privilege, but if it ever grows filesystem writes or network egress beyond current `Bash` scope, it needs the section-6 security reviewer.
