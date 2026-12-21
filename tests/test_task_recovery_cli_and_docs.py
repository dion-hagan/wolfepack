#!/usr/bin/env python3
"""Hermetic verification for the Zero-Drop Task Recovery audit CLI (wp-ynv.3)
and its companion docs artifacts (skill, AGENTS template, Living Guide).

Covers:
1. ``scripts/task-recovery-audit.py`` against an empty/missing drops ledger
   (healthy 0-drop summary, ``recovery_rate_pct: 100.0``, exit 0) in both
   ``--json`` and human mode.
2. A populated ledger: KPI counts, ``--limit``, ``--project`` filtering,
   per-shift attribution, and human-output sections.
3. ``--scan`` (dry-run: zero disk writes) and ``--live`` (``llm_tokens_used: 0``).
4. ``--url`` mode against a tiny hermetic ``HTTPServer`` on 127.0.0.1:0.
5. Argument validation (exit 2) and runtime/HTTP error handling (exit 1,
   clean JSON error object under ``--json``).
6. ``skills/task-recovery/SKILL.md`` frontmatter + ``sync-skills`` validation
   + required content markers.
7. ``templates/antigravity-plugin-AGENTS.md`` section 12 placement.
8. Living Guide: ``docs/glossary.md`` / ``docs/faq.md`` parse to the new
   slugs, ``packages/wolfeden/guide.html`` term spans + KPI/Drawer copy, and
   ``packages/wolfeden/js/guide-app.js`` FALLBACK entries + ``node --check``.

Hermeticity: every test runs inside ``tests._isolation.install_test_sandbox()``
plus per-test ``tempfile`` directories. CLI subprocesses get explicit
``WOLFEPACK_TASK_*`` / ``WOLFEPACK_BRIDGE_LOG_PATH`` / ``WOLFEPACK_PROJECTS_DIR``
env overrides pointing at temp paths, so live ``~/.wolfepack`` state and the
live ``:4100`` server are never read or written.
"""
from __future__ import annotations

import datetime
import http.server
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import guide_content as _gc  # noqa: E402

CLI_PATH = ROOT / "scripts" / "task-recovery-audit.py"
SKILL_DIR = ROOT / "skills" / "task-recovery"
SKILL_PATH = SKILL_DIR / "SKILL.md"
SYNC_SKILLS_PATH = ROOT / "scripts" / "sync-skills.py"
AGENTS_TEMPLATE = ROOT / "templates" / "antigravity-plugin-AGENTS.md"
GUIDE_HTML = ROOT / "packages" / "wolfeden" / "guide.html"
GUIDE_APP_JS = ROOT / "packages" / "wolfeden" / "js" / "guide-app.js"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"
FAQ_MD = ROOT / "docs" / "faq.md"

NEW_GLOSSARY_SLUGS = (
    "zero-drop-health-kpi",
    "task-recovery-watchdog",
    "auto-recovered-bead",
)
NEW_FAQ_SLUGS = (
    "why-did-an-auto-recovered-bead-suddenly-appear-in-my-tasks-board",
    "how-do-i-check-if-any-bridge-memos-or-cards-were-dropped-across",
)


def _iso_z(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _write_jsonl(path: pathlib.Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else "")
    path.write_text(text, encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------------
# CLI subprocess harness
# ---------------------------------------------------------------------------


class _CliTestCase(unittest.TestCase):
    """Temp-dir sandbox + subprocess runner with fully isolated env."""

    def setUp(self) -> None:
        self._tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-audit-cli-")).resolve()
        self.addCleanup(shutil.rmtree, str(self._tmp), ignore_errors=True)

        self.intake_path = self._tmp / "task-intake.jsonl"
        self.ledger_path = self._tmp / "task-drops-ledger.jsonl"
        self.summary_path = self._tmp / "task-drops-summary.json"
        self.config_path = self._tmp / "task-recovery-config.json"
        self.task_ledger_path = self._tmp / "task-ledger.jsonl"
        self.bridge_log_path = self._tmp / "bridge-log.jsonl"
        self.projects_dir = self._tmp / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)

    def _env(self, **overrides: str) -> dict:
        env = dict(os.environ)
        env.update(
            {
                "WOLFEPACK_TASK_INTAKE_PATH": str(self.intake_path),
                "WOLFEPACK_TASK_DROPS_LEDGER_PATH": str(self.ledger_path),
                "WOLFEPACK_TASK_DROPS_SUMMARY_PATH": str(self.summary_path),
                "WOLFEPACK_TASK_RECOVERY_CONFIG_PATH": str(self.config_path),
                "WOLFEPACK_TASK_LEDGER_PATH": str(self.task_ledger_path),
                "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
                "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log_path),
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
            }
        )
        env.update({str(k): str(v) for k, v in overrides.items()})
        return env

    def _run_cli(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(CLI_PATH), *args]
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._env() if env is None else env,
            timeout=180,
            cwd=str(ROOT),
        )

    def _run_json(self, *args: str) -> tuple[subprocess.CompletedProcess, dict]:
        res = self._run_cli("--json", *args)
        self.assertEqual(res.returncode, 0, f"CLI failed:\n{res.stderr}\n{res.stdout}")
        try:
            payload = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            self.fail(f"stdout is not one clean JSON object ({exc}):\n{res.stdout[:800]}")
        self.assertIsInstance(payload, dict)
        return res, payload

    def _drop_row(
        self,
        *,
        row_id: str,
        status: str,
        cause: str,
        slug: str,
        shift: int | None,
        detected_at: str,
        thread_id: str | None = None,
        **extra,
    ) -> dict:
        row = {
            "id": row_id,
            "dedup_key": f"dedup-{row_id}",
            "detected_at": detected_at,
            "origin_at": detected_at,
            "recovered_at": None,
            "project_slug": slug,
            "project_id": f"proj-{slug}",
            "source_thread_id": thread_id if thread_id is not None else f"thread-{slug}-{row_id}",
            "source_shift": shift,
            "drop_cause": cause,
            "summary": f"Dropped {cause} work in project {slug}",
            "status": status,
            "recovery_mode": None,
            "recovered_bead_id": None,
            "bridge_id": None,
            "latency_min": None,
            "fingerprint": f"fp-{row_id}",
        }
        row.update(extra)
        return row

    def _write_mixed_ledger(self) -> None:
        """4 rows: 2 projects, 2 shifts + unassigned, open/recovered mix,
        one auto-recovered, one aged out of the 24h window."""
        fresh = _iso_z(_now())
        old = _iso_z(_now() - datetime.timedelta(hours=30))
        rows = [
            self._drop_row(
                row_id="drop-a1", status="open", cause="bridge_unfiled",
                slug="alpha", shift=2, detected_at=fresh,
            ),
            self._drop_row(
                row_id="drop-b1", status="recovered", cause="shift_rotation",
                slug="beta", shift=1, detected_at=fresh,
                recovery_mode="auto", recovered_bead_id="wp-abc", latency_min=4.0,
            ),
            self._drop_row(
                row_id="drop-a2", status="recovered", cause="unclicked_decision_card",
                slug="alpha", shift=2, detected_at=fresh,
                recovery_mode="manual", recovered_bead_id="wp-def", latency_min=8.0,
            ),
            self._drop_row(
                row_id="drop-b2", status="open", cause="unbeaded_commitment",
                slug="beta", shift=None, detected_at=old,
            ),
        ]
        _write_jsonl(self.ledger_path, rows)


# ---------------------------------------------------------------------------
# 1-3. Local-mode CLI behaviour
# ---------------------------------------------------------------------------


class TestAuditCliLocal(_CliTestCase):
    def test_empty_ledger_status_json_is_healthy(self) -> None:
        # No ledger/summary/config/intake files exist at all: that is healthy.
        res, payload = self._run_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "status")
        summary = payload["summary"]
        self.assertEqual(summary["dropped_24h"], 0)
        self.assertEqual(summary["recovery_rate_pct"], 100.0)
        self.assertEqual(summary["dropped_total"], 0)
        self.assertEqual(summary["unrecovered"], 0)
        self.assertEqual(payload["recent_drops"], [])
        self.assertEqual(payload["open_drops"], [])
        self.assertEqual(payload["shift_attribution"], [])
        self.assertNotIn("scan", payload)
        self.assertEqual(res.returncode, 0)

    def test_empty_ledger_human_mode(self) -> None:
        res = self._run_cli()
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.stdout
        self.assertIn("Zero-Drop Task Recovery Audit", out)
        self.assertIn("Status", out)
        self.assertIn("dropped_24h=0", out)
        self.assertIn("recovery_rate_pct=100.0", out)
        self.assertIn("(none)", out)

    def test_populated_ledger_kpis_and_shift_attribution(self) -> None:
        self._write_mixed_ledger()
        _, payload = self._run_json("--limit", "10")
        summary = payload["summary"]
        self.assertEqual(summary["dropped_total"], 4)
        self.assertEqual(summary["dropped_24h"], 3)
        self.assertEqual(summary["recovered_total"], 2)
        self.assertEqual(summary["recovered_auto"], 1)
        self.assertEqual(summary["unrecovered"], 2)
        self.assertEqual(summary["recovery_rate_pct"], 50.0)
        self.assertEqual(len(payload["recent_drops"]), 4)
        self.assertEqual(len(payload["open_drops"]), 2)

        attribution = payload["shift_attribution"]
        self.assertEqual(len(attribution), 3)
        # Sorted: highest shift first, unassigned last.
        self.assertEqual(attribution[0]["shift"], 2)
        self.assertEqual(attribution[0]["dropped"], 2)
        self.assertEqual(attribution[0]["recovered"], 1)
        self.assertEqual(attribution[1]["shift"], 1)
        self.assertEqual(attribution[1]["auto_recovered"], 1)
        self.assertIsNone(attribution[2]["shift"])
        self.assertEqual(attribution[2]["dropped"], 1)

    def test_populated_ledger_exact_field_names(self) -> None:
        self._write_mixed_ledger()
        _, payload = self._run_json("--limit", "10")
        row = next(r for r in payload["recent_drops"] if r["id"] == "drop-b1")
        for key in (
            "id", "drop_cause", "summary", "recovered_bead_id", "source_shift",
            "status", "recovery_mode", "detected_at",
        ):
            self.assertIn(key, row)
        self.assertEqual(row["status"], "recovered")
        self.assertEqual(row["recovery_mode"], "auto")
        self.assertEqual(row["recovered_bead_id"], "wp-abc")
        self.assertEqual(row["source_shift"], 1)

    def test_project_filter_and_limit(self) -> None:
        self._write_mixed_ledger()
        _, payload = self._run_json("--project", "alpha", "--limit", "10")
        self.assertEqual(len(payload["recent_drops"]), 2)
        self.assertTrue(all(r["project_slug"] == "alpha" for r in payload["recent_drops"]))
        self.assertEqual(len(payload["open_drops"]), 1)
        self.assertEqual(payload["open_drops"][0]["project_slug"], "alpha")
        # KPIs stay global even when rows are filtered.
        self.assertEqual(payload["summary"]["dropped_total"], 4)

        _, limited = self._run_json("--limit", "2")
        self.assertEqual(len(limited["recent_drops"]), 2)

    def test_human_output_sections(self) -> None:
        self._write_mixed_ledger()
        res = self._run_cli("--limit", "10")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.stdout
        self.assertIn("KPIs:", out)
        self.assertIn("dropped_24h=3", out)
        self.assertIn("recovery_rate_pct=50.0", out)
        self.assertIn("Shift attribution", out)
        self.assertIn("shift 2: dropped=2", out)
        self.assertIn("unassigned", out)
        self.assertIn("Recent drops (showing 4", out)
        self.assertIn("drop-a1", out)
        self.assertIn("bridge_unfiled", out)
        self.assertIn("Open drops: 2", out)

    def test_scan_flag_defaults_to_dry_run_and_writes_nothing(self) -> None:
        self._write_mixed_ledger()
        before = self.ledger_path.read_bytes()
        res, payload = self._run_json("--scan", "--limit", "10")
        self.assertEqual(payload["mode"], "dry_run_scan")
        self.assertTrue(payload["ok"])
        scan = payload["scan"]
        self.assertTrue(scan["dry_run"])
        self.assertEqual(scan["llm_tokens_used"], 0)
        self.assertEqual(res.returncode, 0)
        # Dry-run never persists: the ledger is untouched.
        self.assertEqual(self.ledger_path.read_bytes(), before)
        self.assertFalse(self.summary_path.exists())

    def test_live_scan_is_zero_token(self) -> None:
        self._write_mixed_ledger()
        _, payload = self._run_json("--live", "--limit", "10")
        self.assertEqual(payload["mode"], "live_scan")
        scan = payload["scan"]
        self.assertFalse(scan["dry_run"])
        self.assertEqual(scan["llm_tokens_used"], 0)

    def test_live_implies_scan_without_explicit_flag(self) -> None:
        _, payload = self._run_json("--live")
        self.assertEqual(payload["mode"], "live_scan")
        self.assertIn("scan", payload)


# ---------------------------------------------------------------------------
# 4. --url mode against a hermetic HTTP server
# ---------------------------------------------------------------------------


class _RecordingHandler(http.server.BaseHTTPRequestHandler):
    server_version = "AuditCliTest/1.0"

    def log_message(self, *args) -> None:  # silence stderr chatter
        pass

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self.server.requests.append(("GET", self.path, None))
        if self.path.startswith("/api/task-recovery/status"):
            self._send(200, self.server.status_payload)
        else:
            self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            body = {}
        self.server.requests.append(("POST", self.path, body))
        if self.path.startswith("/api/task-recovery/scan"):
            payload = dict(self.server.scan_payload)
            payload["dry_run"] = bool(body.get("dry_run"))
            self._send(200, payload)
        else:
            self._send(404, {"ok": False, "error": "not found"})


class TestAuditCliUrlMode(_CliTestCase):
    def _start_server(self) -> str:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
        self.server = server
        server.requests = []
        fresh = _iso_z(_now())
        row = self._drop_row(
            row_id="drop-x1", status="open", cause="bridge_unfiled",
            slug="gamma", shift=3, detected_at=fresh,
        )
        server.status_payload = {
            "ok": True,
            "summary": {
                "dropped_24h": 1,
                "dropped_total": 1,
                "recovered_total": 0,
                "recovered_auto": 0,
                "unrecovered": 1,
                "recovery_rate_pct": 0.0,
                "zero_drop_streak_hours": 0.0,
                "last_scan_at": fresh,
                "shift_attribution": [],
            },
            "config": {"enabled": True, "interval_minutes": 15, "cron": "*/15 * * * *"},
            "recent_drops": [row],
            "open_drops": [row],
        }
        server.scan_payload = {
            "ok": True,
            "llm_tokens_used": 0,
            "newly_detected": [],
            "reconciled": [],
            "auto_filed": [],
            "resurfaced_cards": [],
            "summary": server.status_payload["summary"],
        }
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        # LIFO cleanup order: stop the loop, join the thread, then close the socket.
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def test_url_scan_and_status_roundtrip(self) -> None:
        base = self._start_server()
        _, payload = self._run_json("--url", base, "--scan", "--limit", "7")

        self.assertEqual(payload["mode"], "dry_run_scan")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["scan"]["llm_tokens_used"], 0)
        self.assertEqual(payload["summary"]["dropped_24h"], 1)
        self.assertEqual(len(payload["recent_drops"]), 1)

        requests = self.server.requests
        self.assertEqual(requests[0][0], "POST")
        self.assertEqual(requests[0][1], "/api/task-recovery/scan")
        self.assertTrue(requests[0][2]["dry_run"])
        self.assertEqual(requests[0][2]["trigger"], "manual")
        self.assertEqual(requests[1][0], "GET")
        self.assertIn("/api/task-recovery/status", requests[1][1])
        self.assertIn("limit=7", requests[1][1])

    def test_url_live_scan_sends_dry_run_false(self) -> None:
        base = self._start_server()
        _, payload = self._run_json("--url", base, "--live")
        self.assertEqual(payload["mode"], "live_scan")
        post = next(r for r in self.server.requests if r[0] == "POST")
        self.assertFalse(post[2]["dry_run"])


# ---------------------------------------------------------------------------
# 5. Argument & error handling
# ---------------------------------------------------------------------------


class TestAuditCliErrors(_CliTestCase):
    def test_invalid_limit_type_exits_2(self) -> None:
        res = self._run_cli("--limit", "abc")
        self.assertEqual(res.returncode, 2)

    def test_out_of_range_min_age_exits_2(self) -> None:
        res = self._run_cli("--scan", "--min-age-minutes=2000")
        self.assertEqual(res.returncode, 2)
        res2 = self._run_cli("--scan", "--min-age-minutes=-5")
        self.assertEqual(res2.returncode, 2)

    def test_limit_is_clamped_not_rejected(self) -> None:
        res, payload = self._run_json("--limit", "99999")
        self.assertTrue(payload["ok"])
        self.assertEqual(res.returncode, 0)

    def test_unreachable_url_exits_1_with_json_error(self) -> None:
        res = self._run_cli("--url", "http://127.0.0.1:1", "--json")
        self.assertEqual(res.returncode, 1)
        try:
            payload = json.loads(res.stdout)
        except json.JSONDecodeError:
            self.fail(f"expected a JSON error object on stdout:\n{res.stdout[:400]}")
        self.assertFalse(payload["ok"])
        self.assertIn("error", payload)
        self.assertTrue(payload["error"])

    def test_unreachable_url_human_mode_errors_on_stderr(self) -> None:
        res = self._run_cli("--url", "http://127.0.0.1:1")
        self.assertEqual(res.returncode, 1)
        self.assertIn("error", res.stderr.lower())

    def test_url_rejects_bad_schemes_query_and_fragment(self) -> None:
        for bad_url in (
            "file:///etc/passwd",
            "ftp://127.0.0.1:4100",
            "http://127.0.0.1:4100?foo=bar",
            "http://127.0.0.1:4100#section",
            "http://",
        ):
            res = self._run_cli("--url", bad_url)
            self.assertEqual(res.returncode, 2, f"expected exit 2 for {bad_url!r}, got {res.returncode}: {res.stderr}")

    def test_live_default_paths_require_yes_confirmation(self) -> None:
        # Strip WOLFEPACK_TASK_* env overrides so the CLI resolves to default ~/.wolfepack paths.
        env = self._env()
        for key in (
            "WOLFEPACK_TASK_DROPS_LEDGER_PATH",
            "WOLFEPACK_TASK_DROPS_SUMMARY_PATH",
            "WOLFEPACK_TASK_RECOVERY_CONFIG_PATH",
            "WOLFEPACK_TASK_INTAKE_PATH",
        ):
            env.pop(key, None)
        res = self._run_cli("--live", env=env)
        self.assertEqual(res.returncode, 2, f"expected exit 2 without --yes, got {res.returncode}: {res.stderr}")
        self.assertIn("--yes", res.stderr)
        self.assertIn("ledger=", res.stderr)


# ---------------------------------------------------------------------------
# 6. Skill artifact
# ---------------------------------------------------------------------------


class TestTaskRecoverySkill(unittest.TestCase):
    def test_skill_exists_and_validates(self) -> None:
        self.assertTrue(SKILL_PATH.is_file(), f"missing {SKILL_PATH}")
        raw = SKILL_PATH.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "SKILL.md must not carry a BOM")
        self.assertNotIn(b"\r\n", raw, "SKILL.md must use LF line endings")

        spec = importlib.util.spec_from_file_location("sync_skills_under_test", str(SYNC_SKILLS_PATH))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        errors = module.validate_skill_dir(SKILL_DIR)
        self.assertEqual(errors, [], f"sync-skills validation failed: {errors}")

    def test_skill_frontmatter_name_matches_folder(self) -> None:
        text = SKILL_PATH.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\n"))
        frontmatter = text.split("---\n", 2)[1]
        self.assertIn("name: task-recovery", frontmatter)
        self.assertIn("description:", frontmatter)

    def test_skill_content_markers(self) -> None:
        text = SKILL_PATH.read_text(encoding="utf-8")
        for marker in (
            "task-recovery-audit.py",
            "/api/task-recovery/status",
            "[Auto-Recovered]",
            "[recovery-key:",
            "Drop Recovery Audit Drawer",
            "Zero-Drop Health KPI",
            "builtin-task-recovery",
            "<wolfepack-path>",
            "POST /api/task-recovery/scan",
            "PATCH /api/task-recovery/config",
        ):
            self.assertIn(marker, text, f"SKILL.md must mention {marker!r}")


# ---------------------------------------------------------------------------
# 7. AGENTS template section 12
# ---------------------------------------------------------------------------


class TestAgentsTemplateSection12(unittest.TestCase):
    def test_section_12_present_and_ordered(self) -> None:
        text = AGENTS_TEMPLATE.read_text(encoding="utf-8")
        idx_11 = text.find("## 11. Persistent Standing Rules Ledger")
        idx_12 = text.find("## 12. Zero-Drop Compaction & Task Recovery")
        idx_fast = text.find("## Fast Escalation")
        self.assertGreaterEqual(idx_11, 0)
        self.assertGreater(idx_12, idx_11, "section 12 must follow section 11")
        self.assertGreater(idx_fast, idx_12, "section 12 must precede Fast Escalation")

    def test_section_12_content(self) -> None:
        text = AGENTS_TEMPLATE.read_text(encoding="utf-8")
        for marker in (
            "builtin-task-recovery",
            "[Auto-Recovered]",
            "[recovery-key:",
            "task-recovery-audit.py",
            "skills/task-recovery/SKILL.md",
            "/api/task-recovery/status",
        ):
            self.assertIn(marker, text, f"AGENTS template must mention {marker!r}")


# ---------------------------------------------------------------------------
# 8. Living Guide (docs + guide.html + guide-app.js)
# ---------------------------------------------------------------------------


class TestLivingGuideArtifacts(unittest.TestCase):
    def test_glossary_parses_new_terms(self) -> None:
        _gc.clear_guide_content_cache()
        content = _gc.get_guide_content(glossary_path=GLOSSARY_MD, faq_path=FAQ_MD)
        self.assertTrue(content["ok"])
        terms = {t["slug"]: t for t in content["glossary"]["terms"]}
        for slug in NEW_GLOSSARY_SLUGS:
            self.assertIn(slug, terms, f"glossary.md must parse to slug {slug!r}")
            term = terms[slug]
            self.assertTrue(term["short_def"], f"{slug} needs a non-empty short_def")
            self.assertIn("Harness", term["category"])
        # see_also target referenced by the guide-app.js fallback entry.
        self.assertIn("absence-mode-cron-watchers", terms)

    def test_faq_parses_new_entries(self) -> None:
        _gc.clear_guide_content_cache()
        content = _gc.get_guide_content(glossary_path=GLOSSARY_MD, faq_path=FAQ_MD)
        entries = {e["slug"]: e for e in content["faq"]["entries"]}
        for slug in NEW_FAQ_SLUGS:
            self.assertIn(slug, entries, f"faq.md must parse to slug {slug!r}")
            entry = entries[slug]
            self.assertTrue(entry["question"])
            self.assertFalse(entry["question"].startswith('"'))
            self.assertTrue(entry["quick_fix"])
            self.assertIn("**Why this happens:**", entry["answer_md"])
            self.assertIn("**How to avoid it next time:**", entry["answer_md"])
            self.assertIn("Projects", entry["category"])

    def test_guide_html_references_new_terms(self) -> None:
        raw = GUIDE_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "guide.html must not carry a BOM")
        self.assertNotIn(b"\r\n", raw, "guide.html must use LF line endings")
        text = raw.decode("utf-8")
        for slug in NEW_GLOSSARY_SLUGS:
            self.assertIn(f'data-term="{slug}"', text, f"guide.html needs a term span for {slug}")
        for marker in (
            "Zero-Drop Health KPI",
            "Drop Recovery Audit Drawer",
            "builtin-task-recovery",
            "task-recovery-audit.py",
        ):
            self.assertIn(marker, text, f"guide.html must mention {marker!r}")

    def test_guide_app_js_fallbacks_cover_new_slugs(self) -> None:
        text = GUIDE_APP_JS.read_text(encoding="utf-8")
        for slug in NEW_GLOSSARY_SLUGS:
            self.assertIn(f'slug: "{slug}"', text, f"FALLBACK_GLOSSARY must cover {slug}")
        for slug in NEW_FAQ_SLUGS:
            self.assertIn(f'slug: "{slug}"', text, f"FALLBACK_FAQ must cover {slug}")

    def test_guide_app_js_passes_node_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        res = subprocess.run(
            [node, "--check", str(GUIDE_APP_JS)], capture_output=True, text=True, timeout=120
        )
        self.assertEqual(res.returncode, 0, f"guide-app.js syntax error:\n{res.stderr}")


if __name__ == "__main__":
    unittest.main(verbosity=2)