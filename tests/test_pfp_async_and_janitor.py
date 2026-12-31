#!/usr/bin/env python3
"""Hermetic tests for wp-4y0.76: async PFP jobs on the Core runner + janitor orphan-avatar sweep.

Covers:
  - ``avatar_jobs`` (new): the ``pfp.generate`` / ``pfp.backfill`` handlers on
    the serial ``media`` lane — SSE progress frames, idempotent enqueue
    dedupe, cancellation mid-render / mid-batch, permanent failure for a
    forbidden provider and the auto-PFP-disabled gate, and the
    ``generated + skipped + failed == total`` backfill invariant.
  - ``avatar_routes`` async variants (new): ``regenerate-async`` /
    ``regenerate-all-async`` paths plus ``?async=1`` / ``{"async": true}``
    bodies answer ``202 {ok, accepted, job_id, job, stream_url}``; the
    synchronous default path is unchanged and enqueues zero jobs.
  - ``janitor`` orphan-avatars phase (new): dry-run plans without unlinking,
    live pruning of orphaned handle files / dangling sidecars / stale temps,
    the fail-safe unreadable-roster rule, symlink refusal, project-seat
    protection, budget truncation, config validation and the JSONL audit.

Every test installs ``tests._isolation.install_test_sandbox()`` (done at import
below), then repoints ``WOLFEPACK_AVATARS_DIR`` / ``WOLFEPACK_AVATAR_CONFIG_PATH``
/ ``WOLFEPACK_JOBS_DB_PATH`` at a private tempdir and builds a fresh job
runner, so no live state and no other test's state is touched.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import avatar_jobs as _aj  # noqa: E402
import avatar_pipeline as _ap  # noqa: E402
import avatar_routes as _ar  # noqa: E402
import council as _council  # noqa: E402
import janitor as _jan  # noqa: E402
import job_runner as _jr  # noqa: E402

#: A tiny but structurally valid WebP the stub generators write.
_STUB_WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 28
_TERMINAL_EVENTS = ("job.succeeded", "job.failed", "job.cancelled", "job.dead_letter")
_WAIT_TIMEOUT_S = 20.0


def _fake_generator(prompt: str, out_path: pathlib.Path, size: int = 512) -> dict:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(_STUB_WEBP)
    return {"ok": True, "provider": _ap.PROVIDER_NANO_BANANA}


class _BlockingGenerator:
    """Stub generator that blocks on *block_handles* until released.

    Records the stems it rendered, the maximum number of concurrent renders
    (the lane-seriality probe) and raises for *fail_handles* (the per-handle
    failure probe). ``started`` fires once the first blocked render begins.
    """

    def __init__(self, *, block_handles=(), fail_handles=()):
        self._block = {str(h).lower() for h in block_handles}
        self._fail = {str(h).lower() for h in fail_handles}
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls: list[str] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def __call__(self, prompt: str, out_path: pathlib.Path, size: int = 512) -> dict:
        stem = pathlib.Path(out_path).stem.lower()
        with self._lock:
            self.calls.append(stem)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if stem in self._block:
                self.started.set()
                self.release.wait(timeout=_WAIT_TIMEOUT_S)
            if stem in self._fail:
                raise RuntimeError("stub failure for %s" % stem)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(_STUB_WEBP)
            return {"ok": True, "provider": _ap.PROVIDER_NANO_BANANA}
        finally:
            with self._lock:
                self.in_flight -= 1


class _FakeCouncil:
    def __init__(self, roster: list[dict]):
        self._roster = list(roster or [])

    def list_alphas(self):
        return [dict(rec) for rec in self._roster]

    def find_alpha(self, handle):
        text = str(handle or "").strip().lstrip("@").lower()
        for rec in self._roster:
            if str(rec.get("handle") or "").strip().lower() == text:
                return dict(rec)
        return None


class _FakeSrv:
    def __init__(self, roster: list[dict] | None = None, demo: bool = False):
        self.DEMO_MODE = demo
        self._council = _FakeCouncil(roster or [])


class _FakeHandler:
    def __init__(self, body: bytes = b"", headers: dict[str, str] | None = None, caller: dict | None = None):
        self._body = body
        self.headers = dict(headers or {})
        if body and "Content-Length" not in self.headers:
            self.headers["Content-Length"] = str(len(body))
        self._caller = caller if caller is not None else {"kind": "human"}
        self.status: int | None = None
        self.json_body: dict | None = None
        self.drained = False

    def _drain_unread_body(self, max_bytes: int = 100_000):
        self.drained = True

    def _read_json_body(self, max_bytes: int = 100_000):
        if len(self._body) > max_bytes:
            raise ValueError("body too large")
        if not self._body:
            return {}
        return json.loads(self._body.decode("utf-8"))

    def _require_human_caller(self, agent_code="human_approval_required", agent_msg="forbidden", drain_body=False):
        if self._caller.get("kind") != "human":
            if drain_body:
                self._drain_unread_body()
            self._json(403, {"ok": False, "code": agent_code, "error": agent_msg})
            return None
        return self._caller

    def _require_authenticated_caller(self):
        return self._caller

    def _json(self, status: int, body: dict):
        self.status = status
        self.json_body = body


# ---------------------------------------------------------------------------
# Shared sandbox base
# ---------------------------------------------------------------------------


class _PfpSandboxTestCase(unittest.TestCase):
    """Private tempdir, env overrides and a fresh job runner per test."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-pfp-async-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.avatars_dir = self.tmp / "avatars"
        self.avatars_dir.mkdir(parents=True, exist_ok=True)

        self._saved_env: dict[str, str | None] = {}
        for key, value in (
            ("WOLFEPACK_AVATARS_DIR", str(self.avatars_dir)),
            ("WOLFEPACK_AVATAR_CONFIG_PATH", str(self.tmp / "avatar-config.json")),
            ("WOLFEPACK_JOBS_DB_PATH", str(self.tmp / "jobs.db")),
        ):
            self._saved_env[key] = os.environ.get(key)
            os.environ[key] = value
        self.addCleanup(self._restore_env)

        _ap.reset_rate_limit_state()
        self.addCleanup(_ap.reset_rate_limit_state)
        _ap.save_config({
            "alpha_auto_pfp_enabled": True,
            "style_words": [],
            "max_concurrent": 2,
            "min_interval_sec": 0,
        })

        _jr.reset_default_job_runner()
        self.addCleanup(_jr.reset_default_job_runner)
        self.runner = _jr.get_default_job_runner()

    def _restore_env(self) -> None:
        for key, saved in self._saved_env.items():
            if saved is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = saved

    # -- helpers ----------------------------------------------------------

    def _register(self, generator_fn=_fake_generator) -> None:
        _aj.register_pfp_job_handlers(self.runner, generator_fn=generator_fn)

    def _wait_terminal(self, job_id: str, timeout: float = _WAIT_TIMEOUT_S) -> dict:
        rec = self.runner.wait_for_job(job_id, timeout=timeout)
        self.assertIn(
            rec.get("status"),
            ("succeeded", "failed", "cancelled", "dead_letter"),
            "job %s never reached a terminal status: %r" % (job_id, rec),
        )
        return rec

    def _collect_events(self, q, job_id: str, timeout: float = _WAIT_TIMEOUT_S) -> list[dict]:
        """Drain *q* until the job's terminal event arrives (subscribe first)."""
        events: list[dict] = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                ev = q.get(timeout=0.2)
            except queue.Empty:
                continue
            if ev is None:
                continue
            if (ev.get("job") or {}).get("id") != job_id:
                continue
            events.append(ev)
            if ev.get("type") in _TERMINAL_EVENTS:
                return events
        self.fail(
            "job %s produced no terminal event within %.0fs (saw %s)"
            % (job_id, timeout, [ev.get("type") for ev in events])
        )
        return events  # pragma: no cover - self.fail raises


# ---------------------------------------------------------------------------
# pfp.generate
# ---------------------------------------------------------------------------


class TestPfpGenerateJob(_PfpSandboxTestCase):
    def test_registration_is_idempotent(self):
        _aj.register_pfp_job_handlers(self.runner, generator_fn=_fake_generator)
        _aj.register_pfp_job_handlers(self.runner, generator_fn=_fake_generator)
        # A later registration without a generator must not conflict either:
        # first registration wins and the handlers are equivalent.
        _aj.register_pfp_job_handlers(self.runner)
        self.assertTrue(self.runner.has_handler(_aj.PFP_GENERATE_KIND))
        self.assertTrue(self.runner.has_handler(_aj.PFP_BACKFILL_KIND))

    def test_enqueue_succeeds_with_progress_frames(self):
        self._register()
        sub_id, q = self.runner.subscribe()
        self.addCleanup(self.runner.unsubscribe, sub_id)
        job = _aj.enqueue_pfp_generate("@Wolfe")  # normalized to "wolfe"
        self.assertEqual(job["kind"], _aj.PFP_GENERATE_KIND)
        self.assertEqual(job["lane"], _aj.PFP_JOB_LANE)
        self.assertEqual(job["status"], "queued")
        job_id = job["id"]
        events = self._collect_events(q, job_id)
        rec = self._wait_terminal(job_id)
        self.assertEqual(rec["status"], "succeeded")
        result = rec["result"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["handle"], "wolfe")
        self.assertTrue((self.avatars_dir / "wolfe.webp").is_file())
        self.assertTrue((self.avatars_dir / "wolfe.meta.json").is_file())
        types = [ev["type"] for ev in events]
        self.assertEqual(types[0], "job.queued")
        self.assertEqual(types[-1], "job.succeeded")
        progress = [ev for ev in events if ev["type"] == "job.progress"]
        self.assertEqual([ev["progress_pct"] for ev in progress], [10, 50, 100])
        self.assertTrue(all(str(ev.get("progress_msg") or "") for ev in progress))

    def test_duplicate_enqueue_reattaches_while_active(self):
        gen = _BlockingGenerator(block_handles={"wolfe"})
        self._register(gen)
        self.addCleanup(gen.release.set)
        job1 = _aj.enqueue_pfp_generate("wolfe")
        self.assertTrue(gen.started.wait(timeout=_WAIT_TIMEOUT_S))
        job2 = _aj.enqueue_pfp_generate("wolfe")
        # Same default key, first render still active: re-attach, no duplicate.
        self.assertEqual(job1["id"], job2["id"])
        gen.release.set()
        self.assertEqual(self._wait_terminal(job1["id"])["status"], "succeeded")
        # Once the render finished the key is free again: a new job starts.
        job3 = _aj.enqueue_pfp_generate("wolfe")
        self.assertNotEqual(job1["id"], job3["id"])
        self.assertEqual(self._wait_terminal(job3["id"])["status"], "succeeded")

    def test_media_lane_renders_serially(self):
        gen = _BlockingGenerator(block_handles={"wolfe", "kestrel"})
        self._register(gen)
        self.addCleanup(gen.release.set)
        job1 = _aj.enqueue_pfp_generate("wolfe")
        self.assertTrue(gen.started.wait(timeout=_WAIT_TIMEOUT_S))
        job2 = _aj.enqueue_pfp_generate("kestrel")
        # The media lane cap is 1: job2 waits in the queue while job1 renders.
        self.assertEqual(self.runner.get_job(job2["id"])["status"], "queued")
        self.assertEqual(gen.max_in_flight, 1)
        gen.release.set()
        self.assertEqual(self._wait_terminal(job1["id"])["status"], "succeeded")
        self.assertEqual(self._wait_terminal(job2["id"])["status"], "succeeded")
        self.assertEqual(gen.max_in_flight, 1)
        self.assertEqual(gen.calls, ["wolfe", "kestrel"])

    def test_cancel_mid_render_reports_cancelled(self):
        gen = _BlockingGenerator(block_handles={"wolfe"})
        self._register(gen)
        self.addCleanup(gen.release.set)
        job = _aj.enqueue_pfp_generate("wolfe")
        self.assertTrue(gen.started.wait(timeout=_WAIT_TIMEOUT_S))
        self.runner.cancel_job(job["id"])
        gen.release.set()
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "cancelled")
        self.assertTrue(rec["cancel_requested"])

    def test_cancel_queued_job_never_renders(self):
        gen = _BlockingGenerator(block_handles={"wolfe"})
        self._register(gen)
        self.addCleanup(gen.release.set)
        job1 = _aj.enqueue_pfp_generate("wolfe")
        self.assertTrue(gen.started.wait(timeout=_WAIT_TIMEOUT_S))
        job2 = _aj.enqueue_pfp_generate("kestrel")
        # Queued behind the lane cap: cancelling stops it before any render.
        rec = self.runner.cancel_job(job2["id"])
        self.assertEqual(rec["status"], "cancelled")
        gen.release.set()
        self.assertEqual(self._wait_terminal(job1["id"])["status"], "succeeded")
        self.assertEqual(self.runner.get_job(job2["id"])["status"], "cancelled")
        self.assertFalse((self.avatars_dir / "kestrel.webp").exists())

    def test_invalid_handle_rejected_at_enqueue(self):
        self._register()
        with self.assertRaises(_ap.AvatarPipelineError):
            _aj.enqueue_pfp_generate("not a handle")

    def test_forbidden_provider_fails_without_retry(self):
        def _forbidden(prompt, out_path, size=512):
            raise _ap.AvatarProviderForbiddenError("forbidden vector in test")

        self._register(_forbidden)
        sub_id, q = self.runner.subscribe()
        self.addCleanup(self.runner.unsubscribe, sub_id)
        job = _aj.enqueue_pfp_generate("wolfe")
        events = self._collect_events(q, job["id"])
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "failed")
        self.assertIn("forbidden vector in test", str(rec.get("error") or ""))
        # PermanentJobError: the job fails at once, it is never retried.
        self.assertNotIn("job.retry_scheduled", [ev["type"] for ev in events])


# ---------------------------------------------------------------------------
# pfp.backfill
# ---------------------------------------------------------------------------


class TestPfpBackfillJob(_PfpSandboxTestCase):
    def setUp(self) -> None:
        super().setUp()
        # Hermetic roster lookups: find_alpha misses -> minimal records.
        patcher = mock.patch.object(_council, "find_alpha", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _enqueue_sweep(self, handles=("rook", "vex"), **kwargs):
        return _aj.enqueue_pfp_backfill(list(handles), **kwargs)

    def test_sweep_generates_missing_and_reports_totals(self):
        self._register()
        job = self._enqueue_sweep()
        self.assertEqual(job["kind"], _aj.PFP_BACKFILL_KIND)
        self.assertEqual(job["lane"], _aj.PFP_JOB_LANE)
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "succeeded")
        result = rec["result"]
        self.assertTrue(result["ok"])
        self.assertEqual(result["total"], 2)
        self.assertEqual([g["handle"] for g in result["generated"]], ["rook", "vex"])
        self.assertEqual(result["skipped"], [])
        self.assertEqual(result["failed"], [])
        self.assertEqual(
            len(result["generated"]) + len(result["skipped"]) + len(result["failed"]),
            result["total"],
        )
        self.assertTrue((self.avatars_dir / "rook.webp").is_file())
        self.assertTrue((self.avatars_dir / "vex.webp").is_file())

    def test_progress_frames_track_per_handle(self):
        self._register()
        sub_id, q = self.runner.subscribe()
        self.addCleanup(self.runner.unsubscribe, sub_id)
        job = self._enqueue_sweep()
        events = self._collect_events(q, job["id"])
        progress = [ev for ev in events if ev["type"] == "job.progress"]
        # 5% at start, then 50% after rook (1/2) and 100% after vex (2/2).
        self.assertEqual([ev["progress_pct"] for ev in progress], [5, 50, 100])

    def test_second_sweep_skips_fresh_avatars(self):
        self._register()
        job1 = self._enqueue_sweep()
        rec1 = self._wait_terminal(job1["id"])
        self.assertEqual(rec1["status"], "succeeded")
        self.assertEqual(len(rec1["result"]["generated"]), 2)
        # Second (non-forced) sweep: both handles cached -> skipped, none generated.
        job2 = self._enqueue_sweep()
        self.assertNotEqual(job1["id"], job2["id"])
        rec2 = self._wait_terminal(job2["id"])
        self.assertEqual(rec2["status"], "succeeded")
        result = rec2["result"]
        self.assertEqual(result["generated"], [])
        self.assertEqual({s["handle"] for s in result["skipped"]}, {"rook", "vex"})
        self.assertTrue(all(s["reason"] == "cached" for s in result["skipped"]))
        self.assertEqual(result["total"], 2)
        # A forced sweep re-renders regardless of the cache.
        job3 = self._enqueue_sweep(force=True)
        rec3 = self._wait_terminal(job3["id"])
        self.assertEqual(rec3["status"], "succeeded")
        self.assertEqual({g["handle"] for g in rec3["result"]["generated"]}, {"rook", "vex"})

    def test_duplicate_sweep_dedupes_while_active(self):
        gen = _BlockingGenerator(block_handles={"rook"})
        self._register(gen)
        self.addCleanup(gen.release.set)
        job1 = self._enqueue_sweep()
        self.assertTrue(gen.started.wait(timeout=_WAIT_TIMEOUT_S))
        job2 = self._enqueue_sweep()
        job3 = self._enqueue_sweep(force=True)
        # The fixed pfp:backfill key dedupes the second call; force always starts fresh.
        self.assertEqual(job1["id"], job2["id"])
        self.assertNotEqual(job1["id"], job3["id"])
        gen.release.set()
        self.assertEqual(self._wait_terminal(job1["id"])["status"], "succeeded")
        rec3 = self._wait_terminal(job3["id"])
        self.assertEqual(rec3["status"], "succeeded")
        self.assertEqual(rec3["result"]["total"], 2)

    def test_cancel_stops_mid_batch(self):
        gen = _BlockingGenerator(block_handles={"rook"})  # rook is first in the list
        self._register(gen)
        self.addCleanup(gen.release.set)
        job = self._enqueue_sweep(handles=["rook", "vex"])
        self.assertTrue(gen.started.wait(timeout=_WAIT_TIMEOUT_S))
        self.runner.cancel_job(job["id"])
        gen.release.set()
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "cancelled")
        # The in-flight render finished (its file stays valid); the sweep never
        # started the next handle.
        self.assertTrue((self.avatars_dir / "rook.webp").is_file())
        self.assertFalse((self.avatars_dir / "vex.webp").exists())

    def test_auto_pfp_disabled_gate(self):
        _ap.save_config({"alpha_auto_pfp_enabled": False})
        self._register()
        job = self._enqueue_sweep()
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "failed")
        self.assertIn("auto-PFP", str(rec.get("error") or ""))
        # An explicit force bypasses the gate (the Human "Regenerate all" button).
        job2 = self._enqueue_sweep(force=True)
        rec2 = self._wait_terminal(job2["id"])
        self.assertEqual(rec2["status"], "succeeded")
        self.assertEqual(rec2["result"]["total"], 2)

    def test_invalid_handles_count_as_failed(self):
        self._register()
        job = self._enqueue_sweep(handles=["ok_handle", "bad handle"])
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "succeeded")
        result = rec["result"]
        self.assertEqual(result["total"], 2)
        self.assertEqual(len(result["generated"]), 1)
        self.assertEqual(result["generated"][0]["handle"], "ok_handle")
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["failed"][0]["code"], "invalid_handle")
        self.assertEqual(result["skipped"], [])
        self.assertEqual(
            len(result["generated"]) + len(result["skipped"]) + len(result["failed"]),
            result["total"],
        )

    def test_skip_handles_marks_already_processed(self):
        self._register()
        job = _aj.enqueue_pfp_backfill(["rook", "vex", "mira"], skip_handles=["vex"])
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "succeeded")
        result = rec["result"]
        self.assertEqual(result["total"], 3)
        self.assertEqual({g["handle"] for g in result["generated"]}, {"rook", "mira"})
        self.assertEqual(result["skipped"], [{"handle": "vex", "reason": "already_processed"}])
        self.assertEqual(result["failed"], [])

    def test_upload_protected_handles_are_never_rerendered(self):
        self._register()
        (self.avatars_dir / "rook.webp").write_bytes(_STUB_WEBP)
        (self.avatars_dir / "rook.meta.json").write_text(
            json.dumps({"handle": "rook", "source": "upload"}), encoding="utf-8"
        )
        job = self._enqueue_sweep(handles=["rook"], force=True)
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "succeeded")
        result = rec["result"]
        self.assertEqual(result["generated"], [])
        self.assertEqual(result["skipped"], [{"handle": "rook", "reason": "upload_protected"}])

    def test_handles_without_roster_lookup_use_minimal_records(self):
        # find_alpha is patched to miss (setUp): minimal {"handle", "name"} recs.
        self._register()
        job = self._enqueue_sweep(handles=["rook"])
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "succeeded")
        self.assertEqual([g["handle"] for g in rec["result"]["generated"]], ["rook"])
        meta = json.loads((self.avatars_dir / "rook.meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["handle"], "rook")

    def test_roster_fallback_without_handles_key(self):
        roster = [{"handle": "rook", "name": "Rook"}, {"handle": "vex", "name": "Vex"}]
        patcher = mock.patch.object(_council, "list_alphas", lambda: list(roster))
        patcher.start()
        self.addCleanup(patcher.stop)
        self._register()
        # No "handles" key in the payload: the handler walks council.list_alphas.
        job = self.runner.enqueue(_aj.PFP_BACKFILL_KIND, {"force": True})
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "succeeded")
        result = rec["result"]
        self.assertEqual(result["total"], 2)
        self.assertEqual({g["handle"] for g in result["generated"]}, {"rook", "vex"})

    def test_one_bad_handle_does_not_stall_the_sweep(self):
        gen = _BlockingGenerator(fail_handles={"vex"})
        self._register(gen)
        job = self._enqueue_sweep(handles=["rook", "vex"])
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "succeeded")
        result = rec["result"]
        self.assertEqual(result["total"], 2)
        self.assertEqual([g["handle"] for g in result["generated"]], ["rook"])
        self.assertEqual(len(result["failed"]), 1)
        self.assertEqual(result["failed"][0]["handle"], "vex")
        self.assertEqual(result["failed"][0]["code"], "generation_failed")


# ---------------------------------------------------------------------------
# avatar_routes async variants
# ---------------------------------------------------------------------------


class TestPfpAsyncRoutes(_PfpSandboxTestCase):
    ROSTER = [
        {"handle": "wolfe", "name": "Wolfe"},
        {"handle": "kestrel", "name": "Kestrel"},
        {"handle": "mira", "name": "Mira"},
    ]

    def setUp(self) -> None:
        super().setUp()
        self._register()  # stub generator for every enqueued job

    def _post(self, parts, query=None, body=None, srv=None, caller=None):
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        h = _FakeHandler(body=raw, caller=caller)
        _ar.handle_post_avatar(
            h, "/" + "/".join(parts), parts, query or {},
            srv=srv if srv is not None else _FakeSrv(self.ROSTER),
        )
        return h.status or 0, h.json_body or {}

    def test_regenerate_async_enqueues_and_answers_202(self):
        status, body = self._post(["api", "alphas", "wolfe", "avatar", "regenerate-async"])
        self.assertEqual(status, 202)
        self.assertTrue(body["ok"])
        self.assertTrue(body["accepted"])
        job_id = body["job_id"]
        self.assertEqual(body["stream_url"], "/api/jobs/%s/stream" % job_id)
        self.assertEqual(body["job"]["id"], job_id)
        self.assertEqual(body["job"]["kind"], _aj.PFP_GENERATE_KIND)
        self.assertEqual(body["job"]["lane"], _aj.PFP_JOB_LANE)
        rec = self._wait_terminal(job_id)
        self.assertEqual(rec["status"], "succeeded")
        self.assertTrue((self.avatars_dir / "wolfe.webp").is_file())

    def test_query_flag_and_body_flag_opt_into_async(self):
        status, body = self._post(
            ["api", "alphas", "kestrel", "avatar", "regenerate"], query={"async": ["1"]}
        )
        self.assertEqual(status, 202)
        kestrel_job = body["job_id"]
        status, body = self._post(
            ["api", "alphas", "mira", "avatar", "regenerate"], body={"async": True}
        )
        self.assertEqual(status, 202)
        mira_job = body["job_id"]
        # Wait on BOTH jobs: the lane is serial, so each render must finish.
        self.assertEqual(self._wait_terminal(kestrel_job)["status"], "succeeded")
        self.assertEqual(self._wait_terminal(mira_job)["status"], "succeeded")
        self.assertTrue((self.avatars_dir / "kestrel.webp").is_file())
        self.assertTrue((self.avatars_dir / "mira.webp").is_file())

    def test_human_regenerate_query_flag_opts_into_async(self):
        # wp-4y0.76 review: ?async=1 on the human regenerate path must answer
        # 202 exactly like every other regenerate endpoint documents.
        status, body = self._post(
            ["api", "alphas", "human", "avatar", "regenerate"], query={"async": ["1"]}
        )
        self.assertEqual(status, 202)
        self.assertTrue(body["ok"])
        self.assertTrue(body["accepted"])
        job_id = body["job_id"]
        self.assertEqual(body["stream_url"], "/api/jobs/%s/stream" % job_id)
        self.assertEqual(body["job"]["kind"], _aj.PFP_GENERATE_KIND)
        rec = self._wait_terminal(job_id)
        self.assertEqual(rec["status"], "succeeded")
        self.assertTrue((self.avatars_dir / "human.webp").is_file())

    def test_demo_mode_blocks_every_async_variant(self):
        srv = _FakeSrv(self.ROSTER, demo=True)
        cases = [
            (["api", "alphas", "wolfe", "avatar", "regenerate-async"], None),
            (["api", "alphas", "human", "avatar", "regenerate-async"], None),
            (["api", "alphas", "avatars", "regenerate-all-async"], None),
            (["api", "alphas", "human", "avatar", "regenerate"], {"async": ["1"]}),
            (["api", "alphas", "wolfe", "avatar", "regenerate"], {"async": ["1"]}),
        ]
        for parts, query in cases:
            with self.subTest(path="/".join(parts)):
                status, body = self._post(parts, query=query, srv=srv)
                self.assertEqual(status, 403)
                self.assertFalse(body["ok"])
        # Demo mode must not enqueue anything either.
        self.assertEqual(self.runner.list_jobs(kind=_aj.PFP_GENERATE_KIND)["jobs"], [])
        self.assertEqual(self.runner.list_jobs(kind=_aj.PFP_BACKFILL_KIND)["jobs"], [])

    def test_regenerate_all_async_sweeps_whole_roster(self):
        status, body = self._post(
            ["api", "alphas", "avatars", "regenerate-all-async"], body={"force": True}
        )
        self.assertEqual(status, 202)
        self.assertEqual(body["job"]["kind"], _aj.PFP_BACKFILL_KIND)
        rec = self._wait_terminal(body["job_id"])
        self.assertEqual(rec["status"], "succeeded")
        result = rec["result"]
        self.assertEqual(result["total"], 3)
        self.assertEqual({g["handle"] for g in result["generated"]}, {"wolfe", "kestrel", "mira"})

    def test_human_regenerate_async_renders_human_avatar(self):
        status, body = self._post(
            ["api", "alphas", "human", "avatar", "regenerate-async"],
            body={"prompt": "a smiling CEO"},
        )
        self.assertEqual(status, 202)
        rec = self._wait_terminal(body["job_id"])
        self.assertEqual(rec["status"], "succeeded")
        self.assertTrue((self.avatars_dir / "human.webp").is_file())

    def test_agent_caller_parity_on_async_paths(self):
        # An agent may only regenerate its own self-portrait — async included.
        status, body = self._post(
            ["api", "alphas", "wolfe", "avatar", "regenerate-async"],
            caller={"kind": "agent", "alpha_handle": "kestrel"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(body["code"], "self_pfp_only")
        status, body = self._post(
            ["api", "alphas", "kestrel", "avatar", "regenerate-async"],
            caller={"kind": "agent", "alpha_handle": "kestrel"},
        )
        self.assertEqual(status, 202)
        # Regenerate-all stays Human-only on the async path too.
        status, body = self._post(
            ["api", "alphas", "avatars", "regenerate-all-async"],
            body={},
            caller={"kind": "agent", "alpha_handle": "kestrel"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(body["code"], "human_approval_required")

    def test_sync_default_unchanged_and_enqueues_no_jobs(self):
        with mock.patch.object(_ap, "default_generator", side_effect=_fake_generator):
            status, body = self._post(["api", "alphas", "wolfe", "avatar", "regenerate"])
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue((self.avatars_dir / "wolfe.webp").is_file())
        # The synchronous path must not touch the job queue at all.
        self.assertEqual(self.runner.list_jobs(kind=_aj.PFP_GENERATE_KIND)["jobs"], [])
        self.assertEqual(self.runner.list_jobs(kind=_aj.PFP_BACKFILL_KIND)["jobs"], [])


class TestAsyncInputGuards(_PfpSandboxTestCase):
    """wp-4y0.76 review: malformed async inputs must not change behavior."""

    def setUp(self) -> None:
        super().setUp()
        self._register()  # stub generator for every enqueued job

    def test_body_async_rejects_non_finite_floats(self):
        # Python's JSON decoder accepts NaN/inf; they are truthy in Python but
        # carry no meaning as a flag (wp-4y0.76 review).
        self.assertFalse(_ar._body_async({"async": float("nan")}))
        self.assertFalse(_ar._body_async({"async": float("inf")}))
        self.assertFalse(_ar._body_async({"async": float("-inf")}))
        # Finite numbers and the usual spellings still work.
        self.assertTrue(_ar._body_async({"async": 1}))
        self.assertTrue(_ar._body_async({"async": 1.5}))
        self.assertTrue(_ar._body_async({"async": True}))
        self.assertFalse(_ar._body_async({"async": 0}))
        self.assertFalse(_ar._body_async({"async": 0.0}))
        self.assertFalse(_ar._body_async({"async": False}))
        self.assertTrue(_ar._body_async({"async": "1"}))
        self.assertFalse(_ar._body_async({"async": "no"}))
        self.assertFalse(_ar._body_async(None))

    def test_nan_async_body_stays_synchronous(self):
        raw = json.dumps({"async": float("nan")}).encode("utf-8")
        h = _FakeHandler(body=raw, caller={"kind": "human"})
        with mock.patch.object(_ap, "default_generator", side_effect=_fake_generator):
            _ar.handle_post_avatar(
                h,
                "/api/alphas/wolfe/avatar/regenerate",
                ["api", "alphas", "wolfe", "avatar", "regenerate"],
                {},
                srv=_FakeSrv([{"handle": "wolfe", "name": "Wolfe"}]),
            )
        self.assertEqual(h.status, 200)
        self.assertTrue(h.json_body["ok"])
        self.assertTrue((self.avatars_dir / "wolfe.webp").is_file())
        self.assertEqual(self.runner.list_jobs(kind=_aj.PFP_GENERATE_KIND)["jobs"], [])

    def test_bare_string_style_words_is_not_split_into_characters(self):
        # list("neon") would enqueue ['n', 'e', 'o', 'n']; a bare string is
        # one style override (wp-4y0.76 review).
        job = _aj.enqueue_pfp_backfill(
            ["rook"], style_words="neon", force=True, runner=self.runner
        )
        row = self.runner.get_job(job["id"])
        self.assertEqual(row["payload"]["style_words"], ["neon"])
        rec = self._wait_terminal(job["id"])
        self.assertEqual(rec["status"], "succeeded")
        self.assertTrue((self.avatars_dir / "rook.webp").is_file())

    def test_list_style_words_still_pass_through(self):
        job = _aj.enqueue_pfp_backfill(
            ["rook"], style_words=["neon", "chrome"], force=True, runner=self.runner
        )
        row = self.runner.get_job(job["id"])
        self.assertEqual(row["payload"]["style_words"], ["neon", "chrome"])


# ---------------------------------------------------------------------------
# janitor orphan-avatars phase
# ---------------------------------------------------------------------------


class _JanitorAvatarTestCase(unittest.TestCase):
    ROSTER = ("wolfe", "kestrel", "mira")

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-janitor-avatars-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.avatars_dir = self.tmp / "avatars"
        self.avatars_dir.mkdir(parents=True, exist_ok=True)
        self.cfg_path = self.tmp / "janitor-config.json"
        self.audit_path = self.tmp / "janitor-audit.jsonl"

        saved = os.environ.get("WOLFEPACK_AVATARS_DIR")
        os.environ["WOLFEPACK_AVATARS_DIR"] = str(self.avatars_dir)

        def _restore():
            if saved is None:
                os.environ.pop("WOLFEPACK_AVATARS_DIR", None)
            else:
                os.environ["WOLFEPACK_AVATARS_DIR"] = saved
        self.addCleanup(_restore)

        # The janitor reads the roster STRICTLY READ-ONLY from
        # council.ALPHAS_PATH (sandbox-redirected) and must never call
        # council.list_alphas() — that seeds/rewrites the roster file
        # (wp-4y0.76 review). Write the roster there for every test and
        # restore whatever was there before, so no live or sibling-test
        # state leaks.
        self.alphas_path = pathlib.Path(_council.ALPHAS_PATH)
        self._alphas_backup = (
            self.alphas_path.read_bytes() if self.alphas_path.is_file() else None
        )
        self._write_roster([{"handle": h, "name": h.capitalize()} for h in self.ROSTER])

        def _restore_alphas():
            # Unlink first: a test may have left a symlink here, and writing
            # through it would follow the link into someone else's tree.
            try:
                self.alphas_path.unlink()
            except OSError:
                pass
            if self._alphas_backup is not None:
                self.alphas_path.write_bytes(self._alphas_backup)
        self.addCleanup(_restore_alphas)

    # -- roster helpers ------------------------------------------------------

    def _write_roster(self, records) -> None:
        """Write the roster file the janitor reads (bytes/str pass through)."""
        self.alphas_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Replace any stale link/file: never write THROUGH a symlink.
            self.alphas_path.unlink()
        except OSError:
            pass
        if isinstance(records, (bytes, bytearray)):
            self.alphas_path.write_bytes(bytes(records))
        elif isinstance(records, str):
            self.alphas_path.write_text(records, encoding="utf-8")
        else:
            self.alphas_path.write_text(json.dumps(records), encoding="utf-8")

    def _remove_roster(self) -> None:
        try:
            self.alphas_path.unlink()
        except OSError:
            pass

    def _symlink_or_mock(self, link: pathlib.Path, target: pathlib.Path,
                         fallback_content: bytes = b""):
        """Context manager making *link* report as a symlink.

        Creates a real symlink when the OS allows it (unprivileged Windows
        accounts often do not); otherwise materializes *link* with
        *fallback_content* and patches ``pathlib.Path.is_symlink`` so *link*
        alone reports ``True`` (wp-4y0.76 review test spec).
        """
        try:
            os.symlink(str(target), str(link))
            return contextlib.nullcontext()
        except OSError:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.write_bytes(fallback_content)
            real_is_symlink = pathlib.Path.is_symlink
            link_str = str(link)

            def _fake(self):
                if str(self) == link_str:
                    return True
                return real_is_symlink(self)

            return mock.patch.object(pathlib.Path, "is_symlink", _fake)

    # -- layout helpers ------------------------------------------------------

    def _write(self, name: str, content=_STUB_WEBP, age_hours: float = 0.0) -> pathlib.Path:
        path = self.avatars_dir / name
        payload = content if isinstance(content, bytes) else json.dumps(content).encode("utf-8")
        path.write_bytes(payload)
        if age_hours > 0:
            old = time.time() - (age_hours * 3600.0)
            os.utime(path, (old, old))
        return path

    def _seed_layout(self) -> None:
        # Active handles (Human + roster): complete pairs survive every pass.
        self._write("human.webp")
        self._write("human.meta.json", {"handle": "human"})
        for handle in ("wolfe", "kestrel"):
            self._write("%s.webp" % handle)
            self._write("%s.meta.json" % handle, {"handle": handle})
        # mira is roster-active but has only a sidecar -> dangling (category 3).
        self._write("mira.meta.json", {"handle": "mira"})
        # Orphaned handle files (category 2): in no roster and no project seat.
        self._write("ghost.webp")
        self._write("ghost.meta.json", {"handle": "ghost"})
        self._write("rook.meta.json", {"handle": "rook"})
        # Temp files (category 1): the fresh one is kept, the stale ones pruned.
        self._write(".avatar-fresh1.webp.tmp", age_hours=0.0)
        self._write("render-stale.webp.tmp", age_hours=2.0)
        self._write("photo.part", age_hours=5.0)
        # A non-avatar file: never a candidate.
        self._write("README.md", "# avatars cache\n")

    def _service(self, projects_state=None) -> _jan.JanitorService:
        adapters = {
            "list_sessions": lambda: [],
            "read_config": lambda: {"archived_ids": []},
            "write_config": lambda patch: True,
            "load_den_lead": lambda: {},
            "active_provider_run_ids": lambda: set(),
            "unread_inbox_count": lambda pid: 0,
            "git_runner": lambda args, cwd, timeout: None,
        }
        if projects_state is not None:
            adapters["load_projects_state"] = lambda: projects_state
        return _jan.JanitorService(
            config_path=self.cfg_path, audit_path=self.audit_path, adapters=adapters
        )

    def _run(self, *, dry_run: bool, projects_state=None, **overrides) -> dict:
        svc = self._service(projects_state=projects_state)
        result = svc.run_tick(
            dry_run=dry_run,
            trigger="test",
            now_ts=time.time(),
            overrides=overrides or None,
        )
        self.assertTrue(result.get("ok"), result)
        return result

    def _read_audit(self) -> list[dict]:
        if not self.audit_path.is_file():
            return []
        entries = []
        for line in self.audit_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entries.append(json.loads(line))
        return entries


class TestJanitorOrphanAvatarsDryRun(_JanitorAvatarTestCase):
    def test_dry_run_plans_everything_without_unlinking(self):
        self._seed_layout()
        result = self._run(dry_run=True)
        report = result["orphan_avatars"]
        self.assertTrue(report["enabled"])
        self.assertTrue(report["dry_run"])
        self.assertTrue(report["roster_resolved"])
        self.assertEqual(report["active_handles"], ["human", "kestrel", "mira", "wolfe"])
        # Category 2: orphaned handle files.
        self.assertEqual(report["orphan_avatars_found"], 3)
        self.assertEqual(report["orphan_avatars_would_delete"], 3)
        self.assertEqual(report["orphan_avatars_deleted"], 0)
        # Category 3: dangling sidecar for an active handle.
        self.assertEqual(report["dangling_meta_found"], 1)
        self.assertEqual(report["dangling_meta_would_delete"], 1)
        self.assertEqual(report["dangling_meta_deleted"], 0)
        # Category 1: stale temps only (the fresh one is below the age floor).
        self.assertEqual(report["stale_avatar_temps_found"], 2)
        self.assertEqual(report["stale_avatar_temps_would_delete"], 2)
        self.assertEqual(report["stale_avatar_temps_deleted"], 0)
        self.assertEqual(len(report["items"]), 6)
        self.assertFalse(report["truncated"])
        self.assertEqual(report["errors"], [])
        # Every planned file is still on disk: dry run unlinks nothing.
        for name in ("ghost.webp", "ghost.meta.json", "rook.meta.json", "mira.meta.json",
                     "render-stale.webp.tmp", "photo.part"):
            self.assertTrue((self.avatars_dir / name).is_file(), name)
        # Active pairs and the fresh temp survive the plan untouched.
        for name in ("human.webp", "human.meta.json", "wolfe.webp", "wolfe.meta.json",
                     "kestrel.webp", "kestrel.meta.json", ".avatar-fresh1.webp.tmp", "README.md"):
            self.assertTrue((self.avatars_dir / name).is_file(), name)
        # The actions are recorded as would-delete, never delete.
        actions = [a for a in result["actions"] if a.get("phase") == "orphan_avatars"]
        self.assertEqual(len(actions), 6)
        self.assertTrue(all(a["action"] == "would_delete_avatar_file" for a in actions))
        # The summary carries the bead contract keys.
        summary = result["summary"]
        self.assertEqual(summary["orphan_avatars_found"], 3)
        self.assertEqual(summary["orphan_avatars_deleted"], 0)
        self.assertEqual(summary["stale_avatar_temps_deleted"], 0)
        # The audit trail records the plan.
        entries = self._read_audit()
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[-1]["dry_run"])
        self.assertEqual(entries[-1]["summary"]["orphan_avatars_found"], 3)


class TestJanitorOrphanAvatarsLive(_JanitorAvatarTestCase):
    def test_live_run_prunes_orphans_dangling_and_stale_temps(self):
        self._seed_layout()
        result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        self.assertFalse(report["dry_run"])
        self.assertEqual(report["orphan_avatars_deleted"], 3)
        self.assertEqual(report["dangling_meta_deleted"], 1)
        self.assertEqual(report["stale_avatar_temps_deleted"], 2)
        for name in ("ghost.webp", "ghost.meta.json", "rook.meta.json",
                     "mira.meta.json", "render-stale.webp.tmp", "photo.part"):
            self.assertFalse((self.avatars_dir / name).exists(), name)
        # Active pairs, the fresh temp and the readme survive.
        for name in ("human.webp", "human.meta.json", "wolfe.webp", "wolfe.meta.json",
                     "kestrel.webp", "kestrel.meta.json", ".avatar-fresh1.webp.tmp", "README.md"):
            self.assertTrue((self.avatars_dir / name).is_file(), name)
        actions = [a for a in result["actions"] if a.get("phase") == "orphan_avatars"]
        self.assertEqual(len(actions), 6)
        self.assertTrue(all(a["action"] == "delete_avatar_file" for a in actions))
        # The audit trail records the deletions.
        entries = self._read_audit()
        self.assertEqual(len(entries), 1)
        self.assertFalse(entries[-1]["dry_run"])
        summary = entries[-1]["summary"]
        self.assertEqual(summary["orphan_avatars_found"], 3)
        self.assertEqual(summary["orphan_avatars_deleted"], 3)
        self.assertEqual(summary["stale_avatar_temps_deleted"], 2)
        delete_actions = [a for a in entries[-1]["actions"]
                          if a.get("action") == "delete_avatar_file"]
        self.assertEqual(len(delete_actions), 6)

    def test_min_avatar_tmp_age_override(self):
        self._seed_layout()
        # A 3h floor: photo.part (5h) is pruned, render-stale (2h) is kept.
        result = self._run(dry_run=False, min_avatar_tmp_age_hours=3.0)
        report = result["orphan_avatars"]
        self.assertEqual(report["stale_avatar_temps_found"], 1)
        self.assertEqual(report["stale_avatar_temps_deleted"], 1)
        self.assertTrue((self.avatars_dir / "render-stale.webp.tmp").is_file())
        self.assertFalse((self.avatars_dir / "photo.part").exists())

    def test_project_seat_handles_are_protected(self):
        self._seed_layout()
        state = {"projects": [{"id": "p1", "lead_alpha_handle": "ghost"}]}
        result = self._run(dry_run=False, projects_state=state)
        report = result["orphan_avatars"]
        self.assertIn("ghost", report["active_handles"])
        # ghost's files survive; only rook.meta.json is an orphan now.
        self.assertEqual(report["orphan_avatars_found"], 1)
        self.assertEqual(report["orphan_avatars_deleted"], 1)
        self.assertTrue((self.avatars_dir / "ghost.webp").is_file())
        self.assertTrue((self.avatars_dir / "ghost.meta.json").is_file())
        self.assertFalse((self.avatars_dir / "rook.meta.json").exists())

    def test_unreadable_roster_skips_handle_rules_but_prunes_stale_temps(self):
        self._seed_layout()
        # The roster file exists but cannot be read: the phase must fail safe.
        with mock.patch.object(
            pathlib.Path, "read_text", side_effect=OSError("disk on fire")
        ):
            result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        self.assertFalse(report["roster_resolved"])
        # No handle-based file is touched when the roster cannot be resolved.
        for name in ("ghost.webp", "ghost.meta.json", "rook.meta.json", "mira.meta.json",
                     "human.webp", "human.meta.json", "wolfe.webp", "wolfe.meta.json",
                     "kestrel.webp", "kestrel.meta.json"):
            self.assertTrue((self.avatars_dir / name).is_file(), name)
        # Stale temps are age-gated and roster-independent: still pruned.
        self.assertEqual(report["stale_avatar_temps_deleted"], 2)
        self.assertFalse((self.avatars_dir / "photo.part").exists())
        self.assertFalse((self.avatars_dir / "render-stale.webp.tmp").exists())
        self.assertTrue((self.avatars_dir / ".avatar-fresh1.webp.tmp").is_file())

    def test_empty_roster_file_fails_safe_and_is_never_seeded(self):
        self._seed_layout()
        self._write_roster(b"")
        result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        self.assertFalse(report["roster_resolved"])
        self.assertEqual(report["orphan_avatars_found"], 0)
        self.assertEqual(report["orphan_avatars_deleted"], 0)
        self.assertEqual(report["stale_avatar_temps_deleted"], 2)
        self.assertTrue((self.avatars_dir / "ghost.webp").is_file())
        self.assertTrue((self.avatars_dir / "mira.meta.json").is_file())
        # The empty file was never overwritten with the seeded DEFAULT_ALPHAS.
        self.assertEqual(self.alphas_path.read_bytes(), b"")

    def test_symlinks_are_counted_and_never_deleted(self):
        outside = self.tmp / "outside.webp"
        outside.write_bytes(_STUB_WEBP)
        link = self.avatars_dir / "ghost.webp"
        try:
            os.symlink(str(outside), str(link))
        except OSError as exc:
            self.skipTest("symlinks unavailable on this system: %s" % exc)
        self._write("rook.meta.json", {"handle": "rook"})
        result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        self.assertEqual(report["skipped_symlinks"], 1)
        self.assertEqual(report["orphan_avatars_found"], 1)  # only rook.meta.json
        self.assertTrue(link.is_symlink())
        self.assertTrue(outside.is_file())
        self.assertFalse((self.avatars_dir / "rook.meta.json").exists())

    def test_symlinked_avatars_dir_is_refused(self):
        # wp-4y0.76 review: a symlinked avatars directory must refuse the
        # whole pass (mirrors avatar_pipeline._ensure_safe_avatar_target) —
        # the sweep never follows a link out of the cache root.
        real = self.tmp / "real-avatars"
        real.mkdir()
        (real / "ghost.webp").write_bytes(_STUB_WEBP)
        (real / "ghost.meta.json").write_bytes(json.dumps({"handle": "ghost"}).encode("utf-8"))
        link = self.tmp / "link-avatars"
        ctx = self._symlink_or_mock(link, real, fallback_content=b"")
        saved = os.environ["WOLFEPACK_AVATARS_DIR"]
        os.environ["WOLFEPACK_AVATARS_DIR"] = str(link)
        try:
            with ctx:
                result = self._run(dry_run=False)
        finally:
            os.environ["WOLFEPACK_AVATARS_DIR"] = saved
        report = result["orphan_avatars"]
        self.assertEqual(report["scanned"], 0)  # refused before any scan
        self.assertEqual(report["orphan_avatars_deleted"], 0)
        self.assertEqual(report["dangling_meta_deleted"], 0)
        self.assertEqual(report["stale_avatar_temps_deleted"], 0)
        self.assertTrue(any("symlink" in err for err in report["errors"]), report["errors"])
        # Everything inside the real directory is untouched.
        self.assertTrue((real / "ghost.webp").is_file())
        self.assertTrue((real / "ghost.meta.json").is_file())

    def test_active_handle_symlinked_portrait_protects_sidecar(self):
        # wp-4y0.76 review: an active handle whose portrait is a symlink must
        # NOT have its real sidecar deleted as dangling — the portrait was
        # skipped, not missing.
        self._seed_layout()
        outside = self.tmp / "outside-kestrel.webp"
        outside.write_bytes(_STUB_WEBP)
        link = self.avatars_dir / "kestrel.webp"
        link.unlink()
        ctx = self._symlink_or_mock(link, outside, fallback_content=_STUB_WEBP)
        with ctx:
            result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        # kestrel's sidecar survives: its portrait is a link the sweep
        # refused to touch, not a missing portrait. (mira.meta.json IS a
        # genuine dangling sidecar — the seeded layout leaves it behind — so
        # exactly one dangling deletion is expected, and it is mira's.)
        self.assertTrue((self.avatars_dir / "kestrel.meta.json").is_file())
        self.assertEqual(report["dangling_meta_deleted"], 1)
        self.assertEqual(report["skipped_symlinks"], 1)
        # The portrait entry and its link target survive.
        self.assertTrue(link.is_symlink() or link.is_file())
        self.assertTrue(outside.is_file())
        # The orphan/active rules still ran normally around it.
        self.assertFalse((self.avatars_dir / "ghost.webp").exists())

    def test_missing_avatars_dir_is_a_noop(self):
        missing = self.tmp / "no-such-avatars"
        saved = os.environ["WOLFEPACK_AVATARS_DIR"]
        os.environ["WOLFEPACK_AVATARS_DIR"] = str(missing)
        try:
            result = self._run(dry_run=False)
        finally:
            os.environ["WOLFEPACK_AVATARS_DIR"] = saved
        report = result["orphan_avatars"]
        self.assertEqual(report["scanned"], 0)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["orphan_avatars_deleted"], 0)

    def test_budget_truncates_after_two_items(self):
        self._seed_layout()
        result = self._run(dry_run=False, max_items_per_tick=2)
        report = result["orphan_avatars"]
        self.assertTrue(report["truncated"])
        self.assertEqual(report["truncated_reason"], "max_items_per_tick")
        # Sort order puts temps first (photo.part, then render-stale.webp.tmp).
        self.assertEqual(report["stale_avatar_temps_deleted"], 2)
        self.assertFalse((self.avatars_dir / "photo.part").exists())
        self.assertFalse((self.avatars_dir / "render-stale.webp.tmp").exists())
        # Orphans and the dangling sidecar waited for the next tick.
        self.assertEqual(report["orphan_avatars_deleted"], 0)
        self.assertEqual(report["dangling_meta_deleted"], 0)
        self.assertTrue((self.avatars_dir / "ghost.webp").is_file())
        self.assertTrue((self.avatars_dir / "mira.meta.json").is_file())
        skipped = [s for s in result["skipped"] if s.get("phase") == "orphan_avatars"]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["reason"], "budget_exhausted")


class TestJanitorRosterFileFailsafe(_JanitorAvatarTestCase):
    """The roster is read read-only from ``wolfeden-alphas.json`` (wp-4y0.76
    review). A missing, empty, malformed, symlinked or handleless roster must
    skip every handle rule AND never create or overwrite the roster file: the
    old ``council.list_alphas()`` call seeded DEFAULT_ALPHAS into it, which
    would also have let the sweep prune custom Alphas that are not built-ins.
    """

    def _seed_custom_alpha(self) -> None:
        # A custom Alpha (not a council built-in) whose avatar must survive.
        self._write("zephyr.webp")
        self._write("zephyr.meta.json", {"handle": "zephyr"})

    def test_missing_roster_file_is_never_created(self):
        self._seed_layout()
        self._seed_custom_alpha()
        self._remove_roster()
        result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        self.assertFalse(report["roster_resolved"])
        self.assertEqual(report["orphan_avatars_deleted"], 0)
        self.assertEqual(report["dangling_meta_deleted"], 0)
        # Custom Alpha avatars survive; the roster file is NOT created.
        self.assertTrue((self.avatars_dir / "zephyr.webp").is_file())
        self.assertTrue((self.avatars_dir / "zephyr.meta.json").is_file())
        self.assertFalse(self.alphas_path.exists())

    def test_empty_roster_file_is_never_overwritten(self):
        self._seed_layout()
        self._seed_custom_alpha()
        self._write_roster(b"")
        result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        self.assertFalse(report["roster_resolved"])
        self.assertEqual(report["orphan_avatars_deleted"], 0)
        self.assertTrue((self.avatars_dir / "zephyr.webp").is_file())
        # Still empty afterwards: the sweep never seeds DEFAULT_ALPHAS into it.
        self.assertEqual(self.alphas_path.read_bytes(), b"")

    def test_malformed_roster_file_is_left_untouched(self):
        self._seed_layout()
        self._seed_custom_alpha()
        broken = b"{not json at all"
        self._write_roster(broken)
        result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        self.assertFalse(report["roster_resolved"])
        self.assertEqual(report["orphan_avatars_deleted"], 0)
        self.assertTrue((self.avatars_dir / "zephyr.webp").is_file())
        # The malformed file is left byte-for-byte as it was.
        self.assertEqual(self.alphas_path.read_bytes(), broken)

    def test_symlinked_roster_file_is_never_followed(self):
        self._seed_layout()
        self._seed_custom_alpha()
        content = json.dumps([{"handle": "wolfe"}])
        real = self.tmp / "real-alphas.json"
        real.write_text(content, encoding="utf-8")
        self._remove_roster()
        ctx = self._symlink_or_mock(self.alphas_path, real, fallback_content=b"[]")
        with ctx:
            result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        self.assertFalse(report["roster_resolved"])
        self.assertEqual(report["orphan_avatars_deleted"], 0)
        self.assertTrue((self.avatars_dir / "zephyr.webp").is_file())
        # The symlink target was never read through nor rewritten.
        self.assertEqual(real.read_text(encoding="utf-8"), content)

    def test_handleless_roster_fails_safe_with_zero_deletions(self):
        # A non-empty roster with no usable handle must not collapse the
        # active set to {"human"} and wipe every Alpha avatar.
        self._seed_layout()
        self._seed_custom_alpha()
        self._write_roster([{}, 42, {"handle": "  "}, None])
        result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        self.assertFalse(report["roster_resolved"])
        self.assertEqual(report["orphan_avatars_found"], 0)
        self.assertEqual(report["orphan_avatars_deleted"], 0)
        self.assertEqual(report["dangling_meta_deleted"], 0)
        self.assertTrue((self.avatars_dir / "zephyr.webp").is_file())
        self.assertTrue((self.avatars_dir / "zephyr.meta.json").is_file())
        self.assertTrue((self.avatars_dir / "ghost.webp").is_file())

    def test_partially_valid_roster_still_resolves(self):
        # One valid handle is enough: the sweep runs with Human + that Alpha.
        self._seed_layout()
        self._write_roster([{"handle": "wolfe"}, {}])
        result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        self.assertTrue(report["roster_resolved"])
        self.assertEqual(report["active_handles"], ["human", "wolfe"])
        self.assertTrue((self.avatars_dir / "wolfe.webp").is_file())
        # kestrel is no longer roster-active: its pair is pruned.
        self.assertFalse((self.avatars_dir / "kestrel.webp").exists())
        self.assertFalse((self.avatars_dir / "kestrel.meta.json").exists())


class TestJanitorOrphanAvatarConfig(_JanitorAvatarTestCase):
    def test_disabled_config_leaves_everything_alone(self):
        self._seed_layout()
        self.cfg_path.write_text(
            json.dumps({"prune_orphan_avatars": False}), encoding="utf-8"
        )
        result = self._run(dry_run=False)
        report = result["orphan_avatars"]
        self.assertFalse(report["enabled"])
        self.assertEqual(report["scanned"], 0)
        self.assertTrue((self.avatars_dir / "ghost.webp").is_file())
        self.assertTrue((self.avatars_dir / "photo.part").is_file())

    def test_override_disables_phase(self):
        self._seed_layout()
        result = self._run(dry_run=False, prune_orphan_avatars=False)
        self.assertFalse(result["orphan_avatars"]["enabled"])
        self.assertTrue((self.avatars_dir / "ghost.webp").is_file())

    def test_defaults_are_on_with_one_hour_temp_floor(self):
        self.assertTrue(_jan.DEFAULT_JANITOR_CONFIG["prune_orphan_avatars"])
        self.assertEqual(_jan.DEFAULT_JANITOR_CONFIG["min_avatar_tmp_age_hours"], 1.0)

    def test_bool_key_must_be_a_bool(self):
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"prune_orphan_avatars": "yes"})

    def test_age_key_range_validated(self):
        self.assertEqual(
            _jan.validate_config_patch({"min_avatar_tmp_age_hours": 2.5}),
            {"min_avatar_tmp_age_hours": 2.5},
        )
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"min_avatar_tmp_age_hours": -1})
        with self.assertRaises(ValueError):
            _jan.validate_config_patch({"min_avatar_tmp_age_hours": 8761})
        # Zero is allowed: prune every temp regardless of age.
        self.assertEqual(
            _jan.validate_config_patch({"min_avatar_tmp_age_hours": 0}),
            {"min_avatar_tmp_age_hours": 0.0},
        )

    def test_normalize_falls_back_per_key(self):
        cfg = _jan.normalize_config({
            "prune_orphan_avatars": False,
            "min_avatar_tmp_age_hours": "not-a-number",
        })
        self.assertFalse(cfg["prune_orphan_avatars"])
        self.assertEqual(cfg["min_avatar_tmp_age_hours"], 1.0)

    def test_tmp_name_patterns(self):
        self.assertTrue(_jan._is_avatar_tmp_name(".avatar-abc123.webp.tmp"))
        self.assertTrue(_jan._is_avatar_tmp_name("render.webp.tmp.3"))
        self.assertTrue(_jan._is_avatar_tmp_name("photo.part"))
        self.assertTrue(_jan._is_avatar_tmp_name(".AVATAR-XYZ.json"))
        self.assertFalse(_jan._is_avatar_tmp_name("wolfe.webp"))
        self.assertFalse(_jan._is_avatar_tmp_name("wolfe.meta.json"))


if __name__ == "__main__":
    unittest.main()