/* ==========================================================================
   reply-indicators.js — Visual reply-to / nesting indicators (wp-06a.81)
   ==========================================================================
   Companion to css/reply-indicators.css. Renders a quiet, editorial reply-to
   line (curved arrow SVG + truncated quoted preview + clickable jump-to
   target with highlight pulse) above assistant and agent responses that:
     1. Carry explicit reply metadata (reply_to_id, reply_to_text, in_reply_to,
        reply_to, queued_turn_ref, or sender_meta equivalents), OR
     2. Answer an earlier user prompt across interleaved messages (another
        user message, agent callback/bridge message, or intermediate reply)
        or a prompt marked as queued.

   100% XSS-safe: builds every text node with textContent (never innerHTML
   with untrusted content). UMD tail for Node unit tests.
   ========================================================================== */
(function () {
  "use strict";

  var MAX_PREVIEW_LEN = 110;
  var HIGHLIGHT_DURATION_MS = 1800;
  var _highlightTimer = null;
  var _highlightedEl = null;

  function _cleanText(raw) {
    return String(raw == null ? "" : raw).replace(/\s+/g, " ").trim();
  }

  function truncatePreview(raw, maxLen) {
    var limit = (typeof maxLen === "number" && maxLen > 12) ? maxLen : MAX_PREVIEW_LEN;
    var s = _cleanText(raw);
    if (!s) return "";
    if (s.length <= limit) return s;
    return s.slice(0, limit - 1).trimEnd() + "\u2026";
  }

  function getMessageId(item) {
    if (!item || typeof item !== "object") return "";
    var raw = item.client_msg_id || item.id || item.msg_id || item.message_id || item.queue_id || "";
    return String(raw).trim();
  }

  function _itemDisplayText(item) {
    if (!item || typeof item !== "object") return "";
    if (typeof item.text === "string" && item.text.trim()) return item.text;
    if (typeof item.message === "string" && item.message.trim()) return item.message;
    if (typeof item.summary === "string" && item.summary.trim()) return item.summary;
    return "";
  }

  function _itemSenderLabel(item) {
    if (!item || typeof item !== "object") return "Message";
    if (item.kind === "assistant") return "Assistant";
    var sm = item.sender_meta && typeof item.sender_meta === "object" ? item.sender_meta : null;
    if (sm && sm.name) return String(sm.name).trim();
    var sender = String(item.sender || "").trim();
    if (!sender || sender.toLowerCase() === "user" || sender === "You") {
      return (item.from_queue || item.queued || item.queued_turn_ref) ? "Queued message" : "You";
    }
    return sender;
  }

  function _findTargetById(threadItems, targetId, beforeIdx) {
    var tid = String(targetId || "").trim();
    if (!tid || !Array.isArray(threadItems)) return null;
    var end = (typeof beforeIdx === "number" && beforeIdx >= 0) ? Math.min(beforeIdx, threadItems.length) : threadItems.length;
    for (var i = end - 1; i >= 0; i -= 1) {
      var cand = threadItems[i];
      if (!cand || typeof cand !== "object") continue;
      if (
        getMessageId(cand) === tid ||
        String(cand.id || "") === tid ||
        String(cand.client_msg_id || "") === tid ||
        String(cand.msg_id || "") === tid ||
        String(cand.message_id || "") === tid ||
        String(cand.queue_id || "") === tid
      ) {
        return { item: cand, index: cand.msgIndex != null ? cand.msgIndex : i };
      }
    }
    return null;
  }

  function _isUserLikeMessage(item) {
    if (!item || item.kind !== "user") return false;
    var st = String(item.sender_type || "").trim().toLowerCase();
    var sm = item.sender_meta && typeof item.sender_meta === "object" ? item.sender_meta : null;
    var sender = String(item.sender || "You").trim().toLowerCase();
    if (st && st !== "user") return false;
    if (sm && (sm.name || sm.handle || (sm.kind && sm.kind !== "user"))) return false;
    if (sender && sender !== "you" && sender !== "user") return false;
    return true;
  }

  function _isInterleavedMessage(item) {
    if (!item || typeof item !== "object") return false;
    if (item.kind === "user" || item.kind === "assistant") return true;
    return false;
  }

  function extractReplyRef(item, msgIdx, threadItems) {
    if (!item || typeof item !== "object") return null;
    var kind = String(item.kind || "").trim().toLowerCase();
    if (kind !== "assistant" && kind !== "user") return null;
    var sm = item.sender_meta && typeof item.sender_meta === "object" ? item.sender_meta : null;

    var rawReplyObj = (item.reply_to && typeof item.reply_to === "object")
      ? item.reply_to
      : (sm && sm.reply_to && typeof sm.reply_to === "object" ? sm.reply_to : null);

    var targetId = String(
      item.reply_to_id ||
      item.in_reply_to ||
      item.queued_turn_ref ||
      (typeof item.reply_to === "string" ? item.reply_to : "") ||
      (rawReplyObj && (rawReplyObj.id || rawReplyObj.client_msg_id || rawReplyObj.msg_id || rawReplyObj.message_id)) ||
      (sm && (sm.reply_to_id || sm.in_reply_to || sm.queued_turn_ref)) ||
      ""
    ).trim();

    var explicitText = String(
      item.reply_to_text ||
      (rawReplyObj && (rawReplyObj.text || rawReplyObj.preview || rawReplyObj.message)) ||
      (sm && sm.reply_to_text) ||
      ""
    ).trim();

    var explicitSender = String(
      item.reply_to_sender ||
      (rawReplyObj && (rawReplyObj.sender || rawReplyObj.author)) ||
      (sm && sm.reply_to_sender) ||
      ""
    ).trim();

    var explicitIdx = null;
    if (rawReplyObj && typeof rawReplyObj.index === "number" && isFinite(rawReplyObj.index)) {
      explicitIdx = rawReplyObj.index;
    }

    var isQueuedRef = Boolean(
      item.queued_turn_ref ||
      item.from_queue ||
      (rawReplyObj && (rawReplyObj.queued || rawReplyObj.from_queue)) ||
      (sm && (sm.queued_turn_ref || sm.from_queue))
    );

    // 1. Explicit reply reference
    if (targetId || explicitText || explicitIdx != null) {
      var found = targetId ? _findTargetById(threadItems, targetId, msgIdx) : null;
      if (!found && explicitIdx != null && Array.isArray(threadItems) && threadItems[explicitIdx]) {
        found = { item: threadItems[explicitIdx], index: explicitIdx };
      }
      var preview = truncatePreview(explicitText || (found ? _itemDisplayText(found.item) : ""));
      var senderLabel = explicitSender || (found ? _itemSenderLabel(found.item) : (isQueuedRef ? "Queued message" : "Replying to"));
      if (!preview && targetId) {
        preview = "message " + targetId.slice(0, 16);
      }
      if (!preview) return null;
      return {
        targetId: targetId || (found ? getMessageId(found.item) : ""),
        targetIndex: found ? found.index : explicitIdx,
        sender: senderLabel,
        preview: preview,
        isQueued: isQueuedRef || Boolean(found && (found.item.from_queue || found.item.queued)),
        explicit: true
      };
    }

    // 2. Implicit indicator only for assistant replies when interleaved messages
    //    or a queued prompt appear between the user's prompt and this reply.
    if (kind !== "assistant" || !Array.isArray(threadItems) || typeof msgIdx !== "number") {
      return null;
    }
    var scanStart = Math.min(msgIdx - 1, threadItems.length - 1);
    var seenInterleaved = false;
    for (var i = scanStart; i >= 0; i -= 1) {
      var cand = threadItems[i];
      if (!cand || typeof cand !== "object") continue;
      if (!_isInterleavedMessage(cand)) continue;
      if (_isUserLikeMessage(cand)) {
        var candQueued = Boolean(cand.from_queue || cand.queued || cand.queued_turn_ref);
        if (seenInterleaved || candQueued) {
          var candPreview = truncatePreview(_itemDisplayText(cand));
          if (!candPreview) return null;
          return {
            targetId: getMessageId(cand),
            targetIndex: cand.msgIndex != null ? cand.msgIndex : i,
            sender: candQueued ? "Queued message" : "You",
            preview: candPreview,
            isQueued: candQueued,
            explicit: false
          };
        }
        return null;
      }
      seenInterleaved = true;
    }
    return null;
  }

  function _findTargetElement(threadInner, targetIndex, targetId) {
    if (!threadInner) return null;
    function _matchAttr(node, attr, val) {
      if (!node || !val) return false;
      var got = typeof node.getAttribute === "function"
        ? node.getAttribute(attr)
        : (node.attrs && node.attrs[attr]);
      return String(got == null ? "" : got) === String(val);
    }
    if (targetId && typeof threadInner.querySelectorAll === "function") {
      try {
        var all = threadInner.querySelectorAll("[data-msg-id]");
        for (var i = 0; i < all.length; i += 1) {
          if (_matchAttr(all[i], "data-msg-id", targetId)) return all[i];
        }
      } catch (_) {}
    }
    if (targetIndex != null && typeof threadInner.querySelector === "function") {
      try {
        var byIdx = threadInner.querySelector('[data-msg-index="' + String(targetIndex).replace(/"/g, "") + '"]');
        if (byIdx) return byIdx;
      } catch (_) {}
    }
    if (Array.isArray(threadInner.children)) {
      for (var j = 0; j < threadInner.children.length; j += 1) {
        var ch = threadInner.children[j];
        if (targetId && _matchAttr(ch, "data-msg-id", targetId)) return ch;
        if (targetIndex != null && _matchAttr(ch, "data-msg-index", String(targetIndex))) return ch;
      }
    }
    return null;
  }

  function jumpToReplyTarget(threadInner, targetIndex, targetId) {
    var target = _findTargetElement(threadInner, targetIndex, targetId);
    if (!target) return false;
    if (typeof target.scrollIntoView === "function") {
      try {
        target.scrollIntoView({ behavior: "smooth", block: "center" });
      } catch (_) {
        try { target.scrollIntoView(true); } catch (__) {}
      }
    }
    if (_highlightTimer) {
      clearTimeout(_highlightTimer);
      _highlightTimer = null;
    }
    if (_highlightedEl && _highlightedEl.classList && typeof _highlightedEl.classList.remove === "function") {
      _highlightedEl.classList.remove("wd-reply-jump-highlight");
    }
    if (target.classList && typeof target.classList.add === "function") {
      target.classList.add("wd-reply-jump-highlight");
    }
    _highlightedEl = target;
    if (typeof setTimeout === "function") {
      _highlightTimer = setTimeout(function () {
        if (target.classList && typeof target.classList.remove === "function") {
          target.classList.remove("wd-reply-jump-highlight");
        }
        if (_highlightedEl === target) _highlightedEl = null;
        _highlightTimer = null;
      }, HIGHLIGHT_DURATION_MS);
    }
    return true;
  }

  function _buildArrowSvg(doc) {
    if (typeof doc.createElementNS === "function") {
      var ns = "http://www.w3.org/2000/svg";
      var svg = doc.createElementNS(ns, "svg");
      svg.setAttribute("viewBox", "0 0 16 16");
      svg.setAttribute("width", "12");
      svg.setAttribute("height", "12");
      svg.setAttribute("fill", "none");
      svg.setAttribute("aria-hidden", "true");
      svg.setAttribute("class", "wd-reply-arrow");
      var path = doc.createElementNS(ns, "path");
      path.setAttribute("d", "M3 2.5v5.5a2 2 0 0 0 2 2h7.5M9.5 7l3 3-3 3");
      path.setAttribute("stroke", "currentColor");
      path.setAttribute("stroke-width", "1.4");
      path.setAttribute("stroke-linecap", "round");
      path.setAttribute("stroke-linejoin", "round");
      svg.appendChild(path);
      return svg;
    }
    var fallback = doc.createElement("span");
    fallback.className = "wd-reply-arrow";
    if (typeof fallback.setAttribute === "function") fallback.setAttribute("aria-hidden", "true");
    fallback.textContent = "\u21b3";
    return fallback;
  }

  function buildReplyIndicatorEl(ref, opts) {
    if (!ref || !ref.preview) return null;
    var o = opts && typeof opts === "object" ? opts : {};
    var doc = o.doc || (typeof document !== "undefined" ? document : null);
    if (!doc || typeof doc.createElement !== "function") return null;

    var btn = doc.createElement("button");
    btn.type = "button";
    btn.className = "wd-reply-indicator" + (ref.isQueued ? " is-queued" : "");
    if (typeof btn.setAttribute === "function") {
      if (ref.targetIndex != null) btn.setAttribute("data-reply-target-idx", String(ref.targetIndex));
      if (ref.targetId) btn.setAttribute("data-reply-target-id", String(ref.targetId));
      btn.setAttribute("title", "Jump to referenced message: " + ref.preview);
      btn.setAttribute("aria-label", "Jump to message from " + (ref.sender || "user") + ": " + ref.preview);
    }

    var arrow = _buildArrowSvg(doc);
    btn.appendChild(arrow);

    var labelEl = doc.createElement("span");
    labelEl.className = "wd-reply-sender";
    labelEl.textContent = ref.sender || "Replying to";
    btn.appendChild(labelEl);

    var quoteEl = doc.createElement("span");
    quoteEl.className = "wd-reply-preview";
    quoteEl.textContent = ref.preview;
    btn.appendChild(quoteEl);

    if (typeof btn.addEventListener === "function") {
      btn.addEventListener("click", function (ev) {
        if (ev && typeof ev.preventDefault === "function") ev.preventDefault();
        jumpToReplyTarget(o.threadInner, ref.targetIndex, ref.targetId);
      });
    }
    return btn;
  }

  function stampMsgId(bubbleEl, item) {
    if (!bubbleEl || typeof bubbleEl.setAttribute !== "function") return;
    var mid = getMessageId(item);
    if (mid) bubbleEl.setAttribute("data-msg-id", mid);
  }

  function attachReplyIndicator(bubbleEl, item, msgIdx, threadItems, threadInner, doc) {
    if (!bubbleEl) return null;
    stampMsgId(bubbleEl, item);
    var ref = extractReplyRef(item, msgIdx, threadItems);
    if (!ref) return null;
    var ind = buildReplyIndicatorEl(ref, { doc: doc, threadInner: threadInner });
    if (!ind) return null;
    if (typeof bubbleEl.insertBefore === "function" && bubbleEl.firstChild) {
      bubbleEl.insertBefore(ind, bubbleEl.firstChild);
    } else if (typeof bubbleEl.prepend === "function") {
      bubbleEl.prepend(ind);
    } else if (typeof bubbleEl.appendChild === "function") {
      bubbleEl.appendChild(ind);
    }
    if (bubbleEl.classList && typeof bubbleEl.classList.add === "function") {
      bubbleEl.classList.add("has-reply-indicator");
    }
    return ind;
  }

  var api = {
    MAX_PREVIEW_LEN: MAX_PREVIEW_LEN,
    truncatePreview: truncatePreview,
    getMessageId: getMessageId,
    extractReplyRef: extractReplyRef,
    jumpToReplyTarget: jumpToReplyTarget,
    buildReplyIndicatorEl: buildReplyIndicatorEl,
    stampMsgId: stampMsgId,
    attachReplyIndicator: attachReplyIndicator
  };

  if (typeof window !== "undefined") {
    window.WolfeDenReplyIndicators = api;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
})();
