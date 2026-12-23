"""Hermetic verification suite for wp-fqr.2: Default Tasks/Beads Layout = Timeline Forecast Table UI.

Covers:
1. Static hygiene (UTF-8 no BOM, LF line endings), ``node --check`` on
   ``packages/wolfeden/js/beads-timeline.js`` and inline ``<script>`` blocks in
   ``packages/wolfeden/index.html``, and live static serving of
   ``GET /js/beads-timeline.js``.
2. Pure Node.js unit tests for every exported helper in
   ``packages/wolfeden/js/beads-timeline.js`` plus a source check confirming
   viewer-local ``Intl.DateTimeFormat`` formatting with no hardcoded PT zone.
3. Full-stack Playwright Chromium E2E tests (Dark & Light, Desktop 1280x860 +
   Mobile 390x844) backed by an isolated temp-dir server and a fake ``bd`` CLI
   executable returning realistic active, queued, blocked, epic, and closed
   beads with recent cycle-time samples.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox, launch_chromium_hermetic

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import fleet_planner as _fleet_planner  # noqa: E402
import server as _server  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

# Capture the real BeadsClient.list_beads before _HermeticE2EServerMixin patches it,
# so our E2E suite exercises the real BeadsClient subprocess path against fake_bd.py.
_ORIG_LIST_BEADS = _beads_store.BeadsClient.list_beads

INDEX_HTML = WOLFEDEN_DIR / "index.html"
TIMELINE_JS = WOLFEDEN_DIR / "js" / "beads-timeline.js"
NODE_AVAILABLE = shutil.which("node") is not None

RAW_ISO_Z_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?Z")

CONTRAST_CHECK_JS = """(selectors) => {
  const parseRgba = (s) => {
    if (!s || s === 'transparent') return [0, 0, 0, 0];
    const m = s.match(/rgba?\\((\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?)(?:,\\s*(\\d+(?:\\.\\d+)?))?\\)/);
    if (!m) return null;
    return [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]];
  };
  const parseGradBg = (bgImg) => {
    if (!bgImg || bgImg === 'none' || !bgImg.includes('gradient')) return null;
    const m = bgImg.match(/rgba?\\((\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?)(?:,\\s*(\\d+(?:\\.\\d+)?))?\\)/);
    if (!m) return null;
    return [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]];
  };
  const blend = (fg, bg) => {
    const a = fg[3];
    return [fg[0] * a + bg[0] * (1 - a), fg[1] * a + bg[1] * (1 - a), fg[2] * a + bg[2] * (1 - a), 1];
  };
  const isLight = document.documentElement.getAttribute('data-theme') === 'light';
  const baseBg = isLight ? [244, 238, 227, 1] : [22, 19, 17, 1];
  const effectiveBg = (el) => {
    const chain = [];
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const cs = getComputedStyle(cur);
      const c = parseRgba(cs.backgroundColor);
      if (c && c[3] > 0) chain.push(c);
      else {
        const g = parseGradBg(cs.backgroundImage);
        if (g && g[3] >= 0.85) chain.push(g);
      }
      cur = cur.parentElement;
    }
    let bg = baseBg;
    for (let i = chain.length - 1; i >= 0; i--) bg = blend(chain[i], bg);
    return bg;
  };
  const lum = (rgb) => {
    const [r, g, b] = rgb.slice(0, 3).map(v => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const ratio = (c1, c2) => {
    const l1 = lum(c1), l2 = lum(c2);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };
  const results = {};
  const missing = [];
  for (const sel of selectors) {
    const el = document.querySelector(sel);
    if (!el) {
      missing.push(sel);
      continue;
    }
    const cs = getComputedStyle(el);
    const fg = parseRgba(cs.color);
    if (!fg) {
      missing.push(sel);
      continue;
    }
    const bg = effectiveBg(el);
    const effFg = fg[3] < 1 ? blend(fg, bg) : fg;
    results[sel] = +ratio(effFg, bg).toFixed(2);
  }
  return { results, missing };
}"""

FAKE_BD_SCRIPT = """import json, os, sys

def load_beads():
    path = os.environ.get("FAKE_BD_DATA_FILE", "")
    if not path or not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, list) else []

args = sys.argv[1:]
if not args or args[0] in ("--version", "version"):
    print("bd 1.4.0 (fake)")
    sys.exit(0)

cmd = args[0]
beads = load_beads()

if cmd == "list":
    status_filter = None
    if "--status" in args:
        idx = args.index("--status")
        if idx + 1 < len(args):
            status_filter = args[idx + 1].strip().lower()
    include_all = "--all" in args
    out = []
    for b in beads:
        st = str(b.get("status") or "").strip().lower()
        if status_filter is not None and st != status_filter:
            continue
        if status_filter is None and not include_all and st in ("closed", "done"):
            continue
        out.append(b)
    if "--limit" in args:
        idx = args.index("--limit")
        if idx + 1 < len(args):
            try:
                out = out[: int(args[idx + 1])]
            except ValueError:
                pass
    print(json.dumps(out))
    sys.exit(0)

if cmd == "ready":
    out = [
        b for b in beads
        if str(b.get("status") or "").strip().lower() == "open"
        and str(b.get("issue_type") or "task").strip().lower() != "epic"
    ]
    print(json.dumps(out))
    sys.exit(0)

if cmd == "show" and len(args) >= 2:
    target = args[1]
    for b in beads:
        if str(b.get("id") or "") == target:
            print(json.dumps([b]))
            sys.exit(0)
    sys.stderr.write(f"Error: issue not found: {target}\\n")
    sys.exit(1)

sys.stderr.write(f"Error: unsupported fake bd command: {args}\\n")
sys.exit(2)
"""


def _iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_inline_scripts(html_text: str) -> str:
    blocks = [
        m.group(1)
        for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html_text, re.S)
    ]
    return "\n;\n".join(blocks)


def _build_seeded_beads(now_utc: datetime.datetime | None = None) -> list[dict]:
    """Build deterministic beads where current_betas=2 -> 3 or 4 yields real pull-forward.

    Schedule math with current_betas=2:
    - wp-t-1 (in_progress, P0, 60m) + wp-t-2..wp-t-5 (open, 30m each) + wp-t-6 (blocked on wp-t-2, 25m)
    - DAG critical path is wp-t-1 (~58m remaining > wp-t-2 -> wp-t-6 at 55m).
    - Increasing concurrency 2 -> 3 -> 4 pulls queued and blocked beads forward measurably.
    - Closed beads wp-t-c1..c3 all sit within the last 7 days with started_at/closed_at so
      calibration_samples == 3 and calibration_ratio == 1.0 (median of 1.10, 0.933, 1.00).
    """
    now = now_utc or datetime.datetime.now(datetime.timezone.utc)
    return [
        {
            "id": "wp-t-epic",
            "title": "Timeline Forecast Initiative",
            "issue_type": "epic",
            "status": "open",
            "priority": 1,
            "labels": ["initiative"],
            "created_at": _iso_utc(now - datetime.timedelta(days=10)),
            "updated_at": _iso_utc(now - datetime.timedelta(hours=1)),
        },
        {
            "id": "wp-t-1",
            "title": "Critical path active work",
            "issue_type": "task",
            "status": "in_progress",
            "priority": 0,
            "parent": "wp-t-epic",
            "estimated_minutes": 60,
            "started_at": _iso_utc(now - datetime.timedelta(minutes=2)),
            "created_at": _iso_utc(now - datetime.timedelta(hours=4)),
            "updated_at": _iso_utc(now - datetime.timedelta(minutes=2)),
        },
        {
            "id": "wp-t-2",
            "title": "Upstream queued API schema",
            "issue_type": "task",
            "status": "open",
            "priority": 1,
            "parent": "wp-t-epic",
            "estimated_minutes": 30,
            "created_at": _iso_utc(now - datetime.timedelta(hours=3)),
            "updated_at": _iso_utc(now - datetime.timedelta(minutes=30)),
        },
        {
            "id": "wp-t-3",
            "title": "Queued worker batching",
            "issue_type": "task",
            "status": "open",
            "priority": 1,
            "parent": "wp-t-epic",
            "estimated_minutes": 30,
            "created_at": _iso_utc(now - datetime.timedelta(hours=3)),
            "updated_at": _iso_utc(now - datetime.timedelta(minutes=25)),
        },
        {
            "id": "wp-t-4",
            "title": "Queued horizon tooltip polish",
            "issue_type": "task",
            "status": "open",
            "priority": 2,
            "parent": "wp-t-epic",
            "estimated_minutes": 30,
            "created_at": _iso_utc(now - datetime.timedelta(hours=2)),
            "updated_at": _iso_utc(now - datetime.timedelta(minutes=20)),
        },
        {
            "id": "wp-t-5",
            "title": "Queued summary pill formatting",
            "issue_type": "task",
            "status": "open",
            "priority": 2,
            "parent": "wp-t-epic",
            "estimated_minutes": 30,
            "created_at": _iso_utc(now - datetime.timedelta(hours=2)),
            "updated_at": _iso_utc(now - datetime.timedelta(minutes=15)),
        },
        {
            "id": "wp-t-6",
            "title": "Blocked downstream UI wiring",
            "issue_type": "task",
            "status": "blocked",
            "priority": 2,
            "parent": "wp-t-epic",
            "estimated_minutes": 25,
            "dependencies": [
                {"depends_on_id": "wp-t-2", "type": "blocks", "status": "open"},
            ],
            "created_at": _iso_utc(now - datetime.timedelta(hours=2)),
            "updated_at": _iso_utc(now - datetime.timedelta(minutes=10)),
        },
        {
            "id": "wp-t-c1",
            "title": "Closed forecast engine baseline",
            "issue_type": "task",
            "status": "closed",
            "priority": 1,
            "parent": "wp-t-epic",
            "estimated_minutes": 20,
            "started_at": _iso_utc(now - datetime.timedelta(days=1, minutes=22)),
            "closed_at": _iso_utc(now - datetime.timedelta(days=1)),
            "created_at": _iso_utc(now - datetime.timedelta(days=2)),
            "updated_at": _iso_utc(now - datetime.timedelta(days=1)),
        },
        {
            "id": "wp-t-c2",
            "title": "Closed dependency parser fix",
            "issue_type": "task",
            "status": "closed",
            "priority": 2,
            "parent": "wp-t-epic",
            "estimated_minutes": 30,
            "started_at": _iso_utc(now - datetime.timedelta(days=2, minutes=28)),
            "closed_at": _iso_utc(now - datetime.timedelta(days=2)),
            "created_at": _iso_utc(now - datetime.timedelta(days=3)),
            "updated_at": _iso_utc(now - datetime.timedelta(days=2)),
        },
        {
            "id": "wp-t-c3",
            "title": "Closed layout persistence draft",
            "issue_type": "task",
            "status": "closed",
            "priority": 2,
            "parent": "wp-t-epic",
            "estimated_minutes": 25,
            "started_at": _iso_utc(now - datetime.timedelta(days=3, minutes=25)),
            "closed_at": _iso_utc(now - datetime.timedelta(days=3)),
            "created_at": _iso_utc(now - datetime.timedelta(days=4)),
            "updated_at": _iso_utc(now - datetime.timedelta(days=3)),
        },
    ]


class _TimelineHermeticMixin(_HermeticE2EServerMixin):
    """Extends ``_HermeticE2EServerMixin`` with a real fake ``bd`` CLI and seeded beads."""

    def setUp(self):
        self._setup_hermetic_server()
        self.seeded_beads = _build_seeded_beads()

        self.fake_bd_path = self.root / "fake_bd.py"
        self.fake_bd_path.write_text(FAKE_BD_SCRIPT, encoding="utf-8", newline="\n")

        self.fake_bd_data_path = self.root / "fake_bd_data.json"
        self._write_json(self.fake_bd_data_path, self.seeded_beads)

        for key, value in (
            ("WOLFEPACK_BD_BIN", str(self.fake_bd_path)),
            ("FAKE_BD_DATA_FILE", str(self.fake_bd_data_path)),
        ):
            old = os.environ.get(key)

            def _restore(key=key, old=old):
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old

            self._stack.callback(_restore)
            os.environ[key] = value

        # Use the real BeadsClient.list_beads so /api/beads runs fake_bd.py end-to-end.
        self._patch(_beads_store.BeadsClient, "list_beads", _ORIG_LIST_BEADS)
        self._patch(_server, "_list_beads_for_fleet", lambda *a, **kw: list(self.seeded_beads))
        # Pin current_betas=2 deterministically so initial what_if_betas=3 -> "+"=4 -> "-"=3.
        self._patch(
            _fleet_planner.FleetPlannerService,
            "get_eta_context",
            lambda self_fp, *, demo_mode=False: {
                "speed_factor": 1.0,
                "saturation_factor": 1.0,
                "model_speed_factor": 1.0,
                "active_betas": 1,
                "active_basalt_pups": 0,
                "basalt_slot_cap": 2,
                "basalt_online": True,
                "allow_openrouter_spillover": False,
                "beta_parallelism": 2,
                "current_betas": 2,
                "default_what_if_betas": 3,
                "max_what_if_betas": 12,
                "computed_at": _iso_utc(datetime.datetime.now(datetime.timezone.utc)),
            },
        )
        _beads_store.clear_beads_read_cache()
        self._clear_all_caches()

    def tearDown(self):
        _beads_store.clear_beads_read_cache()
        super().tearDown()


class TestBeadsTimelineStaticAndRoute(_TimelineHermeticMixin, unittest.TestCase):
    """Static hygiene, syntax checks, and HTTP serving check for /js/beads-timeline.js."""

    def test_static_route_serves_beads_timeline_js(self):
        req = urllib.request.Request(f"{self.base_url}/js/beads-timeline.js", method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
            ctype = resp.headers.get("Content-Type", "")
            body = resp.read().decode("utf-8")
        self.assertEqual(status, 200)
        self.assertIn("application/javascript", ctype)
        self.assertIn("WolfeDenBeadsTimeline", body)

    @unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
    def test_utf8_no_bom_lf_and_node_check(self):
        for path in (TIMELINE_JS, INDEX_HTML):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

        proc_mod = subprocess.run(
            ["node", "--check", str(TIMELINE_JS)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(
            proc_mod.returncode,
            0,
            f"node --check failed on {TIMELINE_JS.name}:\n{proc_mod.stderr}",
        )

        inline_js = _extract_inline_scripts(INDEX_HTML.read_text(encoding="utf-8"))
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", newline="\n", delete=False) as tf:
            tf.write(inline_js)
            tmp_path = pathlib.Path(tf.name)
        try:
            proc_idx = subprocess.run(
                ["node", "--check", str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(
                proc_idx.returncode,
                0,
                f"node --check failed on index.html inline scripts:\n{proc_idx.stderr}",
            )
        finally:
            tmp_path.unlink(missing_ok=True)


@unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
class TestBeadsTimelineJSUnitHelpers(unittest.TestCase):
    """Pure Node.js unit tests for exported helpers in packages/wolfeden/js/beads-timeline.js."""

    def test_beads_timeline_source_uses_intl_and_no_hardcoded_pt(self):
        src = TIMELINE_JS.read_text(encoding="utf-8")
        self.assertIn("Intl.DateTimeFormat", src)
        self.assertIn("timeZoneName", src)
        self.assertNotIn("America/Los_Angeles", src)
        self.assertIsNone(re.search(r"\bPT\b", src), "beads-timeline.js must not hardcode PT timezone")

    def test_exported_pure_helpers(self):
        script = f"""
const assert = require("assert");
const tl = require({json.dumps(str(TIMELINE_JS))});

// normalizeLayout
assert.strictEqual(tl.normalizeLayout(""), "timeline");
assert.strictEqual(tl.normalizeLayout(null), "timeline");
assert.strictEqual(tl.normalizeLayout(undefined), "timeline");
assert.strictEqual(tl.normalizeLayout("unknown"), "timeline");
assert.strictEqual(tl.normalizeLayout("board"), "board");
assert.strictEqual(tl.normalizeLayout("agents"), "agents");
assert.strictEqual(tl.normalizeLayout("dag"), "dag");
assert.strictEqual(tl.normalizeLayout("timeline"), "timeline");
assert.strictEqual(tl.normalizeLayout("  BOARD  "), "board");

// clampWhatIfBetas
assert.strictEqual(tl.clampWhatIfBetas(0, 3), 1);
assert.strictEqual(tl.clampWhatIfBetas(-5, 3), 1);
assert.strictEqual(tl.clampWhatIfBetas(99, 3), 12);
assert.strictEqual(tl.clampWhatIfBetas(13, 3), 12);
assert.strictEqual(tl.clampWhatIfBetas(NaN, 4), 4);
assert.strictEqual(tl.clampWhatIfBetas(Infinity, 5), 5);
assert.strictEqual(tl.clampWhatIfBetas("not-a-num", 2), 2);
assert.strictEqual(tl.clampWhatIfBetas(null, 6), 6);
assert.strictEqual(tl.clampWhatIfBetas(undefined, 7), 7);
assert.strictEqual(tl.clampWhatIfBetas("", 3), 3);
assert.strictEqual(tl.clampWhatIfBetas(3.6, 2), 4);

// formatLocalFinishTime
const validIso = "2026-12-20T23:15:00Z";
const formattedSameDay = tl.formatLocalFinishTime(validIso, {{ nowMs: Date.parse("2026-12-20T20:00:00Z") }});
assert.ok(typeof formattedSameDay === "string" && formattedSameDay.length > 0);
assert.ok(!/Z$/.test(formattedSameDay), "must not return raw Z suffix: " + formattedSameDay);
assert.ok(/\\d{{1,2}}:\\d{{2}}/.test(formattedSameDay), "expected HH:MM: " + formattedSameDay);
assert.ok(/[A-Z]{{2,5}}|GMT[+-]?\\d*/.test(formattedSameDay), "expected timezone token: " + formattedSameDay);
const formattedOtherDay = tl.formatLocalFinishTime(validIso, {{ nowMs: Date.parse("2026-12-10T20:00:00Z") }});
assert.ok(typeof formattedOtherDay === "string" && formattedOtherDay.length > 0);
assert.ok(!/Z$/.test(formattedOtherDay), "must not return raw Z suffix: " + formattedOtherDay);
assert.strictEqual(tl.formatLocalFinishTime(null), "\\u2014");
assert.strictEqual(tl.formatLocalFinishTime(undefined), "\\u2014");
assert.strictEqual(tl.formatLocalFinishTime(""), "\\u2014");
assert.strictEqual(tl.formatLocalFinishTime("not-a-date"), "\\u2014");

// formatDurationMin & formatPullForwardDelta
assert.strictEqual(tl.formatDurationMin(0), "0m");
assert.strictEqual(tl.formatDurationMin(-2), "0m");
assert.strictEqual(tl.formatDurationMin(0.4), "<1m");
assert.strictEqual(tl.formatDurationMin(18), "18m");
assert.strictEqual(tl.formatDurationMin(60), "1h");
assert.strictEqual(tl.formatDurationMin(75), "1h 15m");
assert.strictEqual(tl.formatPullForwardDelta(0), "");
assert.strictEqual(tl.formatPullForwardDelta(0.01), "");
assert.strictEqual(tl.formatPullForwardDelta(12.4), "-12m");
assert.strictEqual(tl.formatPullForwardDelta(75), "-1h 15m");

// computeHorizonBarGeometry
const gInFlight = tl.computeHorizonBarGeometry({{
  schedule_state: "in_flight",
  duration_min: 30,
  current_start_offset_min: 0,
  current_end_offset_min: 30,
  what_if_start_offset_min: 0,
  what_if_end_offset_min: 30,
  pull_forward_min: 0,
}}, 100);
assert.strictEqual(gInFlight.state, "in_flight");
assert.strictEqual(gInFlight.hasPullForward, false);
assert.ok(gInFlight.curLeftPct >= 0 && gInFlight.curLeftPct <= 100);
assert.ok(gInFlight.curWidthPct > 0 && gInFlight.curWidthPct <= 100);

const gQueued = tl.computeHorizonBarGeometry({{
  schedule_state: "queued",
  duration_min: 30,
  current_start_offset_min: 50,
  current_end_offset_min: 80,
  what_if_start_offset_min: 20,
  what_if_end_offset_min: 50,
  pull_forward_min: 30,
}}, 100);
assert.strictEqual(gQueued.state, "queued");
assert.strictEqual(gQueued.hasPullForward, true);
assert.ok(gQueued.savedLeftPct > 0 && gQueued.savedLeftPct <= 100);
assert.ok(gQueued.savedWidthPct > 0 && gQueued.savedWidthPct <= 100);
assert.strictEqual(gQueued.wiLeftPct, 20);
assert.strictEqual(gQueued.wiWidthPct, 30);
assert.strictEqual(gQueued.savedLeftPct, 50);
assert.strictEqual(gQueued.savedWidthPct, 30);

const gBlocked = tl.computeHorizonBarGeometry({{
  schedule_state: "blocked",
  duration_min: 25,
  current_start_offset_min: 120,
  current_end_offset_min: 160,
  what_if_start_offset_min: 60,
  what_if_end_offset_min: 95,
  pull_forward_min: 65,
}}, 100);
assert.strictEqual(gBlocked.state, "blocked");
assert.strictEqual(gBlocked.hasPullForward, true);
assert.ok(gBlocked.curLeftPct >= 0 && gBlocked.curLeftPct + gBlocked.curWidthPct <= 100.01);
assert.ok(gBlocked.savedLeftPct >= 0 && gBlocked.savedLeftPct + gBlocked.savedWidthPct <= 100.01);
assert.ok(gBlocked.savedWidthPct > 0);

// formatCalibrationBadge
const calGood = tl.formatCalibrationBadge({{ calibration_samples: 4, calibration_ratio: 1.05 }});
assert.strictEqual(calGood.tone, "good");
assert.ok(calGood.text.includes("1.05\\u00d7"));
assert.ok(calGood.text.includes("4 closed"));
const calWarn = tl.formatCalibrationBadge({{ calibration_samples: 3, calibration_ratio: 1.45 }});
assert.strictEqual(calWarn.tone, "warn");
assert.ok(calWarn.text.includes("1.45\\u00d7"));
const calZero = tl.formatCalibrationBadge({{ calibration_samples: 0, calibration_ratio: null }});
assert.strictEqual(calZero.tone, "neutral");
assert.ok(calZero.text.includes("p35 priors"));

// partitionTimelineBeads
const part = tl.partitionTimelineBeads([
  {{ id: "ep-1", issue_type: "epic", status: "open", priority: 0 }},
  {{ id: "q-1", issue_type: "task", status: "open", priority: 1, wolfeden: {{ eta: {{ schedule_state: "queued", current_start_offset_min: 20, current_end_offset_min: 50 }} }} }},
  {{ id: "b-1", issue_type: "task", status: "blocked", priority: 2, wolfeden: {{ eta: {{ schedule_state: "blocked", current_start_offset_min: 40, current_end_offset_min: 65 }} }} }},
  {{ id: "f-1", issue_type: "task", status: "in_progress", priority: 0, wolfeden: {{ eta: {{ schedule_state: "in_flight", current_start_offset_min: 0, current_end_offset_min: 30 }} }} }},
  {{ id: "c-old", issue_type: "task", status: "closed", closed_at: "2026-12-18T10:00:00Z" }},
  {{ id: "c-new", issue_type: "task", status: "closed", closed_at: "2026-12-20T10:00:00Z" }},
]);
assert.deepStrictEqual(part.active.map(x => x.id), ["f-1", "q-1", "b-1"]);
assert.deepStrictEqual(part.closed.map(x => x.id), ["c-new", "c-old"]);

// mergeTimelineSummaries (multi-project merge + empty fallback synthesis)
const merged = tl.mergeTimelineSummaries([
  {{
    generated_at_utc: "2026-12-20T22:00:00Z",
    current_betas: 2,
    what_if_betas: 3,
    current_finish_utc: "2026-12-20T23:00:00Z",
    what_if_finish_utc: "2026-12-20T22:45:00Z",
    total_pull_forward_min: 15,
    horizon_min: 60,
    calibration_ratio: 1.0,
    calibration_samples: 2,
    critical_path_ids: ["a-1", "a-2"],
  }},
  {{
    generated_at_utc: "2026-12-20T22:05:00Z",
    current_betas: 2,
    what_if_betas: 3,
    current_finish_utc: "2026-12-20T23:30:00Z",
    what_if_finish_utc: "2026-12-20T23:00:00Z",
    total_pull_forward_min: 30,
    horizon_min: 90,
    calibration_ratio: 1.5,
    calibration_samples: 2,
    critical_path_ids: ["a-2", "b-1"],
  }},
]);
assert.strictEqual(merged.current_finish_utc, "2026-12-20T23:30:00Z");
assert.strictEqual(merged.what_if_finish_utc, "2026-12-20T23:00:00Z");
assert.strictEqual(merged.horizon_min, 90);
assert.strictEqual(merged.total_pull_forward_min, 30);
assert.strictEqual(merged.calibration_samples, 4);
assert.strictEqual(merged.calibration_ratio, 1.25);
assert.deepStrictEqual(merged.critical_path_ids, ["a-1", "a-2", "b-1"]);

const fallback = tl.mergeTimelineSummaries([], [
  {{
    id: "x-1",
    issue_type: "task",
    status: "open",
    wolfeden: {{
      eta: {{
        current_finish_utc: "2026-12-20T23:40:00Z",
        what_if_finish_utc: "2026-12-20T23:10:00Z",
        current_end_offset_min: 100,
        what_if_end_offset_min: 70,
        current_betas: 2,
        what_if_betas: 4,
        is_critical_path: true,
      }},
    }},
  }},
]);
assert.strictEqual(fallback.current_finish_utc, "2026-12-20T23:40:00Z");
assert.strictEqual(fallback.what_if_finish_utc, "2026-12-20T23:10:00Z");
assert.strictEqual(fallback.total_pull_forward_min, 30);
assert.strictEqual(fallback.horizon_min, 100);
assert.strictEqual(fallback.what_if_betas, 4);
assert.deepStrictEqual(fallback.critical_path_ids, ["x-1"]);

// escapeHtml
assert.strictEqual(tl.escapeHtml("<script>&\\\"'"), "&lt;script&gt;&amp;&quot;&#39;");
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, f"beads-timeline.js unit tests failed:\n{proc.stderr}\n{proc.stdout}")


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestBeadsTimelinePlaywrightE2E(_TimelineHermeticMixin, unittest.TestCase):
    """Full-stack Chromium Dark & Light E2E verification for the Timeline Forecast UI."""

    def _open_tasks_view(self, page):
        page.click('#navTabs [data-view="command"]')
        page.click('#commandSidebar [data-view="tasks"]')
        page.wait_for_selector("#beadsLayoutTabs", state="visible", timeout=15000)

    def _verify_contrast_and_overflow(self, page, theme: str):
        overflow = page.evaluate(
            """() => {
                const tl = document.getElementById('beadsTimelineView');
                return {
                    docScroll: document.documentElement.scrollWidth,
                    docClient: document.documentElement.clientWidth,
                    tlScroll: tl ? tl.scrollWidth : 0,
                    tlClient: tl ? tl.clientWidth : 0,
                };
            }"""
        )
        self.assertLessEqual(
            overflow["docScroll"],
            overflow["docClient"],
            f"[{theme}] desktop document horizontal overflow: {overflow}",
        )
        self.assertLessEqual(
            overflow["tlScroll"],
            overflow["tlClient"],
            f"[{theme}] desktop #beadsTimelineView horizontal overflow: {overflow}",
        )

        selectors = [
            ".btl-pill-value",
            ".btl-pill-label",
            ".btl-stepper-val",
            ".btl-id-mono",
            ".btl-cp-badge",
            ".btl-state-chip.state-in_flight",
            ".btl-state-chip.state-queued",
            ".btl-state-chip.state-blocked",
            ".btl-dep-chip",
            ".btl-delta-badge.is-faster",
            ".btl-calibration-pill",
        ]
        probe = page.evaluate(CONTRAST_CHECK_JS, selectors)
        self.assertEqual(
            probe["missing"],
            [],
            f"[{theme}] missing selectors for WCAG contrast check: {probe['missing']}",
        )
        for sel, ratio in probe["results"].items():
            self.assertGreaterEqual(
                ratio,
                4.5,
                f"[{theme}] WCAG AA contrast failed for {sel}: {ratio}:1 (min 4.5:1)",
            )

    def test_timeline_default_layout_stepper_table_show_closed_contrast_and_mobile(self):
        # Verify API enrichment directly first so any backend mismatch fails clearly.
        _, api_status, api_payload = self._http_request(
            "GET",
            "/api/beads?project_id=proj_smoke&enriched=1&what_if_betas=4",
        )
        self.assertEqual(api_status, 200)
        self.assertTrue(api_payload.get("ok"))
        summary = api_payload.get("timeline_summary") or {}
        self.assertGreaterEqual(summary.get("calibration_samples", 0), 3, summary)
        self.assertIsNotNone(summary.get("calibration_ratio"), summary)
        self.assertGreater(summary.get("total_pull_forward_min", 0), 0, summary)

        with sync_playwright() as p:
            browser = launch_chromium_hermetic(p, headless=True)
            try:
                # 1. Desktop Dark & Light E2E verification (1280x860).
                for theme in ("dark", "light"):
                    ctx = browser.new_context(viewport={"width": 1280, "height": 860})
                    if theme == "light":
                        ctx.add_init_script(
                            "if (window.self === window.top) { try { localStorage.setItem('wolfeden_theme', 'light'); } catch (_) {} }"
                        )
                    else:
                        ctx.add_init_script(
                            "if (window.self === window.top) { try { localStorage.setItem('wolfeden_theme', 'dark'); } catch (_) {} }"
                        )
                    page = ctx.new_page()
                    page_errors: list[str] = []
                    bad_http: list[str] = []
                    beads_requests: list[str] = []

                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.on(
                        "response",
                        lambda resp: bad_http.append(f"{resp.status} {resp.url}") if resp.status >= 400 else None,
                    )
                    page.on(
                        "request",
                        lambda req: beads_requests.append(req.url) if "/api/beads?" in req.url else None,
                    )

                    try:
                        page.goto(self.base_url + "/", wait_until="domcontentloaded")
                        page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                        # wp-06a.22: #beadsLayoutTabs is a Power-tier control
                        # hidden under the Standard default; switch to Power
                        # User so the timeline/board tab walkthrough works.
                        page.evaluate("() => { if (window.WolfeDenUiMode) window.WolfeDenUiMode.setUiMode('power'); }")
                        self.assertEqual(
                            page.evaluate("() => document.documentElement.getAttribute('data-theme') || 'dark'"),
                            theme,
                        )

                        # Fresh context defaults to Timeline layout.
                        self._open_tasks_view(page)
                        page.wait_for_selector("#beadsTimelineTable tbody tr.btl-row", state="visible", timeout=15000)

                        tab_order = page.evaluate(
                            "() => Array.from(document.querySelectorAll('#beadsLayoutTabs .beads-layout-tab')).map(b => b.getAttribute('data-beads-layout'))"
                        )
                        self.assertEqual(tab_order, ["timeline", "board", "agents", "dag"])
                        self.assertEqual(
                            page.locator('#beadsLayoutTabs [data-beads-layout="timeline"]').get_attribute("aria-selected"),
                            "true",
                        )
                        self.assertTrue(page.locator("#beadsTimelineView").is_visible())
                        self.assertFalse(page.locator("#beadsKanbanBoard").is_visible())

                        # Full interaction flow on Dark pass; layout persistence, stepper, table,
                        # row click -> #bead=<id>, closed footer, and contrast checked cleanly.
                        if theme == "dark":
                            # Persist Board layout across reload, then switch back to Timeline.
                            page.click('#beadsLayoutTabs [data-beads-layout="board"]')
                            page.wait_for_selector("#beadsKanbanBoard .bead-card", state="visible", timeout=10000)
                            self.assertFalse(page.locator("#beadsTimelineView").is_visible())
                            self.assertEqual(
                                page.evaluate("() => localStorage.getItem('wolfeden_beads_layout_v1')"),
                                "board",
                            )
                            page.reload(wait_until="domcontentloaded")
                            page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                            self._open_tasks_view(page)
                            page.wait_for_selector("#beadsKanbanBoard .bead-card", state="visible", timeout=15000)
                            self.assertEqual(
                                page.locator('#beadsLayoutTabs [data-beads-layout="board"]').get_attribute("aria-selected"),
                                "true",
                            )
                            page.click('#beadsLayoutTabs [data-beads-layout="timeline"]')
                            page.wait_for_selector("#beadsTimelineTable tbody tr.btl-row", state="visible", timeout=10000)
                            self.assertEqual(
                                page.evaluate("() => localStorage.getItem('wolfeden_beads_layout_v1')"),
                                "timeline",
                            )

                        # Header summary pills render viewer-local finish timestamps (no raw ISO Z).
                        cur_pill = page.locator("#beadsTimelineCurrentPill .btl-pill-value").inner_text().strip()
                        wi_pill = page.locator("#beadsTimelineWhatIfPill .btl-pill-value").inner_text().strip()
                        self.assertTrue(cur_pill and cur_pill != "All clear", cur_pill)
                        self.assertTrue(wi_pill and wi_pill != "All clear", wi_pill)
                        self.assertIsNone(RAW_ISO_Z_RE.search(cur_pill), cur_pill)
                        self.assertIsNone(RAW_ISO_Z_RE.search(wi_pill), wi_pill)

                        # Stepper starts at 3 Betas -> click "+" -> what_if_betas=4 fires -> pull-forward renders.
                        self.assertEqual(page.locator("#beadsWhatIfValue").inner_text().strip(), "3 Betas")
                        req_before_inc = len(beads_requests)
                        page.click("#beadsWhatIfIncBtn")
                        page.wait_for_function(
                            "() => document.getElementById('beadsWhatIfValue')?.textContent.trim() === '4 Betas'",
                            timeout=10000,
                        )
                        inc_reqs = beads_requests[req_before_inc:]
                        self.assertTrue(
                            any("enriched=1" in u and "what_if_betas=4" in u for u in inc_reqs),
                            f"[{theme}] expected enriched=1 & what_if_betas=4 request, got {inc_reqs}",
                        )
                        page.wait_for_selector('.btl-bar-saved[data-bar-state="pulled-forward"]', state="visible", timeout=10000)
                        delta_texts = page.locator(".btl-delta-badge.is-faster").all_inner_texts()
                        self.assertTrue(any(re.search(r"-\d+m|-\d+h", t) for t in delta_texts), delta_texts)

                        # 5 table column headers + status dots, CP badge, state chips, blocking dep chip, Gantt bars.
                        headers = [
                            t.strip()
                            for t in page.locator("#beadsTimelineTable thead th").all_text_contents()
                        ]
                        self.assertEqual(headers, ["Bead", "Work", "Schedule Horizon", "Current ETA", "What-If ETA"])
                        self.assertGreaterEqual(page.locator(".btl-status-dot").count(), 6)
                        self.assertGreaterEqual(page.locator('.btl-cp-badge[data-critical-path="1"]').count(), 1)
                        self.assertGreaterEqual(page.locator(".btl-state-chip.state-in_flight").count(), 1)
                        self.assertGreaterEqual(page.locator(".btl-state-chip.state-queued").count(), 4)
                        self.assertGreaterEqual(page.locator(".btl-state-chip.state-blocked").count(), 1)
                        dep_chip = page.locator('.btl-dep-chip[data-focus-bead="wp-t-2"]')
                        self.assertEqual(dep_chip.count(), 1)
                        self.assertIn("Blocked by wp-t-2", dep_chip.inner_text())
                        self.assertGreaterEqual(page.locator('.btl-bar[data-bar-state="in_flight"]').count(), 1)
                        self.assertGreaterEqual(page.locator('.btl-bar[data-bar-state="queued"]').count(), 1)
                        self.assertGreaterEqual(page.locator('.btl-bar[data-bar-state="blocked"]').count(), 1)
                        self.assertGreaterEqual(page.locator('.btl-bar-saved[data-bar-state="pulled-forward"]').count(), 1)

                        # Desktop WCAG AA contrast (>= 4.5:1) + zero horizontal overflow.
                        self._verify_contrast_and_overflow(page, theme)

                        if theme == "dark":
                            # Stepper "-" fires what_if_betas=3 and restores "3 Betas".
                            req_before_dec = len(beads_requests)
                            page.click("#beadsWhatIfDecBtn")
                            page.wait_for_function(
                                "() => document.getElementById('beadsWhatIfValue')?.textContent.trim() === '3 Betas'",
                                timeout=10000,
                            )
                            dec_reqs = beads_requests[req_before_dec:]
                            self.assertTrue(
                                any("enriched=1" in u and "what_if_betas=3" in u for u in dec_reqs),
                                f"[{theme}] expected enriched=1 & what_if_betas=3 request, got {dec_reqs}",
                            )

                            # Out-of-order stepper guard: clicking "+" twice (3 -> 4 -> 5) while the
                            # what_if_betas=4 response lands AFTER what_if_betas=5 must NOT overwrite
                            # the 5-Beta forecast with stale 4-Beta data.
                            page.evaluate(
                                """() => {
                                    window.__origFetchForSeqTest = window.fetch.bind(window);
                                    window.__releaseStale4 = null;
                                    window.__stale4Released = false;
                                    window.__saw5Done = false;
                                    window.fetch = function(input, init) {
                                        const url = typeof input === 'string' ? input : (input && input.url) || '';
                                        if (url.includes('/api/beads') && url.includes('what_if_betas=4')) {
                                            return window.__origFetchForSeqTest(input, init).then(async (resp) => {
                                                const body = await resp.json();
                                                if (body && body.timeline_summary) {
                                                    body.timeline_summary.total_pull_forward_min = 999;
                                                }
                                                await new Promise((resolve) => { window.__releaseStale4 = resolve; });
                                                window.__stale4Released = true;
                                                return new Response(JSON.stringify(body), {
                                                    status: resp.status,
                                                    headers: { 'Content-Type': 'application/json' },
                                                });
                                            });
                                        }
                                        if (url.includes('/api/beads') && url.includes('what_if_betas=5')) {
                                            return window.__origFetchForSeqTest(input, init).then((resp) => {
                                                window.__saw5Done = true;
                                                return resp;
                                            });
                                        }
                                        return window.__origFetchForSeqTest(input, init);
                                    };
                                }"""
                            )
                            try:
                                page.click("#beadsWhatIfIncBtn")
                                page.click("#beadsWhatIfIncBtn")
                                page.wait_for_function(
                                    "() => window.__saw5Done === true && typeof window.__releaseStale4 === 'function'",
                                    timeout=10000,
                                )
                                page.wait_for_function(
                                    "() => document.getElementById('beadsWhatIfValue')?.textContent.trim() === '5 Betas'",
                                    timeout=10000,
                                )
                                page.evaluate("() => { if (window.__releaseStale4) window.__releaseStale4(); }")
                                page.wait_for_function("() => window.__stale4Released === true", timeout=5000)
                                page.wait_for_timeout(150)
                                self.assertEqual(
                                    page.locator("#beadsWhatIfValue").inner_text().strip(),
                                    "5 Betas",
                                )
                                delta_after_stale = page.locator("#beadsTimelineTotalDelta").inner_text().strip()
                                self.assertNotIn(
                                    "16h 39m",
                                    delta_after_stale,
                                    f"stale 4-Beta sentinel leaked into DOM: {delta_after_stale}",
                                )
                            finally:
                                page.evaluate(
                                    """() => {
                                        if (window.__origFetchForSeqTest) {
                                            window.fetch = window.__origFetchForSeqTest;
                                            delete window.__origFetchForSeqTest;
                                        }
                                    }"""
                                )

                            # Active row click -> #bead=wp-t-1 & #beadShowView visible -> Back returns to Tasks.
                            page.click('tr.btl-row[data-bead-id="wp-t-1"]')
                            page.wait_for_function(
                                "() => window.location.hash.includes('#bead=wp-t-1') && getComputedStyle(document.getElementById('beadShowView')).display !== 'none'",
                                timeout=10000,
                            )
                            page.click("#beadShowBackBtn")
                            page.wait_for_selector("#beadsTimelineTable tbody tr.btl-row", state="visible", timeout=10000)

                            # Collapsible Closed (Recent) footer + calibration ratio pill.
                            closed_toggle = page.locator("#beadsTimelineClosedToggle")
                            self.assertEqual(closed_toggle.get_attribute("aria-expanded"), "false")
                            self.assertTrue(page.locator("#beadsTimelineClosedBody").is_hidden())
                            cal_text = page.locator("#beadsTimelineCalibration").inner_text().strip()
                            self.assertIn("Est vs Actual:", cal_text)
                            self.assertRegex(cal_text, r"\d+\.\d{2}\u00d7")
                            self.assertIn("3 closed", cal_text)

                            closed_toggle.click()
                            self.assertEqual(closed_toggle.get_attribute("aria-expanded"), "true")
                            self.assertTrue(page.locator("#beadsTimelineClosedBody").is_visible())
                            self.assertEqual(page.locator(".btl-closed-row").count(), 3)
                            closed_row = page.locator('.btl-closed-row[data-bead-id="wp-t-c1"]')
                            self.assertEqual(closed_row.count(), 1)
                            closed_row.click()
                            page.wait_for_function(
                                "() => window.location.hash.includes('#bead=wp-t-c1') && getComputedStyle(document.getElementById('beadShowView')).display !== 'none'",
                                timeout=10000,
                            )

                        self.assertEqual(page_errors, [], f"[{theme}] page errors: {page_errors}")
                        self.assertEqual(bad_http, [], f"[{theme}] unexpected HTTP >= 400: {bad_http}")
                    finally:
                        ctx.close()

                # 2. Mobile (390x844) Dark Mode: defaults directly to Timeline with zero horizontal overflow.
                mctx = browser.new_context(viewport={"width": 390, "height": 844})
                mpage = mctx.new_page()
                m_errors: list[str] = []
                m_bad_http: list[str] = []
                mpage.on("pageerror", lambda err: m_errors.append(str(err)))
                mpage.on(
                    "response",
                    lambda resp: m_bad_http.append(f"{resp.status} {resp.url}") if resp.status >= 400 else None,
                )
                try:
                    mpage.goto(self.base_url + "/", wait_until="domcontentloaded")
                    mpage.wait_for_selector("#sessionList", state="visible", timeout=20000)
                    mpage.evaluate(
                        """() => {
                            const cmd = document.querySelector('#navTabs [data-view="command"]');
                            if (cmd) cmd.click();
                            const t = document.querySelector('#commandSidebar [data-view="tasks"]');
                            if (t) t.click();
                        }"""
                    )
                    mpage.wait_for_selector("#beadsTimelineTable tbody tr.btl-row", state="visible", timeout=15000)
                    self.assertTrue(mpage.locator("#beadsTimelineView").is_visible())
                    m_overflow = mpage.evaluate(
                        """() => {
                            const tl = document.getElementById('beadsTimelineView');
                            return {
                                docScroll: document.documentElement.scrollWidth,
                                docClient: document.documentElement.clientWidth,
                                tlScroll: tl ? tl.scrollWidth : 0,
                                tlClient: tl ? tl.clientWidth : 0,
                            };
                        }"""
                    )
                    self.assertLessEqual(
                        m_overflow["docScroll"],
                        m_overflow["docClient"] + 1,
                        f"[mobile] document horizontal overflow: {m_overflow}",
                    )
                    self.assertLessEqual(
                        m_overflow["tlScroll"],
                        m_overflow["tlClient"] + 1,
                        f"[mobile] #beadsTimelineView horizontal overflow: {m_overflow}",
                    )
                    self.assertEqual(m_errors, [], f"[mobile] page errors: {m_errors}")
                    self.assertEqual(m_bad_http, [], f"[mobile] unexpected HTTP >= 400: {m_bad_http}")
                finally:
                    mctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
