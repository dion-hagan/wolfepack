# WolfeDen Mobile Companion — TestFlight & App Store Readiness Playbook

> **Bead:** `wp-kzl.5` (M4 — TestFlight / App Store readiness) · **Epic:** `wp-kzl`
> **Milestone:** M4 of `brg_ce041f3d55` · **Depends on:** M3 companion (`wp-kzl.4`), M1/M2 desktop shells
> **Last updated:** 2026-12-30 · **Status:** release-readiness playbook — zero paid accounts,
> zero committed secrets, zero production edits. Every spend gate below is filed as an `ops`
> bead and decided by the project owner (<MANAGER_NAME>), never by an agent.
> **Sources:** `docs/specs/desktop-packaging-and-mobile-companion-rfc.md` (§4.2, §4.6, §5.4, §6.3, §7.1-D),
> `docs/specs/mobile-companion-m3-ux-and-relay.md`, `docs/incident-response.md`,
> `packages/mobile/PrivacyInfo.xcprivacy`, `docs/mobile/privacy-policy.md`.

---

## 1. Purpose & scope

This playbook is the single runnable record for taking the WolfeDen Mobile Companion from a
built Xcode archive to a public App Store release, and for operating it safely afterwards. It
covers: the owner decision gates that block spend, signing and secret hygiene, the App Store
Review Guidelines compliance matrix, TestFlight staged rollout, the incident / kill-switch /
revoke-all runbook, and the pre-submission verification checklist.

**Hard rules this playbook enforces** (from the project working rules and the M0 RFC):

1. No paid Apple developer account, certificate, or distribution spend without the owner's
   explicit go (gates G2/G4, §2).
2. No secret — signing identity, App Store Connect API key, notarization credential, or any
   token — ever enters the repository, a bead, a PR, a comment, or memory (working rules §18).
   CI-only injection, protected environments, placeholder variables (§3).
3. The companion stays a **free, IAP-free** companion to user-owned software unless the owner
   decides otherwise at gate G4 (§4.4).
4. Tier-3 actions remain permanently forbidden on mobile; no release may weaken that
   (`lan_devices.py` structural refusal, negative tests in §9).
5. The app never binds or exposes a public port on the user's machine; review materials must
   demonstrate the LAN/tailnet paths only (M0 RFC §4.5).

## 2. CEO gates — owner decisions & spend (G2 / G4)

These are the only items in the mobile release path that require the owner. File each as an
`ops`-labelled bead the moment it becomes relevant; never assume an answer.

| Gate | Item | Cost (verify at decision time) | Blocks | Bead label |
| --- | --- | --- | --- | --- |
| **G2** | **Apple Developer Program enrollment** (organization or individual) | $99/year | M2 macOS notarization; **M3 TestFlight**; **M4 App Store** | `ops` |
| **G4** | **Free/paid product boundary decision** — who-gets-what table + what happens to existing holders, answered *before* any paid-feature gate is built | $0 (decision) | Any in-app monetization; until answered the app ships **IAP-free** (§4.4) | `ops` |
| G3 (context) | Relay infrastructure, only if the owner chooses a hosted edge over Tailscale-only | TBD | M3 relay path only; LAN + Tailscale need no spend | `ops` |

**G2 checklist (owner action, then engineering):**

- [ ] Owner decides individual vs organization enrollment (organization needs a D-U-N-S number;
      allow 1–2 weeks).
- [ ] Owner completes enrollment and accepts the program license.
- [ ] Owner creates the App Store Connect team record and notes the Team ID (a non-secret
      identifier; safe in beads/PRs).
- [ ] Engineering files the `ops` bead with the enrollment status and links this playbook.
- [ ] **Until G2 clears:** builds stay local/sideloaded for internal proof only; no TestFlight,
      no external distribution, no spending.

**G4 checklist (owner decision, one short question):**

- [ ] Ask the owner one scope question with a who-gets-what table (working rules §2), including
      what happens to users who already have a feature.
- [ ] Record the decision verbatim on the bead; quote the owner's line at the destination.
- [ ] If the decision is "free companion, web-side payments" (the RFC §5.4 recommendation),
      confirm the app ships with **zero** IAP and zero paywalls (§4.4) and that web-side pricing
      is documented separately.
- [ ] If the decision ever introduces in-app purchase, re-run the 3.1.x analysis (§4.4) and
      update `docs/mobile/privacy-policy.md` §10 in the same release.

## 3. Signing, certificates & secrets (CI-only, never committed)

**Rule:** every credential is injected by CI from protected secrets. The repository contains
*names* of secrets and *placeholder* values only. A pre-submission grep (§9) proves it.

| Credential | Where it lives | How it reaches the build |
| --- | --- | --- |
| Apple Developer Team ID | App Store Connect / repo (non-secret) | Plain config; safe to commit |
| Distribution certificate + private key | Owner's keychain / CI secret store | `.p12` imported in CI from a secret; keychain password from a secret |
| App Store Connect API key (`.p8` + Key ID + Issuer ID) | CI secret store | Uploaded as files/env at signing time; never printed, never logged |
| Notarization credentials (M2 mac) | CI secret store | `notarytool` profile from secrets |
| TestFlight / upload app-specific password | CI secret store | `xcrun altool`/`notarytool`/API key upload only |

**CI discipline:**

- [ ] Secrets live in the host's protected CI environment (e.g. GitHub Actions *environments*
      with required reviewers for production signing jobs).
- [ ] Every workflow that signs references secrets by **name only** (`${{ secrets.NAME }}`);
      no literal values anywhere in YAML.
- [ ] Signing jobs are `if:`-gated so forks/PRs from outside never run them.
- [ ] Logs are scrubbed: no certificate dumps, no API key material, no keychain output
      (Gate 0 H8 redaction pattern).
- [ ] Rotation runbook: if a secret is suspected leaked, rotate in Apple Developer / App Store
      Connect **first**, then update CI secrets, then file an incident note (§7). Never rotate
      by editing the repo.
- [ ] `VERSION`/build-number discipline: each TestFlight upload increments `CFBundleVersion`
      (build number) monotonically; marketing version (`CFBundleShortVersionString`) follows the
      release plan.

## 4. App Store Review Guidelines compliance matrix

The companion is a **companion app to user-owned software**. Every row below maps a guideline
to the concrete artifact that satisfies it, so a reviewer (human or agent) can verify without
re-deriving the argument.

| Guideline | Requirement | How the companion satisfies it | Evidence artifact |
| --- | --- | --- | --- |
| **2.1 App Completeness** | Reviewer must be able to use the app without owning the user's hardware | **Reviewer walkthrough mode**: review notes ship a step-by-step demo path — install WolfeDen with `--demo-data`, enable the LAN hub in Settings, scan the demo pairing QR, compare the SAS, then use dashboards/approvals. If the reviewer cannot run a local server, a recorded walkthrough video of the full pairing→approve→revoke flow is attached to the submission. Demo data is labelled *sample data* everywhere. | App Review notes + demo script + video |
| **4.2 Minimum Functionality** | Not a wrapped website; must add native value | Native-only value set: APNs push approvals, Keychain/Secure Enclave-stored pairing credentials, offline reconnect with badge reconciliation, widgets, scoped Tier-2 approvals. The app is **not** a general webview (M3 spec §5.4); the web fallback is a separate, sandboxed path. | Review notes "why native" paragraph; M3 spec |
| **3.1.3(a) / 3.1.3(b) — payments posture** | No digital goods sold in-app that are consumed outside it; companion/open-source clarity | The app has **zero in-app purchases, zero paywalls, zero subscriptions sold in-app**. Any WolfePack monetization is web-side (Stripe on wolfepack.dev) and owner-decided (gate G4). The app is free software companioning software the user already runs; if the project is open-source, state that plainly in review notes. | `privacy-policy.md` §10; G4 bead record |
| **5.1.1(v) — account deletion / device unlink** | If the app supports account creation, it must offer in-app deletion; companion tokens need a removal path | The companion creates **no accounts** (pairing tokens only) — documented in `privacy-policy.md` §9. In-app **self-service unlink**: *Settings → Unlink this device* → `POST /api/mobile/me/revoke` (immediate; epoch bump kills all tokens; Keychain cleared). Workstation-side: single-device revoke (type-confirm) and emergency revoke-all. | `privacy-policy.md` §9; `lan_devices_routes.py` |
| **5.1.2 — data security** | Reasonable security for any data processed | Local-first: data never leaves the user's devices; Ed25519 device keys in Secure Enclave; 15-minute session tokens; 30d-sliding/90d-absolute single-use refresh tokens; fail-closed token gate; redacted audit trail. | M3 spec §1–§2; `lan_devices.py` |
| **5.1.1 — data collection & storage** | Declare what is collected; minimize | **Data Not Collected** on every privacy label; `NSPrivacyTracking = false`; empty tracking domains and collected-data types in `packages/mobile/PrivacyInfo.xcprivacy`; required-reason APIs limited to UserDefaults (CA92.1) and FileTimestamp (C617.1) for the app's own container. | `PrivacyInfo.xcprivacy`; `privacy-policy.md` §4 |
| **Local Network permission (iOS 14+)** | Local network access requires a purpose string; Bonjour needs a declared service | `Info.plist` carries **`NSLocalNetworkUsageDescription`** with a plain-English purpose ("Find and connect to your own WolfeDen hub on your local network") and **`NSBonjourServices`** declaring **`_wolfeden._tcp`**. No other Bonjour services, no local-network scanning beyond hub discovery. | `Info.plist` (M3 build); review notes |
| **2.3 / 5.1.1 — accurate metadata** | Screenshots, description, and privacy details must match the real app | Screenshots taken from the real build against demo data, labelled sample data; description states the companion-to-user-owned-software relationship explicitly. | Screenshot set + store copy |
| **Export compliance** | Encryption declaration | App uses TLS/HTTPS only for standard networking → `ITSAppUsesNonExemptEncryption = NO` (verify against the final build's crypto surface before submission). | `Info.plist` key |

**Review-notes template (attach to every submission):**

```text
WolfeDen Mobile Companion is a companion app to WolfeDen, software the reviewer/user runs on
their own machine. There are no accounts and no paid content.

To evaluate:
1. Install WolfeDen (desktop) and start it with demo data:  wolfeden --demo-data
2. Settings → Mobile Companion → enable LAN hub → "Pair a device" (QR + 8-char SAS).
3. Scan the QR with this app; confirm the SAS codes match; pair.
4. Explore dashboards, open a chat, approve a demo prompt (Tier-2), then use
   Settings → Unlink this device to remove the pairing.
Reviewer cannot run a local server? Watch the walkthrough video (link) — it covers the same
flow end to end. All data shown is sample/demo data.
The app contains no in-app purchases and collects no data (see privacy policy URL).
```

## 5. TestFlight staged rollout

Three stages, each with an exit criterion. Never skip a stage; never expand a stage while its
exit criterion is unmet.

| Stage | Audience | Size | Gate to enter | Exit criterion |
| --- | --- | --- | --- | --- |
| **1. Internal Alpha** | Team/internal testers only (App Store Connect internal users) | ≤ 100 | G2 cleared; build signed; `PrivacyInfo.xcprivacy` in bundle; CI green | Pairing + revoke + Tier-2 approve + Tier-3 refusal all verified on real devices (iPhone + iPad); zero crashes in 48 h; push (opt-in) delivers ≤ 5 s p95 |
| **2. External Beta** | Invited external testers (email/group link) | ≤ 10,000 | Internal Alpha exit met; beta app-review passed; privacy labels + policy URL submitted | No P0/P1 regression vs Alpha; crash-free sessions ≥ 99%; support runbook (§6) exercised once (dry run) |
| **3. GA — App Store** | Public | — | External Beta exit met; owner sign-off; full §9 checklist green | Phased release enabled; crash monitoring dashboard linked on the bead; rollback plan (§6.3) rehearsed |

**Build hygiene per stage:**

- [ ] Every upload: bump build number, tag the commit, attach the git SHA to the TestFlight build
      info, and link the bead.
- [ ] TestFlight builds **expire after 90 days**; calendar a reminder per stage and re-upload
      before expiry rather than letting testers hit a dead build.
- [ ] Phased release (GA): start at 1%→5%→10%→25%→50%→100% over ~7 days; halt on any crash-rate
      spike (§6.3).
- [ ] Each stage's exit criterion is written on the bead with the date and the evidence link.

## 6. Incident, kill-switch & revoke-all support runbook

Link: `docs/incident-response.md` (process), this section (mobile-specific actions).

### 6.1 Credential / pairing compromise (lost or stolen phone)

1. **Immediate:** workstation → Settings → Mobile Companion → revoke that device (type-confirm),
   or emergency **revoke-all** (rotates the hub token; kills every device and session instantly —
   `rotate_lan_token` / `revoke_all_devices`, epoch bump makes old tokens fail closed).
2. Re-pair only trusted devices; verify the audit trail shows the revocation.
3. If the phone was compromised *and* the user had Operator scope active: note the scope window
   (max 24 h) in the incident record; Tier-3 was never reachable regardless (§4 matrix).
4. File/append the incident bead (`ops`/`bug`), per `docs/incident-response.md`.

### 6.2 Bad build in the wild

1. **TestFlight stage:** expire/remove the build in App Store Connect (builds can be pulled from
   external testing instantly); announce in the tester channel; re-upload a fixed build with a
   higher build number.
2. **GA stage:** halt the phased release immediately (App Store Connect → Phased Release → halt);
   ship a fix through expedited review if P0; otherwise roll forward.
3. Preserve evidence: capture crash logs, the git SHA, and the bead timeline before any cleanup.

### 6.3 Security vulnerability disclosure

1. Reports arrive at **security@wolfepack.dev** or GitHub Security Advisories (private).
2. Triage per `docs/incident-response.md`; a pairing/auth/token vulnerability is **P0** (M0 risk
   R7): fix forward *and* consider revoke-all guidance for affected users.
3. Never publish a fix that weakens the Tier-3 structural refusal or the fail-closed gate.
4. Credit the reporter in the release notes if they wish; keep the advisory private until the
   fix ships.

### 6.4 Support macros (keep short, honest, no secrets)

- "Lost phone" → point at §6.1 steps 1–2 (they can also self-serve: *Unlink this device* from
  another paired phone, or revoke from the workstation).
- "Can't pair" → check: hub LAN hub enabled? same Wi-Fi (or tailnet up)? SAS codes matched?
  challenge older than 60 s (regenerate)? app on iOS ≥ minimum supported?
- "Notifications silent" → check per-device opt-in (§8 of the policy): every category defaults
  off; quiet hours may suppress.
- "Reviewer can't test" → send the walkthrough video + demo script (§4 template).

## 7. Pre-submission verification checklist

Run every item on the exact head being submitted. Each line is checkable; leave evidence on the
bead.

**Build & bundle**

- [ ] `packages/mobile/PrivacyInfo.xcprivacy` present in the app bundle and parsed by the
      hermetic test (`tests/test_wp_kzl_5_mobile_readiness.py` green).
- [ ] `Info.plist` carries `NSLocalNetworkUsageDescription` (plain-English purpose) and
      `NSBonjourServices` = `_wolfeden._tcp` only.
- [ ] `ITSAppUsesNonExemptEncryption = NO` verified against the final crypto surface.
- [ ] Build number incremented; git SHA tagged and recorded.
- [ ] Minimum iOS/iPadOS version set; device matrix (iPhone + iPad, Split View) smoke-tested.

**Secrets & repo hygiene**

- [ ] Repo-wide grep clean: no PEM private-key blocks, no provider-token-prefix shapes
      (OpenAI/Anthropic/GitHub/Slack/Google), no AWS access-key ids, no long hex key material,
      and no private machine paths in shipped artifacts (working rules §18). The exact needle
      list lives in `tests/test_wp_kzl_5_mobile_readiness.py` — cite the test, never paste the
      needles into a doc.
- [ ] CI workflows reference secrets by name only; signing jobs gated to protected branches.
- [ ] No bead, PR, comment or memory entry contains a secret related to this release.

**Guidelines & metadata**

- [ ] Privacy nutrition labels = **Data Not Collected** (all categories); matches manifest.
- [ ] Privacy policy URL live (`docs/mobile/privacy-policy.md` published); support URL live.
- [ ] App Review notes attached (demo script + walkthrough video); demo data labelled.
- [ ] Screenshots at required sizes from the real build; description states companion nature
      and zero-IAP posture.
- [ ] No IAP products configured in App Store Connect (unless gate G4 decided otherwise and
      §4.4 re-analysis is documented).

**Security & behaviour (negative tests required)**

- [ ] Tier-3 refusal negative tests green (`403 mobile_tier3_forbidden`; no queue/replay path).
- [ ] Zero-exposure evidence: port scan of the hub host shows no new inbound listener with
      LAN hub off; relay off ⇒ no outbound dial (M0 checklist C).
- [ ] Refresh-token reuse detection revokes the device session (test green).
- [ ] Operator scope auto-downgrades at expiry (test green).
- [ ] Revoke-all kills every session immediately (test green).
- [ ] Security reviewer sign-off recorded; must-fixes closed and re-checked (working rules §6).

**Process**

- [ ] G2 cleared (owner); G4 decision recorded (owner) — or the release explicitly ships IAP-free.
- [ ] Stage exit criteria (§5) met and evidenced on the bead.
- [ ] Incident runbook (§6) dry-run completed once during External Beta.
- [ ] Phased release + crash-monitoring dashboard linked on the bead.
- [ ] `check-monolith-freeze.py --strict` green if the submission touches `index.html`/`server.py`
      (it should not — M4 is docs/manifest/tests only).

## 8. Related documents

- `docs/mobile/privacy-policy.md` — the user-facing policy (publish at the App Store URL).
- `packages/mobile/PrivacyInfo.xcprivacy` — the machine-checked privacy manifest.
- `docs/specs/desktop-packaging-and-mobile-companion-rfc.md` — M0 architecture RFC (§4.5–§4.7,
  §5.4, §6.3, §7.1-D).
- `docs/specs/mobile-companion-m3-ux-and-relay.md` — M3 pairing/relay/threat model.
- `docs/incident-response.md` — incident process.
- `docs/lan-hub.md` — LAN hub token gate & pairing.
- `tests/test_wp_kzl_5_mobile_readiness.py` — hermetic contract tests for this package.

---

*Every spend item this playbook surfaces is filed as an `ops`-labelled bead in the same turn
(working rules §10), not left in chat. Legal grey areas are logged on the "Lawyer session
questions" bead and the work continues (working rules §21).*