## At a Glance

**Frontier cloud** providers run massive closed or flagship models in corporate datacenters, billing you either by flat-rate subscription quota or by **tokens**—the tiny word-piece units that work just like a spinning utility meter. **WolfePack** treats AI compute like Dion's **Electricity Question** for a modern house: rooftop **solar** (your local silicon), **batteries** (flat-rate subscriptions saved for peak moments), and a **backup generator** (low-cost API spillover)—routing **80%+ of routine work** locally or to fast low-cost models while renting frontier brains strictly for hard reasoning.

## Mental Model & Story

Every word an AI reads or writes gets sliced into **tokens**—roughly three-quarters of a word each. On a metered **frontier cloud** API, every prompt, every giant file re-read, and every reply spins that meter forward. Send a 40,000-line file back and forth twenty times inside a single chat box and you are leaving the stove, dryer, and patio heaters roaring all afternoon just to boil one cup of tea.

That is Dion's **Electricity Question**: *If you could choose how to power a workshop, would you buy 100% of every watt from one monopoly utility that spikes rates at peak hour—or would you put solar on the roof, keep batteries for evening surges, and wire an automatic backup generator for storms?*

The exact same physics apply to AI:

- **Your local silicon is rooftop solar.** Already installed on your desk, humming through daylight and overnight coding batches with **zero per-token API fees** (only the household electricity you actually draw). It handles the steady, repetitive bulk work—targeted edits, unit tests, lint loops, routine reviews, and codebase scouting.
- **Your flat-rate frontier subscriptions are your batteries.** Stored, predictable capacity (Claude, Antigravity / Neon, Codex) measured in **`%` of a weekly or rolling window**, NOT raw cash. You discharge them deliberately on the **~10–15%** of turns where top-tier reasoning actually pays for itself: system architecture, gnarly debugging, security audits, and cross-system planning.
- **Low-cost API spillover is your automatic backup generator.** When local slots fill up or a subscription approaches its weekly ceiling, automatic failover routes overflow along lean cloud specialists (such as Flash or budget open-weight APIs) measured in **real cash (`$`)**—keeping your workshop running smoothly through storms without surprise $500 flagship bills.

Equally important is **cost honesty**. WolfePack refuses to blur these three currencies into one flattering fake total. Plan quota `%`, real out-of-pocket API cash `$`, and free local runs stay cleanly separated—and hypothetical *"API-equivalent dollars avoided"* live strictly inside tooltips so you always know what actually left your bank account and what stayed on your desk.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Keep frontier brains on strategy, not grunt work.** Let an Alpha running a frontier model design, delegate, and review—sending focused 1–3 file implementation loops to local or low-cost Pups.
2. **Shrinking context cuts the meter faster than switching providers.** Use symbol indexes (`source-index`) and batched scripts (`codeexec`) so agents read a 60-line map instead of photocopying a 40,000-line file every turn.
3. **Track all three currencies separately.** Check `Command → Usage` to monitor weekly subscription `%` (plan quota), real OpenRouter/API cash `$`, and local run counts without lumping them together.
4. **Simulate before you scale.** Open [Simulations](/docs/concepts/simulations) before doubling parallel work so your `Days to 100%` stays safely ahead of `Days to Reset`.

## Rules of Thumb

- **Default to hybrid routing (`80%+` routine work local or Flash).** Save frontier cloud reasoning for the hard 10–15% of decisions where it genuinely multiplies quality.
- **Never hide real usage behind footnotes.** Moving off one provider only counts as a win when you track *every* replacement provider alongside shipped commits and actual output quality.
- **Separate `%` quota from `$` cash.** Knowing your exact out-of-pocket spend keeps experiments fearless and prevents end-of-month shocks.
- **Respect your cache hit rate.** Warm threads that reuse prior context slash both token meter spin and wait time by 5–10× compared to constantly cold-starting fresh chats.

## Related Concepts

Learn how to run routine work without per-token fees in [Local Silicon & Open-Weight Models](/docs/concepts/local-silicon-open-weight), forecast quota runway in [Simulations](/docs/concepts/simulations), see how bounded workers carry out delegated tasks in [Pup](/docs/concepts/pup), and understand why owning your orchestration layer keeps every provider interchangeable in [Agent OS, Runtime & Harness Sovereignty](/docs/concepts/agent-os-runtime).
