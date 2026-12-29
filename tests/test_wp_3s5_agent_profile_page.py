"""Hermetic regression tests for Bead wp-3s5 (Bridge brg_6f281852cb).

The Agent Profile page: clicking any agent PFP opens a dedicated
``#agent=<handle>`` page (extracted modules ``agent_profile_routes.py``,
``js/agent-profile.js`` and ``css/agent-profile.css``) instead of the old
inline emoji popover, and the Emoji PFP Picker now lives on that page.

Covers:
1. Backend ``GET /api/agents/<handle>/profile`` (and the ``/api/alphas``
   alias) against a hermetic server: exact identity whitelist, exact
   telemetry math over seeded run metas (efficacy / efficiency / speed),
   recent-run attribution and ordering, thread/name query disambiguation,
   the human-owner profile, the graceful zero-state for an agent with no
   history, 400/404 error codes, demo mode, and a hard no-secret-leak
   contract (decoy API keys and the avatar image prompt never appear).
2. Live Playwright E2E: header-PFP click routes to the profile page (never
   the popover), Back/Close/Escape unmount with zero chat-DOM loss and no
   body lock, ``#agent=`` deep links boot straight into the page, the
   inline emoji picker on the page updates the hero PFP, a user-PFP click
   opens the human profile, and the geometry/theme matrix (desktop
   1280x800, iPad 820x1180, iOS 390x844; dark + light).
3. Static contracts: LF/no-BOM, ``node --check``, theme-token-only CSS,
   index.html/server.py thin wiring, stdlib-only route module, the Monolith
   Freeze guardrail, ``routes_static`` serving of the new assets, and the
   picker's profile-routing wiring.
"""

from __future__ import annotations

import ast
import base64
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
import urllib.request

TESTS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, launch_chromium_hermetic  # noqa: E402

install_test_sandbox()

from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_EVALUATE,
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)
from tests.test_wp_9sh_header_pfp_sync import WOLFE_WEBP_B64  # noqa: E402

import server as _server  # noqa: E402

PROFILE_PY = WOLFEDEN_DIR / "agent_profile_routes.py"
PROFILE_JS = WOLFEDEN_DIR / "js" / "agent-profile.js"
PROFILE_CSS = WOLFEDEN_DIR / "css" / "agent-profile.css"
PICKER_JS = WOLFEDEN_DIR / "js" / "emoji-pfp-picker.js"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
SERVER_PY = WOLFEDEN_DIR / "server.py"
TEST_FILE = pathlib.Path(__file__).resolve()
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"

# ---------------------------------------------------------------------------
# Fixture data: roster, sessions and run metas
# ---------------------------------------------------------------------------

# Decoys planted in roster records and the avatar sidecar. None of them may
# ever appear in a profile response (the identity payload is whitelisted).
DECOY_SECRET = "sk-LEAK-DO-NOT-SERVE"
DECOY_SECRET_2 = "sk-LEAK-SPRUCE-DO-NOT-SERVE"
DECOY_ROSTER_SECRET = "topsecret-value"
DECOY_SIDECAR_PROMPT = "hermetic fixture portrait"

SPRUCE_EMOJI = "\U0001f332"  # 🌲
WOLFE_EMOJI = "\U0001f43a"  # 🐺
NEON_EMOJI = "\U0001f98a"  # 🦊

ALPHA_ROSTER = [
    # The base smoke fixture's lead stays so the projects payload keeps working.
    {"handle": "sara", "name": "Sara", "gender": "she/her", "traits": [], "model": "claude-opus"},
    # File records win over the built-in DEFAULT_ALPHAS on handle dedup, so the
    # decoy secret fields below ride along in the merged roster and prove the
    # profile payload never copies them out.
    {
        "handle": "wolfe",
        "name": "Wolfe",
        "gender": "they/them",
        "emoji": WOLFE_EMOJI,
        "persona_prompt": "Alpha lead. Coordinates the pack and merges the work.",
        "traits": ["calm", "delegator"],
        "model": "claude-opus-5-5",
        "api_key": DECOY_SECRET,
        "secret": DECOY_ROSTER_SECRET,
    },
    {
        "handle": "spruce",
        "name": "Spruce",
        "gender": "she/her",
        "emoji": SPRUCE_EMOJI,
        "persona_prompt": "Pup builder for WolfeDen. Ships one bead at a time, tests first.",
        "traits": ["careful", "tests first"],
        "model": "claude-sonnet-5-5",
        "api_key": DECOY_SECRET_2,
    },
    # A roster agent with no sessions and no runs: the graceful zero state.
    {
        "handle": "neon",
        "name": "Neon",
        "gender": "they/them",
        "emoji": NEON_EMOJI,
        "persona_prompt": "Beta lead. Runs the domain team.",
        "traits": [],
        "model": "claude-sonnet-5-5",
    },
]


def _projects_payload(repo_dir):
    return {
        "projects": [
            {
                "id": "proj_smoke",
                "slug": "smoke",
                "name": "Smoke Repo",
                "cwd": str(repo_dir),
                "lead_alpha_handle": "sara",
                "status": "active",
                "packs": [
                    {"id": "claude", "name": "Claude Pack"},
                    {"id": "neon", "name": "Neon Pack"},
                ],
            }
        ],
        "active_project_id": "proj_smoke",
    }


def _profile_sessions():
    """Deterministic read-only session list (patches ``_list_sessions_readonly``).

    Order matters: ``_find_session_for_agent`` returns the first session whose
    ``alpha_handle`` matches, so ``spruce-1`` must come first for the bare
    ``/api/agents/spruce/profile`` case.
    """
    return [
        {
            "id": "harness:spruce-1",
            "display_title": "Spruce · wp-3s5 profile page",
            "alpha_handle": "spruce",
            "role": "pup",
            "tier": "pup",
            "run_id": "spruce-1",
            "project_id": "proj_smoke",
            "pack_id": "claude",
            "label": "Spruce: build wp-3s5 profile page",
            "resolved_model": "claude-sonnet-5-5",
            "alias_ids": [],
        },
        {
            "id": "harness:spruce-2",
            "display_title": "Spruce · wp-3s5 review fixes",
            "alpha_handle": "spruce",
            "role": "pup",
            "tier": "pup",
            "run_id": "spruce-2",
            "project_id": "proj_smoke",
            "pack_id": "claude",
            "label": "Spruce: fix review comments on wp-3s5",
            "alias_ids": [],
        },
        {
            "id": "harness:spruce-3",
            "display_title": "Spruce · wp-3s5 blocked",
            "alpha_handle": "spruce",
            "role": "pup",
            "tier": "pup",
            "run_id": "spruce-3",
            "project_id": "proj_smoke",
            "pack_id": "claude",
            "label": "Spruce: blocked on wp-3s5 merge",
            "alias_ids": [],
        },
        {
            "id": "harness:spruce-review-1",
            "display_title": "Review · Spruce wp-3s5",
            "alpha_handle": "spruce",
            "role": "reviewer",
            "tier": "reviewer",
            "run_id": "spruce-review-1",
            "project_id": "proj_smoke",
            "pack_id": "claude",
            "label": "Review Spruce wp-3s5 diff",
            "alias_ids": [],
        },
        {
            "id": "harness:wolfe-1",
            "display_title": "Wolfe · Den",
            "alpha_handle": "wolfe",
            "role": "alpha",
            "tier": "alpha",
            "run_id": "wolfe-1",
            "project_id": "proj_smoke",
            "pack_id": "neon",
            "label": "Wolfe: coordinate den handoff",
            "resolved_model": "claude-opus-5-5",
            "alias_ids": [],
        },
    ]


def _usage(input_tokens, cache_create, cache_read, output_tokens):
    return {
        "input_tokens": input_tokens,
        "cache_creation_input_tokens": cache_create,
        "cache_read_input_tokens": cache_read,
        "output_tokens": output_tokens,
    }


def _run_meta(run_id, *, title, role, status, started_at, duration_s, cost_usd, model, label, usage, sender):
    return {
        "run_id": run_id,
        "session_id": run_id,
        "agent_title": title,
        "role": role,
        "status": status,
        "label": label,
        "started_at": started_at,
        "duration_s": duration_s,
        "total_cost_usd": cost_usd,
        "model": model,
        "usage": {"usage": usage},
        "sender": sender,
    }


# Hand-computed expectations for the seeded runs (see the class docstrings for
# the arithmetic). Spruce owns four runs: one done cloud run with heavy cache
# reads, one done *local* run (``local-basalt`` model marker), one blocked run
# and one done review run attributed by its ``reviewer`` role.
RUN_METAS = {
    "spruce-1": _run_meta(
        "spruce-1",
        title="Spruce · wp-3s5 profile page",
        role="pup",
        status="done",
        started_at="2026-12-20T09:00:00Z",
        duration_s=120.0,
        cost_usd=0.40,
        model="claude-sonnet-5-5",
        label="Spruce: build wp-3s5 profile page",
        usage=_usage(1000, 500, 4500, 800),
        sender="spruce",
    ),
    "spruce-2": _run_meta(
        "spruce-2",
        title="Spruce · wp-3s5 review fixes",
        role="pup",
        status="done",
        started_at="2026-12-21T10:00:00Z",
        duration_s=60.0,
        cost_usd=0.0,
        model="local-basalt/qwen4-35b-a3b",
        label="Spruce: fix review comments on wp-3s5",
        usage=_usage(400, 0, 1800, 200),
        sender="spruce",
    ),
    "spruce-3": _run_meta(
        "spruce-3",
        title="Spruce · wp-3s5 blocked",
        role="pup",
        status="blocked",
        started_at="2026-12-22T08:00:00Z",
        duration_s=30.0,
        cost_usd=0.10,
        model="claude-sonnet-5-5",
        label="Spruce: blocked on wp-3s5 merge",
        usage=_usage(100, 50, 50, 50),
        sender="spruce",
    ),
    "spruce-review-1": _run_meta(
        "spruce-review-1",
        title="Review · Spruce wp-3s5",
        role="reviewer",
        status="done",
        started_at="2026-12-19T09:00:00Z",
        duration_s=90.0,
        cost_usd=0.25,
        model="claude-opus-5-5",
        label="Review Spruce wp-3s5 diff",
        usage=_usage(200, 100, 400, 50),
        sender="quill",
    ),
    "wolfe-1": _run_meta(
        "wolfe-1",
        title="Wolfe · Den",
        role="alpha",
        status="done",
        started_at="2026-12-21T12:00:00Z",
        duration_s=45.0,
        cost_usd=0.30,
        model="claude-opus-5-5",
        label="Wolfe: coordinate den handoff",
        usage={"input_tokens": 100, "output_tokens": 100},
        sender="wolfe",
    ),
    "human-1": _run_meta(
        "human-1",
        title="Human: ship the release",
        role="human",
        status="done",
        started_at="2026-12-22T12:00:00Z",
        duration_s=15.0,
        cost_usd=0.05,
        model="claude-opus-5-5",
        label="Human: ship the release",
        usage={"input_tokens": 50, "output_tokens": 25},
        sender="user",
    ),
}

SPRUCE_IDENTITY = {
    "handle": "spruce",
    "name": "Spruce",
    "role": "pup",
    "tier": "pup",
    "pronouns": "she/her",
    "bio": "Pup builder for WolfeDen. Ships one bead at a time, tests first.",
    "persona_prompt": "Pup builder for WolfeDen. Ships one bead at a time, tests first.",
    "traits": ["careful", "tests first"],
    "pack": "Claude Pack",
    "project_id": "proj_smoke",
    "project_name": "Smoke Repo",
    "model": "claude-sonnet-5-5",
    "thread_id": "harness:spruce-1",
    "avatar_url": "/api/alphas/spruce/avatar",
    "has_avatar": False,
    "emoji": SPRUCE_EMOJI,
}

SPRUCE_TELEMETRY = {
    "efficacy": {
        "total_runs": 4,
        "completed_runs": 3,
        "completion_rate_pct": 75.0,
        "review_approvals": 1,
        "review_total": 1,
        "review_approval_rate_pct": 100.0,
        "blocked_runs": 1,
        "blocked_rate_pct": 25.0,
    },
    "efficiency": {
        "avg_cost_usd": 0.1875,
        "total_cost_usd": 0.75,
        "local_runs": 1,
        "cloud_runs": 3,
        "local_ratio_pct": 25.0,
        "avg_tokens_per_run": 2550.0,
        "cache_hit_rate_pct": 74.2,
    },
    "speed": {
        "median_duration_s": 75.0,
        "avg_duration_s": 75.0,
        "avg_tok_s": 28.33,
    },
}

SPRUCE_RECENT_RUNS = [
    {
        "run_id": "spruce-3",
        "label": "Spruce: blocked on wp-3s5 merge",
        "status": "blocked",
        "model": "claude-sonnet-5-5",
        "duration_s": 30.0,
        "cost_usd": 0.1,
        "started_at": "2026-12-22T08:00:00Z",
        "bead_id": "wp-3s5",
    },
    {
        "run_id": "spruce-2",
        "label": "Spruce: fix review comments on wp-3s5",
        "status": "done",
        "model": "local-basalt/qwen4-35b-a3b",
        "duration_s": 60.0,
        "cost_usd": 0.0,
        "started_at": "2026-12-21T10:00:00Z",
        "bead_id": "wp-3s5",
    },
    {
        "run_id": "spruce-1",
        "label": "Spruce: build wp-3s5 profile page",
        "status": "done",
        "model": "claude-sonnet-5-5",
        "duration_s": 120.0,
        "cost_usd": 0.4,
        "started_at": "2026-12-20T09:00:00Z",
        "bead_id": "wp-3s5",
    },
    {
        "run_id": "spruce-review-1",
        "label": "Review Spruce wp-3s5 diff",
        "status": "done",
        "model": "claude-opus-5-5",
        "duration_s": 90.0,
        "cost_usd": 0.25,
        "started_at": "2026-12-19T09:00:00Z",
        "bead_id": "wp-3s5",
    },
]

WOLFE_IDENTITY = {
    "handle": "wolfe",
    "name": "Wolfe",
    "role": "alpha",
    "tier": "alpha",
    "pronouns": "they/them",
    "bio": "Alpha lead. Coordinates the pack and merges the work.",
    "persona_prompt": "Alpha lead. Coordinates the pack and merges the work.",
    "traits": ["calm", "delegator"],
    "pack": "Neon Pack",
    "project_id": "proj_smoke",
    "project_name": "Smoke Repo",
    "model": "claude-opus-5-5",
    "thread_id": "harness:wolfe-1",
    "avatar_url": "/api/alphas/wolfe/avatar",
    "has_avatar": False,
    "emoji": WOLFE_EMOJI,
}

WOLFE_TELEMETRY = {
    "efficacy": {
        "total_runs": 1,
        "completed_runs": 1,
        "completion_rate_pct": 100.0,
        "review_approvals": 0,
        "review_total": 0,
        "review_approval_rate_pct": None,
        "blocked_runs": 0,
        "blocked_rate_pct": 0.0,
    },
    "efficiency": {
        "avg_cost_usd": 0.3,
        "total_cost_usd": 0.3,
        "local_runs": 0,
        "cloud_runs": 1,
        "local_ratio_pct": 0.0,
        "avg_tokens_per_run": 200.0,
        "cache_hit_rate_pct": 0.0,
    },
    "speed": {
        "median_duration_s": 45.0,
        "avg_duration_s": 45.0,
        "avg_tok_s": 4.44,
    },
}

HUMAN_IDENTITY = {
    "handle": "human",
    "name": "You",
    "role": "human",
    "tier": "",
    "pronouns": "",
    "bio": "",
    "persona_prompt": "",
    "traits": [],
    "pack": "",
    "project_id": "",
    "project_name": "",
    "model": "",
    "thread_id": "",
    "avatar_url": "/api/alphas/human/avatar",
    "has_avatar": False,
    "emoji": "",
}

HUMAN_TELEMETRY = {
    "efficacy": {
        "total_runs": 1,
        "completed_runs": 1,
        "completion_rate_pct": 100.0,
        "review_approvals": 0,
        "review_total": 0,
        "review_approval_rate_pct": None,
        "blocked_runs": 0,
        "blocked_rate_pct": 0.0,
    },
    "efficiency": {
        "avg_cost_usd": 0.05,
        "total_cost_usd": 0.05,
        "local_runs": 0,
        "cloud_runs": 1,
        "local_ratio_pct": 0.0,
        "avg_tokens_per_run": 75.0,
        "cache_hit_rate_pct": 0.0,
    },
    "speed": {
        "median_duration_s": 15.0,
        "avg_duration_s": 15.0,
        "avg_tok_s": 5.0,
    },
}

NEON_IDENTITY = {
    "handle": "neon",
    "name": "Neon",
    "role": "alpha",
    "tier": "",
    "pronouns": "they/them",
    "bio": "Beta lead. Runs the domain team.",
    "persona_prompt": "Beta lead. Runs the domain team.",
    "traits": [],
    "pack": "",
    "project_id": "",
    "project_name": "",
    "model": "claude-sonnet-5-5",
    "thread_id": "",
    "avatar_url": "/api/alphas/neon/avatar",
    "has_avatar": False,
    "emoji": NEON_EMOJI,
}

NEON_ZERO_TELEMETRY = {
    "efficacy": {
        "total_runs": 0,
        "completed_runs": 0,
        "completion_rate_pct": None,
        "review_approvals": 0,
        "review_total": 0,
        "review_approval_rate_pct": None,
        "blocked_runs": 0,
        "blocked_rate_pct": None,
    },
    "efficiency": {
        "avg_cost_usd": None,
        "total_cost_usd": None,
        "local_runs": 0,
        "cloud_runs": 0,
        "local_ratio_pct": None,
        "avg_tokens_per_run": None,
        "cache_hit_rate_pct": None,
    },
    "speed": {
        "median_duration_s": None,
        "avg_duration_s": None,
        "avg_tok_s": None,
    },
}

TOP_LEVEL_KEYS = {"ok", "handle", "identity", "telemetry", "recent_runs"}
IDENTITY_KEYS = set(SPRUCE_IDENTITY)
EFFICACY_KEYS = {
    "total_runs",
    "completed_runs",
    "completion_rate_pct",
    "review_approvals",
    "review_total",
    "review_approval_rate_pct",
    "blocked_runs",
    "blocked_rate_pct",
}
EFFICIENCY_KEYS = {
    "avg_cost_usd",
    "total_cost_usd",
    "local_runs",
    "cloud_runs",
    "local_ratio_pct",
    "avg_tokens_per_run",
    "cache_hit_rate_pct",
}
SPEED_KEYS = {"median_duration_s", "avg_duration_s", "avg_tok_s"}
RECENT_RUN_KEYS = {"run_id", "label", "status", "model", "duration_s", "cost_usd", "started_at", "bead_id"}

LEAK_NEEDLES = (
    DECOY_SECRET,
    DECOY_SECRET_2,
    DECOY_ROSTER_SECRET,
    "api_key",
    DECOY_SIDECAR_PROMPT,
    "password",
    "ANTHROPIC_API_KEY",
)


class _ProfileFixtures(_HermeticE2EServerMixin):
    """Shared hermetic fixture tree for the wp-3s5 test classes."""

    def _seed_fixtures(self):
        super()._seed_fixtures()
        # Roster + projects rewrite (the base seed only has ``sara`` and no packs).
        self._write_json(self.alphas_path, {"alphas": ALPHA_ROSTER})
        self._write_json(self.projects_path, _projects_payload(self.repo_dir))
        # Bounded runs scan reads *.meta.json flat under the runs dir.
        for run_id, meta in RUN_METAS.items():
            self._write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        # A malformed file must be skipped, never crash the scan.
        (self.runs_dir / "corrupt.meta.json").write_text("{not json", encoding="utf-8")

    def setUp(self):
        super().setUp()
        sessions = _profile_sessions()
        self._patch(_server, "_list_sessions_readonly", lambda: [dict(s) for s in sessions])

    # -- helpers -------------------------------------------------------------

    def _profile_request(self, path):
        """GET *path*; returns ``(status, parsed_body)`` including 4xx bodies.

        ``_http_request`` from the smoke mixin raises on 4xx, so the error-code
        tests need this variant that reads the HTTPError body instead.
        """
        request = urllib.request.Request(self.base_url + path)
        try:
            with urllib.request.urlopen(request, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}


# ---------------------------------------------------------------------------
# Backend API tests
# ---------------------------------------------------------------------------


class TestAgentProfileAPI(_ProfileFixtures, unittest.TestCase):
    """``GET /api/agents/<handle>/profile`` exact-contract tests."""

    def test_spruce_profile_exact_identity_telemetry_and_recent_runs(self):
        status, body = self._profile_request("/api/agents/spruce/profile")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["handle"], "spruce")
        self.assertEqual(body["identity"], SPRUCE_IDENTITY)
        self.assertEqual(body["telemetry"], SPRUCE_TELEMETRY)
        self.assertEqual(body["recent_runs"], SPRUCE_RECENT_RUNS)

    def test_wolfe_profile_identity_and_telemetry(self):
        status, body = self._profile_request("/api/agents/wolfe/profile")
        self.assertEqual(status, 200)
        identity = body["identity"]
        # has_avatar depends on sandbox avatar state (the Playwright class seeds
        # a wolfe portrait), so only its type is contractual here.
        self.assertIsInstance(identity.pop("has_avatar"), bool)
        expected = {k: v for k, v in WOLFE_IDENTITY.items() if k != "has_avatar"}
        self.assertEqual(identity, expected)
        self.assertEqual(body["telemetry"], WOLFE_TELEMETRY)
        self.assertEqual(
            body["recent_runs"],
            [
                {
                    "run_id": "wolfe-1",
                    "label": "Wolfe: coordinate den handoff",
                    "status": "done",
                    "model": "claude-opus-5-5",
                    "duration_s": 45.0,
                    "cost_usd": 0.3,
                    "started_at": "2026-12-21T12:00:00Z",
                    "bead_id": "",
                }
            ],
        )

    def test_human_profile_synthesizes_owner(self):
        status, body = self._profile_request("/api/agents/human/profile")
        self.assertEqual(status, 200)
        identity = body["identity"]
        self.assertIsInstance(identity.pop("has_avatar"), bool)
        expected = {k: v for k, v in HUMAN_IDENTITY.items() if k != "has_avatar"}
        self.assertEqual(identity, expected)
        self.assertEqual(body["telemetry"], HUMAN_TELEMETRY)
        self.assertEqual(
            body["recent_runs"],
            [
                {
                    "run_id": "human-1",
                    "label": "Human: ship the release",
                    "status": "done",
                    "model": "claude-opus-5-5",
                    "duration_s": 15.0,
                    "cost_usd": 0.05,
                    "started_at": "2026-12-22T12:00:00Z",
                    "bead_id": "",
                }
            ],
        )

    def test_neon_zero_state_is_graceful_nulls(self):
        status, body = self._profile_request("/api/agents/neon/profile")
        self.assertEqual(status, 200)
        identity = body["identity"]
        self.assertIsInstance(identity.pop("has_avatar"), bool)
        expected = {k: v for k, v in NEON_IDENTITY.items() if k != "has_avatar"}
        self.assertEqual(identity, expected)
        self.assertEqual(body["telemetry"], NEON_ZERO_TELEMETRY)
        self.assertEqual(body["recent_runs"], [])

    def test_alphas_alias_serves_the_same_profile(self):
        status, body = self._profile_request("/api/alphas/spruce/profile")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["handle"], "spruce")
        self.assertEqual(body["telemetry"], SPRUCE_TELEMETRY)

    def test_thread_id_query_resolves_the_named_session(self):
        status, body = self._profile_request("/api/agents/spruce/profile?thread_id=harness:spruce-2")
        self.assertEqual(status, 200)
        self.assertEqual(body["identity"]["handle"], "spruce")
        self.assertEqual(body["identity"]["thread_id"], "harness:spruce-2")
        self.assertEqual(
            sorted(run["run_id"] for run in body["recent_runs"]),
            ["spruce-1", "spruce-2", "spruce-3", "spruce-review-1"],
        )

    def test_name_query_passes_through_without_breaking_resolution(self):
        status, body = self._profile_request("/api/agents/spruce/profile?name=Sara")
        self.assertEqual(status, 200)
        self.assertEqual(body["identity"]["handle"], "spruce")
        self.assertEqual(body["identity"]["name"], "Spruce")

    def test_unknown_agent_is_404(self):
        status, body = self._profile_request("/api/agents/nosuchagent/profile")
        self.assertEqual(status, 404)
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "agent_not_found")
        self.assertIn("nosuchagent", body["error"])

    def test_unsafe_handle_is_400(self):
        status, body = self._profile_request("/api/agents/Bad!handle/profile")
        self.assertEqual(status, 400)
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "invalid_handle")

    def test_profile_is_served_in_demo_mode(self):
        self._patch(_server, "DEMO_MODE", True)
        status, body = self._profile_request("/api/agents/spruce/profile")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["identity"]["handle"], "spruce")

    def test_response_whitelists_keys_and_never_leaks_secrets(self):
        for handle in ("spruce", "wolfe", "human", "neon"):
            with self.subTest(handle=handle):
                status, body = self._profile_request(f"/api/agents/{handle}/profile")
                self.assertEqual(status, 200)
                serialized = json.dumps(body, sort_keys=True)
                for needle in LEAK_NEEDLES:
                    self.assertNotIn(needle, serialized)
                self.assertEqual(set(body), TOP_LEVEL_KEYS)
                self.assertEqual(set(body["identity"]), IDENTITY_KEYS)
                telemetry = body["telemetry"]
                self.assertEqual(set(telemetry), {"efficacy", "efficiency", "speed"})
                self.assertEqual(set(telemetry["efficacy"]), EFFICACY_KEYS)
                self.assertEqual(set(telemetry["efficiency"]), EFFICIENCY_KEYS)
                self.assertEqual(set(telemetry["speed"]), SPEED_KEYS)
                for run in body["recent_runs"]:
                    self.assertEqual(set(run), RECENT_RUN_KEYS)


# ---------------------------------------------------------------------------
# Playwright E2E tests
# ---------------------------------------------------------------------------

# Probe header + state global, built with DOM APIs only (no innerHTML). The
# ``#hdrTitle`` element is required: ``syncHeaderAvatar`` anchors on it.
INSTALL_HEADER_JS = """
() => {
  const old = document.getElementById('wp3s5Header');
  if (old) old.remove();
  const header = document.createElement('div');
  header.id = 'wp3s5Header';
  header.className = 'thread-header';
  const left = document.createElement('div');
  left.className = 'header-left';
  const title = document.createElement('div');
  title.id = 'hdrTitle';
  title.textContent = 'Wolfe';
  left.appendChild(title);
  header.appendChild(left);
  document.body.appendChild(header);
  const cfg = {
    alphas: [
      {handle: 'wolfe', name: 'Wolfe', gender: 'they/them', emoji: '\\ud83d\\udc3a'},
      {handle: 'spruce', name: 'Spruce', gender: 'she/her', emoji: '\\ud83c\\udf32'},
    ],
    activeMeta: {id: 'thr-wolfe', display_title: 'Wolfe', alpha_handle: 'wolfe'},
    sessions: [],
  };
  window.__wp3s5State = cfg;
  if (window.WolfeDenEmojiPfp && typeof window.WolfeDenEmojiPfp.init === 'function') {
    try { window.WolfeDenEmojiPfp.init({getState: function () { return cfg; }}); } catch (_) {}
  }
  const existing = document.querySelector('#wp3s5Header .epfp-header-avatar');
  if (existing) existing.remove();
  if (window.WolfeDenEmojiPfp && typeof window.WolfeDenEmojiPfp.syncHeaderAvatar === 'function') {
    window.WolfeDenEmojiPfp.syncHeaderAvatar(header, cfg.activeMeta, cfg.alphas);
  }
  return !!document.querySelector('#wp3s5Header .epfp-header-avatar');
}
"""

PROBE_JS = """
() => {
  const btn = document.querySelector('#wp3s5Header .epfp-header-avatar');
  if (!btn) return null;
  return {
    handleAttr: btn.getAttribute('data-epfp-handle'),
    typeAttr: btn.getAttribute('data-epfp-type'),
    threadAttr: btn.getAttribute('data-epfp-thread'),
    editAttr: btn.getAttribute('data-epfp-edit'),
    title: btn.getAttribute('title'),
    aria: btn.getAttribute('aria-label'),
  };
}
"""

GEOM_JS = """
() => {
  const root = document.getElementById('wpapRoot');
  if (!root) return null;
  const cs = getComputedStyle(root);
  const cardsEl = root.querySelector('.wpap-cards');
  const hero = root.querySelector('.wpap-hero');
  const pfp = root.querySelector('.wpap-hero-pfp');
  const name = root.querySelector('.wpap-name');
  return {
    rootPosition: cs.position,
    rootZ: cs.zIndex,
    rootBg: cs.backgroundColor,
    nameColor: name ? getComputedStyle(name).color : "",
    cardsTrack: cardsEl ? getComputedStyle(cardsEl).gridTemplateColumns.split(' ').filter(Boolean) : [],
    cardCount: root.querySelectorAll('.wpap-card').length,
    pfpWidth: pfp ? getComputedStyle(pfp).width : "",
    heroDirection: hero ? getComputedStyle(hero).flexDirection : "",
    nameText: name ? name.textContent.trim() : "",
    runRows: Array.from(root.querySelectorAll('.wpap-run-row')).map((r) => r.textContent.trim()),
  };
}
"""

STATS_JS = """
() => {
  const cards = Array.from(document.querySelectorAll('#wpapRoot .wpap-card'));
  return cards.map((c) => ({
    title: c.querySelector('.wpap-card-title').textContent.trim(),
    rows: Array.from(c.querySelectorAll('.wpap-stat')).map((s) => ({
      label: s.querySelector('.wpap-stat-label').textContent.trim(),
      value: s.querySelector('.wpap-stat-value').textContent.trim(),
      sub: s.querySelector('.wpap-stat-sub') ? s.querySelector('.wpap-stat-sub').textContent.trim() : "",
    })),
  }));
}
"""

VIEWPORTS = (("desktop", 1280, 800), ("ipad", 820, 1180), ("ios", 390, 844))


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestAgentProfilePagePlaywright(_ProfileFixtures, unittest.TestCase):
    """Live hermetic-server E2E: click routing, deep links, picker, matrix."""

    def _seed_fixtures(self):
        super()._seed_fixtures()
        # Wolfe gets a real portrait (48x48 WebP) + sidecar carrying the decoy
        # image prompt, so the hero can prove the <img> path and the API can
        # prove the prompt never leaks.
        from avatar_pipeline import get_avatar_meta_path, get_avatar_path, get_avatars_dir

        # Note: ``alpha_auto_pfp_enabled`` is deliberately left OFF (the module
        # default). When it is on, ``alpha-self-pfp.js`` overwrites the header
        # button's title with its portrait description (wp-l4a.4 behaviour);
        # the base "View profile for …" title is what wp-3s5 owns.
        get_avatars_dir().mkdir(parents=True, exist_ok=True)
        get_avatar_path("wolfe").write_bytes(base64.b64decode(WOLFE_WEBP_B64))
        get_avatar_meta_path("wolfe").write_text(
            json.dumps(
                {
                    "handle": "wolfe",
                    "provider": "local_comfyui",
                    "prompt": DECOY_SIDECAR_PROMPT,
                    "style_words": [],
                }
            ),
            encoding="utf-8",
        )

    # -- helpers -------------------------------------------------------------

    def _open(self, browser, width=1280, height=800, theme="dark"):
        context = browser.new_context(viewport={"width": width, "height": height})
        errors = []
        if theme == "light":
            context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
        page = context.new_page()
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
        page.wait_for_selector("#threadInner", state="attached", timeout=20000)
        return context, page, errors

    def _wait_closed(self, page):
        page.wait_for_selector("#wpapRoot", state="detached", timeout=15000)
        page.wait_for_function("() => !location.hash.startsWith('#agent')", timeout=15000)
        self.assertFalse(page.evaluate("() => document.body.classList.contains('wpap-body-lock')"))

    # -- tests ----------------------------------------------------------------

    def test_header_pfp_click_opens_profile_page_desktop_dark(self):
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                context, page, errors = self._open(browser)
                try:
                    self.assertTrue(page.evaluate(INSTALL_HEADER_JS))
                    probe = page.evaluate(PROBE_JS)
                    self.assertIsNotNone(probe)
                    self.assertEqual(probe["handleAttr"], "wolfe")
                    self.assertEqual(probe["typeAttr"], "handle")
                    self.assertEqual(probe["threadAttr"], "thr-wolfe")
                    self.assertEqual(probe["editAttr"], "1")
                    self.assertEqual(probe["title"], "View profile for Wolfe")
                    self.assertEqual(probe["aria"], "View profile for Wolfe")

                    # Clicking the PFP opens the profile page, never the popover.
                    page.click("#wp3s5Header .epfp-header-avatar")
                    page.wait_for_selector("#wpapRoot .wpap-name", timeout=15000)
                    self.assertEqual(page.evaluate("() => location.hash"), "#agent=wolfe")
                    self.assertIsNone(page.query_selector("#epfpPopover"))

                    self.assertEqual(page.text_content("#wpapRoot .wpap-name").strip(), "Wolfe")
                    self.assertEqual(page.text_content("#wpapRoot .wpap-handle").strip(), "@wolfe")
                    self.assertIn("Alpha lead", page.text_content("#wpapRoot .wpap-bio"))

                    pills = page.eval_on_selector_all(
                        "#wpapRoot .wpap-pill", "els => els.map(e => e.textContent.trim())"
                    )
                    self.assertTrue(any("alpha" in p for p in pills), pills)
                    self.assertIn("they/them", pills)
                    self.assertIn("claude-opus-5-5", pills)
                    self.assertIn("Pack · Neon Pack", pills)
                    self.assertIn("Project · Smoke Repo", pills)

                    # wolfe has a seeded portrait: the hero shows the real image.
                    page.wait_for_selector("#wpapRoot .wpap-hero-img", timeout=15000)
                    page.wait_for_function(
                        "() => { const i = document.querySelector('#wpapRoot .wpap-hero-img');"
                        " return !!i && i.complete && i.naturalWidth > 0; }",
                        timeout=15000,
                    )

                    titles = page.eval_on_selector_all(
                        "#wpapRoot .wpap-card-title", "els => els.map(e => e.textContent.trim())"
                    )
                    self.assertEqual(titles, ["Efficacy", "Efficiency", "Speed"])
                    stats = page.evaluate(STATS_JS)
                    by_title = {card["title"]: card["rows"] for card in stats}
                    self.assertEqual(
                        [(r["label"], r["value"]) for r in by_title["Efficacy"]],
                        [("Completion", "100%"), ("Review approvals", "—"), ("Blocked", "0%")],
                    )
                    self.assertEqual(
                        [(r["label"], r["value"], r["sub"]) for r in by_title["Efficiency"]],
                        [
                            ("Avg cost / run", "$0.3", "Total $0.3"),
                            ("Local runs", "0%", "0 local · 1 cloud"),
                            ("Tokens / run", "200", "Cache hit 0%"),
                        ],
                    )
                    self.assertEqual(
                        [(r["label"], r["value"]) for r in by_title["Speed"]],
                        [("Median duration", "45s"), ("Avg duration", "45s"), ("Throughput", "4.4 tok/s")],
                    )

                    rows = page.eval_on_selector_all(
                        "#wpapRoot .wpap-run-row", "els => els.map(e => e.textContent)"
                    )
                    self.assertEqual(len(rows), 1)
                    self.assertIn("Wolfe: coordinate den handoff", rows[0])
                    self.assertIsNone(page.query_selector("#wpapRoot .wpap-run-bead"))
                    dot_cls = page.evaluate(
                        "() => document.querySelector('#wpapRoot .wpap-run-dot').className"
                    )
                    self.assertIn("is-done", dot_cls)

                    # Non-human alpha with auto-PFP enabled gets Regenerate.
                    self.assertIsNotNone(page.query_selector("#wpapRoot [data-wpap='regen']"))

                    # Back to chat: overlay gone, hash cleared, zero DOM loss.
                    page.click("#wpapRoot [data-wpap='back']")
                    self._wait_closed(page)
                    page.wait_for_selector("#threadInner", state="attached", timeout=15000)
                    probe2 = page.evaluate(PROBE_JS)
                    self.assertEqual(probe2["handleAttr"], "wolfe")
                    self.assertEqual(errors, [])
                finally:
                    context.close()
            finally:
                browser.close()

    def test_escape_and_close_button_unmount_cleanly(self):
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                context, page, errors = self._open(browser)
                try:
                    page.evaluate("() => window.WolfeDenAgentProfile.open('spruce')")
                    page.wait_for_selector("#wpapRoot .wpap-name", timeout=15000)
                    self.assertEqual(page.evaluate("() => location.hash"), "#agent=spruce")
                    self.assertTrue(
                        page.evaluate("() => document.body.classList.contains('wpap-body-lock')")
                    )

                    page.keyboard.press("Escape")
                    self._wait_closed(page)

                    page.evaluate("() => window.WolfeDenAgentProfile.open('spruce')")
                    page.wait_for_selector("#wpapRoot .wpap-name", timeout=15000)
                    page.click("#wpapRoot [data-wpap='close']")
                    self._wait_closed(page)

                    page.wait_for_selector("#threadInner", state="attached", timeout=15000)
                    self.assertFalse(page.evaluate("() => window.WolfeDenAgentProfile.isOpen()"))
                    self.assertEqual(errors, [])
                finally:
                    context.close()
            finally:
                browser.close()

    def test_deep_link_boots_profile_and_inline_picker_updates_hero(self):
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                context, page, errors = self._open(browser)
                try:
                    page.goto(self.base_url + "/#agent=spruce", wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_selector("#threadInner", state="attached", timeout=20000)
                    page.wait_for_selector("#wpapRoot .wpap-name", timeout=15000)
                    self.assertEqual(page.text_content("#wpapRoot .wpap-name").strip(), "Spruce")
                    self.assertEqual(page.evaluate("() => location.hash"), "#agent=spruce")

                    # spruce has no portrait: the hero falls back to the roster emoji.
                    fallback = page.wait_for_selector("#wpapRoot .wpap-hero-fallback.is-emoji", timeout=15000)
                    self.assertEqual(fallback.text_content().strip(), SPRUCE_EMOJI)

                    # The Emoji PFP Picker section opens the inline picker...
                    page.click("#wpapRoot [data-wpap='emoji']")
                    page.wait_for_selector("#epfpPopover", timeout=15000)
                    picked = page.evaluate(
                        "() => document.querySelector('#epfpPopover .epfp-grid [data-emoji]').getAttribute('data-emoji')"
                    )
                    self.assertTrue(picked)

                    # ...and picking an emoji updates the hero PFP in place.
                    page.click("#epfpPopover .epfp-grid [data-emoji]")
                    page.wait_for_function(
                        "(expected) => { const el = document.querySelector('#wpapRoot .wpap-hero-fallback');"
                        " return !!el && el.textContent.trim() === expected; }",
                        arg=picked,
                        timeout=15000,
                    )
                    self.assertIsNone(page.query_selector("#epfpPopover"))
                    self.assertEqual(page.evaluate("() => location.hash"), "#agent=spruce")
                    self.assertEqual(errors, [])
                finally:
                    context.close()
            finally:
                browser.close()

    def test_user_pfp_click_opens_human_profile(self):
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                context, page, errors = self._open(browser)
                try:
                    clicked = page.evaluate(
                        """
                        () => {
                          const b = document.createElement('button');
                          b.id = 'wp3s5UserPfp';
                          b.className = 'epfp-avatar is-emoji is-editable';
                          b.setAttribute('data-epfp-edit', '1');
                          b.setAttribute('data-epfp-type', 'user');
                          b.setAttribute('data-epfp-key', 'user');
                          b.setAttribute('data-epfp-name', 'You');
                          b.textContent = '\\ud83d\\ude42';
                          document.body.appendChild(b);
                          b.click();
                          return true;
                        }
                        """
                    )
                    self.assertTrue(clicked)
                    page.wait_for_selector("#wpapRoot .wpap-name", timeout=15000)
                    self.assertEqual(page.evaluate("() => location.hash"), "#agent=human")
                    self.assertEqual(page.text_content("#wpapRoot .wpap-name").strip(), "You")
                    self.assertEqual(page.text_content("#wpapRoot .wpap-handle").strip(), "@human")

                    # The human hero offers photo upload + prompt regeneration,
                    # not the alpha portrait Regenerate.
                    self.assertIsNotNone(page.query_selector("#wpapRoot [data-wpap='upload']"))
                    self.assertIsNotNone(page.query_selector("#wpapRoot [data-wpap='prompt']"))
                    self.assertIsNotNone(page.query_selector("#wpapRoot [data-wpap='regen-user']"))
                    self.assertIsNone(page.query_selector("#wpapRoot [data-wpap='regen']"))

                    rows = page.eval_on_selector_all(
                        "#wpapRoot .wpap-run-row", "els => els.map(e => e.textContent)"
                    )
                    self.assertEqual(len(rows), 1)
                    self.assertIn("Human: ship the release", rows[0])

                    page.keyboard.press("Escape")
                    self._wait_closed(page)
                    page.evaluate("() => { const b = document.getElementById('wp3s5UserPfp'); if (b) b.remove(); }")
                    self.assertEqual(errors, [])
                finally:
                    context.close()
            finally:
                browser.close()

    def test_geometry_and_theme_matrix(self):
        colors = {}
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                for name, width, height in VIEWPORTS:
                    for theme in ("dark", "light"):
                        with self.subTest(viewport=name, theme=theme):
                            context = browser.new_context(viewport={"width": width, "height": height})
                            errors = []
                            if theme == "light":
                                context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                            page = context.new_page()
                            page.on("pageerror", lambda exc: errors.append(str(exc)))
                            try:
                                page.goto(
                                    self.base_url + "/#agent=spruce",
                                    wait_until="domcontentloaded",
                                    timeout=30000,
                                )
                                page.wait_for_selector("#threadInner", state="attached", timeout=20000)
                                page.wait_for_selector("#wpapRoot .wpap-name", timeout=15000)
                                if theme == "light":
                                    page.evaluate(LIGHT_THEME_EVALUATE)
                                theme_attr = page.evaluate(
                                    "() => document.documentElement.getAttribute('data-theme')"
                                )
                                self.assertEqual(theme_attr == "light", theme == "light")

                                geom = page.evaluate(GEOM_JS)
                                self.assertIsNotNone(geom)
                                self.assertEqual(geom["rootPosition"], "fixed")
                                self.assertEqual(geom["rootZ"], "11500")
                                self.assertEqual(geom["nameText"], "Spruce")
                                self.assertEqual(geom["cardCount"], 3)
                                self.assertEqual(len(geom["runRows"]), 4)
                                if width >= 760:
                                    # Desktop 1280 and iPad 820: 3-col cards,
                                    # 128px hero, row hero layout.
                                    self.assertEqual(len(geom["cardsTrack"]), 3)
                                    self.assertEqual(geom["pfpWidth"], "128px")
                                    self.assertEqual(geom["heroDirection"], "row")
                                else:
                                    # iOS 390: 1-col cards, 96px hero, column hero.
                                    self.assertEqual(len(geom["cardsTrack"]), 1)
                                    self.assertEqual(geom["pfpWidth"], "96px")
                                    self.assertEqual(geom["heroDirection"], "column")
                                colors[theme] = (geom["rootBg"], geom["nameColor"])
                                self.assertEqual(errors, [])
                            finally:
                                context.close()
            finally:
                browser.close()
        # The page renders from theme tokens only: dark and light must differ.
        self.assertNotEqual(colors["dark"], colors["light"])

    def test_avatar_sidecar_prompt_never_leaks(self):
        status, body = self._profile_request("/api/agents/wolfe/profile")
        self.assertEqual(status, 200)
        serialized = json.dumps(body, sort_keys=True)
        self.assertNotIn(DECOY_SIDECAR_PROMPT, serialized)
        self.assertNotIn(DECOY_SECRET, serialized)


# ---------------------------------------------------------------------------
# Static contracts
# ---------------------------------------------------------------------------

NODE_UMD_JS = r"""
const assert = require('assert');
// argv: [node, umd-smoke.js, <profile module path>] — argv[1] is this script.
const mod = require(process.argv[2]);
assert.strictEqual(typeof mod.open, 'function');
assert.strictEqual(typeof mod.close, 'function');
assert.strictEqual(typeof mod.refresh, 'function');
assert.strictEqual(typeof mod.hashToHandle, 'function');
assert.strictEqual(mod.HASH_PREFIX, '#agent=');
assert.strictEqual(mod.ROOT_ID, 'wpapRoot');
assert.strictEqual(mod.HUMAN_HANDLE, 'human');
assert.strictEqual(mod.hashToHandle('#agent=spruce'), 'spruce');
assert.strictEqual(mod.hashToHandle('#agent='), '');
assert.strictEqual(mod.hashToHandle('#bead=wp-1'), '');
assert.strictEqual(mod.hashToHandle(''), '');
assert.strictEqual(mod.open('spruce'), false);   // no document in Node
assert.strictEqual(mod.isOpen(), false);
assert.strictEqual(mod.close(), false);
assert.strictEqual(mod.current().open, false);
console.log('NODE_UMD_OK');
"""


class TestAgentProfileStaticContracts(unittest.TestCase):
    """Source-level contracts for the wp-3s5 modules and their wiring."""

    def test_sources_are_lf_without_bom(self):
        for path in (
            PROFILE_PY,
            PROFILE_JS,
            PROFILE_CSS,
            PICKER_JS,
            INDEX_HTML,
            SERVER_PY,
            TEST_FILE,
        ):
            with self.subTest(path=path.name):
                data = path.read_bytes()
                self.assertNotIn(b"\xef\xbb\xbf", data, "BOM found")
                self.assertNotIn(b"\r", data, "CRLF found; repos here are LF")

    def test_node_syntax_check(self):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node not installed")
        for path in (PROFILE_JS, PICKER_JS):
            with self.subTest(path=path.name):
                proc = subprocess.run(
                    [node, "--check", str(path)], capture_output=True, text=True
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_node_umd_smoke(self):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node not installed")
        with tempfile.TemporaryDirectory() as td:
            script_path = pathlib.Path(td) / "umd-smoke.js"
            script_path.write_text(NODE_UMD_JS, encoding="utf-8")
            proc = subprocess.run(
                [node, str(script_path), str(PROFILE_JS)],
                capture_output=True,
                text=True,
                cwd=td,
            )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("NODE_UMD_OK", proc.stdout)

    def test_css_is_theme_tokens_only(self):
        source = PROFILE_CSS.read_text(encoding="utf-8")
        stripped = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
        self.assertNotRegex(stripped, r"#[0-9a-fA-F]{3,8}\b")
        self.assertNotRegex(stripped, r"\brgba?\s*\(")
        self.assertNotRegex(stripped, r"\bhsla?\s*\(")
        self.assertNotIn("url(", stripped)
        self.assertIn("var(--", stripped)

    def test_index_html_wires_the_new_assets(self):
        source = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/agent-profile.css">', source)
        self.assertIn('<script src="/js/agent-profile.js"></script>', source)

    def test_server_py_wiring_is_thin(self):
        source = SERVER_PY.read_text(encoding="utf-8")
        self.assertIn("import agent_profile_routes as _agent_profile_routes", source)
        self.assertIn(
            "handle_get_agent_profile(self, path, parts, query, srv=sys.modules[__name__])",
            source,
        )

    def test_routes_module_compiles_and_imports_stdlib_only(self):
        source = PROFILE_PY.read_text(encoding="utf-8")
        compile(source, str(PROFILE_PY), "exec")
        tree = ast.parse(source)
        allowed = {
            "__future__",
            "datetime",
            "json",
            "os",
            "pathlib",
            "re",
            "statistics",
            "urllib",
            "avatar_pipeline",
            "scaling_telemetry",
        }
        mods = set()
        for node in tree.body:  # module level only; inline fallbacks excluded
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mods.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        self.assertTrue(mods <= allowed, f"unexpected imports: {sorted(mods - allowed)}")
        self.assertNotIn("server", mods)
        self.assertIn("avatar_pipeline", mods)
        self.assertIn("scaling_telemetry", mods)

    def _run_freeze(self, *args):
        # ``sys.executable`` can point at a sandbox-redirected WindowsApps stub
        # that cannot re-spawn (Pup sandbox), so prefer the PATH-resolved python.
        python = shutil.which("python") or sys.executable
        proc = subprocess.run(
            [python, str(FREEZE_SCRIPT), *args],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("0 violation(s)", proc.stdout)

    def test_monolith_freeze_passes(self):
        self._run_freeze("--strict")
        self._run_freeze("--base", "main", "--strict")

    def test_routes_static_serves_the_new_assets(self):
        wolfeden_str = str(WOLFEDEN_DIR)
        if wolfeden_str not in sys.path:
            sys.path.insert(0, wolfeden_str)
        try:
            import routes_static

            calls = []

            class _FakeHandler:
                def _send(self, status, body, content_type, **kwargs):
                    calls.append(("send", status, body, content_type))

                def _json(self, status, payload, **kwargs):
                    calls.append(("json", status, payload, None))

            srv = types.SimpleNamespace(JS_DIR=WOLFEDEN_DIR / "js", CSS_DIR=WOLFEDEN_DIR / "css")
            routes_static.serve_js(_FakeHandler(), "agent-profile.js", srv)
            routes_static.serve_css(_FakeHandler(), "agent-profile.css", srv)
        finally:
            sys.path.remove(wolfeden_str)
        self.assertEqual(len(calls), 2)
        kind, status, body, ctype = calls[0]
        self.assertEqual((kind, status), ("send", 200))
        self.assertIn("javascript", ctype)
        self.assertIn(b"WolfeDenAgentProfile", body)
        kind, status, body, ctype = calls[1]
        self.assertEqual((kind, status), ("send", 200))
        self.assertIn("text/css", ctype)
        self.assertIn(b".wpap-root", body)

    def test_picker_routes_clicks_to_the_profile_module(self):
        source = PICKER_JS.read_text(encoding="utf-8")
        for needle in (
            "WolfeDenAgentProfile",
            "View profile for",
            "View your profile",
            'data-epfp-edit="1"',
            "HUMAN_PROFILE_HANDLE",
            "HUMAN_PROFILE_HANDLE : handle",
            "openPicker",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, source)

    def test_profile_js_builds_dom_without_innerHTML(self):
        source = PROFILE_JS.read_text(encoding="utf-8")
        # "innerHTML" may appear in comments; only an assignment would be a leak.
        self.assertIsNone(re.search(r"\.innerHTML\s*=", source))
        self.assertIn("WolfeDenAgentProfile", source)
        self.assertIn('"#agent="', source)
        self.assertIn("textContent", source)


if __name__ == "__main__":
    unittest.main()