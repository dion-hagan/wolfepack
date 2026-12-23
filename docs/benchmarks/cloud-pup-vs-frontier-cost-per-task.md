# Cloud Pup vs Frontier: Cost per Accepted Task (Bead `wp-oki` / `brg_17237b9892`)

A stdlib-only economics layer (`benchmarks/metr_time_horizon/cost_comparison.py`) over the
wp-ua5 METR time-horizon pilot harness (shipped at `6ebff8e`). It answers the question the
`v1.2.0` frontier-harness report raised but could not settle on a 5-task slice:

> **What does one *accepted* task actually cost** — with pass rates, rework loops,
> escalation and review supervision folded in — when the work is served by the $0 local
> Basalt cohort, the $29/mo Cloud Pup Starter entitlement, or a frontier API
> (Sonnet / Haiku)?

The headline metric is **cost per accepted task (CPT)**, never raw tok/s: a fast model
that burns tokens on work nobody accepts is expensive; a slow model that accepts more is
cheaper per delivered task. The matched benign-SE cohort is the wp-ua5 pinned manifest
(`benchmarks/metr_time_horizon/tasks_manifest.json`, 8 tasks × `vanilla`/`wolfepack` arms,
2–240 min calibrated horizons).

Hard constraints (unchanged from wp-ua5):

- **Zero paid frontier API calls.** `--quote-frontier` multiplies observed token profiles
  by `frontier_prices.yaml` rates; it never executes spend. Every run reports
  `paid_calls_executed: 0` (asserted by the test suite with `socket`/`urlopen` patched to raise).
- **Zero network** in the module, its tests and its default mode.
- **Benign SE tasks only**; **no edits to `index.html` / `server.py`** (Monolith Freeze untouched).
- **Paid frontier quote requires CEO authorization before any live API arm runs** (below).

## Files

| File | Role |
| --- | --- |
| `benchmarks/metr_time_horizon/cost_comparison.py` | CPT comparison module + CLI (reuses `pilot.py`) |
| `benchmarks/metr_time_horizon/frontier_prices.yaml` | Price table + `cloud_pup_starter:` entitlement params (CLAUDE.md §19: hand-edited YAML) |
| `tests/test_cost_per_accepted_task.py` | Hermetic pytest suite (35 tests) |
| `docs/benchmarks/cloud-pup-vs-frontier-cost-per-task.md` | This document |

## The cost-per-accepted-task formula

For every arm:

```
CPT(arm) = TotalCost(arm) / AcceptedCount(arm)

TotalCost(arm)  = cost of EVERY attempt in the cohort:
                  accepted attempts
                + failed attempts            (rework that never converged)
                + repair-loop attempts       (repair_events > 0)
                + escalation/rotation spend  (rotation_events > 0)
                + review-token supervision   (inside the attempt token profile;
                  measured as the matched vanilla/wolfepack pair overhead below)
AcceptedCount   = #{attempts: success AND grading_integrity == "verified"}
```

`tampered` and `skipped` receipts are excluded from both numerator and denominator and
counted separately (any tampered receipt makes the CLI exit 2, mirroring the pilot).
**Zero accepted tasks yields `null` (JSON) / `n/a (0 accepted)` (report)** — never `0.0`
(which would mean free work) and never `Infinity` (not RFC-8259 JSON).

### Supervision (review-token) accounting

The wolfepack arm runs every task with review/repair/rotation supervision, and the pilot's
dry-run simulator prices that supervision into the token profile via its uplift factors
(`SIM_ARM_FACTOR_IN/OUT`). The comparison makes the overhead explicit and receipt-driven —
no fabricated per-event token constants — by pairing each task's `vanilla` and `wolfepack`
receipts: `overhead = max(0, wolfepack − vanilla)` per matched pair, reported as tokens and
USD at the arm's rates. A single-arm cohort reports `matched_pairs: 0` ("not measurable").
Per-arm event totals (`review_events_total`, `repair_events_total`, `rotation_events_total`),
repair-loop attempt counts/spend, escalation rate and escalated spend ride along in every
arm's stats and in the report's supervision table.

## The four arms

| Arm | Cost model | Price source |
| --- | --- | --- |
| `local-basalt` | $0 marginal (local RTX 5090 inference) | `prices.local-basalt` (all-zero rates) |
| `cloud-pup-starter` | $29/mo **hours entitlement**, two utilization bands + metered burst | `cloud_pup_starter:` section |
| `claude-sonnet-5-6` | token-billed API quote | `prices.claude-sonnet-5-6` |
| `claude-haiku-5-5` | token-billed API quote | `prices.claude-haiku-5-5` |

`--quote-frontier` quotes **every** non-$0 model in `frontier_prices.yaml` (the YAML is the
single source of truth), so the wp-ua5 `claude-sonnet-5-5` row also appears; the four
canonical arms above are always present with the flag on. API arms use uncached input +
output rates (cache-read discounts ignored — conservative upper bound, same convention as
`pilot.py --quote-frontier`).

### Cloud Pup Starter: subscription vs incremental cash

The Starter plan is an **hours entitlement, not token billing**. Two sensitivity bands are
always reported side by side:

| Band | Included hours | Meaning |
| --- | --- | --- |
| `nominal` | 40.0 h/mo | The plan's nominal monthly entitlement ("40h/mo") |
| `utilization-0.65` | 40 × 0.65 = 26.0 h | Conservative band: only 65% of nominal hours are reliably available (queue contention, scheduling); burst accrues from the 26 h mark |

For consumed cohort hours `H`:

```
included_hours(band)          = 40 × band_factor            (1.0 nominal | 0.65 util)
amortized_entitlement_usd     = $29 × min(1, H / included_hours(band))
cash_overage_usd              = max(0, H − included_hours(band)) × $0.75/h metered burst
total_economic_cost_usd       = amortized + cash_overage
```

The two money concepts are **never collapsed**:

- `amortized_entitlement_usd` — the share of the **already-paid** subscription the cohort
  consumed. Marginal cash for this cohort: **$0** while inside the entitlement. This is the
  number that matters for "what does one more task cost me in dollars today".
- `cash_overage_usd` — the **incremental cash** beyond the entitlement (metered burst).
  Only nonzero once cohort hours pass the band's included hours.

Failed attempts burn entitlement hours too (they are inside `H`), while the denominator
counts only accepted tasks — so a low-acceptance cloud-pup cohort shows both a worse CPT
and wasted entitlement.

> **Alignment note:** `docs/strategy/cloud-pup-fleet-unit-economics.md` is referenced by
> Bead wp-oki but is not present on this branch (it lives outside this worktree's fence).
> The parameters encoded here — $29/mo, 40h/mo nominal, 65% utilization band, metered
> burst — come from the Bead spec and are centralized in `frontier_prices.yaml`
> (`cloud_pup_starter:`), so aligning with the strategy doc later is a one-file edit.
> The metered burst rate ($0.75/h) is a **modeled placeholder** ≈ 1× the plan's effective
> entitlement rate ($29/40h = $0.725/h); replace it with the verified vendor overage rate
> before quoting real spend.

## Quality-parity gate

CPT comparisons are only meaningful for work of equivalent quality. Each arm's
`quality_parity_delta_pp` is its acceptance rate minus the reference arm's (default
reference: the highest acceptance rate; override with `--quality-reference`), in percentage
points. Arms outside `±--parity-tolerance` (default 10 pp) are flagged
`quality_parity_ok: false` / `comparable: false` and get a warning: their CPT is still
reported, but it must not be read as the price of equivalent work — a low-quality arm's
accepted set is survivorship-biased toward easy tasks. The gate is why the dry-run table
below marks most arms **NO**: with the simulation horizon factors the arms genuinely do
not deliver equivalent quality at pilot scale.

## Modes

### `--dry-run` (default): the safe cohort

Runs `pilot.run_pilot` (dry-run, `local-basalt`, both matched arms) to obtain the cohort,
then replays it per cost arm. **Dry-run acceptance for non-local arms is a simulation
fixture**: each model re-draws success against its calibrated horizon lifted by a
documented factor (`MODEL_HORIZON_FACTOR`: local 1.0, Haiku 1.35, Sonnet class 1.9; the
cloud-pup arm reuses the Sonnet-class factor), with token profiles and supervision events
copied from the pilot receipts (the quote convention). Like the pilot's `SIM_*` constants,
these exercise the economics machinery — **they are not capability measurements** and must
never be quoted as measured pass rates.

Reference dry-run (seed `20261223`, 8 tasks × 2 arms = 16 receipts, all verified —
planning numbers, not billing):

| Arm | Basis | Accepted | Accept % | Total cost | $ / accepted task | Cash overage | Amortized | Parity |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `local-basalt` | observed-dry-run | 9/16 | 56.2% | $0.0000 | **$0.000000** | — | — | NO (−37.5 pp) |
| `cloud-pup-starter` · 40h | modeled-replay | 13/16 | 81.2% | $8.6280 | $0.663696 | $0.0000 | $8.6280 | NO (−12.5 pp) |
| `cloud-pup-starter` · 65% util | modeled-replay | 13/16 | 81.2% | $13.2739 | $1.021070 | $0.0000 | $13.2739 | NO (−12.5 pp) |
| `claude-haiku-5-5` | modeled-replay | 8/16 | 50.0% | $0.4242 | **$0.053026** | — | — | NO (−43.8 pp) |
| `claude-sonnet-5-5` | modeled-replay | 15/16 | 93.8% | $8.4842 | $0.565612 | — | — | yes (ref) |
| `claude-sonnet-5-6` | modeled-replay | 13/16 | 81.2% | $8.4842 | $0.652630 | — | — | NO (−12.5 pp) |

Read the Sonnet pair: `claude-sonnet-5-5` and `claude-sonnet-5-6` carry the **same token
quote** ($8.4842 — identical catalog-tier rates) but different simulated acceptance
(15 vs 13), hence different CPT. That gap *is* the bead's thesis: cost per task is not
cost per accepted task.

### `--receipts <path>`: a real $0 cohort

Analyzes real receipts (JSONL — one object per line — or the pilot's `receipts.json`
array; the wp-ua5 receipt schema is validated). Semantics differ deliberately:

- the observed arm(s) (e.g. `local-basalt`) get **observed** economics;
- frontier API arms become **capability-neutral token quotes** on the observed profiles
  (acceptance is *not* modeled without authorization — measured frontier acceptance needs
  a live cohort, which requires CEO authorization);
- the cloud-pup entitlement is modeled on the observed wall-time hours.

## Reproducibility commands

All commands run from the repo root, Python 3.11+, stdlib only.

```bash
# 1) Default safe comparison: dry-run cohort + frontier quotes, zero spend, zero network
python benchmarks/metr_time_horizon/cost_comparison.py --dry-run --quote-frontier

# 2) Machine-readable output / artifacts
python benchmarks/metr_time_horizon/cost_comparison.py --dry-run --quote-frontier --json
python benchmarks/metr_time_horizon/cost_comparison.py --dry-run --quote-frontier \
  --output-dir tests/_scratch/wp-oki-cost-comparison

# 3) Analyze a real $0 local-basalt cohort (JSONL or pilot receipts.json)
python benchmarks/metr_time_horizon/cost_comparison.py --receipts receipts.jsonl --quote-frontier

# 4) Hermetic test suite (no network, no live state, TemporaryDirectory sandboxes)
python -m pytest tests/test_cost_per_accepted_task.py tests/test_metr_time_horizon_pilot.py -q
```

Exit codes mirror the pilot: **0** success · **1** config/usage/data error · **2**
grading-integrity failure (tampered receipts excluded from all economics).

## Authorization gate (read before running live arms)

`--quote-frontier` **never spends**: it multiplies token profiles already in receipts by
`frontier_prices.yaml` rates. Running the matched cohort live on `claude-sonnet-5-6` /
`claude-haiku-5-5` (or any frontier model) requires **explicit CEO / <MANAGER_NAME>
authorization recorded on the Bead before any spend** (CLAUDE.md §2). The `local-basalt`
cohort is $0 and needs no spend authorization; the modeled cloud-pup entitlement spends
no API cash either (it prices an existing subscription).

## Confidence caveats (read before quoting any number)

- **Small sample.** The pilot manifest pins 8 tasks (< 20): every comparison carries
  `small_sample_warning: true` and the pilot's never-official-METR note. Binomial noise at
  n=16 receipts is ±12 pp at p≈0.5 — the parity gate and CPT ordering can flip on a
  re-seed. Expand to the ≥30-task stratified cohort (wp-ua5 design) before deciding spend.
- **Dry-run acceptance is simulated.** See *Modes* above; only `--receipts` from a live
  $0 cohort (or an authorized frontier cohort) measures capability.
- **Quotes are conservative upper bounds.** Uncached input prices; real spend with prompt
  caching lands lower (the v1.2.0 frontier run sustained 93.8% cache hits).
- **Entitlement amortization assumes the cohort is the month.** `amortized_entitlement_usd`
  prorates the $29 by consumed-hours share; a fleet running many cohorts per month spreads
  the subscription thinner than this single-cohort view shows.
- **Modeled prices.** `claude-sonnet-5-6` is priced at the Sonnet 5.5 catalog tier (no 5.6
  row exists in the WolfeDen catalog yet) and the metered burst rate is a placeholder —
  both carry verification-date notes in `frontier_prices.yaml`; re-verify before spend.

## Relation to the v1.2.0 frontier-harness report

The `v1.2.0` 5-task slice reported avg cost/task `$1.087` vs `$1.031` for the hybrid
local-first→frontier-escalation counterfactual, and cost per *passing* task `$1.3586`.
This tool generalizes that accounting to the 8-task matched manifest with the full
rework/escalation/review decomposition, the Starter entitlement split, and the parity
gate — the framework that decides *when* escalation to a paid arm is worth its CPT.

## Verification status (wp-oki authoring, 2026-12-23)

- `python -m pytest tests/test_cost_per_accepted_task.py tests/test_metr_time_horizon_pilot.py -q`
  → **69 passed, 2 subtests passed** (35 new CPT tests + the 34-test wp-ua5 suite unchanged;
  hermetic; ~9 s).
- `python benchmarks/metr_time_horizon/cost_comparison.py --dry-run --quote-frontier`
  → exit **0**; 16 verified receipts, `paid_calls_executed: 0`, reference table above reproduced.
- `frontier_prices.yaml` extension keeps the wp-ua5 loader green (`load_prices` +
  `parse_simple_yaml`; `cloud_pup_starter:` is a sibling section the pilot ignores).

## Known limits

- Frontier acceptance in `--receipts` mode is capability-neutral by design; a real
  CPT comparison needs an authorized live frontier cohort (ops Bead).
- The parity gate uses acceptance rate as the only quality proxy available in the receipt
  schema (graded pass/fail); partial-credit quality signals (e.g. hidden-test fractions)
  would need a receipt-schema extension.
- Cloud-pup hours are cohort wall-time; a live fleet meter (queue + retry time) would
  replace it for production entitlement accounting.