"""Editorial inline SVGs and SSR simulator mounts for `/docs/concepts/*`.

All markup is zero-CDN, strict-CSP compliant (no inline `<script>` and no inline
`style="..."` attributes), and theme-aware via CSS classes defined in
`site/static/styles.css`.
"""

from __future__ import annotations

import html


def render_concept_visual(
    *,
    visual_kind: str,
    visual_id: str,
    visual_focus: str = "",
    concept_title: str = "",
) -> str:
    """Return the HTML block for either an interactive simulator mount or editorial SVG."""
    if visual_kind == "interactive":
        return _render_simulator_mount(visual_id, visual_focus, concept_title)
    return _render_editorial_diagram(visual_id, concept_title)


def _render_simulator_mount(visual_id: str, visual_focus: str, concept_title: str) -> str:
    meta = {
        "kv-thrash": (
            "Interactive Simulator · RTX 5090 32 GB VRAM",
            "KV Thrash Simulator",
            "Slide local Basalt concurrency from 1 to 8 Pups to see why the 2B / 2R (4-slot) cap stays fast while slot 5+ collapses throughput.",
        ),
        "pulse-window": (
            "Interactive Timeline · :00 / :30 Release Checkpoint",
            "Pulse Window Scrubber",
            "Scrub across a 30-minute Pulse cycle to watch Sprint, Wind-Down (-5m), Lock Drain (+3m grace), and 7.4s Auto-Resume.",
        ),
        "pack-hierarchy": (
            "Interactive Org Explorer · Click Any Tier",
            "Pack Hierarchy Explorer",
            "Inspect authority, model budget, isolation fence, and delegation handoffs across Den Lead, Alpha, Beta, and Pup.",
        ),
        "fleet-runway": (
            "Interactive Forecast · Quota & Cloud Spillover",
            "What-If Fleet Runway Slider",
            "Adjust active Betas and $0 local GPU offload share to see whether your plan quota safely outlasts the weekly reset.",
        ),
        "bead-dag": (
            "Interactive Dependency Graph · Click Any Bead",
            "Bead DAG State Flow",
            "Click Beads to cycle open, in_progress, blocked, and closed states and watch downstream blockers and the Initiative rollup react live.",
        ),
        "permission-router": (
            "Interactive Hierarchy & Gate 0 Flow",
            "Permissions & Guardrails Simulator",
            "Slow the speed slider to read every step: work flows down the hierarchy, blocked calls climb up for approval, and approvals shoot directly back via :4100 — across Autonomous In-Fence, Strict Allow-List, Human-Only, New Alpha /init, and YOLO Mode.",
        ),
    }
    kicker, heading, subtitle = meta.get(
        visual_id,
        ("Interactive Visual", concept_title or "Interactive Simulator", ""),
    )
    focus_attr = (
        f' data-sim-focus="{html.escape(visual_focus, quote=True)}"'
        if visual_focus
        else ""
    )
    return (
        f'<section class="concept-sim" data-concept-sim="{html.escape(visual_id, quote=True)}"'
        f'{focus_attr} aria-label="{html.escape(heading, quote=True)}">'
        '<div class="concept-sim-head">'
        f'<span class="concept-sim-kicker">{html.escape(kicker)}</span>'
        f'<h3 class="concept-sim-title">{html.escape(heading)}</h3>'
        f'<p class="concept-sim-sub">{html.escape(subtitle)}</p>'
        "</div>"
        '<div class="concept-sim-stage" data-sim-stage>'
        '<noscript><p class="concept-sim-noscript">Enable JavaScript to interact with this simulator.</p></noscript>'
        "</div>"
        "</section>"
    )


def _render_editorial_diagram(visual_id: str, concept_title: str) -> str:
    builders = {
        "command-shell": _svg_command_shell,
        "threads-lifecycle": _svg_threads_lifecycle,
        "inbox-pipeline": _svg_inbox_pipeline,
        "pack-sprint-stride": _svg_pack_sprint_stride,
        "project-packs-bridge": _svg_project_packs_bridge,
        "skills-rules-fanout": _svg_skills_rules_fanout,
        "council-consult": _svg_council_consult,
    }
    builder = builders.get(visual_id)
    if builder is None:
        return ""
    svg_markup, caption = builder()
    return (
        '<figure class="diagram-figure concept-diagram-figure">'
        f'<div class="concept-svg-scroll">{svg_markup}</div>'
        f"<figcaption>{html.escape(caption)}</figcaption>"
        "</figure>"
    )


def _svg_command_shell() -> tuple[str, str]:
    svg = """<svg class="concept-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 330" role="img" aria-label="WolfeDen four-page shell mapping Threads, Inbox, Command, and Settings">
  <title>WolfeDen 4-Page Shell and Command Operations Map</title>
  <rect class="csvg-bg" x="1" y="1" width="878" height="328" rx="16"/>
  <text class="csvg-kicker" x="32" y="34">WOLFEDEN 4-PAGE TOP SHELL · SINGLE-ROW NAVIGATION</text>
  <!-- Top 4-page segmented bar -->
  <rect class="csvg-card" x="32" y="48" width="186" height="50" rx="10"/>
  <text class="csvg-label" x="125" y="70" text-anchor="middle">1 · Threads</text>
  <text class="csvg-muted" x="125" y="87" text-anchor="middle">Live chats &amp; side panel</text>

  <rect class="csvg-card" x="234" y="48" width="186" height="50" rx="10"/>
  <text class="csvg-label" x="327" y="70" text-anchor="middle">2 · Inbox</text>
  <text class="csvg-muted" x="327" y="87" text-anchor="middle">Visual outputs review</text>

  <rect class="csvg-card-accent" x="436" y="48" width="214" height="50" rx="10"/>
  <text class="csvg-label-accent" x="543" y="70" text-anchor="middle">3 · Command (Active)</text>
  <text class="csvg-muted" x="543" y="87" text-anchor="middle">Unified Den operations</text>

  <rect class="csvg-card" x="666" y="48" width="182" height="50" rx="10"/>
  <text class="csvg-label" x="757" y="70" text-anchor="middle">4 · Settings</text>
  <text class="csvg-muted" x="757" y="87" text-anchor="middle">Packs, fences &amp; quotas</text>

  <!-- Connector down from Command -->
  <line class="csvg-line-accent" x1="543" y1="98" x2="543" y2="128"/>
  <line class="csvg-line-soft" x1="128" y1="128" x2="752" y2="128"/>
  <line class="csvg-line-soft" x1="128" y1="128" x2="128" y2="148"/>
  <line class="csvg-line-soft" x1="336" y1="128" x2="336" y2="148"/>
  <line class="csvg-line-soft" x1="544" y1="128" x2="544" y2="148"/>
  <line class="csvg-line-soft" x1="752" y1="128" x2="752" y2="148"/>

  <!-- Four Command Operations Pillars -->
  <rect class="csvg-card-teal" x="32" y="148" width="192" height="118" rx="12"/>
  <text class="csvg-tag-teal" x="48" y="172">COMMAND / TASKS</text>
  <text class="csvg-label" x="48" y="196">Beads Cockpit</text>
  <text class="csvg-muted" x="48" y="217">Initiatives, DAG status,</text>
  <text class="csvg-muted" x="48" y="234">ready queue &amp; PR links</text>
  <text class="csvg-muted" x="48" y="253">Deep link: #tasks</text>

  <rect class="csvg-card-sage" x="240" y="148" width="192" height="118" rx="12"/>
  <text class="csvg-tag-sage" x="256" y="172">COMMAND / CRON</text>
  <text class="csvg-label" x="256" y="196">Watchers &amp; Pulse</text>
  <text class="csvg-muted" x="256" y="217">Zero-token schedules,</text>
  <text class="csvg-muted" x="256" y="234">Janitor &amp; Pulse timers</text>
  <text class="csvg-muted" x="256" y="253">Deep link: #cron</text>

  <rect class="csvg-card-accent" x="448" y="148" width="192" height="118" rx="12"/>
  <text class="csvg-tag-accent" x="464" y="172">COMMAND / MEMORY</text>
  <text class="csvg-label" x="464" y="196">Recall &amp; Curator</text>
  <text class="csvg-muted" x="464" y="217">FTS5 cross-session search,</text>
  <text class="csvg-muted" x="464" y="234">Skill drafts &amp; /undo</text>
  <text class="csvg-muted" x="464" y="253">Deep link: #memory</text>

  <rect class="csvg-card-rose" x="656" y="148" width="192" height="118" rx="12"/>
  <text class="csvg-tag-rose" x="672" y="172">COMMAND / USAGE</text>
  <text class="csvg-label" x="672" y="196">Fleet &amp; Runway</text>
  <text class="csvg-muted" x="672" y="217">tok/s, KV pressure, plan %</text>
  <text class="csvg-muted" x="672" y="234">vs API cash &amp; What-Ifs</text>
  <text class="csvg-muted" x="672" y="253">Deep link: #usage</text>

  <!-- Footer bar -->
  <rect class="csvg-strip" x="32" y="282" width="816" height="30" rx="8"/>
  <text class="csvg-mono" x="440" y="301" text-anchor="middle">Swapping top pages swaps the dedicated left rail cleanly — zero stranded chat sidebars and zero double settings menus.</text>
</svg>"""
    return (
        svg,
        "Command consolidates Tasks, Cron, Memory, and Usage into one focused operations rail inside WolfeDen's 4-page shell.",
    )


def _svg_threads_lifecycle() -> tuple[str, str]:
    svg = """<svg class="concept-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 320" role="img" aria-label="Warm thread lifecycle from fresh start through 45-55 percent sweet spot, compaction, and clean 0 percent shift handoff">
  <title>Warm Thread Context Meter and Shift Handoff Lifecycle</title>
  <rect class="csvg-bg" x="1" y="1" width="878" height="318" rx="16"/>
  <text class="csvg-kicker" x="32" y="34">WARM THREAD LIFECYCLE · CONTEXT HEALTH &amp; SHIFT ROTATION</text>

  <!-- Context health bar -->
  <rect class="csvg-strip" x="32" y="54" width="816" height="32" rx="8"/>
  <rect class="csvg-fill-sage" x="34" y="56" width="430" height="28" rx="6"/>
  <rect class="csvg-fill-accent" x="468" y="56" width="196" height="28" rx="6"/>
  <rect class="csvg-fill-rose" x="668" y="56" width="178" height="28" rx="6"/>
  <text class="csvg-bar-ink" x="249" y="75" text-anchor="middle">0% – 55% · PEAK QUALITY SWEET SPOT (HOT KV CACHE)</text>
  <text class="csvg-bar-ink" x="566" y="75" text-anchor="middle">55% – 75% · COMPACT</text>
  <text class="csvg-bar-ink" x="757" y="75" text-anchor="middle">75%+ · ROTATE</text>

  <!-- 4 Lifecycle cards -->
  <rect class="csvg-card-sage" x="32" y="116" width="186" height="132" rx="12"/>
  <text class="csvg-tag-sage" x="48" y="140">STAGE 1 · WARM</text>
  <text class="csvg-label" x="48" y="164">Persistent Stream</text>
  <text class="csvg-muted" x="48" y="186">Process stays alive</text>
  <text class="csvg-muted" x="48" y="203">between turns; 70–95%</text>
  <text class="csvg-muted" x="48" y="220">prompt cache hits.</text>

  <line class="csvg-line-accent" x1="218" y1="182" x2="244" y2="182"/>

  <rect class="csvg-card-accent" x="244" y="116" width="186" height="132" rx="12"/>
  <text class="csvg-tag-accent" x="260" y="140">STAGE 2 · COMPACT</text>
  <text class="csvg-label" x="260" y="164">In-Place Summary</text>
  <text class="csvg-muted" x="260" y="186">Compresses older turns</text>
  <text class="csvg-muted" x="260" y="203">when context climbs;</text>
  <text class="csvg-muted" x="260" y="220">capped at 2 compactions.</text>

  <line class="csvg-line-accent" x1="430" y1="182" x2="456" y2="182"/>

  <rect class="csvg-card-teal" x="456" y="116" width="186" height="132" rx="12"/>
  <text class="csvg-tag-teal" x="472" y="140">STAGE 3 · ROTATE</text>
  <text class="csvg-label" x="472" y="164">0% Shift Handoff</text>
  <text class="csvg-muted" x="472" y="186">Spins fresh 0% thread</text>
  <text class="csvg-muted" x="472" y="203">carrying structured</text>
  <text class="csvg-muted" x="472" y="220">state + open Beads.</text>

  <line class="csvg-line-accent" x1="642" y1="182" x2="668" y2="182"/>

  <rect class="csvg-card" x="668" y="116" width="180" height="132" rx="12"/>
  <text class="csvg-tag-muted" x="684" y="140">OR · /CLEAR REBIND</text>
  <text class="csvg-label" x="684" y="164">New Worktree Shift</text>
  <text class="csvg-muted" x="684" y="186">Reuses idle named Beta</text>
  <text class="csvg-muted" x="684" y="203">in a fresh worktree cwd;</text>
  <text class="csvg-muted" x="684" y="220">archives prior shift.</text>

  <rect class="csvg-strip" x="32" y="268" width="816" height="32" rx="8"/>
  <text class="csvg-mono" x="440" y="288" text-anchor="middle">Every thread keeps a live 1-line sidebar preview (Working / Action needed / Blocked / Done) for 2-second scanning.</text>
</svg>"""
    return (
        svg,
        "Threads stay crisp by combining warm prompt-cached streams, bounded in-place compaction, and clean 0% shift rotations.",
    )


def _svg_inbox_pipeline() -> tuple[str, str]:
    svg = """<svg class="concept-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 320" role="img" aria-label="Visual Output Inbox pipeline from agent threads through sandboxed extraction to calm human review">
  <title>Visual Output Inbox Extraction and Review Pipeline</title>
  <rect class="csvg-bg" x="1" y="1" width="878" height="318" rx="16"/>
  <text class="csvg-kicker" x="32" y="34">VISUAL OUTPUT INBOX · FROM CHAT SCROLLBACK TO CALM REVIEW QUEUE</text>

  <!-- Left: Source artifacts -->
  <rect class="csvg-card" x="32" y="58" width="224" height="44" rx="10"/>
  <text class="csvg-tag-accent" x="48" y="77">HTML / SVG</text>
  <text class="csvg-muted" x="48" y="93">Theme-safe report cards</text>

  <rect class="csvg-card" x="32" y="112" width="224" height="44" rx="10"/>
  <text class="csvg-tag-teal" x="48" y="131">IMAGES</text>
  <text class="csvg-muted" x="48" y="147">Diagrams, mockups, heroes</text>

  <rect class="csvg-card" x="32" y="166" width="224" height="44" rx="10"/>
  <text class="csvg-tag-rose" x="48" y="185">PDF</text>
  <text class="csvg-muted" x="48" y="201">Briefs, decks, audit exports</text>

  <rect class="csvg-card" x="32" y="220" width="224" height="44" rx="10"/>
  <text class="csvg-tag-sage" x="48" y="239">MARKDOWN</text>
  <text class="csvg-muted" x="48" y="255">Specs, retros, local reports</text>

  <!-- Arrows into extractor -->
  <line class="csvg-line-soft" x1="256" y1="80" x2="314" y2="160"/>
  <line class="csvg-line-soft" x1="256" y1="134" x2="314" y2="160"/>
  <line class="csvg-line-soft" x1="256" y1="188" x2="314" y2="160"/>
  <line class="csvg-line-soft" x1="256" y1="242" x2="314" y2="160"/>

  <!-- Middle: Zero-LLM mtime extractor + fence -->
  <rect class="csvg-card-teal" x="314" y="88" width="228" height="146" rx="12"/>
  <text class="csvg-tag-teal" x="332" y="114">ZERO-TOKEN EXTRACTOR</text>
  <text class="csvg-label" x="332" y="138">Fenced Artifact Index</text>
  <text class="csvg-muted" x="332" y="162">• mtime-cached scan (0 LLM)</text>
  <text class="csvg-muted" x="332" y="181">• Workspace root_cwd fence</text>
  <text class="csvg-muted" x="332" y="200">• Sandboxed iframe preview</text>
  <text class="csvg-muted" x="332" y="219">• Persisted read/unread state</text>

  <line class="csvg-line-accent" x1="542" y1="160" x2="588" y2="160"/>

  <!-- Right: Human CEO stage -->
  <rect class="csvg-card-accent" x="588" y="66" width="260" height="190" rx="12"/>
  <text class="csvg-tag-accent" x="606" y="92">FOR YOUR EYES · INBOX STAGE</text>
  <text class="csvg-label" x="606" y="116">Calm Review + One-Click Jump</text>
  <text class="csvg-muted" x="606" y="140">1. Filter by HTML / IMG / PDF / MD</text>
  <text class="csvg-muted" x="606" y="160">2. Inspect in Dark or Light mode</text>
  <text class="csvg-muted" x="606" y="180">3. Toggle Preview | Raw Source</text>
  <text class="csvg-muted" x="606" y="200">4. Click Jump to Source Thread</text>
  <text class="csvg-muted" x="606" y="220">5. Auto-marks read on open</text>

  <rect class="csvg-strip" x="32" y="276" width="816" height="28" rx="8"/>
  <text class="csvg-mono" x="440" y="294" text-anchor="middle">Threads also pins a compact Inbox Peek Strip whenever unread deliverables are waiting.</text>
</svg>"""
    return (
        svg,
        "The Visual Output Inbox extracts human-facing deliverables with zero LLM tokens and renders them inside strict workspace and iframe fences.",
    )


def _svg_pack_sprint_stride() -> tuple[str, str]:
    svg = """<svg class="concept-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 340" role="img" aria-label="Pack Stride homeostasis curve comparing under-utilized chat tabs, the sustainable Pack Stride sweet spot, and over-leveraged thrash">
  <title>Pack Stride Homeostasis Curve</title>
  <rect class="csvg-bg" x="1" y="1" width="878" height="338" rx="16"/>
  <text class="csvg-kicker" x="32" y="34">PACK SPRINT · OPERATING INSIDE PACK STRIDE (VERIFIED SHIPPING VELOCITY)</text>

  <!-- Zones -->
  <rect class="csvg-zone-muted" x="58" y="58" width="220" height="196" rx="10"/>
  <rect class="csvg-zone-sage" x="286" y="58" width="308" height="196" rx="10"/>
  <rect class="csvg-zone-rose" x="602" y="58" width="246" height="196" rx="10"/>

  <!-- Zone titles -->
  <text class="csvg-tag-muted" x="168" y="80" text-anchor="middle">BELOW STRIDE</text>
  <text class="csvg-muted" x="168" y="98" text-anchor="middle">1 serial chat tab · ideas idle</text>

  <text class="csvg-tag-sage" x="440" y="80" text-anchor="middle">PACK STRIDE · SWEET SPOT</text>
  <text class="csvg-muted" x="440" y="98" text-anchor="middle">2–3 Betas · ≤4 Basalt (2B/2R) · ≤10 total</text>

  <text class="csvg-tag-rose" x="725" y="80" text-anchor="middle">ABOVE STRIDE (THRASH)</text>
  <text class="csvg-muted" x="725" y="98" text-anchor="middle">KV evictions · dropped tasks · review backlog</text>

  <!-- Axis -->
  <line class="csvg-line-soft" x1="58" y1="254" x2="848" y2="254"/>
  <line class="csvg-line-soft" x1="58" y1="62" x2="58" y2="254"/>

  <!-- Sustainable throughput curve -->
  <path class="csvg-curve-accent" d="M 76 232 C 165 210, 260 132, 435 122 C 565 116, 635 156, 712 206 C 756 232, 795 240, 834 244" fill="none"/>

  <!-- Peak dot -->
  <circle class="csvg-dot-sage" cx="435" cy="122" r="7"/>
  <rect class="csvg-card-sage" x="348" y="138" width="174" height="52" rx="8"/>
  <text class="csvg-label" x="435" y="159" text-anchor="middle">Verified Output Peak</text>
  <text class="csvg-muted" x="435" y="177" text-anchor="middle">Tests + Reviewer + Pulse</text>

  <!-- Axis labels -->
  <text class="csvg-mono" x="440" y="276" text-anchor="middle">PARALLEL WORK IN PROGRESS (ACTIVE BETAS + PUPS) →</text>
  <rect class="csvg-strip" x="32" y="294" width="816" height="28" rx="8"/>
  <text class="csvg-mono" x="440" y="312" text-anchor="middle">Capture every idea in Beads immediately; pull into active sprints only what your GPU and review bandwidth can finish cleanly.</text>
</svg>"""
    return (
        svg,
        "Pack Stride is the equilibrium between idle single-tab chat and over-leveraged thrash—where every sprint lands verified, reviewed code.",
    )


def _svg_project_packs_bridge() -> tuple[str, str]:
    svg = """<svg class="concept-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 330" role="img" aria-label="Isolated write-fenced Project Packs communicating through audited Bridge inbox memos and urgent dispatches">
  <title>Write-Fenced Project Packs and Audited #bridge Communication</title>
  <rect class="csvg-bg" x="1" y="1" width="878" height="328" rx="16"/>
  <text class="csvg-kicker" x="32" y="34">PROJECT PACKS &amp; #BRIDGE · WRITE-FENCED BUSINESS UNITS</text>

  <!-- Left Pack -->
  <rect class="csvg-card-teal" x="32" y="56" width="268" height="198" rx="14"/>
  <text class="csvg-tag-teal" x="50" y="82">#PROJECT-A · WRITE FENCE</text>
  <text class="csvg-label" x="50" y="106">Alpha A + Dedicated Stack</text>
  <text class="csvg-muted" x="50" y="130">• Root dir: /repos/service-a</text>
  <text class="csvg-muted" x="50" y="150">• Own Beads backlog &amp; worktrees</text>
  <text class="csvg-muted" x="50" y="170">• Own Model Stack &amp; Tier-2 rules</text>
  <text class="csvg-muted" x="50" y="190">• Cannot edit /repos/service-b</text>
  <rect class="csvg-strip" x="48" y="208" width="236" height="30" rx="7"/>
  <text class="csvg-mono" x="166" y="227" text-anchor="middle">Inbox · Outbox · Worktrees</text>

  <!-- Center Bridge -->
  <rect class="csvg-card-accent" x="336" y="76" width="208" height="158" rx="14"/>
  <text class="csvg-tag-accent" x="440" y="102" text-anchor="middle">AUDITED #BRIDGE</text>
  <text class="csvg-label" x="440" y="126" text-anchor="middle">bridge-log.jsonl</text>
  <text class="csvg-muted" x="440" y="150" text-anchor="middle">Default: Async Inbox (~50 tok)</text>
  <text class="csvg-muted" x="440" y="170" text-anchor="middle">Urgent: Direct Dispatch wake</text>
  <text class="csvg-muted" x="440" y="190" text-anchor="middle">Max 2 hops · 30s cooldown</text>
  <text class="csvg-muted" x="440" y="210" text-anchor="middle">Multi-Pack: #slug/pack</text>

  <!-- Bridge arrows -->
  <line class="csvg-line-accent" x1="300" y1="132" x2="336" y2="132"/>
  <line class="csvg-line-accent" x1="544" y1="132" x2="580" y2="132"/>
  <line class="csvg-line-teal" x1="580" y1="180" x2="544" y2="180"/>
  <line class="csvg-line-teal" x1="336" y1="180" x2="300" y2="180"/>

  <!-- Right Pack -->
  <rect class="csvg-card-sage" x="580" y="56" width="268" height="198" rx="14"/>
  <text class="csvg-tag-sage" x="598" y="82">#PROJECT-B · WRITE FENCE</text>
  <text class="csvg-label" x="598" y="106">Alpha B + Dedicated Stack</text>
  <text class="csvg-muted" x="598" y="130">• Root dir: /repos/service-b</text>
  <text class="csvg-muted" x="598" y="150">• Reads memo on next natural turn</text>
  <text class="csvg-muted" x="598" y="170">• Or wakes immediately on dispatch</text>
  <text class="csvg-muted" x="598" y="190">• Replies back with Bead ID</text>
  <rect class="csvg-strip" x="596" y="208" width="236" height="30" rx="7"/>
  <text class="csvg-mono" x="714" y="227" text-anchor="middle">Lead Alpha Sovereignty</text>

  <rect class="csvg-strip" x="32" y="276" width="816" height="32" rx="8"/>
  <text class="csvg-mono" x="440" y="296" text-anchor="middle">Cross-project blockers escalate to #den (Den Lead) without leaking repo files or triggering ping-pong loops.</text>
</svg>"""
    return (
        svg,
        "Each Project Pack is a write-fenced business unit; cross-project requests cross an audited #bridge with hop limits and cooldowns.",
    )


def _svg_skills_rules_fanout() -> tuple[str, str]:
    svg = """<svg class="concept-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 330" role="img" aria-label="Single-source Skills and Two-Scope Standing Rules fanning out to Claude Code, Antigravity, and Codex">
  <title>Canonical Skills and Two-Scope Standing Rules Fan-Out</title>
  <rect class="csvg-bg" x="1" y="1" width="878" height="328" rx="16"/>
  <text class="csvg-kicker" x="32" y="34">SINGLE SOURCE OF TRUTH · SKILLS &amp; TWO-SCOPE STANDING RULES</text>

  <!-- Left sources -->
  <rect class="csvg-card-accent" x="32" y="60" width="256" height="86" rx="12"/>
  <text class="csvg-tag-accent" x="48" y="84">PLAYBOOKS (SKILLS)</text>
  <text class="csvg-label" x="48" y="106">skills/&lt;name&gt;/SKILL.md</text>
  <text class="csvg-muted" x="48" y="128">Repeatable multi-step workflows</text>

  <rect class="csvg-card-teal" x="32" y="164" width="256" height="96" rx="12"/>
  <text class="csvg-tag-teal" x="48" y="188">TWO-SCOPE STANDING RULES</text>
  <text class="csvg-label" x="48" y="210">~/.wolfepack/memory/RULES.md</text>
  <text class="csvg-muted" x="48" y="230">User-local (default) + opt-in repo</text>
  <text class="csvg-muted" x="48" y="247">defaults; dated &amp; deduplicated</text>

  <!-- Center Sync Engine -->
  <line class="csvg-line-accent" x1="288" y1="103" x2="348" y2="158"/>
  <line class="csvg-line-teal" x1="288" y1="212" x2="348" y2="158"/>

  <rect class="csvg-card" x="348" y="108" width="190" height="100" rx="12"/>
  <text class="csvg-tag-sage" x="443" y="134" text-anchor="middle">SYNC SCRIPTS</text>
  <text class="csvg-mono" x="443" y="158" text-anchor="middle">sync-skills.py</text>
  <text class="csvg-mono" x="443" y="178" text-anchor="middle">sync-memory.py</text>
  <text class="csvg-muted" x="443" y="198" text-anchor="middle">--check verifies parity</text>

  <!-- Fan-out to 3 runtimes -->
  <line class="csvg-line-sage" x1="538" y1="158" x2="606" y2="86"/>
  <line class="csvg-line-sage" x1="538" y1="158" x2="606" y2="158"/>
  <line class="csvg-line-sage" x1="538" y1="158" x2="606" y2="230"/>

  <rect class="csvg-card-sage" x="606" y="56" width="242" height="58" rx="10"/>
  <text class="csvg-label" x="624" y="81">Claude Code</text>
  <text class="csvg-muted" x="624" y="100">~/.claude/skills &amp; rules</text>

  <rect class="csvg-card-sage" x="606" y="129" width="242" height="58" rx="10"/>
  <text class="csvg-label" x="624" y="154">Antigravity (Neon)</text>
  <text class="csvg-muted" x="624" y="173">~/.gemini/config/plugins/wolfepack</text>

  <rect class="csvg-card-sage" x="606" y="202" width="242" height="58" rx="10"/>
  <text class="csvg-label" x="624" y="227">Codex CLI &amp; .agents/</text>
  <text class="csvg-muted" x="624" y="246">~/.codex/AGENTS.md managed block</text>

  <rect class="csvg-strip" x="32" y="280" width="816" height="30" rx="8"/>
  <text class="csvg-mono" x="440" y="299" text-anchor="middle">Teach a rule or propose a skill once; every provider obeys the same playbook on the very next turn.</text>
</svg>"""
    return (
        svg,
        "Author Skills and Standing Rules once and fan them out mechanically to Claude Code, Antigravity, and Codex so providers never drift.",
    )


def _svg_council_consult() -> tuple[str, str]:
    svg = """<svg class="concept-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 320" role="img" aria-label="Read-only Council routing live @handle mentions without spawning cold ghost-clone sessions">
  <title>Zero Ghost-Clone Read-Only Council Consult</title>
  <rect class="csvg-bg" x="1" y="1" width="878" height="318" rx="16"/>
  <text class="csvg-kicker" x="32" y="34">COUNCIL · READ-ONLY @HANDLE SECOND OPINION (ZERO GHOST-CLONE BURN)</text>

  <!-- Active Lead Alpha -->
  <rect class="csvg-card-accent" x="32" y="76" width="236" height="164" rx="14"/>
  <text class="csvg-tag-accent" x="50" y="102">PROJECT LEAD ALPHA</text>
  <text class="csvg-label" x="50" y="126">Active Thread + Plan</text>
  <text class="csvg-muted" x="50" y="150">Asks a bounded question:</text>
  <text class="csvg-mono" x="50" y="174">@peer-alpha review</text>
  <text class="csvg-mono" x="50" y="192">this migration plan</text>
  <text class="csvg-muted" x="50" y="220">Owns final decision &amp; writes</text>

  <!-- Routing arrows -->
  <line class="csvg-line-accent" x1="268" y1="130" x2="342" y2="96"/>
  <line class="csvg-line-accent" x1="268" y1="184" x2="342" y2="218"/>

  <!-- Peer Alpha 1 -->
  <rect class="csvg-card-teal" x="342" y="54" width="232" height="92" rx="12"/>
  <text class="csvg-tag-teal" x="360" y="78">PEER ALPHA · CLAUDE</text>
  <text class="csvg-label" x="360" y="100">Read-Only Critique</text>
  <text class="csvg-muted" x="360" y="122">Checks edge cases &amp; rollback</text>
  <text class="csvg-muted" x="360" y="138">No file writes · bounded turn</text>

  <!-- Peer Alpha 2 -->
  <rect class="csvg-card-sage" x="342" y="168" width="232" height="92" rx="12"/>
  <text class="csvg-tag-sage" x="360" y="192">PEER ALPHA · GEMINI / CODEX</text>
  <text class="csvg-label" x="360" y="214">Read-Only Architecture Lens</text>
  <text class="csvg-muted" x="360" y="236">Spots scaling &amp; schema risks</text>
  <text class="csvg-muted" x="360" y="252">Reuses warm context · 0 clones</text>

  <!-- Synthesis back -->
  <line class="csvg-line-sage" x1="574" y1="100" x2="636" y2="156"/>
  <line class="csvg-line-sage" x1="574" y1="214" x2="636" y2="156"/>

  <!-- Outcome -->
  <rect class="csvg-card" x="636" y="88" width="212" height="140" rx="14"/>
  <text class="csvg-tag-accent" x="654" y="114">SYNTHESIZED DECISION</text>
  <text class="csvg-label" x="654" y="138">One Clear Plan</text>
  <text class="csvg-muted" x="654" y="162">• Diverse model perspectives</text>
  <text class="csvg-muted" x="654" y="182">• Zero duplicate worktrees</text>
  <text class="csvg-muted" x="654" y="202">• Zero cold clone token waste</text>

  <rect class="csvg-strip" x="32" y="276" width="816" height="28" rx="8"/>
  <text class="csvg-mono" x="440" y="294" text-anchor="middle">Use Council (@handle) for a read-only second opinion inside your project; use #bridge to coordinate across projects.</text>
</svg>"""
    return (
        svg,
        "Council brings multiple frontier models into a single read-only design review via live @handle routing—never spawning cold ghost-clone sessions.",
    )
