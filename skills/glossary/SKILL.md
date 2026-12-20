---
name: glossary
description: >-
  Establish, clarify, and maintain the canonical shared vocabulary between the
  Human CEO and the Den across WolfePack and WolfeDen. Use whenever defining
  UI metrics or performance terms (KV thrash risk, TPS/tok/s, burn rate, etc.),
  documenting AI/agent/multi-agent or WolfePack jargon, proactively spotting
  new or merging terms that need disambiguation, or keeping docs/glossary.md
  and the in-app WolfeDen Guide Glossary in sync as the site changes.
---

# Shared Vocabulary & Glossary Steward (`glossary`)

The Glossary serves **two jobs at once**:

1. **Empower newcomers:** Translate model-performance metrics, GPU/inference mechanics, and multi-agent jargon into plain English for someone who has used AI (maybe dabbled in agents) but has never operated an agent harness like WolfeDen.
2. **Establish a crisp CEO ↔ Den language:** Give the Human CEO and every Alpha, Beta, and Pup one unmistakable word for each concept—so instructions never misfire because two terms drifted or collided.

**Canonical sources (keep in lockstep):**
- Markdown source of truth: `<wolfepack-path>/docs/glossary.md`
- In-app WolfeDen Guide Glossary: `<wolfepack-path>/packages/wolfeden/guide.html` (and any structured guide data module that feeds it)

---

## When to Invoke `/glossary`

1. **Whenever a feature or UI change introduces a term, metric, or knob:** Adding a column, badge, warning banner, or setting (e.g., `KV thrash risk`, `tok/s`, `Burn Rate`, `Over-Leverage`, `Tier-2 Approval`) requires checking `docs/glossary.md` and updating it in the same PR.
2. **Proactively when language habits form or terms start to merge:**
   - If the CEO or agents start using a fresh shorthand repeatedly in chat, propose adding it to the Glossary.
   - If two terms begin overlapping or causing confusion (e.g., *"Pack"* used for both a Model Stack and a Project Team, or *"Rotation"* vs *"Compaction"*), **proactively ask the CEO** whether clarifying or splitting the terminology would be generally useful before locking it in.
3. **When answering "what does X mean?" or "what should we call Y?":** Check `docs/glossary.md` first so every agent gives the exact same canonical answer; if missing or fuzzy, draft an entry and confirm with the CEO.

---

## Standard Glossary Entry Format

Write every entry so a curious builder can grasp it in **under 15 seconds**:

```markdown
### Term Name (`UI Label / Abbreviation`)
- **Category:** Model Performance & GPU Metrics | Pack Hierarchy & Roles | Multi-Agent Coordination | Spend, Quotas & Safety | Harness & Workflow Primitives
- **Plain English:** One crisp 1–2 sentence definition with zero unexplained insider jargon.
- **Where you see it:** Exact WolfeDen tab, drawer, header pill, or CLI surface.
- **Why it matters / Rule of thumb:** The concrete operational decision this term informs (e.g., *"Keep local Basalt Pups <= 4 on an RTX 5090 so Slot 2 does not thrash."*).
- **Don't confuse with:** *(Include whenever a sibling term commonly collides with this one.)*
```

### Style Rules
- **Lead with plain English, not implementation internals.** Explain *what happens to your speed, budget, or workflow* before mentioning config keys or HTTP routes.
- **Include real numbers & units** for performance metrics (`tok/s`, `%`, `$/hr`, `days to reset`, `45–55% context`).
- **Disambiguate aggressively.** If a word means two slightly different things in the UI today, either clarify both senses explicitly or propose a cleaner split to the CEO.
- **Record deprecated aliases** in parentheses (`formerly: ...`) only briefly during a rename transition so agents stop using retired wording.

---

## Proactive Terminology Check Protocol (CEO ↔ Den)

When proposing a new term or untangling a collision with the CEO, keep the ask **short and decision-ready**:

1. **Name the gap or collision** in 1 sentence (*"Right now 'Pack' means both a provider/model preset and a project's agent team."*).
2. **Propose 2–3 crisp candidates** with a clear **(Recommended)** pick and 1-line rationale.
3. **Wait for the CEO's nod**, then record the ratified term in `docs/glossary.md` + the Guide Glossary so every future session inherits it.

---

## Update & Verification Checklist

Whenever you add or update Glossary terms:

1. Edit `<wolfepack-path>/docs/glossary.md` (alphabetical within each category, UTF-8 without BOM, LF line endings).
2. Sync the matching entries and inline `.term[data-tip]` tooltips in the WolfeDen Guide (`packages/wolfeden/guide.html` or its guide data file) — or dispatch a tight follow-up to the WolfePack project Alpha if you are operating as Den Lead.
3. Keep the Guide's **"Last updated"** stamp current.
4. Never invent fake metrics or UI labels — verify every metric name, default, and threshold directly against live code (`packages/wolfeden/index.html`, `fleet_planner.py`, `basalt_slots.py`, `server.py`, `thread_rotation.py`, `bridge.py`).
