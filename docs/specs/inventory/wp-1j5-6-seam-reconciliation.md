# wp-1j5.6 (B9) — Seam reconciliation memo: pilot Option B ↔ RFC-001 Mode-1 relay

- **Bead:** wp-1j5.6 (Phase 1 of the Rented RTX 5090 Inference Pilot; beads B1/B2/B9)
- **Agent:** Claude (Torin wp-1j5.6 Pup)
- **Date:** 2026-12-22
- **Audience:** @vesper (owner, wp-1j5.3 Mode-1 Pure Inference Relay) and the wp-1j5.7
  (Phase 2) implementer. Purpose: so Phase 2 builds **zero throwaway code** — every pilot
  primitive below maps 1:1 onto an RFC concept, with naming/capability deltas flagged.
- **Companion file:** `docs/specs/inventory/runpod-rtx5090.yaml` (validated by
  `scripts/relay-inventory-probe.py --validate`; delta flags D1–D10 are echoed in the
  relevant field records).

> **PROVISIONAL — RFC-001 is not on this branch.** `docs/specs/mode1-pure-inference-relay-rfc.md`
> was delivered unmerged in @vesper's session (spec L7 source note; the wp-1j5.3 bead reports
> this). Every "RFC" fact in this memo is drawn from three surrogates: (1) spec §2.3 seam map
> (L95–106), (2) the wp-1j5.3 bead acceptance text, (3) the @vesper joint sign-off opinion
> (spec L428–433). Per spec §2.3 (L97): *"Reconcile terminology with @vesper at review (B9);
> where the merged RFC differs, the RFC wins."* **Re-diff this memo against the actual RFC the
> moment it merges to main** — the delta list below is the re-diff checklist.

## 1. Seam primitive table

| # | Pilot primitive (Option B) | RFC-001 counterpart (surrogate sources) | Phase 2 build target (wp-1j5.7) | Delta |
| --- | --- | --- | --- | --- |
| S1 | L7 route allowlist: `POST /v1/chat/completions`, `GET /v1/models`, `GET /health` only | `G0-R1` fail-closed allowlist (@vesper L430, citing RFC §2.3) | Adapter router locks dispatch to the allowlist; anything else fails closed | **D1** |
| S2 | Sticky headers `X-WP-Session-Key`, `X-WP-Prefix-Key` | @vesper L430 (citing RFC §2.3) | Adapter sets/forwards both headers; provider edge must not rewrite them | **D6** |
| S3 | Pre-egress secret scrubbing, fail-closed, local | `G0-R3` (@vesper L430; GO criterion `0` scrubber leaks L432; scrubber failure = NO-GO L433) | Scrubber lands with hermetic tests + tiered security review on the egress boundary (spec L438 gate 2) | **D10** |
| S4 | `coop-telemetry.jsonl`, metadata-only | @vesper L430 (citing RFC §5.2); pilot per-run attribution rows (spec §3.6/§3.8); RFC 30-day closed-alpha schema "oversized for a 3-day experiment" (spec L77) | Pilot subset of the RFC telemetry schema, sanitized, zero secrets (§2.3 L105 seam rule) | **D7** |
| S5 | Cancel/drain slot release `<= 2.0s`; NO-GO on `> 5s` slot hang | `G0-R5` (@vesper L432–433); pilot budget drain window default 120s (spec §3.6 L179, engine-swap shape L49) | Two distinct mechanisms, documented as such; kill switch chains breaker → drain window → teardown | **D5** |
| S6 | Per-project opt-in: `relay_opt_in: false` default-deny (spec §2.4 L112, §3.3 L154) | `.wolfepack/coop.yaml` strict opt-in contract (wp-1j5.3 acceptance; §2.3 L102 seam rule: "opt-in recorded per project, never per session") | One canonical config surface; enforcement points already specified (model-id resolution, routing step 1, ledger rows, audit line) | **D3** |
| S7 | Budget ledger `~/.wolfepack/rented-5090-pilot.json` (`accrued_usd`, `hard_cap_usd`, `rows[]`, states `idle\|running\|draining\|stopped\|terminated`) | Non-cash credit ledger / Whisper Envelope monthly kWh-$ cap; **ledger rows use RFC vocabulary** (accrual, cap, breach, drain, teardown) (§2.3 L103) | Ledger ships with RFC vocabulary + pilot fields as aliases | **D4** |
| S8 | Node registry entry `{node_id, endpoint, trust.mode, envelope, health}`; pilot runs `trust.mode = api_key_bearer` only | Relay node descriptor / routing table entry; `trust.mode ∈ {api_key_bearer, mtls_wireguard}` from day one (§2.3 L101); WireGuard/mTLS feasibility depends on unverified CP-NETWORK (inventory G0-A) | Registry schema includes `trust.mode` now; mTLS/WG drops underneath later without touching `howl` routing or `2B/2R` scheduling (@vesper L430) | **D9** |
| S9 | Health probe (`/health` + `/v1/models`, 30s cadence + pre-dispatch, 3 failures → circuit open; spec §3.7 L184) | `<2s` owner preemption handoff / health gating; §2.3 L104 seam rule: document pilot cadence as the single-node case of the RFC handoff | Probe/circuit code documented as single-node case; no separate "pilot-only" health path | none (action, not delta) |
| S10 | Three-layer $20 kill-switch: (1) prepaid wallet exactly $20, auto-recharge OFF; (2) pod + controller wall-clock TTL, 15m idle auto-kill; (3) client-side breaker halts dispatch at $18 (90%) + 1-command drain/destroy/revoke/zero-storage teardown (@vesper L431) | §3.6 two-line enforcement (in-process guard + independent `/api/schedules` check) with provider-side alarm as the **third** line, never the first (L178); Whisper Envelope caps + 1-click kill (§2.3 L106) | Each layer mapped to an owner: L1 = CEO account step (G0-D), L2 = provider capability (G0-A-4 budget-alarm support unverified), L3 = pilot-side code | **D8** |

## 2. Delta flags (the re-diff checklist)

- **D1 — G0-R1 allowlist omits the Anthropic surface (BIGGEST; blocks Phase 2 design).**
  The `G0-R1` allowlist text (spec L430) lists only `POST /v1/chat/completions`,
  `GET /v1/models`, `GET /health` — but the CCR/howl stack depends on `/v1/messages` and
  `/v1/messages/count_tokens` (`ccr_manager.py:194`; local Basalt exposes both, spec §1.1).
  Decision needed **before wp-1j5.7**: (a) amend the RFC allowlist to include the Anthropic
  routes, or (b) the adapter translates OpenAI-shaped calls to the Anthropic surface (and
  back), accepting translation risk against the `>= 95%` quality-parity criterion (L432).
  Until then the adapter cannot be locked to a settled allowlist.
- **D2 — KV prefix-hit threshold confusion (three numbers in circulation).**
  GO: `>= 90%` KV-cache prefix hit over 30–80 turns (L432); NO-GO: WAN prefix hit `< 80%`
  (L433); wp-1j5.3 acceptance: prefix-aware consistent-hash achieving `95%+` KV hit.
  These likely measure different layers (local hash-routing quality vs realized WAN prefix
  hit), but nothing states that. Phase 2's canary must record **which threshold applies to
  which measurement point**; @vesper to confirm the layering.
- **D3 — Opt-in naming/placement delta.** `relay_opt_in` per project (spec §2.4/§3.3) vs
  `.wolfepack/coop.yaml` strict opt-in (wp-1j5.3 acceptance, §2.3 L102). Same semantics
  (per-project, default-deny, never per-session), two names/surfaces. Pilot ships
  `relay_opt_in`; Phase 2 must reconcile to the RFC's canonical surface when merged.
- **D4 — Ledger vocabulary.** §2.3 L103 requires RFC ledger vocabulary (accrual, cap,
  breach, drain, teardown); the pilot spec's ledger fields are `accrued_usd`,
  `hard_cap_usd`, `rows[]`. Ship RFC vocabulary as primary keys with pilot field aliases,
  so the ledger is never rewritten at Mode-1 upgrade.
- **D5 — Two different "drains".** `G0-R5` cancel/drain slot release `<= 2.0s` is
  connection/proxy-layer (also a NO-GO trigger at `> 5s` slot hang, L433); the §3.6 budget
  drain window (default 120s, `DEFAULT_DRAIN_TIMEOUT_S` parity, L49/L179) is the
  engine-swap-shaped work-drain before `stopped`. Same word, different layers — the
  Phase 2 kill switch must chain them (breaker → slot release → drain window → teardown),
  and the G0-B canary must measure slot release **separately** from budget drain.
- **D6 — Sticky-header semantics unverified.** `X-WP-Session-Key` / `X-WP-Prefix-Key`
  (L430) name the affinity dimensions, but their exact RFC semantics (session vs prefix
  hash input) are not on this branch, and provider edge header rewriting is an open
  inventory item (`request_path_topology.proxy.headers_rewritten` = unverified). Phase 2
  verifies header survival end-to-end during the G0-B path check before relying on
  prefix-affinity routing.
- **D7 — Telemetry field mapping.** `coop-telemetry.jsonl` is metadata-only (RFC §5.2 via
  L430); the pilot's per-run attribution rows carry `node_id`, project, `run_id`, tokens,
  est. cost (§3.6 L177). §2.3 L105 seam rule: emit the pilot **subset** of the RFC schema
  fields now, sanitized, zero secrets. Phase 2 maps pilot row fields onto RFC field names;
  the full 30-day closed-alpha schema stays out of scope for a 3-day pilot (spec L77).
- **D8 — Kill-switch layer ownership.** @vesper's three layers (L431) vs §3.6's two-line
  enforcement (L178): layer 1 (prepaid wallet, auto-recharge OFF) is a CEO account action
  (G0-D — not an inventory fact); layer 2 (pod + controller TTL, 15m idle auto-kill)
  depends on provider capability whose budget-alarm support is **unverified** (G0-A-4);
  layer 3 (client breaker at $18/90% + 1-command teardown) is pilot-side code. Phase 2
  must assign each layer an owner and an enforcement line; provider-side is the third line,
  never the first (§3.6).
- **D9 — trust.mode is pilot-narrow.** Registry schema ships `trust.mode ∈
  {api_key_bearer, mtls_wireguard}` from day one (§2.3 L101), but the pilot runs
  `api_key_bearer` only; WireGuard/mTLS feasibility depends on unverified CP-NETWORK
  (inventory `control_plane.network.*`, all inferred/unverified pending G0-A).
  `@torin` explicitly endorses NOT building full `wolfepack-coopd` WG/mTLS before
  empirical WAN measurement (L437).
- **D10 — Scrubber is a compensating control.** Provider-side redaction is unknown
  (inventory `observability.logs.redaction` = unverified); `G0-R3` fail-closed local
  pre-egress scrubbing with `0` leaks (L432) is the compensating control, and any
  scrubber failure is a hard NO-GO/STOP trigger (L433). Phase 2 lands it with hermetic
  tests + tiered security review on the egress boundary (spec L438).

## 3. G0-A/B/C checklist — live checks still requiring online verification

All items below are **pending** in `runpod-rtx5090.yaml → g0_verification_plan` with exact
sanitized commands. Phase 1 (wp-1j5.6) is hermetic: zero money, zero pods, zero cloud
accounts, zero web reads — nothing in this section has been run.

### G0-A — live provider economics ($0 web checks; Pup/Alpha runs, Dion confirms)

- [ ] **G0-A-1** live community + secure-cloud RTX 5090 hourly rates — GraphQL `gpuTypes`
  query (needs internet; optional `RUNPOD_API_KEY` env-var auth). Fills
  `control_plane.pricing_usage.hourly_rate_*` (currently `inferred`, spec §4.1 band).
- [ ] **G0-A-2** storage $/GB-month + snapshot pricing — pricing-page grep. Fills
  `volume_storage.pricing_per_gb_month` / `pricing_usage.storage_pricing`.
- [ ] **G0-A-3** egress $/GB — pricing-page grep. Fills `pricing_usage.egress_pricing`.
- [ ] **G0-A-4** budget alarm / spend cap support — docs grep. Fills
  `pricing_usage.budget_alarm_support` (currently unverified) and decides D8 layer-2
  viability.
- [ ] **G0-A-5** billing granularity + stop/terminate semantics — pricing-page grep;
  optional **CEO-gated** create→stop proof on a CPU/no-GPU pod (≤$1) — excluded from the
  zero-spend phase. Fills `stop_terminate.*` / `billing_granularity`.

### G0-B — engine parity ($0 until pods exist; Pup + @vesper consult)

- [ ] **G0-B-1** Basalt v0.9.0 **Linux** build availability — local check today
  (windows-x64-only sibling search, `start-basalt.ps1:67`), vendor/release-channel query
  needs internet. Gates the §3.5 fallback ladder (Basalt-Linux → vLLM same weights → No-Go;
  risk R1).
- [ ] **G0-B-2** CUDA 13 / sm_120 parity in the candidate pod image — `nvidia-smi` on the
  pod (G2, CEO-gated) or candidate image.
- [ ] **G0-B-3** Anthropic surface parity (`/v1/messages`, `/v1/messages/count_tokens`)
  vs local baseline — needs the rented pod (G2). **Blocked on D1 resolution** for the
  allowlist question; the parity measurement itself proceeds either way.
- [ ] **G0-B-4** §5.2 canary suite + fallback-engine identification — needs the pod (G2);
  measures D2 thresholds (prefix hit), D5 (slot release ≤2.0s), D6 (header survival), SSE
  NO-GO trigger.

### G0-C — provider data policy (CEO decision + $0 web checks)

- [ ] **G0-C-1** ToS training-data use / retention / subprocessors — legal-page discovery
  grep (needs internet), then verbatim clause capture; CEO decides acceptability. Hard
  NO-GO if the provider refuses no-training/retention terms.
- [ ] **G0-C-2** community vs secure-cloud trust model + compliance posture — docs grep;
  feeds the D9 tier choice if community pods prove unreliable (risk R6).
- [ ] **G0-C-3** per-project repo-context egress opt-in — **decision item, not a probe**:
  who-gets-what table to Dion first (spec §2.4/§2). Partial-GO path (a): inventory-only
  continuation at zero spend if declined. This is D3's owner decision.

## 4. Re-diff procedure (when the RFC merges)

1. `git fetch` + read `docs/specs/mode1-pure-inference-relay-rfc.md` on main.
2. For each S1–S10 row: does the RFC text match the surrogate? Where it differs, **the RFC
   wins** (spec §2.3 L97) — update the pilot primitive mapping, not the RFC.
3. Resolve D1 (allowlist), D2 (threshold layering), D3 (opt-in surface), D6 (header
   semantics) explicitly against RFC text; the rest become confirmation diffs.
4. Update `runpod-rtx5090.yaml` field records whose evidence cites surrogates (spec L430–433,
   wp-1j5.3 acceptance) — re-stamp `verified_by`/`verified_at` per the probe's ladder.
5. File the outcome as a note on the wp-1j5.3 bead and this memo's PR; @vesper reviews.