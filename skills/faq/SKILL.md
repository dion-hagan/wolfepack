---
name: faq
description: >-
  Capture, troubleshoot, and document recurring moments of user friction in
  WolfePack and WolfeDen. Use whenever a user hits a confusing warning,
  slowdown, permission wall, quota alert, setup snag, or workflow rough edge
  so the real-world fix is captured in docs/faq.md and the in-app WolfeDen
  Guide FAQ—and paired with a Bead when the friction should be fixed in product.
---

# Friction Capture & FAQ Curator (`faq`)

Every moment of friction a user hits is gold: it tells us either **where the product needs polish** or **where a non-obvious mechanic needs a 20-second plain-English answer**.

**Canonical sources (keep in lockstep):**
- Markdown source of truth: `<wolfepack-path>/docs/faq.md`
- In-app WolfeDen Guide FAQ: `<wolfepack-path>/packages/wolfeden/guide.html` (and any structured guide data module that feeds it)

---

## When to Invoke `/faq`

1. **Whenever the user hits an "uh, why is this happening?" moment:**
   - Annoying or persistent warning banners (e.g., Low-Spend Mode stuck on, Over-Leverage / Burn Alert firing on a safe pace, stale OAuth quota snapshots).
   - Local GPU slowdowns or stalls (e.g., Slot 2 KV thrash above 4 Pups, Basalt vs vLLM port/slot contention).
   - Unexpected HTTP/policy blocks (`403 human_approval_required`, `403 live_lead_seat_exists`, `409` busy thread, `429` bridge cooldown/hop limit).
   - Multi-provider snags (a skill visible in Claude Code but missing in Antigravity/Codex, CCR profile fallback surprises, LAN Hub pairing or Tailscale remote access confusion).
   - Git worktree or thread-state confusion (why a Beta got rotated/rebound, why a Pup stopped with `STATUS: BLOCKED`, why a thread won't reply while busy).
2. **After an incident or `/retro`:** Turn every repeated user-facing sharp edge from a retro into a crisp FAQ entry.
3. **When shipping a UX fix that removes a friction point:** Update or retire the obsolete FAQ entry in the same PR so the Guide never documents dead workarounds.

---

## Standard FAQ Entry Format

Frame every question **in the exact words a frustrated or curious user would ask**, never as internal API documentation:

```markdown
### "Why does [exact symptom in plain user words]?"
- **Category:** Getting Started | Speed & Local GPU | Spend, Quotas & Warnings | Permissions & Safety | Projects, Worktrees & Git | Skills, Providers & Remote Access
- **Quick fix:** 1–3 concrete steps with exact WolfeDen tab names, toggle labels, or CLI commands.
- **Why this happens:** Short, empathetic plain-English explanation linking to the relevant Glossary term(s) (e.g., *KV Thrash Risk*, *Low-Spend Mode*, *Tier-3 Wall*).
- **How to avoid it next time:** Recommended setting, preset, or habit that prevents the friction from recurring.
```

### Style Rules
- **Lead with the fix, not the lecture.** Put the 1-click/1-command escape hatch first; put the "why" right underneath.
- **Never blame the user.** If a warning was overly noisy or a default was confusing, say so plainly and link the recommended setting.
- **Fix the root cause when possible.** FAQ entries should not become a permanent graveyard for fixable UX bugs:
  - If the friction is a **legitimate guardrail** (e.g., Tier-3 blocking `.env` access, 4-Pup KV cap on a 32 GB GPU), document it clearly in the FAQ.
  - If the friction is a **product bug or bad default**, file a Bead (`bd create` / `#wolfepack` inbox) to fix it AND add a temporary FAQ note until the fix ships.
- **Cross-link to the Glossary & Feature Pages.** Whenever an FAQ uses a metric or WolfeDen concept, link directly to its Glossary entry and owning Feature page.

---

## Update & Verification Checklist

Whenever you discover and document a new friction moment:

1. Check `<wolfepack-path>/docs/faq.md` to see if an existing entry should be refined instead of creating a duplicate.
2. Add or update the entry in `<wolfepack-path>/docs/faq.md` (UTF-8 without BOM, LF line endings).
3. Sync the matching entry into the WolfeDen Guide FAQ (`packages/wolfeden/guide.html` or its guide data file) — or include it in a concise Bridge memo to the WolfePack project Alpha when acting as Den Lead.
4. Verify every UI label, endpoint, toggle name, and command against the live repo before saving.
