"""Hermetic unit + Playwright (Dark & Light) suite for Bead wp-fat.14.

Verifies:
1. Auto-detected inline `[data-bead-ref]` tokens mount a compact 1-line
   collapsed chip bar by default with ZERO eager `/api/beads/*` fetches on
   thread load.
2. Thread-level latest-only deduplication: 3 consecutive assistant messages
   citing the same Bead mount ONLY 1 collapsed deck on the latest message
   (omitting older duplicate decks, and suppressing duplicate chips from
   partial older decks).
3. Hovering or clicking any older inline `[data-bead-ref]` — even in an older
   message whose deck was omitted or partially deduped — lazily expands &
   fetches the Bead preview cleanly (reusing wp-fat.5's `?view=preview` and
   60s client SWR cache).
4. Explicit `bead-cards` fences still mount expanded by default with
   `/api/beads/batch?view=preview` hydration, are never suppressed by
   latest-only dedupe, and provide a single-click Collapse / Expand toggle.
5. Full Dark & Light theme verification with zero page/console errors.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

from tests.test_perf_fat5_beads_swr_cockpit import (  # noqa: E402
    PLAYWRIGHT_AVAILABLE,
    _Fat5BeadsHarness,
    sync_playwright,
)

LIGHT_THEME_INIT_SCRIPT = (
    "document.addEventListener('DOMContentLoaded', () => {"
    " document.documentElement.setAttribute('data-theme', 'light');"
    " document.documentElement.classList.add('theme-light');"
    " if (document.body) document.body.classList.add('theme-light', 'light');"
    "});"
)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestFat14PlaywrightCollapsedChipBarAndDedupe(_Fat5BeadsHarness):
    def _run_theme_pass(self, theme: str) -> None:
        base_url = f"http://127.0.0.1:{self.port}"
        page_errors: list[str] = []
        console_errors: list[str] = []
        bead_requests: list[str] = []
        bead_responses: list[tuple[str, int]] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1360, "height": 900})
            if theme == "light":
                context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )
            page.on(
                "request",
                lambda req: bead_requests.append(req.url) if "/api/beads" in req.url else None,
            )
            page.on(
                "response",
                lambda resp: bead_responses.append((resp.url, resp.status))
                if "/api/beads" in resp.url
                else None,
            )

            try:
                with page.expect_response(
                    lambda r: r.url.endswith("/api/projects") and r.status == 200,
                    timeout=20000,
                ):
                    page.goto(base_url + "/", wait_until="domcontentloaded", timeout=30000)
                page.wait_for_selector("#threadInner", state="attached", timeout=15000)
                page.wait_for_timeout(200)
                bead_requests.clear()
                bead_responses.clear()

                # 1. Inject 3 consecutive assistant messages citing wp-fat.5
                #    (msg1 also cites wp-open-ready; msg2 & msg3 cite wp-fat.5 only).
                page.evaluate(
                    """() => {
                      const host = document.getElementById('threadInner');
                      host.innerHTML = '';

                      const mkMsg = (id, html) => {
                        const msg = document.createElement('div');
                        msg.className = 'msg-assistant';
                        msg.id = id;
                        const md = document.createElement('div');
                        md.className = 'md';
                        md.innerHTML = html;
                        msg.appendChild(md);
                        host.appendChild(msg);
                      };

                      mkMsg('fat14-m1',
                        'Earlier update on '
                        + '<span class="bead-ref" role="button" tabindex="0" data-bead-ref="wp-open-ready">wp-open-ready</span> '
                        + 'and <span class="bead-ref" role="button" tabindex="0" data-bead-ref="wp-fat.5">wp-fat.5</span>.');
                      mkMsg('fat14-m2',
                        'Second update citing <span class="bead-ref" role="button" tabindex="0" data-bead-ref="wp-fat.5">wp-fat.5</span>.');
                      mkMsg('fat14-m3',
                        'Latest status for <span class="bead-ref" role="button" tabindex="0" data-bead-ref="wp-fat.5">wp-fat.5</span>.');
                    }"""
                )

                # Wait for hydration frame + verify collapsed chip bars mounted.
                page.wait_for_selector("#fat14-m3 .bead-preview-deck.is-collapsed", state="attached", timeout=10000)
                page.wait_for_timeout(300)

                # Assert ZERO eager Bead fetches on thread load!
                self.assertEqual(
                    bead_requests,
                    [],
                    f"{theme}: expected 0 eager /api/beads fetches on inline thread load, got {bead_requests}",
                )

                # Assert thread-level latest-only dedupe:
                # - m3 has 1 collapsed deck with ONLY wp-fat.5
                # - m2 has 0 decks (omitted completely)
                # - m1 has 1 collapsed partial deck with ONLY wp-open-ready (wp-fat.5 deduped)
                dedupe_state = page.evaluate(
                    """() => {
                      const tabsOf = (id) => Array.from(
                        document.querySelectorAll('#' + id + ' [data-bead-deck-tab]')
                      ).map(el => el.getAttribute('data-bead-deck-tab'));
                      const deckOf = (id) => document.querySelector('#' + id + ' .bead-preview-deck');
                      const stageHidden = (id) => {
                        const s = document.querySelector('#' + id + ' .bead-deck-stage');
                        return s ? Boolean(s.hidden) : null;
                      };
                      return {
                        m1Tabs: tabsOf('fat14-m1'),
                        m2HasDeck: Boolean(deckOf('fat14-m2')),
                        m3Tabs: tabsOf('fat14-m3'),
                        m1Collapsed: Boolean(deckOf('fat14-m1')?.classList.contains('is-collapsed')),
                        m3Collapsed: Boolean(deckOf('fat14-m3')?.classList.contains('is-collapsed')),
                        m1StageHidden: stageHidden('fat14-m1'),
                        m3StageHidden: stageHidden('fat14-m3'),
                      };
                    }"""
                )
                self.assertEqual(dedupe_state["m1Tabs"], ["wp-open-ready"], dedupe_state)
                self.assertFalse(dedupe_state["m2HasDeck"], dedupe_state)
                self.assertEqual(dedupe_state["m3Tabs"], ["wp-fat.5"], dedupe_state)
                self.assertTrue(dedupe_state["m1Collapsed"], dedupe_state)
                self.assertTrue(dedupe_state["m3Collapsed"], dedupe_state)
                self.assertTrue(dedupe_state["m1StageHidden"], dedupe_state)
                self.assertTrue(dedupe_state["m3StageHidden"], dedupe_state)

                # 2. Pure 3-message single-bead check: 3 consecutive messages citing ONLY wp-fat
                #    mount strictly 1 collapsed deck (on the latest message) and 0 eager fetches.
                page.evaluate(
                    """() => {
                      const host = document.getElementById('threadInner');
                      for (const id of ['fat14-s1', 'fat14-s2', 'fat14-s3']) {
                        const msg = document.createElement('div');
                        msg.className = 'msg-assistant';
                        msg.id = id;
                        const md = document.createElement('div');
                        md.className = 'md';
                        md.innerHTML = 'Ref <span class="bead-ref" role="button" tabindex="0" data-bead-ref="wp-fat">wp-fat</span>.';
                        msg.appendChild(md);
                        host.appendChild(msg);
                      }
                    }"""
                )
                page.wait_for_selector("#fat14-s3 .bead-preview-deck.is-collapsed", state="attached", timeout=10000)
                page.wait_for_timeout(250)
                self.assertEqual(bead_requests, [], f"{theme}: expected 0 eager fetches after 3-msg append")
                single_counts = page.evaluate(
                    """() => ({
                      s1: document.querySelectorAll('#fat14-s1 .bead-preview-deck').length,
                      s2: document.querySelectorAll('#fat14-s2 .bead-preview-deck').length,
                      s3: document.querySelectorAll('#fat14-s3 .bead-preview-deck.is-collapsed').length,
                    })"""
                )
                self.assertEqual(single_counts, {"s1": 0, "s2": 0, "s3": 1}, single_counts)

                # 3. Hovering an older inline ref in m2 (whose deck was omitted!) lazily opens
                #    preview right under m2 and fetches GET /api/beads/wp-fat.5?view=preview.
                page.locator('#fat14-m2 [data-bead-ref="wp-fat.5"]').dispatch_event("pointerover")
                page.wait_for_function(
                    """() => {
                      const stage = document.querySelector('#fat14-m2 .bead-deck-stage');
                      return stage && !stage.hidden && stage.textContent.includes('Sub-second Beads-in-Chat');
                    }""",
                    timeout=15000,
                )
                self.assertTrue(
                    any("/api/beads/wp-fat.5" in u and "view=preview" in u for u in bead_requests),
                    f"{theme}: expected lazy ?view=preview fetch on hover, got {bead_requests}",
                )

                # Hovering out of m2 removes its transient hover-only deck cleanly.
                page.locator('#fat14-m2 [data-bead-ref="wp-fat.5"]').dispatch_event("pointerout")
                page.wait_for_function(
                    "() => !document.querySelector('#fat14-m2 .bead-preview-deck')",
                    timeout=5000,
                )

                # Clicking the older inline ref in m2 pins & expands it (served from 60s SWR cache -> 0 new calls!).
                count_before_click = len(bead_requests)
                page.locator('#fat14-m2 [data-bead-ref="wp-fat.5"]').click()
                page.wait_for_function(
                    """() => {
                      const deck = document.querySelector('#fat14-m2 .bead-preview-deck');
                      const stage = document.querySelector('#fat14-m2 .bead-deck-stage');
                      return deck && !deck.classList.contains('is-collapsed')
                        && stage && !stage.hidden
                        && stage.textContent.includes('Sub-second Beads-in-Chat');
                    }""",
                    timeout=5000,
                )
                self.assertEqual(
                    len(bead_requests),
                    count_before_click,
                    f"{theme}: expected SWR cache hit on click after hover, got {bead_requests[count_before_click:]}",
                )

                # Single-click Collapse toggle on m2 collapses cleanly.
                page.locator("#fat14-m2 [data-bead-deck-toggle]").click()
                page.wait_for_selector("#fat14-m2 .bead-preview-deck.is-collapsed", state="attached", timeout=5000)

                # 4. Hovering the deduped inline ref in m1 (which had a partial deck [wp-open-ready])
                #    lazily previews wp-fat.5, and hover-out restores [wp-open-ready] cleanly.
                page.locator('#fat14-m1 [data-bead-ref="wp-fat.5"]').dispatch_event("pointerover")
                page.wait_for_function(
                    """() => {
                      const stage = document.querySelector('#fat14-m1 .bead-deck-stage');
                      return stage && !stage.hidden && stage.textContent.includes('Sub-second Beads-in-Chat');
                    }""",
                    timeout=5000,
                )
                page.locator('#fat14-m1 [data-bead-ref="wp-fat.5"]').dispatch_event("pointerout")
                page.wait_for_function(
                    """() => {
                      const deck = document.querySelector('#fat14-m1 .bead-preview-deck');
                      const tabs = Array.from(document.querySelectorAll('#fat14-m1 [data-bead-deck-tab]'))
                        .map(el => el.getAttribute('data-bead-deck-tab'));
                      return deck && deck.classList.contains('is-collapsed')
                        && tabs.length === 1 && tabs[0] === 'wp-open-ready';
                    }""",
                    timeout=5000,
                )

                # 5. Explicit bead-cards fence renders expanded by default, batch-fetches, and toggles collapse.
                page.evaluate(
                    """() => {
                      const host = document.getElementById('threadInner');
                      const msg = document.createElement('div');
                      msg.className = 'msg-assistant';
                      msg.id = 'fat14-fence-msg';
                      const md = document.createElement('div');
                      md.className = 'md';
                      const meta = document.createElement('div');
                      meta.className = 'bead-cards-fence-meta';
                      meta.setAttribute('data-bead-cards-meta', '1');
                      meta.setAttribute('data-bead-cards-payload', JSON.stringify({
                        ok: true,
                        refs: ['wp-fat', 'wp-open-ready'],
                        hints: {},
                        selected: 'wp-fat',
                        title: 'Curated Milestone',
                      }));
                      md.appendChild(meta);
                      msg.appendChild(md);
                      host.appendChild(msg);
                    }"""
                )
                page.wait_for_function(
                    """() => {
                      const deck = document.querySelector('#fat14-fence-msg .bead-preview-deck');
                      const stage = document.querySelector('#fat14-fence-msg .bead-deck-stage');
                      return deck && !deck.classList.contains('is-collapsed')
                        && deck.getAttribute('data-bead-deck-source') === 'fence'
                        && stage && !stage.hidden
                        && stage.textContent.includes('System-Wide Performance Budget');
                    }""",
                    timeout=15000,
                )
                self.assertTrue(
                    any("/api/beads/batch" in u and "view=preview" in u for u in bead_requests),
                    f"{theme}: expected /api/beads/batch?view=preview for explicit fence, got {bead_requests}",
                )
                # Single-click collapse & re-expand on explicit fence.
                page.locator("#fat14-fence-msg [data-bead-deck-toggle]").click()
                page.wait_for_selector("#fat14-fence-msg .bead-preview-deck.is-collapsed", state="attached", timeout=5000)
                page.locator("#fat14-fence-msg [data-bead-deck-toggle]").click()
                page.wait_for_function(
                    """() => {
                      const deck = document.querySelector('#fat14-fence-msg .bead-preview-deck');
                      return deck && !deck.classList.contains('is-collapsed');
                    }""",
                    timeout=5000,
                )

                # 6. Real pointer move from collapsed chip onto preview stage keeps hover preview open,
                #    and moving pointer away collapses cleanly.
                chip_loc = page.locator('#fat14-m3 [data-bead-deck-tab="wp-fat.5"]')
                chip_box = chip_loc.bounding_box()
                self.assertIsNotNone(chip_box, f"{theme}: collapsed chip must have visible bounding box")
                page.mouse.move(chip_box["x"] + chip_box["width"] / 2, chip_box["y"] + chip_box["height"] / 2)
                page.wait_for_function(
                    """() => {
                      const deck = document.querySelector('#fat14-m3 .bead-preview-deck');
                      const stage = document.querySelector('#fat14-m3 .bead-deck-stage');
                      return deck && deck.classList.contains('is-hover-preview')
                        && stage && !stage.hidden
                        && stage.textContent.includes('Sub-second Beads-in-Chat');
                    }""",
                    timeout=5000,
                )
                stage_box = page.locator("#fat14-m3 .bead-deck-stage").bounding_box()
                self.assertIsNotNone(stage_box, f"{theme}: hover preview stage must be visible")
                page.mouse.move(stage_box["x"] + stage_box["width"] / 2, stage_box["y"] + 16)
                page.wait_for_timeout(120)
                still_open = page.evaluate(
                    "() => !document.querySelector('#fat14-m3 .bead-deck-stage').hidden"
                )
                self.assertTrue(still_open, f"{theme}: moving pointer from chip to stage must keep preview open")
                page.mouse.move(5, 5)
                page.wait_for_selector("#fat14-m3 .bead-preview-deck.is-collapsed", state="attached", timeout=5000)
            finally:
                browser.close()

        self.assertEqual(page_errors, [], f"{theme} page errors: {page_errors}")
        self.assertEqual(console_errors, [], f"{theme} console errors: {console_errors}")
        self.assertTrue(all(st == 200 for (_u, st) in bead_responses), f"{theme} non-200 responses: {bead_responses}")

    def test_collapsed_chip_bar_dedupe_and_lazy_preview_dark_and_light(self) -> None:
        self._run_theme_pass("dark")
        self._run_theme_pass("light")


if __name__ == "__main__":
    unittest.main()
