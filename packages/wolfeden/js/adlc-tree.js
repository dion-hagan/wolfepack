/* WolfeDen shared ADLC execution tree (Bead wp-06a.97)
 *
 * ONE self-contained module powering the circle-node "Team Billing Export &
 * Slack Spend Alerts" execution tree mounted on /about (#assembly-line) and
 * /guide (Start Here #page-home). Styles live in css/adlc-tree.css; this file
 * builds every element itself (no innerHTML, no inline <script>, no external
 * assets) so the host pages only need:
 *
 *   <link rel="stylesheet" href="/css/adlc-tree.css">
 *   <div class="adlc-tree-mount" data-adlc-tree="sprint-walkthrough"></div>
 *   <script src="/js/adlc-tree.js" defer></script>
 *
 * API:
 *   window.WolfeDenAdlcTree.mount(container, opts?)  -> instance | null
 *   window.WolfeDenAdlcTree.mountAll(root?)          -> [instance, ...]
 *
 * Contracts honored here:
 *  - every DOM query is scoped inside the mounted container (no global
 *    getElementById), marker ids are per-instance, and repeated mount() calls
 *    on the same container return the cached instance instead of duplicating;
 *  - all SVG colors are applied as inline style / CSS classes — never as
 *    presentation attributes carrying var() — so theme tokens resolve in every
 *    engine and follow the host dark/light switch through --adlc-* variables;
 *  - prefers-reduced-motion starts the tree paused with packets disabled
 *    (CSS also mutes the dash/pulse animations) and reacts to live changes;
 *  - the detail popover closes on Escape and on any click outside the tree;
 *  - generic copy only: hardware is named by class ("local GPU"), never by a
 *    private machine name, and no timezone literals appear anywhere.
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === 'object') {
    root.WolfeDenAdlcTree = api;
  }
})(typeof globalThis !== 'undefined' ? globalThis : (typeof window !== 'undefined' ? window : this), function () {
  'use strict';

  const VERSION = '1.0.0';
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const R = 23;
  const VIEW_W = 1160;
  const VIEW_H = 1000;
  const DEFAULT_DATASET = 'sprint-walkthrough';

  // Tone palette resolves through the --adlc-* variables in css/adlc-tree.css,
  // which in turn follow the host page's dark/light tokens.
  const TONE_COLOR = {
    accent: 'var(--adlc-accent)',
    ok: 'var(--adlc-ok)',
    warn: 'var(--adlc-warn)',
    danger: 'var(--adlc-danger)',
    violet: 'var(--adlc-violet)',
    muted: 'var(--adlc-muted)'
  };
  const TONES = ['accent', 'warn', 'danger', 'ok', 'violet', 'muted'];

  const TIER_GUIDES = [
    { label: 'L0 · CEO Prompt', labelY: 42, lineY: 108 },
    { label: 'L1 · Den Intake', labelY: 128, lineY: 224 },
    { label: 'L2 · Bridge', labelY: 244, lineY: 342 },
    { label: 'L3 · Project Pack', labelY: 362, lineY: 464 },
    { label: 'L4 · Workers & Fence', labelY: 484, lineY: 612 },
    { label: 'L5 · Callbacks & Review', labelY: 632, lineY: 744 },
    { label: 'L6 · CI & CEO Gate', labelY: 764, lineY: 872 },
    { label: 'L7 · Ship & Continuity', labelY: 892, lineY: null }
  ];

  const LEGEND = [
    { label: 'Human CEO', tone: 'violet' },
    { label: 'Orchestration', tone: 'accent' },
    { label: '$0 Local / Ship', tone: 'ok' },
    { label: 'Spillover / T2', tone: 'warn' },
    { label: 'Fence / Security', tone: 'danger' }
  ];

  // Circle nodes arranged as a spacious traditional top-down tree.
  const DATASETS = {
    'sprint-walkthrough': {
      header: {
        eyebrow: 'WolfeDen ADLC · Interactive Execution Tree',
        title: 'How a Real Feature Flows From Prompt to Production',
        sub: 'Hover any circle node for agent, skill, tool & payload details (click to pin). Follow the animated packets across every communication edge.',
        chip: 'Example: Team Billing Export & Slack Spend Alerts',
        inspectHint: '· Hover any circle node to inspect'
      },
      nodes: [
        // L0
        {
          id: 'ceo_ask', cx: 540, cy: 52, tone: 'violet', tier: 'L0 · CEO',
          glyph: '👤', label: 'Human CEO', sub: 'Feature prompt', cost: '1 prompt',
          role: 'Human CEO · #den Chat',
          title: 'CEO Requests Billing Export & Spend Alerts',
          body: 'Drops a natural-language ask in #den: "Add CSV invoice export and configurable Slack spend alerts to the Billing page."',
          tags: ['WolfeDen Composer', 'Natural Language', 'SSE Stream'],
          code: 'USER -> #den (@sara):\n"Add CSV invoice export + Slack spend\nalerts on the Billing page."'
        },
        // L1
        {
          id: 'den_lead', cx: 540, cy: 162, tone: 'accent', tier: 'L1 · Meta-Alpha',
          glyph: '🧭', label: 'Den Lead', sub: 'Scope & classify', cost: 'Orchestrator',
          role: 'Level 4 Den Lead (@sara)',
          title: '3-Gate Classification & Intake',
          body: 'Runs the Core-vs-Plugin 3-Gate check (Billing API + Slack notifier touches core billing ledger -> tracked PR), files durable Beads under the Billing Initiative, and updates the live sidebar preview.',
          tags: ['core-vs-plugin', 'beads-tasks', 'thread-preview', 'POST /api/beads'],
          code: 'POST /api/beads -> epic-billing-alerts\n  task-1: CSV export API + webhook worker\n  task-2: Billing UI export & alert slider'
        },
        {
          id: 'bead_store', cx: 830, cy: 162, tone: 'ok', tier: 'L1 · Ledger',
          glyph: '🧩', label: 'Beads DAG', sub: 'Durable graph', cost: '0 tokens',
          role: 'Git-Native Task Ledger (bd + SQLite)',
          title: 'Initiative & Child Beads Linked',
          body: 'Stores parent-child and dependency edges (CSV export API blocks UI integration) with thread/PR links so zero work can be dropped across compactions or shift rotations.',
          tags: ['bd create', 'bd dep add', 'POST /api/beads/<id>/links'],
          code: 'epic-billing-alerts (P1)\n ├─ task-1: /api/billing/export.csv\n └─ task-2: Billing UI + DOM tests'
        },
        // L2
        {
          id: 'bridge', cx: 540, cy: 280, tone: 'accent', tier: 'L2 · Router',
          glyph: '🌉', label: 'Project Bridge', sub: 'Sovereign dispatch', cost: 'Loop-safe',
          role: 'WolfeDen Cross-Project Bridge',
          title: 'Bounded Envelope Wakes Billing Pack',
          body: 'Enforces Pack sovereignty (403 live_lead_seat_exists stops direct tampering). Sends a loop-protected JSON dispatch (max 2 hops, 30s cooldown) to the App Project Lead.',
          tags: ['project-bridge', 'POST .../bridge/dispatch', '2-hop cap'],
          code: 'POST /api/projects/webapp/bridge/dispatch\n{ "kind": "request", "priority": "high",\n  "subject": "Build CSV export & Slack alerts",\n  "refs": ["epic-billing-alerts", "task-1"] }'
        },
        {
          id: 'channel_log', cx: 830, cy: 280, tone: 'accent', tier: 'L2 · Channel',
          glyph: '📢', label: 'Init Channel', sub: '#init-billing', cost: '0 tokens',
          role: 'Zero-Wake Project Channel',
          title: 'Zero-Wake Milestone Feed',
          body: 'Logs the handoff into #init-billing with no_wake: true so peer seats see the full trail without spending a single wake token.',
          tags: ['channel-post.py', 'no_wake: true', '0 tokens'],
          code: 'channel-post.py --channel #init-billing\n  --kind handoff\n  --body "Dispatched billing export epic"'
        },
        // L3
        {
          id: 'proj_alpha', cx: 400, cy: 398, tone: 'accent', tier: 'L3 · Pack Lead',
          glyph: '🐺', label: 'Project Alpha', sub: 'Lead & quota check', cost: 'Pack Lead',
          role: 'WebApp Project Lead Alpha',
          title: 'Index Billing Files & Check Fleet',
          body: 'Uses source-index.py to read only the billing routes & BillingPage.tsx line ranges (5-20x fewer tokens), checks /api/fleet/snapshot under the 10-agent cap, and launches an Epic Beta in a clean git worktree.',
          tags: ['source-index', '/api/fleet/snapshot', '/api/runs/launch'],
          code: 'source-index.py billing_routes.py\nGET /api/fleet/snapshot -> 4/4 local GPU slots free\nPOST /api/runs/launch { tier: "beta", cwd: wt }'
        },
        {
          id: 'epic_beta', cx: 680, cy: 398, tone: 'accent', tier: 'L3 · Tech Lead',
          glyph: '🌿', label: 'Epic Beta', sub: 'Git worktree', cost: 'Worktree',
          role: 'Feature Tech Lead (Isolated Worktree)',
          title: 'Splits Feature Into 2 Parallel Slices',
          body: 'Owns the isolated branch feat/billing-export-alerts, decomposes the epic into Backend API + Frontend UI slices, and spawns tracked Pups via howl run --parent (then sleeps at 0 tokens).',
          tags: ['delegate-worker', 'git worktree', 'howl run --parent'],
          code: 'Slice 1 -> Builder #1: export.csv + webhook\nSlice 2 -> Builder #2: UI button + alert slider'
        },
        // L4
        {
          id: 'pup_basalt', cx: 195, cy: 534, tone: 'ok', tier: 'L4 · Builder #1',
          glyph: '⚙️', label: 'Backend Pup', sub: 'Local GPU · $0', cost: '$0.00 / tok',
          role: 'Builder Pup #1 · Local GPU (Basalt)',
          title: 'Builds CSV Export API & Alert Worker',
          body: 'Implements POST /api/billing/export.csv, Slack spend-alert threshold checks, and 18 hermetic pytest cases on the local GPU at $0 marginal cost.',
          tags: ['local-basalt ($0)', 'source-index', '18 pytest cases'],
          code: '+ billing_export.py: CSV streaming + RBAC\n+ spend_alerts.py: Slack webhook worker\n+ tests/test_billing_export.py (18/18)'
        },
        {
          id: 'pup_spill', cx: 455, cy: 534, tone: 'warn', tier: 'L4 · Builder #2',
          glyph: '🎨', label: 'Frontend Pup', sub: 'Spillover · $0', cost: '$0.00 plan',
          role: 'Builder Pup #2 · Automatic $0 Spillover',
          title: 'Builds Export Button & Spend-Alert UI',
          body: 'When local GPU builder slots fill, WolfeDen spills Slice 2 automatically to $0 LAN Apple Silicon or Cloud Helium to build the Billing export button, alert slider, dark/light tokens, and 22 DOM tests.',
          tags: ['Fleet Spillover ($0)', 'ui-ux-deep-dive', '22 DOM tests'],
          code: '+ BillingPage.tsx: Export CSV + Alert Slider\n+ Desktop/iPad/iOS responsive drawer\n+ tests/billing_ui.test.ts (22/22)'
        },
        {
          id: 'gate0', cx: 745, cy: 534, tone: 'danger', tier: 'L4 · Guard',
          glyph: '🛡️', label: 'Gate-0 Fence', sub: '30ms PreToolUse', cost: 'Fail-closed',
          role: 'PreToolUse Hook & 4-Zone Fence',
          title: 'Catches Fence Slip & Pauses Tier-2',
          body: 'Inspects every Pup tool call in ~30ms: blocks an accidental read of live .env outside the worktree (Pup self-corrects to fixture), pauses a Tier-2 pytest flag for solver approval, and hard-locks live billing webhooks as Tier-3.',
          tags: ['4-Zone Fence', 'Tier 1/2/3 Policy', 'gate0-tool-audit'],
          code: 'DENY: out-of-worktree .env read -> blocked\nPAUSE: tier2 pytest flag -> /api/approvals\nLOCK: prod billing rule -> Tier-3 Human-Only'
        },
        {
          id: 'tier2_solver', cx: 985, cy: 534, tone: 'warn', tier: 'L4 · Unblock',
          glyph: '🔑', label: 'Tier-2 Solver', sub: 'Auto-unblock', cost: '0 CEO pings',
          role: 'Den Lead / Alpha Tier-2 Approvals',
          title: 'Approves Safe Test Flag & Resumes Pup',
          body: 'Den Lead grants the safe hermetic test runner flag via /api/approvals (allow_save) and resumes Backend Pup in place with howl run --resume — never waking the Human CEO for routine tooling.',
          tags: ['GET /api/approvals', 'allow_save', 'howl run --resume'],
          code: 'POST /api/sessions/<pup>/approvals/req_84\n{ "decision": "allow_save",\n  "preset": "hermetic_pytest_runner" }'
        },
        // L5
        {
          id: 'callbacks', cx: 210, cy: 676, tone: 'ok', tier: 'L5 · Callback',
          glyph: '🔔', label: 'Auto-Wake', sub: '0-poll outbox', cost: '0 poll tok',
          role: 'notify_parent_on_done Callback Outbox',
          title: 'Pups Complete -> Wakes Epic Beta',
          body: 'Both parallel Pups exit green. WolfeDen persists durable callback receipts and auto-wakes Epic Beta immediately — zero wasted polling loops.',
          tags: ['Rule #4 Auto-Wake', 'callback-receipts.json'],
          code: '[Pup Completed]\n  Backend Pup:  18/18 passed ($0.00)\n  Frontend Pup: 22/22 passed ($0.00)'
        },
        {
          id: 'rev_routine', cx: 520, cy: 676, tone: 'ok', tier: 'L5 · Review #1',
          glyph: '🔍', label: 'Code Reviewer', sub: 'Local $0 plan', cost: '$0.00 / tok',
          role: 'Read-Only Routine Reviewer (Local Basalt)',
          title: 'Catches CSV Formula Injection -> Bounce',
          body: 'Runs read-only (--permission-mode plan) on a dedicated local reviewer slot. Spots unescaped "=SUM()" cells in CSV export -> bounces to Backend Pup -> fixed + test added in 1 pass.',
          tags: ['2B/2R Split', '--permission-mode plan', 'Must-fix bounce'],
          code: 'MUST-FIX: escape leading =,+,-,@ in CSV cells\n-> Bounced to Backend Pup -> Patched\n-> Re-verified: APPROVED'
        },
        {
          id: 'rev_sec', cx: 830, cy: 676, tone: 'danger', tier: 'L5 · Review #2',
          glyph: '🔒', label: 'Security Audit', sub: 'Billing trigger', cost: 'Paid · 12-turn',
          role: 'Security / Billing Reviewer (glm-pro)',
          title: 'Audits Billing RBAC & Webhook SSRF',
          body: 'Triggered automatically by "billing" & "webhook" keywords. Audits admin-only invoice scoping, blocks internal IP SSRF on Slack webhook URLs, and confirms fail-closed secrets handling.',
          tags: ['--review-tier security', 'RBAC + SSRF check', '--max-turns 12'],
          code: '[PASS] Tenant-scoped invoice SQL query\n[PASS] HTTPS hooks.slack.com allowlist\n[PASS] Zero secrets logged in audit trail'
        },
        // L6
        {
          id: 'ci_gate', cx: 365, cy: 806, tone: 'ok', tier: 'L6 · CI Gate',
          glyph: '✅', label: 'PR & CI Suite', sub: '4/4 green', cost: 'Automated',
          role: 'PR Preflight, Lint & Automated CI',
          title: 'Plain-English PR + All Shards Green',
          body: 'Epic Beta opens PR #42 with Before/After screenshots. Gate 2 preflight + lint + 40 unit/DOM tests pass 4/4 on GitHub Actions.',
          tags: ['gh pr create', 'check-monolith-freeze', '4/4 CI green'],
          code: 'gh pr checks 42 -> 4/4 PASSED\n- lint + typecheck: PASS\n- backend + DOM + security tests: PASS'
        },
        {
          id: 'tier3_card', cx: 745, cy: 806, tone: 'violet', tier: 'L6 · CEO Sign-Off',
          glyph: '✋', label: 'Tier-3 Card', sub: 'Human-Only', cost: '403 locked',
          role: 'Tier-3 Human-Only CEO Action Card (#den)',
          title: 'CEO Approves Live Billing Alert Policy',
          body: 'Because enabling live billing exports & spend-alert webhooks touches billing policy, WolfeDen shows a crimson Tier-3 card. Auto-pick sweeps skip it (HTTP 403) until the Human CEO clicks Approve.',
          tags: ['tier: "tier3"', '403 tier3_autopick_forbidden', 'No countdown'],
          code: 'action-card { "tier": "tier3", "human_only": true,\n  "title": "Enable Billing CSV Export & Alerts?" }\nCEO Click -> Approved'
        },
        // L7
        {
          id: 'ship_merge', cx: 250, cy: 932, tone: 'ok', tier: 'L7 · Ship',
          glyph: '🚀', label: 'Merge & Clean', sub: 'Squash + archive', cost: 'Verified SHA',
          role: 'Squash Merge, Bead Close & Beta Archive',
          title: 'Merges PR #42 & Archives Worktree Beta',
          body: 'Project Lead squash-merges on the CI-verified commit SHA, closes both child Beads + the Initiative, archives the temporary worktree Beta, and sends a Bridge Reply back to #den.',
          tags: ['gh pr merge --squash', 'bd close', 'Archive Beta'],
          code: 'gh pr merge 42 --squash --match-head-commit\nbd close task-1 task-2 epic-billing-alerts\nPOST /api/sessions/<beta>/archive'
        },
        {
          id: 'ceo_report', cx: 560, cy: 932, tone: 'ok', tier: 'L7 · Report',
          glyph: '📊', label: 'CEO Summary', sub: 'HTML card', cost: 'Plain English',
          role: 'Den Lead Final Report to Human CEO',
          title: 'Delivers Verified Plain-English Card',
          body: 'Den Lead reports the live ship in one clean, dark/light-safe HTML summary card (zero internal jargon) and flips the sidebar preview to Done.',
          tags: ['HTML Report Card', 'set-preview.py --kind done'],
          code: 'Den Lead -> CEO:\n"Shipped — CSV invoice export & Slack spend\nalerts are live on Billing (4/4 CI green)."'
        },
        {
          id: 'continuity', cx: 865, cy: 932, tone: 'accent', tier: 'L7 · Always-On',
          glyph: '♾️', label: 'Zero-Drop', sub: 'Pulse watchdog', cost: '0 tokens',
          role: 'Pulse Checkpoints & Task Recovery',
          title: '100% Continuity Across Compactions',
          body: 'Runs silently alongside every phase: hourly Pulse checkpoints wind down WIP gracefully, and the 0-token watchdog recovers any dropped memo or card across shift rotations.',
          tags: ['task-recovery', 'Bootstrap v1', '0 tokens'],
          code: 'GET /api/task-recovery/status\n{ "recovery_rate_pct": 100.0,\n  "unrecovered": 0, "active_at_risk": 0 }'
        }
      ],

      // Exact communication edge labels preserved, routed cleanly between circle boundaries
      edges: [
        { id: 'e_ask_den', from: 'ceo_ask', to: 'den_lead', tone: 'violet', label: '1. User Ask', t: 0.5, dy: 0 },
        { id: 'e_den_bead', from: 'den_lead', to: 'bead_store', tone: 'ok', label: 'bd create', t: 0.5, dy: -11 },
        { id: 'e_den_bridge', from: 'den_lead', to: 'bridge', tone: 'accent', label: 'Bridge Dispatch', t: 0.5, dy: 0 },
        { id: 'e_bridge_chan', from: 'bridge', to: 'channel_log', tone: 'accent', dashed: true, label: '0-tok log', t: 0.5, dy: -11 },
        { id: 'e_bridge_alpha', from: 'bridge', to: 'proj_alpha', tone: 'accent', label: 'Wake Lead Seat', t: 0.5, dx: -16, dy: -4 },
        { id: 'e_alpha_beta', from: 'proj_alpha', to: 'epic_beta', tone: 'accent', label: '/runs/launch (worktree)', t: 0.5, dy: -12 },
        { id: 'e_beta_pup1', from: 'epic_beta', to: 'pup_basalt', tone: 'ok', label: 'howl run (Basalt $0)', curve: 'M 659 408 C 520 448, 265 446, 206 513', t: 0.52, dy: -11 },
        { id: 'e_beta_pup2', from: 'epic_beta', to: 'pup_spill', tone: 'warn', label: 'Spillover ($0 Helium/LAN)', curve: 'M 667 418 C 600 462, 505 466, 466 513', t: 0.56, dx: 26, dy: 0 },
        // Gate-0 & Tier-2 unblock loop
        { id: 'e_pup1_gate0', from: 'pup_basalt', to: 'gate0', tone: 'danger', dashed: true, label: 'Tool call -> Gate-0 DENY/PAUSE', curve: 'M 215 522 C 370 468, 595 470, 724 522', t: 0.66, dy: -9 },
        { id: 'e_gate0_t2', from: 'gate0', to: 'tier2_solver', tone: 'warn', label: 'Tier-2 -> /approvals', t: 0.5, dy: -12 },
        { id: 'e_t2_pup1', from: 'tier2_solver', to: 'pup_basalt', tone: 'warn', dashed: true, label: 'allow_save + howl --resume', curve: 'M 985 557 C 985 604, 232 604, 212 552', t: 0.48, dy: 11 },
        // Gate-0 direct Tier-3 escalation
        { id: 'e_gate0_t3', from: 'gate0', to: 'tier3_card', tone: 'danger', dashed: true, label: 'Tier-3 -> 403 Human-Only', curve: 'M 762 550 C 940 595, 1085 695, 768 806', t: 0.52, dx: -16, dy: 0 },
        // Auto-wake callbacks & 2-tier review
        { id: 'e_pup1_cb', from: 'pup_basalt', to: 'callbacks', tone: 'ok', label: 'notify_parent_on_done', curve: 'M 192 557 C 186 602, 198 618, 206 653', t: 0.52, dx: -44, dy: 0 },
        { id: 'e_pup2_cb', from: 'pup_spill', to: 'callbacks', tone: 'ok', label: 'Pup #2 done', curve: 'M 442 554 C 392 612, 286 626, 229 662', t: 0.5, dx: 14, dy: 8 },
        { id: 'e_cb_rev1', from: 'callbacks', to: 'rev_routine', tone: 'ok', label: '2B/2R Review ($0)', t: 0.5, dy: -12 },
        { id: 'e_rev1_rev2', from: 'rev_routine', to: 'rev_sec', tone: 'danger', label: 'Security keyword -> glm-pro', t: 0.5, dy: -12 },
        { id: 'e_rev_bounce', from: 'rev_routine', to: 'pup_basalt', tone: 'danger', dashed: true, label: 'Must-fix bounce', curve: 'M 503 659 C 430 606, 275 612, 210 553', t: 0.48, dx: 10, dy: -6 },
        // CI & Tier-3 CEO Gate
        { id: 'e_rev1_ci', from: 'rev_routine', to: 'ci_gate', tone: 'ok', label: 'Approved diff', curve: 'M 505 695 C 468 742, 412 752, 380 787', t: 0.5, dx: -20, dy: -2 },
        { id: 'e_rev2_ci', from: 'rev_sec', to: 'ci_gate', tone: 'ok', label: 'Security PASS', curve: 'M 812 692 C 710 744, 495 752, 387 796', t: 0.42, dy: -9 },
        { id: 'e_ci_t3', from: 'ci_gate', to: 'tier3_card', tone: 'violet', label: 'Green PR -> CEO Card', t: 0.5, dy: -12 },
        // Merge, Report, Continuity
        { id: 'e_ci_ship', from: 'ci_gate', to: 'ship_merge', tone: 'ok', label: 'Squash merge (CI SHA)', curve: 'M 350 825 C 324 868, 286 878, 264 912', t: 0.5, dx: -36, dy: -2 },
        { id: 'e_t3_ship', from: 'tier3_card', to: 'ship_merge', tone: 'violet', label: 'CEO Click -> Ship', curve: 'M 726 820 C 605 876, 400 886, 272 925', t: 0.48, dy: -9 },
        { id: 'e_ship_rep', from: 'ship_merge', to: 'ceo_report', tone: 'ok', label: 'Bridge Reply -> HTML Card', t: 0.5, dy: -12 },
        { id: 'e_rep_cont', from: 'ceo_report', to: 'continuity', tone: 'accent', dashed: true, label: '0-drop verified', t: 0.5, dy: -12 }
      ],

      phases: [
        {
          num: 1, short: '1. User Ask', pillTone: '',
          title: 'CEO Asks for Billing Export & Spend Alerts -> Den Lead Files Beads',
          desc: 'Den Lead classifies the ask via the 3-Gate Core-vs-Plugin check and creates durable child Beads under the Billing Initiative before any agent runs.',
          nodes: ['ceo_ask', 'den_lead', 'bead_store'],
          edges: ['e_ask_den', 'e_den_bead']
        },
        {
          num: 2, short: '2. Bridge Dispatch', pillTone: '',
          title: 'Cross-Project Bridge Wakes WebApp Pack + Logs 0-Token Channel Note',
          desc: 'Bridge routes a bounded, loop-protected JSON dispatch to the WebApp Project Lead while logging the handoff in #init-billing for 0 tokens.',
          nodes: ['den_lead', 'bridge', 'channel_log', 'proj_alpha'],
          edges: ['e_den_bridge', 'e_bridge_chan', 'e_bridge_alpha']
        },
        {
          num: 3, short: '3. Beta Worktree', pillTone: '',
          title: 'Project Alpha Indexes Billing Code & Launches Epic Beta in Worktree',
          desc: 'Project Lead reads only indexed line ranges (5-20x fewer tokens), verifies fleet slots, and spins up Epic Beta in an isolated git worktree.',
          nodes: ['proj_alpha', 'epic_beta'],
          edges: ['e_alpha_beta']
        },
        {
          num: 4, short: '4. Parallel $0 Pups', pillTone: 'ok',
          title: 'Epic Beta Fans Out Backend (local GPU $0) & Frontend ($0 Spillover) Pups',
          desc: 'Backend Pup builds CSV export + Slack webhook on the local GPU ($0); Frontend Pup builds the Billing UI via automatic $0 spillover.',
          nodes: ['epic_beta', 'pup_basalt', 'pup_spill'],
          edges: ['e_beta_pup1', 'e_beta_pup2']
        },
        {
          num: 5, short: '5. Fence & T2 Unblock', pillTone: 'err',
          title: 'Gate-0 Blocks .env Slip & Tier-2 Solver Unblocks Test Flag Without Waking CEO',
          desc: 'Gate-0 catches an out-of-worktree .env read in ~30ms (Pup self-corrects) and routes a safe Tier-2 test flag to the Solver to resume in place.',
          nodes: ['pup_basalt', 'gate0', 'tier2_solver'],
          edges: ['e_pup1_gate0', 'e_gate0_t2', 'e_t2_pup1']
        },
        {
          num: 6, short: '6. Auto-Wake', pillTone: 'ok',
          title: 'Pups Pass 40 Tests -> Server Callback Auto-Wakes Epic Beta (0 Polling)',
          desc: 'Both Pups finish green (18 backend + 22 DOM tests) and trigger durable server callbacks that wake Epic Beta with zero polling burn.',
          nodes: ['pup_basalt', 'pup_spill', 'callbacks'],
          edges: ['e_pup1_cb', 'e_pup2_cb']
        },
        {
          num: 7, short: '7. 2-Tier Review', pillTone: 'warn',
          title: '$0 Code Reviewer Catches CSV Formula Injection -> Security Audits RBAC/SSRF',
          desc: 'Local $0 Reviewer spots unescaped CSV formula cells and bounces to Backend Pup (fixed in 1 pass); billing keywords auto-trigger the Security Reviewer.',
          nodes: ['callbacks', 'rev_routine', 'rev_sec', 'pup_basalt'],
          edges: ['e_cb_rev1', 'e_rev1_rev2', 'e_rev_bounce']
        },
        {
          num: 8, short: '8. CI + Tier-3 Card', pillTone: '',
          title: 'PR #42 Hits 4/4 CI Green -> Tier-3 Human-Only Card Locks Live Billing Flip',
          desc: 'All CI shards pass. Because live billing alerts touch billing policy, a crimson Tier-3 Action Card waits for the CEO (HTTP 403 blocks auto-pick).',
          nodes: ['rev_routine', 'rev_sec', 'ci_gate', 'tier3_card', 'gate0'],
          edges: ['e_rev1_ci', 'e_rev2_ci', 'e_ci_t3', 'e_gate0_t3']
        },
        {
          num: 9, short: '9. Merge & Clean', pillTone: 'ok',
          title: 'CEO Approves -> Squash Merge on Verified SHA & Archive Worktree Beta',
          desc: 'Project Lead merges PR #42 on the CI-verified commit SHA, closes the Beads, archives the temporary worktree Beta, and replies over Bridge.',
          nodes: ['ci_gate', 'tier3_card', 'ship_merge'],
          edges: ['e_ci_ship', 'e_t3_ship']
        },
        {
          num: 10, short: '10. CEO Card & 0-Drop', pillTone: 'ok',
          title: 'Plain-English CEO HTML Card Delivered + Zero-Drop Continuity Verified',
          desc: 'Den Lead delivers one crisp plain-English summary card to the CEO while Pulse checkpoints & the 0-token watchdog guarantee 100% task recovery.',
          nodes: ['ship_merge', 'ceo_report', 'continuity'],
          edges: ['e_ship_rep', 'e_rep_cont']
        }
      ]
    }
  };

  // --- DOM helpers -----------------------------------------------------------

  function svgEl(tag, attrs, parent) {
    const n = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, v);
    if (parent) parent.appendChild(n);
    return n;
  }

  function htmlEl(tag, className, parent) {
    const n = document.createElement(tag);
    if (className) n.className = className;
    if (parent) parent.appendChild(n);
    return n;
  }

  function makeBtn(className, label, parent) {
    const b = document.createElement('button');
    b.setAttribute('type', 'button');
    b.className = className;
    b.textContent = label;
    if (parent) parent.appendChild(b);
    return b;
  }

  function clearChildren(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  // Path geometry helpers. Native SVG APIs are preferred; the anchor-based
  // estimate keeps the tree fully functional in engines (or test shims) where
  // getTotalLength is unavailable.
  function parseAnchors(d) {
    const anchors = [];
    const re = /([MMLLC])\s*(-?[\d.]+)[ ,]+(-?[\d.]+)(?:[ ,]+(-?[\d.]+)[ ,]+(-?[\d.]+)[ ,]+(-?[\d.]+)[ ,]+(-?[\d.]+))?/g;
    let m;
    while ((m = re.exec(String(d || '')))) {
      if (m[1] === 'C') anchors.push([parseFloat(m[6]), parseFloat(m[7])]);
      else anchors.push([parseFloat(m[2]), parseFloat(m[3])]);
    }
    return anchors;
  }

  function estimateLen(anchors) {
    let total = 0;
    for (let i = 1; i < anchors.length; i++) {
      const dx = anchors[i][0] - anchors[i - 1][0];
      const dy = anchors[i][1] - anchors[i - 1][1];
      total += Math.hypot(dx, dy) * 1.12;
    }
    return total || 100;
  }

  function estimatePointAt(anchors, dist) {
    if (!anchors.length) return { x: 0, y: 0 };
    if (anchors.length === 1) return { x: anchors[0][0], y: anchors[0][1] };
    const total = estimateLen(anchors);
    let remain = Math.max(0, Math.min(dist, total));
    for (let i = 1; i < anchors.length; i++) {
      const dx = anchors[i][0] - anchors[i - 1][0];
      const dy = anchors[i][1] - anchors[i - 1][1];
      const seg = Math.hypot(dx, dy) * 1.12;
      if (remain <= seg || i === anchors.length - 1) {
        const f = seg > 0 ? remain / seg : 0;
        return { x: anchors[i - 1][0] + dx * f, y: anchors[i - 1][1] + dy * f };
      }
      remain -= seg;
    }
    const last = anchors[anchors.length - 1];
    return { x: last[0], y: last[1] };
  }

  function measurePath(base, d) {
    if (typeof base.getTotalLength === 'function' && typeof base.getPointAtLength === 'function') {
      try {
        const len = base.getTotalLength();
        if (len > 0) {
          return {
            len,
            pointAt: function (f) {
              const p = base.getPointAtLength(len * Math.max(0, Math.min(1, f)));
              return { x: p.x, y: p.y };
            }
          };
        }
      } catch (_) { /* fall through to the estimate */ }
    }
    const anchors = parseAnchors(d);
    const len = estimateLen(anchors);
    return {
      len,
      pointAt: function (f) {
        return estimatePointAt(anchors, len * Math.max(0, Math.min(1, f)));
      }
    };
  }

  function computeEdgePath(e, nodeById) {
    if (e.curve) return e.curve;
    const a = nodeById[e.from];
    const b = nodeById[e.to];
    const dx = b.cx - a.cx;
    const dy = b.cy - a.cy;
    const dist = Math.hypot(dx, dy) || 1;
    const pad = R + 4;
    const sx = a.cx + (dx / dist) * pad;
    const sy = a.cy + (dy / dist) * pad;
    const ex = b.cx - (dx / dist) * (pad + 3);
    const ey = b.cy - (dy / dist) * (pad + 3);
    if (Math.abs(dy) < 8 || Math.abs(dx) < 8) {
      return 'M ' + sx.toFixed(1) + ' ' + sy.toFixed(1) + ' L ' + ex.toFixed(1) + ' ' + ey.toFixed(1);
    }
    const my = (sy + ey) / 2;
    return 'M ' + sx.toFixed(1) + ' ' + sy.toFixed(1) + ' C ' + sx.toFixed(1) + ' ' + my.toFixed(1) + ', ' + ex.toFixed(1) + ' ' + my.toFixed(1) + ', ' + ex.toFixed(1) + ' ' + ey.toFixed(1);
  }

  function detectReducedMotion() {
    try {
      if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
        const mm = window.matchMedia('(prefers-reduced-motion: reduce)');
        return { mm: mm || null, reduced: !!(mm && mm.matches) };
      }
    } catch (_) { /* older engines: motion stays on */ }
    return { mm: null, reduced: false };
  }

  // --- Instance builder --------------------------------------------------------

  function buildInstance(container, datasetName, data, uid) {
    const h = data.header;
    const nodeById = Object.fromEntries(data.nodes.map(n => [n.id, n]));

    // Reduced motion: start paused and skip packet animation entirely.
    const motion = detectReducedMotion();
    let reducedMotion = motion.reduced;

    const root = htmlEl('div', 'adlc-tree-root', container);
    const shell = htmlEl('div', 'adlc-shell', root);

    // Header
    const header = htmlEl('div', 'adlc-header', shell);
    const headLeft = htmlEl('div', null, header);
    const eyebrow = htmlEl('div', 'adlc-eyebrow', headLeft);
    eyebrow.textContent = h.eyebrow;
    const headTitle = htmlEl('div', 'adlc-title', headLeft);
    headTitle.textContent = h.title;
    const headSub = htmlEl('div', 'adlc-sub', headLeft);
    headSub.textContent = h.sub;
    const chip = htmlEl('div', 'adlc-feature-chip', header);
    htmlEl('span', 'adlc-feature-dot', chip);
    const chipTxt = htmlEl('span', null, chip);
    chipTxt.textContent = h.chip;

    // Playback controls
    let playing = !reducedMotion;
    let ambientMode = false;
    let speedMul = 1;
    let currentPhase = 0;
    let timer = null;
    let pinnedNodeId = null;

    const controls = htmlEl('div', 'adlc-controls-bar', shell);
    const btnGroup = htmlEl('div', 'adlc-ctrl-group', controls);
    const btnPlay = makeBtn(playing ? 'adlc-btn adlc-btn-primary' : 'adlc-btn', playing ? '⏸ Pause' : '▶ Play', btnGroup);
    const btnPrev = makeBtn('adlc-btn', '← Prev', btnGroup);
    const btnNext = makeBtn('adlc-btn', 'Next →', btnGroup);
    const btnReset = makeBtn('adlc-btn', '↺ Reset', btnGroup);
    const btnAmbient = makeBtn('adlc-btn', '⚡ Full-Tree Flow', btnGroup);
    const btnSpeed = makeBtn('adlc-btn', '1×', btnGroup);
    const readout = htmlEl('div', 'adlc-ctrl-group adlc-readout', controls);
    const phaseCounter = htmlEl('span', 'adlc-phase-counter', readout);
    phaseCounter.setAttribute('role', 'status');
    const hint = htmlEl('span', null, readout);
    hint.textContent = h.inspectHint;

    // Phase strip
    const strip = htmlEl('div', 'adlc-phase-strip', shell);
    const phasePills = [];
    data.phases.forEach(function (ph, idx) {
      const b = document.createElement('button');
      b.setAttribute('type', 'button');
      b.className = 'adlc-phase-pill' + (ph.pillTone ? ' adlc-pill-' + ph.pillTone : '');
      b.textContent = ph.short;
      b.addEventListener('click', function () {
        ambientMode = false;
        btnAmbient.classList.remove('adlc-btn-active');
        setPhase(idx);
        resetAutoTimer();
      });
      strip.appendChild(b);
      phasePills.push(b);
    });

    // Stage + SVG canvas
    const stage = htmlEl('div', 'adlc-stage', shell);
    const svg = svgEl('svg', {
      class: 'adlc-dag',
      viewBox: '0 0 ' + VIEW_W + ' ' + VIEW_H,
      xmlns: SVG_NS
    }, stage);

    const defs = svgEl('defs', {}, svg);
    TONES.forEach(function (tone) {
      const marker = svgEl('marker', {
        id: 'adlc-arr-' + tone + '-' + uid,
        viewBox: '0 0 10 10',
        refX: '8.5',
        refY: '5',
        markerWidth: '6',
        markerHeight: '6',
        orient: 'auto-start-reverse'
      }, defs);
      svgEl('path', { d: 'M 0 1 L 10 5 L 0 9 z', class: 'adlc-mk-' + tone }, marker);
    });

    const guides = svgEl('g', { class: 'adlc-tier-guides' }, svg);
    TIER_GUIDES.forEach(function (t) {
      const lbl = svgEl('text', { class: 'adlc-tier-lbl', x: 18, y: t.labelY }, guides);
      lbl.textContent = t.label;
      if (t.lineY != null) {
        svgEl('line', { class: 'adlc-tier-line', x1: 16, y1: t.lineY, x2: 1144, y2: t.lineY }, guides);
      }
    });

    const edgesLayer = svgEl('g', { class: 'adlc-edges-layer' }, svg);
    const packetsLayer = svgEl('g', { class: 'adlc-packets-layer' }, svg);
    const nodesLayer = svgEl('g', { class: 'adlc-nodes-layer' }, svg);

    // Detail popover
    const popover = htmlEl('div', 'adlc-popover', stage);
    popover.setAttribute('role', 'tooltip');
    popover.setAttribute('aria-hidden', 'true');
    const hcTop = htmlEl('div', 'adlc-hc-top', popover);
    const hcRole = htmlEl('span', 'adlc-hc-role', hcTop);
    hcRole.textContent = 'Role';
    const hcCost = htmlEl('span', 'adlc-hc-cost', hcTop);
    hcCost.textContent = '$0';
    const hcTitle = htmlEl('div', 'adlc-hc-title', popover);
    hcTitle.textContent = 'Node';
    const hcBody = htmlEl('div', 'adlc-hc-body', popover);
    const hcTags = htmlEl('div', 'adlc-hc-tags', popover);
    const hcCode = document.createElement('pre');
    hcCode.className = 'adlc-hc-code';
    popover.appendChild(hcCode);
    const hcHint = htmlEl('div', 'adlc-hc-hint', popover);
    const hcPinHint = htmlEl('span', null, hcHint);
    hcPinHint.textContent = 'Click circle to pin details';
    const hcTier = htmlEl('span', null, hcHint);
    hcTier.textContent = 'L0';

    // Bottom ticker + legend
    const ticker = htmlEl('div', 'adlc-ticker', shell);
    const tickerMain = htmlEl('div', 'adlc-ticker-main', ticker);
    const tkKicker = htmlEl('div', 'adlc-ticker-kicker', tickerMain);
    const tkTitle = htmlEl('div', 'adlc-ticker-title', tickerMain);
    tkTitle.textContent = 'Loading…';
    const tkDesc = htmlEl('div', 'adlc-ticker-desc', tickerMain);
    const legend = htmlEl('div', 'adlc-legend', ticker);
    LEGEND.forEach(function (item) {
      const li = htmlEl('span', 'adlc-leg-item', legend);
      const ld = htmlEl('span', 'adlc-leg-dot', li);
      ld.style.background = TONE_COLOR[item.tone] || TONE_COLOR.accent;
      li.appendChild(document.createTextNode(item.label));
    });

    // --- Popover behaviour ---------------------------------------------------

    function positionPopover(n) {
      if (typeof svg.getBoundingClientRect !== 'function' || typeof stage.getBoundingClientRect !== 'function') return;
      const svgRect = svg.getBoundingClientRect();
      const wrapRect = stage.getBoundingClientRect();
      if (!svgRect || !wrapRect || !svgRect.width || !wrapRect.width) return; // hidden page: keep last position
      const scaleX = svgRect.width / VIEW_W;
      const scaleY = svgRect.height / VIEW_H;
      const scrollLeft = stage.scrollLeft || 0;
      const px = n.cx * scaleX + scrollLeft;
      const py = n.cy * scaleY;
      const cardW = popover.offsetWidth || 336;
      const cardH = popover.offsetHeight || 220;
      const visLeft = scrollLeft + 12;
      const visRight = scrollLeft + wrapRect.width - 12;
      let left = px + R * scaleX + 14;
      if (left + cardW > visRight) left = px - R * scaleX - cardW - 14;
      if (left < visLeft) left = Math.max(visLeft, Math.min(visRight - cardW, px - cardW / 2));
      let top = py - cardH * 0.35;
      if (top < 10) top = 10;
      if (top + cardH > svgRect.height - 10) top = Math.max(10, svgRect.height - cardH - 10);
      popover.style.left = left.toFixed(1) + 'px';
      popover.style.top = top.toFixed(1) + 'px';
    }

    function showHoverCard(n, isPinned) {
      hcRole.textContent = n.role;
      hcRole.style.color = TONE_COLOR[n.tone] || TONE_COLOR.accent;
      hcCost.textContent = n.cost;
      hcTitle.textContent = n.title;
      hcBody.textContent = n.body;
      hcCode.textContent = n.code;
      hcTier.textContent = n.tier;
      hcPinHint.textContent = isPinned ? 'Pinned · click anywhere to close' : 'Click circle to pin details';
      clearChildren(hcTags);
      n.tags.forEach(function (t) {
        const sp = document.createElement('span');
        sp.className = 'adlc-hc-tag';
        sp.textContent = t;
        hcTags.appendChild(sp);
      });
      popover.classList.add('adlc-visible');
      popover.classList.toggle('adlc-pinned', !!isPinned);
      popover.setAttribute('aria-hidden', 'false');
      positionPopover(n);
    }

    function closePopover() {
      popover.classList.remove('adlc-visible', 'adlc-pinned');
      popover.setAttribute('aria-hidden', 'true');
    }

    function hideHoverCard() {
      if (pinnedNodeId) return;
      closePopover();
    }

    function unpinAll() {
      if (pinnedNodeId && nodeEls[pinnedNodeId]) nodeEls[pinnedNodeId].g.classList.remove('adlc-pinned');
      pinnedNodeId = null;
      closePopover();
    }

    // --- Edges ----------------------------------------------------------------

    const edgeEls = {};
    data.edges.forEach(function (e) {
      const d = computeEdgePath(e, nodeById);
      const g = svgEl('g', { class: 'adlc-edge-g', 'data-adlc-edge': e.id }, edgesLayer);
      const base = svgEl('path', {
        d: d,
        class: 'adlc-edge-base' + (e.dashed ? ' adlc-edge-dashed' : ''),
        'marker-end': 'url(#adlc-arr-muted-' + uid + ')'
      }, g);
      const flow = svgEl('path', {
        d: d,
        class: 'adlc-edge-flow',
        'marker-end': 'url(#adlc-arr-' + (e.tone || 'accent') + '-' + uid + ')'
      }, g);
      flow.style.stroke = TONE_COLOR[e.tone] || TONE_COLOR.accent;

      const geom = measurePath(base, d);
      const mid = geom.pointAt(e.t == null ? 0.5 : e.t);
      const lx = mid.x + (e.dx || 0);
      const ly = mid.y + (e.dy || 0);
      const lblW = Math.max(62, e.label.length * 5.45 + 12);
      const bg = svgEl('rect', {
        x: (lx - lblW / 2).toFixed(1),
        y: (ly - 9).toFixed(1),
        width: lblW.toFixed(1),
        height: '16.5',
        rx: '6',
        class: 'adlc-edge-badge-bg'
      }, g);
      const txt = svgEl('text', {
        x: lx.toFixed(1),
        y: (ly + 2).toFixed(1),
        'text-anchor': 'middle',
        class: 'adlc-edge-badge-txt'
      }, g);
      txt.textContent = e.label;

      const pkt = svgEl('circle', { r: '4', class: 'adlc-packet', 'data-adlc-packet': e.id, opacity: '0' }, packetsLayer);
      pkt.style.fill = TONE_COLOR[e.tone] || TONE_COLOR.accent;

      edgeEls[e.id] = { e: e, g: g, base: base, flow: flow, bg: bg, txt: txt, pkt: pkt, len: geom.len, pointAt: geom.pointAt };
    });

    // --- Circle nodes -----------------------------------------------------------

    const nodeEls = {};
    data.nodes.forEach(function (n) {
      const color = TONE_COLOR[n.tone] || TONE_COLOR.accent;
      const g = svgEl('g', { class: 'adlc-node-g', 'data-adlc-node': n.id }, nodesLayer);

      const halo = svgEl('circle', { cx: n.cx, cy: n.cy, r: R + 2, class: 'adlc-node-halo' }, g);
      halo.style.stroke = color;

      // Ring color comes from the stylesheet (matches the verified prototype,
      // where the CSS border-strong stroke outranks any per-tone attribute).
      const circle = svgEl('circle', { cx: n.cx, cy: n.cy, r: R, class: 'adlc-node-circle' }, g);

      const glyph = svgEl('text', { x: n.cx, y: n.cy + 0.5, class: 'adlc-node-glyph' }, g);
      glyph.textContent = n.glyph;

      const lblW = Math.max(66, Math.max(n.label.length * 6.5, n.sub.length * 5.4) + 12);
      svgEl('rect', {
        x: (n.cx - lblW / 2).toFixed(1),
        y: (n.cy + R + 4).toFixed(1),
        width: lblW.toFixed(1),
        height: '27',
        rx: '5',
        class: 'adlc-node-lbl-bg'
      }, g);

      const lbl = svgEl('text', { x: n.cx, y: n.cy + R + 16, class: 'adlc-node-label' }, g);
      lbl.textContent = n.label;

      const sub = svgEl('text', { x: n.cx, y: n.cy + R + 27.5, class: 'adlc-node-sublabel' }, g);
      sub.textContent = n.sub;

      g.addEventListener('mouseenter', function () {
        if (!pinnedNodeId) showHoverCard(n, false);
      });
      g.addEventListener('mouseleave', function () {
        hideHoverCard();
      });
      g.addEventListener('click', function (ev) {
        if (ev && typeof ev.stopPropagation === 'function') ev.stopPropagation();
        if (pinnedNodeId === n.id) {
          unpinAll();
        } else {
          if (pinnedNodeId && nodeEls[pinnedNodeId]) nodeEls[pinnedNodeId].g.classList.remove('adlc-pinned');
          pinnedNodeId = n.id;
          g.classList.add('adlc-pinned');
          showHoverCard(n, true);
        }
      });

      nodeEls[n.id] = { n: n, g: g, circle: circle, halo: halo };
    });

    // Empty-stage click closes the pin (node clicks stopPropagation first).
    stage.addEventListener('click', function () {
      if (pinnedNodeId) unpinAll();
    });

    // Escape and any click outside the tree close the pin.
    function onDocKeydown(ev) {
      if (!ev || ev.key !== 'Escape' || !pinnedNodeId) return;
      unpinAll();
    }
    function onDocClick(ev) {
      if (!pinnedNodeId) return;
      const target = ev && ev.target;
      if (target && typeof root.contains === 'function' && root.contains(target)) return;
      unpinAll();
    }
    document.addEventListener('keydown', onDocKeydown);
    document.addEventListener('click', onDocClick);

    // --- Phase engine -------------------------------------------------------------

    function setPhase(idx) {
      currentPhase = (idx + data.phases.length) % data.phases.length;
      const ph = data.phases[currentPhase];

      phasePills.forEach(function (p, i) {
        p.classList.toggle('adlc-active', !ambientMode && i === currentPhase);
      });
      phaseCounter.textContent = ambientMode ? 'Full-Tree Flow' : 'Phase ' + ph.num + ' / ' + data.phases.length;

      const activeNodes = new Set(ambientMode ? data.nodes.map(n => n.id) : ph.nodes);
      const activeEdges = new Set(ambientMode ? data.edges.map(e => e.id) : ph.edges);

      Object.entries(nodeEls).forEach(function ([id, obj]) {
        const isAct = activeNodes.has(id);
        obj.g.classList.toggle('adlc-active', isAct);
        obj.g.classList.toggle('adlc-dimmed', !ambientMode && !isAct);
        const c = TONE_COLOR[obj.n.tone] || TONE_COLOR.accent;
        obj.circle.style.filter = isAct ? 'drop-shadow(0 0 8px color-mix(in srgb, ' + c + ' 42%, transparent))' : 'none';
      });

      Object.entries(edgeEls).forEach(function ([id, obj]) {
        const isAct = activeEdges.has(id);
        obj.g.classList.toggle('adlc-active', isAct);
        obj.g.classList.toggle('adlc-dimmed', !ambientMode && !isAct);
        obj.base.classList.toggle('adlc-active', isAct);
        obj.base.classList.toggle('adlc-dimmed', !ambientMode && !isAct);
        obj.flow.classList.toggle('adlc-active', isAct);
        obj.flow.classList.toggle('adlc-fast', speedMul > 1);
        obj.bg.style.stroke = isAct ? (TONE_COLOR[obj.e.tone] || TONE_COLOR.accent) : 'var(--adlc-border-strong)';
      });

      tkKicker.textContent = ambientMode
        ? 'Full-Tree Live Flow'
        : 'Phase ' + ph.num + ' of ' + data.phases.length + ' · ' + ph.short.replace(/^\d+\.\s*/, '');
      tkTitle.textContent = ambientMode ? 'End-to-End Multi-Agent ADLC Execution Tree' : ph.title;
      tkDesc.textContent = ambientMode
        ? 'Every tier, worker branch, safety fence, review loop, and Tier-3 CEO sign-off active simultaneously. Hover any circle node to inspect its concrete Billing Export & Spend Alerts step.'
        : ph.desc;
    }

    // --- Travelling light packets ---------------------------------------------------

    let lastTs = 0;
    let packetRafOn = false;
    const edgeProg = {};
    data.edges.forEach(function (e, i) { edgeProg[e.id] = (i * 0.17) % 1; });

    function tickPackets(ts) {
      if (!packetRafOn || reducedMotion) return;
      if (!lastTs) lastTs = ts;
      const dt = Math.min(0.05, (ts - lastTs) / 1000);
      lastTs = ts;
      const activeEdges = new Set(ambientMode ? data.edges.map(e => e.id) : data.phases[currentPhase].edges);
      data.edges.forEach(function (e) {
        const obj = edgeEls[e.id];
        if (!activeEdges.has(e.id)) {
          obj.pkt.setAttribute('opacity', '0');
          return;
        }
        edgeProg[e.id] = (edgeProg[e.id] + dt * 0.42 * speedMul) % 1;
        const pt = obj.pointAt(edgeProg[e.id]);
        obj.pkt.setAttribute('cx', pt.x.toFixed(1));
        obj.pkt.setAttribute('cy', pt.y.toFixed(1));
        obj.pkt.setAttribute('opacity', '0.95');
      });
      if (typeof requestAnimationFrame === 'function') requestAnimationFrame(tickPackets);
    }

    function startPackets() {
      if (packetRafOn || reducedMotion) return;
      if (typeof requestAnimationFrame !== 'function') return;
      packetRafOn = true;
      requestAnimationFrame(tickPackets);
    }

    function resetAutoTimer() {
      if (timer) {
        clearInterval(timer);
        timer = null;
      }
      if (playing && !ambientMode) {
        timer = setInterval(function () { setPhase(currentPhase + 1); }, Math.round(4200 / speedMul));
      }
    }

    // --- Control handlers -----------------------------------------------------------

    btnPlay.addEventListener('click', function () {
      playing = !playing;
      btnPlay.textContent = playing ? '⏸ Pause' : '▶ Play';
      btnPlay.classList.toggle('adlc-btn-primary', playing);
      resetAutoTimer();
    });
    btnPrev.addEventListener('click', function () {
      ambientMode = false;
      btnAmbient.classList.remove('adlc-btn-active');
      setPhase(currentPhase - 1);
      resetAutoTimer();
    });
    btnNext.addEventListener('click', function () {
      ambientMode = false;
      btnAmbient.classList.remove('adlc-btn-active');
      setPhase(currentPhase + 1);
      resetAutoTimer();
    });
    btnReset.addEventListener('click', function () {
      ambientMode = false;
      btnAmbient.classList.remove('adlc-btn-active');
      speedMul = 1;
      btnSpeed.textContent = '1×';
      unpinAll();
      playing = !reducedMotion;
      btnPlay.textContent = playing ? '⏸ Pause' : '▶ Play';
      btnPlay.classList.toggle('adlc-btn-primary', playing);
      setPhase(0);
      resetAutoTimer();
    });
    btnAmbient.addEventListener('click', function () {
      ambientMode = !ambientMode;
      btnAmbient.classList.toggle('adlc-btn-active', ambientMode);
      setPhase(currentPhase);
      resetAutoTimer();
    });
    btnSpeed.addEventListener('click', function () {
      speedMul = speedMul === 1 ? 1.8 : 1;
      btnSpeed.textContent = speedMul === 1 ? '1×' : '1.8×';
      setPhase(currentPhase);
      resetAutoTimer();
    });

    // Live reduced-motion changes: pause cleanly, and resume packets if the
    // preference flips back off.
    function onMotionChange(ev) {
      reducedMotion = !!(ev && ev.matches);
      if (reducedMotion) {
        packetRafOn = false;
        playing = false;
        btnPlay.textContent = '▶ Play';
        btnPlay.classList.remove('adlc-btn-primary');
        resetAutoTimer();
      } else {
        startPackets();
      }
    }
    if (motion.mm && typeof motion.mm.addEventListener === 'function') {
      try { motion.mm.addEventListener('change', onMotionChange); } catch (_) { /* ignore */ }
    } else if (motion.mm && typeof motion.mm.addListener === 'function') {
      try { motion.mm.addListener(onMotionChange); } catch (_) { /* ignore */ }
    }

    // Boot this instance.
    setPhase(0);
    resetAutoTimer();
    startPackets();

    return {
      root: root,
      container: container,
      dataset: datasetName,
      unpin: unpinAll
    };
  }

  // --- Public API ------------------------------------------------------------------

  const instances = new WeakMap();
  let instanceSeq = 0;

  function mount(container, opts) {
    if (!container || typeof container.appendChild !== 'function' || typeof container.getAttribute !== 'function') {
      return null;
    }
    const existing = instances.get(container);
    if (existing) return existing; // idempotent: never double-mount
    const options = opts || {};
    const requested = options.dataset || container.getAttribute('data-adlc-tree') || DEFAULT_DATASET;
    const name = DATASETS[requested] ? requested : DEFAULT_DATASET;
    instanceSeq += 1;
    const instance = buildInstance(container, name, DATASETS[name], instanceSeq);
    instances.set(container, instance);
    container.setAttribute('data-adlc-mounted', 'true');
    return instance;
  }

  function mountAll(rootEl) {
    let scope = rootEl;
    if (!scope || typeof scope.querySelectorAll !== 'function') {
      if (typeof document !== 'undefined' && document) scope = document;
      else return [];
    }
    const mounted = [];
    if (typeof scope.getAttribute === 'function' && scope.getAttribute('data-adlc-tree')) {
      const self = mount(scope);
      if (self) mounted.push(self);
    }
    const nodes = scope.querySelectorAll('[data-adlc-tree]');
    for (let i = 0; i < nodes.length; i++) {
      const inst = mount(nodes[i]);
      if (inst) mounted.push(inst);
    }
    return mounted;
  }

  // Auto-mount on load (script is loaded with `defer` on both host pages).
  function autoMount() {
    try {
      if (typeof document === 'undefined' || !document || typeof window === 'undefined') return;
      if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () {
          try { mountAll(document); } catch (_) { /* never break the host page */ }
        });
      } else {
        try { mountAll(document); } catch (_) { /* never break the host page */ }
      }
    } catch (_) { /* never break the host page */ }
  }
  autoMount();

  return {
    mount: mount,
    mountAll: mountAll,
    DATASETS: DATASETS,
    VERSION: VERSION
  };
});