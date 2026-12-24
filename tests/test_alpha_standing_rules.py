"""Unit tests for the Alpha standing delegation rule injection and NUL-byte hardening."""

import contextlib
import io
import json
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bootstrap_contract as _bootstrap_contract  # noqa: E402
import server as _server  # noqa: E402

NUL = chr(0)


class _FakeHandler(_server.WolfeDenHandler):
    """Handler whose response sink is a list instead of a live socket."""

    def __init__(self, path="", body_bytes=b"", headers=None):
        self.path = path
        self.headers = dict(headers or {})
        if headers is None:
            self.headers.setdefault(_server.HUMAN_SESSION_HEADER, _server.get_human_session_token())
        if body_bytes and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body_bytes))
        self.rfile = io.BytesIO(body_bytes)
        self.responses = []

    def _json(self, status, payload):
        self.responses.append((status, payload))


def _write_harness_session(runs_dir, run_id, meta, events=None):
    runs_dir = pathlib.Path(runs_dir)
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta_path = runs_dir / ("%s.meta.json" % run_id)
    events_path = runs_dir / ("%s.events.jsonl" % run_id)
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    lines = [json.dumps(ev, ensure_ascii=False) for ev in (events or [])]
    events_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n")
    return meta_path, events_path


@contextlib.contextmanager
def _launch_patches(runs_dir, transport, warm_on=True, claude_exe=True, spend_guard=None):
    """Patch every collaborator _post_launch touches, and expose the spawn mocks."""
    counter = {"n": 0}

    def _next_run_id():
        counter["n"] += 1
        return "alpha-run-%d" % counter["n"]

    warm = mock.Mock()
    agy = mock.Mock()
    worker = mock.Mock(return_value=mock.Mock(pid=4242))
    sg = spend_guard if spend_guard is not None else {
        "effective_low_spend": False,
        "maintenance_mode": False,
        "failover_policy": {},
    }
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(_server, "RUNS_DIR", runs_dir))
        stack.enter_context(mock.patch.object(_server, "_new_run_id", side_effect=_next_run_id))
        stack.enter_context(mock.patch.object(_server, "_compute_spend_guard", return_value=sg))
        stack.enter_context(mock.patch.object(_server, "_read_wolfeden_config",
                                             return_value={"warm_sessions_enabled": warm_on}))
        stack.enter_context(mock.patch.object(_server._providers, "resolve_execution_route",
                                              return_value={"transport": transport}))
        stack.enter_context(mock.patch.object(_server, "_capture_turn_checkpoint_safe"))
        stack.enter_context(mock.patch.object(_server, "_record_launch_event"))
        stack.enter_context(mock.patch.object(_server._WARM_POOL, "send_message", warm))
        stack.enter_context(mock.patch.object(_server, "_spawn_agy_run_thread", agy))
        stack.enter_context(mock.patch.object(_server, "_launch_worker", worker))
        stack.enter_context(mock.patch.object(_server, "_find_claude_exe",
                                              return_value=("/usr/bin/claude" if claude_exe else None)))
        stack.enter_context(mock.patch.object(_server._council, "list_alphas", return_value=[]))
        yield {"warm": warm, "agy": agy, "worker": worker}


class AlphaStandingRuleNoticeTests(unittest.TestCase):
    def test_notice_contains_no_at_character(self):
        notice = _server._ALPHA_STANDING_RULE_NOTICE
        self.assertNotIn("@", notice)
        self.assertNotIn("wolfe", notice.lower())

    def test_notice_covers_beta_spawn_pup_delegation_and_low_spend(self):
        notice = _server._ALPHA_STANDING_RULE_NOTICE
        self.assertIn("ALPHA STANDING RULE", notice)
        self.assertIn("tier='beta'", notice)
        self.assertIn("parent_id", notice)
        self.assertIn("/api/runs/launch", notice)
        self.assertIn("idle Betas", notice)
        self.assertIn("howl run", notice)
        self.assertIn("Low-Spend Mode", notice)
        self.assertIn("deepseek", notice)
        self.assertIn("local-vllm", notice)


class PrependAlphaStandingRuleTests(unittest.TestCase):
    def test_prepends_for_alpha_lowercase_and_uppercase(self):
        for tier in ("alpha", "ALPHA", " Alpha ", "Alpha"):
            with self.subTest(tier=tier):
                out = _server._prepend_alpha_standing_rule("Do the thing", tier)
                self.assertTrue(out.startswith(_server._ALPHA_STANDING_RULE_NOTICE))
                self.assertTrue(out.endswith("Do the thing"))

    def test_idempotent_when_called_twice(self):
        once = _server._prepend_alpha_standing_rule("Do the thing", "alpha")
        twice = _server._prepend_alpha_standing_rule(once, "alpha")
        self.assertEqual(once, twice)
        self.assertEqual(twice.count(_server._ALPHA_STANDING_RULE_NOTICE), 1)

    def test_empty_prompt_returns_notice_only(self):
        self.assertEqual(_server._prepend_alpha_standing_rule("", "alpha"),
                         _server._ALPHA_STANDING_RULE_NOTICE)

    def test_none_prompt_returns_notice_only(self):
        self.assertEqual(_server._prepend_alpha_standing_rule(None, "alpha"),
                         _server._ALPHA_STANDING_RULE_NOTICE)

    def test_leaves_non_alpha_tiers_unchanged(self):
        for tier in ("beta", "pup", "", None, "gamma"):
            with self.subTest(tier=tier):
                self.assertEqual(_server._prepend_alpha_standing_rule("Do the thing", tier), "Do the thing")

    def test_non_alpha_empty_prompt_stays_empty(self):
        self.assertEqual(_server._prepend_alpha_standing_rule(None, "beta"), "")
        self.assertEqual(_server._prepend_alpha_standing_rule("", "pup"), "")


class PostLaunchAlphaInjectionTests(unittest.TestCase):
    def _payload(self, cwd, **over):
        base = {
            "model": "claude-opus",
            "cwd": cwd,
            "permission_mode": "acceptEdits",
            "prompt": "Ship the widget",
        }
        base.update(over)
        return base

    def test_alpha_warm_pool_launch_injects_notice_and_keeps_prompt_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            handler = _FakeHandler()
            runs_dir = pathlib.Path(tmp) / "runs"
            with _launch_patches(runs_dir, "claude_cli") as mocks:
                handler._post_launch(self._payload(tmp, tier="alpha"))
            self.assertEqual(handler.responses[0][0], 202)
            kwargs = mocks["warm"].call_args.kwargs
            # wp-4y0.48 PR2b B1: the canonical bootstrap block (carrying the
            # shared session-init reminder exactly once) now leads the prompt;
            # the Alpha notice follows exactly once.
            self.assertTrue(kwargs["prompt_text"].startswith(_bootstrap_contract.BLOCK_MARKER),
                            kwargs["prompt_text"][:80])
            self.assertEqual(kwargs["prompt_text"].count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
            self.assertIn("[Session Init Reminder]", kwargs["prompt_text"])
            self.assertIn("Ship the widget", kwargs["prompt_text"])
            self.assertEqual(kwargs["label"], "Ship the widget")

    def test_alpha_agy_cli_launch_injects_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            handler = _FakeHandler()
            runs_dir = pathlib.Path(tmp) / "runs"
            with _launch_patches(runs_dir, "agy_cli") as mocks:
                handler._post_launch(self._payload(tmp, tier="alpha"))
            self.assertEqual(handler.responses[0][0], 202)
            kwargs = mocks["agy"].call_args.kwargs
            # wp-4y0.48 PR2b B1: the canonical bootstrap block leads; the Alpha
            # notice follows once.
            self.assertTrue(kwargs["prompt_text"].startswith(_bootstrap_contract.BLOCK_MARKER),
                            kwargs["prompt_text"][:80])
            self.assertEqual(kwargs["prompt_text"].count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
            self.assertIn("Ship the widget", kwargs["prompt_text"])

    def test_alpha_worker_launch_writes_notice_into_task_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            handler = _FakeHandler()
            runs_dir = pathlib.Path(tmp) / "runs"
            with _launch_patches(runs_dir, "openrouter_ccr", warm_on=False) as mocks:
                handler._post_launch(self._payload(tmp, tier="alpha"))
            self.assertEqual(handler.responses[0][0], 202)
            task_file = mocks["worker"].call_args.args[5]
            try:
                body = pathlib.Path(task_file).read_text(encoding="utf-8")
            finally:
                pathlib.Path(task_file).unlink(missing_ok=True)
            # wp-4y0.48 PR2b B1: the canonical bootstrap block leads; the Alpha
            # notice follows once.
            self.assertTrue(body.startswith(_bootstrap_contract.BLOCK_MARKER), body[:80])
            self.assertEqual(body.count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
            self.assertIn("[Session Init Reminder]", body)

    def test_alpha_self_init_injects_notice_and_init_onboarding(self):
        with tempfile.TemporaryDirectory() as tmp:
            handler = _FakeHandler()
            runs_dir = pathlib.Path(tmp) / "runs"
            with _launch_patches(runs_dir, "claude_cli") as mocks:
                handler._post_launch(self._payload(tmp, tier="alpha", alpha_profile={"self_init": True}))
            self.assertEqual(handler.responses[0][0], 202)
            text = mocks["warm"].call_args.kwargs["prompt_text"]
            self.assertIn(_server._ALPHA_STANDING_RULE_NOTICE, text)
            self.assertIn("[Wolfepack /init Onboarding]", text)
            self.assertLess(text.index(_server._ALPHA_STANDING_RULE_NOTICE),
                            text.index("[Wolfepack /init Onboarding]"))

    def test_beta_and_pup_launches_do_not_get_the_notice(self):
        for tier in ("beta", "pup"):
            with self.subTest(tier=tier), tempfile.TemporaryDirectory() as tmp:
                handler = _FakeHandler()
                runs_dir = pathlib.Path(tmp) / "runs"
                with _launch_patches(runs_dir, "claude_cli") as mocks:
                    handler._post_launch(self._payload(tmp, tier=tier))
                self.assertEqual(handler.responses[0][0], 202)
                text = mocks["warm"].call_args.kwargs["prompt_text"]
                self.assertNotIn(_server._ALPHA_STANDING_RULE_NOTICE, text)
                # wp-4y0.48 PR2b B1: beta/pup launches get no Alpha notice, but
                # the canonical bootstrap block (carrying the shared session-init
                # reminder) always leads the prompt.
                self.assertTrue(text.startswith(_bootstrap_contract.BLOCK_MARKER), text[:80])
                self.assertIn("[Session Init Reminder]", text)
                self.assertTrue(text.endswith("Ship the widget"))


class SpawnFailoverTakeoverTests(unittest.TestCase):
    def test_claude_target_injects_notice_into_warm_pool_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server._WARM_POOL, "send_message") as warm:
                run_id = _server._spawn_failover_takeover(
                    "claude-opus", tmp, "Takeover", "Resume the interrupted work", effort="high")
            self.assertTrue(run_id)
            text = warm.call_args.kwargs["prompt_text"]
            # wp-4y0.48 PR2b B3: the canonical bootstrap block leads the takeover
            # prompt; the Alpha notice follows exactly once.
            self.assertTrue(text.startswith(_bootstrap_contract.BLOCK_MARKER), text[:80])
            self.assertEqual(text.count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
            self.assertIn("Resume the interrupted work", text)

    def test_non_claude_target_writes_notice_into_task_file(self):
        captured = {}

        def _fake_launch_worker(model, cwd, mode, run_id, label, task_file, **kwargs):
            captured["task_file"] = task_file
            return mock.Mock(pid=777)

        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "_launch_worker", side_effect=_fake_launch_worker):
                _server._spawn_failover_takeover("glm", tmp, "Takeover", "Resume the interrupted work")
            try:
                body = pathlib.Path(captured["task_file"]).read_text(encoding="utf-8")
            finally:
                pathlib.Path(captured["task_file"]).unlink(missing_ok=True)
            # wp-4y0.48 PR2b B3: the canonical bootstrap block leads the takeover
            # task file; the Alpha notice follows exactly once.
            self.assertTrue(body.startswith(_bootstrap_contract.BLOCK_MARKER), body[:80])
            self.assertEqual(body.count(_server._ALPHA_STANDING_RULE_NOTICE), 1)
            self.assertIn("Resume the interrupted work", body)


class NulByteHardeningTests(unittest.TestCase):
    def test_strip_nul_bytes_helper(self):
        self.assertEqual(_server._strip_nul_bytes("a%sb" % NUL), "ab")
        self.assertEqual(_server._strip_nul_bytes(None), "")
        self.assertEqual(_server._strip_nul_bytes(12), "12")
        self.assertEqual(_server._strip_nul_bytes("plain"), "plain")

    def _nul_session(self, runs_dir, run_id):
        return _write_harness_session(
            runs_dir,
            run_id,
            {"run_id": run_id, "label": "Nul Thread", "cwd": ""},
            [
                {"type": "harness_user", "timestamp": "2026-12-18T06:00:00Z",
                 "sender": "user", "text": "clean up%s now" % NUL},
            ],
        )

    def test_build_compaction_brief_strips_nul_from_real_event_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            self._nul_session(runs_dir, "nul-brief")
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_list_sessions", return_value=[]):
                brief = _server._build_compaction_brief("harness", "nul-brief")
            self.assertNotIn(NUL, brief)
            self.assertIn("clean up", brief)

    def test_compact_harness_session_strips_nul_from_real_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            meta_path, events_path = self._nul_session(runs_dir, "nul-compact")
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_list_sessions", return_value=[]), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                 mock.patch.object(_server._WARM_POOL, "stop"):
                res = _server._compact_harness_session("nul-compact", trigger="auto")
            self.assertTrue(res["ok"])
            disk = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertNotIn(NUL, disk["pending_compaction_summary"])
            self.assertIn("clean up", disk["pending_compaction_summary"])
            events = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            comp = [e for e in events if e.get("type") == "harness_compaction"]
            self.assertEqual(len(comp), 1)
            self.assertNotIn(NUL, comp[0]["summary"])

    def test_compact_harness_session_strips_nul_from_mocked_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            meta_path, events_path = _write_harness_session(
                runs_dir, "nul-mock", {"run_id": "nul-mock", "label": "Mock", "cwd": ""}, [])
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "_build_compaction_brief", return_value="brief" + NUL), \
                 mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False), \
                 mock.patch.object(_server._WARM_POOL, "stop"):
                _server._compact_harness_session("nul-mock", trigger="manual")
            disk = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(disk["pending_compaction_summary"], "brief")
            events = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            comp = [e for e in events if e.get("type") == "harness_compaction"]
            self.assertEqual(len(comp), 1)
            self.assertEqual(comp[0]["summary"], "brief")

    def test_spawn_agy_run_thread_strips_nul_before_popen(self):
        captured = []
        procs = []

        class _CapturingStdin(io.StringIO):
            """Survives close() so the test can read what the child received."""

            def close(self):
                pass

        class _FakeProc:
            def __init__(self, pid):
                self.pid = pid
                self.stdout = io.StringIO("")
                self.stderr = io.StringIO("")
                self.stdin = _CapturingStdin()

            def wait(self):
                return 0

        def _fake_popen(cmd_args, **kwargs):
            captured.append(list(cmd_args))
            proc = _FakeProc(1234 + len(captured))
            procs.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server._providers, "_find_agy_bin", return_value="agy"), \
                 mock.patch.object(_server._permissions, "get_effective_additional_dirs", return_value=[]), \
                 mock.patch.object(_server.subprocess, "Popen", side_effect=_fake_popen), \
                 mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None), \
                 mock.patch.object(_server, "_maybe_notify_parent_on_child_done", return_value=None), \
                 mock.patch.object(_server, "_drain_parent_callback_queue", return_value=None):
                _server._spawn_agy_run_thread(
                    run_id="nul-agy",
                    model="antigravity-pro",
                    cwd=tmp,
                    prompt_text="hello%s world" % NUL,
                    fallback_prompt_text="fallback%s text" % NUL,
                )
                # Wait for the pump thread to reach a terminal status AND drop
                # its _ACTIVE_PROVIDER_RUNS entry before the patches come off:
                # a thread that outlives the with block would run against the
                # real RUNS_DIR/Popen globals and leak into later tests.
                cid = "harness:nul-agy"
                deadline = time.time() + 10.0
                meta_path = runs_dir / "nul-agy.meta.json"
                while time.time() < deadline:
                    try:
                        status = json.loads(meta_path.read_text(encoding="utf-8")).get("status")
                        if status in ("done", "failed") and cid not in _server._ACTIVE_PROVIDER_RUNS:
                            break
                    except (OSError, ValueError):
                        pass
                    time.sleep(0.02)

            self.assertTrue(captured, "subprocess.Popen was never called")
            for cmd in captured:
                for arg in cmd:
                    self.assertNotIn(NUL, arg)
            # wp-4y0.34: the prompt rides on stdin, not argv — a Council-sized
            # prompt overflows CreateProcess's 32,767-char command line with
            # `[WinError 206] The filename or extension is too long`. The NUL
            # guarantee is unchanged; it is asserted on the stdin payload.
            fed = "".join(proc.stdin.getvalue() for proc in procs)
            self.assertIn("hello world", fed)
            self.assertNotIn(NUL, fed)

            events_path = runs_dir / "nul-agy.events.jsonl"
            events = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            user_evts = [e for e in events if e.get("type") == "harness_user"]
            self.assertEqual(len(user_evts), 1)
            self.assertNotIn(NUL, user_evts[0]["text"])


if __name__ == "__main__":
    unittest.main()
