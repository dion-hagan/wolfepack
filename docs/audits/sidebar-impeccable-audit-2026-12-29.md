# Left-Sidebar Impeccable Audit Report — `wp-l4a.7`

- **Date:** 2026-12-29
- **Request:** CEO P1 `brg_c66424e02a` (Bigger left-sidebar PFPs + full `pbakaus/impeccable` 5-dimension audit & fix pass)
- **Target:** WolfeDen Left Sidebar (`#projectRail`, `#appSidebar`, `.td-avatar-wrap`, `.epfp-sidebar-avatar`, `.td-presence-ring`, `#searchInput`, `#sidebarThemeToggle`, `.td-sidebar-section-toggle`)
- **Rubric:** Upstream `pbakaus/impeccable` (`audit.md` + `polish.md`, 5 dimensions, 0–4 each, `/20`)
- **Architecture:** Modular zero-monolith-bloat patch (`+2` net lines in `packages/wolfeden/index.html`)

## Audit Health Score (Before → After)

| # | Dimension | Before | After | Key Finding |
|---|-----------|--------|-------|-------------|
| 1 | Accessibility | 2/4 | 4/4 | Added `aria-label` on `#searchInput`, sidebar landmarks, synced `aria-expanded` on `.td-sidebar-section-toggle`, uniform `:focus-visible`, stronger `--muted` metadata contrast, and state-preserving `prefers-reduced-motion` |
| 2 | Performance | 2/4 | 4/4 | Replaced repaint-heavy `box-shadow` `@keyframes tdPresencePulse` with compositor-only `opacity`/`transform` pulse (`::after`), added `decoding="async"` + `loading="lazy"` on `.aspfp-img`, and `contain: layout style` on scroll lists |
| 3 | Theming | 2/4 | 4/4 | Overrode hardcoded `rgba(...)` / `#16110d` sidebar rules with pure `var(--...)` semantic tokens + `color-mix(in srgb, ...)` in Dark and Warm Parchment Light; zero literal colors in `sidebar-impeccable-polish.css` |
| 4 | Responsive Design | 2/4 | 4/4 | Raised `#sidebarThemeToggle` from `29×21px` to `min-height: 28px; min-width: 32px` (desktop) and `44×44px` (mobile/coarse pointer); enforced WCAG 2.5.8 `>= 24×24px` desktop targets, `>= 44px` mobile targets, touch scroll containment, and zero horizontal overflow at `1360px` / `1024px` / `390px` |
| 5 | Implementation Integrity | 2/4 | 4/4 | Fixed `.has-aspfp-img { overflow: hidden !important; }` clipping of `.td-presence-ring`, scaled sidebar PFPs from `20–24px` to `36px` top-level / `26px` child, and extracted all polish cleanly into modular CSS/JS files |
| **Total** | | **10/20** | **20/20** | **Acceptable (capped by P1s) → Excellent** |

**Rating bands**: 18–20 Excellent (minor polish), 14–17 Good (weak dimensions), 10–13 Acceptable (significant work), 6–9 Poor (major overhaul), 0–5 Critical (fundamental issues).

## Implementation Integrity Verdict

**Before:** **Fail** — While the incumbent Team Den design language is cohesive, three verified implementation defects broke visual polish and accessibility: (1) cramped `19–24px` sidebar avatars made portraits unreadable at 100% zoom, (2) `.has-aspfp-img { overflow: hidden !important; }` physically clipped `.td-presence-ring` off portrait corners, and (3) hardcoded color literals plus undersized interactive targets created theme-parity and mobile-usability drift.

**After:** **Pass** — All overrides are isolated in modular files (`packages/wolfeden/css/sidebar-impeccable-polish.css`, `packages/wolfeden/js/sidebar-impeccable-polish.js`) with targeted fixes in `alpha-self-pfp.css`, `emoji-pfp-picker.css`, and `alpha-self-pfp.js`, leaving `index.html` at `+2` net lines (zero DOM loss, zero monolith creep).

## Executive Summary

- **Audit Health Score:** **10/20 (Acceptable)** → **20/20 (Excellent)**
- **Total issues found:** **10** (`0` P0, `4` P1, `4` P2, `2` P3)
- **Top critical issues resolved:**
  1. **[P1]** Cramped sidebar portraits (`19–24px`) scaled to `36×36px` (top-level) and `26×26px` (child Beta/Pup rows) with face-centered `object-position: center 20%` and balanced gaps (`10px` / `8px`).
  2. **[P1]** Presence ring clipping bug on `.td-avatar-wrap.has-aspfp-img` fixed by switching container overflow to `visible` while keeping `.aspfp-img` clipped cleanly to `border-radius: 999px`.
  3. **[P1]** Missing accessible name on `#searchInput`, un-synced `aria-expanded` on `.td-sidebar-section-toggle`, and missing uniform `:focus-visible` outlines across sidebar controls.
  4. **[P1]** Undersized `#sidebarThemeToggle` (`29×21px`) failing WCAG 2.5.8 `24×24px` minimum on desktop and lacking `44×44px` mobile touch target sizing.
- **Recommended next steps:** Run visual spot-check on live desktop/mobile sessions with custom themes (e.g., Green Home Day/Night, Pink Room, Hacker Terminal) to verify user preference on portrait density.

## Detailed Findings by Severity

### P1 Major (Resolved)

1. **[P1] Cramped left-sidebar portrait size at 100% zoom**
   - **Location:** `packages/wolfeden/index.html:21593-21662`, `packages/wolfeden/css/emoji-pfp-picker.css:70-80`
   - **Category:** Implementation Integrity / Usability
   - **Impact:** At `19–24px`, portrait photos and emoji avatars were hard to recognize quickly in multi-agent threads.
   - **WCAG/Standard:** CEO P1 UX requirement (`brg_c66424e02a`)
   - **Fix Applied:** Scaled top-level `.td-avatar-wrap` and `.epfp-sidebar-avatar` to `36×36px` (`border-radius: 10px` for monograms/emoji, `999px` circle for `.has-aspfp-img`, `13px` monogram, `19px` emoji, `10px` gap, `min-height: 46px` rows) and child `.tree-children` avatars to `26×26px` (`border-radius: 8px`, `10.5px` monogram, `15px` emoji, `8px` gap, `min-height: 36px` rows).
   - **Suggested command:** `/impeccable layout`

2. **[P1] Presence-ring clipping on portrait avatars (`.has-aspfp-img`)**
   - **Location:** `packages/wolfeden/css/alpha-self-pfp.css:510-526`
   - **Category:** Implementation Integrity
   - **Impact:** `.has-aspfp-img { overflow: hidden !important; }` chopped off `.td-presence-ring` positioned at `right: -3px; bottom: -3px;`, hiding live agent working/online/blocked state.
   - **Fix Applied:** Set `.td-avatar-wrap.has-aspfp-img { overflow: visible !important; }` while clipping `.aspfp-img` cleanly to `border-radius: 999px; inset: 0; object-fit: cover; object-position: center 20%;`, and anchored `.td-presence-ring` at `z-index: 2; right: -2px; bottom: -2px; width: 11px; height: 11px;` (`9×9px` on child rows).
   - **Suggested command:** `/impeccable polish`

3. **[P1] Missing accessible names, `aria-expanded` sync, and focus rings**
   - **Location:** `packages/wolfeden/index.html:22974-23060`, `packages/wolfeden/index.html:21566-21584`
   - **Category:** Accessibility
   - **Impact:** `#searchInput` lacked an explicit `aria-label`, dynamic `.td-sidebar-section-toggle` headers could drift from `aria-expanded`, and keyboard users lacked uniform `:focus-visible` outlines.
   - **WCAG/Standard:** WCAG 2.1 SC 1.3.1, 2.4.7, 4.1.2
   - **Fix Applied:** Progressive enhancer `packages/wolfeden/js/sidebar-impeccable-polish.js` sets missing `aria-label` attributes (`#searchInput`, `#appSidebar`, `#projectRail`, filter buttons), syncs `aria-expanded` + Enter/Space handling on `.td-sidebar-section-toggle`, and marks `.td-presence-ring` as `aria-hidden="true"`. CSS adds `2px solid var(--accent, var(--claude))` `:focus-visible` outlines (`outline-offset: 2px`).
   - **Suggested command:** `/impeccable harden`

4. **[P1] Undersized `#sidebarThemeToggle` and mobile touch targets**
   - **Location:** `packages/wolfeden/index.html:23338`
   - **Category:** Responsive Design
   - **Impact:** `#sidebarThemeToggle` measured `29×21px`, below the WCAG 2.5.8 `24×24px` desktop minimum and mobile `44×44px` comfort target.
   - **WCAG/Standard:** WCAG 2.2 SC 2.5.8 (Target Size Minimum)
   - **Fix Applied:** Enforced `min-height: 28px; min-width: 32px;` on desktop for `#sidebarThemeToggle` / `#mobileThemeToggle`, `>= 24×24px` on all desktop sidebar interactive controls, and `>= 44×44px` on `@media (max-width: 768px), (pointer: coarse)`.
   - **Suggested command:** `/impeccable adapt`

### P2 Minor (Resolved)

5. **[P2] Continuous `box-shadow` repaint animation on working presence dot**
   - **Location:** `packages/wolfeden/index.html:21629-21646`
   - **Category:** Performance
   - **Impact:** Animating `box-shadow` triggers main-thread paint every frame while agents are working.
   - **Fix Applied:** Replaced with compositor-friendly `opacity` + `transform` ring animation (`::after` pseudo-element `@keyframes tdPresenceRingCompositor`) with static `prefers-reduced-motion: reduce` fallback preserving state visibility.
   - **Suggested command:** `/impeccable optimize`

6. **[P2] Hardcoded `rgba(...)` and hex colors in Team Den sidebar rules**
   - **Location:** `packages/wolfeden/index.html:21425-21741`, `packages/wolfeden/index.html:21920-22295`
   - **Category:** Theming
   - **Impact:** Literal color values risk drifting in Warm Parchment Light and custom palettes (`green-day`, `green-night`, `pink-room`, `hacker`).
   - **Fix Applied:** Overrode all affected selectors in `sidebar-impeccable-polish.css` using exclusively `var(--...)` semantic tokens and `color-mix(in srgb, var(--...) X%, transparent)`.
   - **Suggested command:** `/impeccable colorize`

7. **[P2] Low-contrast tiny `--dim` metadata labels**
   - **Location:** `packages/wolfeden/index.html:21585`, `21909-21915`, `22036`
   - **Category:** Accessibility
   - **Impact:** Section counts, filter hints, and roster empty/footer copy used `--dim` at `10–11.5px`.
   - **WCAG/Standard:** WCAG 2.1 SC 1.4.3 (Contrast Minimum)
   - **Fix Applied:** Upgraded those metadata labels to `var(--muted)` in both Dark and Warm Parchment Light themes.
   - **Suggested command:** `/impeccable colorize`

8. **[P2] Horizontal overflow risk and missing scroll containment**
   - **Location:** `#projectRail`, `#appSidebar`, `.session-list`
   - **Category:** Responsive Design / Performance
   - **Fix Applied:** Applied `max-width: 100%; min-width: 0; overflow-x: hidden;`, `contain: layout style`, `-webkit-overflow-scrolling: touch`, and `overscroll-behavior: contain` on scroll containers.
   - **Suggested command:** `/impeccable adapt`

### P3 Polish (Resolved)

9. **[P3] Missing `decoding="async"` on dynamically injected `.aspfp-img` portraits**
   - **Location:** `packages/wolfeden/js/alpha-self-pfp.js:1056-1062`
   - **Category:** Performance
   - **Fix Applied:** Added `img.setAttribute("decoding", "async")` in `alpha-self-pfp.js` and reinforced both `loading="lazy"` and `decoding="async"` via `sidebar-impeccable-polish.js`.
   - **Suggested command:** `/impeccable optimize`

10. **[P3] Unstyled scrollbar thumbs in sidebar lists**
    - **Location:** `#appSidebar .session-list`, `#appSidebar .inbox-sidebar-list`, `#projectRail .project-rail-list`
    - **Category:** Theming
    - **Fix Applied:** Added thin semantic-token scrollbar styling using `color-mix(in srgb, var(--border-strong) 75%, transparent)`.
    - **Suggested command:** `/impeccable polish`

## Patterns & Systemic Issues

- **Hardcoded colors in legacy inline blocks:** Inline Team Den rules in `index.html` accumulated `rgba(...)` and hex values. Routing all new fixes through external token-pure stylesheets prevents further drift while respecting the monolith freeze.
- **Container clipping vs. badge overlays:** Applying `overflow: hidden` directly on an avatar wrapper that also hosts status rings is a recurring trap; clipping the `<img>` itself (`border-radius: 999px`) keeps badges intact.

## Positive Findings

- Strong base theme architecture (`themes.css` + `:root[data-theme][data-color-theme="..."]`) with clean semantic tokens.
- Existing `aria-label` coverage on `#projectRail`, icon buttons, and inbox controls was already high.
- Modular JS/CSS asset loading enabled a `+2` line footprint in `index.html`.

## Recommended Actions

1. **[P1] `/impeccable layout`**: Done — Scaled sidebar PFPs (`36px` top-level / `26px` child) and balanced row rhythm.
2. **[P1] `/impeccable harden`**: Done — Added missing ARIA labels, `aria-expanded` sync, keyboard handling, and focus rings.
3. **[P1] `/impeccable adapt`**: Done — Raised `#sidebarThemeToggle` and all mobile touch targets to WCAG 2.5.8 / `44px`.
4. **[P2] `/impeccable optimize`**: Done — Switched working pulse to compositor-only keyframes, added `decoding="async"` and CSS containment.
5. **[P2] `/impeccable colorize`**: Done — Replaced hardcoded sidebar colors with semantic tokens and strengthened `--dim` metadata contrast.
6. **[P3] `/impeccable polish`**: Done — Verified unclipped presence rings, themed scrollbars, and automated static + Playwright E2E coverage.
