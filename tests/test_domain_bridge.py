#!/usr/bin/env python3
"""Hermetic test suite for wp-bl9.3 direct domain-Alpha Bridge targeting.

Covers the Bridge-ONLY slice of domain Alpha seats:

* Target syntax: ``#<project>/@<handle>``, ``#<project>/<pack>/@<handle>`` and
  the payload ``target_alpha_handle``; the existing ``#den``, ``#<project>``
  and ``#<project>/<pack>`` addressing keeps resolving exactly as before.
* Fail-safe error matrix: malformed targets (400 ``bridge_target_invalid``),
  unparseable typed handles (400 ``alpha_target_invalid``), inline-vs-payload
  handle conflicts (409 ``alpha_target_conflict``), unknown seats (404
  ``alpha_target_not_found``) and handles spread over several Packs (409
  ``ambiguous_alpha_target``) — never a silent fallback to another seat.
* Default mailbox: an untargeted memo/dispatch stamps the resolved Pack's
  default seat; legacy Packs derive that seat from their lead fields.
* Identity propagation: ``to_alpha_handle`` / ``to_alpha_domain`` land in the
  record, the dispatch envelope (``to:`` line) and the reply audit entry;
  replies resolve back to the addressed seat safely.
* Dispatch wake: a live non-default seat is woken on its own thread (never
  booted into an unrelated seat, never delivered twice); an offline
  non-default seat is refused 409 ``alpha_seat_offline``; the default-seat
  boot path and the cooldown/hop limits keep their existing behaviour.
* Den Lead sovereignty: ANY live registered seat of the selected Pack (lead
  mirror first, seat role never filters, legacy single-Alpha Packs included)
  blocks a direct wake with 403 ``live_lead_seat_exists``; all-offline stays
  allowed and audited; the runtime auth/role gates are unchanged.

Hermeticity (Standing Rule #7):
- Installs ``tests._isolation.install_test_sandbox()`` before importing any
  WolfeDen backend module.
- Isolates all storage (projects index/manifests, den-lead, bridge log, runtime
  tokens, runs, config, alphas, profiles) inside per-test
  ``tempfile.TemporaryDirectory()`` folders.
- Zero live ``~/.claude/`` or ``~/.wolfepack/`` mutation; zero external network
  calls; all HTTP servers bind to ``("127.0.0.1", 0)``.

Post-H9 auth note: ``headers=None`` on :meth:`_HermeticDomainBridgeBase._req`
models a Human/CEO browser request (the human session token is attached, per
tests/test_den_lead.py); agents pass explicit Bearer thread tokens. Bare
unauthenticated requests fail closed with 401 at the central mutation gate.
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
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _fake_execution_route(model, **kwargs):
    """Tolerant ``resolve_execution_route`` stub (accepts new kwargs like
    ``effort``/``engine_mode`` so a provider signature change never breaks
    these Bridge tests — see wp-vvg.2 mock drift)."""
    return {
        "effective_model": model,
        "resolved_route": model,
        "transport": "openrouter_ccr",
        "billing_source": "test",
        "billing_label": "test",
        "fallback_level": 0,
        "blocked": False,
        "requires_confirmation": False,
        "engine_mode": kwargs.get("engine_mode", "quality"),
    }


class _HermeticDomainBridgeBase(unittest.TestCase):
    """Tempdir-isolated WolfeDen HTTP + Bridge harness (wp-bl9.3 domain seats)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-bl93-test-", ignore_cleanup_errors=True)
        self.tmp = pathlib.Path(self._tmp.name).resolve()
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.den_lead_path = self.tmp / "den-lead.json"
        self.bridge_log_path = self.tmp / "bridge-log.jsonl"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.config_path = self.tmp / "wolfeden.json"
        self.alphas_path = self.tmp / "wolfeden-alphas.json"
        self.profiles_path = self.tmp / "wolfeden-profiles.json"
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)

        self.repo_acme = self.tmp / "repo-acme"
        self.repo_nova = self.tmp / "repo-nova"
        for d in (self.repo_acme, self.repo_nova):
            d.mkdir(parents=True, exist_ok=True)

        _write_json(
            self.config_path,
            {
                "default_cwd": str(self.repo_acme),
                "warm_sessions_enabled": False,
                "archived_ids": [],
                "pinned_ids": [],
                "auto_archive_pups": False,
            },
        )
        _write_json(
            self.alphas_path,
            {
                "alphas": [
                    {"handle": "sara", "name": "Sara", "model": "claude-opus"},
                    {"handle": "rook", "name": "Rook", "model": "claude-opus"},
                    {"handle": "torin", "name": "Torin", "model": "antigravity-pro"},
                    {"handle": "wolfe", "name": "Wolfe", "model": "claude-opus"},
                    {"handle": "vela", "name": "Vela", "model": "antigravity-pro"},
                ]
            },
        )
        _write_json(
            self.profiles_path,
            {
                "profiles": [
                    {"id": "neon", "name": "Neon", "slots": {"alpha": "antigravity-pro"}},
                    {"id": "claude", "name": "Claude", "slots": {"alpha": "claude-opus"}},
                ]
            },
        )

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir))
        self._stack.enter_context(mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.bridge_log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(
            mock.patch.object(
                _providers,
                "resolve_execution_route",
                side_effect=_fake_execution_route,
            )
        )
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
                    "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log_path),
                    "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                    "WOLFEPACK_DEN_LEAD_PATH": str(self.den_lead_path),
                },
            )
        )

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _bridge.reset_cooldown_cache()

        self.woken = []

        def _fake_deliver(tid, text, *, is_bridge_reply=False):
            self.woken.append({"thread_id": tid, "text": text, "is_bridge_reply": is_bridge_reply})
            return True, ""

        self._stack.enter_context(
            mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=_fake_deliver)
        )

        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._srv_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._srv_thread.start()

    def tearDown(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _bridge.reset_cooldown_cache()
        self._stack.close()
        self._tmp.cleanup()

    # -- HTTP helpers ---------------------------------------------------------

    def _req(self, method: str, path: str, body=None, *, headers=None):
        url = self.base_url + path
        req_headers = dict(headers or {})
        if headers is None:
            # headers=None models a Human/CEO browser request (post-H9 pattern
            # from tests/test_den_lead.py): the human session token is attached.
            req_headers[_server.HUMAN_SESSION_HEADER] = _server.get_human_session_token()
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def _bare_req(self, method: str, path: str, body=None):
        """Unauthenticated request — no human token, no Bearer (H9 fail-closed)."""
        url = self.base_url + path
        req_headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            return exc.code, parsed

    def _auth_header(self, thread_id: str, *, project_id: str, tier: str, alpha_handle: str = "") -> dict:
        tok = _server._issue_thread_token(
            thread_id, project_id=project_id, tier=tier, alpha_handle=alpha_handle
        )
        return {"Authorization": f"Bearer {tok}"}

    # -- Seeding helpers ------------------------------------------------------

    def _seed_harness_session(
        self,
        run_id: str,
        *,
        cwd: pathlib.Path,
        role: str = "alpha",
        project_id: str = "",
        pack_id: str | None = None,
        status: str = "done",
        label: str = "",
    ) -> str:
        meta = {
            "run_id": run_id,
            "label": label or run_id,
            "role": role,
            "model": "claude-opus",
            "resolved_model": "claude-opus",
            "cwd": str(cwd),
            "permission_mode": "acceptEdits",
            "status": status,
            "session_id": "11111111-1111-4111-8111-111111111111",
            "started_at": "2026-12-22T10:00:00Z",
            "updated_at": "2026-12-22T10:01:00Z",
        }
        if project_id:
            meta["project_id"] = project_id
        if status == "running":
            meta["pid"] = os.getpid()
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        (self.runs_dir / f"{run_id}.events.jsonl").write_text("", encoding="utf-8", newline="\n")
        tid = f"harness:{run_id}"
        if project_id:
            _projects.assign_thread_project(tid, project_id, pack_id=pack_id)
        return tid

    def _seed_acme(self):
        """Multi-pack project: primary Pack 'neon' seats sara (default, alpha)
        + rook (non-default, beta role on purpose — seat role must never gate
        sovereignty), Pack 'claude' seat torin (default)."""
        acme, _ = _projects.create_project(
            {
                "name": "AcmeApp",
                "slug": "acme-app",
                "root_cwd": str(self.repo_acme),
                "model_stack_id": "neon",
            }
        )
        primary = _projects.get_primary_pack(acme)
        _projects.update_project_pack(
            acme["id"],
            primary["id"],
            {
                "domain_alphas": [
                    {
                        "handle": "sara",
                        "domain": "web-frontend",
                        "labels": ["frontend"],
                        "thread_id": "t_sara",
                        "role": "alpha",
                    },
                    {
                        "handle": "rook",
                        "domain": "web-backend",
                        "labels": ["backend"],
                        "thread_id": "harness:rook",
                        "role": "beta",
                    },
                ],
                "default_alpha": "sara",
            },
        )
        _projects.add_project_pack(
            acme["id"],
            {
                "name": "Claude",
                "slug": "claude",
                "model_stack_id": "claude",
                "domain_alphas": [
                    {
                        "handle": "torin",
                        "domain": "data",
                        "labels": ["data"],
                        "thread_id": "t_torin",
                        "role": "alpha",
                    },
                ],
                "default_alpha": "torin",
            },
        )
        return acme

    def _seed_legacy(self):
        """Legacy single-Alpha project: lead fields only, no registered seats."""
        proj, _ = _projects.create_project(
            {
                "name": "LegacyApp",
                "slug": "legacy-app",
                "root_cwd": str(self.repo_nova),
                "lead_alpha_handle": "wolfe",
                "lead_thread_id": "harness:legacy-wolfe",
            }
        )
        return proj

    def _seed_nova_sender(self):
        nova, _ = _projects.create_project(
            {
                "name": "NovaApp",
                "slug": "nova-app",
                "root_cwd": str(self.repo_nova),
                "lead_alpha_handle": "sara",
            }
        )
        nova_tid = self._seed_harness_session(
            "nova-lead", cwd=self.repo_nova, role="alpha", project_id=nova["id"]
        )
        sender_hdr = self._auth_header(nova_tid, project_id=nova["id"], tier="alpha", alpha_handle="sara")
        return nova, nova_tid, sender_hdr

    def _setup_den_lead(self):
        _projects.update_den_lead(
            {
                "alpha_handle": "sara",
                "thread_id": "harness:den-lead-1",
                "direct_wake_policy": "only_when_no_live_lead",
            }
        )
        return self._auth_header(
            "harness:den-lead-1", project_id="", tier="den_lead", alpha_handle="sara"
        )

    def _read_bridge_log(self):
        if not self.bridge_log_path.exists():
            return []
        entries = []
        for line in self.bridge_log_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                entries.append(json.loads(line))
        return entries


# ---------------------------------------------------------------------------
# 1. Resolver-level target parsing & seat resolution (no HTTP)
# ---------------------------------------------------------------------------


class TestBridgeTargetResolution(_HermeticDomainBridgeBase):
    def test_legacy_syntax_resolves_default_mailbox(self):
        acme = self._seed_acme()
        legacy = self._seed_legacy()

        proj, pack, seat = _bridge.resolve_bridge_target("#acme-app")
        self.assertEqual(pack["id"], "pack_neon")
        self.assertEqual(proj["resolved_pack_id"], "pack_neon")
        self.assertIsNotNone(seat)
        self.assertTrue(seat["is_default"])
        self.assertEqual(seat["handle"], "sara")
        self.assertEqual(proj["resolved_alpha_handle"], "sara")

        proj, pack, seat = _bridge.resolve_bridge_target("#acme-app/claude")
        self.assertEqual(pack["id"], "pack_claude")
        self.assertEqual(seat["handle"], "torin")
        self.assertTrue(seat["is_default"])

        # Legacy Pack: the effective seat derives from the lead fields.
        proj, pack, seat = _bridge.resolve_bridge_target("#legacy-app")
        self.assertIsNotNone(seat)
        self.assertEqual(seat["handle"], "wolfe")
        self.assertTrue(seat["is_default"])
        self.assertEqual(seat["thread_id"], "harness:legacy-wolfe")
        self.assertEqual(seat["domain"], "")
        self.assertEqual(proj["resolved_alpha_handle"], "wolfe")
        self.assertIsNotNone(legacy)

    def test_handle_syntax_resolves_exact_seat(self):
        self._seed_acme()

        proj, pack, seat = _bridge.resolve_bridge_target("#acme-app/@rook")
        self.assertEqual(seat["handle"], "rook")
        self.assertFalse(seat["is_default"])
        self.assertEqual(seat["domain"], "web-backend")
        self.assertEqual(seat["thread_id"], "harness:rook")
        self.assertEqual(proj["resolved_alpha_handle"], "rook")

        # Pack-scoped handle syntax.
        proj, pack, seat = _bridge.resolve_bridge_target("#acme-app/claude/@torin")
        self.assertEqual(pack["id"], "pack_claude")
        self.assertEqual(seat["handle"], "torin")

        # A seat in a non-primary Pack re-annotates the Pack annotations to
        # the seat's own Pack (no silent primary-Pack drift).
        proj, pack, seat = _bridge.resolve_bridge_target("#acme-app/@torin")
        self.assertEqual(seat["handle"], "torin")
        self.assertEqual(proj["resolved_pack_id"], "pack_claude")
        self.assertEqual(proj["resolved_pack_slug"], "claude")

        # Wrong Pack scope: the handle is not a seat OF that Pack.
        with self.assertRaises(_bridge.BridgeError) as ctx:
            _bridge.resolve_bridge_target("#acme-app/claude/@rook")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.code, "alpha_target_not_found")

    def test_payload_handle_and_pack_ref(self):
        self._seed_acme()

        proj, pack, seat = _bridge.resolve_bridge_target("#acme-app", alpha_handle="rook")
        self.assertEqual(seat["handle"], "rook")

        proj, pack, seat = _bridge.resolve_bridge_target(
            "#acme-app", pack_ref="claude", alpha_handle="torin"
        )
        self.assertEqual(pack["id"], "pack_claude")
        self.assertEqual(seat["handle"], "torin")

        # Same handle inline and payload: agreement, not conflict.
        proj, pack, seat = _bridge.resolve_bridge_target("#acme-app/@sara", alpha_handle="sara")
        self.assertEqual(seat["handle"], "sara")

    def test_unknown_project_returns_none_triple(self):
        self._seed_acme()
        proj, pack, seat = _bridge.resolve_bridge_target("#nowhere/@rook")
        self.assertEqual((proj, pack, seat), (None, None, None))
        proj, pack, seat = _bridge.resolve_bridge_target("")
        self.assertEqual((proj, pack, seat), (None, None, None))

    def test_malformed_targets_fail_400(self):
        self._seed_acme()
        bad = [
            "#acme-app/@",                    # empty handle
            "#acme-app/@a/@b",                # handle not the single last segment
            "#acme-app/x@y",                  # '@' not starting a segment
            "#acme-app/claude/@sara/extra",   # extra segment after the handle
            "#acme-app/@/rook",               # empty segment inside the @ suffix
        ]
        for target in bad:
            with self.subTest(target=target):
                with self.assertRaises(_bridge.BridgeError) as ctx:
                    _bridge.resolve_bridge_target(target)
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertEqual(ctx.exception.code, "bridge_target_invalid")

    def test_unparseable_typed_handle_fails_400(self):
        # Strict normalization: an explicitly typed handle that does not look
        # like a handle is refused, never coerced into a different seat.
        self._seed_acme()
        for target in ("#acme-app/@bad!", "#acme-app/@-lead", "#acme-app/@a@b"):
            with self.subTest(target=target):
                with self.assertRaises(_bridge.BridgeError) as ctx:
                    _bridge.resolve_bridge_target(target)
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertIn(ctx.exception.code, ("alpha_target_invalid", "bridge_target_invalid"))

    def test_inline_payload_conflict_fails_409(self):
        self._seed_acme()
        with self.assertRaises(_bridge.BridgeError) as ctx:
            _bridge.resolve_bridge_target("#acme-app/@rook", alpha_handle="sara")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "alpha_target_conflict")
        self.assertEqual(ctx.exception.extra["inline_handle"], "rook")
        self.assertEqual(ctx.exception.extra["payload_handle"], "sara")

    def test_unknown_seat_fails_404(self):
        self._seed_acme()
        with self.assertRaises(_bridge.BridgeError) as ctx:
            _bridge.resolve_bridge_target("#acme-app/@ghost")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.code, "alpha_target_not_found")
        self.assertEqual(ctx.exception.extra["handle"], "ghost")

        with self.assertRaises(_bridge.BridgeError) as ctx:
            _bridge.resolve_bridge_target("#acme-app", pack_ref="ghost-pack", alpha_handle="rook")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.code, "pack_not_found")

    def test_ambiguous_handle_across_packs_fails_409(self):
        acme = self._seed_acme()
        fresh = _projects.get_project(acme["id"])
        primary = _projects.get_primary_pack(fresh)
        claude_pack = _projects.get_project_pack(fresh, "claude")
        # Register 'vela' in BOTH Packs.
        _projects.update_project_pack(
            acme["id"],
            primary["id"],
            {
                "domain_alphas": [
                    {"handle": "sara", "thread_id": "t_sara", "role": "alpha"},
                    {"handle": "rook", "thread_id": "harness:rook", "role": "beta"},
                    {"handle": "vela", "thread_id": "t_vela", "role": "alpha"},
                ],
                "default_alpha": "sara",
            },
        )
        _projects.update_project_pack(
            acme["id"],
            claude_pack["id"],
            {
                "domain_alphas": [
                    {"handle": "torin", "thread_id": "t_torin", "role": "alpha"},
                    {"handle": "vela", "thread_id": "t_vela2", "role": "alpha"},
                ],
                "default_alpha": "torin",
            },
        )

        with self.assertRaises(_bridge.BridgeError) as ctx:
            _bridge.resolve_bridge_target("#acme-app/@vela")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "ambiguous_alpha_target")
        self.assertEqual(
            set(ctx.exception.extra["pack_ids"]), {"pack_neon", "pack_claude"}
        )

        # Scoped to one Pack, the same handle resolves exactly.
        proj, pack, seat = _bridge.resolve_bridge_target(
            "#acme-app", pack_ref="claude", alpha_handle="vela"
        )
        self.assertEqual(seat["handle"], "vela")
        self.assertEqual(pack["id"], "pack_claude")

    def test_den_target_and_den_handle(self):
        self._setup_den_lead()
        proj, pack, seat = _bridge.resolve_bridge_target("#den")
        self.assertEqual(proj["id"], _bridge.DEN_PROJECT_ID)
        self.assertIsNone(pack)
        self.assertIsNone(seat)

        proj, pack, seat = _bridge.resolve_bridge_target("#den/@sara")
        self.assertEqual(proj["id"], _bridge.DEN_PROJECT_ID)

        with self.assertRaises(_bridge.BridgeError) as ctx:
            _bridge.resolve_bridge_target("#den/@ghost")
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.code, "alpha_target_not_found")

    def test_seat_thread_identities_and_resolve_seat_thread(self):
        acme = self._seed_acme()
        proj, _pack, _seat = _bridge.resolve_bridge_target("#acme-app")

        # Lead mirror first, then registered seats, deduplicated.
        identities = _bridge.seat_thread_identities(proj)
        self.assertEqual(
            identities,
            [("t_sara", "sara"), ("harness:rook", "rook")],
        )
        scoped = _bridge.seat_thread_identities(proj, pack_id="pack_claude")
        self.assertEqual(scoped, [("t_torin", "torin")])

        # A bound seat stamps its own thread.
        _proj, _p, rook_seat = _bridge.resolve_bridge_target("#acme-app/@rook")
        self.assertEqual(_bridge.resolve_seat_thread(_proj, rook_seat), "harness:rook")

        # Unbound non-default seat: empty — never another seat's thread.
        ghost = {"handle": "ghost", "thread_id": "", "is_default": False}
        self.assertEqual(_bridge.resolve_seat_thread(proj, ghost), "")
        # Unbound DEFAULT seat: falls back to the Pack lead mirror only.
        unbound_default = {"handle": "sara", "thread_id": "", "is_default": True}
        proj["resolved_pack"]["lead_thread_id"] = "t_mirror"
        self.assertEqual(_bridge.resolve_seat_thread(proj, unbound_default), "t_mirror")
        # No seat at all: legacy lead mirror.
        self.assertEqual(_bridge.resolve_seat_thread(proj), "t_sara")
        self.assertIsNotNone(acme)

    def test_resolve_project_pack_target_wrapper_parity(self):
        self._seed_acme()
        proj, pack = _bridge.resolve_project_pack_target("#acme-app/claude")
        self.assertEqual(pack["id"], "pack_claude")
        self.assertEqual(proj["resolved_pack_id"], "pack_claude")
        proj, pack = _bridge.resolve_project_pack_target("#acme-app")
        self.assertEqual(pack["id"], "pack_neon")
        proj2, pack2 = _bridge.resolve_project_pack_target("#nowhere")
        self.assertEqual((proj2, pack2), (None, None))


# ---------------------------------------------------------------------------
# 2. Inbox HTTP: stamping, default mailbox, error matrix, reply audit, auth
# ---------------------------------------------------------------------------


class TestBridgeDomainInboxHTTP(_HermeticDomainBridgeBase):
    def test_inbox_stamps_seat_identity_and_thread(self):
        acme = self._seed_acme()
        _nova, _tid, sender_hdr = self._seed_nova_sender()

        st, r = self._req(
            "POST",
            "/api/projects/acme-app/@rook/bridge/inbox",
            {"subject": "Backend memo", "body": "For rook", "kind": "request"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 201, r)
        self.assertEqual(r["to_alpha_handle"], "rook")
        self.assertEqual(r["to_pack_id"], "pack_neon")
        rec = r["bridge"]
        self.assertEqual(rec["to_alpha_handle"], "rook")
        self.assertEqual(rec["to_alpha_domain"], "web-backend")
        self.assertEqual(rec["to_thread_id"], "harness:rook")
        self.assertEqual(rec["to_pack_id"], "pack_neon")
        self.assertEqual(rec["to_project_id"], acme["id"])

        # Pack-scoped handle via the encoded 5-part URL form.
        st, r2 = self._req(
            "POST",
            "/api/projects/acme-app%2Fclaude%2F%40torin/bridge/inbox",
            {"subject": "Data memo", "body": "For torin", "kind": "fyi"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 201, r2)
        self.assertEqual(r2["bridge"]["to_alpha_handle"], "torin")
        self.assertEqual(r2["bridge"]["to_alpha_domain"], "data")
        self.assertEqual(r2["to_pack_id"], "pack_claude")

        # Payload form: target_pack_id + target_alpha_handle.
        st, r3 = self._req(
            "POST",
            "/api/projects/acme-app/bridge/inbox",
            {
                "subject": "Payload memo",
                "body": "For rook via payload",
                "kind": "fyi",
                "target_alpha_handle": "rook",
            },
            headers=sender_hdr,
        )
        self.assertEqual(st, 201, r3)
        self.assertEqual(r3["bridge"]["to_alpha_handle"], "rook")
        self.assertEqual(r3["bridge"]["to_alpha_domain"], "web-backend")

    def test_inbox_default_mailbox_seated_and_legacy(self):
        self._seed_acme()
        self._seed_legacy()
        _nova, _tid, sender_hdr = self._seed_nova_sender()

        # Untargeted seated Pack: the default seat is the mailbox.
        st, r = self._req(
            "POST",
            "/api/projects/acme-app/bridge/inbox",
            {"subject": "Default memo", "body": "Untargeted", "kind": "fyi"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 201, r)
        self.assertEqual(r["bridge"]["to_alpha_handle"], "sara")
        self.assertEqual(r["bridge"]["to_alpha_domain"], "web-frontend")
        self.assertEqual(r["bridge"]["to_thread_id"], "t_sara")

        # Untargeted legacy Pack: the derived lead seat, domain empty.
        st, r2 = self._req(
            "POST",
            "/api/projects/legacy-app/bridge/inbox",
            {"subject": "Legacy memo", "body": "Untargeted", "kind": "fyi"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 201, r2)
        self.assertEqual(r2["bridge"]["to_alpha_handle"], "wolfe")
        self.assertEqual(r2["bridge"]["to_alpha_domain"], "")
        self.assertEqual(r2["bridge"]["to_thread_id"], "harness:legacy-wolfe")

    def test_inbox_error_matrix_http(self):
        acme = self._seed_acme()
        fresh = _projects.get_project(acme["id"])
        primary = _projects.get_primary_pack(fresh)
        claude_pack = _projects.get_project_pack(fresh, "claude")
        # 'vela' in both Packs -> unscoped ambiguity.
        _projects.update_project_pack(
            acme["id"],
            primary["id"],
            {
                "domain_alphas": [
                    {"handle": "sara", "thread_id": "t_sara", "role": "alpha"},
                    {"handle": "rook", "thread_id": "harness:rook", "role": "beta"},
                    {"handle": "vela", "thread_id": "t_vela", "role": "alpha"},
                ],
                "default_alpha": "sara",
            },
        )
        _projects.update_project_pack(
            acme["id"],
            claude_pack["id"],
            {
                "domain_alphas": [
                    {"handle": "torin", "thread_id": "t_torin", "role": "alpha"},
                    {"handle": "vela", "thread_id": "t_vela2", "role": "alpha"},
                ],
                "default_alpha": "torin",
            },
        )
        _nova, _tid, sender_hdr = self._seed_nova_sender()

        # Inline vs payload conflict -> 409.
        st, r = self._req(
            "POST",
            "/api/projects/acme-app/@rook/bridge/inbox",
            {"subject": "Clash", "body": "x", "target_alpha_handle": "sara"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 409, r)
        self.assertEqual(r["code"], "alpha_target_conflict")

        # Unknown seat -> 404.
        st, r = self._req(
            "POST",
            "/api/projects/acme-app/@ghost/bridge/inbox",
            {"subject": "Ghost", "body": "x"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 404, r)
        self.assertEqual(r["code"], "alpha_target_not_found")

        # Ambiguous across Packs -> 409; Pack scope resolves it.
        st, r = self._req(
            "POST",
            "/api/projects/acme-app/@vela/bridge/inbox",
            {"subject": "Ambiguous", "body": "x"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 409, r)
        self.assertEqual(r["code"], "ambiguous_alpha_target")
        self.assertEqual(set(r["pack_ids"]), {"pack_neon", "pack_claude"})

        st, r = self._req(
            "POST",
            "/api/projects/acme-app/bridge/inbox",
            {"subject": "Scoped", "body": "x", "target_pack_id": "claude", "target_alpha_handle": "vela"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 201, r)
        self.assertEqual(r["bridge"]["to_alpha_handle"], "vela")

        # Malformed @ shapes -> 400.
        st, r = self._req(
            "POST",
            "/api/projects/acme-app/%40/bridge/inbox",
            {"subject": "Empty handle", "body": "x"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 400, r)
        self.assertEqual(r["code"], "bridge_target_invalid")

        st, r = self._req(
            "POST",
            "/api/projects/acme-app/@bad!/bridge/inbox",
            {"subject": "Junk handle", "body": "x"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 400, r)
        self.assertEqual(r["code"], "alpha_target_invalid")

        # Unknown Pack scope -> 404 pack_not_found.
        st, r = self._req(
            "POST",
            "/api/projects/acme-app/bridge/inbox",
            {"subject": "Bad pack", "body": "x", "target_pack_id": "ghost-pack", "target_alpha_handle": "rook"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 404, r)
        self.assertEqual(r["code"], "pack_not_found")

    def test_reply_audits_seat_identity(self):
        acme = self._seed_acme()
        nova, nova_tid, sender_hdr = self._seed_nova_sender()

        st, r = self._req(
            "POST",
            "/api/projects/acme-app/@rook/bridge/inbox",
            {"subject": "Need backend", "body": "rook please", "kind": "question"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 201, r)
        bid = r["bridge"]["id"]

        # The addressed seat (rook) replies with its own thread token.
        rook_hdr = self._auth_header(
            "harness:rook", project_id=acme["id"], tier="alpha", alpha_handle="rook"
        )
        st, rep = self._req(
            "POST",
            f"/api/projects/acme-app/bridge/{bid}/reply",
            {"reply": "On it.", "status": "replied"},
            headers=rook_hdr,
        )
        self.assertEqual(st, 200, rep)
        self.assertEqual(rep["bridge"]["status"], "replied")
        # The answer routes back to the sending thread, not to any seat.
        self.assertTrue(rep["reply_delivered"])
        self.assertEqual(self.woken[-1]["thread_id"], nova_tid)

        replies = [e for e in self._read_bridge_log() if e.get("event") == "reply"]
        self.assertEqual(len(replies), 1)
        entry = replies[0]
        self.assertEqual(entry["bridge_id"], bid)
        self.assertEqual(entry["to_alpha_handle"], "rook")
        self.assertEqual(entry["to_alpha_domain"], "web-backend")
        self.assertEqual(entry["replied_by_handle"], "rook")

    def test_runtime_auth_and_role_gates_preserved(self):
        self._seed_acme()
        nova, nova_tid, _sender_hdr = self._seed_nova_sender()
        body = {"subject": "Gate", "body": "x"}

        # Beta/pup callers keep the alpha_only 403.
        beta_tid = self._seed_harness_session(
            "beta-in-nova", cwd=self.repo_nova, role="beta", project_id=nova["id"]
        )
        beta_hdr = self._auth_header(beta_tid, project_id=nova["id"], tier="beta")
        st, r = self._req(
            "POST", "/api/projects/acme-app/@rook/bridge/inbox", body, headers=beta_hdr
        )
        self.assertEqual(st, 403, r)
        self.assertEqual(r["code"], "alpha_only")

        # Bare unauthenticated requests fail closed at the H9 gate (401),
        # before any Bridge handler runs.
        st, r = self._bare_req("POST", "/api/projects/acme-app/@rook/bridge/inbox", body)
        self.assertEqual(st, 401, r)
        self.assertEqual(r.get("code"), "human_auth_required")


# ---------------------------------------------------------------------------
# 3. Dispatch HTTP: live seat wake, offline refusal, boot path, limits
# ---------------------------------------------------------------------------


class TestBridgeDispatchSeatWakeHTTP(_HermeticDomainBridgeBase):
    def test_dispatch_wakes_live_non_default_seat_once(self):
        acme = self._seed_acme()
        rook_tid = self._seed_harness_session(
            "rook", cwd=self.repo_acme, role="beta", project_id=acme["id"], pack_id="pack_neon"
        )
        _nova, _tid, sender_hdr = self._seed_nova_sender()

        with mock.patch.object(_server, "_execute_launch") as launch_mock:
            st, r = self._req(
                "POST",
                "/api/projects/acme-app/@rook/bridge/dispatch",
                {"subject": "Wake rook", "body": "urgent backend work", "kind": "request", "priority": "urgent"},
                headers=sender_hdr,
            )
        self.assertEqual(st, 202, r)
        self.assertEqual(r["to_thread_id"], rook_tid)
        self.assertEqual(r["to_alpha_handle"], "rook")
        self.assertEqual(r["to_pack_id"], "pack_neon")
        self.assertFalse(r["seat_booted"])
        self.assertTrue(r["delivered"])
        # A live non-default seat is NEVER booted into (no unrelated-seat fallback).
        launch_mock.assert_not_called()

        self.assertEqual(len(self.woken), 1)
        env = self.woken[0]["text"]
        self.assertEqual(self.woken[0]["thread_id"], rook_tid)
        # Seat identity (handle + domain) rides the envelope; display-name
        # enrichment stays a read-time concern (boot path only), as before.
        self.assertIn("to: @rook domain:web-backend", env)
        self.assertIn("pack: neon", env)

        # No duplicate dispatch: the per-pair cooldown still refuses a second
        # wake within the window, and nothing else was delivered.
        st2, r2 = self._req(
            "POST",
            "/api/projects/acme-app/@rook/bridge/dispatch",
            {"subject": "Duplicate?", "body": "again", "kind": "request"},
            headers=sender_hdr,
        )
        self.assertEqual(st2, 429, r2)
        self.assertEqual(r2["code"], "bridge_cooldown_active")
        self.assertEqual(len(self.woken), 1)

    def test_dispatch_offline_non_default_seat_refused_409(self):
        self._seed_acme()
        # rook's registered thread 'harness:rook' has no live session.
        _nova, _tid, sender_hdr = self._seed_nova_sender()

        with mock.patch.object(_server, "_execute_launch") as launch_mock:
            st, r = self._req(
                "POST",
                "/api/projects/acme-app/@rook/bridge/dispatch",
                {"subject": "Wake ghost", "body": "x", "kind": "request"},
                headers=sender_hdr,
            )
        self.assertEqual(st, 409, r)
        self.assertEqual(r["code"], "alpha_seat_offline")
        self.assertEqual(r["alpha_handle"], "rook")
        self.assertEqual(r["pack_id"], "pack_neon")
        launch_mock.assert_not_called()
        self.assertEqual(self.woken, [])

    def test_dispatch_default_seat_boots_when_offline(self):
        self._seed_acme()
        self._seed_legacy()
        # Default seat sara (thread t_sara) has no live session; the legacy
        # project's derived lead seat (wolfe) has no live session either.
        _nova, _tid, sender_hdr = self._seed_nova_sender()

        def _fake_exec(payload, *, skip_alpha_upsert=False):
            return 202, {"ok": True, "id": "harness:booted-seat", "model": payload.get("model", "claude-opus")}

        # Untargeted dispatch keeps the existing default-mailbox boot path.
        with mock.patch.object(_server, "_execute_launch", side_effect=_fake_exec):
            st, r = self._req(
                "POST",
                "/api/projects/acme-app/bridge/dispatch",
                {"subject": "Boot default", "body": "wake the mailbox", "kind": "request"},
                headers=sender_hdr,
            )
        self.assertEqual(st, 202, r)
        self.assertTrue(r["seat_booted"])
        self.assertEqual(r["to_thread_id"], "harness:booted-seat")
        self.assertEqual(r["to_alpha_handle"], "sara")

        # An explicitly addressed DEFAULT seat keeps the boot path too (legacy
        # Pack, distinct target project so the per-pair cooldown does not apply).
        with mock.patch.object(_server, "_execute_launch", side_effect=_fake_exec):
            st2, r2 = self._req(
                "POST",
                "/api/projects/legacy-app/@wolfe/bridge/dispatch",
                {"subject": "Boot by handle", "body": "wake wolfe", "kind": "request"},
                headers=sender_hdr,
            )
        self.assertEqual(st2, 202, r2)
        self.assertTrue(r2["seat_booted"])
        self.assertEqual(r2["to_alpha_handle"], "wolfe")

    def test_dispatch_cooldown_and_hop_limits_preserved(self):
        acme = self._seed_acme()
        self._seed_harness_session(
            "rook", cwd=self.repo_acme, role="beta", project_id=acme["id"], pack_id="pack_neon"
        )
        _nova, _tid, sender_hdr = self._seed_nova_sender()

        st, r = self._req(
            "POST",
            "/api/projects/acme-app/@rook/bridge/dispatch",
            {"subject": "First", "body": "x", "kind": "request"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 202, r)

        # Hop limit is checked before cooldown and still refuses.
        st2, r2 = self._req(
            "POST",
            "/api/projects/acme-app/@rook/bridge/dispatch",
            {"subject": "Hopper", "body": "x", "kind": "request", "hop_count": 3},
            headers=sender_hdr,
        )
        self.assertEqual(st2, 429, r2)
        self.assertEqual(r2["code"], "bridge_hop_limit_exceeded")

        # Cooldown is per (from, to project) pair — seat targeting does not
        # weaken it: a second seat in the same project is also refused.
        st3, r3 = self._req(
            "POST",
            "/api/projects/acme-app/bridge/dispatch",
            {"subject": "Second seat", "body": "x", "kind": "request"},
            headers=sender_hdr,
        )
        self.assertEqual(st3, 429, r3)
        self.assertEqual(r3["code"], "bridge_cooldown_active")
        self.assertEqual(len(self.woken), 1)


# ---------------------------------------------------------------------------
# 4. Den Lead sovereignty across registered seats
# ---------------------------------------------------------------------------


class TestBridgeSeatSovereigntyHTTP(_HermeticDomainBridgeBase):
    def test_live_domain_seat_blocks_den_reply_and_launch(self):
        acme = self._seed_acme()
        # rook (registered seat with role 'beta') is LIVE; default sara is not.
        rook_tid = self._seed_harness_session(
            "rook", cwd=self.repo_acme, role="beta", project_id=acme["id"], pack_id="pack_neon"
        )
        beta_tid = self._seed_harness_session(
            "beta-in-neon", cwd=self.repo_acme, role="beta", project_id=acme["id"], pack_id="pack_neon"
        )
        den_hdr = self._setup_den_lead()

        # Direct reply into the project -> refused: ANY live registered seat
        # blocks it, seat role never filters (rook is a 'beta' seat).
        st, denied = self._req(
            "POST",
            f"/api/sessions/{urllib.parse.quote(beta_tid, safe='')}/reply",
            {"message": "Direct steer into live acme"},
            headers=den_hdr,
        )
        self.assertEqual(st, 403, denied)
        self.assertEqual(denied["code"], "live_lead_seat_exists")
        self.assertEqual(denied["alpha_handle"], "rook")
        self.assertEqual(denied["pack_id"], "pack_neon")
        self.assertEqual(denied["pack_slug"], "neon")
        self.assertEqual(denied["lead_thread_id"], rook_tid)

        # Direct launch into the project -> refused with the same contract.
        st2, denied2 = self._req(
            "POST",
            "/api/runs/launch",
            {
                "project_id": acme["id"],
                "pack_id": "pack_neon",
                "cwd": str(self.repo_acme),
                "tier": "beta",
                "prompt": "Direct launch into live acme",
            },
            headers=den_hdr,
        )
        self.assertEqual(st2, 403, denied2)
        self.assertEqual(denied2["code"], "live_lead_seat_exists")
        self.assertEqual(denied2["alpha_handle"], "rook")
        self.assertEqual(denied2["pack_id"], "pack_neon")

    def test_all_offline_allows_den_direct_wake_and_audits(self):
        acme = self._seed_acme()
        # rook's thread exists but is STOPPED (dead status) -> not live.
        self._seed_harness_session(
            "rook", cwd=self.repo_acme, role="beta", project_id=acme["id"], pack_id="pack_neon",
            status="stopped",
        )
        beta_tid = self._seed_harness_session(
            "beta-in-neon", cwd=self.repo_acme, role="beta", project_id=acme["id"], pack_id="pack_neon"
        )
        den_hdr = self._setup_den_lead()

        # Reply wake allowed (all seats offline) and audited.
        fake_proc = mock.MagicMock()
        fake_proc.pid = 4242
        with mock.patch.object(_server, "_launch_worker", return_value=fake_proc):
            st, ok_reply = self._req(
                "POST",
                f"/api/sessions/{urllib.parse.quote(beta_tid, safe='')}/reply",
                {"message": "Direct wake into offline acme"},
                headers=den_hdr,
            )
        self.assertEqual(st, 202, ok_reply)

        # Launch allowed too.
        with mock.patch.object(
            _server,
            "_execute_launch",
            return_value=(202, {"ok": True, "id": "harness:den-woke-acme"}),
        ):
            st2, ok_launch = self._req(
                "POST",
                "/api/runs/launch",
                {
                    "project_id": acme["id"],
                    "pack_id": "pack_neon",
                    "cwd": str(self.repo_acme),
                    "tier": "beta",
                    "prompt": "Emergency launch into offline acme",
                },
                headers=den_hdr,
            )
        self.assertEqual(st2, 202, ok_launch)

        wakes = [e for e in self._read_bridge_log() if e.get("event") == "den_direct_wake"]
        self.assertGreaterEqual(len(wakes), 2)
        self.assertTrue(all(e.get("to_pack_id") == "pack_neon" for e in wakes))

    def test_legacy_lead_mirror_still_blocks_den_wake(self):
        # One-Alpha legacy project: the lead mirror seat keeps the pre-wp-bl9.3
        # sovereignty contract (403 live_lead_seat_exists, alpha_handle wolfe).
        legacy = self._seed_legacy()
        wolfe_tid = self._seed_harness_session(
            "legacy-wolfe",
            cwd=self.repo_nova,
            role="alpha",
            project_id=legacy["id"],
            pack_id=_projects.get_primary_pack(legacy)["id"],
        )
        pup_tid = self._seed_harness_session(
            "pup-in-legacy",
            cwd=self.repo_nova,
            role="pup",
            project_id=legacy["id"],
            pack_id=_projects.get_primary_pack(legacy)["id"],
        )
        den_hdr = self._setup_den_lead()

        st, denied = self._req(
            "POST",
            f"/api/sessions/{urllib.parse.quote(pup_tid, safe='')}/reply",
            {"message": "Direct steer into legacy project"},
            headers=den_hdr,
        )
        self.assertEqual(st, 403, denied)
        self.assertEqual(denied["code"], "live_lead_seat_exists")
        self.assertEqual(denied["alpha_handle"], "wolfe")
        self.assertEqual(denied["lead_thread_id"], wolfe_tid)

        # Bridge memos remain the sanctioned channel while the seat is live.
        _nova, _tid, sender_hdr = self._seed_nova_sender()
        st2, r2 = self._req(
            "POST",
            "/api/projects/legacy-app/bridge/inbox",
            {"subject": "Sanctioned", "body": "via bridge", "kind": "fyi"},
            headers=sender_hdr,
        )
        self.assertEqual(st2, 201, r2)
        self.assertEqual(r2["bridge"]["to_alpha_handle"], "wolfe")

    def test_human_direct_wake_not_gated_by_seat_sovereignty(self):
        # Sovereignty gates the Den Lead tier only; a Human/CEO caller keeps
        # its existing direct-wake rights (runtime role checks unchanged).
        acme = self._seed_acme()
        self._seed_harness_session(
            "rook", cwd=self.repo_acme, role="beta", project_id=acme["id"], pack_id="pack_neon"
        )
        beta_tid = self._seed_harness_session(
            "beta-in-neon", cwd=self.repo_acme, role="beta", project_id=acme["id"], pack_id="pack_neon"
        )
        self._setup_den_lead()
        fake_proc = mock.MagicMock()
        fake_proc.pid = 4343
        with mock.patch.object(_server, "_launch_worker", return_value=fake_proc):
            st, r = self._req(
                "POST",
                f"/api/sessions/{urllib.parse.quote(beta_tid, safe='')}/reply",
                {"message": "Human direct steer"},
                headers=None,  # human session token
            )
        self.assertEqual(st, 202, r)


if __name__ == "__main__":
    unittest.main()