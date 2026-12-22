# WolfeDen 5 Custom Themes (6 Backgrounds) — UI/UX & Engineering Spec (`wp-l4a.1`)

- **Initiative:** `wp-l4a` — 5 Custom Themes (6 BGs) & Alpha Self-Generated PFPs (Nano Banana)
- **Owner:** Sable (`@sable` · UI/UX Alpha)
- **Status:** CEO Approved (2026-12-22) · Static WebP assets generated & QC-verified
- **Monolith Freeze Contract (`wp-8zf.2`):** All theme CSS and JS live in extracted `packages/wolfeden/css/themes.css` and `packages/wolfeden/js/themes.js`, with static routes in `packages/wolfeden/routes_static.py` and build-time assets in `packages/wolfeden/assets/themes/*.webp`. Only minimal boot/link/delegation hooks touch `packages/wolfeden/index.html`.

---

## 1. Architecture & Attribute Contract

To guarantee **zero regression** across all existing Classic, Team Den, Tasks, Guide, and HTML Report Card light/dark rules:

- **`data-theme="dark|light"`** (plus `.theme-light` / `body.light`) continues representing the **base color scheme** (`light` or `dark`).
- **`data-color-theme="<id>"`** is an orthogonal attribute on `<html>` carrying the active custom color theme (`green-day`, `green-night`, `pink-room`, `hacker`, `christmas`, `kanagawa`; omitted or `"default"` for classic Obsidian Dark / Warm Light).
- **`data-theme-bg-opacity="off|subtle|rich"`** controls the calm wallpaper veil opacity (`0`, `0.16` default, `0.28` rich).
- **Persistence:** `localStorage` keys `wolfeden_color_theme` and `wolfeden_theme_bg_opacity`, synchronized across tabs via `storage` events and applied in the pre-paint `<head>` boot script to eliminate FOUC.
- **Smart Dark/Light Toggle Behavior:** Clicking existing `[data-wolfeden-theme-toggle]` while on `green-day` flips directly to `green-night` (and vice versa). Clicking it on any single-scheme custom theme returns cleanly to the toggled base Dark/Light theme (`default`).

---

## 2. Canonical Design Tokens (All 6 Variants · WCAG AA/AAA Verified)

| Token | `green-day` (Light) | `green-night` (Dark) | `pink-room` (Light) | `hacker` (Dark) | `christmas` (Dark) | `kanagawa` (Dark) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Base Scheme** | `light` | `dark` | `light` | `dark` | `dark` | `dark` |
| `--bg` | `#f9fbf8` | `#1c2621` | `#fff9fb` | `#070b09` | `#140f12` | `#16161d` |
| `--sidebar` | `#eff5ee` | `#151e1a` | `#fff0f6` | `#040806` | `#0f0b0d` | `#111118` |
| `--surface` | `#e8f1e7` | `#23302a` | `#ffe4ef` | `#0f1713` | `#22181c` | `#223249` |
| `--surface-2` / `--elevated` | `#ffffff` | `#2b3b34` | `#fff4cc` | `#14211b` | `#2c1f24` | `#2a3d59` |
| `--hover` | `#ddebe0` | `#32453c` | `#ffd6e7` | `#192a22` | `#35252b` | `#314766` |
| `--border` | `#cde0cb` | `#34483e` | `#f5c2d8` | `#1d3528` | `#3e2b33` | `#344a69` |
| `--border-strong` | `#9bb999` | `#4a6558` | `#e697ba` | `#2e5741` | `#5d404b` | `#4b6991` |
| `--text` | `#1d2e22` | `#edf3ee` | `#432133` | `#dff7ea` | `#f6efe7` | `#dcd7ba` |
| `--muted` | `#47604f` | `#a6bab0` | `#784861` | `#86b89e` | `#c6b4ab` | `#b0ae9d` |
| `--dim` | `#627b6a` | `#7d9689` | `#94657d` | `#5c8a73` | `#99847b` | `#868996` |
| `--accent` / `--claude` | `#3f6b47` | `#d9a95b` | `#c93d79` | `#00e676` | `#d9a657` | `#7e9cd8` |
| `--accent-2` (secondary) | `#5e8f66` | `#8bc4a3` | `#e86a9e` | `#22d3ee` | `#9e2f40` | `#c34043` |
| `--ok` | `#267343` | `#6bc48c` | `#257c58` | `#00e676` | `#5fb082` | `#82a874` |
| `--warn` | `#9c6411` | `#e3b868` | `#a8630f` | `#facc15` | `#e5b96a` | `#dca561` |
| `--danger` | `#b53b3b` | `#e27a78` | `#c23254` | `#ff5c72` | `#e66e7b` | `#c34043` |
| **Meta `theme-color`** | `#eff5ee` | `#1c2621` | `#fff0f6` | `#070b09` | `#140f12` | `#16161d` |

### Subtle Theme Flairs (Zero Visual Noise)
1. **Green Home (Day & Rainy Night):** Quiet botanical hairlines, matcha sage card tint (Day) / warm lamp-amber focus ring (Rainy Night), 11px soft card radii.
2. **Pink Room (Kawaii):** Butter-cream `#fff4cc` secondary callout highlights, subtle `1px dashed` rose section dividers, 15px soft pill-rounded card radii.
3. **Hacker Terminal:** Crisp technical `6px` radii, monospace metadata accent, subtle phosphor emerald active focus ring, zero scanlines/glare.
4. **Christmas Wolfe Den:** Warm candlelight gold hairline active border sheen, mulled crimson (`#9e2f40`) & winter pine (`#2c5e44`) semantic badge pair.
5. **Kanagawa Great Wave:** Ukiyo-e sumi-ink borders, crystal-blue active indicator, hanko-seal red (`#c34043`) unread/alert dot.

---

## 3. Build-Time Static WebP Chat Backgrounds (`packages/wolfeden/assets/themes/`)

All 6 assets are `1920×1080` WebP generated via Antigravity Nano Banana (`$0` OpenRouter spend), art-directed with decorative storytelling framed along the outer edges and a calm, uncluttered center for crisp chat readability (`400.9 KB` combined):

| Theme ID | File | Size | Scheme | Reference / Art Direction |
| :--- | :--- | ---: | :--- | :--- |
| `green-day` | `assets/themes/green-home-day.webp` | 112.2 KB | Light | Sunlit botanical conservatory windowsill inspired by `image-20261222-114104-95eea9.png` |
| `green-night` | `assets/themes/green-home-night.webp` | 80.2 KB | Dark | Rainy-night greenhouse window, warm brass desk lamp & glowing firefly terrarium |
| `pink-room` | `assets/themes/pink-room.webp` | 32.3 KB | Light | Dreamy pastel bunting, clouds & ribbons inspired by `image-20261222-114118-41b95d.png` |
| `hacker` | `assets/themes/hacker-terminal.webp` | 24.0 KB | Dark | Matte CRT obsidian micro-grid with corner emerald/cyan radar & circuit geometry |
| `christmas` | `assets/themes/christmas-den.webp` | 77.0 KB | Dark | Nordic candlelit stone hearth framed by spruce boughs, winter berries & golden bokeh |
| `kanagawa` | `assets/themes/kanagawa-wave.webp` | 75.1 KB | Dark | Ukiyo-e sumi night sky, pale parchment moon, distant Mt. Fuji, Great Wave & red hanko dot |

---

## 4. Sandboxed HTML Report Card Propagation Contract (`wp-l4a.2`)

- `getWolfeDenReportThemeTokens(theme)` delegates to `window.WolfeDenThemes.getReportThemeTokens(theme)` whenever loaded.
- `WolfeDenThemes.getReportThemeTokens(theme)` returns the exact active custom theme's token map (`bg`, `surface`, `surface2`, `border`, `borderStrong`, `text`, `muted`, `dim`, `accent`, `ok`, `warn`, `danger`, `colorScheme`) for **both** Light and Dark custom themes, then `syncHtmlReportCardThemes()` broadcasts `{ type: "wd-html-report-theme", cardId, theme, tokens }` to every inline report card iframe, expanded modal iframe, and Visual Output Inbox preview iframe.

---

## 5. Static Route & Security Fencing (`routes_static.py`)

- Add `CSS_DIR = HERE / "css"` in `server.py` (1-line constant alongside `JS_DIR`).
- In `packages/wolfeden/routes_static.py`:
  - `GET /css/<name>`: strictly fenced `.css` files from `srv.CSS_DIR` (`text/css; charset=utf-8`, `cache_control="no-cache"`).
  - `GET /assets/themes/<name>`: strictly fenced allowlisted image assets (`srv.ASSET_CONTENT_TYPES`, including `.webp` -> `image/webp`) from `srv.ASSETS_DIR / "themes"` (`cache_control="public, max-age=86400"`).
  - Preserve strict `_safe_filename()` traversal checks (rejects `..`, slashes, percent-encoded traversal, unknown extensions).
