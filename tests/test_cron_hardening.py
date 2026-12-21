"""Hermetic tests for wp-4y0.18: Cron & scheduler validation hardening.

Covers:
1. Out-of-range cron step rejection in ``scheduler._parse_cron_field`` / ``parse_cron``
   (e.g. ``*/180``, ``*/60`` on minute; ``*/24`` on hour; range steps exceeding span).
2. Legacy ``wolfeden-schedules.json`` startup resilience (never crash boot/list/tick
   or pause-toggle on existing invalid entries while rejecting bad create/update calls).
3. ``cwd`` directory validation on create/update (empty allowed, typo/file rejected,
   skipped when ``validate_cwd=False`` / demo mode).
4. Bare UUID ``target_session_id`` auto-resolution & validation on ``POST /api/schedules``,
   ``PATCH /api/schedules/<id>``, and runtime ``_run_scheduled_action(reply_thread)``
   including live-leaf shift rotation and Claude session UUID resolution.
5. Frontend ``formatCronCadence()`` invalid-step warnings, invalid hint styling, and
   ``#schedTargetSession`` searchable live thread picker (dark + light theme parity).

All tests run hermetically under ``tests._isolation.install_test_sandbox()``.
"""

from __future__ import annotations

import datetime
import http.client
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import scheduler as _sched  # noqa: E402
import server as _srv  # noqa: E402

INDEX_HTML = WOLFEDEN_DIR / "index.html"


def _write_json(path: pathlib.Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def _extract_schedules_janitor_js(html: str) -> str:
    start_marker = "/* --- 2. Built-in Cron Schedules & Zero-Token Watchers --- */"
    end_marker = "/* --- 3. Bounded Memory"
    return html[html.index(start_marker) : html.index(end_marker)]


def _extract_schedules_view_html(html: str) -> str:
    start = html.index('<section class="settings-view" id="schedulesView">')
    end = html.index("</section>", start) + len("</section>")
    return html[start:end]


def _extract_prod_esc_js(html: str) -> str:
    start = html.index("  function esc(str) {")
    end = html.index("  }", start) + 3
    return html[start:end]


class TestCronStepAndCwdValidation(unittest.TestCase):
    def test_rejects_out_of_range_minute_and_hour_steps_with_actionable_hints(self):
        with self.assertRaises(ValueError) as ctx180:
            _sched.parse_cron("*/180 * * * *")
        self.assertIn("0 */3 * * *", str(ctx180.exception))

        with self.assertRaises(ValueError) as ctx60:
            _sched.parse_cron("*/60 * * * *")
        self.assertIn("0 * * * *", str(ctx60.exception))

        with self.assertRaises(ValueError) as ctx90:
            _sched.parse_cron("*/90 * * * *")
        self.assertIn("hour field", str(ctx90.exception))

        with self.assertRaises(ValueError) as ctx24h:
            _sched.parse_cron("0 */24 * * *")
        self.assertIn("day-of-month", str(ctx24h.exception))

        for bad in (
            "0 0 */31 * *",
            "0 0 * */12 *",
            "0 0 * * */7",
            "10-20/15 * * * *",
            "0/60 * * * *",
            "*/0 * * * *",
            "*/\u0661 * * * *",
            "5/56 * * * *",
            "59/59 * * * *",
        ):
            with self.subTest(expr=bad):
                with self.assertRaises(ValueError):
                    _sched.parse_cron(bad)

    def test_accepts_valid_boundary_cron_steps(self):
        for good in (
            "0 */3 * * *",
            "*/59 * * * *",
            "0 */23 * * *",
            "0 0 */30 * *",
            "0 0 * */11 *",
            "0 0 * * */6",
            "10-20/10 * * * *",
            "*/15 * * * *",
            "@hourly",
            "@every_15m",
        ):
            with self.subTest(expr=good):
                mins, hrs, doms, mons, dows = _sched.parse_cron(good)
                self.assertTrue(mins and hrs and doms and mons and dows)

    def test_legacy_store_resilience_and_strict_cwd_validation(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            store = td_path / "schedules.json"
            valid_dir = td_path / "repo"
            valid_dir.mkdir()
            plain_file = td_path / "not_a_dir.txt"
            plain_file.write_text("hi\n", encoding="utf-8")

            # Seed legacy store containing all 3 historical failure modes.
            _write_json(
                store,
                {
                    "version": 1,
                    "schedules": [
                        {
                            "id": "sched-legacy1",
                            "name": "Legacy Broken Retro",
                            "cron": "*/180 * * * *",
                            "enabled": True,
                            "cwd": str(td_path / "missing-typo-dir"),
                            "check_cmd": "",
                            "trigger_on": "always",
                            "action_type": "reply_thread",
                            "model": "deepseek",
                            "prompt": "Run retro",
                            "action_cmd": "",
                            "target_session_id": "1a570b72-3295-4507-8f89-fa386b9aeaad",
                            "runs": [],
                        }
                    ],
                },
            )

            sched = _sched.CronScheduler(store)
            listed = sched.list_schedules()
            self.assertEqual(len(listed), 1)
            self.assertIsNone(listed[0]["next_run_at"])

            # Tick must not crash on legacy invalid cron.
            fired = sched.tick(now=datetime.datetime(2026, 12, 21, 5, 0), async_dispatch=False)
            self.assertEqual(fired, [])

            # Pausing the legacy schedule without touching cron/cwd/target still succeeds.
            paused = sched.update_schedule("sched-legacy1", {"enabled": False})
            self.assertFalse(paused["enabled"])

            # Updating with bad cron or bad cwd is rejected without mutating saved state.
            with self.assertRaises(ValueError):
                sched.update_schedule("sched-legacy1", {"cron": "*/180 * * * *"})
            with self.assertRaises(ValueError):
                sched.update_schedule("sched-legacy1", {"cwd": str(td_path / "still-missing")})
            with self.assertRaises(ValueError):
                sched.update_schedule("sched-legacy1", {"cwd": str(plain_file)})

            # Creating with empty cwd or existing dir works; nonexistent dir rejected.
            s_empty = sched.create_schedule(
                {
                    "name": "Empty CWD OK",
                    "cron": "0 */3 * * *",
                    "cwd": "",
                    "action_type": "command",
                    "action_cmd": "echo ok",
                }
            )
            self.assertEqual(s_empty["cwd"], "")

            s_dir = sched.create_schedule(
                {
                    "name": "Valid CWD OK",
                    "cron": "0 */3 * * *",
                    "cwd": str(valid_dir),
                    "action_type": "command",
                    "action_cmd": "echo ok",
                }
            )
            self.assertEqual(s_dir["cwd"], str(valid_dir))

            with self.assertRaises(ValueError):
                sched.create_schedule(
                    {
                        "name": "Bad CWD",
                        "cron": "0 */3 * * *",
                        "cwd": str(td_path / "wolfepacke"),
                        "action_type": "command",
                        "action_cmd": "echo ok",
                    }
                )

            # Demo-mode escape hatch (validate_cwd=False) allows non-existent cwd.
            s_demo = sched.create_schedule(
                {
                    "name": "Demo CWD",
                    "cron": "0 */3 * * *",
                    "cwd": str(td_path / "demo-virtual-dir"),
                    "action_type": "command",
                    "action_cmd": "echo ok",
                },
                validate_cwd=False,
            )
            self.assertTrue(s_demo["id"].startswith("sched-"))

            # Tilde (~) expansion in cwd returns expanded path and works in _run_shell_cmd.
            expanded_home = _sched._validate_cwd("~")
            self.assertEqual(expanded_home, str(pathlib.Path("~").expanduser()))
            self.assertNotEqual(expanded_home, "~")
            s_tilde = sched.create_schedule(
                {
                    "name": "Tilde CWD",
                    "cron": "0 */3 * * *",
                    "cwd": "~",
                    "action_type": "command",
                    "action_cmd": f'"{sys.executable}" -c "import os; print(os.getcwd())"',
                }
            )
            self.assertEqual(s_tilde["cwd"], expanded_home)

    def test_update_schedule_runs_session_resolver_outside_lock(self):
        with tempfile.TemporaryDirectory() as td:
            store = pathlib.Path(td) / "schedules.json"
            lock_was_free = []

            def check_resolver(raw: str) -> str:
                # Try acquiring sched._lock from another thread while resolver runs.
                acquired = []

                def probe():
                    got = sched._lock.acquire(blocking=False)
                    acquired.append(got)
                    if got:
                        sched._lock.release()

                t = threading.Thread(target=probe)
                t.start()
                t.join(timeout=5)
                lock_was_free.append(bool(acquired and acquired[0]))
                return f"harness:{raw}" if not raw.startswith("harness:") else raw

            sched = _sched.CronScheduler(store, session_resolver=check_resolver)
            created = sched.create_schedule(
                {
                    "name": "Lock Check",
                    "cron": "0 */3 * * *",
                    "action_type": "reply_thread",
                    "target_session_id": "run-init",
                    "prompt": "Hello",
                }
            )
            self.assertEqual(lock_was_free, [True])
            updated = sched.update_schedule(created["id"], {"target_session_id": "run-next"})
            self.assertEqual(updated["target_session_id"], "harness:run-next")
            self.assertEqual(lock_was_free, [True, True])


class TestBareUuidResolutionAndScheduleHttpApi(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-cron-hardening-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.claude_projects = self.tmp / "claude-projects"
        self.claude_projects.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.tmp / "wolfepack"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self.schedules_file = self.tmp / "wolfeden-schedules.json"

        self._orig_runs_dir = _srv.RUNS_DIR
        self._orig_projects_dir = _srv.PROJECTS_DIR
        self._orig_sched_env = os.environ.get("WOLFEPACK_SCHEDULES_FILE")
        self._orig_cron_sched = _srv._CRON_SCHEDULER

        _srv.RUNS_DIR = self.runs_dir
        _srv.PROJECTS_DIR = self.claude_projects
        os.environ["WOLFEPACK_SCHEDULES_FILE"] = str(self.schedules_file)
        _srv._CRON_SCHEDULER = None
        _srv._invalidate_sessions_cache()
        with _srv._ALIAS_MAP_LOCK:
            _srv._ALIAS_TO_CANONICAL.clear()

        def _restore():
            _srv.RUNS_DIR = self._orig_runs_dir
            _srv.PROJECTS_DIR = self._orig_projects_dir
            if self._orig_sched_env is None:
                os.environ.pop("WOLFEPACK_SCHEDULES_FILE", None)
            else:
                os.environ["WOLFEPACK_SCHEDULES_FILE"] = self._orig_sched_env
            _srv._CRON_SCHEDULER = self._orig_cron_sched
            _srv._invalidate_sessions_cache()
            with _srv._ALIAS_MAP_LOCK:
                _srv._ALIAS_TO_CANONICAL.clear()

        self.addCleanup(_restore)

    def _seed_harness_run(
        self,
        run_id: str,
        *,
        session_id: str = "",
        rotated_to: str = "",
        updated_at: str = "2026-12-21T12:00:00Z",
        label: str = "Torin Alpha",
        role: str = "alpha",
    ) -> None:
        meta = {
            "run_id": run_id,
            "label": label,
            "role": role,
            "model": "antigravity-neon-high",
            "cwd": str(self.repo_dir),
            "status": "idle",
            "started_at": "2026-12-21T11:00:00Z",
            "updated_at": updated_at,
            "session_id": session_id,
        }
        if rotated_to:
            meta["rotated_to"] = rotated_to
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        (self.runs_dir / f"{run_id}.events.jsonl").write_text("", encoding="utf-8")

    def _seed_claude_session(self, uuid_str: str) -> str:
        proj_dir = self.claude_projects / "C--code-wolfepack"
        proj_dir.mkdir(parents=True, exist_ok=True)
        fp = proj_dir / f"{uuid_str}.jsonl"
        row = {
            "type": "user",
            "sessionId": uuid_str,
            "cwd": str(self.repo_dir),
            "timestamp": "2026-12-21T12:00:00Z",
            "message": {"role": "user", "content": "Hello from Claude session"},
        }
        fp.write_text(json.dumps(row) + "\n", encoding="utf-8")
        return "claude:" + _srv.encode_transcript_id(f"C--code-wolfepack/{uuid_str}.jsonl", None)

    def _start_server(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _srv.WolfeDenHandler)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"127.0.0.1:{httpd.server_address[1]}"

    def _req(self, host_port: str, method: str, path: str, body=None):
        conn = http.client.HTTPConnection(host_port, timeout=15)
        try:
            headers = {_srv.HUMAN_SESSION_HEADER: _srv.get_human_session_token()}
            payload = None
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
        finally:
            conn.close()

    def test_http_create_and_patch_resolve_bare_uuid_and_reject_invalid(self):
        bare_uuid = "1a570b72-3295-4507-8f89-fa386b9aeaad"
        self._seed_harness_run("20261221-101115-b63220", session_id=bare_uuid, label="Torin Lead")

        # Rotated pair: old shift holds UUID -> rotated_to live leaf.
        rot_uuid = "2b681c83-43a6-5618-9fa0-0b497c0bfbbe"
        self._seed_harness_run(
            "20261221-090000-old001",
            session_id=rot_uuid,
            rotated_to="harness:20261221-110000-new002",
            updated_at="2026-12-21T09:00:00Z",
        )
        self._seed_harness_run(
            "20261221-110000-new002",
            session_id="3c792d94-54b7-6729-0ab1-1c5a8d1c0ccf",
            updated_at="2026-12-21T11:00:00Z",
        )

        # Native Claude JSONL session UUID.
        claude_uuid = "4d8a3ea5-65c8-783a-1bc2-2d6b9e2d1dd0"
        expected_claude_id = self._seed_claude_session(claude_uuid)

        host = self._start_server()

        # 1. Bare harness UUID resolves to canonical harness:... on POST.
        st, body = self._req(
            host,
            "POST",
            "/api/schedules",
            {
                "name": "Sprint Retro",
                "cron": "0 */3 * * *",
                "cwd": str(self.repo_dir),
                "action_type": "reply_thread",
                "target_session_id": bare_uuid,
                "prompt": "Run sprint retro",
            },
        )
        self.assertEqual(st, 201, body)
        self.assertEqual(body["schedule"]["target_session_id"], "harness:20261221-101115-b63220")
        sched_id = body["schedule"]["id"]

        # 2. Bare UUID of a rotated shift resolves all the way to live leaf on PATCH.
        st, body = self._req(
            host,
            "PATCH",
            f"/api/schedules/{sched_id}",
            {"target_session_id": rot_uuid},
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body["schedule"]["target_session_id"], "harness:20261221-110000-new002")

        # 3. Bare Claude UUID resolves to canonical claude:<b64>.
        st, body = self._req(
            host,
            "PATCH",
            f"/api/schedules/{sched_id}",
            {"target_session_id": claude_uuid},
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body["schedule"]["target_session_id"], expected_claude_id)

        # 4. Unresolvable bare UUID returns 400.
        st, body = self._req(
            host,
            "POST",
            "/api/schedules",
            {
                "name": "Ghost Thread",
                "cron": "0 */3 * * *",
                "cwd": str(self.repo_dir),
                "action_type": "reply_thread",
                "target_session_id": "99999999-9999-4999-8999-999999999999",
                "prompt": "Ping",
            },
        )
        self.assertEqual(st, 400, body)
        self.assertIn("could not be resolved", body.get("error", ""))

        # 5. Out-of-range cron step */180 returns 400 with 0 */3 * * * hint.
        st, body = self._req(
            host,
            "POST",
            "/api/schedules",
            {
                "name": "Bad Step",
                "cron": "*/180 * * * *",
                "cwd": str(self.repo_dir),
                "action_type": "command",
                "action_cmd": "echo hi",
            },
        )
        self.assertEqual(st, 400, body)
        self.assertIn("0 */3 * * *", body.get("error", ""))

        # 6. Nonexistent cwd typo returns 400.
        st, body = self._req(
            host,
            "POST",
            "/api/schedules",
            {
                "name": "Typo CWD",
                "cron": "0 */3 * * *",
                "cwd": str(self.tmp / "wolfepacke"),
                "action_type": "command",
                "action_cmd": "echo hi",
            },
        )
        self.assertEqual(st, 400, body)
        self.assertIn("does not exist", body.get("error", ""))

        # 7. Ambiguous bare UUID matching two distinct live runs returns 400.
        dup_uuid = "81ce72e9-a90c-127e-5fa6-61afd2615114"
        self._seed_harness_run("20261221-120100-aaaa1", session_id=dup_uuid, label="Run A")
        self._seed_harness_run("20261221-120200-bbbb2", session_id=dup_uuid, label="Run B")
        st, body = self._req(
            host,
            "POST",
            "/api/schedules",
            {
                "name": "Ambiguous UUID",
                "cron": "0 */3 * * *",
                "cwd": str(self.repo_dir),
                "action_type": "reply_thread",
                "target_session_id": dup_uuid,
                "prompt": "Ping",
            },
        )
        self.assertEqual(st, 400, body)
        self.assertIn("ambiguous", body.get("error", "").lower())

        # 8. Read-only antigravity: target (direct and rotated leaf) is rejected with 400.
        fake_agy_meta = {"id": "antigravity:conv-ro-1", "label": "IDE Chat", "cwd": str(self.repo_dir)}
        orig_session_items = _srv._session_items

        def _fake_session_items(source, key, after, **kw):
            if source == "antigravity" and key == "conv-ro-1":
                return fake_agy_meta, [], 0
            return orig_session_items(source, key, after, **kw)

        with mock.patch.object(_srv, "_session_items", side_effect=_fake_session_items):
            st, body = self._req(
                host,
                "POST",
                "/api/schedules",
                {
                    "name": "Read-Only IDE",
                    "cron": "0 */3 * * *",
                    "cwd": str(self.repo_dir),
                    "action_type": "reply_thread",
                    "target_session_id": "antigravity:conv-ro-1",
                    "prompt": "Ping",
                },
            )
        self.assertEqual(st, 400, body)
        self.assertIn("read-only", body.get("error", "").lower())

    def test_runtime_reply_thread_resolves_bare_uuid_and_follows_rotation(self):
        bare_uuid = "5e9b4fb6-76d9-894b-2cd3-3e7caf3e2ee1"
        self._seed_harness_run(
            "20261221-080000-shift1",
            session_id=bare_uuid,
            rotated_to="harness:20261221-100000-shift2",
        )
        self._seed_harness_run(
            "20261221-100000-shift2",
            session_id="6fac50c7-87ea-905c-3de4-4f8db04f3ff2",
        )

        sent = []

        def fake_send(**kwargs):
            sent.append(kwargs)

        with mock.patch.object(_srv._WARM_POOL, "send_message", side_effect=fake_send):
            res = _srv._run_scheduled_action(
                {
                    "id": "sched-runtime-1",
                    "name": "Legacy Bare UUID Cron",
                    "action_type": "reply_thread",
                    "target_session_id": bare_uuid,
                    "cwd": str(self.repo_dir),
                    "prompt": "Check retro",
                },
                "",
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["session_id"], "harness:20261221-100000-shift2")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["session_key"], "harness:20261221-100000-shift2")
        self.assertEqual(sent[0]["run_id"], "20261221-100000-shift2")

        # Dead rotation chain preserves shift_rotated_dead contract.
        dead_uuid = "70bd61d8-98fb-016d-4ef5-509ec1504003"
        self._seed_harness_run(
            "20261221-070000-dead1",
            session_id=dead_uuid,
            rotated_to="harness:20261221-070500-missing",
        )
        res_dead = _srv._run_scheduled_action(
            {
                "id": "sched-runtime-dead",
                "name": "Dead Rotation",
                "action_type": "reply_thread",
                "target_session_id": dead_uuid,
                "cwd": str(self.repo_dir),
                "prompt": "Ping",
            },
            "",
        )
        self.assertFalse(res_dead["ok"])
        self.assertEqual(res_dead.get("code"), "shift_rotated_dead")


class TestCronHardeningFrontendUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.sched_html = _extract_schedules_view_html(cls.html)
        cls.sched_js = _extract_schedules_janitor_js(cls.html)

    def _run_node(self, script_body: str):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        tmp_dir = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-cron-ui-node-"))
        self.addCleanup(shutil.rmtree, str(tmp_dir), ignore_errors=True)
        script_path = tmp_dir / "runner.js"
        script_path.write_text(script_body, encoding="utf-8", newline="\n")
        proc = subprocess.run([node, str(script_path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return json.loads(proc.stdout.strip())

    def test_thread_picker_markup_and_theme_parity(self):
        self.assertIn('id="schedTargetSession"', self.sched_html)
        self.assertIn('role="combobox"', self.sched_html)
        self.assertIn('id="schedTargetSessionList"', self.sched_html)
        self.assertIn('id="schedTargetSessionMenu"', self.sched_html)
        self.assertIn('id="schedTargetSessionHint"', self.sched_html)
        for selector in (
            ':root[data-theme="light"] .janitor-cron-hint.is-invalid',
            'body.light .janitor-cron-hint.is-invalid',
            ':root[data-theme="light"] .sched-thread-picker-menu',
            'body.light .sched-thread-picker-menu',
            ':root[data-theme="light"] .sched-thread-picker-hint.is-match',
            'body.light .sched-thread-picker-hint.is-match',
        ):
            self.assertIn(selector, self.html, f"missing light-theme CSS rule {selector}")

    def test_format_cron_cadence_and_thread_picker_in_node(self):
        prod_esc_js = _extract_prod_esc_js(self.html)
        harness = f"""
const elements = new Map();
function makeEl(id) {{
  const el = {{
    id,
    value: "",
    checked: false,
    disabled: false,
    textContent: "",
    innerHTML: "",
    className: "",
    style: {{}},
    dataset: {{}},
    attrs: {{}},
    listeners: {{}},
    classList: {{
      _set: new Set(),
      add(c) {{ this._set.add(c); }},
      remove(c) {{ this._set.delete(c); }},
      contains(c) {{ return this._set.has(c); }},
    }},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    removeAttribute(k) {{ delete this.attrs[k]; }},
    addEventListener(ev, fn) {{ this.listeners[ev] = fn; }},
    querySelector() {{ return null; }},
    querySelectorAll() {{ return []; }},
    scrollIntoView() {{}},
  }};
  elements.set(id, el);
  return el;
}}
const document = {{
  activeElement: null,
  getElementById(id) {{ return elements.get(id) || makeEl(id); }},
}};
const window = {{}};
const state = {{
  defaultCwd: "",
  sessions: [
    {{
      id: "harness:20261221-101115-b63220",
      label: 'Torin <img src=x onerror="alert(1)"> Lead',
      role: "alpha",
      project_name: "wolfepack",
      status: "running",
      session_id: "1a570b72-3295-4507-8f89-fa386b9aeaad",
      updated_at: "2026-12-21T12:10:00Z",
    }},
    {{
      id: "antigravity:ro-ide-1",
      source: "antigravity",
      label: "Read-only IDE",
      role: "alpha",
      project_name: "wolfepack",
      status: "idle",
      updated_at: "2026-12-21T12:09:00Z",
    }},
    {{
      id: "harness:20261221-090000-oldshift",
      label: "Torin Old Shift",
      role: "alpha",
      project_name: "wolfepack",
      status: "done",
      rotated_to: "harness:20261221-101115-b63220",
      updated_at: "2026-12-21T09:00:00Z",
    }},
    {{
      id: "harness:20261221-120000-beta1",
      label: "Vesper Beta",
      role: "beta",
      project_name: "wolfepack",
      status: "idle",
      session_id: "bbbbbbbb-1111-4111-8111-bbbbbbbbbbbb",
      updated_at: "2026-12-21T12:05:00Z",
    }},
  ],
}};
{prod_esc_js}
globalThis.fetch = async () => ({{ ok: true, status: 200, json: async () => ({{ schedules: [], presets: [] }}) }});

{self.sched_js}

(async () => {{
  const targetInput = document.getElementById("schedTargetSession");
  const targetList = document.getElementById("schedTargetSessionList");
  const targetMenu = document.getElementById("schedTargetSessionMenu");
  const targetHint = document.getElementById("schedTargetSessionHint");

  await window._populateScheduleTargetPicker({{ openMenu: true }});
  const allShown = window._filterScheduleTargetSessions("", state.sessions).map(s => s.id);
  const byName = window._filterScheduleTargetSessions("vesper", state.sessions).map(s => s.id);
  const byUuid = window._filterScheduleTargetSessions("1a570b72-3295-4507-8f89-fa386b9aeaad", state.sessions).map(s => s.id);

  // Paste bare UUID into picker input and fire input event.
  targetInput.value = "1a570b72-3295-4507-8f89-fa386b9aeaad";
  if (targetInput.listeners.input) targetInput.listeners.input();
  const uuidHint = targetHint.textContent;
  const uuidHintMatch = targetHint.classList.contains("is-match");

  const out = {{
    step180: window._formatCronCadence("*/180 * * * *"),
    step60: window._formatCronCadence("*/60 * * * *"),
    step24h: window._formatCronCadence("0 */24 * * *"),
    step0: window._formatCronCadence("*/0 * * * *"),
    min60: window._formatCronCadence("60 * * * *"),
    singleStep: window._formatCronCadence("5/56 * * * *"),
    valid3h: window._formatCronCadence("0 */3 * * *"),
    valid10m: window._formatCronCadence("*/10 * * * *"),
    allShown,
    byName,
    byUuid,
    datalistHtml: targetList.innerHTML,
    menuHtml: targetMenu.innerHTML,
    uuidHint,
    uuidHintMatch,
  }};
  console.log(JSON.stringify(out));
}})();
"""
        res = self._run_node(harness)
        self.assertTrue(res["step180"].startswith("Invalid cron:"), res["step180"])
        self.assertIn("0 */3 * * *", res["step180"])
        self.assertNotIn("Every 180 minutes", res["step180"])
        self.assertTrue(res["step60"].startswith("Invalid cron:"), res["step60"])
        self.assertIn("0 * * * *", res["step60"])
        self.assertTrue(res["step24h"].startswith("Invalid cron:"), res["step24h"])
        self.assertTrue(res["step0"].startswith("Invalid cron:"), res["step0"])
        self.assertTrue(res["min60"].startswith("Invalid cron:"), res["min60"])
        self.assertTrue(res["singleStep"].startswith("Invalid cron:"), res["singleStep"])
        self.assertEqual(res["valid3h"], "Every 3 hours at :00")
        self.assertEqual(res["valid10m"], "Every 10 minutes")

        # Rotated-away and read-only antigravity: threads excluded; live sessions included.
        self.assertEqual(
            res["allShown"],
            ["harness:20261221-101115-b63220", "harness:20261221-120000-beta1"],
        )
        self.assertEqual(res["byName"], ["harness:20261221-120000-beta1"])
        self.assertEqual(res["byUuid"], ["harness:20261221-101115-b63220"])
        self.assertIn("harness:20261221-101115-b63220", res["datalistHtml"])
        # Real esc() neutralizes XSS payloads in both menu and datalist markup.
        self.assertNotIn("<img", res["menuHtml"])
        self.assertIn("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;", res["menuHtml"])
        self.assertNotIn("<img", res["datalistHtml"])
        self.assertIn("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;", res["datalistHtml"])
        self.assertIn("harness:20261221-101115-b63220", res["uuidHint"])
        self.assertTrue(res["uuidHintMatch"])


if __name__ == "__main__":
    unittest.main()
