"""Hermetic regression tests for Bead wp-9sh (Bridge brg_ab2214f0a1).

The thread-header profile picture (``.header-left .epfp-header-avatar``) either
failed to load or was wiped every time the header re-synced. Two writers share
that one button:

* ``js/emoji-pfp-picker.js`` ``syncHeaderAvatar()`` owns its class, its emoji /
  initial text and its ``data-epfp-*`` wiring, and re-runs on every header
  re-sync (session poll, thread switch, streaming update).
* ``js/alpha-self-pfp.js`` (wp-l4a.4) injects the generated
  ``<img class="aspfp-img">`` portrait into it and marks the host
  ``has-aspfp-img``.

``syncHeaderAvatar()`` used to assign ``btn.className`` and ``btn.textContent``
unconditionally. On an existing button that both stripped ``has-aspfp-img``
(so the CSS un-zeroed a transparent glyph over a still-present ``<img>``) and
destroyed the ``<img>`` outright, while the observer only watched ``childList``
for newly *added* nodes — so nothing put the portrait back. Switching threads
kept the previous Alpha's face.

Covers:
1. Static contracts: both modules keep their public wiring, the picker carries
   the same-target overlay guard, and the observer watches the attributes that
   decide which portrait belongs on which host.
2. Live Playwright E2E against the hermetic WolfeDen server
   (``tests._isolation`` sandbox, real ``emoji-pfp-picker.js`` +
   ``alpha-self-pfp.js`` loaded from ``index.html``, real WebP bytes served from
   the avatar cache) proving:
   - the header renders a *complete* portrait (``complete && naturalWidth > 0``)
     for an Alpha that has one;
   - repeated ``syncHeaderAvatar()`` re-syncs for the same thread leave that
     ``<img>`` byte-identical — same node, same handle marker, still complete —
     with ``has-aspfp-img`` intact and the glyph not resurrected over it;
   - switching to a second Alpha retargets the header to *its* portrait;
   - switching to an Alpha whose portrait 404s and never loading leaves zero
     ``<img>`` on the header, no ``has-aspfp-img``, and a visible
     emoji/initial fallback — never a broken image.
"""

from __future__ import annotations

import base64
import json
import pathlib
import sys
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, launch_chromium_hermetic  # noqa: E402

install_test_sandbox()

from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

PICKER_JS = WOLFEDEN_DIR / "js" / "emoji-pfp-picker.js"
ASPFP_JS = WOLFEDEN_DIR / "js" / "alpha-self-pfp.js"
INDEX_HTML = WOLFEDEN_DIR / "index.html"

# Two 48x48 WebPs, encoded once by Chromium itself (canvas.toDataURL('image/webp'))
# so the fixture needs no new dependency and no binary file in the repo. Each
# carries a distinct flat colour plus a head/torso glyph, so a "did the header
# actually change portrait?" assertion compares real bytes.
WOLFE_WEBP_B64 = (
    "UklGRgQDAABXRUJQVlA4WAoAAAAgAAAALwAALwAASUNDUMgBAAAAAAHIAAAAAAQwAABtbnRyUkdC"
    "IFhZWiAH4AABAAEAAAAAAABhY3NwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAQAA9tYAAQAA"
    "AADTLQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAlk"
    "ZXNjAAAA8AAAACRyWFlaAAABFAAAABRnWFlaAAABKAAAABRiWFlaAAABPAAAABR3dHB0AAABUAAA"
    "ABRyVFJDAAABZAAAAChnVFJDAAABZAAAAChiVFJDAAABZAAAAChjcHJ0AAABjAAAADxtbHVjAAAA"
    "AAAAAAEAAAAMZW5VUwAAAAgAAAAcAHMAUgBHAEJYWVogAAAAAAAAb6IAADj1AAADkFhZWiAAAAAA"
    "AABimQAAt4UAABjaWFlaIAAAAAAAACSgAAAPhAAAts9YWVogAAAAAAAA9tYAAQAAAADTLXBhcmEA"
    "AAAAAAQAAAACZmYAAPKnAAANWQAAE9AAAApbAAAAAAAAAABtbHVjAAAAAAAAAAEAAAAMZW5VUwAA"
    "ACAAAAAcAEcAbwBvAGcAbABlACAASQBuAGMALgAgADIAMAAxADZWUDggFgEAABAJAJ0BKjAAMAA+"
    "tVKeS6ckoqGquqqo4BaJZgDBFUFZnm8LGgA21fP0ef/fPBEbboAzhBvv8wNsnyD8+7DULNTahE4D"
    "5akjQWUy15Ia0lTQ8AD+68i+pBAs7T8P+Ic9DnoczGeLbI5Mr/McjM/J5yamvGgjjkzTj1MnjvUs"
    "AahMueJTWEUrx0+/ng9z/DDMcUiwX+ZHxRiQyut/82RVc5NGiv20v/8W83/5eBCxiDAv2Ovj5lR4"
    "3wqos1rSgSNJHO6X/Xuc/ATfPuCckh1eYTgxEZECG2s1G1rdbUPJF3VhK7lqWuD8fpkYSRMP/8QE"
    "3/6CASY+gxojzift2edAzdD69vgNrArFTd8Bvvt4i5rLtolkNAAA"
)
NEON_WEBP_B64 = (
    "UklGRvwCAABXRUJQVlA4WAoAAAAgAAAALwAALwAASUNDUMgBAAAAAAHIAAAAAAQwAABtbnRyUkdC"
    "IFhZWiAH4AABAAEAAAAAAABhY3NwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAQAA9tYAAQAA"
    "AADTLQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAlk"
    "ZXNjAAAA8AAAACRyWFlaAAABFAAAABRnWFlaAAABKAAAABRiWFlaAAABPAAAABR3dHB0AAABUAAA"
    "ABRyVFJDAAABZAAAAChnVFJDAAABZAAAAChiVFJDAAABZAAAAChjcHJ0AAABjAAAADxtbHVjAAAA"
    "AAAAAAEAAAAMZW5VUwAAAAgAAAAcAHMAUgBHAEJYWVogAAAAAAAAb6IAADj1AAADkFhZWiAAAAAA"
    "AABimQAAt4UAABjaWFlaIAAAAAAAACSgAAAPhAAAts9YWVogAAAAAAAA9tYAAQAAAADTLXBhcmEA"
    "AAAAAAQAAAACZmYAAPKnAAANWQAAE9AAAApbAAAAAAAAAABtbHVjAAAAAAAAAAEAAAAMZW5VUwAA"
    "ACAAAAAcAEcAbwBvAGcAbABlACAASQBuAGMALgAgADIAMAAxADZWUDggDgEAALAIAJ0BKjAAMAA+"
    "tVadTKckoqIqtVqo4BaJZgDCBY29q7nOAYX/6AP/HfOxEbpnHy64nuailMR+wyFZLX8IQG4db8JQ"
    "bxAftIa0lTQ8AAD+ysRGDh0TKbl8UL8L77e/zNH9lv5/eH6J4UzXwfRE52D89SdTZSKWn3RoK+cP"
    "3YbOwarv3rKffz5k6GXaLARsYuRPnssHmFxpqcKBU/cY/+UJ//QGDpeFCHpNwLopmBKJIep2aO1R"
    "qJ4aPxFE8D6C73dheA99Q363HdQUpYhVcb3nCQUi8uoAfAApvguizfunP1D6bv/rJR+5dX1su54I"
    "iRiWY9/vcSluadT4DKLJBeBn1L72kBHcCZ/xf31AAA=="
)

# Alphas the header will be pointed at. ``wolfe`` and ``neon`` both get a
# portrait; ``cinder`` deliberately gets none, so its 404 drives the fallback
# path the same way a real missing avatar would.
WOLFE_META = {"id": "thr-wolfe", "display_title": "Wolfe", "alpha_handle": "wolfe"}
NEON_META = {"id": "thr-neon", "display_title": "Neon", "alpha_handle": "neon"}
CINDER_META = {"id": "thr-cinder", "display_title": "Cinder", "alpha_handle": "cinder"}

ALPHAS = [
    {"handle": "wolfe", "name": "Wolfe", "emoji": "\U0001f43a", "persona_prompt": "Pack Alpha."},
    {"handle": "neon", "name": "Neon", "emoji": "\U0001f98a", "persona_prompt": "Beta lead."},
    {"handle": "cinder", "name": "Cinder", "emoji": "\U0001f525", "persona_prompt": "Pup builder."},
]


# ---------------------------------------------------------------------------
# Live page driver. Everything below runs against the real index.html with both
# real scripts wired in; the picker and the overlay are driven through their
# public APIs only.
#
# The header lives in a probe-owned `#wp9shHeader`, built to index.html's exact
# markup, rather than the app's own `#threadHeader`. `syncHeaderAvatar()` is
# addressed by element and the picker's other header entry point
# (`refreshAll()`) looks `#threadHeader` up by id, so the app's own 15-second
# session poll would otherwise retarget the button mid-assertion — which is the
# real app's behaviour, but not what these four cases are about. The ported
# `syncHeaderAvatar()` / `refreshAll()` / overlay calls are byte-for-byte the
# ones index.html makes.
# ---------------------------------------------------------------------------

INSTALL_HEADER_JS = r"""(cfg) => {
  let header = document.getElementById('wp9shHeader');
  if (!header) {
    header = document.createElement('div');
    header.id = 'wp9shHeader';
    header.className = 'thread-header';
    header.style.display = 'flex';
    header.innerHTML = '<div class="header-left"><h2 id="hdrTitle"></h2></div>';
    document.body.appendChild(header);
  }
  const title = header.querySelector('#hdrTitle');

  // Both modules reach app state through their init({ getState }) hook.
  window.__wp9shState = { alphas: cfg.alphas, activeMeta: cfg.meta, sessions: [] };
  if (!window.__wp9shPickerInit) {
    window.WolfeDenEmojiPfp.init({ getState: () => window.__wp9shState });
    window.__wp9shPickerInit = true;
  }
  if (!window.__wp9shSelfPfpInit) {
    window.WolfeDenAlphaSelfPfp.init({
      getState: () => window.__wp9shState,
      config: { alpha_auto_pfp_enabled: true },
    });
    window.__wp9shSelfPfpInit = true;
  }

  // Fresh header button, exactly as renderThread() would leave it.
  const left = header.querySelector('.header-left');
  const old = left.querySelector('.epfp-header-avatar');
  if (old && old.parentNode) old.parentNode.removeChild(old);
  title.textContent = cfg.meta.display_title;

  window.WolfeDenEmojiPfp.syncHeaderAvatar(header, cfg.meta, cfg.alphas);
  return { ok: true };
}"""

# The ported header re-sync: exactly what index.html's renderThread() and its
# state-render sweep do.
RESYNC_JS = r"""(cfg) => {
  window.__wp9shState.activeMeta = cfg.meta;
  window.__wp9shState.alphas = cfg.alphas;
  const header = document.getElementById('wp9shHeader');
  window.WolfeDenEmojiPfp.syncHeaderAvatar(header, cfg.meta, cfg.alphas);
  window.WolfeDenEmojiPfp.refreshAll();
  return { ok: true };
}"""

# Identity markers, applied only once a portrait has settled. Step 2 then proves
# the *same* node survived the re-syncs rather than "some <img> is present".
STAMP_JS = r"""(tag) => {
  const header = document.getElementById('wp9shHeader');
  const btn = header.querySelector('.epfp-header-avatar');
  if (!btn) return { ok: false };
  btn.setAttribute('data-wp9sh-btn', tag);
  const img = btn.querySelector('.aspfp-img');
  if (img) img.setAttribute('data-wp9sh-tag', tag);
  return { ok: true, img: !!img };
}"""

PROBE_JS = r"""() => {
  const header = document.getElementById('wp9shHeader');
  const btn = header ? header.querySelector('.epfp-header-avatar') : null;
  if (!btn) return { present: false };
  const img = btn.querySelector('.aspfp-img');
  const cs = getComputedStyle(btn);
  return {
    present: true,
    className: btn.className,
    hasOverlayClass: btn.classList.contains('has-aspfp-img'),
    text: (btn.textContent || '').trim(),
    handleAttr: btn.getAttribute('data-epfp-handle') || '',
    keyAttr: btn.getAttribute('data-epfp-key') || '',
    threadAttr: btn.getAttribute('data-epfp-thread') || '',
    buttonTag: btn.getAttribute('data-wp9sh-btn') || '',
    imgCount: btn.querySelectorAll('img').length,
    imgSrc: img ? (img.getAttribute('src') || '') : '',
    imgHandle: img ? (img.getAttribute('data-aspfp-img-handle') || '') : '',
    imgComplete: img ? img.complete : false,
    imgNaturalWidth: img ? img.naturalWidth : 0,
    imgTag: img ? (img.getAttribute('data-wp9sh-tag') || '') : '',
    fallbackAttr: btn.getAttribute('data-aspfp-fallback') || '',
    fontSize: parseFloat(cs.fontSize),
    color: cs.color,
  };
}"""


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestHeaderPfpSyncPlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """The header portrait survives re-syncs, follows thread switches, and 404s cleanly."""

    # -- fixture seeding ---------------------------------------------------

    def _seed_fixtures(self):  # noqa: D102 - see _HermeticE2EServerMixin
        super()._seed_fixtures()
        # Opt the generated-portrait overlay in, and drop two real WebPs plus
        # their metadata sidecars into the sandboxed avatar cache. No
        # `avatar_url` is handed to the page, so the overlay has to resolve its
        # portrait through the real `GET /api/alphas/<handle>/avatar` chain —
        # exactly as it does in production.
        from avatar_pipeline import (
            get_avatar_meta_path,
            get_avatar_path,
            get_avatars_dir,
            save_config,
        )

        get_avatars_dir().mkdir(parents=True, exist_ok=True)
        save_config({"alpha_auto_pfp_enabled": True})
        for handle, b64 in (("wolfe", WOLFE_WEBP_B64), ("neon", NEON_WEBP_B64)):
            get_avatar_path(handle).write_bytes(base64.b64decode(b64))
            get_avatar_meta_path(handle).write_text(
                json.dumps(
                    {
                        "handle": handle,
                        "provider": "local_comfyui",
                        "prompt": "hermetic fixture portrait",
                        "style_words": [],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        # Roster the header resolves handles against.
        self.alphas_path.write_text(
            json.dumps({"alphas": ALPHAS}, indent=2), encoding="utf-8"
        )

    # -- helpers -----------------------------------------------------------

    def _open(self, browser):
        context = browser.new_context(viewport={"width": 1360, "height": 860})
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_selector("#threadInner", state="attached", timeout=20000)
        return context, page, errors

    def _install(self, page, meta, tag):
        out = page.evaluate(INSTALL_HEADER_JS, {"alphas": ALPHAS, "meta": meta})
        self.assertIsNone(out.get("error"), f"install failed: {out.get('error')}")
        self._resync(page, meta, tag)
        self._stamp(page, tag)

    def _resync(self, page, meta, _tag=None):
        page.evaluate(RESYNC_JS, {"alphas": ALPHAS, "meta": meta})

    def _stamp(self, page, tag):
        page.evaluate(STAMP_JS, tag)

    def _probe(self, page):
        return page.evaluate(PROBE_JS)

    def _wait_portrait(self, page, handle) -> None:
        """Block until `#wp9shHeader` shows a decoded portrait for *handle*."""
        page.wait_for_function(
            "(handle) => { const b = document.getElementById('wp9shHeader');"
            " const i = b && b.querySelector('.epfp-header-avatar .aspfp-img');"
            " return !!(i && i.complete && i.naturalWidth > 0"
            " && i.getAttribute('data-aspfp-img-handle') === handle); }",
            arg=handle,
            timeout=15000,
        )

    # -- tests -------------------------------------------------------------

    def test_header_portrait_survives_resync_and_follows_thread_switch(self) -> None:
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                context, page, errors = self._open(browser)
                try:
                    self._install(page, WOLFE_META, "wolfe")

                    # 1. The header renders a complete portrait for Wolfe.
                    self._wait_portrait(page, "wolfe")
                    self._stamp(page, "wolfe")
                    first = self._probe(page)
                    self.assertTrue(first["present"], "header avatar button missing")
                    self.assertTrue(first["hasOverlayClass"], "has-aspfp-img missing after first render")
                    self.assertEqual(first["imgHandle"], "wolfe", f"wrong portrait handle: {first['imgHandle']}")
                    self.assertTrue(first["imgComplete"], "portrait did not finish loading")
                    self.assertGreater(first["imgNaturalWidth"], 0, "portrait decoded to zero width")
                    self.assertEqual(first["handleAttr"], "wolfe")
                    self.assertEqual(first["keyAttr"], "handle:wolfe")
                    self.assertEqual(first["threadAttr"], "thr-wolfe")
                    self.assertEqual(first["imgTag"], "wolfe", "resync tag was not stamped on the portrait")
                    # The glyph stays in the DOM as the fallback (that is what
                    # `data-aspfp-fallback` restores when the portrait drops);
                    # the overlay hides it by zeroing the font-size, not by
                    # removing the text node.
                    self.assertEqual(first["fontSize"], 0.0, "overlay must zero the hidden glyph")
                    self.assertEqual(first["fallbackAttr"], "\U0001f43a",
                                     f"glyph not stashed for restore: {first['fallbackAttr']!r}")

                    # 2. Repeated re-syncs for the SAME thread keep the very same
                    #    <img> node: no wipe, no recreated element, no flash.
                    for _n in range(6):
                        self._resync(page, WOLFE_META, "wolfe")
                    page.wait_for_timeout(200)
                    steady = self._probe(page)
                    self.assertTrue(steady["hasOverlayClass"], "re-sync stripped has-aspfp-img")
                    self.assertEqual(steady["imgCount"], 1, "re-sync duplicated or dropped the portrait <img>")
                    self.assertEqual(steady["imgTag"], "wolfe",
                                     "re-sync replaced the portrait node instead of preserving it")
                    self.assertEqual(steady["buttonTag"], "wolfe",
                                     "re-sync replaced the header button or reset its target")
                    self.assertEqual(steady["imgHandle"], "wolfe")
                    self.assertTrue(steady["imgComplete"] and steady["imgNaturalWidth"] > 0,
                                    "portrait stopped rendering after re-syncs")
                    self.assertEqual(steady["fallbackAttr"], "\U0001f43a",
                                     "re-sync discarded the stashed fallback glyph")
                    self.assertEqual(steady["fontSize"], 0.0,
                                     "re-sync un-zeroed the glyph font-size under the portrait")

                    # 3. Switching threads retargets the header to Neon's portrait.
                    self._install(page, NEON_META, "neon")
                    self._wait_portrait(page, "neon")
                    self._stamp(page, "neon")
                    switched = self._probe(page)
                    self.assertEqual(switched["handleAttr"], "neon")
                    self.assertEqual(switched["keyAttr"], "handle:neon")
                    self.assertEqual(switched["threadAttr"], "thr-neon")
                    self.assertEqual(switched["imgHandle"], "neon",
                                     "header still shows the previous Alpha's portrait")
                    self.assertNotEqual(switched["imgTag"], "wolfe",
                                        "portrait node was not rebuilt for the new thread")
                    self.assertTrue(switched["hasOverlayClass"])

                    # 4. An Alpha with a 404 portrait falls back to the glyph,
                    #    leaving zero <img> behind — never a broken image.
                    self._install(page, CINDER_META, "cinder")
                    page.wait_for_timeout(600)
                    fallback = self._probe(page)
                    self.assertTrue(fallback["present"], "header button disappeared on fallback")
                    self.assertEqual(fallback["imgCount"], 0,
                                     f"broken <img> left on the header: {fallback['imgSrc']}")
                    self.assertFalse(fallback["hasOverlayClass"],
                                     "has-aspfp-img left on a host with no portrait")
                    self.assertNotEqual(fallback["text"], "",
                                        "fallback glyph is invisible (blank slot)")
                    self.assertGreater(fallback["fontSize"], 0,
                                       f"glyph font-size still zeroed: {fallback['fontSize']}")
                    self.assertEqual(fallback["handleAttr"], "cinder")

                    self.assertEqual(errors, [], f"pageerrors: {errors}")
                finally:
                    context.close()
            finally:
                browser.close()

    def test_switch_from_portrait_alpha_to_alpha_without_portrait_falls_back(self) -> None:
        """A stale portrait must not survive onto a target that has none (wp-9sh)."""
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                context, page, errors = self._open(browser)
                try:
                    self._install(page, WOLFE_META, "wolfe")
                    self._wait_portrait(page, "wolfe")
                    self._stamp(page, "wolfe")
                    # Retarget the SAME button (no teardown) to an Alpha with no
                    # portrait: the header must drop Wolfe's face immediately.
                    self._resync(page, CINDER_META)
                    page.wait_for_timeout(600)
                    out = self._probe(page)
                    self.assertEqual(out["imgHandle"], "",
                                     "previous Alpha's portrait survived the retarget")
                    self.assertEqual(out["imgCount"], 0, "stale <img> left on a portraitless target")
                    self.assertFalse(out["hasOverlayClass"])
                    self.assertGreater(out["fontSize"], 0, "fallback glyph invisible")
                    self.assertNotEqual(out["text"], "")
                    self.assertEqual(errors, [], f"pageerrors: {errors}")
                finally:
                    context.close()
            finally:
                browser.close()


# ---------------------------------------------------------------------------
# Static contracts (no browser needed).
# ---------------------------------------------------------------------------


class TestHeaderPfpSyncStaticContracts(unittest.TestCase):
    def _read(self, path: pathlib.Path) -> str:
        return path.read_text(encoding="utf-8")

    def test_files_are_lf_utf8_without_bom(self) -> None:
        for path in (PICKER_JS, ASPFP_JS):
            with self.subTest(path=path.name):
                raw = path.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM in {path.name}")
                self.assertNotIn(b"\r\n", raw, f"CRLF in {path.name}")
                raw.decode("utf-8")

    def test_picker_preserves_and_clears_the_overlay(self) -> None:
        src = self._read(PICKER_JS)
        for needle in (
            "function syncHeaderAvatar",
            "function isNodeShowingPortrait",
            "function nodeKeepsOverlay",
            "function clearNodeOverlay",
            "function notifyLiveAvatars",
            'const OVERLAY_IMG_SELECTOR = ".aspfp-img, .aspfp-user-img"',
            '"has-aspfp-img"',
            "WolfeDenAlphaSelfPfp",
            "syncHeaderAvatar: syncHeaderAvatar",
        ):
            self.assertIn(needle, src, f"missing from emoji-pfp-picker.js: {needle}")

    def test_picker_never_text_content_wipes_an_kept_overlay(self) -> None:
        src = self._read(PICKER_JS)
        body = src.split("function syncHeaderAvatar", 1)[1].split("\n  function enhanceTeamDenAvatars", 1)[0]
        # The destructive pair must sit behind the keepOverlay guard.
        self.assertIn("if (!keepOverlay) {", body, "no keepOverlay guard in syncHeaderAvatar")
        self.assertIn("btn.textContent = emoji || initialLetter(", body)
        # The class rewrite must re-assert the overlay marker.
        self.assertIn('(keepOverlay ? " has-aspfp-img" : "")', body,
                      "class rewrite drops has-aspfp-img on an existing portrait")

    def test_refresh_all_sweep_skips_portrait_hosts(self) -> None:
        """The app-wide sweep is the second writer that used to wipe the header."""
        src = self._read(PICKER_JS)
        body = src.split("function refreshAll", 1)[1].split("function closePicker", 1)[0]
        self.assertIn(
            "if (isNodeShowingPortrait(node)) continue;", body,
            "refreshAll() still rewrites textContent over a live portrait",
        )

    def test_self_pfp_observer_watches_target_attributes(self) -> None:
        src = self._read(ASPFP_JS)
        for needle in (
            "attributeFilter",
            '"data-epfp-handle"',
            '"data-epfp-key"',
            '"data-epfp-thread"',
            "function isAvatarHost",
            "function stripOverlay",
            "function restoreOverlayFallback",
            "function stashOverlayFallback",
            "function overlayHandleMismatch",
        ):
            self.assertIn(needle, src, f"missing from alpha-self-pfp.js: {needle}")

    def test_self_pfp_error_handler_restores_the_fallback(self) -> None:
        src = self._read(ASPFP_JS)
        # The two avatar-host <img> handlers are the ones that also clear
        # `has-aspfp-img`; the settings-card and tooltip previews are not avatar
        # hosts and have their own fallbacks. Each host handler must additionally
        # restore the glyph the CSS zeroed, or the slot renders blank.
        handlers = [
            block.split("});", 1)[0]
            for block in src.split('addEventListener("error", function () {')[1:]
        ]
        host_handlers = [h for h in handlers if 'classList.remove("has-aspfp-img")' in h]
        self.assertEqual(len(host_handlers), 2,
                         "expected the Alpha-host and Human-host onerror handlers")
        for i, handler in enumerate(host_handlers):
            self.assertIn(
                "restoreOverlayFallback(node);", handler,
                f"avatar-host onerror handler #{i + 1} drops the portrait without restoring the glyph",
            )
        # The two "no portrait available" branches must do the same.
        no_avatar = src.split("if (!hasAvailableAvatar(handle)) {", 1)
        self.assertEqual(len(no_avatar), 2, "hasAvailableAvatar guard missing")
        self.assertIn(
            "restoreOverlayFallback(node);", no_avatar[1].split("continue;", 1)[0],
            "no-avatar branch hides the glyph without restoring it",
        )
        self.assertIn(
            "restoreOverlayFallback(node);",
            src.split("if (!ready || !src) {", 1)[1].split("continue;", 1)[0],
            "Human no-avatar branch hides the glyph without restoring it",
        )

    def test_index_html_still_wires_both_scripts_and_the_header(self) -> None:
        html = self._read(INDEX_HTML)
        for landmark in (
            "/js/emoji-pfp-picker.js",
            "/js/alpha-self-pfp.js",
            'id="threadHeader"',
            'id="hdrTitle"',
            'class="header-left"',
            "WolfeDenEmojiPfp.syncHeaderAvatar",
        ):
            self.assertIn(landmark, html, f"missing landmark in index.html: {landmark}")


if __name__ == "__main__":
    unittest.main()
