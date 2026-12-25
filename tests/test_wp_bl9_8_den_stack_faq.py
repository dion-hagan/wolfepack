"""wp-bl9.8 — Manual Den Lead Model Stack switch docs (FAQ + guide + glossary links).

Hermetic tests (pure Python: no node, no server boot, no network, no live
mutation). The docs must keep telling the truth about the Power-mode Den Lead
settings, so this module pins both the rendered docs and the source facts they
describe:

1. ``docs/faq.md`` — ``guide_content.py`` parses the new entry "Why didn't the
   Den Lead switch to the new Model Stack I saved?" cleanly: the 5-step manual
   procedure, the metadata-Save vs reuse/fresh-launch distinction, and the
   automatic ``stack_cutover`` / ``_rotate_den_lead_on_failover`` contrast.
2. ``docs/glossary.md`` — the Den Lead "Where you see it" points at
   Settings -> `1. Den Lead` and names the Power User-tier rows; the term
   count is unchanged (no new terms, fallback comment stays in parity).
3. Source facts — the documented behaviour still exists in ``index.html``
   (power-tier ``dl-thread`` / ``dl-model-stack`` rows, Save + Launch buttons)
   and ``server.py`` (PATCH ``/api/den-lead`` metadata write, launch reuse vs
   ``force_new``, failover rotation helper).
4. ``guide.html`` — Feature 03 (Projects & #bridge) and Feature 06 (Stacks &
   Failover) slices carry the new content; data-term spans and ``#feature/``
   hrefs resolve; the 5-part template markers are intact.
5. ``js/guide-app.js`` — offline fallbacks stay in parity with the live docs.
6. Every touched file is LF without a BOM.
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

FAQ_MD = ROOT / "docs" / "faq.md"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
SERVER_PY = WOLFEDEN_DIR / "server.py"
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"

NEW_FAQ_SLUG = "why-didnt-the-den-lead-switch-to-the-new-model-stack-i-saved"
NEW_FAQ_QUESTION = "Why didn't the Den Lead switch to the new Model Stack I saved?"
GLOSSARY_TERM_COUNT = 85


def _text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


FAQ_TEXT = _text(FAQ_MD)
GLOSSARY_TEXT = _text(GLOSSARY_MD)
GUIDE_TEXT = _text(GUIDE_HTML)
JS_TEXT = _text(GUIDE_APP_JS)

FAQ_DATA = guide_content_mod.parse_faq_md(FAQ_TEXT)
GLOSSARY_DATA = guide_content_mod.parse_glossary_md(GLOSSARY_TEXT)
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


def _guide_page_slice(page_id: str) -> str:
    marker = '<section class="guide-page" id="%s"' % page_id
    begin = GUIDE_TEXT.index(marker)
    end = GUIDE_TEXT.index("<section", begin + len(marker))
    return GUIDE_TEXT[begin:end]


class TestFaqDocs(unittest.TestCase):
    """guide_content.py parses the wp-bl9.8 FAQ entry with zero errors."""

    def setUp(self):
        self.entry = _faq_entry(NEW_FAQ_SLUG)

    def test_new_entry_parsed(self):
        self.assertIn(NEW_FAQ_SLUG, FAQ_SLUGS)
        self.assertEqual(self.entry["question"], NEW_FAQ_QUESTION)
        self.assertEqual(self.entry["category"], "Projects, Worktrees & Git")
        self.assertEqual(self.entry["category_slug"], "projects-worktrees-git")
        for field in ("quick_fix", "why_it_happens", "how_to_avoid", "answer_md"):
            self.assertTrue(self.entry[field].strip(), field)
        self.assertTrue(self.entry["blocks"])
        # test_guide_overhaul rule: a question never starts with a quote.
        self.assertFalse(self.entry["question"].startswith('"'))

    def test_quick_fix_has_five_manual_steps(self):
        qf = self.entry["quick_fix"]
        for step in range(1, 6):
            self.assertIn(f"{step}.", qf, f"manual step {step} missing")
        for phrase in ("Power User", "1. Den Lead", "(Auto - launch on demand)",
                       "Save Den Lead", "Launch / Focus Den Lead Seat",
                       "PATCH /api/den-lead", "POST /api/den-lead/launch",
                       '"force_new": true', "Human/CEO-only"):
            self.assertIn(phrase, qf, phrase)

    def test_why_explains_metadata_save_vs_reuse(self):
        why = self.entry["why_it_happens"]
        for phrase in ('data-ui-tier="power"', "den-lead.json", "Human-only",
                       "reused: true", "force_new: true", "archived",
                       "PATCH /api/den-lead", "POST /api/den-lead/launch"):
            self.assertIn(phrase, why, phrase)

    def test_avoid_contrasts_automatic_paths(self):
        avoid = self.entry["how_to_avoid"]
        for phrase in ("stack_cutover", "_rotate_den_lead_on_failover",
                       "den_lead", "Global Failover", "manual"):
            self.assertIn(phrase, avoid, phrase)

    def test_glossary_links_resolve_to_live_slugs(self):
        blob = " ".join([self.entry["quick_fix"], self.entry["why_it_happens"],
                         self.entry["how_to_avoid"]])
        refs = re.findall(r"glossary\.md#([a-z0-9-]+)", blob)
        self.assertIn("den-lead", refs)
        self.assertIn("model-stack-pack-profile", refs)
        for slug in refs:
            self.assertIn(slug, LIVE_SLUGS, slug)

    def test_counts_and_uniqueness(self):
        headings = len(re.findall(r'(?m)^### "', FAQ_TEXT))
        self.assertEqual(len(FAQ_DATA["entries"]), headings)
        self.assertEqual(len(FAQ_SLUGS), headings)
        self.assertGreaterEqual(headings, 36)
        self.assertGreaterEqual(len(FAQ_DATA["categories"]), 6)


class TestGlossaryDocs(unittest.TestCase):
    """Den Lead entry points at the real nav item; the term count is unchanged."""

    def test_den_lead_where_you_see_it_points_to_section_1(self):
        wsi = _term("den-lead")["details"]["where_you_see_it"]
        self.assertIn("1. Den Lead", wsi)
        self.assertIn("Power User-tier", wsi)
        self.assertIn("Den Lead Seat Thread", wsi)
        self.assertIn("Model Stack", wsi)
        self.assertNotIn("0. Den Lead", wsi)

    def test_no_stale_section_0_reference_anywhere(self):
        self.assertNotIn("0. Den Lead", GLOSSARY_TEXT)

    def test_term_count_unchanged_and_links_live(self):
        headings = len(re.findall(r"(?m)^### ", GLOSSARY_TEXT))
        self.assertEqual(len(GLOSSARY_DATA["terms"]), headings)
        self.assertEqual(len(LIVE_SLUGS), headings)
        self.assertEqual(headings, GLOSSARY_TERM_COUNT)
        self.assertIn("den-lead", LIVE_SLUGS)
        self.assertIn("model-stack-pack-profile", LIVE_SLUGS)

    def test_see_also_references_resolve(self):
        for t in GLOSSARY_DATA["terms"]:
            for ref in t.get("see_also") or []:
                self.assertIn(ref, LIVE_SLUGS, f"{t['slug']} -> {ref}")


class TestSourceFacts(unittest.TestCase):
    """The documented behaviour still exists in source (read-only text checks)."""

    @classmethod
    def setUpClass(cls):
        cls.index_text = _text(INDEX_HTML)
        cls.server_text = _text(SERVER_PY)

    def test_power_tier_rows_exist(self):
        self.assertIn('data-setting-row="dl-thread" data-ui-tier="power"',
                      self.index_text)
        self.assertIn('data-setting-row="dl-model-stack" data-ui-tier="power"',
                      self.index_text)
        self.assertIn('<select id="dlThreadSelect"><option value="">(Auto - launch on demand)</option></select>',
                      self.index_text)
        self.assertIn('<select id="dlModelStackSelect">', self.index_text)

    def test_save_and_launch_controls_exist(self):
        self.assertIn(">Save Den Lead</button>", self.index_text)
        self.assertIn(">Launch / Focus Den Lead Seat</button>", self.index_text)
        self.assertIn("async function saveDenLeadSettings()", self.index_text)
        self.assertIn("async function launchOrFocusDenLeadSeat()", self.index_text)

    def test_save_sends_metadata_only(self):
        # saveDenLeadSettings() PATCHes den-lead.json fields, never a spawn.
        self.assertIn('thread_id: getVal("dlThreadSelect") || null', self.index_text)
        self.assertIn('model_stack_id: getVal("dlModelStackSelect") || "claude"',
                      self.index_text)

    def test_server_endpoints_and_rotation(self):
        self.assertIn('path == "/api/den-lead"', self.server_text)
        self.assertIn("/api/den-lead/launch", self.server_text)
        self.assertIn("def _require_human_caller", self.server_text)
        self.assertIn("force_new", self.server_text)
        self.assertIn('"reused": True', self.server_text)
        self.assertIn("_find_live_den_lead_seat", self.server_text)
        self.assertIn("_rotate_den_lead_on_failover", self.server_text)


class TestGuideHtmlFeature03(unittest.TestCase):
    """guide.html Feature 03 (Projects & #bridge) documents the manual switch."""

    def setUp(self):
        self.slice = _guide_page_slice("page-feature-projects-bridge")

    def test_nav_reference_fixed(self):
        self.assertIn("1. Den Lead", self.slice)
        self.assertNotIn("0. Den Lead", self.slice)

    def test_new_param_row(self):
        self.assertIn("Den Lead Model Stack &amp; Seat Thread", self.slice)
        self.assertIn("(Auto - launch on demand)", self.slice)
        self.assertIn("force_new: true", self.slice)
        self.assertIn("den-lead.json", self.slice)

    def test_field_note_two_step_bullet(self):
        self.assertIn("two-step manual move", self.slice)
        self.assertIn("Launch / Focus Den Lead Seat", self.slice)
        self.assertIn("#feature/packs-failover", self.slice)

    def test_template_markers_intact(self):
        for marker in ("4. Where to Start", "5. What Has Personally Worked For Us",
                       "param-table", "diagram-box"):
            self.assertIn(marker, self.slice, marker)

    def test_data_term_spans_resolve(self):
        terms = re.findall(r'data-term="([^"]+)"', self.slice)
        self.assertIn("den-lead", terms)
        self.assertIn("model-stack-pack-profile", terms)
        for slug in terms:
            self.assertIn(slug, LIVE_SLUGS, slug)


class TestGuideHtmlFeature06(unittest.TestCase):
    """guide.html Feature 06 (Stacks & Failover) documents the automatic paths."""

    def setUp(self):
        self.slice = _guide_page_slice("page-feature-packs-failover")

    def test_den_lead_rotation_bullet(self):
        self.assertIn("Level-4 ", self.slice)
        self.assertIn("den_lead", self.slice)
        self.assertIn("rotated_to", self.slice)
        self.assertIn("den-lead.json", self.slice)

    def test_three_paths_contrast_bullet(self):
        self.assertIn("Three stack-switch paths", self.slice)
        self.assertIn("stack_cutover", self.slice)
        self.assertIn("#feature/projects-bridge", self.slice)

    def test_callouts_and_template_intact(self):
        self.assertIn("5. Where to Start", self.slice)
        self.assertIn("6. What Has Personally Worked For Us", self.slice)
        for marker in ("What It Empowers You To Do", "How It Works", "diagram-box",
                       "param-table"):
            self.assertIn(marker, self.slice, marker)

    def test_data_term_spans_resolve(self):
        terms = re.findall(r'data-term="([^"]+)"', self.slice)
        self.assertIn("den-lead", terms)
        for slug in terms:
            self.assertIn(slug, LIVE_SLUGS, slug)

    def test_no_stale_section_0_reference(self):
        self.assertNotIn("0. Den Lead", GUIDE_TEXT)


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
        self.assertIn(NEW_FAQ_SLUG, f_slugs)
        self.assertIn("den-lead", g_slugs)
        dl = next(t for t in payload["glossary"]["terms"] if t["slug"] == "den-lead")
        self.assertIn("1. Den Lead", dl["details"]["where_you_see_it"])


class TestGuideAppFallbacks(unittest.TestCase):
    """guide-app.js offline fallbacks stay in parity with the live docs."""

    def test_den_lead_where_seen_mirrors_glossary_fix(self):
        m = re.search(r'slug: "den-lead".*?where_seen: "([^"]*)"', JS_TEXT, re.S)
        self.assertIsNotNone(m)
        wsi = m.group(1)
        self.assertIn("1. Den Lead", wsi)
        self.assertIn("Power User-tier", wsi)
        self.assertNotIn("0. Den Lead", JS_TEXT)

    def test_fallback_glossary_count_comment_parity(self):
        gl_block = JS_TEXT[JS_TEXT.index("var FALLBACK_GLOSSARY = ["):
                           JS_TEXT.index("var FALLBACK_FAQ = [")]
        gl_count = gl_block.count('slug: "')
        self.assertIn(f"all {gl_count} canonical terms", JS_TEXT)
        self.assertEqual(gl_count, len(LIVE_SLUGS))
        self.assertEqual(gl_count, GLOSSARY_TERM_COUNT)

    def test_faq_fallback_covers_new_entry(self):
        self.assertIn(f'slug: "{NEW_FAQ_SLUG}"', JS_TEXT)
        self.assertIn(NEW_FAQ_QUESTION, JS_TEXT)
        start = JS_TEXT.index(f'slug: "{NEW_FAQ_SLUG}"')
        entry_block = JS_TEXT[start:start + 3000]
        for phrase in ("Launch / Focus Den Lead Seat", "force_new",
                       "(Auto - launch on demand)", "stack_cutover",
                       "_rotate_den_lead_on_failover", "den-lead.json"):
            self.assertIn(phrase, entry_block, phrase)


class TestFileHygiene(unittest.TestCase):
    """Every file wp-bl9.8 touches is LF without a BOM."""

    def test_lf_without_bom(self):
        for path in (FAQ_MD, GLOSSARY_MD, GUIDE_HTML, GUIDE_APP_JS):
            raw = path.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {path.name}")
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"),
                             f"BOM found in {path.name}")


if __name__ == "__main__":
    unittest.main(verbosity=2)