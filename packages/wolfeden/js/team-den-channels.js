/* WolfeDen Team Den # Channels UI module (wp-m2a.3 Phase 1)
 * Spec: docs/specs/initiative-channels-v1-spec.md §5 (Team Den # Channels sidebar,
 * Slack-style threading, consecutive same-sender burst grouping & composer UX).
 * Strictly scoped to data-layout="team-den" (Classic layout remains untouched).
 *
 *   1. Sidebar grouping & sorting (groupChannelsForSidebar): System feeds pinned
 *      (#ops-pulse, #deploys), Initiatives by latest activity, Custom channels,
 *      Councils and a collapsible Archived bucket — with Standard vs Power User
 *      mode (wp-06a.21) quiet-fold + human-readable vs slug labels.
 *   2. Consecutive same-sender burst grouping (groupConsecutiveBursts): the shared
 *      pure primitive wp-06a.28 reuses for DM timelines — collapses 2+ consecutive
 *      top-level messages from the same sender within a 10-minute window into one
 *      burst card; pinned / human / decision-card / threaded-root messages never
 *      collapse.
 *   3. Canonical live Alpha display names & emoji PFPs (resolveChannelAuthor):
 *      legacy handles (e.g. torin) resolve to the true name (Rook) via the live
 *      /api/alphas roster + alias map; raw model strings are NEVER displayed.
 *   4. Composer mention & wake analysis (analyzeComposerDraft /
 *      filterMentionCandidates): @handle parsing (code spans excluded, exactly
 *      mirroring channels.py parse_mentions), broadcast ban hints, live wake
 *      preview pill (0 tokens · log only / wake / suppressed) and ranked
 *      @mention autocomplete candidates.
 *   5. Theme-safe XSS-escaped HTML renderers for the sidebar, 48px channel
 *      header, timeline (bursts, 1-level thread pills, 0-token event pills,
 *      hover quick-react bar), composer and the #sideDrawer thread body. Every
 *      colour comes from the per-theme --td-* / --surface / --text / --muted /
 *      --border / --accent tokens (TEAM_DEN_CHANNELS_CSS); zero external assets.
 *   6. Live controller (createChannelController): dependency-injected wrapper
 *      over the /api/channels REST contract (channels_routes.py) + the
 *      channel_* SSE events, with debounced read-cursor sync and in-memory
 *      live updates (no full reload).
 *   7. Normal-browser mount (mountTeamDenChannels / unmountTeamDenChannels,
 *      wp-m2a.3 Phase 2): wires the controller + renderers into the real Team
 *      Den DOM — a #tdChannelsSection after #sessionList, a #tdChannelsView
 *      (backbar / 48px header / timeline / composer) inside #workspaceBody,
 *      a thread tab + body inside #sideDrawer, and /api/events subscription
 *      for the channel_* SSE fan-out (reusing the host bridge's shared SSE
 *      hub when available, falling back to its own EventSource standalone).
 *      Driven by the Team Den
 *      Phase 2 lifecycle (team-den-phase2.js): mounted on Team Den
 *      activation, torn down on Classic. Never self-initializes and never
 *      edits index.html (Monolith Freeze); threads/councils selection flows
 *      keep ownership of their own rows.
 *
 * Dual-runtime UMD:
 *   - Browser: window.WolfeDenTeamDenChannels
 *   - Node.js: module.exports
 */
(function (root, factory) {
  const api = factory();
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenTeamDenChannels = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function () {
  "use strict";

  // ---------------------------------------------------------------------------
  // Constants
  // ---------------------------------------------------------------------------

  const BURST_WINDOW_MS_DEFAULT = 600000; // 10 minutes (spec §5.2.2)
  const ONLINE_RECENCY_MS = 30 * 60 * 1000;
  const MENTION_CANDIDATE_CAP = 8;
  const READ_DEBOUNCE_MS_DEFAULT = 400;
  const OPEN_CHANNEL_LIMIT = 80;
  const MAX_PINNED_SUMMARY_CHARS = 280; // mirrors channels.MAX_PINNED_SUMMARY_CHARS
  const MAX_REFS = 20; // mirrors channels.MAX_REFS

  // channels.py BROADCAST_HANDLES — never wake targets, never suggested.
  const BROADCAST_HANDLES = Object.freeze(["all", "everyone", "here", "channel", "pack", "team"]);
  const BROADCAST_HANDLE_SET = Object.create(null);
  for (let i = 0; i < BROADCAST_HANDLES.length; i += 1) {
    BROADCAST_HANDLE_SET[BROADCAST_HANDLES[i]] = true;
  }

  // Hover quick-react bar (spec §5.3): 0-token reactions, never a model turn.
  const QUICK_REACTIONS = Object.freeze(["👍", "👀", "✅", "🔥"]);

  // Message kinds that fold into the "Notes" filter chip / render as notes.
  const NOTE_KINDS = Object.freeze(["note", "handoff", "ack", "summary"]);
  // 0-token server event kinds (spec §3): rendered as compact event pills.
  const EVENT_KINDS = Object.freeze([
    "bead_event",
    "pr_event",
    "pulse_event",
    "deploy_event",
    "review_verdict",
    "system",
  ]);
  const EVENT_KIND_SET = Object.create(null);
  for (let i = 0; i < EVENT_KINDS.length; i += 1) {
    EVENT_KIND_SET[EVENT_KINDS[i]] = true;
  }
  const EVENT_PILL_LABELS = Object.freeze({
    bead_event: "Bead event",
    pr_event: "PR event",
    pulse_event: "Pulse event",
    deploy_event: "Deploy event",
    review_verdict: "Review verdict",
    system: "System event",
    summary: "Summary",
  });

  const SYSTEM_PIN_RANK = Object.freeze({ "ops-pulse": 0, deploys: 1 });
  const WORKING_STATES = Object.freeze(["running", "working", "streaming", "in_progress", "queued", "active"]);
  const BLOCKED_STATES = Object.freeze(["blocked", "error", "failed", "needs_input", "partial"]);
  const DONE_STATES = Object.freeze(["done", "completed", "idle", "ready"]);

  // Wake-preview copy (spec §5.3).
  const ZERO_TOKEN_LABEL = "0 tokens · log only";
  const SUPPRESSED_LABEL = "0 tokens · log only (wake suppressed)";
  const WAKE_LABEL_PREFIX = "Will wake ";
  const WAKE_POWER_SUFFIX = "(<=10 msgs / 2KB)";
  const BROADCAST_HINT = "Broadcasts don't wake agents — pick a specific @handle.";

  // Author fallbacks (wp-06a.23 / wp-06a.28 true names & emoji PFPs).
  const SYSTEM_AUTHOR_EMOJI = "⚙️";
  const HUMAN_FALLBACK_EMOJI = "👤";
  const AGENT_FALLBACK_EMOJI = "🤖";
  // Built-in legacy fallback so a stored "torin" never renders as a legacy name
  // even before the live roster alias map is populated (spec §5.2.3).
  const LEGACY_DISPLAY_FALLBACKS = Object.freeze({ torin: "Rook" });
  // Vendor prefixes that mark a string as a raw model route (never displayed).
  const MODEL_VENDOR_TOKENS = Object.freeze([
    "gemini", "claude", "gpt", "llama", "mistral", "qwen", "deepseek", "glm",
    "basalt", "grok", "kimi", "gemma", "phi", "codex", "openrouter", "vllm",
    "o1", "o3", "command", "davinci", "babbage",
  ]);

  // Mention parsing mirrors channels.py exactly: fenced ``` blocks and inline
  // `code` spans are stripped first so code snippets never wake agents.
  const MENTION_FENCED_RE = /```[\s\S]*?(?:```|$)/g;
  const MENTION_INLINE_CODE_RE = /`[^`\n]*`/g;
  const MENTION_RE = /(?:^|[\s([\[,])@([a-zA-Z0-9_-]{2,32})/g;

  // ---------------------------------------------------------------------------
  // Theme-safe CSS (Phase 2 injects this once; every colour is a per-theme
  // token with a token fallback — zero external assets, zero hard-coded hues).
  // ---------------------------------------------------------------------------

  const TEAM_DEN_CHANNELS_CSS = [
    '.tdch-sidebar { background: transparent; color: var(--text); border: none; border-radius: 0; padding: 2px 6px 4px; max-width: 100%; min-width: 0; box-sizing: border-box; overflow-x: hidden; }',
    '.tdch-sidebar-head { display: flex; align-items: center; gap: 4px; padding: 2px 2px 3px; color: var(--muted); min-width: 0; max-width: 100%; box-sizing: border-box; }',
    '.tdch-channels-toggle { display: flex; align-items: center; gap: 5px; width: 100%; min-width: 0; background: transparent; border: none; border-radius: 6px; padding: 3px 6px; color: var(--muted); font-size: 11.5px; font-weight: 600; cursor: pointer; text-align: left; box-sizing: border-box; }',
    '.tdch-channels-toggle:hover { background: var(--td-hover, var(--surface)); color: var(--text); }',
    '.tdch-channels-chevron { display: inline-block; width: 12px; text-align: center; flex: 0 0 auto; font-size: 10px; line-height: 1; }',
    '.tdch-sidebar-title { font-weight: 600; letter-spacing: 0.02em; color: inherit; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }',
    '.tdch-channels-count { font-size: 10.5px; color: var(--muted); opacity: 0.85; flex: 0 0 auto; }',
    '.tdch-channels-unread { margin-left: auto; }',
    '.tdch-channels-body { display: flex; flex-direction: column; gap: 1px; min-width: 0; max-width: 100%; box-sizing: border-box; }',
    '.tdch-channels-body[hidden] { display: none; }',
    '.tdch-list-sep { height: 1px; background: var(--border); margin: 4px 6px; opacity: 0.65; }',
    '.tdch-new-btn { background: transparent; color: var(--muted); border: 1px solid transparent; border-radius: 6px; cursor: pointer; font-size: 11px; padding: 0 6px; }',
    '.tdch-new-btn:hover { background: var(--td-hover, var(--surface)); color: var(--text); }',
    '.tdch-group { display: flex; flex-direction: column; min-width: 0; max-width: 100%; }',
    '.tdch-row { display: flex; align-items: center; gap: 6px; width: 100%; max-width: 100%; min-width: 0; box-sizing: border-box; text-align: left; background: transparent; color: var(--text); border: none; border-radius: 6px; padding: 5px 8px; cursor: pointer; font-size: 12.5px; }',
    '.tdch-row:hover { background: var(--td-hover, var(--surface)); }',
    '.tdch-row.is-active { background: var(--td-elev-2, var(--surface)); color: var(--text); font-weight: 600; }',
    '.tdch-add-channel-row { color: var(--muted); font-size: 12px; }',
    '.tdch-add-channel-row .tdch-row-label { color: var(--muted); }',
    '.tdch-add-channel-row:hover, .tdch-add-channel-row:hover .tdch-row-label { color: var(--text); }',
    // wp-m2a.7: global-view project hint + unavailable-channel notice.
    // Theme tokens only (--muted/--text/--border), no hex, no assets.
    '.tdch-global-hint { color: var(--muted); font-size: 11.5px; line-height: 1.45; padding: 6px 8px; margin: 2px 0; border: 1px dashed var(--border); border-radius: 6px; min-width: 0; max-width: 100%; box-sizing: border-box; }',
    '.tdch-view-empty { color: var(--muted); font-size: 12.5px; line-height: 1.45; padding: 10px 12px; min-width: 0; max-width: 100%; box-sizing: border-box; }',
    // wp-m2a.8 (MUST FIX): in-pane open-failure panel (message + retry).
    // Theme tokens only (same set as the rest of the pane), no hex, no assets.
    '.tdch-view-error { display: flex; flex-direction: column; align-items: flex-start; gap: 8px; margin: 10px 12px; padding: 14px 16px; border: 1px solid var(--td-callback-border, var(--border)); border-left: 3px solid var(--td-callback-border, var(--border)); border-radius: 8px; background: var(--td-callback-bg, var(--td-elev, var(--surface))); color: var(--text); font-size: 12.5px; line-height: 1.45; min-width: 0; max-width: 100%; box-sizing: border-box; }',
    '.tdch-view-error-title { font-weight: 700; color: var(--text); }',
    '.tdch-view-error-msg { color: var(--muted); word-break: break-word; overflow-wrap: anywhere; min-width: 0; max-width: 100%; }',
    '.tdch-view-error-retry { background: transparent; border: 1px solid var(--border); border-radius: 6px; color: var(--text); cursor: pointer; font-size: 12px; padding: 4px 12px; }',
    '.tdch-view-error-retry:hover { background: var(--td-hover, var(--surface)); border-color: var(--accent, var(--td-pill-mention-border, var(--border))); }',
    '.tdch-sidebar[data-ui-mode="standard"] .tdch-row[data-tdch-quiet-hidden="true"] { display: none; }',
    '.tdch-row-hash { color: var(--muted); flex: 0 0 auto; width: 13px; text-align: center; }',
    '.tdch-row-label { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text); }',
    '.tdch-row-sublabel { color: var(--muted); font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 42%; flex: 0 1 auto; }',
    '.tdch-init-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--accent, var(--td-pill-mention-border, var(--border))); flex: 0 0 auto; }',
    '.tdch-unread-pill { background: var(--td-pill-mention-bg, var(--td-elev-2, var(--surface))); color: var(--td-pill-mention-fg, var(--text)); border: 1px solid var(--td-pill-mention-border, var(--border)); border-radius: 999px; font-size: 10px; padding: 0 6px; flex: 0 0 auto; }',
    '.tdch-archived { margin-top: 2px; min-width: 0; max-width: 100%; }',
    '.tdch-archived-summary { color: var(--muted); cursor: pointer; padding: 4px 8px; list-style: none; font-size: 11.5px; border-radius: 6px; }',
    '.tdch-archived-summary:hover { background: var(--td-hover, var(--surface)); color: var(--text); }',
    '.tdch-header-wrap { display: flex; flex-direction: column; min-width: 0; max-width: 100%; box-sizing: border-box; }',
    '.tdch-header { height: 48px; min-height: 48px; display: flex; align-items: center; gap: 8px; padding: 0 12px; background: var(--td-canvas, var(--td-elev, var(--surface))); border-bottom: 1px solid var(--border); color: var(--text); min-width: 0; max-width: 100%; overflow: hidden; box-sizing: border-box; }',
    '.tdch-header-main { flex: 1 1 auto; display: flex; align-items: center; gap: 6px; min-width: 0; overflow: hidden; }',
    '.tdch-mobile-back-btn { display: none; align-items: center; justify-content: center; width: 40px; height: 40px; flex: 0 0 auto; background: transparent; border: none; border-radius: 8px; color: var(--text); font-size: 22px; line-height: 1; cursor: pointer; padding: 0; margin-left: -6px; }',
    '.tdch-mobile-back-btn:hover { background: var(--td-hover, var(--surface)); }',
    '.tdch-header-slug { font-weight: 700; color: var(--text); white-space: nowrap; flex: 0 0 auto; }',
    '.tdch-header-title { color: var(--muted); font-size: 12px; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }',
    '.tdch-epic-badge { background: var(--td-pill-agent-bg, var(--td-elev-2, var(--surface))); color: var(--td-pill-agent-fg, var(--text)); border: 1px solid var(--td-pill-agent-border, var(--border)); border-radius: 999px; font-size: 11px; padding: 1px 8px; cursor: pointer; white-space: nowrap; flex: 0 0 auto; }',
    '.tdch-zero-token-badge { background: var(--td-pill-callback-bg, var(--td-elev-2, var(--surface))); color: var(--td-pill-callback-fg, var(--text)); border: 1px solid var(--td-pill-callback-border, var(--border)); border-radius: 999px; font-size: 10px; padding: 1px 6px; white-space: nowrap; flex: 0 0 auto; }',
    '.tdch-header-filters { display: flex; align-items: center; gap: 4px; flex: 0 0 auto; }',
    '.tdch-filter-chip { background: transparent; color: var(--muted); border: 1px solid var(--border); border-radius: 999px; font-size: 11px; padding: 2px 8px; cursor: pointer; white-space: nowrap; }',
    '.tdch-filter-chip.is-active { color: var(--text); background: var(--td-elev-2, var(--surface)); border-color: var(--accent, var(--td-pill-mention-border, var(--border))); }',
    '.tdch-header-actions { margin-left: auto; display: flex; align-items: center; gap: 4px; flex: 0 0 auto; }',
    '.tdch-archive-btn { background: transparent; border: 1px solid var(--border); color: var(--muted); border-radius: 6px; font-size: 11px; padding: 2px 8px; cursor: pointer; white-space: nowrap; }',
    '.tdch-archive-btn:hover:not(:disabled) { background: var(--td-hover, var(--surface)); color: var(--text); }',
    '.tdch-archive-btn:disabled { opacity: 0.5; cursor: default; }',
    '.tdch-pin-banner { display: flex; align-items: center; gap: 6px; padding: 5px 12px; background: var(--td-quote-bg, var(--td-elev, var(--surface))); border-bottom: 1px solid var(--td-quote-border, var(--border)); color: var(--text); font-size: 12px; min-width: 0; max-width: 100%; box-sizing: border-box; overflow: hidden; }',
    '.tdch-pin-banner[data-tdch-pin-open="false"] .tdch-pin-text { display: none; }',
    '.tdch-pin-icon { flex: 0 0 auto; }',
    '.tdch-pin-text { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }',
    '.tdch-pin-edit { background: transparent; border: 1px solid transparent; color: var(--muted); border-radius: 6px; font-size: 12px; padding: 2px 6px; cursor: pointer; flex: 0 0 auto; }',
    '.tdch-pin-edit:hover { background: var(--td-hover, var(--surface)); border-color: var(--border); color: var(--text); }',
    '.tdch-timeline { display: flex; flex-direction: column; gap: 0; padding: 12px 0; overflow-y: auto; overflow-x: hidden; flex: 1 1 auto; min-height: 0; min-width: 0; max-width: 100%; box-sizing: border-box; color: var(--text); }',
    '.tdch-timeline-empty { color: var(--muted); font-size: 12.5px; padding: 16px 20px; }',
    '.tdch-msg { background: transparent; border: none; border-radius: 0; padding: 6px 20px 6px 68px; position: relative; max-width: 100%; min-width: 0; box-sizing: border-box; }',
    '.tdch-burst { background: transparent; border: none; border-radius: 0; padding: 6px 20px 6px 68px; position: relative; max-width: 100%; min-width: 0; box-sizing: border-box; }',
    '.tdch-msg:hover, .tdch-burst:hover { background: var(--td-hover, var(--surface)); }',
    '.tdch-msg-head { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; min-width: 0; }',
    '.tdch-msg-avatar { width: 36px; height: 36px; border-radius: 8px; position: absolute; left: 20px; top: 6px; display: inline-flex; align-items: center; justify-content: center; background: var(--td-elev-2, var(--surface)); border: 1px solid var(--border); font-size: 16px; flex: 0 0 auto; box-sizing: border-box; }',
    '.tdch-msg-author { font-weight: 700; color: var(--text); font-size: 13.5px; }',
    '.tdch-msg-ts { color: var(--muted); font-size: 11px; }',
    '.tdch-msg-body { color: var(--text); font-size: 13.5px; line-height: 1.48; word-break: break-word; overflow-wrap: anywhere; min-width: 0; max-width: 100%; }',
    '.tdch-msg-body br { content: ""; }',
    '.tdch-event-pill { background: var(--td-elev-2, var(--surface)); color: var(--muted); border: 1px solid var(--border); border-radius: 999px; font-size: 10px; padding: 0 6px; }',
    '.tdch-burst-count { color: var(--muted); font-size: 11px; }',
    '.tdch-burst-earlier { display: flex; flex-direction: column; }',
    '.tdch-burst-earlier-item { color: var(--muted); font-size: 12px; border-top: 1px dashed var(--border); padding: 3px 0; }',
    '.tdch-burst-toggle { background: transparent; border: none; color: var(--accent, var(--td-pill-mention-fg, var(--text))); font-size: 11.5px; cursor: pointer; padding: 2px 0; text-align: left; }',
    '.tdch-thread-pill { display: inline-flex; align-items: center; gap: 4px; background: transparent; border: 1px solid transparent; border-radius: 6px; color: var(--accent, var(--td-pill-mention-fg, var(--text))); font-size: 11.5px; font-weight: 600; cursor: pointer; padding: 3px 6px; margin-left: -6px; text-align: left; max-width: 100%; }',
    '.tdch-thread-pill:hover { background: var(--td-elev, var(--surface)); border-color: var(--border); }',
    '.tdch-reactions { display: flex; gap: 4px; flex-wrap: wrap; padding-top: 4px; }',
    '.tdch-reaction { background: var(--td-elev-2, var(--surface)); border: 1px solid var(--border); border-radius: 999px; font-size: 11px; padding: 1px 7px; color: var(--text); cursor: pointer; }',
    '.tdch-reaction-count { color: var(--muted); margin-left: 3px; }',
    '.tdch-quick-react { position: absolute; top: -12px; right: 16px; z-index: 5; display: inline-flex; align-items: center; gap: 2px; background: var(--td-elev, var(--surface)); border: 1px solid var(--td-quote-border, var(--border)); border-radius: 8px; padding: 2px 4px; box-shadow: 0 2px 8px rgba(0, 0, 0, 0.18); opacity: 0; pointer-events: none; max-width: calc(100% - 32px); box-sizing: border-box; }',
    '.tdch-msg:hover .tdch-quick-react, .tdch-burst:hover .tdch-quick-react, .tdch-msg:focus-within .tdch-quick-react { opacity: 1; pointer-events: auto; }',
    '.tdch-react-btn, .tdch-thread-action-btn { background: transparent; border: none; cursor: pointer; font-size: 13px; padding: 2px 5px; border-radius: 6px; color: var(--text); display: inline-flex; align-items: center; justify-content: center; }',
    '.tdch-react-btn:hover, .tdch-thread-action-btn:hover { background: var(--td-hover, var(--surface)); }',
    '.tdch-composer-wrap { display: flex; flex-direction: column; gap: 4px; min-width: 0; max-width: 100%; box-sizing: border-box; }',
    '.tdch-composer-box { border: 1px solid var(--td-quote-border, var(--border)); border-radius: 10px; background: var(--td-elev, var(--surface)); margin: 8px 16px calc(10px + env(safe-area-inset-bottom, 0px)); display: flex; flex-direction: column; position: relative; max-width: calc(100% - 32px); min-width: 0; box-sizing: border-box; }',
    '.tdch-composer-input { width: 100%; min-height: 40px; max-height: 160px; background: transparent; color: var(--text); border: none; padding: 10px 12px 6px; box-sizing: border-box; resize: none; outline: none; font: inherit; font-size: 13.5px; line-height: 1.45; }',
    '.tdch-composer-bar { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 6px 8px 6px 10px; border-top: 1px solid var(--border); flex-wrap: nowrap; min-width: 0; box-sizing: border-box; }',
    '.tdch-composer-meta { display: flex; align-items: center; gap: 6px; min-width: 0; overflow: hidden; flex: 1 1 auto; }',
    '.tdch-send-btn { background: var(--td-elev-2, var(--surface)); color: var(--muted); border: 1px solid var(--border); border-radius: 7px; font-size: 12px; font-weight: 600; padding: 4px 11px; cursor: pointer; white-space: nowrap; flex: 0 0 auto; }',
    '.tdch-send-btn:disabled { opacity: 0.45; cursor: default; }',
    '.tdch-send-btn.is-ready:not(:disabled) { background: var(--accent, var(--td-pill-mention-bg, var(--surface))); color: var(--td-canvas, var(--text)); border-color: var(--accent, var(--td-pill-mention-border, var(--border))); }',
    '.tdch-mention-pop { position: absolute; bottom: calc(100% + 6px); left: 0; right: 0; max-width: 100%; max-height: 220px; overflow: auto; background: var(--td-elev, var(--surface)); border: 1px solid var(--border); border-radius: 8px; z-index: 50; box-sizing: border-box; }',
    '.tdch-wake-pill { border-radius: 999px; font-size: 11px; padding: 2px 8px; border: 1px solid var(--border); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; max-width: 100%; }',
    '.tdch-wake-pill--zero, .tdch-wake-pill--suppressed { background: var(--td-pill-callback-bg, var(--td-elev-2, var(--surface))); color: var(--td-pill-callback-fg, var(--muted)); border-color: var(--td-pill-callback-border, var(--border)); }',
    '.tdch-wake-pill--wake { background: var(--td-pill-mention-bg, var(--td-elev-2, var(--surface))); color: var(--td-pill-mention-fg, var(--text)); border-color: var(--td-pill-mention-border, var(--border)); }',
    '.tdch-suppress-toggle { background: transparent; border: 1px solid var(--border); color: var(--muted); border-radius: 999px; font-size: 11px; padding: 2px 8px; cursor: pointer; white-space: nowrap; flex: 0 0 auto; }',
    '.tdch-suppress-toggle[aria-pressed="true"] { color: var(--text); background: var(--td-elev-2, var(--surface)); }',
    '.tdch-broadcast-hint { color: var(--muted); font-size: 11px; padding: 0 18px 6px; }',
    '.tdch-thread-drawer { display: flex; flex-direction: column; gap: 8px; padding: 8px; color: var(--text); min-width: 0; max-width: 100%; box-sizing: border-box; }',
    '.tdch-thread-drawer .tdch-msg-avatar { position: static; width: 24px; height: 24px; border-radius: 6px; font-size: 13px; }',
    '.tdch-thread-root { background: var(--td-elev, var(--surface)); border: 1px solid var(--border); border-radius: 8px; padding: 6px 8px; }',
    '.tdch-thread-count { color: var(--muted); font-size: 11px; padding-top: 2px; }',
    '.tdch-thread-replies { display: flex; flex-direction: column; }',
    '.tdch-thread-reply { border-top: 1px solid var(--border); padding: 6px 2px; }',
    '.tdch-thread-empty { color: var(--muted); font-size: 12px; }',
    '.tdch-thread-composer { display: flex; flex-direction: column; gap: 4px; }',
    '.tdch-thread-reply-input { width: 100%; background: var(--td-canvas, var(--surface)); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 6px 8px; resize: vertical; font: inherit; box-sizing: border-box; }',
    '.tdch-thread-composer-side { display: flex; justify-content: flex-end; }',
    '.tdch-thread-submit { background: var(--td-pill-mention-bg, var(--td-elev-2, var(--surface))); color: var(--td-pill-mention-fg, var(--text)); border: 1px solid var(--td-pill-mention-border, var(--border)); border-radius: 8px; font-size: 12px; padding: 4px 10px; cursor: pointer; }',
    '.tdch-muted { color: var(--muted); }',
  ].join("\n");

  // ---------------------------------------------------------------------------
  // Small shared helpers
  // ---------------------------------------------------------------------------

  function escHtml(raw) {
    return String(raw === null || raw === undefined ? "" : raw)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function parseTimestampMs(raw) {
    if (typeof raw === "number" && Number.isFinite(raw)) {
      return raw > 1e12 ? raw : raw * 1000;
    }
    const text = String(raw === null || raw === undefined ? "" : raw).trim();
    if (!text) return NaN;
    if (/^\d+(?:\.\d+)?$/.test(text)) {
      const n = Number(text);
      return Number.isFinite(n) ? (n > 1e12 ? n : n * 1000) : NaN;
    }
    const parsed = Date.parse(text);
    return Number.isFinite(parsed) ? parsed : NaN;
  }

  function toInt(raw) {
    const n = Number(raw);
    return Number.isFinite(n) ? Math.floor(n) : 0;
  }

  function capitalize(text) {
    const str = String(text || "");
    if (!str) return "";
    return str.charAt(0).toUpperCase() + str.slice(1);
  }

  function normalizeHandleToken(raw) {
    return String(raw === null || raw === undefined ? "" : raw).trim().replace(/^@+/, "").toLowerCase();
  }

  function normalizeRole(raw) {
    const r = String(raw === null || raw === undefined ? "" : raw).trim().toLowerCase();
    if (r === "den_lead" || r === "den-lead" || r === "meta_alpha") return "den_lead";
    if (r === "alpha" || r === "lead") return "alpha";
    if (r === "beta") return "beta";
    if (r === "reviewer" || r === "review") return "reviewer";
    if (r === "pup" || r === "worker") return "pup";
    return r || "pup";
  }

  function classifyPresenceState(session, nowMs) {
    if (!session || typeof session !== "object") return "idle";
    if (session.archived) return "idle";
    const rawStatus = String(session.status || session.state || "").trim().toLowerCase();
    if (WORKING_STATES.indexOf(rawStatus) !== -1) return "working";
    if (BLOCKED_STATES.indexOf(rawStatus) !== -1) return "blocked";
    if (rawStatus === "stopped" || rawStatus === "cancelled" || rawStatus === "canceled") return "idle";
    const role = normalizeRole(session.role || session.tier);
    const refNow = Number.isFinite(nowMs) ? nowMs : Date.now();
    const updatedMs = parseTimestampMs(session.updated_at || session.last_activity_at || session.created_at);
    if (DONE_STATES.indexOf(rawStatus) !== -1 || !rawStatus) {
      if (role === "alpha" || role === "den_lead") return "online";
      if (Number.isFinite(updatedMs) && (refNow - updatedMs) <= ONLINE_RECENCY_MS) return "online";
    }
    return "idle";
  }

  function presenceSortRank(presence) {
    if (presence === "working") return 0;
    if (presence === "blocked") return 1;
    if (presence === "online") return 2;
    return 3;
  }

  // "3:12 AM" — deterministic shape regardless of the runner timezone.
  function formatClockTime(ts) {
    const ms = parseTimestampMs(ts);
    if (!Number.isFinite(ms)) return "";
    const d = new Date(ms);
    let h = d.getHours();
    const m = d.getMinutes();
    const ampm = h >= 12 ? "PM" : "AM";
    h = h % 12;
    if (h === 0) h = 12;
    return h + ":" + (m < 10 ? "0" + m : String(m)) + " " + ampm;
  }

  function formatRelativeTime(ts, nowMs) {
    const ms = parseTimestampMs(ts);
    if (!Number.isFinite(ms)) return "";
    const now = Number.isFinite(nowMs) ? nowMs : Date.now();
    const diff = Math.max(0, now - ms);
    if (diff < 45000) return "just now";
    const mins = Math.round(diff / 60000);
    if (mins < 60) return mins + "m ago";
    const hours = Math.round(mins / 60);
    if (hours < 24) return hours + "h ago";
    const days = Math.round(hours / 24);
    return days + "d ago";
  }

  function looksLikeModelString(raw) {
    const text = String(raw || "").trim();
    if (!text) return false;
    if (text.indexOf("/") !== -1) return true; // "basalt/llama-3-70b" route strings
    const parts = text.split(/[-_.]/);
    if (parts.length < 2) return false;
    return MODEL_VENDOR_TOKENS.indexOf(parts[0].toLowerCase()) !== -1;
  }

  function bodyToHtml(rawBody) {
    return escHtml(rawBody).replace(/\r?\n/g, "<br>");
  }

  // ---------------------------------------------------------------------------
  // Alpha roster index (shared by resolveChannelAuthor, mention resolution and
  // autocomplete). Accepts the /api/alphas list or a handle-keyed map.
  // ---------------------------------------------------------------------------

  function collectAliasList(entry) {
    const out = [];
    const sources = [entry.aliases, entry.alias_handles, entry.aliasHandles];
    for (let s = 0; s < sources.length; s += 1) {
      const src = sources[s];
      if (!Array.isArray(src)) continue;
      for (let i = 0; i < src.length; i += 1) {
        const tok = normalizeHandleToken(src[i]);
        if (tok && out.indexOf(tok) === -1) out.push(tok);
      }
    }
    return out;
  }

  function firstEmojiFrom(record) {
    if (!record || typeof record !== "object") return "";
    const keys = ["avatar_emoji", "emoji", "avatar"];
    for (let i = 0; i < keys.length; i += 1) {
      const val = String(record[keys[i]] || "").trim();
      if (val) return val.slice(0, 16);
    }
    return "";
  }

  function buildAlphaIndex(alphas) {
    const index = { items: [], byToken: Object.create(null), nameFirst: Object.create(null) };
    const list = [];
    if (Array.isArray(alphas)) {
      for (let i = 0; i < alphas.length; i += 1) {
        if (alphas[i] && typeof alphas[i] === "object") list.push(alphas[i]);
      }
    } else if (alphas && typeof alphas === "object") {
      const keys = Object.keys(alphas);
      for (let i = 0; i < keys.length; i += 1) {
        const val = alphas[keys[i]];
        if (!val || typeof val !== "object") continue;
        const rec = Object.assign({}, val);
        if (!rec.handle) rec.handle = keys[i];
        list.push(rec);
      }
    }
    for (let i = 0; i < list.length; i += 1) {
      const entry = list[i];
      const handle = normalizeHandleToken(entry.handle);
      const name = String(entry.name || entry.display_name || "").trim();
      const item = {
        handle: handle,
        name: name,
        aliases: collectAliasList(entry),
        emoji: firstEmojiFrom(entry),
        role: normalizeRole(entry.role || entry.tier || (handle ? "alpha" : "")),
        stackLabel: String(entry.stack_label || entry.stack || "").trim(),
        raw: entry,
      };
      index.items.push(item);
      if (handle && !Object.prototype.hasOwnProperty.call(index.byToken, handle)) {
        index.byToken[handle] = item;
      }
      for (let a = 0; a < item.aliases.length; a += 1) {
        const tok = item.aliases[a];
        if (!Object.prototype.hasOwnProperty.call(index.byToken, tok)) {
          index.byToken[tok] = item;
        }
      }
      const first = name ? name.split(/\s+/)[0].toLowerCase() : "";
      if (first && handle) {
        if (!Object.prototype.hasOwnProperty.call(index.nameFirst, first)) {
          index.nameFirst[first] = Object.create(null);
        }
        index.nameFirst[first][handle] = item;
      }
    }
    return index;
  }

  function lookupRosterItem(token, index) {
    if (!token) return null;
    if (Object.prototype.hasOwnProperty.call(index.byToken, token)) {
      return index.byToken[token];
    }
    const nameHits = Object.prototype.hasOwnProperty.call(index.nameFirst, token)
      ? index.nameFirst[token]
      : null;
    if (nameHits) {
      const keys = Object.keys(nameHits);
      if (keys.length === 1) return nameHits[keys[0]];
    }
    return null;
  }

  function sanitizeDisplayName(raw) {
    const text = String(raw || "").trim();
    if (!text) return "";
    if (looksLikeModelString(text)) return "";
    return text;
  }

  // ---------------------------------------------------------------------------
  // Canonical live Alpha display name & emoji PFP resolution (spec §5.2.3)
  // ---------------------------------------------------------------------------

  function resolveChannelAuthor(author, alphasListOrMap) {
    const rec = (author && typeof author === "object") ? author : {};
    const index = buildAlphaIndex(alphasListOrMap);
    const kind = String(rec.kind || "").trim().toLowerCase();
    const role = String(rec.role || "").trim().toLowerCase();
    const rawHandle = normalizeHandleToken(rec.handle);
    const rawDisplay = String(rec.display_name || rec.displayName || "").trim();
    const rawEmoji = firstEmojiFrom(rec);

    if (kind === "system" || (role === "system" && kind !== "human" && kind !== "agent")) {
      return {
        displayName: "System",
        avatarEmoji: SYSTEM_AUTHOR_EMOJI,
        handle: rawHandle || "system",
        isSystem: true,
        isHuman: false,
        resolved: false,
        resolvedVia: "none",
        originalHandle: rawHandle,
      };
    }

    const isHuman = kind === "human" || role === "human";
    if (isHuman) {
      let displayName = sanitizeDisplayName(rawDisplay);
      if (!displayName && rawHandle && !looksLikeModelString(rawHandle)) {
        displayName = capitalize(rawHandle);
      }
      if (!displayName) displayName = "Human";
      return {
        displayName: displayName,
        avatarEmoji: rawEmoji || HUMAN_FALLBACK_EMOJI,
        handle: rawHandle || "human",
        isSystem: false,
        isHuman: true,
        resolved: false,
        resolvedVia: "none",
        originalHandle: rawHandle,
      };
    }

    // Agent author: canonical handle -> registered alias -> unique display
    // first token (mirrors channels_routes.resolve_channel_mention order).
    let item = lookupRosterItem(rawHandle, index);
    let resolvedVia = item ? "roster" : "none";
    if (!item) {
      const ownAliases = collectAliasList(rec);
      for (let i = 0; i < ownAliases.length && !item; i += 1) {
        item = lookupRosterItem(ownAliases[i], index);
        if (item) resolvedVia = "roster";
      }
    }
    if (!item && rawDisplay) {
      const firstTok = rawDisplay.split(/\s+/)[0].toLowerCase();
      const byName = lookupRosterItem(firstTok, index);
      if (byName) {
        item = byName;
        resolvedVia = "roster";
      }
    }
    if (!item && rawHandle && Object.prototype.hasOwnProperty.call(LEGACY_DISPLAY_FALLBACKS, rawHandle)) {
      return {
        displayName: LEGACY_DISPLAY_FALLBACKS[rawHandle],
        avatarEmoji: rawEmoji || AGENT_FALLBACK_EMOJI,
        handle: rawHandle,
        isSystem: false,
        isHuman: false,
        resolved: true,
        resolvedVia: "legacy",
        originalHandle: rawHandle,
      };
    }

    let displayName = "";
    let avatarEmoji = "";
    let handle = rawHandle;
    let resolved = false;
    if (item) {
      if (item.handle) handle = item.handle;
      resolved = handle !== rawHandle;
      displayName = item.name ? String(item.name).trim() : "";
      avatarEmoji = item.emoji || "";
    }
    if (!displayName) displayName = sanitizeDisplayName(rawDisplay);
    if (!displayName && handle && !looksLikeModelString(handle)) displayName = capitalize(handle);
    if (!displayName) displayName = "Agent";
    if (!avatarEmoji) avatarEmoji = rawEmoji;
    if (!avatarEmoji) avatarEmoji = AGENT_FALLBACK_EMOJI;
    // Never display a raw model string (wp-06a.28): fall back to the canonical
    // handle when it is human-readable, else a neutral "Agent".
    if (looksLikeModelString(displayName)) {
      displayName = (handle && !looksLikeModelString(handle)) ? capitalize(handle) : "Agent";
    }
    if (looksLikeModelString(avatarEmoji) || MODEL_VENDOR_TOKENS.indexOf(avatarEmoji.toLowerCase()) !== -1) {
      avatarEmoji = AGENT_FALLBACK_EMOJI;
    }
    return {
      displayName: displayName,
      avatarEmoji: avatarEmoji,
      handle: handle || rawHandle,
      isSystem: false,
      isHuman: false,
      resolved: resolved,
      resolvedVia: resolvedVia,
      originalHandle: rawHandle,
    };
  }

  // ---------------------------------------------------------------------------
  // Sidebar grouping & sorting (spec §5.1)
  // ---------------------------------------------------------------------------

  function decorateChannelRow(ch, uiMode) {
    const slug = String(ch.slug || "").trim();
    const kind = String(ch.kind || "").trim() || "custom";
    const displayName = String(ch.display_name || "").trim();
    const unreadCount = Math.max(0, toInt(ch.unread_count));
    const lastActivityMs = parseTimestampMs(ch.last_message_at || ch.updated_at || ch.created_at);
    const epicId = String(ch.initiative_id || ch.epic_id || "").trim();
    let label = "";
    let subLabel = "";
    let quietHidden = false;
    if (kind === "system") {
      label = slug;
      subLabel = "";
      // Standard mode folds read system feeds quietly; unread always shows.
      quietHidden = uiMode === "standard" && unreadCount === 0;
    } else if (kind === "initiative") {
      if (uiMode === "standard") {
        label = displayName || slug;
        subLabel = slug ? "#" + slug : "";
      } else {
        label = slug;
        subLabel = displayName;
      }
    } else {
      label = displayName || slug;
      subLabel = (displayName && slug && displayName !== slug) ? "#" + slug : "";
    }
    return {
      id: String(ch.id || ""),
      slug: slug,
      kind: kind,
      status: String(ch.status || "active").toLowerCase(),
      epicId: epicId,
      displayName: displayName,
      unreadCount: unreadCount,
      lastActivityMs: Number.isFinite(lastActivityMs) ? lastActivityMs : 0,
      quietHidden: quietHidden,
      label: label,
      subLabel: subLabel,
      isCouncil: false,
    };
  }

  function comparePinnedSystem(a, b) {
    const rankA = Object.prototype.hasOwnProperty.call(SYSTEM_PIN_RANK, a.slug) ? SYSTEM_PIN_RANK[a.slug] : 2;
    const rankB = Object.prototype.hasOwnProperty.call(SYSTEM_PIN_RANK, b.slug) ? SYSTEM_PIN_RANK[b.slug] : 2;
    if (rankA !== rankB) return rankA - rankB;
    if (b.lastActivityMs !== a.lastActivityMs) return b.lastActivityMs - a.lastActivityMs;
    if (a.slug < b.slug) return -1;
    if (a.slug > b.slug) return 1;
    return 0;
  }

  function compareRecency(a, b) {
    if (b.lastActivityMs !== a.lastActivityMs) return b.lastActivityMs - a.lastActivityMs;
    const sa = a.slug || a.label || "";
    const sb = b.slug || b.label || "";
    if (sa < sb) return -1;
    if (sa > sb) return 1;
    return 0;
  }

  function mapCouncilRows(councils, activeProjectId) {
    const raw = Array.isArray(councils) ? councils : [];
    const rows = [];
    for (let i = 0; i < raw.length; i += 1) {
      const c = raw[i];
      if (!c || typeof c !== "object" || !c.id) continue;
      if (c.archived || String(c.status || "").toLowerCase() === "archived") continue;
      if (activeProjectId && String(c.project_id || "") !== activeProjectId) continue;
      const updatedMs = parseTimestampMs(c.updated_at || c.created_at);
      rows.push({
        id: String(c.id),
        isCouncil: true,
        kind: "council",
        slug: "",
        epicId: "",
        displayName: String(c.topic || c.title || c.display_name || "Council").trim() || "Council",
        unreadCount: 0,
        lastActivityMs: Number.isFinite(updatedMs) ? updatedMs : 0,
        quietHidden: false,
        label: String(c.topic || c.title || c.display_name || "Council").trim() || "Council",
        subLabel: "",
      });
    }
    return rows;
  }

  function groupChannelsForSidebar(channels, councils, opts) {
    const options = opts || {};
    const uiMode = options.uiMode === "power" ? "power" : "standard";
    const activeProjectId = options.activeProjectId ? String(options.activeProjectId) : "";
    const nowMs = Number.isFinite(options.nowMs) ? options.nowMs : Date.now();

    const raw = Array.isArray(channels) ? channels : [];
    const system = [];
    const initiatives = [];
    const custom = [];
    const archived = [];
    for (let i = 0; i < raw.length; i += 1) {
      const ch = raw[i];
      if (!ch || typeof ch !== "object" || !ch.id) continue;
      if (activeProjectId && String(ch.project_id || "") !== activeProjectId) continue;
      const row = decorateChannelRow(ch, uiMode);
      if (row.status === "archived") archived.push(row);
      else if (row.kind === "system") system.push(row);
      else if (row.kind === "initiative") initiatives.push(row);
      else custom.push(row);
    }
    system.sort(comparePinnedSystem);
    initiatives.sort(compareRecency);
    custom.sort(compareRecency);
    archived.sort(compareRecency);
    const councilRows = mapCouncilRows(councils, activeProjectId);

    let totalUnread = 0;
    const activeGroups = [system, initiatives, custom];
    for (let g = 0; g < activeGroups.length; g += 1) {
      for (let i = 0; i < activeGroups[g].length; i += 1) {
        totalUnread += activeGroups[g][i].unreadCount;
      }
    }

    return {
      uiMode: uiMode,
      nowMs: nowMs,
      system: system,
      initiatives: initiatives,
      custom: custom,
      councils: councilRows,
      archived: archived,
      archivedCount: archived.length,
      totalUnread: totalUnread,
    };
  }

  // ---------------------------------------------------------------------------
  // Consecutive same-sender burst grouping (spec §5.2.2; shared with wp-06a.28)
  // ---------------------------------------------------------------------------

  function burstSenderKey(msg) {
    const author = (msg && msg.author && typeof msg.author === "object") ? msg.author : {};
    const kind = String(author.kind || "").trim().toLowerCase();
    if (kind === "system") return "system";
    return "user:" + normalizeHandleToken(author.handle);
  }

  function isBurstDisqualifier(msg) {
    if (!msg || typeof msg !== "object") return false;
    if (msg.pinned === true) return true;
    const meta = (msg.meta && typeof msg.meta === "object") ? msg.meta : {};
    if (meta.pinned === true) return true;
    if (meta.decision_card === true || meta.action_card === true) return true;
    if (meta.card_type) return true;
    if (String(msg.kind || "").trim() === "decision_card") return true;
    if ((Number(msg.reply_count) || 0) > 0) return true; // thread root with replies
    const author = (msg.author && typeof msg.author === "object") ? msg.author : {};
    const kind = String(author.kind || "").trim().toLowerCase();
    const role = String(author.role || "").trim().toLowerCase();
    if (kind === "human" || role === "human") return true; // human-authored interruption
    return false;
  }

  function gapWithinWindow(prev, msg, windowMs) {
    const a = parseTimestampMs(prev.ts);
    const b = parseTimestampMs(msg.ts);
    if (!Number.isFinite(a) || !Number.isFinite(b)) return false;
    return (b - a) <= windowMs;
  }

  function makeBurst(run) {
    const first = run[0];
    const last = run[run.length - 1];
    return {
      type: "burst",
      id: "burst:" + String(first.id || first.ts || "0") + ":" + String(last.id || last.ts || "0"),
      latest: last,
      earlier: run.slice(0, -1),
      count: run.length,
      senderHandle: burstSenderKey(last).replace(/^user:/, "").replace(/^system$/, "system"),
      author: (last.author && typeof last.author === "object") ? last.author : {},
    };
  }

  function groupConsecutiveBursts(messages, opts) {
    const options = opts || {};
    const windowMs = Number.isFinite(options.windowMs) ? options.windowMs : BURST_WINDOW_MS_DEFAULT;
    const raw = Array.isArray(messages) ? messages : [];
    const list = [];
    for (let i = 0; i < raw.length; i += 1) {
      if (raw[i] && typeof raw[i] === "object") list.push(raw[i]);
    }
    const out = [];
    let run = [];
    let runBlocked = false;

    function flushRun() {
      if (run.length === 0) {
        runBlocked = false;
        return;
      }
      if (!runBlocked && run.length >= 2) {
        out.push(makeBurst(run));
      } else {
        for (let i = 0; i < run.length; i += 1) {
          out.push({ type: "single", message: run[i] });
        }
      }
      run = [];
      runBlocked = false;
    }

    for (let i = 0; i < list.length; i += 1) {
      const msg = list[i];
      // Threaded replies never join a top-level burst.
      if (String(msg.thread_root_id || "").trim()) {
        flushRun();
        out.push({ type: "single", message: msg });
        continue;
      }
      const disqualify = isBurstDisqualifier(msg);
      const prev = run.length > 0 ? run[run.length - 1] : null;
      const sameSender = prev !== null && burstSenderKey(prev) === burstSenderKey(msg);
      const withinWindow = prev !== null && gapWithinWindow(prev, msg, windowMs);
      if (prev === null) {
        run = [msg];
        runBlocked = disqualify;
      } else if (sameSender && withinWindow && !disqualify && !runBlocked) {
        run.push(msg);
      } else {
        flushRun();
        run = [msg];
        runBlocked = disqualify;
      }
    }
    flushRun();
    return out;
  }

  // ---------------------------------------------------------------------------
  // Composer mention parsing & wake analysis (spec §4.2 / §5.3)
  // ---------------------------------------------------------------------------

  // Exact JS mirror of channels.py parse_mentions: code spans excluded,
  // unique lowercase handles in order of appearance.
  function parseMentionHandles(body) {
    const text = String(body === null || body === undefined ? "" : body);
    if (!text) return [];
    const stripped = text.replace(MENTION_FENCED_RE, "\n").replace(MENTION_INLINE_CODE_RE, " ");
    const seen = Object.create(null);
    const handles = [];
    MENTION_RE.lastIndex = 0;
    let match;
    while ((match = MENTION_RE.exec(stripped)) !== null) {
      const handle = String(match[1] || "").toLowerCase();
      if (handle && !Object.prototype.hasOwnProperty.call(seen, handle)) {
        seen[handle] = true;
        handles.push(handle);
      }
      if (match.index === MENTION_RE.lastIndex) MENTION_RE.lastIndex += 1;
    }
    return handles;
  }

  function resolveMentionTarget(handle, index, sessions) {
    const token = normalizeHandleToken(handle);
    if (!token) return null;
    const item = lookupRosterItem(token, index);
    if (item) {
      return {
        handle: item.handle || token,
        displayName: item.name || capitalize(token),
        avatarEmoji: item.emoji || AGENT_FALLBACK_EMOJI,
        threadId: String(item.raw.thread_id || "").trim(),
        role: item.role,
        source: "roster",
      };
    }
    const list = Array.isArray(sessions) ? sessions : [];
    for (let i = 0; i < list.length; i += 1) {
      const s = list[i];
      if (!s || typeof s !== "object" || s.archived) continue;
      const sh = normalizeHandleToken(s.alpha_handle || s.handle);
      if (sh && sh === token) {
        return {
          handle: token,
          displayName: String(s.display_title || s.label || s.title || "").trim() || capitalize(token),
          avatarEmoji: firstEmojiFrom(s) || AGENT_FALLBACK_EMOJI,
          threadId: String(s.id || "").trim(),
          role: normalizeRole(s.role || s.tier || "beta"),
          source: "session",
        };
      }
    }
    return null;
  }

  function analyzeComposerDraft(text, alphas, opts) {
    const options = opts || {};
    const raw = String(text === null || text === undefined ? "" : text);
    const mentions = parseMentionHandles(raw);
    const index = buildAlphaIndex(alphas);
    const sessions = Array.isArray(options.sessions) ? options.sessions : [];
    const wakeTargets = [];
    const broadcasts = [];
    const unknownMentions = [];
    const seenTarget = Object.create(null);
    for (let i = 0; i < mentions.length; i += 1) {
      const handle = mentions[i];
      if (Object.prototype.hasOwnProperty.call(BROADCAST_HANDLE_SET, handle)) {
        if (broadcasts.indexOf(handle) === -1) broadcasts.push(handle);
        continue; // spec §4.2: broadcasts never wake anyone in v1
      }
      const resolved = resolveMentionTarget(handle, index, sessions);
      if (!resolved) {
        if (unknownMentions.indexOf(handle) === -1) unknownMentions.push(handle);
        continue;
      }
      if (Object.prototype.hasOwnProperty.call(seenTarget, resolved.handle)) continue;
      seenTarget[resolved.handle] = true;
      wakeTargets.push(resolved);
    }
    const broadcastHint = broadcasts.length > 0 ? BROADCAST_HINT : "";
    let wakePreview;
    if (wakeTargets.length === 0) {
      wakePreview = { mode: "zero_token", label: ZERO_TOKEN_LABEL };
    } else if (options.suppressWake === true) {
      wakePreview = {
        mode: "suppressed",
        label: SUPPRESSED_LABEL,
        targets: wakeTargets,
      };
    } else {
      const names = [];
      for (let i = 0; i < wakeTargets.length; i += 1) names.push(wakeTargets[i].displayName);
      wakePreview = {
        mode: "wake",
        label: WAKE_LABEL_PREFIX + names.join(", "),
        powerSuffix: WAKE_POWER_SUFFIX,
        targets: wakeTargets,
      };
    }
    return {
      text: raw,
      mentions: mentions,
      wakeTargets: wakeTargets,
      broadcasts: broadcasts,
      unknownMentions: unknownMentions,
      broadcastHint: broadcastHint,
      wakePreview: wakePreview,
    };
  }

  function filterMentionCandidates(query, alphas, sessions) {
    const q = normalizeHandleToken(query);
    const index = buildAlphaIndex(alphas);
    const nowMs = Date.now();
    const sessionByHandle = Object.create(null);
    const sess = Array.isArray(sessions) ? sessions : [];
    for (let i = 0; i < sess.length; i += 1) {
      const s = sess[i];
      if (!s || typeof s !== "object" || s.archived) continue;
      const h = normalizeHandleToken(s.alpha_handle || s.handle);
      if (h && !Object.prototype.hasOwnProperty.call(sessionByHandle, h)) sessionByHandle[h] = s;
    }
    const scored = [];
    for (let i = 0; i < index.items.length; i += 1) {
      const item = index.items[i];
      if (!item.handle) continue;
      if (Object.prototype.hasOwnProperty.call(BROADCAST_HANDLE_SET, item.handle)) continue;
      const name = item.name || capitalize(item.handle);
      const nameLower = name.toLowerCase();
      let rank;
      if (!q) {
        rank = 3;
      } else if (item.handle.indexOf(q) === 0) {
        rank = 0;
      } else {
        let aliasHit = false;
        for (let a = 0; a < item.aliases.length; a += 1) {
          if (item.aliases[a].indexOf(q) === 0) {
            aliasHit = true;
            break;
          }
        }
        if (aliasHit) rank = 1;
        else if (nameLower.indexOf(q) === 0) rank = 2;
        else if (
          item.handle.indexOf(q) !== -1 ||
          nameLower.indexOf(q) !== -1 ||
          item.aliases.some(function (a) { return a.indexOf(q) !== -1; })
        ) rank = 4;
        else continue;
      }
      const s = Object.prototype.hasOwnProperty.call(sessionByHandle, item.handle)
        ? sessionByHandle[item.handle]
        : null;
      const presence = s ? classifyPresenceState(s, nowMs) : "idle";
      scored.push({
        handle: item.handle,
        displayName: name,
        avatarEmoji: item.emoji || AGENT_FALLBACK_EMOJI,
        presence: presence,
        role: item.role || "alpha",
        stackLabel: item.stackLabel,
        _rank: rank,
        _presenceRank: presenceSortRank(presence),
        _name: nameLower,
      });
    }
    scored.sort(function (a, b) {
      if (a._rank !== b._rank) return a._rank - b._rank;
      if (a._presenceRank !== b._presenceRank) return a._presenceRank - b._presenceRank;
      if (a._name < b._name) return -1;
      if (a._name > b._name) return 1;
      return 0;
    });
    const cap = Math.min(MENTION_CANDIDATE_CAP, scored.length);
    const out = [];
    for (let i = 0; i < cap; i += 1) {
      const item = scored[i];
      out.push({
        handle: item.handle,
        displayName: item.displayName,
        avatarEmoji: item.avatarEmoji,
        presence: item.presence,
        role: item.role,
        stackLabel: item.stackLabel,
      });
    }
    return out;
  }

  // ---------------------------------------------------------------------------
  // HTML renderers (theme-safe, XSS-escaped; Phase 2 mounts them into the DOM)
  // ---------------------------------------------------------------------------

  function channelRowHtml(row, activeId) {
    const r = (row && typeof row === "object") ? row : {};
    const id = String(r.id || "");
    const isActive = id !== "" && id === String(activeId || "");
    const isCouncil = Boolean(r.isCouncil);
    const attrs = [];
    attrs.push('type="button"');
    let cls = "tdch-row";
    if (isActive) cls += " is-active";
    if (r.quietHidden) cls += " tdch-row--quiet";
    attrs.push('class="' + cls + '"');
    if (isCouncil) attrs.push('data-council-id="' + escHtml(id) + '"');
    else attrs.push('data-channel-id="' + escHtml(id) + '"');
    attrs.push('data-tdch-kind="' + escHtml(isCouncil ? "council" : (r.kind || "custom")) + '"');
    if (r.quietHidden) attrs.push('data-tdch-quiet-hidden="true"');
    if (isActive) attrs.push('aria-current="true"');
    const inner = [];
    inner.push('<span class="tdch-row-hash" aria-hidden="true">' + (isCouncil ? "⚖" : "#") + '</span>');
    if (!isCouncil && r.kind === "initiative") {
      inner.push('<span class="tdch-init-dot" aria-hidden="true"></span>');
    }
    inner.push('<span class="tdch-row-label">' + escHtml(r.label || r.displayName || id) + '</span>');
    if (r.subLabel) {
      inner.push('<span class="tdch-row-sublabel">' + escHtml(r.subLabel) + '</span>');
    }
    const unread = Math.max(0, toInt(r.unreadCount));
    if (unread > 0) {
      inner.push('<span class="tdch-unread-pill" data-unread-count="' + unread + '">' + unread + '</span>');
    }
    return '<button ' + attrs.join(" ") + '>' + inner.join("") + '</button>';
  }

  function renderSidebarGroupHtml(key, rows, activeId) {
    const list = Array.isArray(rows) ? rows : [];
    if (list.length === 0) return "";
    const parts = [];
    parts.push('<div class="tdch-group" data-tdch-group="' + escHtml(key) + '">');
    for (let i = 0; i < list.length; i += 1) {
      parts.push(channelRowHtml(list[i], activeId));
    }
    parts.push('</div>');
    return parts.join("");
  }

  function renderChannelsSidebarHtml(grouped, activeChannelId, opts) {
    const g = (grouped && typeof grouped === "object") ? grouped : {};
    const options = opts || {};
    const uiMode = options.uiMode === "power" ? "power" : "standard";
    const collapsed = options.collapsed === true;
    const activeId = String(activeChannelId === null || activeChannelId === undefined ? "" : activeChannelId);
    const sysRows = Array.isArray(g.system) ? g.system : [];
    const initRows = Array.isArray(g.initiatives) ? g.initiatives : [];
    const customRows = Array.isArray(g.custom) ? g.custom : [];
    const councilRows = Array.isArray(g.councils) ? g.councils : [];
    const archived = Array.isArray(g.archived) ? g.archived : [];
    const visibleCount = sysRows.filter(function (r) { return !(uiMode === "standard" && r && r.quietHidden); }).length
      + initRows.length + customRows.length + councilRows.length;
    const totalUnread = Math.max(0, toInt(g.totalUnread));
    // wp-m2a.7: Global ("All Projects") view — channels are project-scoped
    // (an unscoped GET /api/channels is a 400 and loadChannels bails), so the
    // section can never fill. Show an explicit project-pick hint instead of a
    // silently empty list. Only when the caller passes an EMPTY
    // activeProjectId: undefined/null (pure renderer calls, other hosts) keeps
    // the legacy markup.
    const optsProjectRaw = (options.activeProjectId === undefined || options.activeProjectId === null)
      ? null : String(options.activeProjectId).trim();
    const noProjectSelected = optsProjectRaw === "";
    const channelRowCount = sysRows.length + initRows.length + customRows.length;
    const showGlobalHint = noProjectSelected && channelRowCount === 0;
    const parts = [];
    parts.push('<div class="tdch-sidebar" data-ui-mode="' + escHtml(uiMode) + '" data-tdch-collapsed="' + (collapsed ? "true" : "false") + '">');
    parts.push('<div class="tdch-sidebar-head">');
    parts.push('<button type="button" class="tdch-channels-toggle" data-tdch-channels-toggle="true" aria-expanded="' + (collapsed ? "false" : "true") + '">');
    parts.push('<span class="tdch-channels-chevron" aria-hidden="true">' + (collapsed ? "▸" : "▾") + '</span>');
    parts.push('<span class="tdch-sidebar-title">Channels</span>');
    parts.push('<span class="tdch-channels-count">' + visibleCount + '</span>');
    if (collapsed && totalUnread > 0) {
      parts.push('<span class="tdch-unread-pill tdch-channels-unread" data-channels-collapsed-unread="' + totalUnread + '">' + totalUnread + '</span>');
    }
    parts.push('</button>');
    parts.push('</div>');
    parts.push('<div class="tdch-channels-body" data-tdch-channels-body="true"' + (collapsed ? " hidden" : "") + '>');
    parts.push(renderSidebarGroupHtml("system", sysRows, activeId));
    if (sysRows.length > 0 && (initRows.length > 0 || customRows.length > 0 || councilRows.length > 0)) {
      parts.push('<div class="tdch-list-sep" aria-hidden="true"></div>');
    }
    parts.push(renderSidebarGroupHtml("initiatives", initRows, activeId));
    parts.push(renderSidebarGroupHtml("custom", customRows, activeId));
    parts.push(renderSidebarGroupHtml("councils", councilRows, activeId));
    if (showGlobalHint) {
      // No project selected: an "Add channel" row here would POST an empty
      // project_id (400) and fail silently, so the hint takes its place.
      parts.push('<div class="tdch-global-hint" data-tdch-global-hint="true" role="note">Channels belong to a project. Pick a project in the rail to see its channels here.</div>');
    } else {
      parts.push('<button type="button" class="tdch-row tdch-add-channel-row" data-channel-new="channel" title="Create a new channel"><span class="tdch-row-hash" aria-hidden="true">+</span><span class="tdch-row-label">Add channel</span></button>');
    }
    if (archived.length > 0) {
      parts.push('<details class="tdch-archived" data-tdch-archived="true">');
      parts.push('<summary class="tdch-archived-summary">▸ Archived (' + archived.length + ')</summary>');
      for (let i = 0; i < archived.length; i += 1) {
        parts.push(channelRowHtml(archived[i], activeId));
      }
      parts.push('</details>');
    }
    parts.push('</div>');
    parts.push('</div>');
    return parts.join("");
  }

  function renderChannelHeaderHtml(channel, opts) {
    const ch = (channel && typeof channel === "object") ? channel : {};
    const options = opts || {};
    const cid = String(ch.id || "");
    const slug = String(ch.slug || "").trim();
    const title = String(ch.title || ch.display_name || "").trim();
    const kind = String(ch.kind || "").trim();
    const isArchived = String(ch.status || "active").trim().toLowerCase() === "archived";
    const epicId = String(ch.initiative_id || ch.epic_id || "").trim();
    const pinned = String(ch.pinned_summary || "").trim();
    const isSystem = kind === "system";
    const filterRaw = String(options.filter || "all").trim().toLowerCase();
    const filter = ["all", "notes", "events"].indexOf(filterRaw) !== -1 ? filterRaw : "all";

    const parts = [];
    parts.push('<div class="tdch-header-wrap" data-channel-header-wrap-id="' + escHtml(cid) + '">');
    parts.push('<header class="tdch-header" data-channel-header-id="' + escHtml(cid) + '" data-channel-kind="' + escHtml(kind) + '" style="height:48px">');
    parts.push('<div class="tdch-header-main">');
    parts.push('<button type="button" class="tdch-mobile-back-btn" data-tdch-open-sidebar="true" aria-label="Open Channels and Direct Messages">‹</button>');
    parts.push('<span class="tdch-header-slug">#' + escHtml(slug) + '</span>');
    if (title && title !== "#" + slug && title !== slug) {
      parts.push('<span class="tdch-header-title">' + escHtml(title) + '</span>');
    }
    if (epicId) {
      parts.push('<button type="button" class="tdch-epic-badge" data-open-epic="' + escHtml(epicId) + '" title="Open epic ' + escHtml(epicId) + '">Epic ' + escHtml(epicId) + '</button>');
    }
    parts.push('<span class="tdch-zero-token-badge" title="Channel posts and server events cost 0 LLM tokens">0-token Feed</span>');
    parts.push('</div>');
    const chips = [["all", "All"], ["notes", "Notes"], ["events", "Events"]];
    parts.push('<div class="tdch-header-filters" role="tablist" aria-label="Channel filters">');
    for (let i = 0; i < chips.length; i += 1) {
      const value = chips[i][0];
      const label = chips[i][1];
      const active = value === filter;
      parts.push('<button type="button" role="tab" class="tdch-filter-chip' + (active ? " is-active" : "") + '" data-channel-filter="' + value + '" aria-selected="' + (active ? "true" : "false") + '">' + label + '</button>');
    }
    parts.push('</div>');
    parts.push('<div class="tdch-header-actions">');
    parts.push('<button type="button" class="tdch-pin-edit" data-channel-edit-pin="' + escHtml(cid) + '" title="Edit pinned summary" aria-label="Edit pinned summary">📌</button>');
    if (isSystem) {
      parts.push('<button type="button" class="tdch-archive-btn" data-channel-archive="' + escHtml(cid) + '" data-channel-archive-state="' + (isArchived ? "archived" : "active") + '" disabled title="System channels cannot be archived">Archive</button>');
    } else {
      const label = isArchived ? "Unarchive" : "Archive";
      parts.push('<button type="button" class="tdch-archive-btn" data-channel-archive="' + escHtml(cid) + '" data-channel-archive-state="' + (isArchived ? "archived" : "active") + '" title="' + label + ' channel">' + label + '</button>');
    }
    parts.push('</div>');
    parts.push('</header>');
    // Only render the pinned-summary banner when a pinned summary actually exists.
    if (pinned) {
      parts.push('<div class="tdch-pin-banner" data-tdch-pin-banner="' + escHtml(cid) + '" data-tdch-pin-open="false">');
      parts.push('<span class="tdch-pin-icon" aria-hidden="true">📌</span>');
      parts.push('<span class="tdch-pin-text">' + escHtml(pinned) + '</span>');
      parts.push('<button type="button" class="tdch-pin-edit" data-channel-edit-pin="' + escHtml(cid) + '">Edit</button>');
      parts.push('</div>');
    }
    parts.push('</div>');
    return parts.join("");
  }

  function reactionRowHtml(msg) {
    const reactions = (msg && msg.reactions && typeof msg.reactions === "object") ? msg.reactions : null;
    if (!reactions) return "";
    const keys = Object.keys(reactions);
    if (keys.length === 0) return "";
    const parts = ['<div class="tdch-reactions">'];
    for (let i = 0; i < keys.length; i += 1) {
      const emoji = keys[i];
      const actors = reactions[emoji];
      const count = Array.isArray(actors) ? actors.length : 0;
      if (count <= 0) continue;
      parts.push('<span class="tdch-reaction" data-reaction-emoji="' + escHtml(emoji) + '">' + escHtml(emoji) + '<span class="tdch-reaction-count">' + count + '</span></span>');
    }
    parts.push('</div>');
    return parts.length > 2 ? parts.join("") : "";
  }

  function quickReactBarHtml(msgId) {
    const parts = ['<div class="tdch-quick-react" data-quick-react-for="' + escHtml(msgId) + '">'];
    for (let i = 0; i < QUICK_REACTIONS.length; i += 1) {
      const emoji = QUICK_REACTIONS[i];
      parts.push('<button type="button" class="tdch-react-btn" data-channel-react="' + escHtml(emoji) + '" data-msg-id="' + escHtml(msgId) + '" title="React ' + emoji + '">' + emoji + '</button>');
    }
    parts.push('<button type="button" class="tdch-thread-action-btn" data-open-channel-thread="' + escHtml(msgId) + '" title="Reply in thread" aria-label="Reply in thread">💬</button>');
    parts.push('</div>');
    return parts.join("");
  }

  function threadPillHtml(msg, nowMs) {
    const count = Number(msg.reply_count) || 0;
    if (count <= 0) return "";
    const segs = ["🧵 " + count + (count === 1 ? " reply" : " replies")];
    const authors = Array.isArray(msg.reply_authors) ? msg.reply_authors : [];
    const names = [];
    for (let i = 0; i < authors.length; i += 1) {
      const name = String(authors[i] || "").trim();
      if (name) names.push(name);
    }
    if (names.length > 0) segs.push(names.join(", "));
    if (msg.last_reply_at) {
      const rel = formatRelativeTime(msg.last_reply_at, nowMs);
      if (rel) segs.push("Last reply " + rel);
    }
    segs.push("View thread");
    return '<button type="button" class="tdch-thread-pill" data-open-channel-thread="' + escHtml(msg.id || "") + '">' + escHtml(segs.join(" · ")) + '</button>';
  }

  function messageHeadHtml(msg, opts, nowMs, extraHtml) {
    const author = resolveChannelAuthor(msg.author, opts.alphas);
    const parts = ['<div class="tdch-msg-head">'];
    parts.push('<span class="tdch-msg-avatar" aria-hidden="true">' + escHtml(author.avatarEmoji) + '</span>');
    parts.push('<span class="tdch-msg-author">' + escHtml(author.displayName) + '</span>');
    const clock = formatClockTime(msg.ts);
    if (clock) {
      parts.push('<span class="tdch-msg-ts" title="' + escHtml(msg.ts || "") + '">' + escHtml(clock) + '</span>');
    }
    const kind = String(msg.kind || "note");
    if (EVENT_KIND_SET[kind]) {
      const label = EVENT_PILL_LABELS[kind] || kind;
      parts.push('<span class="tdch-event-pill" data-channel-event-kind="' + escHtml(kind) + '">' + escHtml(label) + '</span>');
    }
    if (extraHtml) parts.push(extraHtml);
    parts.push('</div>');
    return parts.join("");
  }

  function messageCardHtml(msg, opts, nowMs) {
    const parts = [];
    parts.push('<article class="tdch-msg" data-msg-id="' + escHtml(msg.id || "") + '" data-msg-seq="' + toInt(msg.seq) + '" data-msg-kind="' + escHtml(msg.kind || "note") + '">');
    parts.push(messageHeadHtml(msg, opts, nowMs, ""));
    parts.push('<div class="tdch-msg-body">' + bodyToHtml(msg.body) + '</div>');
    parts.push(reactionRowHtml(msg));
    parts.push(threadPillHtml(msg, nowMs));
    parts.push(quickReactBarHtml(msg.id || ""));
    parts.push('</article>');
    return parts.join("");
  }

  function burstCardHtml(burst, opts, nowMs, expandedSet) {
    const expanded = Object.prototype.hasOwnProperty.call(expandedSet, burst.id) && expandedSet[burst.id] === true;
    const earlier = Array.isArray(burst.earlier) ? burst.earlier : [];
    const latest = burst.latest || {};
    const headExtra = '<span class="tdch-burst-count">' + burst.count + (burst.count === 1 ? " update" : " updates") + '</span>';
    const parts = [];
    parts.push('<article class="tdch-burst" data-burst-id="' + escHtml(burst.id) + '" data-burst-expanded="' + (expanded ? "true" : "false") + '">');
    parts.push(messageHeadHtml(latest, opts, nowMs, headExtra));
    parts.push('<div class="tdch-msg-body">' + bodyToHtml(latest.body) + '</div>');
    parts.push('<div class="tdch-burst-earlier" data-burst-earlier="' + escHtml(burst.id) + '"' + (expanded ? "" : " hidden") + '>');
    for (let i = 0; i < earlier.length; i += 1) {
      const item = earlier[i];
      const clock = formatClockTime(item.ts);
      parts.push('<div class="tdch-burst-earlier-item" data-msg-id="' + escHtml(item.id || "") + '">');
      if (clock) parts.push('<span class="tdch-msg-ts">' + escHtml(clock) + '</span> ');
      parts.push('<span class="tdch-burst-earlier-body">' + bodyToHtml(item.body) + '</span>');
      parts.push('</div>');
    }
    parts.push('</div>');
    const toggleLabel = expanded ? "Hide earlier" : "Show " + earlier.length + " earlier";
    parts.push('<button type="button" class="tdch-burst-toggle" data-burst-toggle="' + escHtml(burst.id) + '">' + toggleLabel + '</button>');
    parts.push('</article>');
    return parts.join("");
  }

  // wp-m2a.8 (MUST FIX): the in-pane error + retry panel for a channel open
  // that failed (HTTP level, network, or promise rejection). Rendered into
  // the existing timeline slot; role="alert" plus a real <button> keep it
  // screen-reader and keyboard accessible. state.errors was written but never
  // rendered before — this is the visible failure state.
  function renderChannelOpenErrorHtml(cid, channel, message) {
    const id = String(cid || "");
    const ch = channel || {};
    const title = String(ch.title || ch.display_name || "");
    const name = title || (String(ch.slug || "") ? "#" + String(ch.slug) : "#" + id);
    return '<div class="tdch-view-error" data-tdch-view-error="true" role="alert">'
      + '<span class="tdch-view-error-title">Could not open ' + escHtml(name) + '</span>'
      + '<span class="tdch-view-error-msg">' + escHtml(String(message || "The request failed.")) + '</span>'
      + '<button type="button" class="tdch-view-error-retry" data-tdch-retry-channel="' + escHtml(id) + '">Try again</button>'
      + '</div>';
  }

  function renderChannelTimelineHtml(messages, opts) {
    const options = opts || {};
    const nowMs = Number.isFinite(options.nowMs) ? options.nowMs : Date.now();
    const list = Array.isArray(messages) ? messages : [];
    const filter = String(options.filter || "all").trim().toLowerCase();
    let view = list;
    if (filter === "notes") {
      view = list.filter(function (m) {
        return NOTE_KINDS.indexOf(String((m && m.kind) || "note")) !== -1;
      });
    } else if (filter === "events") {
      view = list.filter(function (m) {
        return Boolean(EVENT_KIND_SET[String((m && m.kind) || "")]);
      });
    }
    const items = groupConsecutiveBursts(view, { windowMs: options.windowMs });
    const expandedSet = Object.create(null);
    const expandedIds = Array.isArray(options.expandedBurstIds) ? options.expandedBurstIds : [];
    for (let i = 0; i < expandedIds.length; i += 1) {
      expandedSet[String(expandedIds[i])] = true;
    }
    const parts = ['<div class="tdch-timeline" data-channel-timeline="true">'];
    if (items.length === 0) {
      parts.push('<div class="tdch-timeline-empty">No messages yet — post the first 0-token note.</div>');
    }
    for (let i = 0; i < items.length; i += 1) {
      const item = items[i];
      if (item.type === "burst") {
        parts.push(burstCardHtml(item, options, nowMs, expandedSet));
      } else {
        parts.push(messageCardHtml(item.message, options, nowMs));
      }
    }
    parts.push('</div>');
    return parts.join("");
  }

  function wakePillHtml(preview, uiMode) {
    const p = (preview && typeof preview === "object") ? preview : { mode: "zero_token", label: ZERO_TOKEN_LABEL };
    const mode = String(p.mode || "zero_token");
    let cls = "tdch-wake-pill";
    let icon = "⚡ ";
    if (mode === "wake") {
      cls += " tdch-wake-pill--wake";
      icon = "🔔 ";
    } else if (mode === "suppressed") {
      cls += " tdch-wake-pill--suppressed";
    } else {
      cls += " tdch-wake-pill--zero";
    }
    let text = String(p.label || ZERO_TOKEN_LABEL);
    if (mode === "wake" && uiMode === "power" && p.powerSuffix) {
      text += " " + p.powerSuffix;
    }
    return '<span class="' + cls + '" data-wake-mode="' + escHtml(mode) + '">' + icon + escHtml(text) + '</span>';
  }

  function renderChannelComposerHtml(channel, draftState, opts) {
    const ch = (channel && typeof channel === "object") ? channel : {};
    const options = opts || {};
    const cid = String(ch.id || "");
    const slug = String(ch.slug || "").trim();
    const draftText = typeof draftState === "string"
      ? draftState
      : String((draftState && draftState.text) || "");
    const suppressWake = options.suppressWake === true;
    const analysis = analyzeComposerDraft(draftText, options.alphas, {
      sessions: options.sessions,
      suppressWake: suppressWake,
    });
    const placeholder = slug
      ? "Post a 0-token note to #" + slug + " — type @handle to wake an agent…"
      : "Post a 0-token note — type @handle to wake an agent…";
    const uiMode = options.uiMode === "power" ? "power" : "standard";
    const canSend = draftText.trim().length > 0;
    const parts = [];
    parts.push('<div class="tdch-composer-wrap" data-channel-composer-wrap-id="' + escHtml(cid) + '">');
    parts.push('<div class="tdch-composer tdch-composer-box" data-channel-composer-id="' + escHtml(cid) + '">');
    // Keyboard-navigable @mention autocomplete popover container (spec §5.3).
    parts.push('<div class="tdch-mention-pop" data-tdch-mention-pop="true" hidden></div>');
    parts.push('<textarea class="tdch-composer-input" data-channel-composer-input="true" rows="2" aria-label="' + escHtml(placeholder) + '" placeholder="' + escHtml(placeholder) + '">' + escHtml(draftText) + '</textarea>');
    parts.push('<div class="tdch-composer-bar">');
    parts.push('<div class="tdch-composer-meta">');
    parts.push(wakePillHtml(analysis.wakePreview, uiMode));
    parts.push('<button type="button" class="tdch-suppress-toggle" data-channel-suppress-wake="true" aria-pressed="' + (suppressWake ? "true" : "false") + '">Log only (no wake)</button>');
    parts.push('</div>');
    parts.push('<button type="button" class="tdch-send-btn' + (canSend ? " is-ready" : "") + '" data-channel-send="true" aria-label="Send message"' + (canSend ? "" : " disabled") + '>Send &#8629;</button>');
    parts.push('</div>');
    parts.push('</div>');
    if (analysis.broadcastHint) {
      // Constant module string (never user data), embedded verbatim.
      parts.push('<div class="tdch-broadcast-hint" data-tdch-broadcast-hint="true">' + BROADCAST_HINT + '</div>');
    }
    parts.push('</div>');
    return parts.join("");
  }

  function renderThreadDrawerBodyHtml(rootMessage, replies, opts) {
    const options = opts || {};
    const nowMs = Number.isFinite(options.nowMs) ? options.nowMs : Date.now();
    const root = (rootMessage && typeof rootMessage === "object") ? rootMessage : {};
    const list = Array.isArray(replies) ? replies.filter(function (m) { return m && typeof m === "object"; }) : [];
    const rootId = String(root.id || "");
    const replyCount = Math.max(Number(root.reply_count) || 0, list.length);
    const parts = [];
    parts.push('<div class="tdch-thread-drawer" data-thread-root-id="' + escHtml(rootId) + '">');
    parts.push('<div class="tdch-thread-root" data-msg-id="' + escHtml(rootId) + '">');
    parts.push(messageHeadHtml(root, options, nowMs, ""));
    parts.push('<div class="tdch-msg-body">' + bodyToHtml(root.body) + '</div>');
    if (replyCount > 0) {
      parts.push('<div class="tdch-thread-count">🧵 ' + replyCount + (replyCount === 1 ? " reply" : " replies") + '</div>');
    }
    parts.push('</div>');
    parts.push('<div class="tdch-thread-replies" data-thread-replies="true">');
    if (list.length === 0) {
      parts.push('<div class="tdch-thread-empty">No replies yet — start the thread.</div>');
    }
    for (let i = 0; i < list.length; i += 1) {
      const reply = list[i];
      parts.push('<article class="tdch-thread-reply" data-msg-id="' + escHtml(reply.id || "") + '">');
      parts.push(messageHeadHtml(reply, options, nowMs, ""));
      parts.push('<div class="tdch-msg-body">' + bodyToHtml(reply.body) + '</div>');
      parts.push(reactionRowHtml(reply));
      parts.push('</article>');
    }
    parts.push('</div>');
    // Threaded reply composer: posting attaches thread_root_id (spec §5.2.1).
    parts.push('<div class="tdch-thread-composer" data-thread-composer="true">');
    parts.push('<textarea class="tdch-thread-reply-input" data-thread-reply-input="true" rows="2" placeholder="Reply in thread — 0 tokens unless you @mention"></textarea>');
    parts.push('<div class="tdch-thread-composer-side">');
    parts.push('<button type="button" class="tdch-thread-submit" data-thread-reply-submit="true" data-thread-root-id="' + escHtml(rootId) + '">Reply in thread</button>');
    parts.push('</div>');
    parts.push('</div>');
    parts.push('</div>');
    return parts.join("");
  }

  // ---------------------------------------------------------------------------
  // Live controller (dependency-injected; Phase 2 wires the real fetch/SSE hub)
  // ---------------------------------------------------------------------------

  function createChannelController(deps) {
    const d = (deps && typeof deps === "object") ? deps : {};
    const fetchFn = typeof d.fetchFn === "function" ? d.fetchFn : null;
    const win = (d.win && typeof d.win === "object") ? d.win : null;
    let bridge = (d.bridge && typeof d.bridge === "object") ? d.bridge : null;
    if (!bridge && win && win._wolfedenTeamDenBridge && typeof win._wolfedenTeamDenBridge === "object") {
      bridge = win._wolfedenTeamDenBridge;
    }
    const onStateChange = typeof d.onStateChange === "function" ? d.onStateChange : null;
    const debounceMs = Number.isFinite(d.debounceMs) ? Math.max(0, d.debounceMs) : READ_DEBOUNCE_MS_DEFAULT;

    const state = {
      projectId: "",
      activeChannelId: "",
      channels: [],
      messagesByChannel: Object.create(null),
      lastSeqByChannel: Object.create(null),
      cursorSeqByChannel: Object.create(null),
      errors: Object.create(null),
    };
    let readTimer = null;
    let pendingReadCid = "";

    function emit() {
      if (!onStateChange) return;
      try {
        onStateChange(getState());
      } catch (_) { /* a broken listener never breaks the controller */ }
    }

    function getState() {
      return {
        projectId: state.projectId,
        activeChannelId: state.activeChannelId,
        channels: state.channels.slice(),
        messagesByChannel: state.messagesByChannel,
        lastSeqByChannel: state.lastSeqByChannel,
        cursorSeqByChannel: state.cursorSeqByChannel,
        errors: state.errors,
      };
    }

    function findChannel(cid) {
      for (let i = 0; i < state.channels.length; i += 1) {
        if (String(state.channels[i].id || "") === String(cid || "")) return state.channels[i];
      }
      return null;
    }

    function resolveProjectId(explicit) {
      const direct = String(explicit === null || explicit === undefined ? "" : explicit).trim();
      if (direct) return direct;
      if (state.projectId) return state.projectId;
      if (bridge && typeof bridge.getActiveProjectId === "function") {
        try {
          return String(bridge.getActiveProjectId() || "").trim();
        } catch (_) {
          return "";
        }
      }
      return "";
    }

    function resolveTimers() {
      // wp-m2a.8 (CEO regression): native timers are receiver-sensitive. The
      // raw win.setTimeout/win.clearTimeout references below made every
      // `timers.schedule(...)` / `timers.clear(...)` call run the native
      // function with `this` = the plain timers object, and Chromium then
      // throws "TypeError: Illegal invocation". That rejection landed in
      // scheduleRead inside openChannel's success path, so selectChannel's
      // await rejected before its post-fetch pane activation ran and
      // onSectionClick's empty catch swallowed it — every channel click was a
      // silent no-op (data-tdch-active stuck "false"). Bind the receiver,
      // exactly like team-den-layout.js already does for setTimeout/rAF.
      const schedule = (win && typeof win.setTimeout === "function")
        ? win.setTimeout.bind(win)
        : (typeof setTimeout === "function" ? setTimeout : null);
      const clear = (win && typeof win.clearTimeout === "function")
        ? win.clearTimeout.bind(win)
        : (typeof clearTimeout === "function" ? clearTimeout : null);
      return { schedule: schedule, clear: clear };
    }

    async function requestJson(method, url, bodyObj) {
      if (typeof fetchFn !== "function") {
        return { ok: false, error: "no fetchFn configured", code: "no_fetch" };
      }
      const init = { method: method, headers: { "Content-Type": "application/json" } };
      if (bodyObj && typeof bodyObj === "object") init.body = JSON.stringify(bodyObj);
      let resp;
      try {
        resp = await fetchFn(url, init);
      } catch (err) {
        return { ok: false, error: String((err && err.message) || err), code: "network_error" };
      }
      let data = null;
      try {
        data = (resp && typeof resp.json === "function") ? await resp.json() : null;
      } catch (_) {
        data = null;
      }
      const status = Number(resp && resp.status) || 0;
      const okFlag = Boolean(resp) && resp.ok !== false && (status === 0 || (status >= 200 && status < 300));
      if (!okFlag) {
        return {
          ok: false,
          error: (data && (data.error || data.message)) || ("HTTP " + status),
          status: status,
          data: data,
        };
      }
      return (data && typeof data === "object") ? data : { ok: true };
    }

    function channelUrl(cid, action, params) {
      let url = "/api/channels/" + encodeURIComponent(String(cid || ""));
      if (action) url += "/" + action;
      const q = [];
      const pid = resolveProjectId("");
      if (pid) q.push("project_id=" + encodeURIComponent(pid));
      if (params) {
        const keys = Object.keys(params);
        for (let i = 0; i < keys.length; i += 1) {
          const val = params[keys[i]];
          if (val === undefined || val === null || val === "") continue;
          q.push(keys[i] + "=" + encodeURIComponent(val));
        }
      }
      if (q.length > 0) url += "?" + q.join("&");
      return url;
    }

    function mergeChannelRecord(rec) {
      if (!rec || typeof rec !== "object" || !rec.id) return;
      const existing = findChannel(rec.id);
      if (existing) {
        Object.assign(existing, rec);
        return;
      }
      state.channels.push(Object.assign({}, rec));
    }

    function appendMessageLocally(cid, msg) {
      if (!msg || typeof msg !== "object" || !msg.id) return;
      const list = state.messagesByChannel[cid];
      if (!Array.isArray(list)) return; // channel timeline not loaded; SSE covers it
      for (let i = 0; i < list.length; i += 1) {
        if (String(list[i].id || "") === String(msg.id)) return; // dedupe (post + SSE)
      }
      list.push(msg);
      list.sort(function (a, b) { return toInt(a.seq) - toInt(b.seq); });
      const seq = toInt(msg.seq);
      if (seq > toInt(state.lastSeqByChannel[cid])) state.lastSeqByChannel[cid] = seq;
      const rootId = String(msg.thread_root_id || "").trim();
      if (rootId) {
        for (let i = 0; i < list.length; i += 1) {
          if (String(list[i].id || "") === rootId) {
            list[i].reply_count = (Number(list[i].reply_count) || 0) + 1;
            if (msg.ts) list[i].last_reply_at = msg.ts;
            break;
          }
        }
      }
    }

    async function loadChannels(projectId) {
      const pid = resolveProjectId(projectId);
      if (!pid) return { ok: false, error: "projectId is required", code: "bad_request" };
      state.projectId = pid;
      // status=all is the authoritative archived-inclusion param in
      // channels_routes.py; include_archived=1 rides along per the bead wording
      // (the server ignores unknown query keys).
      const url = "/api/channels?project_id=" + encodeURIComponent(pid)
        + "&status=all&include_archived=1";
      const res = await requestJson("GET", url, null);
      // Project switched mid-flight (wp-m2a.3 review fix): a stale response
      // for the previous project must never clobber the new project's state.
      if (state.projectId !== pid) return res;
      if (res && res.ok) {
        const list = Array.isArray(res.channels) ? res.channels : [];
        const unreadMap = (res.unread_by_channel && typeof res.unread_by_channel === "object")
          ? res.unread_by_channel
          : {};
        state.channels = list.map(function (rec) {
          const out = Object.assign({}, rec);
          const own = Number(out.unread_count);
          if (!Number.isFinite(own)) {
            const mapped = Number(unreadMap[String(rec.id)]);
            out.unread_count = Number.isFinite(mapped) ? mapped : 0;
          }
          const lastSeq = toInt(out.last_seq);
          if (lastSeq > 0 && !Object.prototype.hasOwnProperty.call(state.lastSeqByChannel, out.id)) {
            state.lastSeqByChannel[out.id] = lastSeq;
          }
          return out;
        });
        emit();
      } else {
        state.errors["load:" + pid] = (res && res.error) || "failed";
        emit();
      }
      return res;
    }

    async function markRead(channelId, seq) {
      const cid = String(channelId || "").trim();
      if (!cid) return { ok: false, error: "channelId is required", code: "bad_request" };
      let targetSeq = Number(seq);
      if (!Number.isFinite(targetSeq)) targetSeq = Number(state.lastSeqByChannel[cid]);
      if (!Number.isFinite(targetSeq)) {
        const ch = findChannel(cid);
        targetSeq = ch ? toInt(ch.last_seq) : 0;
      }
      if (!Number.isFinite(targetSeq) || targetSeq < 0) targetSeq = 0;
      const res = await requestJson("POST", channelUrl(cid, "read"), {
        project_id: resolveProjectId(""),
        seq: Math.floor(targetSeq),
      });
      if (res && res.ok) {
        const lastRead = Number(res.last_read_seq);
        const cursor = Number.isFinite(lastRead) ? lastRead : Math.floor(targetSeq);
        state.cursorSeqByChannel[cid] = cursor;
        const ch = findChannel(cid);
        if (ch) {
          ch.unread_count = Math.max(0, toInt(ch.last_seq) - cursor);
        }
        emit();
      }
      return res;
    }

    function scheduleRead(cid) {
      pendingReadCid = String(cid || "");
      const timers = resolveTimers();
      if (readTimer !== null && timers.clear) timers.clear(readTimer);
      readTimer = null;
      if (!pendingReadCid) return;
      if (debounceMs <= 0 || !timers.schedule) {
        pendingReadCid = "";
        const target = cid;
        markRead(target).catch(function () {});
        return;
      }
      readTimer = timers.schedule(function () {
        readTimer = null;
        const target = pendingReadCid;
        pendingReadCid = "";
        if (target) markRead(target).catch(function () {});
      }, debounceMs);
    }

    async function flushPendingRead() {
      const timers = resolveTimers();
      if (readTimer !== null && timers.clear) timers.clear(readTimer);
      readTimer = null;
      const target = pendingReadCid;
      pendingReadCid = "";
      if (!target) return { ok: true, flushed: false };
      const res = await markRead(target);
      return { ok: true, flushed: true, result: res };
    }

    // Project-switch reset (wp-m2a.3 review fix): drops every cached record of
    // the previous project (channels, timelines, read cursors, the active
    // channel and any pending read debounce) and re-points the controller at
    // the new project id, so no project-A row, badge or fetch can survive into
    // project B. The emit below lets the mount re-render the empty state.
    function resetProjectState(projectId) {
      state.projectId = String(projectId === null || projectId === undefined ? "" : projectId).trim();
      state.activeChannelId = "";
      state.channels = [];
      state.messagesByChannel = Object.create(null);
      state.lastSeqByChannel = Object.create(null);
      state.cursorSeqByChannel = Object.create(null);
      state.errors = Object.create(null);
      pendingReadCid = "";
      if (readTimer !== null) {
        const timers = resolveTimers();
        if (timers.clear) timers.clear(readTimer);
        readTimer = null;
      }
      emit();
    }

    function setActiveChannel(channelId) {
      const cid = String(channelId === null || channelId === undefined ? "" : channelId).trim();
      state.activeChannelId = cid;
      const ch = cid ? findChannel(cid) : null;
      if (ch) ch.unread_count = 0;
      emit();
      return cid;
    }

    async function openChannel(channelId) {
      const cid = String(channelId === null || channelId === undefined ? "" : channelId).trim();
      if (!cid) return { ok: false, error: "channelId is required", code: "bad_request" };
      state.activeChannelId = cid;
      const res = await requestJson("GET", channelUrl(cid, "messages", { limit: OPEN_CHANNEL_LIMIT }));
      if (res && res.ok) {
        const list = Array.isArray(res.messages) ? res.messages : [];
        state.messagesByChannel[cid] = list;
        const lastSeq = Number(res.last_seq);
        state.lastSeqByChannel[cid] = Number.isFinite(lastSeq) ? lastSeq : 0;
        const ch = findChannel(cid);
        if (ch) {
          if (Number.isFinite(lastSeq)) ch.last_seq = lastSeq;
          ch.unread_count = 0;
        }
        // wp-m2a.8 (MUST FIX): a successful (re)open clears the pane's
        // recorded error — retry success must visibly recover, not leave a
        // stale error panel over a loaded timeline.
        if (state.errors) delete state.errors["open:" + cid];
        emit();
        scheduleRead(cid);
        return res;
      }
      state.errors["open:" + cid] = (res && res.error) || "failed";
      emit();
      return res;
    }

    async function postMessage(channelId, body, opts) {
      const cid = String(channelId === null || channelId === undefined ? "" : channelId).trim();
      const o = (opts && typeof opts === "object") ? opts : {};
      const text = String(body === null || body === undefined ? "" : body);
      if (!cid) return { ok: false, error: "channelId is required", code: "bad_request" };
      if (!text.trim()) return { ok: false, error: "body must not be empty", code: "bad_request" };
      const payload = { project_id: resolveProjectId(""), body: text };
      const rootId = String(o.threadRootId || o.thread_root_id || "").trim();
      const replyTo = String(o.replyToMsgId || o.reply_to_msg_id || "").trim();
      if (rootId) payload.thread_root_id = rootId;
      if (replyTo) payload.reply_to_msg_id = replyTo;
      payload.suppress_wake = Boolean(o.suppressWake === true || o.suppress_wake === true);
      const kind = String(o.kind || "").trim();
      if (kind) payload.kind = kind;
      if (Array.isArray(o.refs)) payload.refs = o.refs.slice(0, MAX_REFS);
      const res = await requestJson("POST", channelUrl(cid, "messages"), payload);
      if (res && res.ok) {
        const msg = (res.message && typeof res.message === "object") ? res.message : null;
        if (msg) appendMessageLocally(cid, msg);
        const chRec = (res.channel && typeof res.channel === "object") ? res.channel : null;
        if (chRec) mergeChannelRecord(chRec);
        emit();
      }
      return res;
    }

    async function toggleReaction(channelId, msgId, emoji) {
      const cid = String(channelId === null || channelId === undefined ? "" : channelId).trim();
      const mid = String(msgId === null || msgId === undefined ? "" : msgId).trim();
      const em = String(emoji === null || emoji === undefined ? "" : emoji).trim();
      if (!cid || !mid || !em) {
        return { ok: false, error: "channelId, msg_id and emoji are required", code: "bad_request" };
      }
      const res = await requestJson("POST", channelUrl(cid, "react"), {
        project_id: resolveProjectId(""),
        msg_id: mid,
        emoji: em,
      });
      if (res && res.ok && res.reactions && typeof res.reactions === "object") {
        const list = state.messagesByChannel[cid];
        if (Array.isArray(list)) {
          for (let i = 0; i < list.length; i += 1) {
            if (String(list[i].id || "") === mid) {
              list[i].reactions = res.reactions;
              break;
            }
          }
        }
      }
      emit();
      return res;
    }

    async function toggleArchive(channelId, archived) {
      const cid = String(channelId === null || channelId === undefined ? "" : channelId).trim();
      if (!cid) return { ok: false, error: "channelId is required", code: "bad_request" };
      const res = await requestJson("POST", channelUrl(cid, "archive"), {
        project_id: resolveProjectId(""),
        archived: Boolean(archived),
      });
      if (res && res.ok && res.channel && typeof res.channel === "object") {
        mergeChannelRecord(res.channel);
      }
      emit();
      return res;
    }

    async function updatePinnedSummary(channelId, summary) {
      const cid = String(channelId === null || channelId === undefined ? "" : channelId).trim();
      if (!cid) return { ok: false, error: "channelId is required", code: "bad_request" };
      const text = String(summary === null || summary === undefined ? "" : summary)
        .slice(0, MAX_PINNED_SUMMARY_CHARS);
      const res = await requestJson("PATCH", channelUrl(cid, ""), {
        project_id: resolveProjectId(""),
        pinned_summary: text,
      });
      if (res && res.ok && res.channel && typeof res.channel === "object") {
        mergeChannelRecord(res.channel);
      }
      emit();
      return res;
    }

    function bumpThreadRoot(list, rootId, count, lastReplyAt) {
      for (let i = 0; i < list.length; i += 1) {
        if (String(list[i].id || "") === String(rootId)) {
          if (Number.isFinite(count)) list[i].reply_count = count;
          if (lastReplyAt) list[i].last_reply_at = lastReplyAt;
          return true;
        }
      }
      return false;
    }

    function handleSseEvent(eventType, payload) {
      const p = (payload && typeof payload === "object") ? payload : {};
      const name = String(eventType || "").trim();
      if (p.project_id && state.projectId
          && String(p.project_id) !== String(state.projectId)) {
        return false; // project fence: another project's event, ignore
      }
      if (name === "channel_message") {
        const cid = String(p.channel_id || "");
        const msg = (p.message && typeof p.message === "object") ? p.message : null;
        if (!cid || !msg) return true;
        const seq = toInt(msg.seq);
        const ch = findChannel(cid);
        if (ch) {
          if (seq > toInt(ch.last_seq)) ch.last_seq = seq;
          if (msg.ts) ch.last_message_at = msg.ts;
          if (cid !== state.activeChannelId) {
            ch.unread_count = Math.max(0, toInt(ch.unread_count)) + 1;
          }
        }
        if (seq > toInt(state.lastSeqByChannel[cid])) state.lastSeqByChannel[cid] = seq;
        const list = state.messagesByChannel[cid];
        if (Array.isArray(list) && msg.id) {
          let exists = false;
          for (let i = 0; i < list.length; i += 1) {
            if (String(list[i].id || "") === String(msg.id)) {
              exists = true;
              break;
            }
          }
          if (!exists) {
            list.push(msg);
            list.sort(function (a, b) { return toInt(a.seq) - toInt(b.seq); });
            const rootId = String(msg.thread_root_id || "").trim();
            if (rootId) {
              const summary = (p.reply_summary && typeof p.reply_summary === "object")
                ? p.reply_summary
                : null;
              if (summary) {
                bumpThreadRoot(list, rootId, toInt(summary.reply_count), summary.last_reply_at || msg.ts);
              } else {
                bumpThreadRoot(list, rootId, null, msg.ts);
                for (let i = 0; i < list.length; i += 1) {
                  if (String(list[i].id || "") === rootId) {
                    list[i].reply_count = (Number(list[i].reply_count) || 0) + 1;
                    break;
                  }
                }
              }
            }
          }
        }
        emit();
        return true;
      }
      if (name === "channel_updated") {
        const rec = (p.channel && typeof p.channel === "object") ? p.channel : null;
        if (rec) mergeChannelRecord(rec);
        emit();
        return true;
      }
      if (name === "channel_created") {
        const rec = (p.channel && typeof p.channel === "object") ? p.channel : null;
        if (rec && !findChannel(rec.id)) {
          state.channels.push(Object.assign({}, rec));
        }
        emit();
        return true;
      }
      if (name === "channel_reaction") {
        const cid = String(p.channel_id || "");
        const list = state.messagesByChannel[cid];
        const mid = String(p.msg_id || "");
        if (Array.isArray(list) && mid) {
          for (let i = 0; i < list.length; i += 1) {
            if (String(list[i].id || "") === mid) {
              list[i].reactions = (p.reactions && typeof p.reactions === "object") ? p.reactions : {};
              break;
            }
          }
        }
        emit();
        return true;
      }
      if (name === "channel_archived") {
        const cid = String(p.channel_id || "");
        const ch = findChannel(cid);
        if (ch) {
          ch.status = String(p.status || (p.archived_at ? "archived" : "active"));
          ch.archived_at = p.archived_at || null;
          if (p.slug) ch.slug = String(p.slug);
        }
        emit();
        return true;
      }
      return false;
    }

    function getChannel(channelId) {
      return findChannel(channelId);
    }

    function getMessages(channelId) {
      const list = state.messagesByChannel[String(channelId || "")];
      return Array.isArray(list) ? list : [];
    }

    function getActiveChannelId() {
      return state.activeChannelId;
    }

    return {
      loadChannels: loadChannels,
      resetProjectState: resetProjectState,
      openChannel: openChannel,
      setActiveChannel: setActiveChannel,
      postMessage: postMessage,
      markRead: markRead,
      flushPendingRead: flushPendingRead,
      toggleReaction: toggleReaction,
      toggleArchive: toggleArchive,
      updatePinnedSummary: updatePinnedSummary,
      handleSseEvent: handleSseEvent,
      getState: getState,
      getChannel: getChannel,
      getMessages: getMessages,
      getActiveChannelId: getActiveChannelId,
    };
  }

  // ---------------------------------------------------------------------------
  // Normal-browser mount (wp-m2a.3 Phase 2)
  //
  // Connects the Phase 1 controller + renderers to the real Team Den DOM.
  // The Team Den Phase 2 lifecycle (initTeamDenPhase2 / handleLayoutModeChanged
  // in team-den-phase2.js) owns when this runs: mount on Team Den activation,
  // unmount on Classic. This module never self-initializes, never edits
  // index.html, and only ever injects nodes around the frozen anchors
  // (#sessionList, #workspaceBody, #sideDrawer, #threadHeader, .thread-col).
  // ---------------------------------------------------------------------------

  const MOUNT_KEY = "_wolfedenTeamDenChannelsMount";
  const MOUNT_GLOBAL_ALIAS = "__WOLFEDEN_TEAM_DEN_CHANNELS_MOUNT__";
  const CHANNELS_COLLAPSE_LS_KEY = "wolfeden_td_channels_collapsed";
  const MOUNT_CSS_ID = "tdchMountCss";
  const SECTION_ID = "tdChannelsSection";
  const VIEW_ID = "tdChannelsView";
  const VIEW_HEADER_SLOT_ID = "tdchViewHeaderSlot";
  const VIEW_TIMELINE_SLOT_ID = "tdchViewTimelineSlot";
  const VIEW_COMPOSER_SLOT_ID = "tdchViewComposerSlot";
  const DRAWER_TAB_ID = "drawerTabChannelsThread";
  const DRAWER_BODY_ID = "drawerChannelsThreadBody";
  const SSE_ENDPOINT = "/api/events";
  const ROSTER_URL = "/api/alphas";
  const CREATE_CHANNEL_URL = "/api/channels";
  const CHANNELS_SSE_EVENTS = Object.freeze([
    "channel_message",
    "channel_reaction",
    "channel_updated",
    "channel_created",
    "channel_archived",
  ]);

  // Mount chrome: container layout + mobile tuning. Same theme discipline as
  // TEAM_DEN_CHANNELS_CSS — every colour is a --td-*/--surface/--text/--muted/
  // --border/--accent token; no hex, no external assets.
  const TEAM_DEN_CHANNELS_MOUNT_CSS = [
    '/* --- Team Den Channels mount layout (wp-m2a.6): containers + responsive + mobile, theme tokens only --- */',
    '#tdChannelsSection { padding: 4px 0 2px; border-top: none; flex: 0 1 auto; max-height: 48%; overflow-y: auto; overflow-x: hidden; min-width: 0; max-width: 100%; box-sizing: border-box; }',
    '#tdChannelsView { display: none; flex-direction: column; flex: 1 1 auto; width: 100%; max-width: 100%; height: 100%; min-height: 0; min-width: 0; overflow: hidden; background: var(--td-canvas, var(--td-sidebar, var(--surface))); color: var(--text); box-sizing: border-box; }',
    '#tdChannelsView[data-tdch-active="true"] { display: flex; }',
    '.tdch-view-header-slot { flex: 0 0 auto; min-width: 0; max-width: 100%; box-sizing: border-box; }',
    '.tdch-view-timeline { flex: 1 1 auto; min-height: 0; min-width: 0; max-width: 100%; overflow-y: auto; overflow-x: hidden; display: flex; flex-direction: column; box-sizing: border-box; }',
    '.tdch-view-composer { flex: 0 0 auto; min-width: 0; max-width: 100%; box-sizing: border-box; }',
    '#tdChannelsView .tdch-composer-wrap { position: relative; max-width: 100%; min-width: 0; box-sizing: border-box; }',
    '#tdChannelsView .tdch-mention-pop:not([hidden]) { display: flex; flex-direction: column; gap: 2px; margin-top: 4px; }',
    '.tdch-mention-item { background: transparent; border: none; color: var(--text); text-align: left; font-size: 12px; padding: 3px 8px; cursor: pointer; border-radius: 6px; }',
    '.tdch-mention-item:hover, .tdch-mention-item.is-active { background: var(--td-elev-2, var(--surface)); }',
    '@media (max-width: 820px) {',
    '  .tdch-mobile-back-btn { display: inline-flex; }',
    '  .tdch-header { padding: 0 8px; gap: 6px; }',
    '}',
    '@media (max-width: 760px) {',
    '  #tdChannelsSection { padding: 4px 4px 2px; }',
    '  #tdChannelsView .tdch-composer-input { font-size: 16px; }',
    '}',
    '@media (max-width: 560px) {',
    '  .tdch-zero-token-badge, .tdch-header-filters { display: none; }',
    '}',
    '@media (max-width: 520px) {',
    '  .tdch-msg, .tdch-burst { padding: 6px 12px 6px 54px; }',
    '  .tdch-msg-avatar { width: 32px; height: 32px; left: 12px; font-size: 14px; }',
    '  .tdch-composer-box { margin: 6px 10px calc(8px + env(safe-area-inset-bottom, 0px)); max-width: calc(100% - 20px); }',
    '}',
    '@media (hover: none), (max-width: 820px) {',
    '  .tdch-quick-react { position: static; opacity: 1; pointer-events: auto; background: transparent; border: none; box-shadow: none; padding: 4px 0 0; margin: 0; max-width: 100%; }',
    '}',
    '/* Touch targets: every primary action stays >= 44px on tablet/iPad and',
    '   coarse-pointer viewports (accessibility review, wp-m2a.3 / wp-m2a.6). */',
    '@media (pointer: coarse), (max-width: 1024px) {',
    '  .tdch-new-btn, .tdch-channels-toggle, .tdch-mobile-back-btn, .tdch-send-btn,',
    '  .tdch-filter-chip, .tdch-archive-btn, .tdch-back-btn, .tdch-react-btn,',
    '  .tdch-thread-action-btn, .tdch-suppress-toggle, .tdch-thread-submit,',
    '  .tdch-mention-item, .tdch-pin-edit, .tdch-burst-toggle, .tdch-thread-pill,',
    '  .tdch-drawer-thread-tab { min-height: 44px; }',
    '  .tdch-new-btn, .tdch-mobile-back-btn, .tdch-react-btn, .tdch-thread-action-btn, .tdch-pin-edit { min-width: 44px; }',
    '  .tdch-composer-input, .tdch-thread-reply-input { min-height: 44px; }',
    '}',
    '/* --- End Team Den Channels mount layout --- */',
  ].join("\n");

  function resolveMountDoc(doc) {
    if (doc && typeof doc === "object") return doc;
    if (typeof document !== "undefined" && document) return document;
    return null;
  }

  function resolveMountWin(win) {
    if (win && typeof win === "object") return win;
    if (typeof window !== "undefined" && window) return window;
    return null;
  }

  function resolveMountBridge(bridge, win) {
    if (bridge && typeof bridge === "object") return bridge;
    if (win && win._wolfedenTeamDenBridge && typeof win._wolfedenTeamDenBridge === "object") {
      return win._wolfedenTeamDenBridge;
    }
    return null;
  }

  function mountGetAttr(el, name) {
    if (!el || typeof el.getAttribute !== "function") return "";
    const val = el.getAttribute(name);
    return val === null || val === undefined ? "" : String(val);
  }

  function mountSafeCall(fn, fallback) {
    try {
      const val = fn();
      return val === undefined ? fallback : val;
    } catch (_) {
      return fallback;
    }
  }

  function mountQueryOne(node, selector) {
    if (!node || typeof node.querySelector !== "function") return null;
    return mountSafeCall(function () { return node.querySelector(selector); }, null);
  }

  function mountQueryAll(node, selector) {
    if (!node || typeof node.querySelectorAll !== "function") return [];
    return mountSafeCall(function () {
      return Array.prototype.slice.call(node.querySelectorAll(selector));
    }, []);
  }

  function getMountUiMode(d, w) {
    if (w && w.WolfeDenUiMode && typeof w.WolfeDenUiMode.getCurrentUiMode === "function") {
      const mode = mountSafeCall(function () { return w.WolfeDenUiMode.getCurrentUiMode(d); }, "standard");
      return String(mode || "") === "power" ? "power" : "standard";
    }
    const html = d && d.documentElement ? d.documentElement : null;
    return mountGetAttr(html, "data-ui-mode") === "power" ? "power" : "standard";
  }

  function makeMountSlot(d, id, cls) {
    const el = d.createElement("div");
    el.id = id;
    el.className = cls;
    el.setAttribute("data-tdch-slot", id);
    return el;
  }

  function ensureMountSlot(view, d, id, cls) {
    let slot = typeof d.getElementById === "function" ? d.getElementById(id) : null;
    if (!slot && view && typeof view.appendChild === "function") {
      slot = makeMountSlot(d, id, cls);
      view.appendChild(slot);
    }
    return slot;
  }

  function ensureMountCss(d) {
    if (!d || typeof d.getElementById !== "function" || typeof d.createElement !== "function") return null;
    const found = d.getElementById(MOUNT_CSS_ID);
    if (found && found.parentNode) return found; // a detached stale node is re-injected below
    const style = d.createElement("style");
    style.id = MOUNT_CSS_ID;
    style.setAttribute("data-tdch-mount-css", "true");
    style.textContent = TEAM_DEN_CHANNELS_CSS + "\n" + TEAM_DEN_CHANNELS_MOUNT_CSS;
    const host = d.head || d.body || d.documentElement || null;
    if (host && typeof host.appendChild === "function") host.appendChild(style);
    return style;
  }

  // Creates (or finds) every mount container around the index.html anchors.
  // Returns null when the page has no workspace host or no sidebar host, so a
  // partial DOM never half-mounts.
  function buildMountChrome(d) {
    if (!d || typeof d.getElementById !== "function" || typeof d.createElement !== "function") return null;

    // wp-m2a.7: resolve the workspace host BEFORE touching the DOM. The old
    // order inserted #tdChannelsSection and only then bailed when
    // #workspaceBody was missing, leaking an unbound empty section into the
    // sidebar that no lifecycle pass would ever clean up.
    const wsHost = d.getElementById("workspaceBody");
    if (!wsHost || typeof wsHost.insertBefore !== "function") return null;

    // 1. Sidebar section: Slack-authentic mount BEFORE #sessionList inside
    //    #threadsSidebarPane (above Direct Messages), so Phase 2 sidebar
    //    rebuilds (which only touch #sessionList) never wipe channels.
    let section = d.getElementById(SECTION_ID);
    if (!section) {
      const sessionList = d.getElementById("sessionList");
      const host = (sessionList && sessionList.parentNode)
        ? sessionList.parentNode
        : (d.getElementById("appSidebar") || null);
      if (host && typeof host.insertBefore === "function") {
        section = d.createElement("section");
        section.id = SECTION_ID;
        section.className = "tdch-sidebar-section";
        section.setAttribute("data-td-channels-section", "true");
        section.setAttribute("aria-label", "Channels");
        host.insertBefore(section, sessionList || null);
      }
    }
    if (!section) return null;

    // 2. Channel view: first child of #workspaceBody, ahead of .thread-col.
    //    Slack-authentic: no redundant desktop backbar above the 48px header.
    let view = d.getElementById(VIEW_ID);
    if (!view) {
      view = d.createElement("div");
      view.id = VIEW_ID;
      view.className = "tdch-view";
      view.setAttribute("data-tdch-active", "false");
      if (view.style) view.style.display = "none";
      view.appendChild(makeMountSlot(d, VIEW_HEADER_SLOT_ID, "tdch-view-header-slot"));
      view.appendChild(makeMountSlot(d, VIEW_TIMELINE_SLOT_ID, "tdch-view-timeline"));
      view.appendChild(makeMountSlot(d, VIEW_COMPOSER_SLOT_ID, "tdch-view-composer"));
      wsHost.insertBefore(view, wsHost.firstChild || null);
    }

    const headerSlot = ensureMountSlot(view, d, VIEW_HEADER_SLOT_ID, "tdch-view-header-slot");
    const timelineSlot = ensureMountSlot(view, d, VIEW_TIMELINE_SLOT_ID, "tdch-view-timeline");
    const composerSlot = ensureMountSlot(view, d, VIEW_COMPOSER_SLOT_ID, "tdch-view-composer");
    if (!headerSlot || !timelineSlot || !composerSlot) return null;
    return {
      section: section,
      view: view,
      headerSlot: headerSlot,
      timelineSlot: timelineSlot,
      composerSlot: composerSlot,
    };
  }

  function mountTeamDenChannels(doc, win, opts) {
    const d = resolveMountDoc(doc);
    const w = resolveMountWin(win);
    if (!d || !w) return null;
    const existing = w[MOUNT_KEY];
    if (existing && typeof existing === "object" && typeof existing.destroy === "function") {
      return existing; // idempotent: the lifecycle may call mount on every sync
    }
    const o = (opts && typeof opts === "object") ? opts : {};

    const chrome = buildMountChrome(d);
    if (!chrome) return null;
    const section = chrome.section;
    const view = chrome.view;
    const headerSlot = chrome.headerSlot;
    const timelineSlot = chrome.timelineSlot;
    const composerSlot = chrome.composerSlot;

    function readChannelsCollapsed() {
      try {
        if (w && w.localStorage && typeof w.localStorage.getItem === "function") {
          return w.localStorage.getItem(CHANNELS_COLLAPSE_LS_KEY) === "1";
        }
      } catch (_) {}
      return false;
    }

    function writeChannelsCollapsed(val) {
      try {
        if (w && w.localStorage && typeof w.localStorage.setItem === "function") {
          w.localStorage.setItem(CHANNELS_COLLAPSE_LS_KEY, val ? "1" : "0");
        }
      } catch (_) {}
    }

    let bridge = resolveMountBridge(o.bridge, w);
    const ui = {
      active: false,
      channelsCollapsed: readChannelsCollapsed(),
      filter: "all",
      expandedBursts: [],
      threadRootId: "",
      mention: { visible: false, candidates: [], index: -1 },
      destroyed: false,
    };
    const drafts = Object.create(null);
    let alphas = [];
    let hiddenThreadSurface = [];
    let eventSource = null;
    let sseUnsubscribers = [];
    // wp-m2a.7: > 0 while a selectChannel open fetch is in flight. The 1.2s
    // poll pulse (index.html renderSidebar -> phase2 onSidebarRendered ->
    // scheduleSidebarSync -> refreshSidebar -> syncProject) can land
    // mid-fetch; syncProject defers its reset while this is positive so a
    // transient bridge project mismatch cannot clear activeChannelId and
    // swallow the click (the viewActive="false" repro).
    let openInFlight = 0;

    const fetchFn = typeof o.fetchFn === "function"
      ? o.fetchFn
      : (typeof w.fetch === "function" ? w.fetch.bind(w) : null);

    const controller = createChannelController({
      fetchFn: fetchFn,
      win: w,
      bridge: bridge,
      onStateChange: function () { renderAll(); },
    });

    function mountBridgeNow() {
      if (bridge && typeof bridge === "object") return bridge;
      bridge = resolveMountBridge(null, w);
      return bridge;
    }

    function bridgeSessions() {
      const br = mountBridgeNow();
      if (!br || typeof br.getSessions !== "function") return [];
      const list = mountSafeCall(br.getSessions, []);
      return Array.isArray(list) ? list : [];
    }

    function getDraft(cid) {
      const key = String(cid || "");
      const draft = drafts[key];
      if (draft && typeof draft === "object") return draft;
      const fresh = { text: "", suppressWake: false };
      drafts[key] = fresh;
      return fresh;
    }

    function composerOptions(suppressWake) {
      return {
        alphas: alphas,
        sessions: bridgeSessions(),
        suppressWake: suppressWake === true,
        uiMode: getMountUiMode(d, w),
      };
    }

    // --- rendering ----------------------------------------------------------

    function renderSidebar() {
      if (ui.destroyed) return;
      const br = mountBridgeNow();
      const councils = br && typeof br.getCouncils === "function" ? mountSafeCall(br.getCouncils, []) : [];
      const projectId = br && typeof br.getActiveProjectId === "function" ? mountSafeCall(br.getActiveProjectId, "") : "";
      const uiMode = getMountUiMode(d, w);
      const st = controller.getState();
      const grouped = groupChannelsForSidebar(st.channels, Array.isArray(councils) ? councils : [], {
        uiMode: uiMode,
        activeProjectId: String(projectId || ""),
        nowMs: Date.now(),
      });
      section.innerHTML = renderChannelsSidebarHtml(grouped, st.activeChannelId, {
        uiMode: uiMode,
        collapsed: ui.channelsCollapsed === true,
        // wp-m2a.7: "" (global/"All Projects") drives the project-pick hint;
        // a real id keeps the channel rows + Add-channel flow.
        activeProjectId: String(projectId || ""),
      });
    }

    function renderComposer() {
      const cid = controller.getActiveChannelId();
      const channel = cid ? controller.getChannel(cid) : null;
      if (!channel) {
        composerSlot.innerHTML = "";
        return;
      }
      const draft = getDraft(cid);
      composerSlot.innerHTML = renderChannelComposerHtml(
        channel,
        { text: draft.text, suppressWake: draft.suppressWake },
        composerOptions(draft.suppressWake)
      );
      ui.mention.visible = false;
      ui.mention.candidates = [];
      ui.mention.index = -1;
    }

    function renderView() {
      if (ui.destroyed) return;
      if (!ui.active) {
        view.setAttribute("data-tdch-active", "false");
        if (view.style) view.style.display = "none";
        return;
      }
      const cid = controller.getActiveChannelId();
      const channel = cid ? controller.getChannel(cid) : null;
      view.setAttribute("data-tdch-active", "true");
      if (view.style) view.style.display = "flex";
      if (channel) {
        headerSlot.innerHTML = renderChannelHeaderHtml(channel, { filter: ui.filter });
      } else if (cid) {
        // wp-m2a.7: the open failed or the channel vanished (reset mid-fetch,
        // 404). An active-but-blank pane reads as "channels are broken";
        // say what happened instead of rendering nothing.
        headerSlot.innerHTML = '<div class="tdch-view-empty" data-tdch-view-empty="true" role="status">Channel unavailable — it may have been deleted, or the project changed. Pick another channel.</div>';
      } else {
        headerSlot.innerHTML = "";
      }
      const msgs = cid ? controller.getMessages(cid) : [];
      // wp-m2a.8 (MUST FIX): a recorded open failure (HTTP level, network, or
      // promise rejection) renders inside the existing timeline slot. Nothing
      // clears the map except a successful open or a project reset, so the
      // panel survives poll pulses; retry success removes it.
      const errState = (typeof controller.getState === "function") ? controller.getState() : null;
      const openErr = (cid && errState && errState.errors) ? errState.errors["open:" + cid] : "";
      timelineSlot.innerHTML = (cid && openErr)
        ? renderChannelOpenErrorHtml(cid, channel, openErr)
        : renderChannelTimelineHtml(msgs, {
            nowMs: Date.now(),
            alphas: alphas,
            filter: ui.filter,
            expandedBurstIds: ui.expandedBursts,
          });
      renderComposer();
    }

    function renderAll() {
      renderSidebar();
      renderView();
    }

    // --- thread-surface (Threads view) hide/restore ---------------------------

    function hideThreadSurface() {
      const els = [];
      const header = typeof d.getElementById === "function" ? d.getElementById("threadHeader") : null;
      if (header) els.push(header);
      const col = mountQueryOne(d, ".thread-col");
      if (col) els.push(col);
      for (let i = 0; i < els.length; i += 1) {
        const el = els[i];
        if (!el || !el.style) continue;
        // Idempotent (wp-m2a.3 review fix): an element already tracked by an
        // earlier hide keeps its ORIGINAL prev snapshot. A channel-to-channel
        // switch re-enters this while the surface is hidden; re-reading
        // display then would capture "none" and restore it on close,
        // permanently hiding the Threads view.
        let alreadyTracked = false;
        for (let j = 0; j < hiddenThreadSurface.length; j += 1) {
          if (hiddenThreadSurface[j] && hiddenThreadSurface[j].el === el) {
            alreadyTracked = true;
            break;
          }
        }
        if (alreadyTracked) continue;
        const prev = typeof el.style.display === "string" ? el.style.display : "";
        hiddenThreadSurface.push({ el: el, prev: prev });
        el.style.display = "none";
      }
    }

    function restoreThreadSurface() {
      for (let i = 0; i < hiddenThreadSurface.length; i += 1) {
        const saved = hiddenThreadSurface[i];
        if (saved && saved.el && saved.el.style) saved.el.style.display = saved.prev;
      }
      hiddenThreadSurface = [];
    }

    function syncAppChannelActiveClass(isActive) {
      const app = mountQueryOne(d, ".app") || (typeof d.getElementById === "function" ? d.getElementById("appRoot") : null);
      if (app && app.classList && typeof app.classList.toggle === "function") {
        app.classList.toggle("td-channel-active", Boolean(isActive));
      }
    }

    function collapseMobileSidebarIfNeeded() {
      const br = mountBridgeNow();
      if (br && typeof br.isMobileLayout === "function" && mountSafeCall(br.isMobileLayout, false)) {
        if (typeof br.setSidebarCollapsed === "function") {
          mountSafeCall(function () { br.setSidebarCollapsed(true, false); }, null);
        }
      }
    }

    // --- selection ------------------------------------------------------------

    // wp-m2a.8 (MUST FIX): the one place a failed channel open gets recorded.
    // Writes the controller's live error map (the same object renderView reads
    // for the in-pane error + retry panel) and traces it in the console.
    // console is an object — the old `typeof w.console === "function"` guard
    // was never true, so that trace was dead code.
    function recordOpenFailure(cid, err) {
      const key = "open:" + String(cid);
      const msg = String((err && err.message) || err || "failed");
      try {
        controller.getState().errors[key] = msg;
      } catch (_) { /* never let reporting break the click path */ }
      if (w && w.console && typeof w.console.error === "function") {
        w.console.error("[tdch] channel open failed for " + String(cid) + ":", err);
      }
      return msg;
    }

    async function selectChannel(cid) {
      // openChannel trims its id (controller), so trim here too: an untrimmed
      // data-channel-id could never match getActiveChannelId() after the
      // fetch and the click would be swallowed (viewActive stuck "false").
      const id = String(cid || "").trim();
      if (!id) return null;
      openInFlight += 1;
      let res;
      try {
        res = await controller.openChannel(id);
      } catch (err) {
        // wp-m2a.8 (MUST FIX): requestJson never throws — a rejection here is
        // an unexpected internal failure. Record it exactly like an HTTP
        // failure (same "open:"+cid key on the live error map) and fall
        // through to the activation guard below, so the pane opens on the
        // visible error + retry panel instead of dying in the caller.
        const msg = recordOpenFailure(id, err);
        res = { ok: false, error: msg };
      } finally {
        openInFlight -= 1;
      }
      if (ui.destroyed) return res;
      if (controller.getActiveChannelId() === id) {
        ui.active = true;
        ui.filter = "all";
        ui.expandedBursts = [];
        hideThreadSurface();
        syncAppChannelActiveClass(true);
        renderView();
        collapseMobileSidebarIfNeeded();
      }
      return res;
    }

    function closeChannelView() {
      ui.active = false;
      ui.filter = "all";
      ui.expandedBursts = [];
      ui.threadRootId = "";
      ui.mention.visible = false;
      restoreThreadSurface();
      syncAppChannelActiveClass(false);
      deactivateDrawerTab();
      if (controller.getActiveChannelId() !== "") {
        controller.setActiveChannel(""); // emit -> renderAll hides the view + row highlight
      } else {
        renderView();
      }
    }

    // --- project re-sync (wp-m2a.3 review fix) ---------------------------------

    // The bridge's current project id, or null when no bridge is reachable
    // (nothing to compare against -> never treated as a switch). "" is a real
    // value: the empty/"all projects" selection.
    function currentProjectId() {
      const br = mountBridgeNow();
      if (!br || typeof br.getActiveProjectId !== "function") return null;
      return String(mountSafeCall(br.getActiveProjectId, "") || "").trim();
    }

    // index.html's project switch only fires scheduleSidebarSync ->
    // refreshSidebar. Without a re-sync the controller keeps the mounted
    // project's cached id: sidebar fences out every row, SSE events for the
    // new project are dropped by the stale fence, and open/post/read send the
    // stale project_id (404). Called from refreshSidebar (and exposed on the
    // handle) so every sidebar-sync pulse re-points the controller first.
    function syncProject() {
      if (ui.destroyed) return false;
      // wp-m2a.7: never reset while an openChannel fetch is in flight. A
      // poll-driven pulse landing mid-fetch would clear activeChannelId
      // (closeChannelView + resetProjectState) on any transient bridge
      // mismatch — global-view flicker, a rail switch — and selectChannel's
      // post-fetch guard would then swallow the click: ui.active never sets
      // and the channel view never renders. Deferring costs nothing: the
      // next pulse (openInFlight is 0 by then) applies any real switch.
      if (openInFlight > 0) return false;
      const pid = currentProjectId();
      if (pid === null) return false;
      const st = controller.getState();
      // Same project (including an in-flight load for it, since loadChannels
      // sets state.projectId synchronously): nothing to re-sync.
      if (pid === String(st.projectId || "").trim()) return false;
      // A channel from the old project must never stay open under the new one.
      if (ui.active || st.activeChannelId) closeChannelView();
      controller.resetProjectState(pid);
      if (pid) {
        try {
          const loading = controller.loadChannels();
          if (loading && typeof loading.catch === "function") loading.catch(function () {});
        } catch (_) {}
        loadRoster();
      }
      // Empty project: no fetches, just the cleared state re-rendered.
      renderAll();
      return true;
    }

    // --- thread drawer (reuses the Phase 2/3 #sideDrawer shell) ----------------

    function ensureDrawerParts() {
      const drawer = typeof d.getElementById === "function" ? d.getElementById("sideDrawer") : null;
      if (!drawer || typeof d.createElement !== "function") return null;
      let tab = typeof d.getElementById === "function" ? d.getElementById(DRAWER_TAB_ID) : null;
      if (!tab) {
        tab = d.createElement("button");
        tab.type = "button";
        tab.id = DRAWER_TAB_ID;
        tab.className = "drawer-tab tdch-drawer-thread-tab";
        // data-td-dtab (not data-dtab): the five Classic drawer tabs keep
        // ownership of the data-dtab contract.
        tab.setAttribute("data-td-dtab", "channels-thread");
        tab.setAttribute("role", "tab");
        tab.setAttribute("aria-selected", "false");
        tab.textContent = "🧵 Thread";
        const tabsBar = mountQueryOne(drawer, ".drawer-tabs");
        if (tabsBar && typeof tabsBar.appendChild === "function") tabsBar.appendChild(tab);
        else if (typeof drawer.appendChild === "function") drawer.appendChild(tab);
        if (typeof tab.addEventListener === "function") {
          tab.addEventListener("click", function () { openThreadDrawer(ui.threadRootId); });
        }
      }
      let body = typeof d.getElementById === "function" ? d.getElementById(DRAWER_BODY_ID) : null;
      if (!body) {
        body = d.createElement("div");
        body.id = DRAWER_BODY_ID;
        body.className = "drawer-body tdch-drawer-thread-body";
        body.setAttribute("data-td-dbody", "channels-thread");
        body.setAttribute("role", "tabpanel");
        if (body.style) body.style.display = "none";
        if (typeof drawer.appendChild === "function") drawer.appendChild(body);
        if (typeof body.addEventListener === "function") {
          body.addEventListener("click", onDrawerClick);
        }
      }
      return { drawer: drawer, tab: tab, body: body };
    }

    function deactivateDrawerTab() {
      if (typeof d.getElementById !== "function") return;
      const tab = d.getElementById(DRAWER_TAB_ID);
      const body = d.getElementById(DRAWER_BODY_ID);
      if (tab) {
        if (tab.classList) tab.classList.remove("active");
        if (typeof tab.setAttribute === "function") tab.setAttribute("aria-selected", "false");
      }
      if (body && body.style) body.style.display = "none";
    }

    function openThreadDrawer(msgId) {
      const rid = String(msgId || "");
      if (!rid) return null;
      const parts = ensureDrawerParts();
      if (!parts) return null;
      const cid = controller.getActiveChannelId();
      const msgs = cid ? controller.getMessages(cid) : [];
      let root = null;
      const replies = [];
      for (let i = 0; i < msgs.length; i += 1) {
        const m = (msgs[i] && typeof msgs[i] === "object") ? msgs[i] : null;
        if (!m) continue;
        if (String(m.id || "") === rid) root = m;
        if (String(m.thread_root_id || "") === rid) replies.push(m);
      }
      if (!root) root = { id: rid, body: "", kind: "note", author: {} };
      replies.sort(function (a, b) { return (Number(a.seq) || 0) - (Number(b.seq) || 0); });
      ui.threadRootId = rid;
      parts.body.innerHTML = renderThreadDrawerBodyHtml(root, replies, {
        nowMs: Date.now(),
        alphas: alphas,
      });
      // Activate this tab and deactivate sibling tabs/bodies (the convention
      // team-den-phase3.js uses for the artifacts/roster tabs).
      const tabs = mountQueryAll(parts.drawer, ".drawer-tab");
      const bodies = mountQueryAll(parts.drawer, ".drawer-body");
      for (let i = 0; i < tabs.length; i += 1) {
        const t = tabs[i];
        if (t === parts.tab) {
          if (t.classList) t.classList.add("active");
          if (typeof t.setAttribute === "function") t.setAttribute("aria-selected", "true");
        } else {
          if (t.classList) t.classList.remove("active");
          if (typeof t.setAttribute === "function") t.setAttribute("aria-selected", "false");
        }
      }
      for (let i = 0; i < bodies.length; i += 1) {
        const b = bodies[i];
        if (!b || !b.style) continue;
        b.style.display = (b === parts.body) ? "block" : "none";
      }
      const br = mountBridgeNow();
      if (br && typeof br.setDrawerOpen === "function") {
        mountSafeCall(function () { br.setDrawerOpen(true); }, null);
      }
      return parts;
    }

    function onDrawerClick(ev) {
      if (ui.destroyed) return;
      const target = ev && ev.target ? ev.target : null;
      if (!target || typeof target.closest !== "function") return;
      const submit = target.closest("[data-thread-reply-submit]");
      if (submit) {
        const p = submitThreadReply(mountGetAttr(submit, "data-thread-root-id"));
        if (p && typeof p.catch === "function") p.catch(function () {});
        return;
      }
      const chip = target.closest("[data-reaction-emoji]");
      if (chip) {
        const card = typeof chip.closest === "function" ? chip.closest("[data-msg-id]") : null;
        const cid = controller.getActiveChannelId();
        if (cid && card) {
          controller.toggleReaction(cid, mountGetAttr(card, "data-msg-id"), mountGetAttr(chip, "data-reaction-emoji"));
        }
      }
    }

    async function submitThreadReply(rootId) {
      const rid = String(rootId || ui.threadRootId || "");
      const cid = controller.getActiveChannelId();
      if (!cid || !rid) return null;
      const parts = ensureDrawerParts();
      if (!parts) return null;
      const input = mountQueryOne(parts.body, "[data-thread-reply-input]");
      const text = input && typeof input.value === "string" ? input.value : "";
      if (!text.trim()) return null;
      const res = await controller.postMessage(cid, text, { threadRootId: rid });
      if (res && res.ok && !ui.destroyed) {
        if (input) input.value = "";
        renderView();
        openThreadDrawer(rid);
      }
      return res;
    }

    // --- composer: live wake pill, suppress toggle, mention pop, Enter-to-post --

    function updateComposerLive(cid) {
      const draft = getDraft(cid);
      const analysis = analyzeComposerDraft(draft.text, alphas, {
        sessions: bridgeSessions(),
        suppressWake: draft.suppressWake === true,
      });
      // Targeted updates only (never re-render the textarea): focus + caret survive.
      const pill = mountQueryOne(composerSlot, "[data-wake-mode]");
      if (pill) {
        const mode = String(analysis.wakePreview.mode || "zero_token");
        let cls = "tdch-wake-pill tdch-wake-pill--zero";
        let icon = "⚡ ";
        if (mode === "wake") {
          cls = "tdch-wake-pill tdch-wake-pill--wake";
          icon = "🔔 ";
        } else if (mode === "suppressed") {
          cls = "tdch-wake-pill tdch-wake-pill--suppressed";
        }
        let label = String(analysis.wakePreview.label || ZERO_TOKEN_LABEL);
        if (mode === "wake" && getMountUiMode(d, w) === "power" && analysis.wakePreview.powerSuffix) {
          label += " " + analysis.wakePreview.powerSuffix;
        }
        pill.className = cls;
        pill.setAttribute("data-wake-mode", mode);
        pill.textContent = icon + label;
      }
      const suppressBtn = mountQueryOne(composerSlot, "[data-channel-suppress-wake]");
      if (suppressBtn && typeof suppressBtn.setAttribute === "function") {
        suppressBtn.setAttribute("aria-pressed", draft.suppressWake === true ? "true" : "false");
      }
      const sendBtn = mountQueryOne(composerSlot, "[data-channel-send]");
      if (sendBtn) {
        const ready = String(draft.text || "").trim().length > 0;
        sendBtn.disabled = !ready;
        if (typeof sendBtn.setAttribute === "function" && typeof sendBtn.removeAttribute === "function") {
          if (ready) sendBtn.removeAttribute("disabled");
          else sendBtn.setAttribute("disabled", "");
        }
        if (sendBtn.classList && typeof sendBtn.classList.toggle === "function") {
          sendBtn.classList.toggle("is-ready", ready);
        }
      }
      let hint = mountQueryOne(composerSlot, "[data-tdch-broadcast-hint]");
      if (analysis.broadcastHint) {
        if (!hint && typeof d.createElement === "function" && typeof composerSlot.appendChild === "function") {
          hint = d.createElement("div");
          hint.className = "tdch-broadcast-hint";
          hint.setAttribute("data-tdch-broadcast-hint", "true");
          hint.textContent = BROADCAST_HINT;
          composerSlot.appendChild(hint);
        }
      } else if (hint && hint.parentNode && typeof hint.parentNode.removeChild === "function") {
        hint.parentNode.removeChild(hint);
      }
    }

    function mentionTokenAt(text, caret) {
      const before = String(text || "").slice(0, Math.max(0, caret));
      const m = before.match(/@[a-zA-Z0-9_-]{0,32}$/);
      if (!m) return null;
      return { query: m[0].slice(1), start: before.length - m[0].length };
    }

    function hideMentionPop() {
      ui.mention.visible = false;
      ui.mention.candidates = [];
      ui.mention.index = -1;
      const pop = mountQueryOne(composerSlot, "[data-tdch-mention-pop]");
      if (!pop) return;
      if (typeof pop.setAttribute === "function") pop.setAttribute("hidden", "");
      if (pop.style) pop.style.display = "none";
    }

    function renderMentionPop() {
      const pop = mountQueryOne(composerSlot, "[data-tdch-mention-pop]");
      if (!pop) return;
      const cands = ui.mention.candidates;
      const parts = [];
      for (let i = 0; i < cands.length; i += 1) {
        const c = cands[i];
        const active = i === ui.mention.index;
        parts.push('<button type="button" class="tdch-mention-item' + (active ? " is-active" : "") + '" data-mention-handle="' + escHtml(c.handle) + '" data-mention-index="' + i + '">' + escHtml((c.avatarEmoji || "") + " " + (c.displayName || c.handle) + " @" + c.handle) + '</button>');
      }
      pop.innerHTML = parts.join("");
      if (ui.mention.visible && cands.length > 0) {
        if (typeof pop.removeAttribute === "function") pop.removeAttribute("hidden");
        if (pop.style) pop.style.display = "flex";
      } else {
        if (typeof pop.setAttribute === "function") pop.setAttribute("hidden", "");
        if (pop.style) pop.style.display = "none";
      }
    }

    function updateMentionPop(input, text) {
      const caret = Number.isFinite(input && input.selectionStart) ? input.selectionStart : String(text || "").length;
      const token = mentionTokenAt(text, caret);
      if (!token) {
        hideMentionPop();
        return;
      }
      const candidates = filterMentionCandidates(token.query, alphas, bridgeSessions());
      if (candidates.length === 0) {
        hideMentionPop();
        return;
      }
      ui.mention.candidates = candidates;
      ui.mention.index = -1;
      ui.mention.visible = true;
      renderMentionPop();
    }

    function acceptMention(input, index) {
      const cid = controller.getActiveChannelId();
      if (!cid || !input) return false;
      const idx = Number(index);
      const cands = ui.mention.candidates;
      const chosen = (Number.isFinite(idx) && idx >= 0 && idx < cands.length)
        ? cands[idx]
        : (cands.length === 1 ? cands[0] : null);
      if (!chosen) return false;
      const draft = getDraft(cid);
      const caret = Number.isFinite(input.selectionStart) ? input.selectionStart : draft.text.length;
      const token = mentionTokenAt(draft.text, caret);
      if (!token) return false;
      const next = draft.text.slice(0, token.start) + "@" + chosen.handle + " " + draft.text.slice(caret);
      draft.text = next;
      if (typeof input.value !== "undefined") input.value = next;
      hideMentionPop();
      updateComposerLive(cid);
      return true;
    }

    function findComposerInput(target) {
      if (!target || typeof target.closest !== "function") return null;
      return target.closest("[data-channel-composer-input]");
    }

    function onComposerInput(ev) {
      if (ui.destroyed) return;
      const input = findComposerInput(ev && ev.target ? ev.target : null);
      if (!input) return;
      const cid = controller.getActiveChannelId();
      if (!cid) return;
      const draft = getDraft(cid);
      draft.text = typeof input.value === "string" ? input.value : "";
      updateComposerLive(cid);
      updateMentionPop(input, draft.text);
    }

    function onComposerKeydown(ev) {
      if (ui.destroyed || !ev) return;
      const input = findComposerInput(ev.target ? ev.target : null);
      if (!input) return;
      const key = String(ev.key || "");
      const prevent = function () {
        if (typeof ev.preventDefault === "function") ev.preventDefault();
      };
      if (key === "Escape") {
        if (ui.mention.visible) {
          hideMentionPop();
          prevent();
        }
        return;
      }
      if (ui.mention.visible && ui.mention.candidates.length > 0) {
        if (key === "ArrowDown" || key === "ArrowUp") {
          const n = ui.mention.candidates.length;
          const step = key === "ArrowDown" ? 1 : -1;
          ui.mention.index = ui.mention.index < 0
            ? (step > 0 ? 0 : n - 1)
            : (ui.mention.index + step + n) % n;
          renderMentionPop();
          prevent();
          return;
        }
        if (key === "Tab" || key === "Enter") {
          if (acceptMention(input, ui.mention.index)) {
            prevent();
            return;
          }
          if (key === "Tab") {
            prevent();
            return;
          }
        }
      }
      if (key === "Enter" && !ev.shiftKey) {
        // The channel composer posts with Enter (no send button; spec §5.3).
        prevent();
        const p = submitDraft();
        if (p && typeof p.catch === "function") p.catch(function () {});
      }
    }

    async function submitDraft() {
      const cid = controller.getActiveChannelId();
      if (!cid) return null;
      const draft = getDraft(cid);
      const text = String(draft.text || "");
      if (!text.trim()) return null;
      const res = await controller.postMessage(cid, text, { suppressWake: draft.suppressWake === true });
      if (res && res.ok && !ui.destroyed) {
        draft.text = "";
        const input = mountQueryOne(composerSlot, "[data-channel-composer-input]");
        if (input) input.value = "";
        hideMentionPop();
        renderComposer();
        renderSidebar();
      }
      return res;
    }

    // --- delegated clicks: sidebar section, channel view, document -------------

    function onSectionClick(ev) {
      if (ui.destroyed) return;
      const target = ev && ev.target ? ev.target : null;
      if (!target || typeof target.closest !== "function") return;
      let hit = target.closest("[data-tdch-channels-toggle]");
      if (hit) {
        ui.channelsCollapsed = !ui.channelsCollapsed;
        writeChannelsCollapsed(ui.channelsCollapsed);
        renderSidebar();
        return;
      }
      hit = target.closest("[data-council-id]");
      if (hit) {
        // Councils keep their existing selection flow; the channel view just
        // gets out of the way.
        closeChannelView();
        collapseMobileSidebarIfNeeded();
        const br = mountBridgeNow();
        const councilId = mountGetAttr(hit, "data-council-id");
        if (br && typeof br.selectCouncil === "function" && councilId) {
          mountSafeCall(function () { br.selectCouncil(councilId); }, null);
        }
        return;
      }
      hit = target.closest("[data-channel-id]");
      if (hit) {
        const cid = mountGetAttr(hit, "data-channel-id");
        if (cid) {
          const p = selectChannel(cid);
          // wp-m2a.8: a failed open must never be silent. selectChannel now
          // records its own rejections (recordOpenFailure) and still activates
          // the pane so the error + retry panel renders; this backstop covers
          // anything thrown after its activation guard. The console trace
          // lives in recordOpenFailure (console is an object, so the old
          // typeof === "function" guard never fired).
          if (p && typeof p.catch === "function") p.catch(function (err) {
            recordOpenFailure(cid, err);
          });
        }
        return;
      }
      hit = target.closest("[data-channel-new]");
      if (hit) {
        collapseMobileSidebarIfNeeded();
        if (mountGetAttr(hit, "data-channel-new") === "council") newCouncil();
        else {
          const p = newChannel();
          if (p && typeof p.catch === "function") p.catch(function () {});
        }
      }
    }

    function onViewClick(ev) {
      if (ui.destroyed) return;
      const target = ev && ev.target ? ev.target : null;
      if (!target || typeof target.closest !== "function") return;
      let hit = target.closest("[data-tdch-open-sidebar]");
      if (hit) {
        const br = mountBridgeNow();
        if (br && typeof br.setSidebarCollapsed === "function") {
          mountSafeCall(function () { br.setSidebarCollapsed(false, false); }, null);
        }
        return;
      }
      hit = target.closest("[data-tdch-view-close]");
      if (hit) {
        closeChannelView();
        return;
      }
      hit = target.closest("[data-tdch-retry-channel]");
      if (hit) {
        // wp-m2a.8 (MUST FIX): retry the failed open from the pane's error
        // panel; a successful retry clears the error in openChannel.
        const cid = mountGetAttr(hit, "data-tdch-retry-channel");
        if (cid) {
          const p = selectChannel(cid);
          if (p && typeof p.catch === "function") p.catch(function (err) {
            recordOpenFailure(cid, err);
          });
        }
        return;
      }
      hit = target.closest("[data-channel-send]");
      if (hit) {
        const p = submitDraft();
        if (p && typeof p.catch === "function") p.catch(function () {});
        return;
      }
      hit = target.closest("[data-mention-handle]");
      if (hit) {
        const input = mountQueryOne(composerSlot, "[data-channel-composer-input]");
        const accepted = acceptMention(input, Number(mountGetAttr(hit, "data-mention-index")));
        if (accepted && typeof ev.preventDefault === "function") ev.preventDefault();
        return;
      }
      hit = target.closest("[data-channel-suppress-wake]");
      if (hit) {
        const cid = controller.getActiveChannelId();
        if (!cid) return;
        const draft = getDraft(cid);
        draft.suppressWake = !draft.suppressWake;
        renderComposer();
        updateComposerLive(cid); // keeps pill + aria-pressed in step with the draft
        return;
      }
      hit = target.closest("[data-channel-filter]");
      if (hit) {
        ui.filter = String(mountGetAttr(hit, "data-channel-filter") || "all");
        renderView();
        return;
      }
      hit = target.closest("[data-burst-toggle]");
      if (hit) {
        const bid = mountGetAttr(hit, "data-burst-toggle");
        const at = ui.expandedBursts.indexOf(bid);
        if (at === -1) ui.expandedBursts.push(bid);
        else ui.expandedBursts.splice(at, 1);
        renderView();
        return;
      }
      hit = target.closest("[data-open-channel-thread]");
      if (hit) {
        openThreadDrawer(mountGetAttr(hit, "data-open-channel-thread"));
        return;
      }
      hit = target.closest("[data-channel-react]");
      if (hit) {
        const cid = controller.getActiveChannelId();
        const mid = mountGetAttr(hit, "data-msg-id");
        const emoji = mountGetAttr(hit, "data-channel-react");
        if (cid && mid && emoji) controller.toggleReaction(cid, mid, emoji);
        return;
      }
      hit = target.closest("[data-reaction-emoji]");
      if (hit) {
        const cid = controller.getActiveChannelId();
        const card = typeof hit.closest === "function" ? hit.closest("[data-msg-id]") : null;
        if (cid && card) {
          controller.toggleReaction(cid, mountGetAttr(card, "data-msg-id"), mountGetAttr(hit, "data-reaction-emoji"));
        }
        return;
      }
      hit = target.closest("[data-channel-archive]");
      if (hit) {
        const cid = mountGetAttr(hit, "data-channel-archive");
        const st = mountGetAttr(hit, "data-channel-archive-state");
        if (cid) controller.toggleArchive(cid, st !== "archived");
        return;
      }
      hit = target.closest("[data-channel-edit-pin]");
      if (hit) {
        const p = editPinnedSummary(mountGetAttr(hit, "data-channel-edit-pin"));
        if (p && typeof p.catch === "function") p.catch(function () {});
        return;
      }
      hit = target.closest("[data-tdch-pin-banner]");
      if (hit && typeof hit.setAttribute === "function") {
        const open = mountGetAttr(hit, "data-tdch-pin-open") === "true";
        hit.setAttribute("data-tdch-pin-open", open ? "false" : "true");
        return;
      }
      hit = target.closest("[data-open-epic]");
      if (hit) openEpic(mountGetAttr(hit, "data-open-epic"));
    }

    function onDocClick(ev) {
      if (ui.destroyed || !ui.active) return;
      const target = ev && ev.target ? ev.target : null;
      if (!target) return;
      // wp-m2a.8 (CEO regression, part 2): clicking a session row re-renders
      // #sessionList synchronously inside the row's own handler
      // (selectSession -> renderSidebar -> replaceChildren) BEFORE this
      // document-level listener runs, so ev.target is already detached and
      // target.closest("#sessionList") walks a cut parent chain and returns
      // null — the view never closed and the Threads surface stayed hidden
      // behind the channel pane. composedPath() is captured at dispatch time
      // and survives that replacement; keep closest() as the fallback where
      // composedPath is unavailable (fake-DOM test doubles).
      let inSessionList = false;
      let path = null;
      try {
        path = (ev && typeof ev.composedPath === "function") ? ev.composedPath() : null;
      } catch (_) { path = null; }
      if (Array.isArray(path)) {
        for (let i = 0; i < path.length; i += 1) {
          const node = path[i];
          if (node && node.id === "sessionList") { inSessionList = true; break; }
        }
      }
      if (!inSessionList && typeof target.closest === "function") {
        inSessionList = Boolean(target.closest("#sessionList"));
      }
      if (!inSessionList) return;
      // Session/council selection flows stay in charge of #sessionList rows;
      // the channel view only closes so Threads/Councils behaviour is kept.
      closeChannelView();
    }

    // --- header actions --------------------------------------------------------

    async function editPinnedSummary(cid) {
      const id = String(cid || "");
      if (!id) return null;
      if (typeof w.prompt !== "function") return null;
      const channel = controller.getChannel(id);
      const current = channel ? String(channel.pinned_summary || "") : "";
      const next = mountSafeCall(function () { return w.prompt("Pinned summary (max 280 chars):", current); }, null);
      if (next === null || next === undefined) return null;
      const text = String(next);
      if (text.trim() === current.trim()) return null;
      return controller.updatePinnedSummary(id, text);
    }

    function openEpic(epicId) {
      const id = String(epicId || "");
      if (!id) return null;
      const br = mountBridgeNow();
      if (!br || typeof br.switchView !== "function") return null;
      return mountSafeCall(function () { return br.switchView("tasks", { epic: id }); }, null);
    }

    async function newChannel() {
      if (typeof o.onNewChannel === "function") {
        return mountSafeCall(function () { return o.onNewChannel(); }, null);
      }
      if (typeof w.prompt !== "function" || typeof fetchFn !== "function") return null;
      const slug = mountSafeCall(function () { return w.prompt("New channel slug (letters, digits, dashes):", ""); }, null);
      if (slug === null) return null;
      const clean = String(slug || "").trim().toLowerCase()
        .replace(/[^a-z0-9_-]+/g, "-")
        .replace(/^-+|-+$/g, "");
      if (!clean) return null;
      const br = mountBridgeNow();
      const pid = br && typeof br.getActiveProjectId === "function" ? mountSafeCall(br.getActiveProjectId, "") : "";
      let res = null;
      try {
        res = await fetchFn(CREATE_CHANNEL_URL, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ project_id: String(pid || ""), kind: "custom", slug: clean }),
        });
      } catch (_) {
        return null;
      }
      let data = null;
      try {
        data = (res && typeof res.json === "function") ? await res.json() : null;
      } catch (_) {
        data = null;
      }
      if (data && typeof data === "object" && !ui.destroyed) {
        const rec = (data.channel && typeof data.channel === "object") ? data.channel : null;
        await controller.loadChannels();
        if (rec && rec.id) await selectChannel(String(rec.id));
      }
      return data;
    }

    function newCouncil() {
      if (typeof o.onNewCouncil === "function") {
        return mountSafeCall(function () { return o.onNewCouncil(); }, null);
      }
      const br = mountBridgeNow();
      if (br && typeof br.openCouncilModal === "function") {
        mountSafeCall(function () { br.openCouncilModal(); }, null);
        return true;
      }
      const btn = mountQueryOne(d, "[data-new-council]");
      if (btn && typeof btn.click === "function") {
        mountSafeCall(function () { btn.click(); }, null);
        return true;
      }
      return null;
    }

    // --- SSE (channel_* events ride /api/events via _SIDEBAR_SSE_HUB) ----------

    function connectSse() {
      const makeHandler = function (name) {
        return function (ev) {
          if (ui.destroyed) return;
          let payload = null;
          try {
            payload = JSON.parse(String((ev && ev.data) || "{}"));
          } catch (_) {
            payload = null;
          }
          controller.handleSseEvent(name, payload || {});
        };
      };
      if (typeof o.eventSource !== "function") {
        const br = mountBridgeNow();
        if (br && typeof br.subscribeEvents === "function") {
          eventSource = null;
          for (let i = 0; i < CHANNELS_SSE_EVENTS.length; i += 1) {
            const name = CHANNELS_SSE_EVENTS[i];
            try {
              const unsub = br.subscribeEvents(name, makeHandler(name));
              if (typeof unsub === "function") sseUnsubscribers.push(unsub);
            } catch (_) { /* a missing listener never breaks the mount */ }
          }
          return;
        }
      }
      let es = null;
      try {
        if (typeof o.eventSource === "function") es = o.eventSource(SSE_ENDPOINT);
        else if (typeof w.EventSource === "function") es = new w.EventSource(SSE_ENDPOINT);
      } catch (_) {
        es = null;
      }
      if (!es || typeof es.addEventListener !== "function") {
        eventSource = null;
        return;
      }
      eventSource = es;
      for (let i = 0; i < CHANNELS_SSE_EVENTS.length; i += 1) {
        const name = CHANNELS_SSE_EVENTS[i];
        try {
          es.addEventListener(name, makeHandler(name));
        } catch (_) { /* a missing listener never breaks the mount */ }
      }
    }

    function closeSse() {
      if (sseUnsubscribers.length) {
        const pending = sseUnsubscribers;
        sseUnsubscribers = [];
        for (let i = 0; i < pending.length; i += 1) {
          mountSafeCall(pending[i], null);
        }
      }
      if (eventSource && typeof eventSource.close === "function") {
        mountSafeCall(function () { eventSource.close(); }, null);
      }
      eventSource = null;
    }

    // --- roster (/api/alphas drives canonical display names; best-effort) ------

    function loadRoster() {
      if (typeof fetchFn !== "function") return;
      let p = null;
      try {
        p = fetchFn(ROSTER_URL, { method: "GET", headers: { "Content-Type": "application/json" } });
      } catch (_) {
        return;
      }
      if (!p || typeof p.then !== "function") return;
      p.then(function (resp) {
        if (!resp || typeof resp.json !== "function") return null;
        return resp.json();
      }).then(function (data) {
        if (ui.destroyed) return;
        if (data && Array.isArray(data.alphas)) {
          alphas = data.alphas;
          renderAll();
        }
      }).catch(function () { /* roster is best-effort; renderers fall back */ });
    }

    // --- teardown ---------------------------------------------------------------

    function destroy() {
      if (ui.destroyed) return false;
      ui.destroyed = true;
      ui.active = false;
      restoreThreadSurface();
      syncAppChannelActiveClass(false);
      deactivateDrawerTab();
      closeSse();
      // Remove the document-level click guard explicitly whenever the host DOM
      // supports it (real browsers do), so Team Den <-> Classic layout switches
      // never leak listeners; ui.destroyed stays as the portable fallback for
      // minimal DOMs without removeEventListener.
      if (typeof d.removeEventListener === "function") d.removeEventListener("click", onDocClick);
      // Remove every injected node; listeners die with their nodes.
      const drop = function (el) {
        if (el && el.parentNode && typeof el.parentNode.removeChild === "function") {
          el.parentNode.removeChild(el);
        }
      };
      drop(section);
      drop(view);
      if (typeof d.getElementById === "function") {
        drop(d.getElementById(DRAWER_TAB_ID));
        drop(d.getElementById(DRAWER_BODY_ID));
        drop(d.getElementById(MOUNT_CSS_ID));
      }
      // Never lose a read cursor that a debounce was still holding.
      try {
        const flushing = controller.flushPendingRead();
        if (flushing && typeof flushing.catch === "function") flushing.catch(function () {});
      } catch (_) {}
      if (w[MOUNT_KEY] === handle) delete w[MOUNT_KEY];
      if (w[MOUNT_GLOBAL_ALIAS] === handle) delete w[MOUNT_GLOBAL_ALIAS];
      return true;
    }

    // --- boot ---------------------------------------------------------------------

    if (typeof section.addEventListener === "function") section.addEventListener("click", onSectionClick);
    if (typeof view.addEventListener === "function") {
      view.addEventListener("click", onViewClick);
      view.addEventListener("input", onComposerInput);
      view.addEventListener("keydown", onComposerKeydown);
    }
    if (typeof d.addEventListener === "function") d.addEventListener("click", onDocClick);

    ensureMountCss(d);
    connectSse();
    renderAll();
    try {
      const loading = controller.loadChannels();
      if (loading && typeof loading.catch === "function") loading.catch(function () {});
    } catch (_) {}
    loadRoster();

    const handle = {
      controller: controller,
      selectChannel: selectChannel,
      closeChannelView: closeChannelView,
      openThreadDrawer: openThreadDrawer,
      submitDraft: submitDraft,
      newChannel: newChannel,
      newCouncil: newCouncil,
      syncProject: syncProject,
      // Project switches ride the same sidebar-sync pulse as session selection
      // (index.html scheduleSidebarSync -> syncChannelsSidebar); re-point the
      // controller BEFORE re-rendering so fences, SSE and sends use the new
      // project, then refresh the sidebar HTML.
      refreshSidebar: function () {
        syncProject();
        renderSidebar();
      },
      refreshRoster: loadRoster,
      getActiveChannelId: function () { return controller.getActiveChannelId(); },
      destroy: destroy,
    };
    w[MOUNT_KEY] = handle;
    w[MOUNT_GLOBAL_ALIAS] = handle;
    return handle;
  }

  function unmountTeamDenChannels(win) {
    const w = resolveMountWin(win);
    if (!w) return false;
    const handle = w[MOUNT_KEY];
    if (!handle || typeof handle.destroy !== "function") return false;
    return Boolean(handle.destroy());
  }

  // ---------------------------------------------------------------------------
  // Exports
  // ---------------------------------------------------------------------------

  return {
    BURST_WINDOW_MS_DEFAULT: BURST_WINDOW_MS_DEFAULT,
    OPEN_CHANNEL_LIMIT: OPEN_CHANNEL_LIMIT,
    BROADCAST_HANDLES: BROADCAST_HANDLES,
    QUICK_REACTIONS: QUICK_REACTIONS,
    NOTE_KINDS: NOTE_KINDS,
    EVENT_KINDS: EVENT_KINDS,
    ZERO_TOKEN_LABEL: ZERO_TOKEN_LABEL,
    SUPPRESSED_LABEL: SUPPRESSED_LABEL,
    WAKE_LABEL_PREFIX: WAKE_LABEL_PREFIX,
    WAKE_POWER_SUFFIX: WAKE_POWER_SUFFIX,
    BROADCAST_HINT: BROADCAST_HINT,
    TEAM_DEN_CHANNELS_CSS: TEAM_DEN_CHANNELS_CSS,
    escHtml: escHtml,
    parseTimestampMs: parseTimestampMs,
    classifyPresenceState: classifyPresenceState,
    formatClockTime: formatClockTime,
    formatRelativeTime: formatRelativeTime,
    looksLikeModelString: looksLikeModelString,
    groupChannelsForSidebar: groupChannelsForSidebar,
    groupConsecutiveBursts: groupConsecutiveBursts,
    resolveChannelAuthor: resolveChannelAuthor,
    parseMentionHandles: parseMentionHandles,
    analyzeComposerDraft: analyzeComposerDraft,
    filterMentionCandidates: filterMentionCandidates,
    renderChannelsSidebarHtml: renderChannelsSidebarHtml,
    renderChannelHeaderHtml: renderChannelHeaderHtml,
    renderChannelTimelineHtml: renderChannelTimelineHtml,
    renderChannelOpenErrorHtml: renderChannelOpenErrorHtml,
    renderChannelComposerHtml: renderChannelComposerHtml,
    renderThreadDrawerBodyHtml: renderThreadDrawerBodyHtml,
    createChannelController: createChannelController,
    MOUNT_KEY: MOUNT_KEY,
    MOUNT_GLOBAL_ALIAS: MOUNT_GLOBAL_ALIAS,
    CHANNELS_COLLAPSE_LS_KEY: CHANNELS_COLLAPSE_LS_KEY,
    SECTION_ID: SECTION_ID,
    VIEW_ID: VIEW_ID,
    DRAWER_TAB_ID: DRAWER_TAB_ID,
    DRAWER_BODY_ID: DRAWER_BODY_ID,
    SSE_ENDPOINT: SSE_ENDPOINT,
    TEAM_DEN_CHANNELS_MOUNT_CSS: TEAM_DEN_CHANNELS_MOUNT_CSS,
    mountTeamDenChannels: mountTeamDenChannels,
    unmountTeamDenChannels: unmountTeamDenChannels,
  };
});