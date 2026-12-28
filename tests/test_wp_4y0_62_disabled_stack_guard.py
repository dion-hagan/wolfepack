"""wp-4y0.62 — a disabled global Model Stack must not keep seating or hiding its pins.

Before this guard, ``~/.claude/wolfeden-profiles.json`` could hold a global Model
Stack with ``"enabled": false`` and nothing noticed:

* ``enabled_providers.claude`` stayed ``true``, so the provider still looked live;
* a project / Pack / Den Lead pinned to that stack kept launching and rotating
  onto its Alpha model, because the seat resolver never asked whether the profile
  was switched on;
* the profiles API answered with no warning naming what the toggle had orphaned,
  and offered no way to move those pins in one step.

Hermetic by construction: ``tests/_isolation.install_test_sandbox()`` runs before
any backend import, and this module then points every store at its own temp dir
(``providers.PROFILES_PATH``, ``projects.PROJECTS_PATH``/``PROJECTS_DIR``/
``DEN_LEAD_PATH``) and drives a real ephemeral ``:0`` WolfeDen server for the
HTTP cases — the same harness the multipack/queue-triage suites use. No live
``~/.wolfepack`` or ``~/.claude`` state is read or written.
"""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
for _p in (str(REPO_ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import disabled_stack_guard as _dsg  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

#: A profiles state with one disabled stack (``claude``), enabled ``neon`` and
#: ``local-qwen4`` stacks, and the built-in ``hybrid`` (whose Alpha slot is also
#: ``claude-opus``) switched off — so ``claude`` is the only claude-backed stack.
def _profiles_state(*, claude_enabled=False):
    return {
        "active_profile_id": "claude",
        "view_mode": "all",
        "enabled_providers": {
            "claude": True,
            "antigravity": True,
            "codex": True,
            "openrouter": True,
            "local-basalt": True,
            "local-vllm": True,
        },
        "profiles": [
            {
                "id": "claude",
                "name": "Wolfe · Claude",
                "enabled": claude_enabled,
                "slots": {"alpha": "claude-opus", "beta": "claude-sonnet", "pup": "qwen4"},
            },
            {
                "id": "neon",
                "name": "Neon · Antigravity",
                "enabled": True,
                "slots": {"alpha": "antigravity-pro", "beta": "antigravity-helium", "pup": "qwen4"},
            },
            {
                "id": "local-qwen4",
                "name": "Local · Qwen4",
                "enabled": True,
                "slots": {"alpha": "local-basalt", "beta": "local-basalt", "pup": "local-basalt"},
            },
            {
                "id": "hybrid",
                "name": "Hybrid Pack",
                "enabled": False,
                "slots": {"alpha": "claude-opus", "beta": "antigravity-pro", "pup": "qwen4"},
            },
        ],
    }


def _project(pid="proj_atlas", name="Atlas App", *, stack="claude", status="active", packs=None):
    record = {
        "id": pid,
        "slug": pid.replace("proj_", ""),
        "name": name,
        "status": status,
        "model_stack_id": stack,
        "primary_pack_id": None,
        "packs": packs if packs is not None else [],
    }
    if record["packs"] and record["primary_pack_id"] is None:
        record["primary_pack_id"] = record["packs"][0]["id"]
    return record


def _pack(pack_id="pack_claude", slug="claude", *, stack="claude", name="Claude"):
    return {
        "id": pack_id,
        "slug": slug,
        "name": name,
        "model_stack_id": stack,
        "lead_alpha_handle": None,
        "lead_thread_id": None,
        "domain_alphas": [],
        "default_alpha": None,
        "state": "active",
        "priority": 1,
        "concurrency_cap": 3,
        "label_affinity": [],
        "legacy_slugs": [],
    }


# ---------------------------------------------------------------------------
# 1. Pure guard module
# ---------------------------------------------------------------------------


class TestIsStackDisabled(unittest.TestCase):
    def test_disabled_profile_reports_true_with_the_profile(self):
        disabled, profile = _dsg.is_stack_disabled("claude", _profiles_state())
        self.assertTrue(disabled)
        self.assertIsNotNone(profile)
        self.assertEqual(profile["id"], "claude")

    def test_enabled_profile_reports_false_with_the_profile(self):
        disabled, profile = _dsg.is_stack_disabled("neon", _profiles_state())
        self.assertFalse(disabled)
        self.assertEqual(profile["id"], "neon")

    def test_unknown_stack_is_not_disabled(self):
        # An unconfigured stack is unknown, never "disabled": the caller keeps
        # its own fallback rather than being silently redirected.
        self.assertEqual(_dsg.is_stack_disabled("nope", _profiles_state()), (False, None))

    def test_missing_enabled_key_defaults_to_enabled(self):
        state = {"profiles": [{"id": "x", "slots": {"alpha": "claude-opus"}}]}
        self.assertEqual(_dsg.is_stack_disabled("x", state), (False, state["profiles"][0]))

    def test_junk_input_never_raises(self):
        for junk in (None, [], "claude", 7, {"profiles": "nope"}):
            with self.subTest(junk=junk):
                self.assertEqual(_dsg.is_stack_disabled("claude", junk), (False, None))


class TestFallbackResolution(unittest.TestCase):
    def test_enabled_active_profile_wins(self):
        state = _profiles_state()
        state["active_profile_id"] = "neon"
        self.assertEqual(_dsg.resolve_enabled_fallback_stack(state)["id"], "neon")

    def test_disabled_active_profile_falls_to_first_enabled(self):
        state = _profiles_state()  # active_profile_id is the disabled "claude"
        self.assertEqual(_dsg.resolve_enabled_fallback_stack(state)["id"], "neon")

    def test_exclude_ids_is_honoured(self):
        state = _profiles_state()
        self.assertEqual(
            _dsg.resolve_enabled_fallback_stack(state, exclude_ids=("claude", "neon"))["id"],
            "local-qwen4",
        )

    def test_all_disabled_returns_none(self):
        state = _profiles_state()
        for profile in state["profiles"]:
            profile["enabled"] = False
        self.assertIsNone(_dsg.resolve_enabled_fallback_stack(state))

    def test_recommendation_is_deterministic_and_skips_the_disabled_stack(self):
        state = _profiles_state()
        self.assertEqual(_dsg.recommended_stack_id(state, "claude"), "neon")
        self.assertEqual(_dsg.recommended_stack_id(state, "claude"), "neon")


class TestFindPinnedWarnings(unittest.TestCase):
    def test_detects_project_pack_and_den_lead_pins(self):
        state = _profiles_state()
        projects_state = {
            "projects": [
                _project(
                    "proj_atlas", "Atlas App",
                    packs=[_pack("pack_claude", "claude", stack="claude")],
                )
            ]
        }
        den_lead = {"model_stack_id": "claude"}
        warnings = _dsg.find_projects_pinned_to_disabled_stacks(state, projects_state, den_lead)
        kinds = sorted(w["kind"] for w in warnings)
        self.assertEqual(kinds, ["den_lead", "pack", "project"])
        for warning in warnings:
            self.assertEqual(warning["disabled_stack_id"], "claude")
            self.assertEqual(warning["disabled_stack_name"], "Wolfe · Claude")
            self.assertEqual(warning["recommended_stack_id"], "neon")
        by_kind = {w["kind"]: w for w in warnings}
        self.assertEqual(by_kind["project"]["project_id"], "proj_atlas")
        self.assertEqual(by_kind["project"]["project_name"], "Atlas App")
        self.assertIsNone(by_kind["project"]["pack_id"])
        self.assertEqual(by_kind["pack"]["pack_id"], "pack_claude")
        self.assertEqual(by_kind["pack"]["pack_slug"], "claude")

    def test_enabled_pins_produce_no_warning(self):
        state = _profiles_state()
        projects_state = {"projects": [_project(stack="neon", packs=[_pack(stack="neon")])]}
        self.assertEqual(
            _dsg.find_projects_pinned_to_disabled_stacks(state, projects_state, {"model_stack_id": "neon"}),
            [],
        )

    def test_archived_project_is_skipped(self):
        state = _profiles_state()
        projects_state = {"projects": [_project(status="archived", packs=[_pack(stack="claude")])]}
        self.assertEqual(_dsg.find_projects_pinned_to_disabled_stacks(state, projects_state), [])

    def test_unknown_stack_pin_is_not_reported(self):
        state = _profiles_state()
        projects_state = {"projects": [_project(stack="ghost-stack")]}
        self.assertEqual(_dsg.find_projects_pinned_to_disabled_stacks(state, projects_state), [])

    def test_junk_input_is_empty_and_never_raises(self):
        self.assertEqual(_dsg.find_projects_pinned_to_disabled_stacks(None, None, None), [])
        self.assertEqual(_dsg.find_projects_pinned_to_disabled_stacks({}, {"projects": "x"}, 3), [])


class TestProviderSync(unittest.TestCase):
    def test_sole_claude_profile_disabled_clears_the_provider(self):
        state = _profiles_state()
        synced = _dsg.sync_enabled_providers_for_profiles(state)
        self.assertFalse(synced["enabled_providers"]["claude"])
        # Providers still backed by an enabled profile keep their state.
        self.assertTrue(synced["enabled_providers"]["antigravity"])

    def test_re_enabling_restores_the_provider(self):
        state = _profiles_state(claude_enabled=True)
        synced = _dsg.sync_enabled_providers_for_profiles(state)
        self.assertTrue(synced["enabled_providers"]["claude"])

    def test_one_enabled_profile_keeps_the_provider_on(self):
        state = _profiles_state()
        state["profiles"].append({
            "id": "claude-alt",
            "name": "Claude Alt",
            "enabled": True,
            "slots": {"alpha": "claude-sonnet"},
        })
        self.assertTrue(_dsg.sync_enabled_providers_for_profiles(state)["enabled_providers"]["claude"])

    def test_provider_nobody_builds_a_stack_from_is_untouched(self):
        state = _profiles_state()
        state["enabled_providers"]["codex"] = True  # no profile uses codex
        synced = _dsg.sync_enabled_providers_for_profiles(state)
        self.assertTrue(synced["enabled_providers"]["codex"])

    def test_helper_is_pure(self):
        state = _profiles_state()
        before = json.dumps(state, sort_keys=True)
        _dsg.sync_enabled_providers_for_profiles(state)
        self.assertEqual(json.dumps(state, sort_keys=True), before)

    def test_junk_state_returns_empty(self):
        self.assertEqual(_dsg.sync_enabled_providers_for_profiles(None), {})


class TestAlphaSlotResolution(unittest.TestCase):
    def test_enabled_stack_resolves_its_own_slot_without_falling_back(self):
        model, fell_back = _dsg.resolve_alpha_slot_model(_profiles_state(), "neon")
        self.assertEqual(model, "antigravity-pro")
        self.assertFalse(fell_back)

    def test_disabled_stack_never_returns_its_own_alpha(self):
        model, fell_back = _dsg.resolve_alpha_slot_model(_profiles_state(), "claude")
        self.assertEqual(model, "antigravity-pro")
        self.assertTrue(fell_back)
        self.assertNotEqual(model, "claude-opus")

    def test_unknown_stack_resolves_nothing(self):
        self.assertEqual(_dsg.resolve_alpha_slot_model(_profiles_state(), "ghost"), ("", False))

    def test_validator_rejection_falls_back(self):
        state = _profiles_state()
        state["profiles"] = [p for p in state["profiles"] if p["id"] != "neon"]
        accept_only_local = lambda m: str(m).startswith("local-")  # noqa: E731
        model, fell_back = _dsg.resolve_alpha_slot_model(
            state, "claude", is_valid_model=accept_only_local
        )
        self.assertEqual(model, "local-basalt")
        self.assertTrue(fell_back)

    def test_every_stack_disabled_resolves_nothing(self):
        state = _profiles_state()
        for profile in state["profiles"]:
            profile["enabled"] = False
        self.assertEqual(_dsg.resolve_alpha_slot_model(state, "claude"), ("", True))


# ---------------------------------------------------------------------------
# 2. profiles store: save_profile advances the active seat and syncs providers
# ---------------------------------------------------------------------------


class TestSaveProfileGuards(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-4y0-62-", ignore_cleanup_errors=True)
        self.profiles_path = pathlib.Path(self._tmp.name) / "wolfeden-profiles.json"
        self._stack = contextlib.ExitStack()
        self._stack.enter_context(
            mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path)
        )
        self._stack.enter_context(
            mock.patch.dict(os.environ, {"WOLFEPACK_PROFILES_PATH": str(self.profiles_path)})
        )

    def tearDown(self):
        self._stack.close()
        self._tmp.cleanup()

    def _seed(self):
        """A store with the built-in ``hybrid`` stack switched off.

        ``load_profiles_state`` always appends the built-ins, and ``hybrid`` also
        has ``claude-opus`` in its Alpha slot — leaving it enabled would keep
        ``enabled_providers.claude`` true no matter what happens to ``claude``,
        which is exactly the "another enabled profile still uses it" case. This
        suite wants ``claude`` to be the only claude-backed stack.
        """
        _providers.save_profile({"id": "claude", "name": "Wolfe · Claude", "enabled": True}, path=self.profiles_path)
        _providers.save_profile({"id": "neon", "name": "Neon · Antigravity", "enabled": True}, path=self.profiles_path)
        state = _providers.load_profiles_state(self.profiles_path)
        for profile in state["profiles"]:
            if profile["id"] == "hybrid":
                profile["enabled"] = False
        self.profiles_path.write_text(json.dumps(state), encoding="utf-8")
        state = _providers.set_active_profile("claude", path=self.profiles_path)
        self.assertEqual(state["active_profile_id"], "claude")

    def test_disabling_the_active_stack_advances_the_seat(self):
        self._seed()
        state = _providers.save_profile(
            {"id": "claude", "enabled": False}, path=self.profiles_path
        )
        claude = next(p for p in state["profiles"] if p["id"] == "claude")
        self.assertFalse(claude["enabled"])
        self.assertNotEqual(state["active_profile_id"], "claude")
        self.assertTrue(
            next(p for p in state["profiles"] if p["id"] == state["active_profile_id"])["enabled"]
        )

    def test_disabling_the_sole_claude_profile_clears_enabled_providers(self):
        self._seed()
        state = _providers.save_profile(
            {"id": "claude", "enabled": False}, path=self.profiles_path
        )
        self.assertFalse(state["enabled_providers"]["claude"])

    def test_re_enabling_restores_the_provider(self):
        self._seed()
        _providers.save_profile({"id": "claude", "enabled": False}, path=self.profiles_path)
        state = _providers.save_profile({"id": "claude", "enabled": True}, path=self.profiles_path)
        self.assertTrue(state["enabled_providers"]["claude"])

    def test_an_unrelated_edit_never_rewrites_provider_state(self):
        self._seed()
        state = _providers.save_profile(
            {"id": "claude", "name": "Renamed"}, path=self.profiles_path
        )
        self.assertTrue(state["enabled_providers"]["claude"])
        self.assertEqual(state["active_profile_id"], "claude")

    def test_echoing_an_unchanged_enabled_value_is_inert(self):
        self._seed()
        state = _providers.save_profile(
            {"id": "claude", "enabled": False}, path=self.profiles_path
        )
        before = state["active_profile_id"]
        state = _providers.save_profile(
            {"id": "claude", "enabled": False}, path=self.profiles_path
        )
        self.assertEqual(state["active_profile_id"], before)

    def test_state_is_durable_on_disk(self):
        self._seed()
        _providers.save_profile({"id": "claude", "enabled": False}, path=self.profiles_path)
        on_disk = json.loads(self.profiles_path.read_text(encoding="utf-8"))
        claude = next(p for p in on_disk["profiles"] if p["id"] == "claude")
        self.assertFalse(claude["enabled"])
        self.assertFalse(on_disk["enabled_providers"]["claude"])

    def test_set_profile_enabled_syncs_provider_and_advances_active_stack(self):
        self._seed()
        state = _providers.set_profile_enabled("claude", False, path=self.profiles_path)
        claude = next(p for p in state["profiles"] if p["id"] == "claude")
        self.assertFalse(claude["enabled"])
        self.assertFalse(state["enabled_providers"]["claude"])
        self.assertNotEqual(state["active_profile_id"], "claude")
        self.assertTrue(
            next(p for p in state["profiles"] if p["id"] == state["active_profile_id"])["enabled"]
        )
        on_disk = json.loads(self.profiles_path.read_text(encoding="utf-8"))
        self.assertFalse(on_disk["enabled_providers"]["claude"])

        restored = _providers.set_profile_enabled("claude", True, path=self.profiles_path)
        self.assertTrue(restored["enabled_providers"]["claude"])
        on_disk_after = json.loads(self.profiles_path.read_text(encoding="utf-8"))
        self.assertTrue(on_disk_after["enabled_providers"]["claude"])

    def test_set_profile_enabled_unchanged_value_is_inert(self):
        self._seed()
        state = _providers.set_profile_enabled("claude", False, path=self.profiles_path)
        before_active = state["active_profile_id"]
        # Mutate enabled_providers.claude directly to prove an unchanged toggle
        # does not rewrite provider state.
        state["enabled_providers"]["claude"] = True
        self.profiles_path.write_text(json.dumps(state), encoding="utf-8")
        echoed = _providers.set_profile_enabled("claude", False, path=self.profiles_path)
        self.assertEqual(echoed["active_profile_id"], before_active)
        self.assertTrue(echoed["enabled_providers"]["claude"])


# ---------------------------------------------------------------------------
# 3. Launch / rotation enforcement on the resolver
# ---------------------------------------------------------------------------


class TestResolverNeverSeatsOnDisabledStack(unittest.TestCase):
    """The resolver over the REAL store default profiles.

    ``providers.load_profiles_state`` always appends the built-in stacks
    (``claude``/``neon``/``codex``/``hybrid``) when they are absent, so the state
    written here IS the state the resolver sees — no hand-built profile list.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-4y0-62-resolver-", ignore_cleanup_errors=True)
        self.profiles_path = pathlib.Path(self._tmp.name) / "wolfeden-profiles.json"
        self._patch = mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        self._tmp.cleanup()

    def _write_state(self, state):
        self.profiles_path.write_text(json.dumps(state), encoding="utf-8")

    def _set_enabled(self, stack_id, enabled):
        state = _providers.load_profiles_state()
        for profile in state["profiles"]:
            if profile["id"] == stack_id:
                profile["enabled"] = enabled
        self._write_state(state)

    def test_disabled_claude_stack_falls_back_to_an_enabled_alpha(self):
        self._set_enabled("claude", False)
        model = _server._resolve_project_alpha_model(
            {"model_stack_id": "claude"}, {"model": "claude-opus"}, pack={"model_stack_id": "claude"}
        )
        self.assertNotEqual(model, "claude-opus")
        self.assertEqual(model, "antigravity-pro")

    def test_enabled_claude_stack_still_resolves_claude_opus(self):
        model = _server._resolve_project_alpha_model({}, {}, pack={"model_stack_id": "claude"})
        self.assertEqual(model, "claude-opus")

    def test_explicit_requested_model_still_wins_on_a_disabled_stack(self):
        self._set_enabled("claude", False)
        model = _server._resolve_project_alpha_model(
            {}, {}, requested_model="claude-opus", pack={"model_stack_id": "claude"}
        )
        self.assertEqual(model, "claude-opus")

    def test_unknown_stack_keeps_the_legacy_alpha_fallback(self):
        model = _server._resolve_project_alpha_model(
            {}, {"model": "antigravity-pro"}, pack={"model_stack_id": "ghost"}
        )
        self.assertEqual(model, "antigravity-pro")

    def test_every_stack_disabled_falls_back_to_the_alpha_persona_model(self):
        state = _providers.load_profiles_state()
        for profile in state["profiles"]:
            profile["enabled"] = False
        self._write_state(state)
        model = _server._resolve_project_alpha_model(
            {}, {"model": "antigravity-pro"}, pack={"model_stack_id": "claude"}
        )
        self.assertEqual(model, "antigravity-pro")
        self.assertNotEqual(model, "claude-opus")

    def test_no_alpha_slot_anywhere_still_terminates(self):
        state = _providers.load_profiles_state()
        for profile in state["profiles"]:
            profile["slots"] = {}
        self._write_state(state)
        self.assertEqual(
            _server._resolve_project_alpha_model({}, {}, pack={"model_stack_id": "claude"}),
            "claude-opus",
        )


# ---------------------------------------------------------------------------
# 4. HTTP: GET/POST /api/profiles and POST /api/profiles/migrate-disabled
# ---------------------------------------------------------------------------


class _HermeticProfilesBase(unittest.TestCase):
    """Ephemeral :0 WolfeDen server over a temp profiles/projects store."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-4y0-62-http-", ignore_cleanup_errors=True)
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.profiles_path = self.tmp / "wolfeden-profiles.json"
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.den_lead_path = self.tmp / "den-lead.json"
        self.runs_dir = self.tmp / "runs"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.config_path = self.tmp / "wolfeden.json"
        for sub in (self.projects_dir, self.runs_dir):
            sub.mkdir(parents=True, exist_ok=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)

        self.config_path.write_text(json.dumps({"default_cwd": str(self.repo)}), encoding="utf-8")
        self.profiles_path.write_text(json.dumps(_profiles_state()), encoding="utf-8")
        _projects.create_project(
            {"name": "Atlas App", "root_cwd": str(self.repo), "model_stack_id": "claude"},
            path=self.projects_path,
            projects_dir=self.projects_dir,
        )
        self.pid = _projects.load_projects_state(self.projects_path, self.projects_dir)["projects"][0]["id"]
        self.den_lead_path.write_text(json.dumps({"model_stack_id": "claude"}), encoding="utf-8")

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir))
        self._stack.enter_context(mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.dict(os.environ, {
            "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
            "WOLFEPACK_DEN_LEAD_PATH": str(self.den_lead_path),
            "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
        }))
        self._stack.enter_context(
            mock.patch.object(_server.WolfeDenHandler, "log_message", return_value=None)
        )
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.base_url = "http://127.0.0.1:%d" % self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        self._stack.close()
        self._tmp.cleanup()

    def _req(self, method, path, body=None, *, headers=None):
        req_headers = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base_url + path, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def _human(self):
        return {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}

    def _pup(self):
        tok = _server._issue_thread_token("harness:pup-4y0-62", project_id=self.pid, tier="pup")
        return {"Authorization": "Bearer " + tok}

    def _alpha(self):
        tok = _server._issue_thread_token(
            "harness:alpha-4y0-62", project_id=self.pid, tier="alpha", alpha_handle="torin"
        )
        return {"Authorization": "Bearer " + tok}

    def _den_lead_token(self):
        tok = _server._issue_thread_token(
            "harness:den-lead-4y0-62", project_id="", tier="den_lead", alpha_handle="sara"
        )
        return {"Authorization": "Bearer " + tok}

    def _projects_state(self):
        return _projects.load_projects_state(self.projects_path, self.projects_dir)

    def _den_lead(self):
        return json.loads(self.den_lead_path.read_text(encoding="utf-8"))


class TestProfilesWarningsHttp(_HermeticProfilesBase):
    def test_get_profiles_reports_the_disabled_pins(self):
        status, body = self._req("GET", "/api/profiles")
        self.assertEqual(status, 200)
        warnings = body["disabled_stack_warnings"]
        self.assertEqual(sorted(w["kind"] for w in warnings), ["den_lead", "pack", "project"])
        for warning in warnings:
            self.assertEqual(warning["disabled_stack_id"], "claude")
            self.assertEqual(warning["recommended_stack_id"], "neon")

    def test_get_profiles_is_clean_when_every_pin_is_enabled(self):
        state = json.loads(self.profiles_path.read_text(encoding="utf-8"))
        for profile in state["profiles"]:
            profile["enabled"] = True
        self.profiles_path.write_text(json.dumps(state), encoding="utf-8")
        projects = self._projects_state()
        _projects.update_project(
            self.pid, {"model_stack_id": "neon"},
            path=self.projects_path, projects_dir=self.projects_dir,
        )
        self.den_lead_path.write_text(json.dumps({"model_stack_id": "neon"}), encoding="utf-8")
        self.assertTrue(projects["projects"])
        status, body = self._req("GET", "/api/profiles")
        self.assertEqual(status, 200)
        self.assertEqual(body["disabled_stack_warnings"], [])

    def test_post_profiles_returns_warnings_for_the_newly_disabled_stack(self):
        status, body = self._req(
            "POST", "/api/profiles", {"id": "claude", "enabled": False}, headers=self._human()
        )
        self.assertEqual(status, 200)
        self.assertEqual(sorted(w["kind"] for w in body["disabled_stack_warnings"]),
                         ["den_lead", "pack", "project"])
        self.assertEqual(body["disabled_stack_cutover"], {})

    def test_post_profiles_can_migrate_in_the_same_request(self):
        status, body = self._req(
            "POST", "/api/profiles",
            {"id": "claude", "enabled": False, "migrate_projects_to": "neon"},
            headers=self._human(),
        )
        self.assertEqual(status, 200)
        cutover = body["disabled_stack_cutover"]
        self.assertTrue(cutover["ok"], cutover)
        self.assertEqual(cutover["to_stack_id"], "neon")
        self.assertEqual(cutover["migrated_projects"], [self.pid])
        self.assertTrue(cutover["migrated_den_lead"])

    def test_post_profiles_with_a_bad_migration_target_still_answers_200(self):
        # The save itself already succeeded, so an unusable migration target is
        # reported in the body — never turned into an opaque 500.
        status, body = self._req(
            "POST", "/api/profiles",
            {"id": "claude", "enabled": False, "migrate_projects_to": "ghost"},
            headers=self._human(),
        )
        self.assertEqual(status, 200)
        cutover = body["disabled_stack_cutover"]
        self.assertFalse(cutover["ok"])
        self.assertIn("Unknown target stack", cutover["error"])
        # The pins did not move.
        self.assertEqual(self._projects_state()["projects"][0]["model_stack_id"], "claude")

    def test_post_profile_toggle_syncs_provider_and_returns_warnings(self):
        # Start with claude enabled so we observe both True -> False and False -> True.
        self.profiles_path.write_text(
            json.dumps(_profiles_state(claude_enabled=True)), encoding="utf-8"
        )
        status, off = self._req(
            "POST", "/api/profiles/claude/toggle", {"enabled": False}, headers=self._human()
        )
        self.assertEqual(status, 200)
        self.assertFalse(off["enabled_providers"]["claude"])
        self.assertNotEqual(off["active_profile_id"], "claude")
        self.assertEqual(
            sorted(w["kind"] for w in off["disabled_stack_warnings"]),
            ["den_lead", "pack", "project"],
        )

        status, on = self._req(
            "POST", "/api/profiles/claude/toggle", {"enabled": True}, headers=self._human()
        )
        self.assertEqual(status, 200)
        self.assertTrue(on["enabled_providers"]["claude"])
        self.assertEqual(on["disabled_stack_warnings"], [])


class TestMigrateDisabledHttp(_HermeticProfilesBase):
    def test_unauthenticated_caller_is_401(self):
        status, body = self._req(
            "POST", "/api/profiles/migrate-disabled",
            {"from_stack_id": "claude", "to_stack_id": "neon"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(body.get("code"), "human_auth_required")

    def test_agent_caller_is_403(self):
        status, body = self._req(
            "POST", "/api/profiles/migrate-disabled",
            {"from_stack_id": "claude", "to_stack_id": "neon"},
            headers=self._pup(),
        )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "human_approval_required")

    def test_den_lead_and_project_alpha_tokens_are_403(self):
        for label, headers in (
            ("den_lead", self._den_lead_token()),
            ("project_alpha", self._alpha()),
        ):
            with self.subTest(caller=label):
                status, body = self._req(
                    "POST", "/api/profiles/migrate-disabled",
                    {"from_stack_id": "claude", "to_stack_id": "neon"},
                    headers=headers,
                )
                self.assertEqual(status, 403)
                self.assertEqual(body.get("code"), "human_approval_required")

    def test_demo_mode_is_403(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, body = self._req(
                "POST", "/api/profiles/migrate-disabled",
                {"from_stack_id": "claude", "to_stack_id": "neon"},
                headers=self._human(),
            )
        self.assertEqual(status, 403)
        self.assertEqual(body.get("code"), "demo_mode")
        # Nothing moved.
        self.assertEqual(self._projects_state()["projects"][0]["model_stack_id"], "claude")

    def test_a_disabled_target_stack_is_rejected(self):
        state = json.loads(self.profiles_path.read_text(encoding="utf-8"))
        for profile in state["profiles"]:
            if profile["id"] == "neon":
                profile["enabled"] = False
        self.profiles_path.write_text(json.dumps(state), encoding="utf-8")
        status, body = self._req(
            "POST", "/api/profiles/migrate-disabled",
            {"from_stack_id": "claude", "to_stack_id": "neon"},
            headers=self._human(),
        )
        self.assertEqual(status, 400)
        self.assertIn("disabled", body["error"])
        # Nothing moved.
        projects = self._projects_state()
        self.assertEqual(projects["projects"][0]["model_stack_id"], "claude")

    def test_unknown_target_stack_is_rejected(self):
        status, body = self._req(
            "POST", "/api/profiles/migrate-disabled",
            {"from_stack_id": "claude", "to_stack_id": "ghost"},
            headers=self._human(),
        )
        self.assertEqual(status, 400)
        self.assertIn("Unknown target stack", body["error"])

    def test_missing_ids_are_rejected(self):
        status, body = self._req(
            "POST", "/api/profiles/migrate-disabled", {"to_stack_id": "neon"}, headers=self._human()
        )
        self.assertEqual(status, 400)
        self.assertEqual(body.get("code"), "invalid_request")

    def test_successful_cutover_moves_pins_and_den_lead(self):
        status, body = self._req(
            "POST", "/api/profiles/migrate-disabled",
            {"from_stack_id": "claude", "to_stack_id": "neon", "include_den_lead": True},
            headers=self._human(),
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["from_stack_id"], "claude")
        self.assertEqual(body["to_stack_id"], "neon")
        self.assertEqual(body["migrated_projects"], [self.pid])
        self.assertEqual([p["project_id"] for p in body["migrated_packs"]], [self.pid])
        self.assertTrue(body["migrated_den_lead"])
        self.assertEqual(body["errors"], [])

        after = self._projects_state()
        proj = after["projects"][0]
        self.assertEqual(proj["model_stack_id"], "neon")
        for pack in proj["packs"]:
            self.assertEqual(pack["model_stack_id"], "neon")
        self.assertEqual(self._den_lead()["model_stack_id"], "neon")

        # And the warnings are gone.
        status, listed = self._req("GET", "/api/profiles")
        self.assertEqual(status, 200)
        self.assertEqual(listed["disabled_stack_warnings"], [])

    def test_include_den_lead_false_leaves_the_den_lead_alone(self):
        status, body = self._req(
            "POST", "/api/profiles/migrate-disabled",
            {"from_stack_id": "claude", "to_stack_id": "neon", "include_den_lead": False},
            headers=self._human(),
        )
        self.assertEqual(status, 200)
        self.assertFalse(body["migrated_den_lead"])
        self.assertEqual(self._den_lead()["model_stack_id"], "claude")
        self.assertEqual(self._projects_state()["projects"][0]["model_stack_id"], "neon")

    def test_same_source_and_target_is_rejected(self):
        status, body = self._req(
            "POST", "/api/profiles/migrate-disabled",
            {"from_stack_id": "claude", "to_stack_id": "claude"},
            headers=self._human(),
        )
        self.assertEqual(status, 400)

    def test_alias_body_fields_are_accepted(self):
        status, body = self._req(
            "POST", "/api/profiles/migrate-disabled",
            {"disabled_stack_id": "claude", "target_stack_id": "neon"},
            headers=self._human(),
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"], body)

    def test_a_non_matching_path_falls_through(self):
        # A different /api/profiles/<x> POST must not be swallowed by this route.
        status, _body = self._req("POST", "/api/profiles/other", {}, headers=self._human())
        self.assertIn(status, (400, 404, 405))


# ---------------------------------------------------------------------------
# 5. Isolation contract
# ---------------------------------------------------------------------------


class TestIsolation(unittest.TestCase):
    def test_guard_module_never_imports_the_backend_stores(self):
        # The guard is deliberately importable on its own: a MODULE-LEVEL import of
        # server/providers/projects would create a cycle (providers imports it).
        # Its two lazy ``import providers``/``import projects`` fallbacks live
        # inside functions and only run when no ``srv`` was injected, so only
        # top-level imports are checked here.
        import ast

        tree = ast.parse((WOLFEDEN_DIR / "disabled_stack_guard.py").read_text(encoding="utf-8"))
        imported = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
        for forbidden in ("server", "providers", "projects"):
            self.assertNotIn(forbidden, imported, forbidden)

    def test_guard_module_is_lf_without_bom(self):
        raw = (WOLFEDEN_DIR / "disabled_stack_guard.py").read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM present")
        self.assertNotIn(b"\r\n", raw, "CRLF present")

    def test_module_paths_are_sandboxed(self):
        self.assertTrue(_isolation.get_sandbox_root())
        for path in (_providers.PROFILES_PATH, _projects.PROJECTS_PATH, _projects.PROJECTS_DIR):
            self.assertFalse(_isolation.is_under_live_home_state(path), str(path))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
