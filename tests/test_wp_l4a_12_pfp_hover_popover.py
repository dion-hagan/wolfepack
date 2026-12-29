"""Focused tests for wp-l4a.12: enlarged Alpha PFP hover/focus role popover.

Bead wp-l4a.12 (Initiative wp-l4a, Bridge brg_cb0e6e8962): hovering or focusing
an Alpha portrait opens a side-by-side popover card with an enlarged (~104px)
portrait beside the agent's ROLE/PERSONA description — never the image-
generation prompt — clamped inside the viewport on desktop, tablet, and phone.

Covers:
  * getSelfDescription prefers persona_prompt / role description fields, falls
    back to deriveFallbackDescription, and NEVER returns meta.prompt /
    avatar_prompt even when both are populated.
  * Persona text cleaning: markdown headings stripped, whitespace collapsed,
    wrapping quotes removed, ~240-char cap with ellipsis.
  * Live showTooltip renders .aspfp-tooltip-media (enlarged .aspfp-tooltip-img
    when a live avatar exists, .aspfp-tooltip-fallback emoji/monogram when not)
    beside .aspfp-tooltip-content (head + @handle + optional badge + body).
  * A stale data-aspfp-desc attribute holding an image prompt is ignored.
  * Unsafe avatar srcs (javascript:, data:text/html) never render an <img>.
  * renderAvatarTooltipHtml keeps its (handle, description) signature, escapes
    everything via esc(), and includes the media column in both branches.
  * Viewport clamping, horizontal AND vertical, at right/bottom/top edges for
    desktop, tablet, and narrow-mobile widths, plus degenerate tip sizes.
  * Keyboard focusin/focusout, Escape, and mouseleave dismissal; role=tooltip
    and aria-hidden a11y contract.
  * CSS contract: flex side-by-side card, theme tokens only, 104px media
    column, 84px under 520px, line-clamped body.
"""

from __future__ import annotations

import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_wp_l4a_4_alpha_self_pfp_ui import (  # noqa: E402
    MODULE_CSS,
    MODULE_JS,
    _make_fake_dom_preamble,
    _run_node,
    _strip_css_comments,
)

MODULE_REQUIRE = "const mod = require(" + repr(str(MODULE_JS)) + ");\n"


class RoleDescriptionTests(unittest.TestCase):
    """getSelfDescription: role/persona text only, never the image prompt."""

    def test_persona_preferred_and_image_prompt_never_surfaced(self):
        script = _make_fake_dom_preamble() + MODULE_REQUIRE + r"""
const assert = require("assert");

(async function () {
  const doc = makeFakeDocument();
  const IMAGE_PROMPT = "COMFY PORTRAIT PROMPT: owl, golden hour, 85mm — MUST NEVER SHOW";
  const fakeFetch = function (url) {
    if (url === "/api/alphas/wolfe/avatar?meta=1") {
      return Promise.resolve(makeJsonResp(200, {
        ok: true,
        handle: "wolfe",
        meta: { handle: "wolfe", prompt: IMAGE_PROMPT, generated_at: "2026-12-28T00:00:00Z" },
      }));
    }
    return Promise.resolve(makeJsonResp(404, { ok: false }));
  };

  mod.reset();
  mod.init({
    doc: doc,
    win: { innerWidth: 1280, innerHeight: 800 },
    fetchImpl: fakeFetch,
    config: { alpha_auto_pfp_enabled: true, style_words: [] },
    alphas: [
      { handle: "wolfe", name: "Wolfe", emoji: "🐺",
        persona_prompt: "# Lead Alpha\n\nWolfe  leads\tthe   pack\nand keeps the den warm." },
      { handle: "sara", name: "Sara", bio: "Vibe steward of the community." },
      { handle: "roly", name: "Roly", role: "Beta Lead" },
      { handle: "torin", name: "Torin", traits: ["calm", "strategic"], pack_id: "night-pack",
        avatar_prompt: "IMAGE PROMPT ON RECORD: owl portrait" },
      { handle: "juniper", name: "Juniper" },
    ],
    skipFetch: true,
  });

  // persona_prompt wins; markdown headings stripped, whitespace collapsed.
  assert.strictEqual(mod.getSelfDescription("wolfe"),
    "Lead Alpha Wolfe leads the pack and keeps the den warm.");
  // bio / role fields feed the rich-description chain.
  assert.strictEqual(mod.getSelfDescription("sara"), "Vibe steward of the community.");
  assert.strictEqual(mod.getSelfDescription("roly"), "Beta Lead");

  // Even with meta.prompt AND avatar_prompt populated, the image-generation
  // prompt must never become the description (wp-l4a.12).
  const probe = doc.createElement("span");
  probe.className = "epfp-avatar";
  probe.setAttribute("data-epfp-handle", "wolfe");
  doc.body.appendChild(probe);
  mod.applyLiveAvatars(doc);
  await flushPromises();
  assert.strictEqual(mod.getSelfDescription("wolfe"),
    "Lead Alpha Wolfe leads the pack and keeps the den warm.",
    "persona_prompt must outrank meta.prompt");
  assert(!mod.getSelfDescription("wolfe").includes("MUST NEVER SHOW"));
  const torinDesc = mod.getSelfDescription("torin");
  assert.strictEqual(torinDesc, "pack: night-pack · traits: calm, strategic");
  assert(!torinDesc.includes("IMAGE PROMPT ON RECORD"), "avatar_prompt must never surface");

  // Generic fallback for bare or unknown records.
  assert.strictEqual(mod.getSelfDescription("juniper"), "WolfePack Alpha");
  assert.strictEqual(mod.getSelfDescription("nobody_here"), "WolfePack Alpha");
  assert.strictEqual(mod.getSelfDescription(""), "");
  assert.strictEqual(mod.getSelfDescription("  "), "");
  mod.reset();
})().catch(function (err) { console.error(err); process.exit(1); });
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_truncation_heading_quote_and_blank_cleaning(self):
        script = _make_fake_dom_preamble() + MODULE_REQUIRE + r"""
const assert = require("assert");

(async function () {
  const doc = makeFakeDocument();
  mod.reset();
  mod.init({
    doc: doc,
    win: { innerWidth: 1280, innerHeight: 800 },
    fetchImpl: function () { return Promise.resolve(makeJsonResp(404, { ok: false })); },
    config: { alpha_auto_pfp_enabled: false, style_words: [] },
    alphas: [
      { handle: "maxwell", name: "Maxwell",
        persona_prompt: "word ".repeat(60).concat("tail-end-should-not-fit") },
      { handle: "quoteyp", name: "Quoteyp", persona_prompt: '"Crisp \"quoted\" summary."' },
      { handle: "heads", name: "Heads", persona_prompt: "# Title\n## Sub\nbody text" },
      { handle: "blanky", name: "Blanky", persona_prompt: "   \n\t  " },
    ],
    skipFetch: true,
  });

  // ~240-char cap with a word-boundary ellipsis.
  const long = mod.getSelfDescription("maxwell");
  assert(long.length <= 241, "desc too long: " + long.length);
  assert(long.endsWith("…"), "long desc must end with an ellipsis");
  assert(!long.includes("tail-end-should-not-fit"), "truncated tail must be cut");

  // Wrapping straight quotes removed, inner quotes kept.
  assert.strictEqual(mod.getSelfDescription("quoteyp"), 'Crisp "quoted" summary.');
  // Markdown heading markers stripped per line, whitespace collapsed.
  assert.strictEqual(mod.getSelfDescription("heads"), "Title Sub body text");
  // A whitespace-only persona falls through to the generic fallback.
  assert.strictEqual(mod.getSelfDescription("blanky"), "WolfePack Alpha");
  mod.reset();
})().catch(function (err) { console.error(err); process.exit(1); });
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class PopoverLayoutTests(unittest.TestCase):
    """Live side-by-side popover: enlarged portrait, role text, safe srcs."""

    def test_live_popover_side_by_side_with_avatar(self):
        script = _make_fake_dom_preamble() + MODULE_REQUIRE + r"""
const assert = require("assert");

(async function () {
  const doc = makeFakeDocument();
  const IMAGE_PROMPT = "PORTRAIT PROMPT SENTINEL: neon fox, 85mm";
  const fakeFetch = function (url) {
    if (url === "/api/alphas/wolfe/avatar?meta=1") {
      return Promise.resolve(makeJsonResp(200, {
        ok: true,
        handle: "wolfe",
        meta: { handle: "wolfe", prompt: IMAGE_PROMPT, generated_at: "2026-12-28T00:00:00Z" },
      }));
    }
    return Promise.resolve(makeJsonResp(404, { ok: false }));
  };

  mod.reset();
  mod.init({
    doc: doc,
    win: { innerWidth: 1280, innerHeight: 800 },
    fetchImpl: fakeFetch,
    config: { alpha_auto_pfp_enabled: true, style_words: [] },
    alphas: [
      { handle: "wolfe", name: "Wolfe", emoji: "🐺", persona_prompt: "Pack lead. Keeps the den warm." },
      { handle: "ember", name: "Ember Vale", role: "beta", persona_prompt: "Warm parchment ops lead." },
      { handle: "leadbot", name: "Leadbot", role: "lead", persona_prompt: "Lead the den." },
    ],
    skipFetch: true,
  });

  const wolfeNode = doc.createElement("span");
  wolfeNode.className = "epfp-avatar";
  wolfeNode.setAttribute("data-epfp-handle", "wolfe");
  wolfeNode.textContent = "🐺";
  doc.body.appendChild(wolfeNode);
  const emberNode = doc.createElement("span");
  emberNode.className = "council-avatar";
  emberNode.setAttribute("data-alpha-handle", "ember");
  emberNode.textContent = "EV";
  doc.body.appendChild(emberNode);
  const leadbotNode = doc.createElement("span");
  leadbotNode.className = "council-avatar";
  leadbotNode.setAttribute("data-alpha-handle", "leadbot");
  leadbotNode.textContent = "L";
  doc.body.appendChild(leadbotNode);

  mod.applyLiveAvatars(doc);
  await flushPromises();
  mod.applyLiveAvatars(doc);

  // --- wolfe: live avatar -> enlarged <img> portrait in the media column ---
  doc.dispatchEvent({ type: "mouseenter", target: wolfeNode });
  const tip = doc.getElementById("aspfpTooltip");
  assert(tip && tip.classList.contains("is-open"), "tooltip must open on hover");
  assert.strictEqual(tip.getAttribute("role"), "tooltip");
  assert.strictEqual(tip.getAttribute("aria-hidden"), "false");
  assert(tip.childNodes.length >= 2, "popover needs two columns");
  assert(tip.childNodes[0].classList.contains("aspfp-tooltip-media"), "media column renders first");
  assert(tip.childNodes[1].classList.contains("aspfp-tooltip-content"), "content column renders second");
  const img = tip.querySelector(".aspfp-tooltip-img");
  assert(img, "enlarged portrait <img> when a live avatar exists");
  assert(img.getAttribute("src").startsWith("/api/alphas/wolfe/avatar"));
  assert.strictEqual(img.getAttribute("alt"), "Wolfe portrait");
  assert.strictEqual(img.getAttribute("width"), "104");
  assert.strictEqual(img.getAttribute("height"), "104");
  assert.strictEqual(img.getAttribute("loading"), "eager");
  assert.strictEqual(img.getAttribute("decoding"), "async");
  const content = tip.querySelector(".aspfp-tooltip-content");
  assert(content);
  assert(content.querySelector(".aspfp-tooltip-head"), "head column present");
  assert.strictEqual(content.querySelector(".aspfp-tooltip-handle").textContent, "@wolfe");
  assert.strictEqual(content.querySelector(".aspfp-tooltip-body").textContent,
    "Pack lead. Keeps the den warm.");
  assert(!tip.textContent.includes("PORTRAIT PROMPT SENTINEL"),
    "the image-generation prompt must never render in the popover");
  assert(!tip.textContent.includes("<img"), "user text must never become markup");
  assert.strictEqual(content.querySelector(".aspfp-tooltip-badge"), null,
    "no badge when the record has no role/tier");

  // --- img onerror -> clean swap to the emoji fallback ---
  img.dispatchEvent({ type: "error" });
  assert.strictEqual(tip.querySelector(".aspfp-tooltip-img"), null, "broken img removed");
  const fb = tip.querySelector(".aspfp-tooltip-fallback");
  assert(fb, "fallback glyph appears after an image error");
  assert.strictEqual(fb.textContent, "🐺");

  // --- a stale data-aspfp-desc holding an image prompt is ignored ---
  wolfeNode.setAttribute("data-aspfp-desc", "STALE IMAGE PROMPT FROM OLD BUILD");
  doc.dispatchEvent({ type: "keydown", key: "Escape" });
  doc.dispatchEvent({ type: "mouseenter", target: wolfeNode });
  assert.strictEqual(tip.querySelector(".aspfp-tooltip-body").textContent,
    "Pack lead. Keeps the den warm.");
  assert(!tip.textContent.includes("STALE IMAGE PROMPT"),
    "stale attribute prompt must not leak into the popover");
  assert(tip.querySelector(".aspfp-tooltip-img"), "avatar still shown after re-hover");

  // --- ember: no avatar -> monogram initials; badge when non-redundant ---
  doc.dispatchEvent({ type: "keydown", key: "Escape" });
  doc.dispatchEvent({ type: "mouseenter", target: emberNode });
  assert.strictEqual(tip.querySelector(".aspfp-tooltip-img"), null);
  assert.strictEqual(tip.querySelector(".aspfp-tooltip-fallback").textContent, "EV");
  const content2 = tip.querySelector(".aspfp-tooltip-content");
  assert.strictEqual(content2.querySelector(".aspfp-tooltip-badge").textContent, "beta");
  assert.strictEqual(content2.querySelector(".aspfp-tooltip-body").textContent,
    "Warm parchment ops lead.");

  // --- leadbot: badge suppressed when the description already says the role ---
  doc.dispatchEvent({ type: "keydown", key: "Escape" });
  doc.dispatchEvent({ type: "mouseenter", target: leadbotNode });
  assert.strictEqual(tip.querySelector(".aspfp-tooltip-fallback").textContent, "L");
  assert.strictEqual(tip.querySelector(".aspfp-tooltip-badge"), null,
    "redundant role badge must be suppressed");
  assert.strictEqual(tip.querySelector(".aspfp-tooltip-body").textContent, "Lead the den.");
  mod.reset();
})().catch(function (err) { console.error(err); process.exit(1); });
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_unsafe_avatar_src_never_renders_img(self):
        script = _make_fake_dom_preamble() + MODULE_REQUIRE + r"""
const assert = require("assert");

(async function () {
  const doc = makeFakeDocument();
  mod.reset();
  mod.init({
    doc: doc,
    win: { innerWidth: 1280, innerHeight: 800 },
    fetchImpl: function () { return Promise.resolve(makeJsonResp(404, { ok: false })); },
    config: { alpha_auto_pfp_enabled: true, style_words: [] },
    alphas: [
      { handle: "danger", name: "Danger", emoji: "💀", avatar_url: "javascript:alert(1)" },
      { handle: "datauri", name: "Data Uri", avatar_url: "data:text/html;base64,PHNjcmlwdD4=" },
      { handle: "staticbob", name: "Static Bob", avatar_url: "/static/avatars/bob.webp" },
      { handle: "remotebob", name: "Remote Bob", avatar_url: "https://media.example.test/bob.webp" },
    ],
    skipFetch: true,
  });

  function avatarNode(handle) {
    const n = doc.createElement("span");
    n.className = "epfp-avatar";
    n.setAttribute("data-epfp-handle", handle);
    doc.body.appendChild(n);
    return n;
  }
  const dangerNode = avatarNode("danger");
  const dataNode = avatarNode("datauri");
  const staticNode = avatarNode("staticbob");
  const remoteNode = avatarNode("remotebob");
  mod.applyLiveAvatars(doc);
  await flushPromises();

  // javascript: and data:text/html srcs are rejected -> emoji/monogram fallback.
  doc.dispatchEvent({ type: "mouseenter", target: dangerNode });
  const tip = doc.getElementById("aspfpTooltip");
  assert.strictEqual(tip.querySelector(".aspfp-tooltip-img"), null,
    "javascript: avatar src must never render an <img>");
  assert.strictEqual(tip.querySelector(".aspfp-tooltip-fallback").textContent, "💀");
  assert(!tip.textContent.includes("javascript:"));
  const dangerHtml = mod.renderAvatarTooltipHtml("danger");
  assert(!dangerHtml.includes("<img"), "string renderer must not emit an img for unsafe src");
  assert(!dangerHtml.includes("javascript:"));

  doc.dispatchEvent({ type: "keydown", key: "Escape" });
  doc.dispatchEvent({ type: "mouseenter", target: dataNode });
  assert.strictEqual(tip.querySelector(".aspfp-tooltip-img"), null,
    "data: avatar src must never render an <img>");
  assert.strictEqual(tip.querySelector(".aspfp-tooltip-fallback").textContent, "DU");
  const dataHtml = mod.renderAvatarTooltipHtml("datauri");
  assert(!dataHtml.includes("<img"));
  assert(!dataHtml.includes("data:text/html"));

  // Root-relative and http(s) srcs are safe and render.
  doc.dispatchEvent({ type: "keydown", key: "Escape" });
  doc.dispatchEvent({ type: "mouseenter", target: staticNode });
  const staticImg = tip.querySelector(".aspfp-tooltip-img");
  assert(staticImg, "root-relative avatar src renders");
  assert.strictEqual(staticImg.getAttribute("src"), "/static/avatars/bob.webp");

  doc.dispatchEvent({ type: "keydown", key: "Escape" });
  doc.dispatchEvent({ type: "mouseenter", target: remoteNode });
  const remoteImg = tip.querySelector(".aspfp-tooltip-img");
  assert(remoteImg, "http(s) avatar src renders");
  assert.strictEqual(remoteImg.getAttribute("src"), "https://media.example.test/bob.webp");
  mod.reset();
})().catch(function (err) { console.error(err); process.exit(1); });
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_string_renderer_escaping_and_media_column(self):
        script = _make_fake_dom_preamble() + MODULE_REQUIRE + r"""
const assert = require("assert");

(async function () {
  const doc = makeFakeDocument();
  const IMAGE_PROMPT = "STRING RENDERER PROMPT SENTINEL";
  const fakeFetch = function (url) {
    if (url === "/api/alphas/wolfe/avatar?meta=1") {
      return Promise.resolve(makeJsonResp(200, {
        ok: true,
        handle: "wolfe",
        meta: { handle: "wolfe", prompt: IMAGE_PROMPT, generated_at: "2026-12-28T00:00:00Z" },
      }));
    }
    return Promise.resolve(makeJsonResp(404, { ok: false }));
  };

  mod.reset();
  mod.init({
    doc: doc,
    win: { innerWidth: 1280, innerHeight: 800 },
    fetchImpl: fakeFetch,
    config: { alpha_auto_pfp_enabled: true, style_words: [] },
    alphas: [{ handle: "wolfe", name: "Wolfe", emoji: "🐺", persona_prompt: "Pack lead." }],
    skipFetch: true,
  });

  // Backwards-compatible (handle, description) signature; everything escaped.
  const payload = '<img src=x onerror="alert(1)"> & "quoted" \'s\'';
  const html = mod.renderAvatarTooltipHtml("wolfe", payload);
  assert(!html.includes("<img"), "tooltip HTML must escape tags");
  assert(html.includes("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;"));
  assert(html.includes("&amp;"));
  assert(html.includes("&quot;quoted&quot;"));
  assert(html.includes("&#39;s&#39;"));
  assert(html.includes('<div class="aspfp-tooltip-media">'), "media column present");
  assert(html.includes('<div class="aspfp-tooltip-content">'), "content column present");
  assert(html.includes('>Wolfe<span class="aspfp-tooltip-handle">@wolfe</span>'),
    "head shows the display name beside the @handle");

  // With no explicit description, the body comes from getSelfDescription.
  const htmlDefault = mod.renderAvatarTooltipHtml("wolfe");
  assert(htmlDefault.includes('<div class="aspfp-tooltip-body">Pack lead.</div>'),
    "default description comes from getSelfDescription");
  assert(htmlDefault.includes("🐺"), "fallback glyph renders in the media column");

  // An invalid handle can never smuggle markup through either.
  const evil = mod.renderAvatarTooltipHtml('<script>alert(1)</script>', "safe desc");
  assert(!evil.includes("<script"));
  assert(evil.includes(">Alpha</div>"), "handle falls back to the generic display name");
  assert(evil.includes("safe desc"));

  // With a live avatar the string renderer switches to the <img> branch.
  const probe = doc.createElement("span");
  probe.className = "epfp-avatar";
  probe.setAttribute("data-epfp-handle", "wolfe");
  doc.body.appendChild(probe);
  mod.applyLiveAvatars(doc);
  await flushPromises();
  const withImg = mod.renderAvatarTooltipHtml("wolfe");
  assert(withImg.includes('<img class="aspfp-tooltip-img"'), "img branch when avatar ready");
  assert(withImg.includes('src="/api/alphas/wolfe/avatar'));
  assert(withImg.includes('alt="Wolfe portrait"'));
  assert(withImg.includes('width="104"'));
  assert(withImg.includes("onerror="), "string renderer keeps an onerror fallback swap");
  assert(!withImg.includes("STRING RENDERER PROMPT SENTINEL"), "meta.prompt never rendered");
  mod.reset();
})().catch(function (err) { console.error(err); process.exit(1); });
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class PopoverViewportClampTests(unittest.TestCase):
    """The ~380px popover must stay on screen at every edge and width."""

    def test_clamps_desktop_tablet_and_mobile_edges(self):
        script = _make_fake_dom_preamble() + MODULE_REQUIRE + r"""
const assert = require("assert");

(async function () {
  const doc = makeFakeDocument();

  function px(v) { return parseInt(String(v), 10); }

  function makeTip(w, h) {
    const tip = doc.createElement("div");
    tip.setAttribute("id", "aspfpTooltip");
    tip.className = "aspfp-tooltip";
    tip.setAttribute("role", "tooltip");
    tip.setAttribute("aria-hidden", "true");
    if (w) tip.offsetWidth = w;
    if (h) tip.offsetHeight = h;
    doc.body.appendChild(tip);
    return tip;
  }

  function setRect(el, t, l, b) {
    el.getBoundingClientRect = function () {
      return { top: t, left: l, bottom: b, right: l + 32, width: 32, height: b - t };
    };
  }

  function runCase(win, tipW, tipH, t, l, b, expLeft, expTop, msg, noRect) {
    mod.reset();
    mod.init({
      doc: doc,
      win: win,
      fetchImpl: function () { return Promise.resolve(makeJsonResp(404, { ok: false })); },
      config: { alpha_auto_pfp_enabled: true, style_words: [] },
      alphas: [{ handle: "clampy", name: "Clampy", emoji: "🐺" }],
      skipFetch: true,
    });
    const tip = makeTip(tipW, tipH);
    if (noRect) tip.getBoundingClientRect = undefined;
    const node = doc.createElement("span");
    node.className = "epfp-avatar";
    node.setAttribute("data-epfp-handle", "clampy");
    node.setAttribute("data-aspfp-handle", "clampy");
    node.setAttribute("data-aspfp-desc", "role description");
    doc.body.appendChild(node);
    setRect(node, t, l, b);
    doc.dispatchEvent({ type: "mouseenter", target: node });
    const left = px(tip.style.left);
    const top = px(tip.style.top);
    assert.strictEqual(left, expLeft, msg + ": left (vw=" + (win.innerWidth || "?") + ")");
    assert.strictEqual(top, expTop, msg + ": top (vh=" + (win.innerHeight || "?") + ")");
    assert(left >= 8 && top >= 8, msg + ": popover must stay inside the pad");
  }

  // (a) Desktop, target near the right edge: horizontal clamp to vw - pad - tipW.
  runCase({ innerWidth: 1280, innerHeight: 800 }, 340, 140, 28, 1000, 60, 932, 68, "desktop right edge");
  // (b) Desktop, target near the bottom: flip above the target.
  runCase({ innerWidth: 1280, innerHeight: 800 }, 340, 140, 700, 100, 740, 100, 552, "desktop bottom flip");
  // (c) iPhone-width: both axes clamp; vertical flips above.
  runCase({ innerWidth: 390, innerHeight: 700 }, 340, 200, 600, 350, 640, 42, 392, "mobile corner");
  // (d) Degenerate: popover bigger than the viewport in both axes.
  runCase({ innerWidth: 300, innerHeight: 500 }, 400, 900, 100, 50, 140, 8, 8, "degenerate oversized");
  // (e) Target at the very top with a short viewport: flipped-above also clips.
  runCase({ innerWidth: 1280, innerHeight: 160 }, 340, 140, 0, 40, 32, 40, 8, "top edge short viewport");
  // (f) No offsetWidth/Height: rect fallback (32px) still positions sanely.
  runCase({ innerWidth: 1280 }, 0, 0, 20, 40, 52, 40, 60, "rect fallback");
  // (g) No layout metrics at all: 340x132 defaults keep it on screen.
  runCase({ innerWidth: 1280, innerHeight: 800 }, 0, 0, 28, 1000, 60, 932, 68, "default metrics", true);
  mod.reset();
})().catch(function (err) { console.error(err); process.exit(1); });
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class PopoverA11yTests(unittest.TestCase):
    """Keyboard and pointer dismissal plus the role=tooltip contract."""

    def test_focusin_focusout_escape_and_mouseleave(self):
        script = _make_fake_dom_preamble() + MODULE_REQUIRE + r"""
const assert = require("assert");

(async function () {
  const doc = makeFakeDocument();
  mod.reset();
  mod.init({
    doc: doc,
    win: { innerWidth: 1280, innerHeight: 800 },
    fetchImpl: function (url) {
      if (url === "/api/alphas/wolfe/avatar?meta=1") {
        return Promise.resolve(makeJsonResp(200, {
          ok: true, handle: "wolfe",
          meta: { handle: "wolfe", prompt: "A PROMPT", generated_at: "2026-12-28" },
        }));
      }
      return Promise.resolve(makeJsonResp(404, { ok: false }));
    },
    config: { alpha_auto_pfp_enabled: true, style_words: [] },
    alphas: [{ handle: "wolfe", name: "Wolfe", emoji: "🐺", persona_prompt: "Pack lead." }],
    skipFetch: true,
  });

  const node = doc.createElement("span");
  node.className = "epfp-avatar";
  node.setAttribute("data-epfp-handle", "wolfe");
  node.textContent = "🐺";
  doc.body.appendChild(node);
  mod.applyLiveAvatars(doc);
  await flushPromises();
  mod.applyLiveAvatars(doc);

  // Keyboard focus opens the same popover a hover does.
  doc.dispatchEvent({ type: "focusin", target: node });
  const tip = doc.getElementById("aspfpTooltip");
  assert(tip, "tooltip element must exist after focusin");
  assert(tip.classList.contains("is-open"), "focusin must open the popover");
  assert.strictEqual(tip.getAttribute("role"), "tooltip");
  assert.strictEqual(tip.getAttribute("aria-hidden"), "false");
  assert(tip.querySelector(".aspfp-tooltip-img"), "focused popover shows the portrait");
  assert(tip.textContent.includes("Pack lead."));

  // focusout closes it.
  doc.dispatchEvent({ type: "focusout", target: node });
  assert(!tip.classList.contains("is-open"), "focusout must close the popover");
  assert.strictEqual(tip.getAttribute("aria-hidden"), "true");

  // Escape closes it.
  doc.dispatchEvent({ type: "focusin", target: node });
  assert(tip.classList.contains("is-open"));
  doc.dispatchEvent({ type: "keydown", key: "Escape" });
  assert(!tip.classList.contains("is-open"), "Escape must close the popover");

  // mouseleave on the hovered avatar closes it.
  doc.dispatchEvent({ type: "mouseenter", target: node });
  assert(tip.classList.contains("is-open"));
  doc.dispatchEvent({ type: "mouseleave", target: node });
  assert(!tip.classList.contains("is-open"), "mouseleave must close the popover");

  // Hovering a non-avatar node never opens it.
  const plain = doc.createElement("div");
  doc.body.appendChild(plain);
  doc.dispatchEvent({ type: "mouseenter", target: plain });
  assert(!tip.classList.contains("is-open"), "non-avatar hover must not open the popover");
  mod.reset();
})().catch(function (err) { console.error(err); process.exit(1); });
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class PopoverCssContractTests(unittest.TestCase):
    """The popover card is a theme-token-only flex side-by-side layout."""

    def setUp(self):
        self.css = _strip_css_comments(MODULE_CSS.read_text(encoding="utf-8"))

    def _block(self, selector):
        m = re.search(re.escape(selector) + r"\s*\{([^{}]*)\}", self.css)
        self.assertIsNotNone(m, "missing CSS rule: " + selector)
        return m.group(1)

    def test_side_by_side_flex_card(self):
        block = self._block(".aspfp-tooltip")
        self.assertIn("display: flex", block)
        self.assertIn("align-items: flex-start", block)
        self.assertIn("gap: 14px", block)
        self.assertIn("width: max-content", block)
        self.assertIn("max-width: min(380px, calc(100vw - 24px))", block)
        self.assertIn("var(--elevated)", block)
        self.assertIn("var(--border-strong)", block)

    def test_media_column_and_img(self):
        media = self._block(".aspfp-tooltip-media")
        self.assertIn("flex: 0 0 104px", media)
        self.assertIn("width: 104px", media)
        self.assertIn("height: 104px", media)
        self.assertIn("border-radius: 14px", media)
        self.assertIn("overflow: hidden", media)
        self.assertIn("var(--border)", media)
        self.assertIn("var(--surface-2)", media)
        img = self._block(".aspfp-tooltip-img")
        self.assertIn("width: 100%", img)
        self.assertIn("height: 100%", img)
        self.assertIn("object-fit: cover", img)

    def test_fallback_content_and_clamped_body(self):
        fallback = self._block(".aspfp-tooltip-fallback")
        self.assertIn("var(--surface-2)", fallback)
        content = self._block(".aspfp-tooltip-content")
        self.assertIn("min-width: 0", content)
        body = self._block(".aspfp-tooltip-body")
        self.assertIn("overflow-wrap: anywhere", body)
        self.assertIn("-webkit-line-clamp: 6", body)
        self.assertIn("overflow: hidden", body)
        self.assertIn("var(--muted)", body)

    def test_mobile_media_query_tightens_portrait(self):
        self.assertIn("@media (max-width: 520px)", self.css)
        self.assertIn("@media (max-width: 640px)", self.css, "existing tablet query must remain")
        m = re.search(r"@media \(max-width: 520px\)\s*\{(.*)\}\s*$", self.css, re.DOTALL)
        self.assertIsNotNone(m, "520px block should close the file")
        block = m.group(1)
        self.assertIn("84px", block)
        self.assertIn("gap: 10px", block)
        self.assertIn("max-width: calc(100vw - 20px)", block)

    def test_tooltip_rules_have_no_hardcoded_colors(self):
        blocks = re.findall(r"\.aspfp-tooltip[\w.-]*\s*\{([^{}]*)\}", self.css)
        self.assertTrue(blocks, "tooltip rules found")
        for block in blocks:
            self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", block), "hex color: " + block)
            self.assertIsNone(re.search(r"\brgba?\s*\(", block, re.I), "rgb color: " + block)
            self.assertIsNone(re.search(r"\bhsla?\s*\(", block, re.I), "hsl color: " + block)
            self.assertNotIn("http://", block)
            self.assertNotIn("https://", block)


class PopoverJsContractTests(unittest.TestCase):
    """Static guards: the description path can never read image-prompt fields."""

    def test_get_self_description_never_reads_prompt_fields(self):
        js = MODULE_JS.read_text(encoding="utf-8")
        m = re.search(r"function getSelfDescription\(handle\) \{(.*?)\n  \}", js, re.DOTALL)
        self.assertIsNotNone(m, "getSelfDescription not found")
        body = m.group(1)
        self.assertNotIn("meta.prompt", body)
        self.assertNotIn("avatar_prompt", body)
        self.assertNotIn("_metaCache", body)
        self.assertIn("persona_prompt", body)
        self.assertIn("deriveFallbackDescription", body)

    def test_show_tooltip_uses_role_description_source(self):
        js = MODULE_JS.read_text(encoding="utf-8")
        m = re.search(r"function showTooltip\(target\) \{(.*?)\n  \}", js, re.DOTALL)
        self.assertIsNotNone(m, "showTooltip not found")
        body = re.sub(r"//[^\n]*", "", m.group(1))  # strip line comments
        self.assertIn("getSelfDescription", body)
        self.assertNotIn("data-aspfp-desc", body,
            "showTooltip must not trust a possibly-stale description attribute")

    def test_popover_classes_present_and_file_clean(self):
        js = MODULE_JS.read_text(encoding="utf-8")
        css = MODULE_CSS.read_text(encoding="utf-8")
        for token in ("aspfp-tooltip-media", "aspfp-tooltip-img", "aspfp-tooltip-fallback",
                      "aspfp-tooltip-content", "aspfp-tooltip-head", "aspfp-tooltip-handle",
                      "aspfp-tooltip-body"):
            self.assertIn(token, js, "JS missing " + token)
            self.assertIn(token, css, "CSS missing " + token)
        for path in (MODULE_JS, MODULE_CSS, pathlib.Path(__file__).resolve()):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM found in " + str(path))
            self.assertNotIn(b"\r\n", raw, "CRLF found in " + str(path))


if __name__ == "__main__":
    unittest.main()