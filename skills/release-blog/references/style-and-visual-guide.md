# Editorial, Illustration & SVG Visual Guide (`release-blog`)

Reusable style guide and delegation templates for the WolfePack Engineering Blog.
Calibrated to the narrative depth of **Airbnb Tech** (*"Beyond the MLP"*), **Stripe Press**,
and **The New Yorker** engineering stories.

---

## 1. Prose & Storytelling Rubric

### Target Voice & Calibration
- **Audience:** Curious Staff Engineers *and* sharp technical leaders who want the real
  engineering story — not marketing fluff and not a line-by-line code diff.
- **Length:** **4–5 min read** (~650–950 words per post). Tight, rhythmic, zero filler.
- **Voice:** First-person plural ("we") anchored by the Editor-in-Chief byline
  (e.g., `*By 🦊 Sara · Token Economics · 4 min read*`). Warm, candid, witty, proud of
  good craft, and honest about bugs and false starts.

### Organic Story Arc (Never a Rigid Template)
Every post should flow naturally through five beats using **story-specific headings**
(never copy-pasting generic headings like `## The Problem` / `## In Plain English` /
`## The Solution` / `## Results` across posts):

1. **The Opening Scene:** Drop the reader into a real moment — checking the dashboard from
   a coffee shop, watching an agent photocopy half a codebase, auditing 400 local GPU runs
   expecting model failure and finding a surprise.
2. **The Complication / False Lead:** Explain why the naive diagnosis or trendy instinct
   ("let's build a heavy MCP server!") was wrong or incomplete. Use one crisp, memorable
   analogy (a librarian without bookmarks, a five-chair waiting room, a 4 KB coffee-mug
   exhaust pipe) when it genuinely clarifies the mechanism.
3. **The Architectural Turn:** Show the clean core idea — the mental model, data flow,
   boundary, or invariant — in plain, concrete engineering prose. Pair with **Figure 1**
   (the bespoke SVG diagram) right where the visual unlocks instant understanding.
4. **The Verified Payoff:** Deliver the real measured before/after numbers (bolded cleanly,
   honest about scope, caveats, and what's still Phase 2).
5. **What Surprised Us After Launch:** Close with 1–2 real lessons or operational
   surprises that only showed up in live use — plus a crisp closing line.

### Do / Don't Checklist

| Do | Don't |
|---|---|
| Open with a concrete scene or engineering mystery | Open with "In release vX.Y.Z, we implemented..." |
| Use vivid, post-specific `##` section headings | Repeat a mechanical 4-section template or `In Plain English` boxes |
| Cite verified before/after numbers and real benchmarks | Invent numbers, exaggerate gains, or hide Phase 1 vs Phase 2 caveats |
| Name real user-facing concepts, tools, and protocols (`howl logs -f`, `listen(5)`, `source-index`) | Dump private `_underscore` helpers, line counts (`lines 1402–1488`), or raw commit SHAs |
| Keep code references conceptual and scannable | Paste walls of boilerplate code or raw tracebacks |
| Keep Markdown UTF-8 (no BOM), LF endings, clean footer nav | Include secrets, live `ngrok` hostnames, emails, or local machine PII |

### Post Header & Footer Format

```markdown
# <Memorable Story Title>

*By 🦊 Sara · <Category> · <4–5> min read*

![<Descriptive editorial alt text>](assets/blog-NN-hero.jpg)

<Opening scene...>

...

![<Descriptive diagram alt text>](assets/blog-NN-diagram.svg)

*Figure 1. <One-sentence takeaway caption tied directly to the narrative.>*

...

---

[← Previous: <Short Prev Title>](Blog-MM-Prev-Slug) · [Engineering Blog Index](Blog) · [Next: <Short Next Title> →](Blog-PP-Next-Slug)
```

*(Omit `← Previous` on Post 01 and `Next →` on the newest final post.)*

---

## 2. Bespoke 16:9 Editorial Hero Illustrations

### House Art Direction
- **Style:** Mid-century modern editorial illustration in the style of **Stripe Press**,
  **The New Yorker**, and **Airbnb Tech** blog artwork — rich flat-gouache brush textures,
  crisp geometric shapes, subtle paper grain, warm dramatic lighting.
- **Aspect Ratio:** `16:9` wide landscape header.
- **Format & Location:** `docs/wiki/assets/blog-nn-hero.jpg` (target ~450–750 KB JPEG).
- **House Palette:**
  - Deep espresso-charcoal ground: `#181512`
  - Warm amber / brass glow: `#e89c52`
  - Luminous teal / blueprint cyan: `#64bdd6`
  - Sage emerald accent: `#6bc48c`
  - Warm cream / ivory highlights: `#f3ece4`
- **Recurring Motifs (use playfully, not mechanically in every image):** A clever stylized
  fox (🦊 Sara), nimble wolf pups wearing tiny brass workshop goggles, drafting tables,
  brass pressure gauges, architectural pavilions, luminous index cards, precision calipers.
- **CRITICAL ZERO-TEXT RULE:** Every prompt must explicitly forbid **all** text, letters,
  numbers, words, labels, logos, dial numerals, and watermarks anywhere in the image. Pure
  visual art only.

### Illustrator Subagent Brief Template

```text
Generate a wide 16:9 editorial blog header illustration for an engineering story about
<1-sentence story summary>.

Visual concept: Mid-century modern editorial illustration (Stripe Press / New Yorker /
Airbnb Tech style) with rich flat-gouache textures, crisp geometric shapes, and subtle
paper grain on a deep espresso-charcoal background (#181512). Palette: warm amber
(#e89c52), luminous teal (#64bdd6), sage emerald (#6bc48c), and warm cream (#f3ece4).
Scene: <concrete visual metaphor with strong left-to-right or focal composition>.
Warm, clever, story-driven editorial mood.

CRITICAL: Strictly ZERO text, ZERO letters, ZERO numbers, ZERO words, ZERO labels, ZERO
logos, and ZERO watermarks anywhere in the image (not even on dials, papers, signs, or
screens). Pure visual art only.

Return the exact absolute path of the saved image file.
```

### Visual QC Gate (Mandatory Before Committing)
Open every generated image via `read_file` and verify:
1. Zero stray text, pseudo-letters, numbers, or corner watermarks.
2. Matches the `#181512` espresso-charcoal + amber/teal/sage family so the whole blog looks
   like one cohesive editorial publication.
3. Sharp subject silhouette and clean 16:9 framing (no awkwardly cropped heads or edges).

---

## 3. Dark-Mode-Safe Bespoke SVG Diagrams

`wolfepack.dev` (compiled from `docs/wiki/` via `site/build.py`) renders posts in both
Light and Dark themes. Never use transparent SVG backgrounds or thin black lines that
vanish in dark mode — always build every diagram on a self-contained rounded dark
editorial card (`#181512`).

### SVG Design Tokens

| Role | Hex | Usage |
|---|---|---|
| Outer Card Canvas | `#181512` | Root `<rect width="900" height="H" rx="16" fill="#181512"/>` |
| Inner Panel / Container | `#201c18` | Sub-panels, chart frames (`stroke="#3a332b"`) |
| Divider / Subtle Grid | `#2d2721` | Horizontal dividers, subtle rules |
| Problem / Before Card | `#261c1b` / `#321e1d` | Border & bar `#e06c65`, soft coral text `#f29b95` |
| Solution / After Card | `#192522` / `#192c23` | Border & badge `#6bc48c`, soft sage text `#8ce0ab` |
| Key Metric / Flow Accent | `#64bdd6` / `#89d4ea` | After-bars, latency/speed readouts, pipelines |
| Highlight / Callout / Arrow | `#e89c52` | Connectors, arrows, callout banner border (`#1a2621` / `#2e2318`) |
| Primary Headline Text | `#f3ece4` | Titles, bold headings |
| Body Text | `#dfd5ca` / `#d2c8bc` | Descriptions, legend labels |
| Muted Subtitle | `#a89d90` | Subtitles, secondary annotations |

### SVG Engineering Rules
- **Canvas:** `viewBox="0 0 900 H"` (typical `H` = `380`–`480`), `xmlns="http://www.w3.org/2000/svg"`,
  `role="img"`, and a clear `aria-label="..."`.
- **Fonts:** Use system-safe stacks only (`system-ui, -apple-system, sans-serif` for prose;
  `ui-monospace, monospace` for numbers, badges, and command names).
- **XML Safety:** Escape `&` as `&amp;` and `->` as `-&gt;` so `xml.etree.ElementTree`
  parses every SVG with zero errors before building `site/build.py` for `wolfepack.dev`.
- **Anti-Overlap Layout Discipline:**
  - Leave >= 16 px horizontal padding inside boxes and >= 12 px vertical gap between rows.
  - Keep titles `font-size="18"`, subtitles `12`, card titles `12`, body lines `10.5–11`
    (<= 58 chars inside a 400 px card; <= 95 chars full-width).
  - Prefer 2-column before/after comparisons, horizontal metric bar charts with right-aligned
    savings pills, or clean 3–4 stage left-to-right pipelines over cramped spaghetti graphs.

---

## 4. Parallel Writer Brief Template

Use this when dispatching a Beta or Pup writer for a 2–3 post slice:

```text
You are drafting Posts <NN–MM> for the WolfePack <vX.Y.Z> Engineering Blog.

Read `<wolfepack-path>/skills/release-blog/references/style-and-visual-guide.md` and one
existing polished post (e.g. `docs/wiki/Blog-02-Token-Frugal-Tooling.md` and
`docs/wiki/assets/blog-02-diagram.svg`) to match the exact voice, visual token system, and
storytelling craft.

Deliverables (UTF-8 without BOM, LF line endings):
1. `docs/wiki/Blog-NN-<Slug>.md` + `docs/wiki/assets/blog-nn-diagram.svg`
   - Verified facts ONLY: <paste exact metrics, dates, caveats>
   - Hero image path to reference: `assets/blog-nn-hero.jpg`
   - Footer links: Prev=<...> | Index=Blog | Next=<...>
2. ...

Hard rules:
- Story-first prose (Airbnb Tech "Beyond the MLP" caliber), 4–5 min read (~650–950 words).
- Organic narrative headings (no robotic 4-section templates or "In Plain English" boxes).
- Zero private `_underscore` symbols, raw line numbers, commit SHAs, or unverified metrics.
- Every SVG must use the #181512 dark card canvas, pass `xml.etree.ElementTree.parse`, and
  have zero clipped or overlapping labels.
- Do not commit, merge, or deploy to `https://wolfepack.dev` (and do not run retired
  `publish-wiki.py --push`); Editor-in-Chief handles final QC, index/`_STORY_PUBLISH_DATES`
  updates, PR merge, and live DigitalOcean App Platform deployment.
```
