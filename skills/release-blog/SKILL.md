---
name: release-blog
description: >-
  Turn a shipped release's engineering milestones, retros, and benchmarks into
  story-first Engineering Blog posts with bespoke 16:9 mid-century editorial hero
  illustrations and dark-mode-safe SVG diagrams, then validate and publish them
  to the GitHub Wiki. Use at the end of each major release (e.g., v1.3.0,
  v2.0.0) or whenever the human owner asks to write, refresh, or publish
  release engineering blog stories.
roles: [den_lead, alpha]
---

# /release-blog — Post-Release Engineering Blog Pipeline

Turn a completed release into a flagship collection of narrative engineering blog posts
published to `docs/wiki/` and the live GitHub Wiki — calibrated to the storytelling depth
and craft of **Airbnb Tech** (*"Beyond the MLP"*), **Stripe Press**, and **The New Yorker**
tech essays.

Read [`references/style-and-visual-guide.md`](references/style-and-visual-guide.md) before
briefing writers or illustrators; it holds the full prose rubric, hero illustration prompt
template, dark-canvas SVG design tokens, and parallel delegation briefs.

## Editorial North Star

- **Story first, engineering honest.** Open with a vivid, human moment or surprising
  failure — not a changelog summary. Explain *why* a problem behaved strangely, *what*
  intuition cracked it open, and *what* surprised the team after shipping.
- **Verified evidence only.** Every latency, token count, pass rate, cost figure, and
  comparison must trace directly to git history, `CHANGELOG.md`, `docs/retros/`, or
  `benchmarks/results/`. Never invent, extrapolate, or gloss over caveats (e.g., clearly
  distinguish shipped Phase 1 work from upcoming Phase 2 work).
- **Zero code-trivia bloat.** Teach the mental model and architecture cleanly without
  drowning readers in private `_underscore` helper names, raw line numbers, commit SHAs,
  or copy-pasted stack traces.
- **Visual craft that works in both light and dark mode.** Every post pairs one bespoke
  16:9 text-free editorial hero illustration (`assets/blog-NN-hero.jpg`) with one crisp
  dark-canvas SVG architecture or data diagram (`assets/blog-NN-diagram.svg`).

## When to Run

- Immediately after tagging a major or minor release (e.g., `v1.3.0`, `v2.0.0`) once the
  release `/retro` and pre-release benchmark scorecard have landed.
- Whenever the human owner asks to write a release blog series or refresh existing
  engineering blog posts in `docs/wiki/`.

## Role Split (Editor-in-Chief Pattern)

Follow Standing Rules #1 and #5:

- **Alpha / Den Lead (Editor-in-Chief):** Mines verified facts, curates the story slate,
  dispatches parallel writers and illustrators within pack concurrency limits, performs
  the final editorial + visual QC pass, updates the Blog Index and Sidebar, commits, and
  publishes to GitHub Wiki.
- **Writer Workers (2–3 parallel Betas or Pups):** Draft 2–3 posts each plus their paired
  bespoke SVG diagrams from an evidence-backed brief.
- **Illustrator Subagents (parallel `image-generator`):** Generate 16:9 editorial hero
  illustrations using the house palette and strict zero-text rule.

---

## Step 1 — Mine Verified Release Material

Gather the raw truth for the release window before pitching a single headline:

```bash
# Release commits since previous major/minor tag
git log <prev-tag>..HEAD --oneline

# Release notes, version, retros, and benchmark scorecards
cat VERSION
head -n 120 CHANGELOG.md
ls docs/retros/ benchmarks/results/ docs/specs/
```

Also inspect existing blog numbering so new posts continue seamlessly:

- Read `docs/wiki/Blog.md` and `docs/wiki/_Sidebar.md` to find the highest existing post
  number (e.g., `Blog-09-...` -> next release starts at `Blog-10-...`).
- Build a compact **Fact Sheet** for the release: exact before/after metrics, test counts,
  benchmark scores, local `$0.00` vs avoided API spend, key design trade-offs, and post-launch
  surprises.

## Step 2 — Curate the Release Story Slate

Group related PRs and milestones into **3–6 cohesive narrative arcs** (more only for a
massive milestone release). Avoid writing one shallow post per PR; combine linked work into
a memorable engineering story.

For each candidate post, define:

1. **Working title & category** (e.g., *Performance & Reliability*, *Token Economics*,
   *Multi-Agent Ops*, *Local GPU & Harness*, *Verification & Release*, *UX & Craft*)
2. **Opening scene / hook** (the concrete moment the problem showed its teeth)
3. **Plot twist or core insight** (why the obvious approach wasn't the real answer)
4. **Verified numbers** (the 2–4 concrete figures that prove the payoff)
5. **Hero visual metaphor** (a clean, text-free scene for the 16:9 illustration)
6. **SVG diagram concept** (before/after comparison, bar chart, flow pipeline, or layered architecture)

If the release is huge or the angle on a flagship feature is ambiguous, pitch the short
slate to the human owner for a quick thumbs-up; if they already asked for the release blog
end-to-end, proceed directly to production.

## Step 3 — Parallel Production (Writers + Illustrators)

If active engineering work is running in the main checkout, cut a clean temporary git
worktree for the blog sprint so nothing collides (and remove it cleanly after merging).

1. **Dispatch parallel writers** (2–3 posts per writer) using the Writer Brief template in
   [`references/style-and-visual-guide.md`](references/style-and-visual-guide.md). Give
   each writer:
   - Exact post filenames: `docs/wiki/Blog-NN-<Kebab-Slug>.md`
   - Exact diagram filenames: `docs/wiki/assets/blog-nn-diagram.svg`
   - Exact hero filenames to reference in Markdown: `assets/blog-nn-hero.jpg`
   - Their slice of the verified Fact Sheet (forbid inventing numbers)
   - Required prev/next footer links across the full sequence
2. **Dispatch parallel `image-generator` subagents** for every post's hero illustration
   (plus an optional refreshed/new section hero if needed) using the Illustrator Brief
   template in [`references/style-and-visual-guide.md`](references/style-and-visual-guide.md):
   - Always request **16:9**, mid-century modern flat-gouache editorial art on deep
     espresso-charcoal (`#181512`) with warm amber (`#e89c52`), teal (`#64bdd6`), sage
     (`#6bc48c`), and warm cream (`#f3ece4`).
   - Always enforce **STRICTLY ZERO text, letters, numbers, words, logos, or watermarks**.
   - Copy approved outputs into `docs/wiki/assets/blog-nn-hero.jpg`.

## Step 4 — Editorial & Visual QC (Mandatory Gate)

Do **not** skip inspection before committing. As Editor-in-Chief, check every deliverable:

1. **Visually inspect every generated hero illustration** (open each image file directly):
   - Zero stray letters, garbled pseudo-text, numbers, or watermarks?
   - Cohesive warm espresso/amber/teal/sage house palette and crisp 16:9 composition?
   - Regenerate any image that fails — never ship text-artifact art.
2. **Audit every SVG diagram**:
   - Valid XML (properly escaped `&amp;`, `&lt;`, `&gt;`), clean `viewBox="0 0 900 H"`,
     `role="img"`, and descriptive `aria-label`.
   - Solid dark rounded card background (`#181512`) so it looks intentional on both GitHub
     Light and Dark mode.
   - No colliding labels, clipped text, or numbers contradicting the prose.
3. **Editorial pass on every Markdown post**:
   - Strong opening hook, organic section headings (no boilerplate templates or
     `"In Plain English"` crutches), ~4–5 min read (~650–950 words).
   - Zero private `_underscore` symbols, raw line counts, commit SHAs, or internal trivia.
   - Every metric matches the verified Fact Sheet; honest about scope and remaining work.
   - UTF-8 without BOM and LF line endings everywhere.
   - Zero secrets, API keys, live ngrok URLs, personal emails, or private paths.

## Step 5 — Update Blog Index, Sidebar & Continuity Links

1. Add a new release section at the **top** of `docs/wiki/Blog.md` (above prior release
   sections so readers see the newest release first, or chronologically if the index is
   structured as a single running series — match the existing convention in `Blog.md`)
   with numbered links, reading times, and punchy 2–3 sentence teasers featuring bolded
   verified outcomes.
2. Add every new post to `docs/wiki/_Sidebar.md` under **Engineering Blog**.
3. Stitch continuity links: update the **last post of the previous release** so its bottom
   `[Next: ... →]` link points cleanly to the first post of the new release, and verify
   every new post's `[← Previous]` · `[Engineering Blog Index](Blog)` · `[Next →]` footer.

## Step 6 — Validate, Commit & Publish Live

1. **Run the wiki validator and dry-run diff** (checks broken wiki/image links, SVG XML
   parsing, LF line endings, and public-repo secret/PII patterns):

```bash
python <wolfepack-path>/scripts/publish-wiki.py
```

Fix every reported error before proceeding.

2. **Commit & push canonical sources to the repo** (`docs/wiki/` Markdown + `assets/`):
   - Stage only the blog files and assets (never sweep unrelated untracked specs or local
     scratch files).
   - Commit with a clear summary (e.g., `Add v1.3.0 Engineering Blog stories, hero illustrations, and SVG diagrams`)
     and push to `main` (or open a PR if working on a feature branch).

3. **Publish live to GitHub Wiki** (`publish-wiki.py --push` automatically rewrites
   relative `assets/...` paths to absolute `raw.githubusercontent.com/wiki/...` URLs so
   images render cleanly on both `/wiki` and `/wiki/<Page>`):

```bash
python <wolfepack-path>/scripts/publish-wiki.py --push --message "Publish vX.Y.Z Engineering Blog stories"
```

4. **Clean up & report to the human owner**:
   - Remove any temporary blog worktree (`git worktree remove ...`).
   - Update your WolfeDen sidebar preview (`--kind done`).
   - Share the live **Blog Index URL**, 2–3 suggested "first reads" to test the vibe, the
     commit SHAs (repo + wiki), and a brief reminder to glance at light/dark rendering if
     desired.
