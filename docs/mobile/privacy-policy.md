# WolfeDen Mobile Companion — Privacy Policy

> **Bead:** `wp-kzl.5` (M4 — TestFlight / App Store readiness) · **Epic:** `wp-kzl`
> **Last updated:** 2026-12-30 · **Effective:** upon first public release (TestFlight / App Store)
> **Sources of truth:** `docs/specs/desktop-packaging-and-mobile-companion-rfc.md` (§4.5–§4.7, §5.4),
> `docs/specs/mobile-companion-m3-ux-and-relay.md` (§1–§3),
> `packages/wolfeden/lan_devices.py` (pairing registry), `packages/wolfeden/mobile_companion.py` (notification defaults).
> This document is the user-facing privacy policy referenced by the App Store Connect
> privacy-policy URL field and linked from inside the app (Settings → Privacy).

---

## 1. The short version

- **We do not collect your data.** The WolfeDen Mobile Companion has no analytics, no
  advertising SDKs, no crash-reporting services, and no accounts. It does not phone home.
- **Everything stays yours.** Your chats, task boards, files and credentials live on *your own*
  computer (your WolfeDen workstation) and on *your* phone. There is no WolfePack server in
  between — we operate **zero central relay or analytics servers** for the companion.
- **The app is a companion to software you run.** It only works with a WolfeDen hub on a
  computer you own or operate. Without your own hub, the app has nothing to connect to — by design.
- **You are always in control.** Every notification is opt-in (default off). Every paired device
  can be unlinked instantly from inside the app or from the workstation. Tier-3 (destructive,
  money, security, production) actions are **permanently forbidden** on mobile.
- **No tracking.** The app's privacy manifest declares `NSPrivacyTracking = false` with an
  empty tracking-domain list and an empty "data collected" list. That is a machine-checked
  contract, not a slogan — see `packages/mobile/PrivacyInfo.xcprivacy`.

## 2. What the app is — and what it is not

The WolfeDen Mobile Companion is an iPhone and iPad app that shows you the state of **your own**
WolfeDen hub: session dashboards, task boards (beads), agent chats, and approval prompts. It is
a *client* of the Den API running on your workstation. It is not a cloud service, not a website
wrapper, and not a standalone product: if you do not run WolfeDen on your own machine (or a
machine you operate), the app does nothing.

It is **not**:

- an account-based service (there are no accounts to create, verify, or delete);
- a data broker or telemetry pipeline (nothing about your usage is sent to us);
- a store for paid content (the app has **no in-app purchases and no paywalls** — see §10).

## 3. Local-first architecture: where your data actually lives

| Data | Where it is stored | Who can read it |
| --- | --- | --- |
| Chats, task boards, agent sessions, files | Your workstation's disk (`~/.wolfepack` and your project directories), owner-only file permissions | You (and the agent sessions you run, under the same user account) |
| Pairing registry & device tokens | Your workstation (`~/.wolfepack/lan-devices.json`, mode `0600`) + the device's iOS Keychain / Secure Enclave | You only |
| Hub LAN token | Your workstation (`~/.wolfepack/lan-hub-token.json`, mode `0600`) | You only |
| Audit trail (redacted) | Your workstation (`~/.wolfepack/lan-devices-audit.jsonl`) — never contains secrets, tokens, signatures or keys | You only |
| Notification preferences | Your workstation (per-device JSON, mode `0600`) and the app's local storage | You only |
| Device encryption key | The phone's Secure Enclave / iOS Keychain. The private key **never leaves your phone** and is never transmitted. | The phone's hardware only |

WolfePack Inc. operates **no servers** that receive, store, or process any of the above. The
network paths in §11 are direct connections between your devices (or through *your own*
tailnet), not through us.

## 4. What we collect

**Nothing.** The app collects zero telemetry, zero analytics, zero identifiers, zero location,
zero contact data, and zero content. There is no "sign up" step, no email field, no profile.
The App Store privacy nutrition labels for this app therefore read **"Data Not Collected"** for
every category, and the privacy manifest (`PrivacyInfo.xcprivacy`) declares:

- `NSPrivacyTracking`: **false** (no data used to track you or other companies' apps);
- `NSPrivacyTrackingDomains`: **empty** (no domains receive tracking data);
- `NSPrivacyCollectedDataTypes`: **empty** (no data types are collected by the app or its
  bundled code).

The only Apple APIs the app declares under required-reason rules are:

- `NSPrivacyAccessedAPICategoryUserDefaults` — reason **CA92.1**: the app reads and writes
  only its own preferences (for example, which notifications you enabled) inside the same app;
- `NSPrivacyAccessedAPICategoryFileTimestamp` — reason **C617.1**: the app inspects timestamps
  of files it created itself in its own container (for example, to expire its local offline
  cache), never other apps' data.

If this ever changes, this policy changes first, the labels change, and the manifest changes in
the same release. Silent collection is not an option we have built or shipped.

## 5. Pairing & cryptographic identity

Pairing your phone to your hub is a mutual, human-verified handshake:

1. **You start it from the workstation.** In WolfeDen Settings → Mobile Companion, the hub mints
   a **60-second, single-use pairing challenge** containing a 256-bit secret and renders a QR
   code plus a short **8-character SAS** (Short Authentication String, format `XXXX-XXXX`,
   drawn from the Crockford alphabet).
2. **Your phone generates its own identity.** The app creates an **Ed25519** key pair whose
   private key is generated and held in the device's **Secure Enclave / iOS Keychain**. Only the
   *public* key ever leaves the phone, and only during pairing.
3. **You verify the human backstop.** The app displays the *same* 8-character SAS. You compare
   the two codes and confirm they match. A QR code pointing at a hostile or mistaken hub fails
   this check — the codes will not match, and pairing aborts. The app never auto-trusts a
   scanned host.
4. **Proof of possession.** The app signs the challenge with its private key; the hub verifies
   the signature and the secret. Both sides then derive the session credentials below.

After pairing, the hub stores a **device record** (id, label, created time, last-seen time,
scopes) beside the LAN hub token with owner-only permissions. Every subsequent request is
authenticated with short-lived credentials checked against the device's current **epoch**, so
revocation fails closed immediately. An append-only, redacted audit trail records pairing,
scope changes and revocations — it never records secrets, tokens, signatures or keys.

## 6. How long credentials last

| Credential | Lifetime | Notes |
| --- | --- | --- |
| Pairing challenge | **60 seconds**, single use | Also capped at 3 failed attempts per challenge |
| Session token | **15 minutes** | HMAC-SHA256, sent as a Bearer token; silent refresh before expiry |
| Refresh token | **30-day sliding**, **90-day absolute maximum** | Single-use: every refresh rotates it. Reuse of an old refresh token revokes the whole device session (theft detection) |
| Operator scope | **opt-in, 1–24 hours** (default 24 h) | Grants Tier-2 approvals only; auto-downgrades to read-only when it expires |

There is no credential that lives forever, and no credential that can outlive a revocation:
revoking a device bumps its epoch, which instantly invalidates every session token and refresh
token ever issued for it.

## 7. What the app can do on your behalf (permission tiers)

The mobile app is a *projection* of the workstation's tier model, and it is deliberately weaker:

- **Read-only (the default).** Every newly paired phone starts read-only: it can view
  dashboards, sessions, task boards and chats. It cannot change anything.
- **Operator (optional, time-boxed, 24 h max).** You can explicitly grant a paired phone a
  time-limited Operator scope from the workstation. While active, the app may perform a small,
  allow-listed set of Tier-2 actions: approve or reply to an agent session, close or update a
  task (bead), post a memo, or decide a card. Everything not on that allow-list is denied
  fail-closed. Operator scope auto-expires (max 24 hours) and can be downgraded at any time.
- **Tier-3 is permanently forbidden on mobile.** Destructive operations, data deletion, money
  and billing, sign-in/security changes, production actions, secrets, and configuration changes
  **cannot be granted to a phone at all** — not by you, not by an agent, not by a future
  update. The pairing registry structurally excludes Tier-3/admin scopes, and the server
  refuses Tier-3 routes for device tokens with `403 mobile_tier3_forbidden` before any queue or
  retry can replay them. This is a hard architectural rule, not a setting.

## 8. Notifications (opt-in, default off)

Every notification category is **off by default** and must be enabled by you, per device, in
the app's settings:

| Setting | Default |
| --- | --- |
| Notifications master switch | **Off** |
| P0 incident alerts | **Off** |
| Tier-2 approval prompts | **Off** |
| Milestone / ship events | **Off** |
| Respect quiet hours | On (when notifications are enabled) |

Push delivery (Apple APNs) is used only to carry notifications *you* enabled, from *your* hub,
to *your* phone. The APNs device token identifies a device on Apple's push network; it is not
linked to any identity of yours, because no identity exists (there are no accounts). If you
disable notifications, the app stops delivering them immediately; the preference is stored on
your workstation with owner-only permissions and on the device.

## 9. Unlinking a device & deleting data (App Store Guideline 5.1.1(v))

Because the companion creates **no accounts** and stores **no data on any WolfePack server**,
there is no server-side account to delete. What Guideline 5.1.1(v) requires — immediate,
self-service removal of a device and its credentials — is provided three ways:

1. **From inside the app (self-service, immediate):** *Settings → Unlink this device* calls
   `POST /api/mobile/me/revoke` on your hub. The hub deletes the device record, bumps the
   device epoch (killing every session and refresh token instantly), and writes a redacted
   audit line. The app then clears its Keychain-stored credentials and returns to the pairing
   screen. No confirmation from us is needed — you cannot be waited on, because there is no
   "us" in the loop.
2. **From the workstation (single device):** WolfeDen Settings → Mobile Companion lists every
   paired device with its label and last-seen time. Revoking a device requires typing its
   label to confirm (type-to-confirm), then deletes the record and bumps the epoch — the lost
   or retired phone loses access immediately.
3. **From the workstation (emergency, all devices):** rotating the LAN hub token (or the
   revoke-all-devices action) kills **every** paired device and session at once. Use this if a
   phone is lost or stolen and you cannot reach the settings UI. Re-pair trusted devices
   afterwards.

**Data deletion.** Unlinking removes the device's registry entry and all of its credentials
from your workstation. Because no copy of your content ever left your workstation or phone,
unlinking *is* the complete deletion path: there is no residual data held by anyone else.
Deleting your WolfeDen state on the workstation (the `~/.wolfepack` directory and your project
directories) removes everything locally; the app then has no hub to pair with.

## 10. Payments & in-app purchases

The companion is **free**. It contains **no in-app purchases, no paywalls, no subscriptions
sold in-app, and no digital goods offered for purchase inside the app**. There is nothing to
buy, because there is nothing we sell through the app.

WolfePack's paid services (if any are introduced) are decided by the project owner and, where
they exist, are handled **web-side** (for example via Stripe on the wolfepack.dev website), not
through Apple's purchase system. Any such decision is documented before it is built (CEO gate
G4 in the release playbook), and this policy is updated in the same release. The app will
never gate core functionality behind an in-app payment.

## 11. Network paths (how your phone reaches your hub)

The companion never asks us to relay anything, and your hub never listens on the public
internet:

- **Direct LAN (default, zero spend).** The phone and the hub are on the same network. The hub
  is discovered over Bonjour (`_wolfeden._tcp`) and the phone asks your permission for local
  network access (iOS `NSLocalNetworkUsageDescription`). Traffic stays on your LAN. The hub's
  token gate is fail-closed for every non-loopback caller.
- **Tailscale tailnet (recommended for off-LAN, zero spend).** Your devices join *your own*
  WireGuard tailnet; the hub still binds loopback or your pinned tailnet address. No inbound
  port is opened on your machine beyond what Tailscale itself manages, and Tailscale is a
  separate service you control with your own account.
- **Optional relay (off by default, owner-gated).** Only if the project owner explicitly funds
  and approves a relay path, the hub makes an **outbound-only** connection to an edge it dials
  out to. The relay is a dumb pipe: payloads are end-to-end framed so the edge cannot read
  them, the relay never holds a decryption key, never persists payload bodies, and never
  exposes an unauthenticated route back into your hub. If the relay is down, your desktop
  experience is unaffected. This path is **off** unless you enable it, and any future
  implementation will be disclosed here first.

In every path, your workstation's Den API is never bound to a public interface by default.

## 12. Children's privacy

The app is a productivity companion for adults who run software; it is not directed to
children, collects no data from anyone, and contains no age-gated content. We have no way to
know — or to need to know — who pairs a device, because no identity is collected.

## 13. Changes to this policy

If any practice described here changes (for example, an opt-in crash-reporting service were
ever introduced — which would require a new owner decision first), this policy is updated
**before** the change ships, the App Store privacy labels are updated in the same submission,
and the privacy manifest in the app bundle is updated to match. The "Last updated" date at the
top of this document always reflects the current text. Past versions are kept in the project
repository's history.

## 14. Contact & security disclosure

- **Support:** the in-app Settings → Support screen and the project's GitHub repository
  (issues and discussions). For anything privacy- or security-related, prefer the channels
  below.
- **Security disclosure:** email **security@wolfepack.dev**, or use **GitHub Security Advisories** on the repository (private vulnerability reporting). We acknowledge reports promptly and follow the project's incident-response process. Do not include secrets, tokens or private keys in reports — reference file paths and line numbers instead.
- **Privacy questions:** any of the channels above. Because we collect nothing, most privacy
  questions are answered by §3–§5 of this policy: your data is on your devices, and you hold
  the keys.

---

*This policy describes the WolfeDen Mobile Companion as specified by beads `wp-kzl.4` (M3
companion) and `wp-kzl.5` (M4 readiness). Implementation sources: `packages/wolfeden/lan_devices.py`,
`packages/wolfeden/lan_devices_routes.py`, `packages/wolfeden/mobile_companion.py`,
`packages/wolfeden/lan_hub.py`.*