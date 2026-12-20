"""Hermetic hygiene, HTTP/API, link-integrity, and contract tests for WolfeDen's /guide (wp-1tb.2)."""

from __future__ import annotations

import os
import pathlib
import re
import sys
import unittest
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
PR_TEMPLATE = ROOT / "templates" / "pull_request_template.md"
CLAUDE_MD = ROOT / "CLAUDE.md"
AGENTS_TEMPLATE = ROOT / "templates" / "antigravity-plugin-AGENTS.md"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import guide_content as _guide_content  # noqa: E402
import server as _server  # noqa: E402
from tests.test_wolfeden_e2e_smoke import _HermeticE2EServerMixin  # noqa: E402

EXPECTED_ROUTES = (
    "home",
    "feature/pack-hierarchy",
    "feature/threads-workspace",
    "feature/projects-bridge",
    "feature/tasks-beads",
    "feature/usage-fleet",
    "feature/packs-failover",
    "feature/permissions",
    "feature/cron-absence",
    "feature/memory-skills",
    "feature/remote-updates",
    "glossary",
    "faq",
)

FEATURE_ROUTES = tuple(r for r in EXPECTED_ROUTES if r.startswith("feature/"))

REQUIRED_PARAM_HEADERS = (
    "Parameter",
    "Where in UI / Key",
    "Default",
    "Options / Range",
    "What It Controls",
)


def _extract_js_literal(js_text: str, var_name: str, open_ch: str, close_ch: str) -> str:
    """Extract a balanced JS array/object literal assigned to ``var <var_name>``."""
    match = re.search(rf"\bvar\s+{re.escape(var_name)}\s*=\s*{re.escape(open_ch)}", js_text)
    if not match:
        raise AssertionError(f"Could not locate `var {var_name}` in guide-app.js")
    start = match.end() - 1
    depth = 0
    in_str: str | None = None
    escaped = False
    for idx in range(start, len(js_text)):
        ch = js_text[idx]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return js_text[start : idx + 1]
    raise AssertionError(f"Unclosed `{var_name}` literal in guide-app.js")


def _extract_top_level_objects(array_literal: str) -> list[str]:
    """Split a JS array literal into its top-level `{ ... }` object strings."""
    objects: list[str] = []
    depth_obj = 0
    obj_start = -1
    in_str: str | None = None
    escaped = False
    for idx, ch in enumerate(array_literal):
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
        elif ch == "{":
            if depth_obj == 0:
                obj_start = idx
            depth_obj += 1
        elif ch == "}":
            depth_obj -= 1
            if depth_obj == 0 and obj_start != -1:
                objects.append(array_literal[obj_start : idx + 1])
                obj_start = -1
    return objects


def _assert_utf8_no_bom_lf(tc: unittest.TestCase, path: pathlib.Path, raw: bytes) -> str:
    """Assert raw bytes are valid UTF-8 without BOM and use LF-only line endings."""
    tc.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path} must not have a UTF-8 BOM")
    tc.assertNotIn(b"\r\n", raw, f"{path} must use LF line endings only")
    return raw.decode("utf-8")


class TestGuideSourceHygiene(unittest.TestCase):
    """Static hygiene, 5-part template, route sync, and cross-link integrity checks."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html_bytes = GUIDE_HTML.read_bytes()
        cls.js_bytes = GUIDE_APP_JS.read_bytes()
        cls.html = cls.html_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")

    def setUp(self) -> None:
        _guide_content.clear_guide_content_cache()

    def tearDown(self) -> None:
        _guide_content.clear_guide_content_cache()

    def test_guide_source_files_utf8_no_bom_and_lf_only(self) -> None:
        for path, raw in ((GUIDE_HTML, self.html_bytes), (GUIDE_APP_JS, self.js_bytes)):
            _assert_utf8_no_bom_lf(self, path, raw)

    def test_every_feature_page_follows_five_part_template(self) -> None:
        page_pattern = re.compile(
            r'<(section|article)\s+class="guide-page[^"]*"[^>]*data-page="(feature/[^"]+)"[^>]*>(.*?)</\1>',
            re.S,
        )
        pages = {m.group(2): m.group(3) for m in page_pattern.finditer(self.html)}
        self.assertEqual(len(FEATURE_ROUTES), 10)
        self.assertEqual(set(pages.keys()), set(FEATURE_ROUTES))

        for route in FEATURE_ROUTES:
            body = pages[route]
            # 1. Empowerment
            self.assertIn(
                "What It Empowers You To Do",
                body,
                f"{route} missing Empowerment section",
            )
            # 2. How It Works
            self.assertIn("How It Works", body, f"{route} missing 'How It Works' section")
            self.assertIn("diagram-box", body, f"{route} missing .diagram-box")
            # 3. Parameters Table
            self.assertRegex(
                body,
                r"<h[2-4][^>]*>[^<]*(?:<[^>]+>[^<]*)*Parameters",
                f"{route} missing Parameters heading",
            )
            table_match = re.search(r"<table\b[^>]*>(.*?)</table>", body, re.S)
            self.assertIsNotNone(table_match, f"{route} missing Parameters <table>")
            table_html = table_match.group(1) if table_match else ""
            thead_match = re.search(r"<thead\b[^>]*>(.*?)</thead>", table_html, re.S)
            self.assertIsNotNone(thead_match, f"{route} Parameters table missing <thead>")
            headers = [
                re.sub(r"<[^>]+>", "", th).strip()
                for th in re.findall(r"<th\b[^>]*>(.*?)</th>", thead_match.group(1) if thead_match else "", re.S)
            ]
            self.assertEqual(
                tuple(headers),
                REQUIRED_PARAM_HEADERS,
                f"{route} Parameters headers mismatch: {headers}",
            )
            tbody_match = re.search(r"<tbody\b[^>]*>(.*?)</tbody>", table_html, re.S)
            self.assertIsNotNone(tbody_match, f"{route} Parameters table missing <tbody>")
            rows = re.findall(r"<tr\b[^>]*>", tbody_match.group(1) if tbody_match else "")
            self.assertGreaterEqual(len(rows), 1, f"{route} Parameters table needs at least 1 row")
            # 4. Where to Start
            self.assertIn("start-rec", body, f"{route} missing .start-rec callout")
            self.assertIn("Where to Start", body, f"{route} missing 'Where to Start' text")
            # 5. Field Notes
            self.assertIn("field-note", body, f"{route} missing .field-note callout")
            self.assertIn(
                "What Has Personally Worked For Us",
                body,
                f"{route} missing 'What Has Personally Worked For Us' text",
            )

    def test_toc_pages_and_js_route_tables_in_sync(self) -> None:
        nav_routes = tuple(
            re.findall(r'class="toc-link[^"]*"[^>]*data-route="([^"]+)"', self.html)
        )
        page_routes = tuple(
            re.findall(r'class="guide-page[^"]*"[^>]*data-page="([^"]+)"', self.html)
        )
        pages_literal = _extract_js_literal(self.js, "PAGES", "[", "]")
        js_routes = tuple(re.findall(r'\broute\s*:\s*"([^"]+)"', pages_literal))

        self.assertEqual(len(EXPECTED_ROUTES), 13)
        self.assertEqual(nav_routes, EXPECTED_ROUTES)
        self.assertEqual(page_routes, EXPECTED_ROUTES)
        self.assertEqual(js_routes, EXPECTED_ROUTES)

        legacy_literal = _extract_js_literal(self.js, "LEGACY_ROUTES", "{", "}")
        legacy_pairs = re.findall(r'"([^"]+)"\s*:\s*"([^"]+)"', legacy_literal)
        self.assertGreater(len(legacy_pairs), 0, "expected LEGACY_ROUTES mappings")
        valid_routes = set(EXPECTED_ROUTES)
        for alias, target in legacy_pairs:
            self.assertIn(
                target,
                valid_routes,
                f"LEGACY_ROUTES[{alias!r}] points to unknown route {target!r}",
            )

    def test_zero_broken_feature_and_glossary_links_across_html_and_js(self) -> None:
        parsed = _guide_content.get_guide_content()
        live_terms = parsed["glossary"]["terms"]
        valid_glossary_slugs = {t["slug"] for t in live_terms}
        valid_feature_routes = set(FEATURE_ROUTES)

        # Inline .term[data-term] tooltips in guide.html (>= 20 required).
        html_term_spans = re.findall(
            r'class="[^"]*\bterm\b[^"]*"[^>]*data-term="([^"]+)"',
            self.html,
        )
        self.assertGreaterEqual(
            len(html_term_spans),
            20,
            f"expected >= 20 inline .term[data-term] tooltips, got {len(html_term_spans)}",
        )

        # Every literal data-term="<slug>" across HTML and JS must resolve.
        for label, content in (("guide.html", self.html), ("guide-app.js", self.js)):
            for slug in re.findall(r'data-term="([a-z0-9][a-z0-9-]*)"', content):
                self.assertIn(
                    slug,
                    valid_glossary_slugs,
                    f"broken data-term={slug!r} in {label}",
                )
            for slug in re.findall(r"#glossary/([a-z0-9][a-z0-9-]*)", content):
                self.assertIn(
                    slug,
                    valid_glossary_slugs,
                    f"broken #glossary/{slug} reference in {label}",
                )
            for feat_slug in re.findall(r"#feature/([a-z0-9][a-z0-9-]*)", content):
                route = f"feature/{feat_slug}"
                self.assertIn(
                    route,
                    valid_feature_routes,
                    f"broken #{route} reference in {label}",
                )

        # Live docs/glossary.md see_also links must all resolve.
        for term in live_terms:
            for ref in term.get("see_also") or []:
                self.assertIn(
                    ref,
                    valid_glossary_slugs,
                    f"broken see_also={ref!r} on live glossary term {term['slug']!r}",
                )

        # FALLBACK_GLOSSARY in guide-app.js must cover every live slug with valid see_also links.
        fallback_literal = _extract_js_literal(self.js, "FALLBACK_GLOSSARY", "[", "]")
        fallback_objs = _extract_top_level_objects(fallback_literal)
        fallback_slugs: set[str] = set()
        for obj_text in fallback_objs:
            slug_match = re.search(r'\bslug\s*:\s*"([^"]+)"', obj_text)
            self.assertIsNotNone(slug_match, f"FALLBACK_GLOSSARY entry missing slug: {obj_text[:80]}")
            slug = slug_match.group(1) if slug_match else ""
            fallback_slugs.add(slug)
            see_also_match = re.search(r"\bsee_also\s*:\s*\[([^\]]*)\]", obj_text, re.S)
            if see_also_match:
                for ref in re.findall(r'"([^"]+)"', see_also_match.group(1)):
                    self.assertIn(
                        ref,
                        valid_glossary_slugs,
                        f"broken FALLBACK_GLOSSARY see_also={ref!r} on {slug!r}",
                    )

        missing_from_fallback = sorted(valid_glossary_slugs - fallback_slugs)
        self.assertEqual(
            missing_from_fallback,
            [],
            f"FALLBACK_GLOSSARY drifted from live docs/glossary.md (missing): {missing_from_fallback}",
        )


class TestGuideHttpAndContentApi(_HermeticE2EServerMixin, unittest.TestCase):
    """Hermetic HTTP tests for /guide, /js/guide-app.js, and /api/guide/content."""

    def test_get_guide_and_js_return_200_utf8_no_bom_lf(self) -> None:
        for path in ("/guide", "/js/guide-app.js"):
            with urllib.request.urlopen(self.base_url + path, timeout=10) as resp:
                self.assertEqual(resp.status, 200, f"GET {path} returned {resp.status}")
                raw = resp.read()
                _assert_utf8_no_bom_lf(self, pathlib.Path(path), raw)

    def test_get_api_guide_content_parses_live_glossary_and_faq(self) -> None:
        _guide_content.clear_guide_content_cache()
        self.addCleanup(_guide_content.clear_guide_content_cache)

        _, status, body = self._http_request("GET", "/api/guide/content")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertRegex(body["updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        glossary = body["glossary"]
        faq = body["faq"]
        self.assertFalse(glossary["missing"])
        self.assertFalse(faq["missing"])
        self.assertGreaterEqual(len(glossary["categories"]), 5)
        self.assertGreaterEqual(len(glossary["terms"]), 40)
        self.assertGreaterEqual(len(faq["categories"]), 6)
        self.assertGreaterEqual(len(faq["entries"]), 12)

        by_slug = {t["slug"]: t for t in glossary["terms"]}

        kv_thrash = by_slug.get("kv-thrash-risk")
        self.assertIsNotNone(kv_thrash, "missing KV Thrash Risk glossary entry")
        self.assertEqual(kv_thrash["term"], "KV Thrash Risk")
        self.assertIn("Slot 2 KV Thrash", kv_thrash["aliases"])
        self.assertIn("basalt_kv_thrash", kv_thrash["aliases"])
        self.assertTrue(kv_thrash["short_def"])
        self.assertTrue(kv_thrash["full_def"])

        tps = by_slug.get("tps")
        self.assertIsNotNone(tps, "missing TPS glossary entry")
        self.assertEqual(tps["term"], "TPS")
        self.assertIn("tok/s", tps["aliases"])
        self.assertTrue(tps["short_def"])
        self.assertTrue(tps["full_def"])

        for entry in faq["entries"]:
            for field in ("slug", "question", "quick_fix", "answer_md", "category"):
                self.assertTrue(entry.get(field), f"FAQ entry missing {field}: {entry}")

    def test_api_guide_content_mtime_cache_hit_and_invalidation(self) -> None:
        temp_docs = self.root / "temp_guide_docs"
        temp_docs.mkdir(parents=True, exist_ok=True)
        g_path = temp_docs / "glossary.md"
        f_path = temp_docs / "faq.md"
        g_path.write_text(
            "## 1. Metrics\n\n### Cache Probe (`CP`)\n- **Plain English:** Initial cache definition.\n",
            encoding="utf-8",
        )
        f_path.write_text(
            '## 1. Basics\n\n### "How do I probe cache?"\n- **Quick fix:** Run initial probe.\n',
            encoding="utf-8",
        )

        self._patch(_server, "DOCS_DIR", temp_docs)
        _guide_content.clear_guide_content_cache()
        self.addCleanup(_guide_content.clear_guide_content_cache)

        with mock.patch.object(
            _guide_content,
            "parse_glossary_md",
            wraps=_guide_content.parse_glossary_md,
        ) as mock_pg, mock.patch.object(
            _guide_content,
            "parse_faq_md",
            wraps=_guide_content.parse_faq_md,
        ) as mock_pf:
            # 1st request: cold parse.
            _, s1, b1 = self._http_request("GET", "/api/guide/content")
            self.assertEqual(s1, 200)
            self.assertEqual(mock_pg.call_count, 1)
            self.assertEqual(mock_pf.call_count, 1)
            self.assertEqual(b1["glossary"]["terms"][0]["short_def"], "Initial cache definition.")

            # 2nd request (unchanged files): cache hit.
            _, s2, b2 = self._http_request("GET", "/api/guide/content")
            self.assertEqual(s2, 200)
            self.assertEqual(mock_pg.call_count, 1)
            self.assertEqual(mock_pf.call_count, 1)
            self.assertEqual(b2["glossary"]["terms"][0]["short_def"], "Initial cache definition.")

            # Modify glossary.md and bump mtime -> immediate invalidation.
            g_path.write_text(
                "## 1. Metrics\n\n### Cache Probe (`CP`)\n- **Plain English:** Updated live definition.\n",
                encoding="utf-8",
            )
            st = g_path.stat()
            os.utime(g_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

            _, s3, b3 = self._http_request("GET", "/api/guide/content")
            self.assertEqual(s3, 200)
            self.assertEqual(mock_pg.call_count, 2)
            self.assertEqual(mock_pf.call_count, 2)
            self.assertEqual(b3["glossary"]["terms"][0]["short_def"], "Updated live definition.")


class TestLivingGuideHygieneContract(unittest.TestCase):
    """Contract guards ensuring PR template and agent docs keep Guide Hygiene visible."""

    def test_pr_template_includes_guide_hygiene_checklist_item(self) -> None:
        text = _assert_utf8_no_bom_lf(self, PR_TEMPLATE, PR_TEMPLATE.read_bytes())
        hygiene_lines = [
            line for line in text.splitlines() if "Guide Hygiene" in line and line.lstrip().startswith("- [ ]")
        ]
        self.assertTrue(hygiene_lines, "PR template missing `- [ ] **Guide Hygiene:**` checklist item")
        line = hygiene_lines[0]
        for token in ("docs/glossary.md", "/glossary", "docs/faq.md", "/faq"):
            self.assertIn(token, line, f"PR template Guide Hygiene line missing {token!r}")

    def test_agent_docs_include_guide_hygiene_pointers(self) -> None:
        for path in (CLAUDE_MD, AGENTS_TEMPLATE):
            text = _assert_utf8_no_bom_lf(self, path, path.read_bytes())
            self.assertIn("Living Guide Hygiene", text, f"{path} missing Guide Hygiene pointer")
            for token in ("/glossary", "/faq", "docs/glossary.md", "docs/faq.md"):
                self.assertIn(token, text, f"{path} missing {token!r} in Guide Hygiene pointer")


if __name__ == "__main__":
    unittest.main()
