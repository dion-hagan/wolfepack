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
  const QUICK_REACTIONS = Object.freeze(["👀", "✅", "🔥", "🚀"]);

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
    '.tdch-sidebar { background: var(--td-sidebar, var(--surface)); color: var(--text); border: 1px solid var(--border); border-radius: 8px; }',
    '.tdch-sidebar-head { display: flex; align-items: center; gap: 6px; padding: 6px 8px; color: var(--text); }',
    '.tdch-sidebar-title { font-weight: 600; letter-spacing: 0.04em; color: var(--text); }',
    '.tdch-new-btn { background: var(--td-elev, var(--surface)); color: var(--text); border: 1px solid var(--border); border-radius: 6px; cursor: pointer; font-size: 11px; padding: 0 6px; }',
    '.tdch-new-btn:hover { background: var(--td-hover, var(--surface)); }',
    '.tdch-group { display: flex; flex-direction: column; }',
    '.tdch-group-label { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; padding: 4px 8px 2px; }',
    '.tdch-row { display: flex; align-items: center; gap: 6px; width: 100%; text-align: left; background: transparent; color: var(--text); border: none; border-left: 2px solid transparent; padding: 4px 8px; cursor: pointer; font-size: 12px; }',
    '.tdch-row:hover { background: var(--td-hover, var(--surface)); }',
    '.tdch-row.is-active { background: var(--td-elev, var(--surface)); border-left-color: var(--accent, var(--td-pill-mention-border, var(--border))); }',
    '.tdch-sidebar[data-ui-mode="standard"] .tdch-row[data-tdch-quiet-hidden="true"] { display: none; }',
    '.tdch-row-hash { color: var(--muted); flex: 0 0 auto; }',
    '.tdch-row-label { flex: 1 1 auto; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text); }',
    '.tdch-row-sublabel { color: var(--muted); font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 45%; flex: 0 1 auto; }',
    '.tdch-init-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--accent, var(--td-pill-mention-border, var(--border))); flex: 0 0 auto; }',
    '.tdch-unread-pill { background: var(--td-pill-mention-bg, var(--td-elev-2, var(--surface))); color: var(--td-pill-mention-fg, var(--text)); border: 1px solid var(--td-pill-mention-border, var(--border)); border-radius: 999px; font-size: 10px; padding: 0 6px; flex: 0 0 auto; }',
    '.tdch-archived-summary { color: var(--muted); cursor: pointer; padding: 4px 8px; list-style: none; font-size: 12px; }',
    '.tdch-header-wrap { display: flex; flex-direction: column; }',
    '.tdch-header { height: 48px; display: flex; align-items: center; gap: 8px; padding: 0 10px; background: var(--td-elev, var(--surface)); border-bottom: 1px solid var(--border); color: var(--text); }',
    '.tdch-header-main { display: flex; align-items: center; gap: 6px; min-width: 0; }',
    '.tdch-header-slug { font-weight: 600; color: var(--text); white-space: nowrap; }',
    '.tdch-header-title { color: var(--muted); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }',
    '.tdch-epic-badge { background: var(--td-pill-agent-bg, var(--td-elev-2, var(--surface))); color: var(--td-pill-agent-fg, var(--text)); border: 1px solid var(--td-pill-agent-border, var(--border)); border-radius: 999px; font-size: 11px; padding: 1px 8px; cursor: pointer; white-space: nowrap; }',
    '.tdch-zero-token-badge { background: var(--td-pill-callback-bg, var(--td-elev-2, var(--surface))); color: var(--td-pill-callback-fg, var(--text)); border: 1px solid var(--td-pill-callback-border, var(--border)); border-radius: 999px; font-size: 10px; padding: 1px 6px; white-space: nowrap; }',
    '.tdch-header-filters { display: flex; align-items: center; gap: 4px; }',
    '.tdch-filter-chip { background: transparent; color: var(--muted); border: 1px solid var(--border); border-radius: 999px; font-size: 11px; padding: 1px 8px; cursor: pointer; }',
    '.tdch-filter-chip.is-active { color: var(--text); background: var(--td-elev-2, var(--surface)); border-color: var(--accent, var(--td-pill-mention-border, var(--border))); }',
    '.tdch-header-actions { margin-left: auto; display: flex; align-items: center; gap: 6px; }',
    '.tdch-archive-btn { background: transparent; border: 1px solid var(--border); color: var(--muted); border-radius: 6px; font-size: 11px; padding: 1px 8px; cursor: pointer; }',
    '.tdch-archive-btn:disabled { opacity: 0.5; cursor: default; }',
    '.tdch-pin-banner { display: flex; align-items: center; gap: 6px; padding: 4px 10px; background: var(--td-quote-bg, var(--td-elev, var(--surface))); border-bottom: 1px solid var(--td-quote-border, var(--border)); color: var(--text); font-size: 12px; }',
    '.tdch-pin-banner[data-tdch-pin-open="false"] .tdch-pin-text { display: none; }',
    '.tdch-pin-icon { flex: 0 0 auto; }',
    '.tdch-pin-text { flex: 1 1 auto; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }',
    '.tdch-pin-edit { background: transparent; border: 1px solid var(--border); color: var(--muted); border-radius: 6px; font-size: 11px; cursor: pointer; }',
    '.tdch-timeline { display: flex; flex-direction: column; gap: 8px; padding: 8px; color: var(--text); }',
    '.tdch-timeline-empty { color: var(--muted); font-size: 12px; padding: 8px; }',
    '.tdch-msg { background: var(--td-elev, var(--surface)); border: 1px solid var(--border); border-radius: 8px; padding: 6px 8px; }',
    '.tdch-burst { background: var(--td-elev, var(--surface)); border: 1px solid var(--border); border-radius: 8px; padding: 6px 8px; }',
    '.tdch-msg-head { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }',
    '.tdch-msg-avatar { flex: 0 0 auto; }',
    '.tdch-msg-author { font-weight: 600; color: var(--text); }',
    '.tdch-msg-ts { color: var(--muted); font-size: 11px; }',
    '.tdch-msg-body { color: var(--text); font-size: 13px; word-break: break-word; }',
    '.tdch-msg-body br { content: ""; }',
    '.tdch-event-pill { background: var(--td-elev-2, var(--surface)); color: var(--muted); border: 1px solid var(--border); border-radius: 999px; font-size: 10px; padding: 0 6px; }',
    '.tdch-burst-count { color: var(--muted); font-size: 11px; }',
    '.tdch-burst-earlier { display: flex; flex-direction: column; }',
    '.tdch-burst-earlier-item { color: var(--muted); font-size: 12px; border-top: 1px dashed var(--border); padding: 3px 0; }',
    '.tdch-burst-toggle { background: transparent; border: none; color: var(--accent, var(--td-pill-mention-fg, var(--text))); font-size: 11px; cursor: pointer; padding: 2px 0; text-align: left; }',
    '.tdch-thread-pill { background: transparent; border: none; color: var(--accent, var(--td-pill-mention-fg, var(--text))); font-size: 11px; cursor: pointer; padding: 2px 0; text-align: left; }',
    '.tdch-reactions { display: flex; gap: 4px; flex-wrap: wrap; padding-top: 2px; }',
    '.tdch-reaction { background: var(--td-elev-2, var(--surface)); border: 1px solid var(--border); border-radius: 999px; font-size: 11px; padding: 0 6px; color: var(--text); }',
    '.tdch-reaction-count { color: var(--muted); margin-left: 3px; }',
    '.tdch-quick-react { display: flex; gap: 2px; opacity: 0; padding-top: 2px; }',
    '.tdch-msg:hover .tdch-quick-react, .tdch-burst:hover .tdch-quick-react, .tdch-msg:focus-within .tdch-quick-react { opacity: 1; }',
    '.tdch-react-btn { background: transparent; border: none; cursor: pointer; font-size: 12px; padding: 1px 3px; border-radius: 6px; }',
    '.tdch-react-btn:hover { background: var(--td-hover, var(--surface)); }',
    '.tdch-composer-wrap { display: flex; flex-direction: column; gap: 4px; }',
    '.tdch-composer { display: flex; gap: 8px; align-items: flex-end; padding: 8px; position: relative; }',
    '.tdch-composer-input { flex: 1 1 auto; background: var(--td-canvas, var(--surface)); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 6px 8px; resize: vertical; font: inherit; }',
    '.tdch-mention-pop { position: absolute; bottom: 100%; left: 8px; right: 8px; max-height: 220px; overflow: auto; background: var(--td-elev, var(--surface)); border: 1px solid var(--border); border-radius: 8px; z-index: 40; }',
    '.tdch-composer-side { display: flex; flex-direction: column; gap: 4px; align-items: flex-end; }',
    '.tdch-wake-pill { border-radius: 999px; font-size: 11px; padding: 2px 8px; border: 1px solid var(--border); white-space: nowrap; }',
    '.tdch-wake-pill--zero, .tdch-wake-pill--suppressed { background: var(--td-pill-callback-bg, var(--td-elev-2, var(--surface))); color: var(--td-pill-callback-fg, var(--muted)); border-color: var(--td-pill-callback-border, var(--border)); }',
    '.tdch-wake-pill--wake { background: var(--td-pill-mention-bg, var(--td-elev-2, var(--surface))); color: var(--td-pill-mention-fg, var(--text)); border-color: var(--td-pill-mention-border, var(--border)); }',
    '.tdch-suppress-toggle { background: transparent; border: 1px solid var(--border); color: var(--muted); border-radius: 999px; font-size: 11px; padding: 2px 8px; cursor: pointer; white-space: nowrap; }',
    '.tdch-suppress-toggle[aria-pressed="true"] { color: var(--text); background: var(--td-elev-2, var(--surface)); }',
    '.tdch-broadcast-hint { color: var(--muted); font-size: 11px; padding: 0 8px 6px; }',
    '.tdch-thread-drawer { display: flex; flex-direction: column; gap: 8px; padding: 8px; color: var(--text); }',
    '.tdch-thread-root { background: var(--td-elev, var(--surface)); border: 1px solid var(--border); border-radius: 8px; padding: 6px 8px; }',
    '.tdch-thread-count { color: var(--muted); font-size: 11px; padding-top: 2px; }',
    '.tdch-thread-replies { display: flex; flex-direction: column; }',
    '.tdch-thread-reply { border-top: 1px solid var(--border); padding: 6px 2px; }',
    '.tdch-thread-empty { color: var(--muted); font-size: 12px; }',
    '.tdch-thread-composer { display: flex; flex-direction: column; gap: 4px; }',
    '.tdch-thread-reply-input { width: 100%; background: var(--td-canvas, var(--surface)); color: var(--text); border: 1px solid var(--border); border-radius: 8px; padding: 6px 8px; resize: vertical; font: inherit; }',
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

  function renderSidebarGroupHtml(key, label, rows, activeId) {
    const list = Array.isArray(rows) ? rows : [];
    if (list.length === 0) return "";
    const parts = [];
    parts.push('<div class="tdch-group" data-tdch-group="' + escHtml(key) + '">');
    parts.push('<div class="tdch-group-label">' + escHtml(label) + '</div>');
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
    const activeId = String(activeChannelId === null || activeChannelId === undefined ? "" : activeChannelId);
    const parts = [];
    parts.push('<div class="tdch-sidebar" data-ui-mode="' + escHtml(uiMode) + '">');
    parts.push('<div class="tdch-sidebar-head">');
    parts.push('<span class="tdch-sidebar-title"># Channels</span>');
    // Bearer of the spec §5.1 "[+] popover: New Channel / New Council".
    parts.push('<button type="button" class="tdch-new-btn" data-channel-new="channel" title="New Channel" aria-label="New Channel">[+]</button>');
    parts.push('<button type="button" class="tdch-new-btn" data-channel-new="council" title="New Council" aria-label="New Council">[+]</button>');
    parts.push('</div>');
    parts.push(renderSidebarGroupHtml("system", "System", g.system, activeId));
    parts.push(renderSidebarGroupHtml("initiatives", "Initiatives", g.initiatives, activeId));
    parts.push(renderSidebarGroupHtml("custom", "Custom", g.custom, activeId));
    parts.push(renderSidebarGroupHtml("councils", "Councils", g.councils, activeId));
    const archived = Array.isArray(g.archived) ? g.archived : [];
    if (archived.length > 0) {
      parts.push('<details class="tdch-archived" data-tdch-archived="true">');
      parts.push('<summary class="tdch-archived-summary">▸ Archived channels (' + archived.length + ')</summary>');
      for (let i = 0; i < archived.length; i += 1) {
        parts.push(channelRowHtml(archived[i], activeId));
      }
      parts.push('</details>');
    }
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
    if (isSystem) {
      parts.push('<button type="button" class="tdch-archive-btn" data-channel-archive="' + escHtml(cid) + '" data-channel-archive-state="' + (isArchived ? "archived" : "active") + '" disabled title="System channels cannot be archived">Archive</button>');
    } else {
      const label = isArchived ? "Unarchive" : "Archive";
      parts.push('<button type="button" class="tdch-archive-btn" data-channel-archive="' + escHtml(cid) + '" data-channel-archive-state="' + (isArchived ? "archived" : "active") + '" title="' + label + ' channel">' + label + '</button>');
    }
    parts.push('</div>');
    parts.push('</header>');
    // Collapsible pinned-summary banner (spec §5.3); Edit is Human/Alpha-only
    // at mount time — the renderer always offers the hook.
    parts.push('<div class="tdch-pin-banner" data-tdch-pin-banner="' + escHtml(cid) + '" data-tdch-pin-open="false">');
    parts.push('<span class="tdch-pin-icon" aria-hidden="true">📌</span>');
    if (pinned) {
      parts.push('<span class="tdch-pin-text">' + escHtml(pinned) + '</span>');
    } else {
      parts.push('<span class="tdch-pin-text tdch-muted">No pinned summary yet</span>');
    }
    parts.push('<button type="button" class="tdch-pin-edit" data-channel-edit-pin="' + escHtml(cid) + '">Edit</button>');
    parts.push('</div>');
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
    const parts = [];
    parts.push('<div class="tdch-composer-wrap" data-channel-composer-wrap-id="' + escHtml(cid) + '">');
    parts.push('<div class="tdch-composer" data-channel-composer-id="' + escHtml(cid) + '">');
    // Keyboard-navigable @mention autocomplete popover container (spec §5.3).
    parts.push('<div class="tdch-mention-pop" data-tdch-mention-pop="true" hidden></div>');
    parts.push('<textarea class="tdch-composer-input" data-channel-composer-input="true" rows="2" aria-label="' + escHtml(placeholder) + '" placeholder="' + escHtml(placeholder) + '">' + escHtml(draftText) + '</textarea>');
    parts.push('<div class="tdch-composer-side">');
    parts.push(wakePillHtml(analysis.wakePreview, uiMode));
    parts.push('<button type="button" class="tdch-suppress-toggle" data-channel-suppress-wake="true" aria-pressed="' + (suppressWake ? "true" : "false") + '">Log only (no wake)</button>');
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
      const schedule = (win && typeof win.setTimeout === "function")
        ? win.setTimeout
        : (typeof setTimeout === "function" ? setTimeout : null);
      const clear = (win && typeof win.clearTimeout === "function")
        ? win.clearTimeout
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
    renderChannelComposerHtml: renderChannelComposerHtml,
    renderThreadDrawerBodyHtml: renderThreadDrawerBodyHtml,
    createChannelController: createChannelController,
  };
});