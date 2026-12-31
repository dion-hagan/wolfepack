#!/usr/bin/env python3
"""Hermetic tests for wp-gwn.1: auto-generated Den Lead PFP via the Core
SQLite WAL async job runner, the SSE live-swap banner and the ``#settings-pfp``
success banner.

Covers:
  - ``onboarding_forge`` cue derivation (handle slugging, pronouns->gender,
    sanitized style words) and ``enqueue_den_lead_pfp_job``: the descriptor is
    returned immediately (never blocks the Shift 1 redirect), the queued job's
    payload carries the forged name/pronouns/traits cues, per-handle
    idempotency re-attaches, and every failure mode (skip flag, demo mode,
    invalid handle, broken pipeline) degrades to ``skipped`` with the
    pronoun-emoji fallback instead of raising.
  - ``onboarding.handle_patch_onboarding``: completing ``den_lead_setup``
    returns ``pfp_job`` on the 200 response with the full onboarding state
    (Shift 1 payload) intact; other patches never enqueue; the state file
    never persists ``pfp_job``.
  - ``js/onboarding-pfp-banner.js`` (Node behavioural tests): ``succeeded``
    live-swaps the Den Lead avatar ``<img>`` (cache-busted ``?v=``) and renders
    the dismissible success banner with the ``#settings-pfp`` deep link;
    ``failed`` / ``cancelled`` / ``dead_letter`` quietly keep the emoji
    fallback; an unusable SSE stream falls back to job polling.
  - ``js/onboarding-wizard.js`` wiring: ``startPfpBanner`` watches (or lazily
    injects the banner script), mirrors the pending job in sessionStorage so
    it survives the Shift 1 redirect, and ``boot()`` resumes it.
  - Static hygiene: LF/no-BOM, ``node --check``, zero HTML sinks in both JS
    files, shared pending-job storage key.

Every test installs ``tests._isolation.install_test_sandbox()`` (done at import
below), then repoints ``WOLFEPACK_AVATARS_DIR`` / ``WOLFEPACK_AVATAR_CONFIG_PATH``
/ ``WOLFEPACK_JOBS_DB_PATH`` / ``WOLFEPACK_ONBOARDING_STATE_PATH`` at a private
tempdir and builds a fresh job runner, so no live state is touched.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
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
import council as _council  # noqa: E402
import job_runner as _jr  # noqa: E402
import onboarding as _onb  # noqa: E402
import onboarding_forge as _forge  # noqa: E402

BANNER_JS = WOLFEDEN_DIR / "js" / "onboarding-pfp-banner.js"
WIZARD_JS = WOLFEDEN_DIR / "js" / "onboarding-wizard.js"

#: A tiny but structurally valid WebP the stub generators write.
_STUB_WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 28
_JOB_ID_RE = re.compile(r"^job_[0-9a-f]{12}$")
_AVATAR_SRC_RE = re.compile(r"^/api/alphas/saga/avatar\?v=\d+$")
_WAIT_TIMEOUT_S = 20.0
_PENDING_STORAGE_KEY = "wolfeden_onboarding_pfp_job"

#: The Welcome Forge submission the tests replay (wp-gwn.3 shape + handle).
FORGED_PROFILE = {
    "name": "Saga Nightingale",
    "pronouns": "they/them",
    "emoji": "🦝",
    "traits": ["calm-under-fire", "high-agency", "plain-spoken"],
    "alpha_handle": "saga",
}

SAGA_ROSTER_REC = {
    "handle": "saga",
    "name": "Saga Nightingale",
    "pronouns": "they/them",
    "gender": "neutral",
    "traits": ["calm-under-fire", "high-agency", "plain-spoken"],
    "emoji": "🦝",
}

PFP_JOB_DESCRIPTOR = {
    "job_id": "job_abc123def456",
    "stream_url": "/api/jobs/job_abc123def456/stream",
    "status": "queued",
    "fallback_emoji": "🦝",
    "settings_url": "/#settings-pfp",
    "handle": "saga",
    "name": "Saga Nightingale",
    "avatar_url": "/api/alphas/saga/avatar",
}


def _fake_generator(prompt: str, out_path: pathlib.Path, size: int = 512) -> dict:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(_STUB_WEBP)
    return {"ok": True, "provider": _ap.PROVIDER_NANO_BANANA}


class _BlockingGenerator:
    """Stub generator that blocks on *block_handles* until released (the
    non-blocking-enqueue probe: the descriptor must come back while the
    render is still running)."""

    def __init__(self, *, block_handles=()):
        self._block = {str(h).lower() for h in block_handles}
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self, prompt: str, out_path: pathlib.Path, size: int = 512) -> dict:
        stem = pathlib.Path(out_path).stem.lower()
        if stem in self._block:
            self.started.set()
            self.release.wait(timeout=_WAIT_TIMEOUT_S)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(_STUB_WEBP)
        return {"ok": True, "provider": _ap.PROVIDER_NANO_BANANA}


class _FakeCouncil:
    def __init__(self, roster: list[dict]):
        self._roster = list(roster or [])

    def find_alpha(self, handle):
        text = str(handle or "").strip().lstrip("@").lower()
        for rec in self._roster:
            if str(rec.get("handle") or "").strip().lower() == text:
                return dict(rec)
        return None


class _FakeSrv:
    def __init__(self, roster: list[dict] | None = None, demo: bool = False, with_council: bool = True):
        self.DEMO_MODE = demo
        self._council = _FakeCouncil(roster or []) if with_council else None
        self._list_sessions_readonly = lambda: []
        self._read_app_version = lambda: "1.5.0"


class _FakeHandler:
    def __init__(self, body: bytes = b"", caller: dict | None = None):
        self._body = body
        self.headers = {"Content-Length": str(len(body))} if body else {}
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

    def _json(self, status: int, body: dict):
        self.status = status
        self.json_body = body


def _strip_js_comments(js: str) -> str:
    js = re.sub(r"/\*[\s\S]*?\*/", "", js)
    js = re.sub(r"//[^\n]*", "", js)
    return js


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is not installed")
    with tempfile.TemporaryDirectory(prefix="wp-gwn1-pfp-") as tmpdir:
        run_js = pathlib.Path(tmpdir) / "run.js"
        run_js.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(run_js)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    if proc.returncode != 0:
        raise AssertionError(
            f"node failed (rc={proc.returncode})\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


# ---------------------------------------------------------------------------
# Shared sandbox base
# ---------------------------------------------------------------------------


class _RealCouncil:
    def __init__(self, path: pathlib.Path):
        self._path = path

    def find_alpha(self, handle):
        return _council.find_alpha(handle, path=self._path)


class _DenLeadPfpSandbox(unittest.TestCase):
    """Private tempdir, env overrides and a fresh job runner per test."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp-gwn1-den-lead-pfp-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.avatars_dir = self.tmp / "avatars"
        self.avatars_dir.mkdir(parents=True, exist_ok=True)
        self.alphas_path = self.tmp / "alphas.json"

        self._saved_env: dict[str, str | None] = {}
        for key, value in (
            ("WOLFEPACK_AVATARS_DIR", str(self.avatars_dir)),
            ("WOLFEPACK_AVATAR_CONFIG_PATH", str(self.tmp / "avatar-config.json")),
            ("WOLFEPACK_JOBS_DB_PATH", str(self.tmp / "jobs.db")),
            ("WOLFEPACK_ONBOARDING_STATE_PATH", str(self.tmp / "onboarding.json")),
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


# ---------------------------------------------------------------------------
# Cue-derivation units (pure, no sandbox state)
# ---------------------------------------------------------------------------


class TestDenLeadPfpCueUnits(unittest.TestCase):
    def test_forge_module_exports_the_pfp_api(self):
        for name in (
            "PFP_SETTINGS_URL",
            "PFP_SETTINGS_HASH",
            "PFP_JOB_STATUS_QUEUED",
            "PFP_JOB_STATUS_SKIPPED",
            "derive_den_lead_handle",
            "pronouns_to_gender",
            "build_den_lead_pfp_cues",
            "enqueue_den_lead_pfp_job",
        ):
            self.assertIn(name, _forge.__all__)

    def test_derive_den_lead_handle_mirrors_the_wizard(self):
        self.assertEqual(_forge.derive_den_lead_handle("Saga Nightingale"), "saga-nightingale")
        self.assertEqual(_forge.derive_den_lead_handle("  Vega  "), "vega")
        self.assertEqual(_forge.derive_den_lead_handle("!!!"), "wolfe")
        self.assertEqual(_forge.derive_den_lead_handle(""), "wolfe")
        long_slug = _forge.derive_den_lead_handle("Supercalifragilisticexpialidocious Person")
        self.assertLessEqual(len(long_slug), 24)
        self.assertTrue(long_slug.startswith("supercalifragilistic"))

    def test_pronouns_to_gender_mirrors_the_wizard(self):
        self.assertEqual(_forge.pronouns_to_gender("he/him"), "male")
        self.assertEqual(_forge.pronouns_to_gender("SHE/HER"), "female")
        self.assertEqual(_forge.pronouns_to_gender("they/them"), "neutral")
        self.assertEqual(_forge.pronouns_to_gender("any"), "neutral")
        self.assertEqual(_forge.pronouns_to_gender(""), "neutral")

    def test_build_cues_full_profile(self):
        cues = _forge.build_den_lead_pfp_cues(FORGED_PROFILE)
        self.assertEqual(cues["handle"], "saga")
        self.assertEqual(cues["name"], "Saga Nightingale")
        self.assertEqual(cues["pronouns"], "they/them")
        self.assertEqual(cues["gender"], "neutral")
        self.assertEqual(cues["emoji"], "🦝")
        self.assertEqual(cues["traits"], FORGED_PROFILE["traits"])
        self.assertEqual(cues["style_words"], ["calm-under-fire", "high-agency", "plain-spoken"])
        self.assertEqual(cues["alpha_rec"]["handle"], "saga")
        self.assertEqual(cues["alpha_rec"]["name"], "Saga Nightingale")
        self.assertEqual(cues["alpha_rec"]["pronouns"], "they/them")
        self.assertEqual(cues["alpha_rec"]["traits"], FORGED_PROFILE["traits"])

    def test_build_cues_defaults_on_junk(self):
        cues = _forge.build_den_lead_pfp_cues({})
        self.assertEqual(cues["name"], "Wolfe")
        self.assertEqual(cues["handle"], "wolfe")
        self.assertEqual(cues["emoji"], "🐺")
        self.assertEqual(cues["traits"], [])
        # A non-dict degrades the same way instead of raising.
        junk = _forge.build_den_lead_pfp_cues("not a dict")
        self.assertEqual(junk["name"], "Wolfe")

    def test_build_cues_sanitizes_traits_and_style_words(self):
        cues = _forge.build_den_lead_pfp_cues({
            "name": "Neon",
            "traits": "<b>calm</b>",
        })
        # The trait path strips angle brackets; the style path strips whole
        # tags down to the word itself.
        self.assertEqual(len(cues["traits"]), 1)
        self.assertNotIn("<", cues["traits"][0])
        self.assertNotIn(">", cues["traits"][0])
        self.assertEqual(cues["style_words"], ["calm"])

        cues2 = _forge.build_den_lead_pfp_cues({
            "name": "Neon",
            "traits": ["NEON!!", "calm", "calm", "extra-one", "more-than-three"],
        })
        self.assertEqual(cues2["style_words"], ["neon", "calm", "extra-one"])

        cues3 = _forge.build_den_lead_pfp_cues({
            "name": "Neon",
            "traits": "calm-under-fire, high-agency, plain-spoken",
        })
        self.assertEqual(cues3["traits"], ["calm-under-fire", "high-agency", "plain-spoken"])

    def test_build_cues_clips_long_traits_and_names(self):
        cues = _forge.build_den_lead_pfp_cues({
            "name": "N" * 80,
            "traits": ["T" * 80],
        })
        self.assertLessEqual(len(cues["name"]), _forge.MAX_NAME_LENGTH)
        self.assertLessEqual(len(cues["traits"][0]), _forge.MAX_TRAIT_LENGTH)

    def test_build_cues_preserves_gender_when_pronouns_absent(self):
        cues = _forge.build_den_lead_pfp_cues({
            "name": "Nova",
            "gender": "female",
            "traits": ["bold", "sharp", "calm"],
        })
        self.assertEqual(cues["pronouns"], "")
        self.assertEqual(cues["gender"], "female")
        self.assertEqual(cues["alpha_rec"]["gender"], "female")

        # Unsafe gender strings are stripped cleanly instead of leaking into prompts.
        dirty = _forge.build_den_lead_pfp_cues({
            "name": "Nova",
            "gender": "<script>x</script>",
        })
        self.assertEqual(dirty["gender"], "")


# ---------------------------------------------------------------------------
# enqueue_den_lead_pfp_job (sandbox)
# ---------------------------------------------------------------------------


class TestEnqueueDenLeadPfpJob(_DenLeadPfpSandbox):
    def test_descriptor_returns_immediately_while_render_blocks(self):
        reg = _BlockingGenerator(block_handles=("saga",))
        self._register(generator_fn=reg)
        started = time.time()
        desc = _forge.enqueue_den_lead_pfp_job(
            FORGED_PROFILE, handle="saga", runner=self.runner, srv=_FakeSrv()
        )
        elapsed = time.time() - started
        # The descriptor comes back without waiting for the render.
        self.assertLess(elapsed, 2.0)
        self.assertEqual(desc["status"], "queued")
        self.assertTrue(reg.started.wait(timeout=5.0), "the render never started")
        reg.release.set()
        rec = self._wait_terminal(desc["job_id"])
        self.assertEqual(rec["status"], "succeeded")
        self.assertTrue((self.avatars_dir / "saga.webp").is_file())

    def test_queued_descriptor_shape(self):
        self._register()
        desc = _forge.enqueue_den_lead_pfp_job(
            FORGED_PROFILE, handle="saga", runner=self.runner, srv=_FakeSrv()
        )
        self.assertEqual(desc["status"], "queued")
        self.assertTrue(_JOB_ID_RE.match(desc["job_id"]), desc["job_id"])
        self.assertEqual(desc["stream_url"], "/api/jobs/%s/stream" % desc["job_id"])
        self.assertEqual(desc["settings_url"], "/#settings-pfp")
        self.assertEqual(desc["fallback_emoji"], "🦝")
        self.assertEqual(desc["handle"], "saga")
        self.assertEqual(desc["name"], "Saga Nightingale")
        self.assertEqual(desc["avatar_url"], "/api/alphas/saga/avatar")
        self._wait_terminal(desc["job_id"])

    def test_job_payload_carries_the_forged_cues(self):
        self._register()
        desc = _forge.enqueue_den_lead_pfp_job(
            FORGED_PROFILE, handle="saga", runner=self.runner, srv=_FakeSrv()
        )
        job = self.runner.get_job(desc["job_id"])
        payload = job["payload"]
        self.assertEqual(payload["handle"], "saga")
        alpha_rec = payload["alpha_rec"]
        self.assertEqual(alpha_rec["name"], "Saga Nightingale")
        self.assertEqual(alpha_rec["pronouns"], "they/them")
        self.assertEqual(alpha_rec["gender"], "neutral")
        self.assertEqual(alpha_rec["emoji"], "🦝")
        self.assertEqual(alpha_rec["traits"], FORGED_PROFILE["traits"])
        self.assertEqual(payload["style_words"], ["calm-under-fire", "high-agency", "plain-spoken"])
        rec = self._wait_terminal(desc["job_id"])
        self.assertEqual(rec["status"], "succeeded")
        self.assertTrue(rec["result"]["ok"])

    def test_idempotent_reforge_reattaches_to_the_same_job(self):
        reg = _BlockingGenerator(block_handles=("saga",))
        self._register(generator_fn=reg)
        first = _forge.enqueue_den_lead_pfp_job(FORGED_PROFILE, handle="saga", runner=self.runner)
        self.assertTrue(reg.started.wait(timeout=5.0))
        second = _forge.enqueue_den_lead_pfp_job(FORGED_PROFILE, handle="saga", runner=self.runner)
        self.assertEqual(second["job_id"], first["job_id"])
        reg.release.set()
        self.assertEqual(self._wait_terminal(first["job_id"])["status"], "succeeded")

    def test_skip_pfp_flag_and_demo_mode_degrade_to_skipped(self):
        skipped = _forge.enqueue_den_lead_pfp_job(
            FORGED_PROFILE, handle="saga", runner=self.runner, skip_pfp=True
        )
        self.assertEqual(skipped, {"status": "skipped", "reason": "skip_pfp", "fallback_emoji": "🦝"})

        demo = _forge.enqueue_den_lead_pfp_job(
            FORGED_PROFILE, handle="saga", runner=self.runner, srv=_FakeSrv(demo=True)
        )
        self.assertEqual(demo["status"], "skipped")
        self.assertEqual(demo["reason"], "demo_mode")
        self.assertEqual(demo["fallback_emoji"], "🦝")

    def test_invalid_handle_degrades_to_skipped(self):
        self._register()
        desc = _forge.enqueue_den_lead_pfp_job(
            FORGED_PROFILE, handle="Bad Handle!", runner=self.runner
        )
        self.assertEqual(desc, {"status": "skipped", "reason": "invalid_handle", "fallback_emoji": "🦝"})

    def test_empty_handle_falls_back_to_the_derived_slug(self):
        self._register()
        desc = _forge.enqueue_den_lead_pfp_job(FORGED_PROFILE, handle="", runner=self.runner)
        self.assertEqual(desc["status"], "queued")
        self.assertEqual(desc["handle"], "saga")
        self._wait_terminal(desc["job_id"])

    def test_pipeline_garbage_never_raises(self):
        self._register()
        desc = _forge.enqueue_den_lead_pfp_job("not a dict", runner=self.runner)
        self.assertEqual(desc["status"], "queued")
        self.assertEqual(desc["handle"], "wolfe")
        self._wait_terminal(desc["job_id"])

    def test_avatar_jobs_import_failure_degrades_quietly(self):
        with mock.patch.dict(sys.modules, {"avatar_jobs": None}):
            desc = _forge.enqueue_den_lead_pfp_job(FORGED_PROFILE, handle="saga")
        self.assertEqual(desc, {
            "status": "skipped",
            "reason": "avatar_jobs_unavailable",
            "fallback_emoji": "🦝",
        })

    def test_enqueue_exception_degrades_quietly(self):
        self._register()
        with mock.patch.object(
            _aj, "enqueue_pfp_generate", side_effect=RuntimeError("boom")
        ):
            desc = _forge.enqueue_den_lead_pfp_job(FORGED_PROFILE, handle="saga", runner=self.runner)
        self.assertEqual(desc, {
            "status": "skipped",
            "reason": "enqueue_failed",
            "fallback_emoji": "🦝",
        })

    def test_empty_job_row_degrades_quietly(self):
        self._register()
        with mock.patch.object(_aj, "enqueue_pfp_generate", return_value={}):
            desc = _forge.enqueue_den_lead_pfp_job(FORGED_PROFILE, handle="saga", runner=self.runner)
        self.assertEqual(desc["reason"], "enqueue_failed")
        self.assertEqual(desc["status"], "skipped")


# ---------------------------------------------------------------------------
# handle_patch_onboarding hook (sandbox)
# ---------------------------------------------------------------------------


class TestDenLeadPfpPatchHook(_DenLeadPfpSandbox):
    def _patch(self, srv, body: dict) -> _FakeHandler:
        handler = _FakeHandler(body=json.dumps(body).encode("utf-8"))
        handled = _onb.handle_patch_onboarding(
            handler, "/api/onboarding", ["api", "onboarding"], srv=srv
        )
        self.assertTrue(handled)
        return handler

    def test_completing_den_lead_setup_returns_pfp_job_and_intact_state(self):
        self._register()
        _council.upsert_alpha(
            {
                "handle": "saga",
                "name": "Saga Nightingale",
                "pronouns": "  They/Them  ",
                "gender": "neutral",
                "traits": ["calm-under-fire", "high-agency", "plain-spoken"],
                "emoji": "🦝",
            },
            path=self.alphas_path,
        )
        srv = _FakeSrv(roster=[], with_council=False)
        srv._council = _RealCouncil(self.alphas_path)
        handler = self._patch(srv, {
            "step": "den_lead_setup",
            "status": "done",
            "alpha_handle": "saga",
        })
        self.assertEqual(handler.status, 200)
        body = handler.json_body
        # The Shift 1 redirect payload is intact.
        self.assertTrue(body["ok"])
        self.assertIn("nudge", body)
        steps = body["steps"]
        self.assertEqual(steps["den_lead_setup"]["status"], "done")
        self.assertEqual(steps["den_lead_setup"]["alpha_handle"], "saga")
        # ...and the portrait job descriptor rides along.
        pfp = body["pfp_job"]
        self.assertEqual(pfp["status"], "queued")
        self.assertTrue(_JOB_ID_RE.match(pfp["job_id"]))
        self.assertEqual(pfp["stream_url"], "/api/jobs/%s/stream" % pfp["job_id"])
        self.assertEqual(pfp["settings_url"], "/#settings-pfp")
        self.assertEqual(pfp["fallback_emoji"], "🦝")
        self.assertEqual(pfp["name"], "Saga Nightingale")
        job = self.runner.get_job(pfp["job_id"])
        self.assertEqual(job["payload"]["alpha_rec"]["pronouns"], "they/them")
        self.assertEqual(job["payload"]["alpha_rec"]["gender"], "neutral")
        rec = self._wait_terminal(pfp["job_id"])
        self.assertEqual(rec["status"], "succeeded")

    def test_council_upsert_alpha_pronouns_round_trip_and_validation(self):
        created = _council.upsert_alpha(
            {
                "handle": "kestrel",
                "name": "Kestrel",
                "pronouns": "  She/Her ",
                "gender": "female",
                "emoji": "🦊",
                "traits": ["sharp", "fast", "calm"],
            },
            path=self.alphas_path,
        )
        self.assertEqual(created["pronouns"], "she/her")

        # Updating without pronouns preserves the existing value.
        updated = _council.upsert_alpha(
            {"handle": "kestrel", "name": "Kestrel Prime"},
            path=self.alphas_path,
        )
        self.assertEqual(updated["pronouns"], "she/her")

        # Omitting pronouns on create keeps backward compatibility (key absent).
        legacy = _council.upsert_alpha(
            {"handle": "legacy", "name": "Legacy", "gender": "male"},
            path=self.alphas_path,
        )
        self.assertNotIn("pronouns", legacy)
        self.assertEqual(legacy["gender"], "male")

        # Unsafe pronouns are rejected.
        with self.assertRaises(ValueError):
            _council.upsert_alpha(
                {"handle": "bad", "name": "Bad", "pronouns": "<script>x</script>"},
                path=self.alphas_path,
            )
        with self.assertRaises(ValueError):
            _council.upsert_alpha(
                {"handle": "bad2", "name": "Bad2", "pronouns": "a" * 33},
                path=self.alphas_path,
            )

    def test_resolve_den_lead_pfp_profile_infers_pronouns_from_gender_only_roster(self):
        _council.upsert_alpha(
            {"handle": "legacy-f", "name": "Vega", "gender": "female"},
            path=self.alphas_path,
        )
        _council.upsert_alpha(
            {"handle": "legacy-m", "name": "Flint", "gender": "male"},
            path=self.alphas_path,
        )
        _council.upsert_alpha(
            {"handle": "legacy-n", "name": "Rook", "gender": "neutral"},
            path=self.alphas_path,
        )
        srv = _FakeSrv(roster=[], with_council=False)
        srv._council = _RealCouncil(self.alphas_path)

        self.assertEqual(_onb._resolve_den_lead_pfp_profile("legacy-f", srv=srv)["pronouns"], "she/her")
        self.assertEqual(_onb._resolve_den_lead_pfp_profile("legacy-m", srv=srv)["pronouns"], "he/him")
        self.assertEqual(_onb._resolve_den_lead_pfp_profile("legacy-n", srv=srv)["pronouns"], "they/them")
        self.assertEqual(_onb._resolve_den_lead_pfp_profile("legacy-f", srv=srv)["gender"], "female")

    def test_in_progress_patch_never_enqueues(self):
        self._register()
        srv = _FakeSrv(roster=[SAGA_ROSTER_REC])
        handler = self._patch(srv, {
            "step": "den_lead_setup",
            "status": "in_progress",
            "alpha_handle": "saga",
        })
        self.assertEqual(handler.status, 200)
        self.assertNotIn("pfp_job", handler.json_body)

    def test_other_step_patch_never_enqueues(self):
        self._register()
        srv = _FakeSrv(roster=[SAGA_ROSTER_REC])
        handler = self._patch(srv, {"step": "first_project_pack", "status": "done"})
        self.assertEqual(handler.status, 200)
        self.assertNotIn("pfp_job", handler.json_body)

    def test_state_only_patch_never_enqueues(self):
        self._register()
        srv = _FakeSrv(roster=[SAGA_ROSTER_REC])
        handler = self._patch(srv, {"mode": "wizard"})
        self.assertEqual(handler.status, 200)
        self.assertNotIn("pfp_job", handler.json_body)

    def test_without_council_the_name_stand_in_still_queues(self):
        self._register()
        srv = _FakeSrv(roster=[], with_council=False)
        handler = self._patch(srv, {
            "step": "den_lead_setup",
            "status": "done",
            "alpha_handle": "saga",
        })
        self.assertEqual(handler.status, 200)
        pfp = handler.json_body["pfp_job"]
        self.assertEqual(pfp["status"], "queued")
        job = self.runner.get_job(pfp["job_id"])
        self.assertEqual(job["payload"]["alpha_rec"]["name"], "Saga")
        self._wait_terminal(pfp["job_id"])

    def test_demo_mode_is_403_and_queues_nothing(self):
        self._register()
        srv = _FakeSrv(demo=True)
        handler = self._patch(srv, {
            "step": "den_lead_setup",
            "status": "done",
            "alpha_handle": "saga",
        })
        self.assertEqual(handler.status, 403)
        self.assertEqual(handler.json_body["code"], "demo_mode")

    def test_enqueue_failure_keeps_the_shift_1_payload_intact(self):
        self._register()
        srv = _FakeSrv(roster=[SAGA_ROSTER_REC])
        with mock.patch.object(
            _aj, "enqueue_pfp_generate", side_effect=RuntimeError("boom")
        ):
            handler = self._patch(srv, {
                "step": "den_lead_setup",
                "status": "done",
                "alpha_handle": "saga",
            })
        self.assertEqual(handler.status, 200)
        body = handler.json_body
        self.assertTrue(body["ok"])
        self.assertEqual(body["steps"]["den_lead_setup"]["status"], "done")
        self.assertEqual(body["pfp_job"], {
            "status": "skipped",
            "reason": "enqueue_failed",
            "fallback_emoji": "🦝",
        })

    def test_pfp_job_is_never_persisted_to_the_state_file(self):
        self._register()
        srv = _FakeSrv(roster=[SAGA_ROSTER_REC])
        handler = self._patch(srv, {
            "step": "den_lead_setup",
            "status": "done",
            "alpha_handle": "saga",
        })
        self.assertEqual(handler.status, 200)
        state_path = pathlib.Path(os.environ["WOLFEPACK_ONBOARDING_STATE_PATH"])
        record = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertNotIn("pfp_job", record)
        steps = record.get("steps") or {}
        for step_rec in steps.values():
            if isinstance(step_rec, dict):
                self.assertNotIn("pfp_job", step_rec)


# ---------------------------------------------------------------------------
# Static JS hygiene
# ---------------------------------------------------------------------------


class TestPfpBannerJsStatic(unittest.TestCase):
    _BANNED_SINKS = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write")

    def _read_bytes(self, path: pathlib.Path) -> bytes:
        return path.read_bytes()

    def test_banner_and_wizard_are_lf_without_bom(self):
        for path in (BANNER_JS, WIZARD_JS):
            raw = self._read_bytes(path)
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has a BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} has CRLF line endings")

    def test_node_check_passes_on_both_files(self):
        node = shutil.which("node")
        if node is None:
            raise unittest.SkipTest("node is not installed")
        for path in (BANNER_JS, WIZARD_JS):
            proc = subprocess.run(
                [node, "--check", str(path)], capture_output=True, text=True, check=False
            )
            self.assertEqual(proc.returncode, 0, f"{path.name}: {proc.stderr}")

    def test_zero_html_sinks_in_both_files(self):
        for path in (BANNER_JS, WIZARD_JS):
            js = _strip_js_comments(path.read_text(encoding="utf-8"))
            for sink in self._BANNED_SINKS:
                self.assertNotIn(sink, js, f"{path.name} contains {sink}")

    def test_pending_storage_key_is_shared_between_wizard_and_banner(self):
        banner_src = BANNER_JS.read_text(encoding="utf-8")
        wizard_src = WIZARD_JS.read_text(encoding="utf-8")
        self.assertIn(_PENDING_STORAGE_KEY, banner_src)
        self.assertIn(_PENDING_STORAGE_KEY, wizard_src)

    def test_banner_module_umd_shape(self):
        out = _run_node(
            "const banner = require(" + json.dumps(str(BANNER_JS)) + ");\n"
            + """
const keys = Object.keys(banner).sort();
console.log(JSON.stringify({
  keys,
  internalKeys: Object.keys(banner._internal || {}).sort(),
  globalSet: typeof globalThis.WolfeDenOnboardingPfpBanner !== "undefined",
  globalSame: globalThis.WolfeDenOnboardingPfpBanner === banner
}));
"""
        )
        self.assertEqual(
            out["keys"], ["_internal", "clearPending", "resumePending", "watch"]
        )
        for key in ("normalizePfpJob", "avatarSrcFor", "renderBanner", "swapAvatars",
                    "PENDING_STORAGE_KEY", "SETTINGS_HASH", "BANNER_ID"):
            self.assertIn(key, out["internalKeys"])
        self.assertTrue(out["globalSet"])
        self.assertTrue(out["globalSame"])


# ---------------------------------------------------------------------------
# Banner behavioural tests (Node)
# ---------------------------------------------------------------------------

_JS_PRELUDE = r"""
class FakeClassList {
  constructor() { this._set = new Set(); }
  add(...cs) { cs.forEach(c => c && this._set.add(c)); }
  remove(...cs) { cs.forEach(c => c && this._set.delete(c)); }
  toggle(c, force) {
    const has = this._set.has(c);
    const shouldAdd = force === undefined ? !has : Boolean(force);
    if (shouldAdd) this._set.add(c);
    else this._set.delete(c);
    return shouldAdd;
  }
  contains(c) { return this._set.has(c); }
}

class FakeNode {
  constructor(tag, text) {
    this.tagName = String(tag || "").toUpperCase();
    this.nodeType = this.tagName === "#TEXT" ? 3 : 1;
    this._text = text === undefined ? "" : String(text);
    this.attrs = {};
    this.children = [];
    this.parentNode = null;
    this.classList = new FakeClassList();
    this.listeners = {};
    this.value = "";
    this.disabled = false;
    this.checked = false;
  }
  get className() { return Array.from(this.classList._set).join(" "); }
  set className(val) { this.classList._set = new Set(String(val || "").split(/\s+/).filter(Boolean)); }
  get textContent() {
    if (this.nodeType === 3) return this._text;
    return this.children.map(c => c.textContent).join("");
  }
  set textContent(val) {
    if (this.nodeType === 3) { this._text = String(val); return; }
    this.children = [new FakeNode("#TEXT", String(val))];
    this.children[0].parentNode = this;
  }
  get id() { return this.attrs.id || ""; }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === "class") this.className = String(v);
    if (k === "value") this.value = String(v);
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  appendChild(child) {
    if (!child) return child;
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const idx = this.children.indexOf(child);
    if (idx >= 0) this.children.splice(idx, 1);
    return child;
  }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  dispatch(type, ev) {
    const list = this.listeners[type] || [];
    const evt = Object.assign({ target: this, preventDefault() {}, stopPropagation() {} }, ev || {});
    for (const fn of list) fn(evt);
  }
  contains(node) {
    if (node === this) return true;
    return this.children.some(c => c.contains && c.contains(node));
  }
  focus() { if (global.document) global.document.activeElement = this; }
  click() { this.dispatch("click"); }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
  querySelectorAll(pred) {
    const hits = [];
    const visit = (n) => {
      for (const c of n.children) {
        if (c.nodeType === 1) {
          const match = typeof pred === "function" ? pred(c) : matchSelector(c, pred);
          if (match) hits.push(c);
          visit(c);
        }
      }
    };
    visit(this);
    return hits;
  }
}

function matchSimpleSelector(node, sel) {
  if (!node || node.nodeType !== 1) return false;
  let rest = String(sel || "").trim();
  if (!rest) return false;
  const tagMatch = rest.match(/^[a-zA-Z0-9_-]+/);
  if (tagMatch) {
    if (node.tagName.toLowerCase() !== tagMatch[0].toLowerCase()) return false;
    rest = rest.slice(tagMatch[0].length);
  }
  while (rest.length > 0) {
    if (rest.startsWith("#")) {
      const m = rest.match(/^#([a-zA-Z0-9_-]+)/);
      if (!m || node.attrs.id !== m[1]) return false;
      rest = rest.slice(m[0].length);
    } else if (rest.startsWith(".")) {
      const m = rest.match(/^\.([a-zA-Z0-9_-]+)/);
      if (!m || !node.classList.contains(m[1])) return false;
      rest = rest.slice(m[0].length);
    } else if (rest.startsWith("[")) {
      const m = rest.match(/^\[([^\]=]+)(?:="([^"]*)")?\]/);
      if (!m) return false;
      if (!Object.prototype.hasOwnProperty.call(node.attrs, m[1])) return false;
      if (m[2] !== undefined && node.attrs[m[1]] !== m[2]) return false;
      rest = rest.slice(m[0].length);
    } else {
      return false;
    }
  }
  return true;
}

function matchSelector(node, sel) {
  if (!node || node.nodeType !== 1) return false;
  const parts = String(sel || "").trim().split(/\s+/).filter(Boolean);
  if (parts.length === 0) return false;
  if (!matchSimpleSelector(node, parts[parts.length - 1])) return false;
  let cur = node;
  for (let i = parts.length - 2; i >= 0; i -= 1) {
    let found = null;
    let p = cur.parentNode;
    while (p) {
      if (p.nodeType === 1 && matchSimpleSelector(p, parts[i])) { found = p; break; }
      p = p.parentNode;
    }
    if (!found) return false;
    cur = found;
  }
  return true;
}

function makeFakeDoc() {
  const allNodes = [];
  const doc = {
    readyState: "complete",
    createElement(tag) { const n = new FakeNode(tag); allNodes.push(n); return n; },
    createTextNode(t) { const n = new FakeNode("#TEXT", t); allNodes.push(n); return n; },
    getElementById(id) { return allNodes.find(n => n.nodeType === 1 && n.attrs.id === id) || null; },
    querySelector(sel) { return allNodes.find(n => matchSelector(n, sel)) || null; },
    querySelectorAll(sel) { return allNodes.filter(n => matchSelector(n, sel)); },
    addEventListener() {},
    _allNodes: allNodes
  };
  doc.body = doc.createElement("body");
  doc.head = doc.createElement("head");
  return doc;
}

class FakeStorage {
  constructor() { this._d = {}; }
  setItem(k, v) { this._d[String(k)] = String(v); }
  getItem(k) { return Object.prototype.hasOwnProperty.call(this._d, String(k)) ? this._d[String(k)] : null; }
  removeItem(k) { delete this._d[String(k)]; }
}

class FakeEventSource {
  constructor(url) {
    this.url = String(url);
    this.listeners = {};
    this.closed = false;
    this.onerror = null;
    FakeEventSource.instances.push(this);
  }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  close() { this.closed = true; }
  fire(type, payload) {
    const list = this.listeners[type] || [];
    for (const fn of list) fn({ data: JSON.stringify(payload) });
  }
}
FakeEventSource.instances = [];

try { globalThis.EventSource = undefined; } catch (_) {}

const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const KEY = "wolfeden_onboarding_pfp_job";
"""


def _banner_script(scenario_js: str, job: dict | None = None) -> str:
    job = job if job is not None else PFP_JOB_DESCRIPTOR
    return (
        "const bannerPath = " + json.dumps(str(BANNER_JS)) + ";\n"
        + "const banner = require(bannerPath);\n"
        + "const PENDING_JOB = " + json.dumps(job) + ";\n"
        + _JS_PRELUDE
        + "async function main() {\n"
        + scenario_js
        + "\n}\nmain().catch(err => { console.error(err); process.exit(1); });\n"
    )


class TestPfpBannerJsBehaviour(unittest.TestCase):
    def test_succeeded_swaps_avatars_and_renders_the_success_banner(self):
        out = _run_node(_banner_script("""
  const doc = makeFakeDoc();
  const storage = new FakeStorage();
  const win = {
    location: { hash: "", href: "http://127.0.0.1:9/" },
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (id) => clearTimeout(id)
  };
  const outcomes = [];
  const handle = banner.watch(PENDING_JOB, {
    window: win, document: doc, EventSource: FakeEventSource,
    sessionStorage: storage, onSettled: (o) => outcomes.push(o)
  });
  const es = FakeEventSource.instances[0];

  const img = doc.createElement("img");
  img.setAttribute("class", "den-lead-avatar");
  doc.body.appendChild(img);
  const img2 = doc.createElement("img");
  img2.setAttribute("data-den-lead-avatar", "1");
  doc.body.appendChild(img2);
  const div = doc.createElement("div");
  div.setAttribute("class", "den-lead-avatar");
  doc.body.appendChild(div);

  const pendingDuring = storage.getItem(KEY);
  es.fire("job.succeeded", { job: { id: PENDING_JOB.job_id, status: "succeeded" } });

  const bannerEl = doc.getElementById("wdPfpSuccessBanner");
  const link = bannerEl ? bannerEl.children.find(c => c.tagName === "A") : null;
  const dismiss = bannerEl ? bannerEl.children.find(c => c.tagName === "BUTTON") : null;
  const hashBefore = win.location.hash;
  if (link) link.dispatch("click");
  const hashAfter = win.location.hash;
  if (dismiss) dismiss.dispatch("click");

  console.log(JSON.stringify({
    handleReturned: handle !== null,
    streamUrl: es.url,
    pendingDuring: pendingDuring ? JSON.parse(pendingDuring) : null,
    pendingAfter: storage.getItem(KEY),
    esClosed: es.closed,
    imgSrc: img.attrs.src || "",
    img2Src: img2.attrs.src || "",
    divSrc: div.attrs.src || "",
    bannerFound: !!bannerEl,
    bannerRole: bannerEl ? bannerEl.attrs.role : "",
    bannerText: bannerEl ? bannerEl.textContent : "",
    linkHref: link ? link.attrs.href : "",
    linkText: link ? link.textContent : "",
    dismissLabel: dismiss ? dismiss.attrs["aria-label"] : "",
    hashBefore: hashBefore,
    hashAfter: hashAfter,
    bannerInBodyAfterDismiss: bannerEl ? doc.body.children.indexOf(bannerEl) >= 0 : false,
    outcomes: outcomes
  }));
"""))
        self.assertTrue(out["handleReturned"])
        self.assertEqual(out["streamUrl"], "/api/jobs/job_abc123def456/stream?until_done=1")
        self.assertEqual(out["pendingDuring"]["job_id"], "job_abc123def456")
        self.assertIsNone(out["pendingAfter"])
        self.assertTrue(out["esClosed"])
        self.assertRegex(out["imgSrc"], _AVATAR_SRC_RE)
        self.assertRegex(out["img2Src"], _AVATAR_SRC_RE)
        self.assertEqual(out["divSrc"], "", "non-<img> nodes must not be swapped")
        self.assertTrue(out["bannerFound"])
        self.assertEqual(out["bannerRole"], "status")
        self.assertIn("Saga Nightingale", out["bannerText"])
        self.assertIn("ready", out["bannerText"])
        self.assertEqual(out["linkHref"], "#settings-pfp")
        self.assertEqual(out["linkText"], "Open Settings")
        self.assertEqual(out["dismissLabel"], "Dismiss")
        self.assertEqual(out["hashBefore"], "")
        self.assertEqual(out["hashAfter"], "#settings-pfp")
        self.assertFalse(out["bannerInBodyAfterDismiss"])
        self.assertEqual(out["outcomes"], ["succeeded"])

    def test_snapshot_frame_with_succeeded_status_settles(self):
        out = _run_node(_banner_script("""
  const doc = makeFakeDoc();
  const storage = new FakeStorage();
  const win = { location: { hash: "" } };
  const img = doc.createElement("img");
  img.setAttribute("class", "den-lead-avatar");
  doc.body.appendChild(img);
  banner.watch(PENDING_JOB, {
    window: win, document: doc, EventSource: FakeEventSource, sessionStorage: storage
  });
  const es = FakeEventSource.instances[0];
  es.fire("snapshot", { schema: "jobs/v1", scope: "job", job: { id: PENDING_JOB.job_id, status: "succeeded" } });
  console.log(JSON.stringify({
    esClosed: es.closed,
    imgSrc: img.attrs.src || "",
    banner: !!doc.getElementById("wdPfpSuccessBanner"),
    pending: storage.getItem(KEY)
  }));
"""))
        self.assertTrue(out["esClosed"])
        self.assertRegex(out["imgSrc"], _AVATAR_SRC_RE)
        self.assertTrue(out["banner"])
        self.assertIsNone(out["pending"])

    def test_failed_cancelled_and_dead_letter_stay_quiet(self):
        out = _run_node(_banner_script("""
  const results = [];
  for (const evt of ["job.failed", "job.cancelled", "job.dead_letter"]) {
    const doc = makeFakeDoc();
    const storage = new FakeStorage();
    const win = { location: { hash: "" } };
    const img = doc.createElement("img");
    img.setAttribute("class", "den-lead-avatar");
    doc.body.appendChild(img);
    const outcomes = [];
    const handle = banner.watch(PENDING_JOB, {
      window: win, document: doc, EventSource: FakeEventSource,
      sessionStorage: storage, onSettled: (o) => outcomes.push(o)
    });
    const es = FakeEventSource.instances[FakeEventSource.instances.length - 1];
    es.fire(evt, { job: { id: PENDING_JOB.job_id, status: evt.replace("job.", "") } });
    results.push({
      evt: evt,
      handleReturned: handle !== null,
      esClosed: es.closed,
      pending: storage.getItem(KEY),
      banner: !!doc.getElementById("wdPfpSuccessBanner"),
      imgSrc: img.attrs.src || "",
      hash: win.location.hash,
      outcomes: outcomes
    });
  }
  console.log(JSON.stringify(results));
"""))
        self.assertEqual(len(out), 3)
        for row in out:
            self.assertTrue(row["handleReturned"], row["evt"])
            self.assertTrue(row["esClosed"], row["evt"])
            self.assertIsNone(row["pending"], row["evt"])
            self.assertFalse(row["banner"], row["evt"] + " must not raise an error wall")
            self.assertEqual(row["imgSrc"], "", row["evt"] + " must keep the emoji fallback")
            self.assertEqual(row["hash"], "", row["evt"])
            self.assertEqual(row["outcomes"], ["quiet"], row["evt"])

    def test_invalid_jobs_watch_nothing_and_pending_helpers_work(self):
        out = _run_node(_banner_script("""
  const doc = makeFakeDoc();
  const storage = new FakeStorage();
  const win = { location: { hash: "" } };
  const opts = { window: win, document: doc, EventSource: FakeEventSource, sessionStorage: storage };
  const nullCases = [
    banner.watch(null, opts) === null,
    banner.watch({ status: "skipped", reason: "skip_pfp" }, opts) === null,
    banner.watch({}, opts) === null,
    banner.watch({ job_id: "" }, opts) === null
  ];
  const esCountAfterInvalid = FakeEventSource.instances.length;

  storage.setItem(KEY, JSON.stringify(PENDING_JOB));
  const resumed = banner.resumePending(opts);
  const es2 = FakeEventSource.instances[0];

  storage.setItem(KEY, "{broken json");
  const brokenResume = banner.resumePending(opts);
  const brokenCleared = storage.getItem(KEY);

  storage.setItem(KEY, JSON.stringify(PENDING_JOB));
  banner.clearPending(opts);
  const afterClear = storage.getItem(KEY);

  console.log(JSON.stringify({
    nullCases: nullCases,
    esCountAfterInvalid: esCountAfterInvalid,
    resumed: resumed !== null,
    resumedUrl: es2 ? es2.url : "",
    brokenResume: brokenResume === null,
    brokenCleared: brokenCleared,
    afterClear: afterClear
  }));
"""))
        self.assertEqual(out["nullCases"], [True, True, True, True])
        self.assertEqual(out["esCountAfterInvalid"], 0)
        self.assertTrue(out["resumed"])
        self.assertEqual(out["resumedUrl"], "/api/jobs/job_abc123def456/stream?until_done=1")
        self.assertTrue(out["brokenResume"])
        self.assertIsNone(out["brokenCleared"])
        self.assertIsNone(out["afterClear"])

    def test_stream_error_falls_back_to_job_polling(self):
        out = _run_node(_banner_script("""
  const doc = makeFakeDoc();
  const storage = new FakeStorage();
  const fetchUrls = [];
  let pollCount = 0;
  const fetchImpl = (url) => {
    fetchUrls.push(url);
    pollCount += 1;
    const status = pollCount === 1 ? "queued" : "succeeded";
    return Promise.resolve({
      ok: true, status: 200,
      text: () => Promise.resolve(JSON.stringify({ ok: true, job: { id: PENDING_JOB.job_id, status: status } }))
    });
  };
  const win = {
    location: { hash: "" },
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (id) => clearTimeout(id)
  };
  const img = doc.createElement("img");
  img.setAttribute("class", "den-lead-avatar");
  doc.body.appendChild(img);
  const outcomes = [];
  banner.watch(PENDING_JOB, {
    window: win, document: doc, EventSource: FakeEventSource, sessionStorage: storage,
    fetch: fetchImpl, pollIntervalMs: 5, onSettled: (o) => outcomes.push(o)
  });
  const es = FakeEventSource.instances[0];
  es.onerror();
  await sleep(120);
  console.log(JSON.stringify({
    esClosed: es.closed,
    fetchUrls: fetchUrls,
    outcomes: outcomes,
    imgSrc: img.attrs.src || "",
    banner: !!doc.getElementById("wdPfpSuccessBanner"),
    pending: storage.getItem(KEY)
  }));
"""))
        self.assertTrue(out["esClosed"])
        self.assertEqual(out["fetchUrls"], ["/api/jobs/job_abc123def456", "/api/jobs/job_abc123def456"])
        self.assertEqual(out["outcomes"], ["succeeded"])
        self.assertRegex(out["imgSrc"], _AVATAR_SRC_RE)
        self.assertTrue(out["banner"])
        self.assertIsNone(out["pending"])

    def test_no_eventsource_polls_until_done_then_gives_up_quietly(self):
        out = _run_node(_banner_script("""
  const doc = makeFakeDoc();
  const storage = new FakeStorage();
  const win = { location: { hash: "" } };
  const fetchUrls = [];
  const fetchOk = (url) => {
    fetchUrls.push(url);
    return Promise.resolve({
      ok: true, status: 200,
      text: () => Promise.resolve(JSON.stringify({ ok: true, job: { id: PENDING_JOB.job_id, status: "succeeded" } }))
    });
  };
  const img = doc.createElement("img");
  img.setAttribute("class", "den-lead-avatar");
  doc.body.appendChild(img);
  const outcomes1 = [];
  banner.watch(PENDING_JOB, {
    window: win, document: doc, sessionStorage: storage,
    fetch: fetchOk, pollIntervalMs: 3, onSettled: (o) => outcomes1.push(o)
  });
  await sleep(60);

  let runningCalls = 0;
  const fetchRunning = () => {
    runningCalls += 1;
    return Promise.resolve({
      ok: true, status: 200,
      text: () => Promise.resolve(JSON.stringify({ ok: true, job: { id: PENDING_JOB.job_id, status: "running" } }))
    });
  };
  const img2 = doc.createElement("img");
  img2.setAttribute("class", "den-lead-avatar");
  doc.body.appendChild(img2);
  const outcomes2 = [];
  banner.watch(PENDING_JOB, {
    window: win, document: doc, sessionStorage: storage,
    fetch: fetchRunning, pollIntervalMs: 2, maxPollAttempts: 2, onSettled: (o) => outcomes2.push(o)
  });
  await sleep(80);

  console.log(JSON.stringify({
    fetchUrls: fetchUrls,
    outcomes1: outcomes1,
    imgSrc: img.attrs.src || "",
    outcomes2: outcomes2,
    img2Src: img2.attrs.src || "",
    runningCalls: runningCalls,
    bannerCount: doc._allNodes.filter(n => n.attrs.id === "wdPfpSuccessBanner").length
  }));
"""))
        self.assertEqual(out["fetchUrls"], ["/api/jobs/job_abc123def456"])
        self.assertEqual(out["outcomes1"], ["succeeded"])
        self.assertRegex(out["imgSrc"], _AVATAR_SRC_RE)
        self.assertEqual(out["outcomes2"], ["quiet"])
        self.assertEqual(out["img2Src"], "")
        self.assertEqual(out["runningCalls"], 2)
        self.assertEqual(out["bannerCount"], 1)

    def test_normalize_pfp_job_rejects_unsafe_urls_and_falls_back_cleanly(self):
        out = _run_node(_banner_script("""
  const I = banner._internal;
  const badUrls = [
    "javascript:alert(1)",
    "data:image/svg+xml,<svg/>",
    "https://evil.example/x",
    "http://evil.example/x",
    "//evil.example/x",
    "/\\\\evil.example/x",
    "/api/jobs/a\\nb/stream",
    "api/jobs/1/stream"
  ];
  const results = badUrls.map(u => I.normalizePfpJob({
    job_id: "job_abc123def456",
    status: "queued",
    handle: "saga",
    stream_url: u,
    avatar_url: u,
    settings_url: u
  }));
  const noIdUnsafe = I.normalizePfpJob({
    status: "queued",
    stream_url: "javascript:alert(1)"
  });
  const ok = I.normalizePfpJob({
    job_id: "job_abc123def456",
    status: "queued",
    handle: "saga",
    stream_url: "/api/jobs/custom/stream",
    avatar_url: "/api/alphas/saga/avatar",
    settings_url: "/#settings-pfp"
  });
  console.log(JSON.stringify({ results, noIdUnsafe, ok }));
"""))
        for r in out["results"]:
            self.assertEqual(r["stream_url"], "/api/jobs/job_abc123def456/stream")
            self.assertEqual(r["avatar_url"], "/api/alphas/saga/avatar")
            self.assertEqual(r["settings_url"], "/#settings-pfp")
        self.assertIsNone(out["noIdUnsafe"])
        self.assertEqual(out["ok"]["stream_url"], "/api/jobs/custom/stream")
        self.assertEqual(out["ok"]["avatar_url"], "/api/alphas/saga/avatar")
        self.assertEqual(out["ok"]["settings_url"], "/#settings-pfp")

    def test_poll_401_and_404_settle_quietly_immediately(self):
        out = _run_node(_banner_script("""
  const runCase = async (httpStatus) => {
    const doc = makeFakeDoc();
    const storage = new FakeStorage();
    const win = { location: { hash: "" } };
    let calls = 0;
    const outcomes = [];
    const fetchImpl = () => {
      calls += 1;
      return Promise.resolve({ ok: false, status: httpStatus, text: () => Promise.resolve("{}") });
    };
    banner.watch(PENDING_JOB, {
      window: win, document: doc, sessionStorage: storage,
      fetch: fetchImpl, pollIntervalMs: 2, maxPollAttempts: 30,
      onSettled: (o) => outcomes.push(o)
    });
    await sleep(40);
    return { calls, outcomes, pending: storage.getItem(KEY) };
  };
  const r401 = await runCase(401);
  const r404 = await runCase(404);
  console.log(JSON.stringify({ r401, r404 }));
"""))
        for key in ("r401", "r404"):
            self.assertEqual(out[key]["calls"], 1)
            self.assertEqual(out[key]["outcomes"], ["quiet"])
            self.assertIsNone(out[key]["pending"])

    def test_live_swap_real_selectors_handle_guard_container_class_and_refresh_hooks(self):
        out = _run_node(_banner_script("""
  const doc = makeFakeDoc();
  const storage = new FakeStorage();
  const hookCalls = [];
  const win = {
    location: { hash: "" },
    WolfeDenAvatarRefresh: (h, src) => hookCalls.push(["global", h, src]),
    WolfeDenAlphaSelfPfp: { refresh: () => hookCalls.push(["selfPfp"]) },
    WolfeDenEmojiPfp: { refreshAll: () => hookCalls.push(["emojiPfp"]) }
  };

  // Matching .aspfp-img inside an avatar host container
  const host1 = doc.createElement("div");
  host1.setAttribute("class", "session-avatar");
  const aspfpMatch = doc.createElement("img");
  aspfpMatch.setAttribute("class", "aspfp-img");
  aspfpMatch.setAttribute("data-aspfp-img-handle", "saga");
  host1.appendChild(aspfpMatch);
  doc.body.appendChild(host1);

  // Other alpha's .aspfp-img MUST NOT be swapped!
  const hostOther = doc.createElement("div");
  hostOther.setAttribute("class", "session-avatar");
  const aspfpOther = doc.createElement("img");
  aspfpOther.setAttribute("class", "aspfp-img");
  aspfpOther.setAttribute("data-aspfp-img-handle", "wolfe");
  aspfpOther.setAttribute("src", "/api/alphas/wolfe/avatar");
  hostOther.appendChild(aspfpOther);
  doc.body.appendChild(hostOther);

  // .aspfp-user-img inside a container
  const hostUser = doc.createElement("div");
  hostUser.setAttribute("class", "user-avatar");
  const userImg = doc.createElement("img");
  userImg.setAttribute("class", "aspfp-user-img");
  hostUser.appendChild(userImg);
  doc.body.appendChild(hostUser);

  // #denLeadCard .session-avatar img AND data-avatar-handle (also verifies dedupe)
  const card = doc.createElement("div");
  card.setAttribute("id", "denLeadCard");
  const cardAvatarWrap = doc.createElement("div");
  cardAvatarWrap.setAttribute("class", "session-avatar");
  const cardImg = doc.createElement("img");
  cardImg.setAttribute("data-avatar-handle", "saga");
  cardImg.setAttribute("class", "den-lead-avatar");
  cardAvatarWrap.appendChild(cardImg);
  card.appendChild(cardAvatarWrap);
  doc.body.appendChild(card);

  const swappedNodes = [];
  const count = banner._internal.swapAvatars(PENDING_JOB, {
    o: { cacheBust: "42", onAvatarSwap: (_src, n) => swappedNodes.push(n) },
    win, doc
  });

  console.log(JSON.stringify({
    count,
    swappedLen: swappedNodes.length,
    aspfpMatchSrc: aspfpMatch.attrs.src || "",
    host1HasClass: host1.classList.contains("has-aspfp-img"),
    aspfpOtherSrc: aspfpOther.attrs.src || "",
    hostOtherHasClass: hostOther.classList.contains("has-aspfp-img"),
    userImgSrc: userImg.attrs.src || "",
    hostUserHasClass: hostUser.classList.contains("has-aspfp-img"),
    cardImgSrc: cardImg.attrs.src || "",
    cardWrapHasClass: cardAvatarWrap.classList.contains("has-aspfp-img"),
    bodyHasClass: doc.body.classList.contains("has-aspfp-img"),
    hookCalls
  }));
"""))
        self.assertEqual(out["count"], 3)
        self.assertEqual(out["swappedLen"], 3)
        self.assertEqual(out["aspfpMatchSrc"], "/api/alphas/saga/avatar?v=42")
        self.assertTrue(out["host1HasClass"])
        self.assertEqual(out["aspfpOtherSrc"], "/api/alphas/wolfe/avatar")
        self.assertFalse(out["hostOtherHasClass"])
        self.assertEqual(out["userImgSrc"], "/api/alphas/saga/avatar?v=42")
        self.assertTrue(out["hostUserHasClass"])
        self.assertEqual(out["cardImgSrc"], "/api/alphas/saga/avatar?v=42")
        self.assertTrue(out["cardWrapHasClass"])
        self.assertFalse(out["bodyHasClass"])
        hook_names = [h[0] for h in out["hookCalls"]]
        self.assertEqual(hook_names, ["global", "selfPfp", "emojiPfp"])

    def test_settings_jump_clicks_external_nav_and_falls_back_without_self_recursion(self):
        out = _run_node(_banner_script("""
  // Case 1: external settings nav button exists -> click it (never self-click banner link!)
  const doc1 = makeFakeDoc();
  const navBtn = doc1.createElement("button");
  navBtn.setAttribute("class", "settings-nav-item");
  navBtn.setAttribute("data-settings-jump", "sec-alpha-self-pfp");
  let navClicks = 0;
  navBtn.addEventListener("click", () => { navClicks += 1; });
  doc1.body.appendChild(navBtn);

  const win1 = { location: { hash: "" } };
  const banner1 = banner._internal.renderBanner(PENDING_JOB, { o: {}, win: win1, doc: doc1 });
  const link1 = banner1.children.find(c => c.tagName === "A");
  const linkJumpAttr = link1.attrs["data-settings-jump"] || "";
  link1.dispatch("click");

  // Case 2: no external nav button -> fallback to _switchView("settings") + scrollIntoView
  const doc2 = makeFakeDoc();
  const sec = doc2.createElement("div");
  sec.setAttribute("id", "sec-alpha-self-pfp");
  let scrolled = null;
  sec.scrollIntoView = (opts) => { scrolled = opts; };
  doc2.body.appendChild(sec);
  const views = [];
  const win2 = {
    location: { hash: "" },
    _switchView: (v) => views.push(v)
  };
  const banner2 = banner._internal.renderBanner(PENDING_JOB, { o: {}, win: win2, doc: doc2 });
  const link2 = banner2.children.find(c => c.tagName === "A");
  link2.dispatch("click");

  console.log(JSON.stringify({
    linkJumpAttr,
    navClicks,
    hash1: win1.location.hash,
    views,
    scrolled,
    hash2: win2.location.hash
  }));
"""))
        self.assertEqual(out["linkJumpAttr"], "sec-alpha-self-pfp")
        self.assertEqual(out["navClicks"], 1)
        self.assertEqual(out["hash1"], "#settings-pfp")
        self.assertEqual(out["views"], ["settings"])
        self.assertEqual(out["scrolled"], {"behavior": "smooth", "block": "start"})
        self.assertEqual(out["hash2"], "#settings-pfp")

    def test_hash_route_jumps_on_hashchange_and_direct_load(self):
        out = _run_node(_banner_script("""
  // Direct load with #settings-pfp
  const doc1 = makeFakeDoc();
  const navBtn1 = doc1.createElement("button");
  navBtn1.setAttribute("data-settings-jump", "sec-alpha-self-pfp");
  let directClicks = 0;
  navBtn1.addEventListener("click", () => { directClicks += 1; });
  doc1.body.appendChild(navBtn1);
  const win1Listeners = {};
  const win1 = {
    location: { hash: "#settings-pfp" },
    document: doc1,
    addEventListener: (t, fn) => {
      if (!win1Listeners[t]) win1Listeners[t] = [];
      win1Listeners[t].push(fn);
    }
  };
  const installed1 = banner._internal.installHashRoute(win1, doc1);
  const installedAgain = banner._internal.installHashRoute(win1, doc1);

  // Trigger hashchange to non-matching hash, then back to #settings-pfp
  win1.location.hash = "#other";
  for (const fn of (win1Listeners.hashchange || [])) fn();
  const afterOther = directClicks;
  win1.location.hash = "#settings-pfp";
  for (const fn of (win1Listeners.hashchange || [])) fn();

  console.log(JSON.stringify({
    installed1,
    installedAgain,
    listenerCount: (win1Listeners.hashchange || []).length,
    afterOther,
    finalClicks: directClicks
  }));
"""))
        self.assertTrue(out["installed1"])
        self.assertFalse(out["installedAgain"])
        self.assertEqual(out["listenerCount"], 1)
        self.assertEqual(out["afterOther"], 1)
        self.assertEqual(out["finalClicks"], 2)


# ---------------------------------------------------------------------------
# Wizard wiring (Node)
# ---------------------------------------------------------------------------


def _wizard_script(scenario_js: str) -> str:
    return (
        "const wizardPath = " + json.dumps(str(WIZARD_JS)) + ";\n"
        + "const PENDING_JOB = " + json.dumps(PFP_JOB_DESCRIPTOR) + ";\n"
        + _JS_PRELUDE
        + "async function main() {\n"
        + scenario_js
        + "\n}\nmain().catch(err => { console.error(err); process.exit(1); });\n"
    )


def _wizard_doc_mock(ready_state: str = "loading") -> str:
    return (
        "const head = new FakeNode(\"head\");\n"
        "const body = new FakeNode(\"body\");\n"
        "global.document = {\n"
        "  readyState: " + json.dumps(ready_state) + ",\n"
        "  activeElement: null,\n"
        "  body: body,\n"
        "  head: head,\n"
        "  createElement: t => new FakeNode(t),\n"
        "  createTextNode: t => new FakeNode(\"#TEXT\", t),\n"
        "  getElementById: () => null,\n"
        "  addEventListener() {}\n"
        "};\n"
    )


class TestWizardPfpWiring(unittest.TestCase):
    def test_start_pfp_banner_watches_and_persists_only_queued_jobs(self):
        out = _run_node(_wizard_script("""
  const mockWin = { location: { hash: "" }, addEventListener() {} };
  const watchCalls = [];
  mockWin.WolfeDenOnboardingPfpBanner = { watch: (j) => watchCalls.push(j) };
  const storage = new FakeStorage();
  global.window = mockWin;
  global.sessionStorage = storage;
  mockWin.sessionStorage = storage;
""" + _wizard_doc_mock() + """
  const wizard = require(wizardPath);
  const I = wizard._internal;
  I.startPfpBanner(PENDING_JOB);
  I.startPfpBanner({ status: "skipped", reason: "skip_pfp", fallback_emoji: "🦝" });
  I.startPfpBanner(null);
  console.log(JSON.stringify({
    watchCount: watchCalls.length,
    firstCall: watchCalls[0] || null,
    persisted: storage.getItem(KEY) ? JSON.parse(storage.getItem(KEY)) : null,
    hasInternals: ["persistPfpJob", "readPendingPfpJob", "clearPfpJob",
      "startPfpBanner", "resumePfpBanner", "injectPfpBannerScript",
      "PFP_JOB_STORAGE_KEY", "PFP_BANNER_SRC"].every(k => k in I),
    storageKey: I.PFP_JOB_STORAGE_KEY,
    bannerSrc: I.PFP_BANNER_SRC
  }));
"""))
        self.assertEqual(out["watchCount"], 1, "only the queued job may be watched")
        self.assertEqual(out["firstCall"], PFP_JOB_DESCRIPTOR)
        self.assertEqual(out["persisted"], PFP_JOB_DESCRIPTOR)
        self.assertTrue(out["hasInternals"])
        self.assertEqual(out["storageKey"], _PENDING_STORAGE_KEY)
        self.assertEqual(out["bannerSrc"], "/js/onboarding-pfp-banner.js")

    def test_start_pfp_banner_lazily_injects_the_banner_script(self):
        out = _run_node(_wizard_script("""
  const mockWin = { location: { hash: "" }, addEventListener() {} };
  const storage = new FakeStorage();
  global.window = mockWin;
  global.sessionStorage = storage;
  mockWin.sessionStorage = storage;
""" + _wizard_doc_mock() + """
  const wizard = require(wizardPath);
  const I = wizard._internal;

  // Path 1: the banner module is already loaded -> direct watch, no injection.
  const calls1 = [];
  mockWin.WolfeDenOnboardingPfpBanner = { watch: (j) => calls1.push(j) };
  I.startPfpBanner(PENDING_JOB);
  const headAfterDirect = global.document.head.children.length;

  // Path 2: lazy injection, then watch on script load.
  delete mockWin.WolfeDenOnboardingPfpBanner;
  I.startPfpBanner(PENDING_JOB);
  const script = global.document.head.children[global.document.head.children.length - 1] || null;
  const scriptSrc = script ? script.src : "";
  const scriptAsync = script ? script.async : null;
  const calls2 = [];
  mockWin.WolfeDenOnboardingPfpBanner = { watch: (j) => calls2.push(j) };
  if (script) script.dispatch("load");

  console.log(JSON.stringify({
    calls1Count: calls1.length,
    headAfterDirect: headAfterDirect,
    scriptSrc: scriptSrc,
    scriptAsync: scriptAsync,
    calls2Count: calls2.length,
    lazyJobMatches: !!(calls2[0] && calls2[0].job_id === PENDING_JOB.job_id)
  }));
"""))
        self.assertEqual(out["calls1Count"], 1)
        self.assertEqual(out["headAfterDirect"], 0)
        self.assertEqual(out["scriptSrc"], "/js/onboarding-pfp-banner.js")
        self.assertTrue(out["scriptAsync"])
        self.assertEqual(out["calls2Count"], 1)
        self.assertTrue(out["lazyJobMatches"])

    def test_resume_pfp_banner_resumes_or_injects(self):
        out = _run_node(_wizard_script("""
  const mockWin = { location: { hash: "" }, addEventListener() {} };
  const storage = new FakeStorage();
  global.window = mockWin;
  global.sessionStorage = storage;
  mockWin.sessionStorage = storage;
""" + _wizard_doc_mock() + """
  const wizard = require(wizardPath);
  const I = wizard._internal;
  const resumeCalls = [];
  mockWin.WolfeDenOnboardingPfpBanner = { resumePending: () => resumeCalls.push("direct") };

  storage.setItem(KEY, JSON.stringify(PENDING_JOB));
  I.resumePfpBanner();
  const directCount = resumeCalls.length;

  storage.removeItem(KEY);
  I.resumePfpBanner();
  const emptyCount = resumeCalls.length;

  storage.setItem(KEY, JSON.stringify(PENDING_JOB));
  delete mockWin.WolfeDenOnboardingPfpBanner;
  I.resumePfpBanner();
  const script = global.document.head.children[global.document.head.children.length - 1] || null;
  const lazyCalls = [];
  mockWin.WolfeDenOnboardingPfpBanner = { resumePending: () => lazyCalls.push("lazy") };
  if (script) script.dispatch("load");

  console.log(JSON.stringify({
    directCount: directCount,
    emptyCount: emptyCount,
    scriptInjected: !!script,
    scriptSrc: script ? script.src : "",
    lazyCount: lazyCalls.length
  }));
"""))
        self.assertEqual(out["directCount"], 1)
        self.assertEqual(out["emptyCount"], 1, "an empty pending slot must not resume")
        self.assertTrue(out["scriptInjected"])
        self.assertEqual(out["scriptSrc"], "/js/onboarding-pfp-banner.js")
        self.assertEqual(out["lazyCount"], 1)

    def test_boot_resumes_a_pending_job_that_survived_the_redirect(self):
        out = _run_node(_wizard_script("""
  const onboardingState = {
    version: 1,
    state: "not_started",
    mode: "wizard",
    dismissed: false,
    steps: {
      welcome: { status: "pending" },
      den_lead_setup: { status: "pending" },
      first_project_pack: { status: "pending" },
      first_task_launch: { status: "pending" },
      celebration_complete: { status: "pending" }
    }
  };
  const mockWin = {
    location: { href: "http://127.0.0.1:9/", search: "", hash: "", pathname: "/" },
    history: { state: null, replaceState(_st, _t, next) {} },
    localStorage: { setItem() {}, getItem() { return null; } },
    CustomEvent: class CustomEvent { constructor(type, opts) { this.type = type; this.detail = opts && opts.detail; } },
    dispatchEvent() {},
    addEventListener() {},
    fetch(url, opts) {
      const method = (opts && opts.method) || "GET";
      if (url === "/api/onboarding" && method === "GET") {
        return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify(onboardingState)) });
      }
      return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("{}") });
    }
  };
  const storage = new FakeStorage();
  storage.setItem(KEY, JSON.stringify(PENDING_JOB));
  const resumeCalls = [];
  mockWin.WolfeDenOnboardingPfpBanner = {
    resumePending: () => resumeCalls.push("boot"),
    watch: () => {}
  };
  mockWin.sessionStorage = storage;
  global.window = mockWin;
  global.sessionStorage = storage;

  const body = new FakeNode("body");
  function findById(id) {
    const walk = (n) => {
      for (const c of n.children) {
        if (c.nodeType === 1 && c.attrs.id === id) return c;
        const hit = walk(c);
        if (hit) return hit;
      }
      return null;
    };
    return walk(body);
  }
  global.document = {
    readyState: "complete",
    activeElement: null,
    body: body,
    createElement: t => new FakeNode(t),
    createTextNode: t => new FakeNode("#TEXT", t),
    getElementById: findById,
    addEventListener() {}
  };

  const wizard = require(wizardPath);
  await sleep(40);
  console.log(JSON.stringify({
    bootResumeCalls: resumeCalls.length,
    wizardLoaded: !!wizard && typeof wizard.open === "function"
  }));
"""))
        self.assertTrue(out["wizardLoaded"])
        self.assertEqual(
            out["bootResumeCalls"], 1,
            "boot() must resume the pending portrait job after the redirect",
        )


    def test_inject_pfp_banner_script_guards_duplicate_and_concurrent_loads(self):
        out = _run_node(_wizard_script("""
  const mockWin = { location: { hash: "" }, addEventListener() {} };
  global.window = mockWin;
  const head = new FakeNode("head");
  const body = new FakeNode("body");
  global.document = {
    readyState: "loading",
    activeElement: null,
    body: body,
    head: head,
    createElement: t => new FakeNode(t),
    createTextNode: t => new FakeNode("#TEXT", t),
    getElementById: () => null,
    querySelector: (sel) => head.querySelector(sel) || body.querySelector(sel),
    addEventListener() {}
  };
  const wizard = require(wizardPath);
  const I = wizard._internal;

  // Concurrent calls before load must append only ONE script tag and notify both.
  const fired = [];
  I.injectPfpBannerScript(() => fired.push("a"));
  I.injectPfpBannerScript(() => fired.push("b"));
  const scriptsDuring = head.children.length;
  const attr = head.children[0] ? head.children[0].attrs["data-wp-pfp-banner"] : "";
  head.children[0].dispatch("load");

  // Pre-existing script in DOM must not append a duplicate tag.
  delete mockWin.WolfeDenOnboardingPfpBanner;
  const firedPre = [];
  I.injectPfpBannerScript(() => firedPre.push("pre"));
  const scriptsAfterPre = head.children.length;
  head.children[0].dispatch("load");

  console.log(JSON.stringify({
    scriptsDuring,
    attr,
    fired,
    scriptsAfterPre,
    firedPre
  }));
"""))
        self.assertEqual(out["scriptsDuring"], 1)
        self.assertEqual(out["attr"], "1")
        self.assertEqual(out["fired"], ["a", "b"])
        self.assertEqual(out["scriptsAfterPre"], 1)
        self.assertEqual(out["firedPre"], ["pre"])


if __name__ == "__main__":
    unittest.main()
