"""wp-bl9.4 — Pack Bar failover warning UI, extracted assets & living docs.

Hermetic tests (pure Python: no node, no server boot, no network):

1. Static asset serving — ``routes_static.serve_js`` / ``serve_css`` deliver
   the new module and stylesheet through stub handlers (traversal fenced).
2. ``index.html`` hook wiring — the 7 thin Monolith-Freeze hooks exist, the
   extracted module loads before the inline script, and every frozen function
   signature is preserved.
3. ``js/pack-failover-banner.js`` — IIFE contract, local-timezone-only
   formatting (Standing Rule #10), badge/banner copy, skip reasons, dismiss
   keys, and class usage covered by the new CSS.
4. ``docs/glossary.md`` / ``docs/faq.md`` — ``guide_content.py`` parses the
   updated docs cleanly: new terms and FAQ entry present, counts and slugs
   consistent, see_also references valid.
5. ``js/guide-app.js`` fallback parity + ``guide.html`` PAGE 6 additions.
"""
from __future__ import annotations

import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
sys.path.insert(0, str(WOLFEDEN_DIR))
sys.path.insert(0, str(ROOT))

import guide_content as guide_content_mod  # noqa: E402
import routes_static as routes_static_mod  # noqa: E402

INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
BANNER_JS = WOLFEDEN_DIR / "js" / "pack-failover-banner.js"
BANNER_CSS = WOLFEDEN_DIR / "css" / "pack-failover-banner.css"
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"
FAQ_MD = ROOT / "docs" / "faq.md"

NEW_GLOSSARY_SLUGS = ("auto-failover-recovery-hysteresis", "5h-vs-7d-quota-window")
NEW_FAQ_SLUG = "why-didnt-my-project-fail-over-when-auto-failover-is-on"


def _text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


GLOSSARY_TEXT = _text(GLOSSARY_MD)
FAQ_TEXT = _text(FAQ_MD)
INDEX_TEXT = _text(INDEX_HTML)
JS_TEXT = _text(BANNER_JS)
CSS_TEXT = _text(BANNER_CSS)

GLOSSARY_DATA = guide_content_mod.parse_glossary_md(GLOSSARY_TEXT)
FAQ_DATA = guide_content_mod.parse_faq_md(FAQ_TEXT)
LIVE_SLUGS = {t["slug"] for t in GLOSSARY_DATA["terms"]}
FAQ_SLUGS = {e["slug"] for e in FAQ_DATA["entries"]}


def _term(slug: str) -> dict:
    for t in GLOSSARY_DATA["terms"]:
        if t["slug"] == slug:
            return t
    raise AssertionError(f"glossary term missing: {slug}")


def _faq_entry(slug: str) -> dict:
    for e in FAQ_DATA["entries"]:
        if e["slug"] == slug:
            return e
    raise AssertionError(f"faq entry missing: {slug}")


def _guide_page6_slice() -> str:
    text = _text(GUIDE_HTML)
    marker = '<section class="guide-page" id="page-feature-packs-failover"'
    begin = text.index(marker)
    end = text.index("<section", begin + len(marker))
    return text[begin:end]


class _StubHandler:
    """Minimal handler double capturing routes_static ``_send``/``_json``."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.json: dict | None = None

    def _send(self, code, body, ctype, cache_control=None, extra_headers=None):
        self.sent.append({"code": code, "body": body, "ctype": ctype,
                          "cache_control": cache_control})

    def _json(self, code, payload):
        self.json = {"code": code, "payload": payload}


class _StubSrv:
    JS_DIR = str(WOLFEDEN_DIR / "js")
    CSS_DIR = str(WOLFEDEN_DIR / "css")


class TestStaticAssetServing(unittest.TestCase):
    """routes_static serves the new .js/.css assets without an allowlist."""

    def test_serve_js_delivers_banner_module(self):
        h, srv = _StubHandler(), _StubSrv()
        routes_static_mod.serve_js(h, "pack-failover-banner.js", srv)
        self.assertEqual(len(h.sent), 1)
        self.assertEqual(h.sent[0]["code"], 200)
        self.assertEqual(h.sent[0]["ctype"], "application/javascript; charset=utf-8")
        self.assertEqual(h.sent[0]["body"], BANNER_JS.read_bytes())

    def test_serve_css_delivers_banner_stylesheet(self):
        h, srv = _StubHandler(), _StubSrv()
        routes_static_mod.serve_css(h, "pack-failover-banner.css", srv)
        self.assertEqual(len(h.sent), 1)
        self.assertEqual(h.sent[0]["code"], 200)
        self.assertEqual(h.sent[0]["ctype"], "text/css; charset=utf-8")
        self.assertEqual(h.sent[0]["body"], BANNER_CSS.read_bytes())

    def test_serve_js_fences_traversal_and_unknown_files(self):
        srv = _StubSrv()
        for bad in ("..%2F..%2Fserver.py", "pack-failover-banner.js/..", "nope.js"):
            h = _StubHandler()
            routes_static_mod.serve_js(h, bad, srv)
            self.assertIsNotNone(h.json, bad)
            self.assertEqual(h.json["code"], 404, bad)
            self.assertEqual(h.sent, [], bad)

    def test_new_assets_are_lf_without_bom(self):
        for path in (BANNER_JS, BANNER_CSS):
            raw = path.read_bytes()
            self.assertNotIn(b"\r\n", raw, path.name)
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), path.name)
            raw.decode("utf-8")  # must not raise


class TestIndexHtmlHooks(unittest.TestCase):
    """The 7 thin hooks wire the extracted module into the frozen host."""

    def test_asset_tags_present_and_ordered(self):
        self.assertIn('<link rel="stylesheet" href="/css/pack-failover-banner.css">', INDEX_TEXT)
        self.assertIn('<script src="/js/pack-failover-banner.js"></script>', INDEX_TEXT)
        link_at = INDEX_TEXT.index('/css/pack-failover-banner.css')
        script_at = INDEX_TEXT.index('/js/pack-failover-banner.js')
        packbar_at = INDEX_TEXT.index("function renderProjectPackBar()")
        self.assertLess(link_at, script_at)
        self.assertLess(script_at, packbar_at)

    def test_frozen_function_signatures_preserved(self):
        for sig in ("function renderProjectPackBar() {",
                    "function wireProjectPackBarEvents() {",
                    "function renderProjectFailoverBanner() {",
                    "function wireProjectFailoverBannerEvents() {"):
            self.assertIn(sig, INDEX_TEXT, sig)

    def test_pack_bar_badge_hook(self):
        self.assertIn("window.PackFailoverBanner.buildPackBarWarningBadge(activeProj, esc)", INDEX_TEXT)
        self.assertIn("'<div class=\"proj-policy-group\">' + foWarnBadge + autoWakeBtn + policyControls + mergeBtn",
                      INDEX_TEXT)

    def test_pack_bar_switch_mode_handler(self):
        self.assertIn('[data-switch-failover-mode]', INDEX_TEXT)
        self.assertGreaterEqual(INDEX_TEXT.count('{ mode: "failover", auto_failover: true }'), 2)

    def test_banner_diagnostic_delegation_hook(self):
        self.assertIn("window.PackFailoverBanner.renderDiagnosticBanner(banner, activeProj, state, esc)",
                      INDEX_TEXT)

    def test_multi_pack_banner_window_meta_hook(self):
        self.assertIn("window.PackFailoverBanner.buildWindowMetaHtml(fo, esc)", INDEX_TEXT)

    def test_banner_diagnostic_cta_handlers(self):
        self.assertIn('[data-proj-failover-add-pack]', INDEX_TEXT)
        self.assertIn('[data-proj-failover-switch-mode]', INDEX_TEXT)
        # The CTA handler reuses the existing modal/patch helpers.
        self.assertIn("openAddPackModal(p)", INDEX_TEXT)

    def test_host_keeps_existing_failover_flow(self):
        # The multi-pack arm -> confirm -> audit-ok path must survive untouched.
        for marker in ('data-proj-failover-step="arm"', 'data-proj-failover-step="confirm"',
                       'data-proj-failover-clear-notice', '"/api/projects/" + encodeURIComponent(activeProj.id) + "/failover"'):
            self.assertIn(marker, INDEX_TEXT, marker)


class TestBannerJsModule(unittest.TestCase):
    """pack-failover-banner.js contract (IIFE, exports, TZ rule, copy)."""

    def test_iife_strict_and_window_export(self):
        self.assertIn('(function (global) {', JS_TEXT)
        self.assertIn('"use strict"', JS_TEXT)
        self.assertIn("})(window);", JS_TEXT)
        self.assertIn("global.PackFailoverBanner = {", JS_TEXT)
        for fn in ("formatResetTimeLocal", "buildWindowMetaHtml",
                   "buildPackBarWarningBadge", "renderDiagnosticBanner", "renderBanner"):
            self.assertIn(fn + ":", JS_TEXT, fn)

    def test_local_timezone_only_never_hardcoded(self):
        # Standing Rule #10: browser-local formatting; never a fixed zone.
        self.assertIn("Intl.DateTimeFormat(undefined", JS_TEXT)
        self.assertIn('timeZoneName: "short"', JS_TEXT)
        self.assertNotRegex(JS_TEXT, r"timeZone\s*:\s*['\"]")
        self.assertNotIn("America/", JS_TEXT)
        self.assertNotIn("Pacific/", JS_TEXT)
        self.assertNotIn("Europe/", JS_TEXT)

    def test_window_labels(self):
        for label in ("5h burst cap", "7d weekly cap", "Spend guard", "Manual exhaust"):
            self.assertIn(label, JS_TEXT, label)
        for key in ("five_hour", "seven_day", "spend_guard", "manual"):
            self.assertIn(key + ":", JS_TEXT, key)

    def test_pack_bar_badge_copy_and_actions(self):
        self.assertIn("Auto-Failover inert (1 pack)", JS_TEXT)
        self.assertIn("Auto-Failover inert (Single mode)", JS_TEXT)
        self.assertIn("Primary pack exhausted", JS_TEXT)
        self.assertIn("+ Add Pack", JS_TEXT)
        self.assertIn("Switch to Failover", JS_TEXT)
        self.assertIn('data-open-add-pack="1"', JS_TEXT)
        self.assertIn('data-switch-failover-mode="1"', JS_TEXT)
        self.assertIn("single_pack_no_standby", JS_TEXT)
        self.assertIn("policy_mode_single", JS_TEXT)

    def test_diagnostic_banner_contract(self):
        for badge in ("Single-Pack Exhausted", "Failover Misconfigured", "No Healthy Standby"):
            self.assertIn(badge, JS_TEXT, badge)
        self.assertIn('":diag:"', JS_TEXT)
        self.assertIn("failoverDismissedKeys", JS_TEXT)
        self.assertIn("pfb-danger", JS_TEXT)
        self.assertIn("pfb-warn", JS_TEXT)
        self.assertIn("data-proj-failover-add-pack", JS_TEXT)
        self.assertIn("data-proj-failover-switch-mode", JS_TEXT)
        self.assertIn("data-proj-failover-dismiss", JS_TEXT)
        # Gating: only when there is no standby and the status asks for it.
        self.assertIn("fo.next_pack_id", JS_TEXT)
        self.assertIn("fo.show_banner || fo.config_warning", JS_TEXT)
        self.assertIn("Emergency standby", JS_TEXT)
        self.assertIn("98%", JS_TEXT)

    def test_js_classes_are_styled(self):
        js_classes = set()
        for m in re.finditer(r'class="([^"]+)"', JS_TEXT):
            js_classes.update(m.group(1).split())
        css_classes = set(re.findall(r"\.([A-Za-z][A-Za-z0-9_-]*)", CSS_TEXT))
        host_classes = {"pfb-body", "pfb-badge", "pfb-target", "pfb-actions",
                        "btn-send", "btn-ghost", "proj-failover-banner"}
        unstyled = js_classes - host_classes
        self.assertTrue(unstyled, "expected new classes in the JS module")
        for cls in unstyled:
            self.assertIn(cls, css_classes, f"{cls} missing from pack-failover-banner.css")


class TestBannerCss(unittest.TestCase):
    """Stylesheet is theme-safe: variables only, no hardcoded colors."""

    def test_theme_variables_used(self):
        for var in ("--warn", "--danger", "--surface", "--muted", "--border"):
            self.assertIn(f"var({var})", CSS_TEXT, var)

    def test_no_hardcoded_rgba(self):
        self.assertNotIn("rgba(", CSS_TEXT)
        self.assertIn("color-mix(in srgb, var(", CSS_TEXT)

    def test_required_selectors(self):
        for sel in (".proj-fo-warn-badge", ".proj-failover-banner.pfb-warn",
                    ".proj-failover-banner.pfb-danger", ".pfb-window-pill",
                    ".pfb-emergency-pill"):
            self.assertIn(sel, CSS_TEXT, sel)


class TestGlossaryDocs(unittest.TestCase):
    """guide_content.py parses the updated glossary with zero errors."""

    def test_parses_cleanly_with_new_terms(self):
        self.assertFalse(GLOSSARY_DATA.get("missing"))
        self.assertIn("pack-failover", LIVE_SLUGS)
        for slug in NEW_GLOSSARY_SLUGS:
            self.assertIn(slug, LIVE_SLUGS, slug)

    def test_counts_and_uniqueness(self):
        headings = len(re.findall(r"(?m)^### ", GLOSSARY_TEXT))
        self.assertEqual(len(GLOSSARY_DATA["terms"]), headings)
        self.assertEqual(len(LIVE_SLUGS), headings)
        self.assertGreaterEqual(len(GLOSSARY_DATA["categories"]), 5)

    def test_pack_failover_entry_expanded(self):
        pf = _term("pack-failover")
        self.assertEqual(pf.get("aliases"), ["Automatic Failover"])
        det = pf["details"]
        self.assertIn("reactive", det["plain_english"])
        self.assertIn("#ops-pulse", det["plain_english"])
        self.assertIn("5h burst / 7d weekly", det["plain_english"])
        self.assertIn("Pack Bar warning badge", det["why_it_matters"])
        self.assertIn("+ Add Pack", det["why_it_matters"])
        self.assertIn("Emergency standby", det["rule_of_thumb"])
        self.assertIn("98%", det["rule_of_thumb"])
        self.assertIn("threshold - 15%", det["rule_of_thumb"])
        self.assertIn("Auto-Failover Recovery Hysteresis", det["dont_confuse_with"])
        self.assertIn("5h vs 7d Quota Window", det["dont_confuse_with"])

    def test_hysteresis_entry(self):
        h = _term("auto-failover-recovery-hysteresis")
        self.assertEqual(h["category"], "Spend, Quotas & Safety")
        self.assertIn("threshold - 15%", h["details"]["plain_english"])
        self.assertIn("quota_exhausted", h["details"]["rule_of_thumb"])
        self.assertIn("spend_guard_breach", h["details"]["rule_of_thumb"])

    def test_quota_window_entry(self):
        w = _term("5h-vs-7d-quota-window")
        self.assertEqual(w["category"], "Spend, Quotas & Safety")
        pe = w["details"]["plain_english"]
        self.assertIn("5h burst cap", pe)
        self.assertIn("7d weekly cap", pe)
        self.assertIn("five_hour", pe)
        self.assertIn("seven_day", pe)
        self.assertIn("local timezone", pe)

    def test_see_also_references_resolve(self):
        for t in GLOSSARY_DATA["terms"]:
            for ref in t.get("see_also") or []:
                self.assertIn(ref, LIVE_SLUGS, f"{t['slug']} -> {ref}")


class TestFaqDocs(unittest.TestCase):
    """guide_content.py parses the updated FAQ with zero errors."""

    def test_new_entry_parsed(self):
        self.assertIn(NEW_FAQ_SLUG, FAQ_SLUGS)
        e = _faq_entry(NEW_FAQ_SLUG)
        self.assertEqual(e["question"], "Why didn't my project fail over when auto_failover is on?")
        self.assertEqual(e["category"], "Spend, Quotas & Warnings")
        for field in ("quick_fix", "why_it_happens", "how_to_avoid", "answer_md"):
            self.assertTrue(e[field].strip(), field)
        self.assertTrue(e["blocks"])

    def test_new_entry_covers_skip_reasons_and_windows(self):
        e = _faq_entry(NEW_FAQ_SLUG)
        blob = " ".join([e["quick_fix"], e["why_it_happens"], e["how_to_avoid"]])
        for phrase in ("single_pack_no_standby", "policy_mode_single",
                       "standby_pack_has_no_lead", "#ops-pulse", "Single-Pack Exhausted",
                       "threshold - 15%", "98%"):
            self.assertIn(phrase, blob, phrase)

    def test_counts_and_uniqueness(self):
        headings = len(re.findall(r'(?m)^### "', FAQ_TEXT))
        self.assertEqual(len(FAQ_DATA["entries"]), headings)
        self.assertEqual(len(FAQ_SLUGS), headings)
        self.assertGreaterEqual(len(FAQ_DATA["categories"]), 6)


class TestGuideContentApi(unittest.TestCase):
    """get_guide_content() serves the updated docs with consistent counts."""

    def test_payload(self):
        guide_content_mod.clear_guide_content_cache()
        payload = guide_content_mod.get_guide_content(glossary_path=GLOSSARY_MD,
                                                      faq_path=FAQ_MD)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["updated_at"])
        self.assertFalse(payload["glossary"]["missing"])
        self.assertFalse(payload["faq"]["missing"])
        counts = payload["counts"]
        self.assertEqual(counts["glossary_terms"], len(GLOSSARY_DATA["terms"]))
        self.assertEqual(counts["faq_entries"], len(FAQ_DATA["entries"]))
        g_slugs = {t["slug"] for t in payload["glossary"]["terms"]}
        f_slugs = {e["slug"] for e in payload["faq"]["entries"]}
        self.assertIn("pack-failover", g_slugs)
        for slug in NEW_GLOSSARY_SLUGS:
            self.assertIn(slug, g_slugs)
        self.assertIn(NEW_FAQ_SLUG, f_slugs)


class TestGuideAppFallbacks(unittest.TestCase):
    """guide-app.js offline fallbacks stay in parity with the live docs."""

    def test_glossary_fallback_covers_new_terms_and_comment_count(self):
        js = _text(GUIDE_APP_JS)
        gl_block = js[js.index("var FALLBACK_GLOSSARY = ["):js.index("var FALLBACK_FAQ = [")]
        gl_count = gl_block.count('slug: "')
        self.assertIn(f"all {gl_count} canonical terms", js)
        self.assertEqual(gl_count, len(LIVE_SLUGS))
        for slug in ("pack-failover",) + NEW_GLOSSARY_SLUGS:
            self.assertIn(f'slug: "{slug}"', gl_block, slug)

    def test_fallback_see_also_references_are_live_slugs(self):
        js = _text(GUIDE_APP_JS)
        for slug in ("pack-failover",) + NEW_GLOSSARY_SLUGS:
            m = re.search(rf'slug: "{re.escape(slug)}".*?see_also: \[([^\]]*)\]', js, re.S)
            self.assertIsNotNone(m, slug)
            for ref in re.findall(r'"([^"]+)"', m.group(1)):
                self.assertIn(ref, LIVE_SLUGS, f"{slug} see_also -> {ref}")

    def test_faq_fallback_covers_new_entry(self):
        js = _text(GUIDE_APP_JS)
        self.assertIn(f'slug: "{NEW_FAQ_SLUG}"', js)
        self.assertIn("Why didn't my project fail over when auto_failover is on?", js)


class TestGuideHtmlPage6(unittest.TestCase):
    """guide.html PAGE 6 (feature/packs-failover) documents wp-bl9.4."""

    def setUp(self):
        self.slice = _guide_page6_slice()

    def test_new_feat_block_present(self):
        self.assertIn("Quota Windows, Recovery &amp; Failover Alerts", self.slice)
        for marker in ("5h burst vs 7d weekly cap", "threshold - 15%", "98%",
                       "#ops-pulse", "Emergency standby",
                       "Auto-Failover inert (1 pack)", "Auto-Failover inert (Single mode)"):
            self.assertIn(marker, self.slice, marker)

    def test_callouts_renumbered_and_classes_kept(self):
        self.assertIn('<div class="callout start-rec">', self.slice)
        self.assertIn("5. Where to Start", self.slice)
        self.assertIn('<div class="callout field-note">', self.slice)
        self.assertIn("6. What Has Personally Worked For Us", self.slice)

    def test_five_part_template_markers_untouched(self):
        for marker in ("What It Empowers You To Do", "How It Works", "diagram-box",
                       "param-table", "Where to Start", "What Has Personally Worked For Us"):
            self.assertIn(marker, self.slice, marker)

    def test_data_term_spans_resolve_to_live_slugs(self):
        terms = re.findall(r'data-term="([^"]+)"', self.slice)
        self.assertIn("5h-vs-7d-quota-window", terms)
        self.assertIn("auto-failover-recovery-hysteresis", terms)
        for slug in terms:
            self.assertIn(slug, LIVE_SLUGS, slug)


if __name__ == "__main__":
    unittest.main(verbosity=2)