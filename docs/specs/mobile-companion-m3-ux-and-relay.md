# Spec: WolfeDen Mobile Companion — M3 UX, Authenticated Pairing & Relay RFC (`wp-kzl.4`)

> **Author:** 🐺 Maple (Builder Pup, P2) · **Date:** 2026-12-28
> **Bead:** `wp-kzl.4` (Parent Epic: `wp-kzl` — *Initiative: WolfePack Desktop Packaging & iOS/iPadOS Companion*; CEO planning ref `brg_ce041f3d55`)
> **Milestone:** M3 of `brg_ce041f3d55` · **Siblings:** `wp-kzl.2` (M1 Windows MVP) · `wp-kzl.3` (M2 macOS/Linux) · `wp-kzl.5` (M4 TestFlight/App Store)
> **Predecessor:** `wp-kzl.1` — `docs/specs/desktop-packaging-and-mobile-companion-rfc.md` (M0 architecture RFC; §4.5 zero-public-exposure rule, §4.6 device registry, §5.3 M3 scope)
> **Status:** Phase 1 design package — **UX mockups + architecture RFC + CEO action-card prep only. Zero production UI code, zero backend routes, zero paid accounts, zero production edits.**
> **Repo state:** branch `torin/wp-kzl-4-mobile-companion-m3` off `main` @ `c818cfb`; `VERSION` 1.3.0.

---

## 0. How to read this document

This is the **Phase 1 gate** of the standing rule *Desktop+iPad+iOS audit → mockup + action-card → zero-DOM-loss Beads → $0 Basalt + DOM tests*. It produces three artifacts and stops:

| Artifact | Path | Purpose |
| --- | --- | --- |
| This RFC | `docs/specs/mobile-companion-m3-ux-and-relay.md` | Threat model, pairing protocol, permission matrix, offline/reconnect, viewport & a11y contract, phased plan |
| Mockup deck | `docs/mockups/mobile-companion-m3.html` | Self-contained, theme-toggleable, interactive preview of all 4 key screens across iPhone / iPad / Desktop |
| Hermetic test | `tests/test_wp_kzl_4_mobile_m3_spec.py` | Locks the artifact contracts (existence, hygiene, required content coverage) |

**Nothing in this document authorizes writing UI or backend code.** Implementation is gated behind the CEO action-card (§6) and the three follow-on Beads (§6.1). The bead's own rule is repeated here so a reviewer can verify it: *no production UI implementation yet.*

### 0.1 Conventions this design deliberately reuses (verified against `main`)

Everything below already exists in the repo; M3 **binds to** these rather than inventing parallel mechanisms.

| Existing asset | Where | How M3 uses it |
| --- | --- | --- |
| LAN Hub token gate | `packages/wolfeden/lan_hub.py` (`is_request_authenticated` `:312`, `verify_pairing_token` `:240`, `rotate_lan_token` `:221`) | The **only** remote-access gate. M3 never adds a second one. |
| Pairing token storage | `~/.wolfepack/lan-hub-token.json`, `secrets.token_urlsafe(32)`, `hmac.compare_digest`, owner-only perms (`lan_hub.py:152-197`) | Device registry lives beside it (§2.6), same 0600 discipline. |
| LAN session cookie | `wolfeden_lan_auth`, `HttpOnly; SameSite=Lax; Path=/`, 30-day max-age (`lan_hub.py:38-39`) | Web-fallback path only; the native app prefers Bearer (§2.4). |
| Human-session auth (H9) | `X-WolfeDen-Human-Token` header + `wolfeden_human_session` cookie (`server.py:21220-21294`); `verify_human_session_headers` `:21268` | Every mutating mobile call in Operator mode carries this; 401 body is `{"code": "human_auth_required"}`. |
| Tier model | `docs/glossary.md` §*Tier 1 / Tier 2 / Tier 3 Permissions*; `packages/wolfeden/permissions.py` (`:187-190`, Tier-3 catalogs `:2804`, `:2914`) | The permission matrix (§3) is a **mobile projection** of this model, not a new one. |
| Impact-confirm modal | `packages/wolfeden/css/impact-confirm.css` (`.wd-ic-*`), type-to-confirm `:109-145`, severity pills `:51-54` | Revoke-device and Tier-3 confirmations reuse this visual contract. |
| Responsive shell | `packages/wolfeden/css/responsive-shell.css` — 44px touch band `@media (max-width: 1239px)` `:420`, safe-area bottom bar `:131-147`, `env(safe-area-inset-*)` | The mobile viewport spec (§5) is derived from these measured values. |
| Theme tokens | `:root` dark `index.html:147-209`; `:root[data-theme="light"]` `:212-273`; custom palettes `css/themes.css` | The mockup deck uses these token **names** verbatim (§5.3). |
| Versioned contracts | `packages/wolfeden/core-contracts.json` (`core-contracts.v1`, coreVersion 1.3.0, `events.schema` 1.1.0) | The mobile client pins a contract version (§4.4). |
| Action-card convention | `templates/antigravity-plugin-AGENTS.md:180` — ```action-card``` JSON block | §6.3 is emitted in exactly that shape. |
| Monolith Freeze | CLAUDE.md §22; `scripts/check-monolith-freeze.py --strict` | All M3 backend code lands in extracted `*_routes.py` / `lan_devices.py`; `index.html`/`server.py` stay untouched. |

---

## 1. Architecture & Zero-Public-Local-API Threat Model

### 1.1 The non-negotiable invariant

> **No milestone of this initiative introduces a publicly-listened port on the user's machine.**
> — M0 RFC §4.5, restated here as M3's hard constraint.

WolfeDen binds `127.0.0.1` by default (`_SERVER_HOST` in `server.py`). LAN Hub mode is **opt-in** and, when enabled, is fail-closed for every non-loopback caller (`lan_hub.py:137-150`). M3 does not change that default by one byte. What M3 must decide is **how a phone reaches the Den**, and the decision is a comparison of three paths, only two of which are buildable without new spend.

### 1.2 Path comparison

| Axis | **A. Direct LAN (mDNS/TLS)** | **B. Tailscale tailnet** | **C. User-owned outbound tunnel / authenticated relay** |
| --- | --- | --- | --- |
| **Reach** | Same Wi-Fi only | Any network, both devices on the tailnet | Any network, both devices online |
| **Inbound ports on the Den host** | One (`:4100` on `0.0.0.0`) — **exposes the API to the whole LAN segment** | None: Tailscale's WireGuard daemon holds the socket; the Den keeps binding loopback unless `lan_hub_host` pins the tailnet IP (`docs/lan-hub.md:10`) | **None.** The Den dials **outbound only** to the relay edge |
| **Discovery** | mDNS/Bonjour (`_wolfeden._tcp`) or DNS-SRV | MagicDNS name (`<host>.<tailnet>.ts.net`) | Relay-assigned rendezvous id |
| **Transport crypto** | TLS with a self-signed cert → **cert-trust problem on iOS** (no user-visible "accept" path in a native URLSession unless pinned) | WireGuard (kernel-level, already trusted) | TLS to the edge + **E2E payload framing** the edge cannot read (§1.5) |
| **Auth layer** | LAN Hub token gate (existing) | LAN Hub token gate (existing) — Tailscale identity is *additional*, never a replacement | Pairing-token-derived device credential (§2) **plus** edge-side account binding |
| **Public API exposure** | Local-segment exposure (café/hotel Wi-Fi = hostile) | None (tailnet is private) | None at the origin; the edge is a **dumb pipe** with no unauthenticated Den route |
| **New spend** | $0 | $0 (free tier covers personal tailnets) | **TBD** — relay hosting (CEO gate G3, §6.2) |
| **Third-party dependency** | None | Tailscale account + app (user-owned, already documented as a supported path) | Our relay operator (or a hosted vendor) |
| **iOS UX cost** | Cert warning / MDM profile friction; per-network re-pairing | Install Tailscale app, sign in once | Nothing beyond the app + QR |
| **Verdict** | **Not recommended as the primary path.** It is today's status quo, it works on a trusted home network, and it must keep working — but it is the only path that *broadens the attack surface* | **Recommended default for M3.** Zero spend, zero inbound ports, zero new crypto, already in `docs/lan-hub.md` | **Recommended opt-in for M3.x, CEO-gated.** The only path that works without Tailscale; the only path with new infra spend |

**Decision rule recorded so it is not relitigated without evidence:** build **B (Tailscale) first** because it is free, already documented, and needs no new listening surface; build **C (relay)** only if the CEO funds G3 **and** user research shows Tailscale-install friction is a real drop-off. **A (Direct LAN)** stays supported as the zero-install fallback and is never removed — it is the recovery mode (mirrors M0 §1.2's PWA-fallback logic).

### 1.3 Threat model

**Assets on the Den host:** LAN pairing token (`~/.wolfepack/lan-hub-token.json`), the new device registry (§2.6), runtime thread tokens (`~/.wolfepack/runtime-tokens.json`), human-session token, Gate 0 policy + audit log (`~/.wolfepack/gate0-tool-audit.jsonl`), Beads/SQLite state, agent CLI credentials, provider API keys in config, the user's repos and worktrees, spend ledgers.

**Adversaries:**

| # | Adversary | Vector | Path most at risk |
| --- | --- | --- | --- |
| T1 | **Lost / stolen phone** with a paired session | Attacker holds a live device credential | All |
| T2 | **Shared-network attacker** (café, hotel, conference Wi-Fi) | ARP spoof, rogue AP, mDNS poisoning, port scan | **A** |
| T3 | **Malicious QR** (attacker prints/serves a QR pointing at *their* Den) | User scans attacker's code, pairs their phone to attacker's server | All |
| T4 | **Relay operator** (us, or a vendor) | Curious/compromised edge reads or forges payloads | **C** |
| T5 | **Replay of a stale credential** | Old token captured once, reused later | All |
| T6 | **Over-broad token scope** | Read-only pairing silently gains write/approve power | All |
| T7 | **Malicious web content** the Den renders (repo files, agent output) reaching mobile | XSS in a report card → token exfiltration from the app webview | Web fallback only |
| T8 | **Supply-chain compromise** of the app build | Malicious app binary | Distribution |

**Mitigations, mapped:**

- **T1 (lost phone):** device-bound credential in Keychain/Secure Enclave (§2.4); short session TTL with refresh (§2.5); **1-click revoke from desktop** with type-confirm (§2.6); hub-token rotation kills every device at once (`rotate_lan_token`, existing).
- **T2 (shared network):** prefer **B/C** over **A**; when **A** is used, the existing token gate is fail-closed and the app pins the hub fingerprint rather than trusting whatever answers on the segment.
- **T3 (malicious QR):** the QR encodes a **challenge the Den must co-sign** (§2.2) — a QR pointing at a foreign host fails SAS comparison, and the user's 8-char SAS check is the human-verifiable backstop. Never auto-trust a scanned host.
- **T4 (relay operator):** **E2E payload framing** — the edge forwards opaque ciphertext; the Den and device derive a shared key from the pairing exchange and the edge never holds it (§1.5). Signed envelopes make forgery detectable even if the edge is hostile.
- **T5 (replay):** single-use pairing codes with a 60-second TTL (§2.2); monotonic session epochs; refresh-token rotation on every use (§2.5).
- **T6 (over-broad scope):** **read-only is the default on first pair** (§3.2); Operator scope is a separate, explicit, per-device opt-in; Tier 3 is never grantable to a device at all (§3.4).
- **T7 (XSS to token theft):** the native app is **not** a general webview (§5.4); web fallback keeps the existing `sandbox="allow-scripts"` (no `allow-same-origin`) iframe contract and stores no long-lived token in JS-reachable storage.
- **T8 (supply chain):** inherits M0 §4.3 signed/notarized update discipline; TestFlight/App Store review is the distribution control (M4).

### 1.4 Zero-public-local-API: what "zero" means, checkably

A reviewer must be able to verify these five claims on the implementation PR:

1. **`server.py` default bind is still `127.0.0.1`** — no new `--host` default, no new env var that flips it.
2. **LAN Hub stays opt-in** — `lan_hub_enabled` default remains `false`; enabling it still warns in the Settings card.
3. **Relay path opens no inbound port** — the Den's connection to the edge is an *outbound* WebSocket/HTTP2 dial; a port-scan of the Den host from off-host shows no new listener (evidence required in the PR, per M0 checklist C).
4. **Exempt surface does not grow** — `_EXEMPT_GET_PATHS` / `_EXEMPT_POST_PATHS` (`lan_hub.py:46-50`) are unchanged except for explicitly reviewed relay-handshake paths, each with a test.
5. **No unauthenticated route answers a non-loopback caller** — the existing fail-closed gate is the only entry; new relay routes inherit it.

### 1.5 Outbound relay: payload framing

The relay is a **transport**, not a trust boundary. Two framing options, in preference order:

1. **Preferred — signed envelopes (minimum viable, simplest to review).**
   The Den and the device share a key derived during pairing (HKDF over the pairing secret + both public keys). Every payload is `{seq, ts, nonce, ciphertext, mac}`. The edge sees only the envelope. Forgery is detectable by MAC failure; replay is blocked by `seq` monotonicity + `nonce` dedup within a window.
2. **Fallback — TLS-only with edge-terminated auth (weaker, document the downgrade).**
   The edge authenticates the device and forwards plaintext over TLS to the Den's outbound socket. This is acceptable **only** if the CEO declines to fund relay-side E2E work; it must then be labelled in the product as *"relay operator can see your traffic."*

**Recommended:** option 1. The extra cost is a small crypto helper in an extracted module, not a new subsystem — the repo already has HKDF-grade primitives available in the Python stdlib (`hashlib`, `hmac`) and the pattern of `hmac.compare_digest` constant-time comparison is already established (`lan_hub.py:240`).

### 1.6 What the relay must never do

- Never hold a decryption key (§1.5).
- Never expose an unauthenticated route back into the Den.
- Never persist payload bodies; it is a pipe with a queue, not a store.
- Never become load-bearing for the desktop experience — if the relay is down, the Den and the desktop UI are unaffected (one owner per concern, M0 §3.1).

---

## 2. Authenticated Pairing Protocol

### 2.1 Flow at a glance

```
┌─── Desktop: WolfeDen → Settings → Mobile Companion ───────────────────────┐
│  1. User clicks "Pair a device"                                           │
│  2. Den mints a PAIRING CHALLENGE:                                        │
│       {challenge_id, secret (256-bit), expires_at = now + 60s, scope=ro}  │
│  3. Den renders  ┌──────────────┐   and the 8-char SAS:  7K2M-9QDX       │
│                  │  QR (SVG)    │  (human-readable, from the challenge)   │
│                  └──────────────┘                                         │
└───────────────────────────────────────────────────────────────────────────┘
                                   │  user scans QR with the app
                                   ▼
┌─── iPhone: companion app ─────────────────────────────────────────────────┐
│  4. App reads {relay_or_host, challenge_id, secret, expiry}               │
│  5. App generates a device keypair (Ed25519, Secure-Enclave-backed)       │
│  6. App displays the SAME 8-char SAS for the user to eyeball-compare      │
│  7. USER CONFIRMS: "the codes match"  ← the human backstop against T3     │
│  8. App POSTs the device public key + proof-of-possession to the Den      │
└───────────────────────────────────────────────────────────────────────────┘
                                   │  Den verifies possession of `secret`
                                   ▼
┌─── Den: binds the device ────────────────────────────────────────────────┐
│  9. Den records {device_id, label, pubkey, created_at, scopes=[read]}     │
│     in the device registry (§2.6); challenge is consumed (single-use)     │
│ 10. Den issues a SESSION TOKEN (short TTL) + REFRESH TOKEN (rotating)     │
│ 11. Device stores both in Keychain / Secure Enclave                       │
│ 12. Audit line written: pairing accepted (device_id, label, ts)           │
└───────────────────────────────────────────────────────────────────────────┘
```

### 2.2 The 60-second QR + 8-char SAS

- **Challenge TTL is 60 seconds.** A pairing challenge that is not consumed inside its window is discarded and a fresh one must be minted. The desktop UI shows a live countdown ring and a **Regenerate** button; an expired QR renders as a clearly-stale state, never a silently-dead one.
- **Single use.** Consuming a challenge invalidates it immediately — a replayed QR (T5) is rejected with a distinct error the app can render as *"this code was already used — ask your desktop for a new one"*.
- **8-character SAS, Crockford-style alphabet** (no `I`, `L`, `O`, `U` — avoids `1/I` and `0/O` confusion), displayed as `XXXX-XXXX`. It is derived deterministically from `challenge_id + secret` so both desktop and phone can compute and compare it immediately at display time, while the device's Ed25519 public key is cryptographically bound during step-8 proof-of-possession — so it **changes if any party or the challenge changes**, making it a real comparison rather than decoration.
- **Why an 8-char SAS and not just TLS:** the SAS is the *only* control that defeats T3 (malicious QR). The user is comparing a value their desktop computed with a value their phone computed; a man-in-the-middle cannot make those agree without the shared secret. Adversary work factor for a blind 8-char match is `32^8 ≈ 1.1e12` — far beyond a 60-second window's online attempts, and offline attacks are moot because the secret itself is 256-bit.
- **Both screens show it.** Desktop Settings card and the phone both display the same SAS. The confirm button on the phone is *disabled* until the user taps an explicit "These codes match" checkbox. Reduce-friction note: the app may auto-compare when it can prove channel binding (relay path), but must still require the explicit user tap the first time.

### 2.3 Why Ed25519 device keys (not just a shared HMAC secret)

| Property | Ed25519 device keypair | Shared HMAC-SHA256 secret |
| --- | --- | --- |
| Proof of possession | Signature — the private key never leaves the enclave | Requires sending the secret on every use |
| Per-device revoke | Delete that device's public key — **other devices unaffected** | Rotating the shared secret logs out every device |
| Non-repudiation of a device action | Yes — auditable per device | No — any holder can forge |
| Secure Enclave / Keychain fit | Native (CryptoKit / `SecureEnclave.P256` or Ed25519 in Keychain) | Possible but weaker |
| **Verdict** | **Recommended.** Device-bound identity is the whole point of a per-device registry | Acceptable only as a **fallback** where enclave signing is unavailable |

**Refresh token** = HMAC-SHA256-signed opaque blob (`device_id || epoch || exp`) signed with a Den-held key, stored alongside the device public key. **Session token** = short-lived (recommend 15 min) bearer carrying `device_id` + granted scopes; the Den validates it statelessly and checks it against the registry's current epoch, so a revoke invalidates outstanding sessions on their next call.

### 2.4 Token storage on device

- **iOS/iPadOS:** private key in **Secure Enclave** where the device supports it, else Keychain with `kSecAttrAccessibleWhenUnlockedThisDeviceOnly` (never `...AfterFirstUnlock`, never iCloud-synced — a synced token defeats device binding).
- **Web fallback:** no long-lived token in `localStorage`. Session-only cookie (`HttpOnly; SameSite=Lax`) or in-memory bearer. This is a conscious degradation, documented in the UI.
- **Desktop Den side:** device registry beside the LAN token, owner-only permissions, same `_set_owner_only_permissions` helper (`lan_hub.py:152`).

### 2.5 Session lifetime, refresh & automatic expiry

| Credential | TTL | Rotation |
| --- | --- | --- |
| Pairing challenge | **60 s**, single-use | Regenerate on expiry or on use |
| Session token | **15 min** | Re-minted by refresh |
| Refresh token | **30 days sliding**, absolute cap 90 days | **Rotated on every use** — the old one is invalidated (T5) |
| Device entry | Until revoked | Revoke = delete + bump epoch (§2.6) |

- **Automatic expiry:** when the refresh token hits its absolute cap the device silently drops to *"re-pair required"*. The UI must say so **before** it happens — a 7-day-out banner in the app's device settings, not a surprise 401.
- **Clock skew:** the Den is authoritative; the app compares its own clock and warns if skew exceeds 5 minutes rather than failing with a confusing auth error.

### 2.6 Device inventory & 1-click revoke

The registry (new extracted module `packages/wolfeden/lan_devices.py`, Monolith-Freeze-safe — mirrors M0 §4.6):

```
device_id      stable opaque id (uuid4 or 12-hex, matching repo id conventions)
label          user-visible, editable ("Dion's iPhone 16 Pro")
pubkey         Ed25519 public key (base64url)
created_at     ISO-8601 UTC
last_seen      ISO-8601 UTC, updated at most once per minute (write amortization)
scopes         ["read"] | ["read","operate"] — never includes tier3 (§3.4)
epoch          int, bumped on revoke; outstanding sessions with a stale epoch fail closed
```

- **Desktop UI:** the Mobile Companion settings card lists every paired device with label, created, last seen, and scope pills. Each row has a **Revoke** action.
- **Revoke is a destructive action** → it reuses the **impact-confirm modal** contract (`impact-confirm.css`): explicit target name, severity pill, bulleted consequences ("this device loses access immediately; other devices are unaffected"), Cancel + verb button, and **exact case-sensitive type-to-confirm of the device label** (`.wd-ic-typebox`, `:109-145`). This satisfies the standing rule *type-confirm deletes*.
- **Revoke semantics:** delete the registry entry **and** bump the device epoch. A revoked device's outstanding session token fails on its next call with `401`, body `{"code": "human_auth_required"}` — reusing the existing error vocabulary rather than inventing a new one.
- **Lost phone runbook:** revoke the single device (normal case). If the phone itself is suspect, **rotate the hub token** — the existing `POST /api/lan-hub/rotate-token` kills *every* device at once, and the user re-pairs only the trusted ones.
- **Audit trail:** every pairing accept, session mint, refresh, revoke and failed-auth is one line in an append-only audit file (redacted, Gate 0 H8 pattern). The desktop device list can show "last 20 events" per device; the file never contains token material.

---

## 3. Scoped Permissions Matrix

### 3.1 The model in one line

The mobile client is a **narrowing** of the existing Tier 1/2/3 model (`docs/glossary.md` §*Tier 1 / Tier 2 / Tier 3 Permissions`; `permissions.py:187-190`). A phone can hold **less** authority than the desktop, never more, and **Tier 3 is never delegable to a device at all**.

### 3.2 Tier 1 — Read-only mode (**default on first pair**)

Automatically granted. No opt-in step, no scary dialog. What the paired phone can see without any further grant:

| Surface | Endpoint (existing) | Notes |
| --- | --- | --- |
| Pack health | `GET /api/cockpit/health?project_id=<id>` | DAG counts, active threads, blocked threads, workload guard, folded status |
| Beads board | `GET /api/beads?project_id=<id>&ready=1&enriched=1` | Read-only; no claim/close from mobile in Tier 1 |
| Live thread viewer (SSE) | existing SSE hub (`server.py:27031-27182`) | **Read-only stream.** Reconnect semantics in §4 |
| Visual Output Inbox | `GET /api/inbox/artifacts` | Curated feed; HTML cards render in a **sandboxed** iframe (§5.4) |
| Pulse countdown | `GET /api/pulse/status` | Phase + next window; read-only |
| Usage / quotas | `GET /api/usage` | Read-only |

Tier 1 grants **zero** mutating verbs. A read-only device that attempts a `POST` must receive `403` with a body naming the missing scope, and the app must render that as an upgrade prompt, not an error toast.

### 3.3 Tier 2 — Scoped Operator mode (**opt-in, per device**)

Explicitly enabled by the user on the desktop (or, better, on the phone with a desktop-confirmed re-auth). Typical Tier-2 actions:

| Action | Why it is Tier 2 | Guard |
| --- | --- | --- |
| Approve a Pup/Beta gate request | Routine, reversible, in-fence | Per-action confirm; shown with target + impact |
| Reply to a Lead Alpha / post a chat message | Content mutation, not policy | Composer with the **read-only-mode banner** precedent (`#composerReadOnlyBanner`) inverted — Operator mode shows a scope pill |
| Decide an action-card (single/multi select) | A real decision, but bounded and recorded | The card's own `api_action` allow-list (`/api/...` only, no external URLs, no `..`) |
| Defer / dismiss a triage item | Terminal, but reversible | Existing `queue_triage` defer/dismiss semantics (`docs/specs/queue-triage-outbox-ordering.md`) |
| Add a bead note | Append-only, attributed | Note text is prefixed `Claude (<session>)` per CLAUDE.md §10 so authorship is never ambiguous |

**Operator mode is time-boxed by default** — recommend a 24-hour grant that auto-expires back to read-only, with an explicit "keep until I revoke" toggle. This is the single highest-value safety default in the matrix: a phone left on a table is read-only by morning.

### 3.4 Tier 3 — Strictly human-at-console / biometric-gated (**never device-delegable**)

These are refused on mobile **unconditionally**, and the refusal is a **product feature**, not a limitation. The app shows a lock badge with a one-line explanation and a "do this on your desktop" hint.

| Tier-3 category | Examples | Why mobile cannot hold it |
| --- | --- | --- |
| **Secrets** | `.env`, `.ssh`, keys, credential files | `permissions.py` already hard-denies these (Tier 3 for every role) |
| **Destructive deletes** | project/pack/profile delete, bead delete, worktree removal | Irreversible; type-confirm is a keyboard interaction by design |
| **Engine swap / restart** | `howl den restart`, model-stack switch, Pulse forced restart | Affects every connected surface, including the desktop the user is on |
| **Model Stack / fleet policy mutation** | `PATCH /api/fleet/policy`, `/api/fleet/apply` | Already Tier-3 human/CEO only; agents get `403 human_approval_required` |
| **Billing / money** | any spend, tier or payment action | CLAUDE.md §2 — money is always the human owner's |
| **Production touches** | deploys, live DB, console settings | CLAUDE.md §18 |

**The stale-token rule (explicit):** a Tier-3 action is **never** silently auto-approved from a stale token, a cached approval, an offline queue replay, or a long-lived session. If the app is offline when a Tier-3 request would fire, the request is **dropped with a visible notice**, never queued (§4.2).

### 3.5 Matrix summary

| Capability | Tier 1 (default) | Tier 2 (opt-in/device) | Tier 3 |
| --- | --- | --- | --- |
| View health / beads / SSE / inbox / pulse / usage | ✅ | ✅ | ✅ |
| Approve gate requests | ❌ | ✅ | ✅ |
| Chat reply / bead note | ❌ | ✅ | ✅ |
| Action-card decisions | ❌ | ✅ | ✅ |
| Read secrets | ❌ | ❌ | ❌ (desktop-only, human) |
| Destructive delete | ❌ | ❌ | ❌ (desktop-only, human+type-confirm) |
| Engine swap / restart | ❌ | ❌ | ❌ (desktop-only, human) |
| Fleet policy / model stack | ❌ | ❌ | ❌ (desktop-only, human) |
| Billing | ❌ | ❌ | ❌ (human only, web-side) |
| **Mobile grant mechanism** | automatic | explicit per-device opt-in | **none — impossible by design** |

---

## 4. Offline Queue, SSE Reconnect & Push/Local Notifications

### 4.1 SSE reconnect with `Last-Event-ID`

The Den's SSE hub is the live-thread transport. Mobile reconnect must be **replay-correct**, not just reconnect-correct:

1. The client stores the `id:` of the last event it successfully rendered.
2. On reconnect it sends `Last-Event-ID: <id>` (standard SSE) — or, if the server's hub does not yet emit ids, a `?since=<ts>` query the hub maps to its ring buffer.
3. The server replays everything after that id, then resumes live. The client must be able to **merge a replayed batch into an already-rendered list idempotently** (dedup by event id) — otherwise a reconnect shows duplicated messages.
4. **Gap detection:** if the requested id has aged out of the server's buffer, the server responds with a `resync` marker and the client does a **full refetch** of the thread rather than pretending continuity. Showing a stale thread as if it were current is worse than a visible reload.
5. **Backoff:** exponential with jitter — `1s, 2s, 4s, 8s, 15s, 30s` cap, ±20% jitter, reset on a successful event. **Battery-friendly:** pause the retry loop entirely when the app is backgrounded (iOS suspends the socket anyway) and reconnect on foreground rather than burning cycles in the background.

### 4.2 Offline queue — what queues and what never does

| Action class | Offline behaviour |
| --- | --- |
| **Tier 1 reads** | Served from the **read-only cache** (§4.3); banner says *"showing cached data from <relative time>"* |
| **Tier 2 writes** (chat reply, bead note, card decision) | **Queued** in an on-device outbox with a monotonic sequence. On reconnect, replayed **in order**, each with its original idempotency key so a double-send is deduped server-side |
| **Tier 3 anything** | **Never queued.** Dropped immediately with a visible notice: *"this action needs your desktop."* |

A queued Tier-2 item that is **stale** when it replays (e.g. the gate request was already answered) must fail **loudly and specifically** — *"this approval was already decided"* — not silently succeed or silently vanish.

### 4.3 Read-only offline cache

- Cache **last-known-good** snapshots of: pack health, bead list, the currently open thread's last N messages, pulse status. Timestamps stored with every snapshot.
- **Never cache** secrets, token material, or Tier-3-gated content — the cache is a convenience store, not a vault.
- Cache is **scoped to the device** and cleared on revoke/sign-out.
- **Stale banner is mandatory** whenever serving cached data: a persistent, non-dismissable strip naming the age. The mockup deck renders exactly this state (screen D).

### 4.4 Contract version pinning

The client pins `core-contracts.json`'s `coreVersion` (1.3.0 today) and the `events.schema` version (1.1.0). On mismatch beyond the supported compatibility window the app must **refuse to start the live stream** and show an update prompt, rather than silently misrendering a changed event shape. A compatibility window (recommend: server supports the previous minor for one release cycle) is an implementation-Bead acceptance item.

### 4.5 Push & local notifications

| Mechanism | When | Notes |
| --- | --- | --- |
| **Web Push / PWA badge** | Web-fallback path (no native app yet) | iOS ≥16.4 only, and only for home-screen-installed PWAs. Degraded experience — that is the argument for the native app |
| **APNs (native)** | M3 native build | Opt-in per category; token from the CEO's Apple account (spend gate G2). Den → APNs HTTP/2 via a new extracted `push_routes.py` (Monolith-Freeze-safe, per M0 §5.3) |
| **Local notifications** | In-app foreground, and scheduled countdowns | No server round-trip |

**What is allowed to notify, by default:**

- ✅ A **Tier-2 approval ask** is waiting on you (the app's core value proposition).
- ✅ A **CEO action-card** is waiting for a decision.
- ✅ A **blocked thread** you own needs attention.
- ✅ **Pulse reload** completed / failed (low priority, coalesced).
- ❌ Routine progress chatter, every agent message, every bead status rollup — these are what make people turn notifications off in week one.

**Rules:** opt-in and **default off**; per-category granularity; quiet hours respected; **badge reconciliation on resume** must not double-count (reconcile against the server's unread count rather than incrementing locally). Notification payloads carry **no** token material, prompts, or repo content — the notification says *"an approval is waiting"*, not what it contains.

---

## 5. Desktop + iPad + iOS Viewport & Accessibility Spec

### 5.1 Target viewports

| Surface | Viewport | Notes |
| --- | --- | --- |
| **iPhone** | `390 × 844` (portrait) | Primary phone target; matches the repo's existing mobile audit cell (`docs/audits/2026-12-20-v130-ui-cleanup-audit.md:6`) |
| **iPhone (large)** | `430 × 932` | Must not break; type scales via Dynamic Type |
| **iPad split-view** | `1024 × 768` and `768 × 1024` | Split View / Slide Over; both orientations |
| **Desktop** | Pairing lives in **Settings → Mobile Companion** as a drawer/modal | Desktop width unchanged; the pairing UI must not disturb the existing shell |

### 5.2 Layout behaviour per surface

**iPhone (`390×844`)**
- Single column. Five-tab safe-area bottom bar pattern (existing `responsive-shell.css:131-147`) with the bar's tabs remapped for the companion: **Health · Approvals · Threads · Inbox · Settings**.
- **All touch targets ≥ 44px** — the repo already enforces this in the `@media (max-width: 1239px)` band (`:420`); the companion inherits the band rather than re-declaring it.
- Composer sits flush above the software keyboard: consume the existing `--wp-kb-offset` / `body.wp-kb-open` contract (`:104-122`) rather than inventing a new keyboard-avoidance path.
- `font-size: 16px` minimum on inputs to prevent iOS zoom-on-focus (existing `:113-116`).

**iPad split-view (`1024×768`, `768×1024`)**
- **Two-pane:** left = project/thread rail (300px, matching the existing `821-1024px` band `:402-414`), right = live chat + action cards.
- **Action cards dock beside the thread**, not over it — the whole point of iPad is that a decision and its context are visible simultaneously.
- **Keyboard shortcuts** (hardware keyboard): `⌘K` command palette, `⌘⏎` send, `⌘R` refresh, `⌘F` search threads, `⌘1..5` switch bottom-bar tabs, `Esc` dismiss modal/sheet. Full list is a small printable cheat-sheet inside the app's settings — the mockup deck renders the shortcut bar.
- **Pointer/hover** supported: hover states on rails and cards, cursor changes on interactive rows. Never required — every hover affordance has a tap equivalent.

**Desktop pairing drawer**
- Settings → **Mobile Companion** section. Shows: current bind mode (loopback / LAN / tailnet), gate state, a **Pair a device** button launching the QR + SAS flow, the **device inventory** list with revoke actions, and the **rotate hub token** escape hatch.
- The section must include the explicit warning that enabling LAN Hub exposes the API to the LAN — same wording discipline as the existing LAN Hub settings card (`docs/lan-hub.md` §Security Properties).

### 5.3 Theme & token contract

- **Tokens only.** Every colour is a `var(--...)` read from the Den's own token set: `--bg`, `--sidebar`, `--surface`, `--surface-2`, `--elevated`, `--hover`, `--border`, `--border-strong`, `--text`, `--muted`, `--dim`, `--accent`/`--claude`, `--ok`, `--warn`, `--danger` (`index.html:147-209` dark, `:212-273` light). **No hardcoded hex.** The mockup deck obeys this and so must the implementation.
- **Both schemes transparently:** theme is driven by `<html data-theme="light|dark">` (the existing attribute contract, `css/themes.css:7-10`), so the companion is theme-correct by construction.
- **Contrast:** WCAG AA — **≥ 4.5:1** for body text, **≥ 7:1** for headings, in **both** dark and light. The repo has prior form here: the custom-theme work already asserts contrast floors in tests (`tests/test_custom_themes.py` — text/bg ≥ 7.0, accent/bg ≥ 4.5). The companion should adopt the same assertion style.
- **Elevation:** read the existing shadow tokens (`--wp-shadow-*`, `responsive-shell.css:55-73`) so light mode's warm low-alpha shadows are inherited rather than re-derived (the reviewer must-fix documented at `:53-58`).

### 5.4 Accessibility beyond contrast

| Requirement | Implementation note |
| --- | --- |
| **Dynamic Type** | All text uses relative units and responds to the OS text-size setting. Test at `AXXXL` — layouts must reflow, never clip or truncate a decision button |
| **Safe-area insets** | `env(safe-area-inset-bottom/left/right)` on the bottom bar and sheets (existing pattern `:142-143`); home-indicator clearance is non-negotiable |
| **VoiceOver** | Every interactive element has a label; status changes (approval arrives, connection drops) post accessibility announcements rather than relying on visual-only cues |
| **Reduced motion** | Honour `prefers-reduced-motion: reduce` (existing block `:591-598`) — the reconnect spinner becomes a static state |
| **Focus visibility** | Existing `:focus-visible` outline contract (`index.html:278-281`) applies; never `outline: none` without a replacement |
| **Sandboxed HTML cards** | Report cards render in the existing `sandbox="allow-scripts"` (no `allow-same-origin`) iframe with injected tokens — **the native app is not a general webview** (T7). This is a security and an a11y property: the card cannot reach app chrome |
| **Zero-DOM-loss contract** | The companion **reuses** existing Den components (bottom bar, impact-confirm modal, action-card renderer, inbox cards) — it does not redesign them away. Any new component must be additive, and existing DOM ids are neither renamed nor removed (the discipline stated at `responsive-shell.css:43-45`) |

### 5.5 Mockup deck delivery contract

`docs/mockups/mobile-companion-m3.html` is **self-contained**:

- **Zero external requests** — no CDN, no `fonts.googleapis.com`, no remote scripts/styles/fonts/images. Everything inline (system font stack only, matching `--font-sans`).
- **Dark + light toggleable** via the `data-theme` attribute, using only the `var(--...)` token names above.
- **Four screens**, each rendered across the required viewports: **(a)** pairing handshake, **(b)** iPhone scoped approvals & pack health, **(c)** iPad split-view, **(d)** offline reconnect & stale state.
- **Static and inert** — it is a mockup, not a prototype. Enabled/disabled states are visual only; no network calls, no storage.
- **LF, UTF-8, no BOM.**

---

## 6. Phased Implementation Plan & CEO Decision Ledger

### 6.1 Follow-on Beads (to be filed after the action-card is decided)

| Bead | Title (effect in plain words) | Scope | Depends on | Suggested tier |
| --- | --- | --- | --- | --- |
| **M3-A** | *Pairing works: a phone can be paired, listed and revoked* | Device registry module (`lan_devices.py`), 60s challenge + SAS derivation, Ed25519 verification, device inventory API + revoke, audit trail, desktop Settings card wiring | This RFC accepted | Opus-high (auth surface) |
| **M3-B** | *A paired phone can approve Tier-2 asks and nothing more* | Scoped session/refresh tokens, Tier-1/Tier-2 enforcement on mobile routes, Tier-3 refusal with explicit error, relay transport (signed envelopes) if G3 is funded | M3-A | Opus-high (security; mandatory dedicated security reviewer per CLAUDE.md §6) |
| **M3-C** | *The companion shell works on iPhone and iPad, and survives a dead network* | Responsive companion shell, five-tab bottom bar remap, iPad split-view + keyboard shortcuts, SSE reconnect with `Last-Event-ID`, offline read cache + stale banner, Tier-2 outbox replay, push/local notifications | M3-B | Sonnet-high |

Each of these is a **separate PR** in its own worktree, cut from `origin/main` per CLAUDE.md §3. M3-A touches auth → **dedicated security reviewer, top tier, high effort, re-check after fixes** (§6). M3-B likewise.

### 6.2 CEO spend / decision gates (restated from M0 §6.3, scoped to M3)

| Gate | Item | Cost | Blocks |
| --- | --- | --- | --- |
| **G2** | Apple Developer Program | $99/yr | TestFlight distribution (M3 testing) and M4 |
| **G3** | Relay infrastructure | TBD by @vesper | **Only** the relay path — the Tailscale + Direct-LAN paths need **$0** |
| **G4** | Free/paid product boundary | $0 (a decision) | Any paid-feature gate |

**G3 is the only M3-specific new spend**, and the recommendation is to **defer it**: M3 can ship on Tailscale + Direct LAN with zero spend and zero new attack surface.

### 6.3 CEO decision options (ready for an ```action-card```)

Three decisions, each with a recommended option. Emitted below in the repo's action-card shape so they can be lifted straight onto the board.

**D-1 — Which remote-access path does M3 ship first?**

| Option | What the user gets | Cost | Risk |
| --- | --- | --- | --- |
| **A (recommended)** | Tailscale as the primary path + Direct LAN as the zero-install fallback. Works today, no new spend, no new listening port | **$0** | User must install Tailscale for off-network use |
| **B** | Build the outbound relay (`G3`) as primary — no Tailscale needed | Relay hosting TBD | New infrastructure to operate; needs E2E framing to be trustworthy (§1.5) |
| **C** | Direct LAN only | $0 | Only works on the same network; broadens attack surface on untrusted Wi-Fi |

**Recommendation: A.** Evidence: `docs/lan-hub.md` already documents Tailscale as supported; the Tailscale path opens **zero** inbound ports on the user's machine, which is the invariant M0 §4.5 set; and it needs no spend decision, so M3 can proceed immediately.

**D-2 — How much can a paired phone do?**

| Option | Grant | Notes |
| --- | --- | --- |
| **A (recommended)** | **Read-only on first pair**; Operator mode is a separate, explicit, per-device, 24-hour-by-default opt-in; **Tier 3 is never grantable** | Safest default; a phone on a table is read-only by morning |
| **B** | Read-only + Operator granted together at pair time | Faster to use; a lost phone is immediately a write-capable credential |
| **C** | Read-only only in M3; Operator deferred to M3.x | Smallest surface; delays the app's main value (approvals) |

**Recommendation: A.** Evidence: the existing Tier model already treats destructive actions as human-only (`permissions.py` Tier-3 catalogs; glossary §*Tier 3*), and the standing rule *type-confirm deletes* assumes a keyboard. Option A is the only one that keeps a stolen phone (§1.3 T1) from being a write credential.

**D-3 — Does the companion cost money?**

This is the G4 boundary question and it is **@vesper's to scope, the CEO's to decide**, per M0 §5.4 and CLAUDE.md §2 (*what stays free and what is paid, before any paid-feature gate is built*). The M0 recommendation stands: **companion is free; all monetization happens web-side**, keeping the app IAP-free and avoiding the App Store 3.1.x reader/multiplatform-service traps. If the CEO wants a paid tier, the answer must come **before** any paid-feature gate is built, and must state what happens to people who already have the feature.

**Recommendation: keep the companion free.** It costs nothing to decide now and the decision is reversible in the *free → paid* direction only with the existing-holder question answered.

### 6.4 Acceptance criteria for this Phase-1 deliverable

- [x] RFC covers architecture + zero-public-local-API threat model with a verifiable five-claim list (§1.4).
- [x] Pairing protocol fully specified: 60s QR, 8-char SAS, device-bound keys, Keychain/Secure Enclave, inventory + 1-click revoke, expiry, audit (§2).
- [x] Three-tier permission matrix with Tier 3 explicitly non-delegable and a stale-token rule (§3.4).
- [x] Offline queue, SSE `Last-Event-ID` replay, stale banner, battery-friendly backoff, push policy (§4).
- [x] iPhone/iPad/Desktop viewport spec with 44px targets, safe-area, Dynamic Type, WCAG AA in both themes, zero-DOM-loss (§5).
- [x] Three follow-on Beads (M3-A/B/C) and three CEO decisions with recommendations (§6).
- [x] Mockup deck: self-contained, zero CDN, theme-toggleable, 4 screens × iPhone/iPad/Desktop (`docs/mockups/mobile-companion-m3.html`).
- [x] Hermetic test locking the contracts (`tests/test_wp_kzl_4_mobile_m3_spec.py`).
- [ ] **CEO action-card decided** → then M3-A may be claimed. *(outstanding — this is the gate)*

### 6.5 Risk register (M3-specific)

| # | Risk | L | I | Mitigation |
| --- | --- | --- | --- | --- |
| M1 | Malicious QR pairs a phone to an attacker's Den (T3) | L | H | SAS comparison is mandatory and user-confirmed (§2.2); never auto-trust a scanned host |
| M2 | Lost phone with Operator scope (T1) | M | H | Read-only default + 24h auto-expiring Operator grant (D-2 A); per-device revoke; hub-token rotation |
| M3 | Relay operator reads traffic (T4) | M | H | Signed envelopes with device-derived keys; the edge holds no key (§1.5) |
| M4 | Tier-3 action slips through on mobile | L | H | Structurally impossible — no mobile grant path exists (§3.4); negative tests required in M3-B |
| M5 | SSE reconnect duplicates or silently gaps messages | M | M | Idempotent merge by event id + explicit `resync` marker (§4.1); tests in M3-C |
| M6 | App Store 4.2 rejection (website wrapper) | M | M | Native value: push approvals, Keychain pairing, widgets, offline cache (M0 §5.4) |
| M7 | Monolith Freeze violated under delivery pressure | M | M | `check-monolith-freeze.py --strict` on every PR; all backend code in `lan_devices.py` / `push_routes.py` / `*_routes.py` |
| M8 | Contract drift between Den and app | M | M | Pin `coreVersion` + `events.schema`; refuse-and-prompt on mismatch (§4.4) |
| M9 | Notification fatigue kills the feature | H | M | Opt-in, default-off, narrow allow-list (§4.5); never notify routine progress |

---

## Appendix A — References

- **Predecessor RFC:** `docs/specs/desktop-packaging-and-mobile-companion-rfc.md` (`wp-kzl.1`) — §4.5 zero-exposure, §4.6 device registry, §5.3 M3 scope, §6.3 spend gates, checklist C
- **Code:** `packages/wolfeden/lan_hub.py` (`:37-50` token/cookie/exempt, `:152-197` storage, `:221` rotate, `:240-250` constant-time, `:312` gate) · `packages/wolfeden/server.py` (`:308` bind, `:21220-21294` H9 human session, `:27031-27182` SSE hub, `:324` ngrok domain regex) · `packages/wolfeden/permissions.py` (`:187-190` gate modes, `:2804`, `:2914` Tier-3 catalogs) · `packages/wolfeden/core-contracts.json`
- **Styles:** `packages/wolfeden/index.html` (`:147-209` dark tokens, `:212-273` light tokens) · `packages/wolfeden/css/themes.css` (`:7-10` attribute contract) · `packages/wolfeden/css/responsive-shell.css` (`:43-45` no-DOM-change, `:55-73` shadow tokens, `:104-122` keyboard offset, `:131-147` bottom bar, `:402-414` iPad band, `:420` 44px band, `:591-598` reduced motion) · `packages/wolfeden/css/impact-confirm.css` (`.wd-ic-*`)
- **Docs:** `docs/lan-hub.md` · `docs/glossary.md` §*Tier 1/2/3 Permissions* · `docs/beads-tasks.md` · `docs/audits/2026-12-20-v130-ui-cleanup-audit.md` (viewport cells) · `docs/specs/queue-triage-outbox-ordering.md` (defer/dismiss)
- **Templates:** `templates/antigravity-plugin-AGENTS.md:180` (action-card shape) · `templates/pull_request_template.md`
- **Working rules:** CLAUDE.md §2 (money/decisions), §3 (branch from remote main), §6 (reviews match risk), §10 (beads), §18 (never), §21 (legal questions logged), §22 (Monolith Freeze)
- **Beads:** `wp-kzl` (epic) · `wp-kzl.1` (M0 RFC) · **`wp-kzl.4` (this)** · `wp-kzl.2` / `wp-kzl.3` / `wp-kzl.5` · epic ref `brg_ce041f3d55`

---

*This document is the Phase-1 (mockup + architecture) deliverable for `wp-kzl.4`. It is intentionally a **design package only** — no production UI or backend code is written until the CEO action-card (§6.3) is decided and M3-A is claimed.*
