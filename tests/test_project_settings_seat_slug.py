#!/usr/bin/env python3
"""Hermetic tests for the Lead Alpha Seat Thread Selector (lead_thread_id)
and the Project #slug Rename/Edit features.

Three groups:

1. ``TestLeadSeatBindingAndDispatch`` -- bind/preserve/clear lead_thread_id via
   ``PATCH /api/projects/<id>``; ``_find_live_project_lead_seat`` resolution
   rules (claude:/harness: seats, alias_ids, invalid session ids, and the
   antigravity / dead-status / archived / archived_ids / cross-project
   exclusions); and Bridge Dispatch hitting a bound seat directly without
   booting a duplicate.
2. ``TestProjectSlugRenameAndEdit`` -- auto-update of default-derived slugs on
   rename, custom-slug survival, blank-slug regeneration, explicit slug
   normalization (# strip, underscores, slugify) with dedup, and
   ``bridge.resolve_project_target("#slug")`` resolution.
3. ``TestProjectSettingsModalUI`` -- static checks on packages/wolfeden/index.html
   (hygiene, node --check, markup/JS helpers) plus a Playwright E2E test
   (skipped gracefully when Playwright is not installed) covering the Edit
   Project modal: seat select population/filtering/ordering, slug auto-update
   gating, save persistence, rail/composer #slug reflection without reload,
   and saved-seat preservation for seats missing from the live session list.

Hermeticity: every test isolates all storage inside tempfile.TemporaryDirectory().
Nothing here ever touches ~/.claude/, ~/.wolfepack/, ~/.gemini/ or ~/.codex/;
the HTTP suites patch PROJECTS_PATH, PROJECTS_DIR, ALPHAS_PATH, PROFILES_PATH,
RUNS_DIR, WOLFEDEN_CONFIG_PATH and RUNTIME_TOKENS_PATH, stub the Claude and
Antigravity session sources, and mock every launch transport so no real
subprocess is spawned.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server


try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - environment dependent
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path: pathlib.Path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def _write_text(path: pathlib.Path, text: str) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _extract_inline_js(text: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", text, re.S))


# ---------------------------------------------------------------------------
# Shared hermetic mixin (HTTP server + isolated storage)
# ---------------------------------------------------------------------------


class _HermeticSeatSlugMixin:
    """Isolate all WolfeDen + Bridge state in a TemporaryDirectory with HTTP."""

    def _setup_hermetic(self, *, start_http=True):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.log_path = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(
            self.alphas_path,
            {
                "alphas": [
                    {
                        "handle": "sara",
                        "name": "Sara",
                        "gender": "she/her",
                        "traits": ["calm", "decisive"],
                        "model": "claude-opus",
                    },
                    {
                        "handle": "wolfe",
                        "name": "Wolfe",
                        "gender": "he/him",
                        "traits": ["direct"],
                        "model": "claude-opus",
                    },
                ]
            },
        )

        self.repo_bs = self.root / "repo_acme-app"
        self.repo_bs.mkdir(parents=True, exist_ok=True)
        self.repo_wp = self.root / "repo_wolfepack"
        self.repo_wp.mkdir(parents=True, exist_ok=True)
        self.repo_gm = self.root / "repo_gamma"
        self.repo_gm.mkdir(parents=True, exist_ok=True)

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        # Stub the non-harness session sources so _list_sessions is purely hermetic.
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", lambda: []))
        agy_store = getattr(_server, "_agy_store", None)
        if agy_store is not None and hasattr(agy_store, "list_antigravity_sessions"):
            self._stack.enter_context(
                mock.patch.object(agy_store, "list_antigravity_sessions", lambda *a, **kw: [])
            )
        if hasattr(_server, "_fetch_repo_prs_sync"):
            self._stack.enter_context(
                mock.patch.object(_server, "_fetch_repo_prs_sync", lambda *a, **kw: {})
            )
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
                    "WOLFEPACK_BRIDGE_LOG_PATH": str(self.log_path),
                    "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                },
            )
        )

        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()

        self._httpd = None
        self.base_url = ""
        if start_http:
            self._start_http()

    def _start_http(self):
        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def _teardown_hermetic(self):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()
        self._stack.close()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body=None, *, headers=None):
        url = self.base_url + path
        req_headers = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw) if raw else {}

    def _auth_header(self, thread_id: str, *, project_id: str, tier: str, alpha_handle: str = "") -> dict:
        tok = _server._issue_thread_token(
            thread_id, project_id=project_id, tier=tier, alpha_handle=alpha_handle
        )
        return {"Authorization": f"Bearer {tok}"}

    def _seed_harness_session(
        self,
        run_id: str,
        *,
        cwd: pathlib.Path,
        role: str,
        project_id: str = "",
        status: str = "done",
        label: str = "",
        source: str = "harness",
        session_id: str = "11111111-1111-4111-8111-111111111111",
        archived: bool = False,
    ) -> str:
        meta = {
            "run_id": run_id,
            "label": label or run_id,
            "role": role,
            "model": "deepseek",
            "resolved_model": "OpenRouter/deepseek/deepseek-v4.1-flash",
            "cwd": str(cwd),
            "permission_mode": "acceptEdits",
            "status": status,
            "session_id": session_id,
            "started_at": "2026-12-18T10:00:00Z",
            "updated_at": "2026-12-18T10:01:00Z",
            "source": source,
        }
        if archived:
            meta["archived"] = True
        if project_id:
            meta["project_id"] = project_id
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        (self.runs_dir / f"{run_id}.events.jsonl").write_text("", encoding="utf-8")
        tid = f"harness:{run_id}"
        if project_id:
            _projects.assign_thread_project(tid, project_id)
        return tid

    def _seed_claude_session(self, *, label, cwd, project_id="", session_id="", status="idle", aliases=None):
        """Build a Claude Code session entry as _list_sessions would emit it."""
        entry = {
            "id": f"claude:{session_id}" if session_id else "",
            "source": "claude",
            "role": "alpha",
            "label": label,
            "display_title": label,
            "cwd": str(cwd),
            "status": status,
            "session_id": session_id,
            "provider_id": "claude",
        }
        if aliases:
            entry["alias_ids"] = list(aliases)
        return entry

    def _create_project(self, name, **extra):
        body = {"name": name, "root_cwd": str(self.repo_gm)}
        body.update(extra)
        code, resp = self._req("POST", "/api/projects", body)
        assert code == 201, resp
        return resp["project"]


# ---------------------------------------------------------------------------
# 1. Lead seat binding, live-seat resolution and Bridge Dispatch
# ---------------------------------------------------------------------------


class TestLeadSeatBindingAndDispatch(_HermeticSeatSlugMixin, unittest.TestCase):
    def setUp(self):
        self._setup_hermetic(start_http=True)
        self.bs, _ = _projects.create_project(
            {
                "name": "AcmeApp",
                "slug": "acme-app",
                "root_cwd": str(self.repo_bs),
                "lead_alpha_handle": "sara",
            }
        )
        self.wp, _ = _projects.create_project(
            {
                "name": "WolfePack",
                "slug": "wolfepack",
                "root_cwd": str(self.repo_wp),
                "lead_alpha_handle": "sara",
            }
        )

    def tearDown(self):
        self._teardown_hermetic()

    # --- 1a. Bind & clear lead_thread_id via PATCH --------------------------

    def test_patch_binds_preserves_and_clears_lead_thread_id(self):
        pid = self.wp["id"]

        # Initially unbound.
        proj = _projects.get_project(pid)
        self.assertIsNone(proj["lead_thread_id"])

        tid = self._seed_harness_session(
            "sara-wp-seat", cwd=self.repo_wp, role="alpha", project_id=pid, label="Sara · WolfePack"
        )
        code, res = self._req("PATCH", f"/api/projects/{pid}", {"lead_thread_id": tid})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["lead_thread_id"], tid)
        self.assertEqual(res["thread_projects"].get(tid), pid, "binding must map thread -> project")
        self.assertEqual(_projects.get_project(pid)["lead_thread_id"], tid, "binding must persist")

        # A PATCH that omits lead_thread_id must preserve the binding.
        code, res2 = self._req("PATCH", f"/api/projects/{pid}", {"description": "updated"})
        self.assertEqual(code, 200, res2)
        self.assertEqual(res2["project"]["lead_thread_id"], tid)
        self.assertEqual(_projects.get_project(pid)["lead_thread_id"], tid)
        self.assertEqual(res2["thread_projects"].get(tid), pid)

        # Explicit None clears the binding but keeps the thread's membership.
        code, res3 = self._req("PATCH", f"/api/projects/{pid}", {"lead_thread_id": None})
        self.assertEqual(code, 200, res3)
        self.assertIsNone(res3["project"]["lead_thread_id"])
        self.assertEqual(res3["thread_projects"].get(tid), pid, "membership must survive clearing")
        self.assertIsNone(_projects.get_project(pid)["lead_thread_id"])

        # Explicit blank string clears it too.
        code, res4 = self._req("PATCH", f"/api/projects/{pid}", {"lead_thread_id": tid})
        self.assertEqual(code, 200, res4)
        self.assertEqual(res4["project"]["lead_thread_id"], tid)
        code, res5 = self._req("PATCH", f"/api/projects/{pid}", {"lead_thread_id": ""})
        self.assertEqual(code, 200, res5)
        self.assertIsNone(res5["project"]["lead_thread_id"])
        self.assertEqual(res5["thread_projects"].get(tid), pid)

    # --- 1b. _find_live_project_lead_seat resolution rules ------------------

    def test_find_live_seat_resolves_claude_harness_alias_and_excludes_invalid(self):
        # claude: session with explicit source.
        good = self._seed_claude_session(
            label="Sara", cwd=self.repo_wp, session_id="abcdefgh-1234-5678-90ab-cdef00000001"
        )
        # claude: session with source omitted (id alone proves it is Claude).
        nosrc = self._seed_claude_session(
            label="Sara B", cwd=self.repo_wp, session_id="abcdefgh-1234-5678-90ab-cdef00000002"
        )
        nosrc.pop("source")
        # claude: session with an invalid/empty session_id must be skipped.
        badsid = self._seed_claude_session(label="Sara Bad", cwd=self.repo_wp, session_id="")
        badsid.pop("session_id")
        # harness: session, status done.
        harness = {
            "id": "harness:wp-seat-1",
            "source": "harness",
            "role": "alpha",
            "label": "H Sara",
            "cwd": str(self.repo_wp),
            "status": "done",
            "session_id": "11111111-1111-4111-8111-111111111111",
        }
        # alias match.
        aliased = self._seed_claude_session(
            label="Sara Alias",
            cwd=self.repo_wp,
            session_id="abcdefgh-1234-5678-90ab-cdef00000003",
            aliases=["claude:sara-alias-slot"],
        )
        # Excluded: antigravity.
        agy = {
            "id": "antigravity:agy-1",
            "source": "antigravity",
            "cwd": str(self.repo_wp),
            "status": "idle",
            "session_id": "agy-session-1",
        }
        # Excluded: dead statuses.
        deads = [
            {
                "id": f"harness:dead-{name}",
                "source": "harness",
                "cwd": str(self.repo_wp),
                "status": name,
                "session_id": "11111111-1111-4111-8111-111111111111",
            }
            for name in ("stopped", "failed", "error", "killed")
        ]
        # Excluded: session-flag archived.
        arch_flag = dict(good, id="claude:zzzzzzzz-1234-5678-90ab-cdef0000000a", archived=True)
        arch_flag["session_id"] = "abcdefgh-1234-5678-90ab-cdef0000000a"
        # Excluded: cross-project mapping.
        cross = dict(good, id="claude:yyyyyyyy-1234-5678-90ab-cdef0000000b")
        cross["session_id"] = "abcdefgh-1234-5678-90ab-cdef0000000b"
        self._projects_assign(self.bs["id"], cross["id"])
        # Excluded via persisted archived_ids (id and alias forms).
        arch_cfg = dict(good, id="claude:xxxxxxxx-1234-5678-90ab-cdef0000000c")
        arch_cfg["session_id"] = "abcdefgh-1234-5678-90ab-cdef0000000c"
        arch_alias = dict(good, id="claude:wwwwwwww-1234-5678-90ab-cdef0000000d", alias_ids=["claude:slot-arch"])
        arch_alias["session_id"] = "abcdefgh-1234-5678-90ab-cdef0000000d"
        _write_json(
            self.config_path,
            {
                "warm_sessions_enabled": True,
                "archived_ids": ["claude:xxxxxxxx-1234-5678-90ab-cdef0000000c", "claude:slot-arch"],
            },
        )

        sessions = [good, nosrc, badsid, harness, aliased, agy, *deads, arch_flag, cross, arch_cfg, arch_alias]
        proj = _projects.get_project(self.wp["id"])

        for tid, expected_label in (
            (good["id"], "Sara"),
            (nosrc["id"], "Sara B"),
            ("claude:sara-alias-slot", "Sara Alias"),
            ("harness:wp-seat-1", "H Sara"),
        ):
            proj = dict(proj, lead_thread_id=tid)
            with mock.patch.object(_server, "_list_sessions", return_value=sessions):
                found = _server._find_live_project_lead_seat(proj)
            self.assertIsNotNone(found, f"expected {tid} to resolve")
            self.assertEqual(found["label"], expected_label)

        # Invalid session_id -> None.
        proj = dict(proj, lead_thread_id=badsid["id"])
        with mock.patch.object(_server, "_list_sessions", return_value=sessions):
            self.assertIsNone(_server._find_live_project_lead_seat(proj))

        # Antigravity / dead / archived-flag / cross-project / archived_ids -> None.
        for tid in (
            agy["id"],
            *[d["id"] for d in deads],
            arch_flag["id"],
            cross["id"],
            arch_cfg["id"],
            "claude:wwwwwwww-1234-5678-90ab-cdef0000000d",
        ):
            proj = dict(proj, lead_thread_id=tid)
            with mock.patch.object(_server, "_list_sessions", return_value=sessions):
                self.assertIsNone(
                    _server._find_live_project_lead_seat(proj), f"expected {tid} to be excluded"
                )

    def _projects_assign(self, pid, tid):
        _projects.assign_thread_project(tid, pid)

    def test_archived_via_set_thread_archived_excludes_seat(self):
        tid = self._seed_harness_session(
            "wp-arch-seat", cwd=self.repo_wp, role="alpha", project_id=self.wp["id"]
        )
        _server._set_thread_archived(tid, True)
        with mock.patch.object(_server, "_list_sessions", return_value=self._list_all_sessions()):
            proj = _projects.get_project(self.wp["id"])
            proj = dict(proj, lead_thread_id=tid)
            self.assertIsNone(_server._find_live_project_lead_seat(proj))
        cfg = _read_json(self.config_path)
        self.assertIn(tid, cfg["archived_ids"])

    def _list_all_sessions(self):
        return _server._list_harness_sessions()

    # --- 1c. Bridge Dispatch hits bound seats without booting duplicates ----

    def _prepare_dispatch(self, *, claude_seat: bool):
        """Bind a live seat to WolfePack and return (caller headers, seat id)."""
        if claude_seat:
            seat = self._seed_claude_session(
                label="Sara WP",
                cwd=self.repo_wp,
                session_id="abcdefgh-1234-5678-90ab-cdef000000f0",
                status="idle",
            )
            seat_id = seat["id"]
            list_fn = lambda: [seat]
        else:
            seat_id = self._seed_harness_session(
                "sara-wp-dispatch", cwd=self.repo_wp, role="alpha", project_id=self.wp["id"]
            )
            list_fn = self._list_all_sessions
        code, res = self._req("PATCH", f"/api/projects/{self.wp['id']}", {"lead_thread_id": seat_id})
        self.assertEqual(code, 200, res)
        hdr = self._auth_header(
            self._seed_harness_session(
                "sara-bs-dispatch", cwd=self.repo_bs, role="alpha", project_id=self.bs["id"]
            ),
            project_id=self.bs["id"],
            tier="alpha",
            alpha_handle="sara",
        )
        return hdr, seat_id, list_fn

    def _run_dispatch(self, hdr, list_fn, seat_id):
        delivered = []

        def _fake_deliver(tid, msg, *, is_bridge_reply=False):
            delivered.append((tid, msg, is_bridge_reply))
            return True, ""

        with mock.patch.object(_server, "_list_sessions", side_effect=list_fn), \
                mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=_fake_deliver), \
                mock.patch.object(
                    _server,
                    "_boot_project_lead_seat",
                    side_effect=AssertionError("must not boot duplicate seat"),
                ) as m_boot:
            code, res = self._req(
                "POST",
                "/api/projects/wolfepack/bridge/dispatch",
                {"kind": "question", "priority": "normal", "subject": "Ping", "body": "Ping body"},
                headers=hdr,
            )
            self.assertEqual(code, 202, res)
            self.assertTrue(res["ok"])
            self.assertFalse(res["seat_booted"], "bound live seat must be reused, not re-booted")
            self.assertTrue(res["delivered"])
            self.assertEqual(res["to_thread_id"], seat_id)
            m_boot.assert_not_called()

        self.assertEqual(len(delivered), 1)
        target_tid, env_text, is_reply = delivered[0]
        self.assertEqual(target_tid, seat_id)
        self.assertFalse(is_reply)
        self.assertIn(res["bridge"]["id"], env_text)
        self.assertEqual(res["bridge"]["to_thread_id"], seat_id)

    def test_dispatch_hits_bound_claude_seat_without_booting(self):
        hdr, seat_id, list_fn = self._prepare_dispatch(claude_seat=True)
        self._run_dispatch(hdr, list_fn, seat_id)

    def test_dispatch_hits_bound_harness_seat_without_booting(self):
        hdr, seat_id, list_fn = self._prepare_dispatch(claude_seat=False)
        self._run_dispatch(hdr, list_fn, seat_id)


# ---------------------------------------------------------------------------
# 2. Project #slug rename & explicit edits
# ---------------------------------------------------------------------------


class TestProjectSlugRenameAndEdit(_HermeticSeatSlugMixin, unittest.TestCase):
    def setUp(self):
        self._setup_hermetic(start_http=True)

    def tearDown(self):
        self._teardown_hermetic()

    def _slug_of(self, pid):
        return _projects.get_project(pid)["slug"]

    # --- 2a. Auto-update default-derived slugs on rename ---------------------

    def test_rename_auto_updates_default_derived_slug(self):
        p = self._create_project("AcmeApp (Neon)", root_cwd=str(self.repo_bs))
        self.assertEqual(self._slug_of(p["id"]), "acmeapp-neon")

        # Rename without a slug -> slug follows the name.
        code, res = self._req("PATCH", f"/api/projects/{p['id']}", {"name": "WolfePack - Neon"})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "wolfepack-neon")

        # Rename sending BOTH name and the (unchanged) old default slug.
        code, res = self._req(
            "PATCH", f"/api/projects/{p['id']}", {"name": "WolfePack Core", "slug": "wolfepack-neon"}
        )
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "wolfepack-core")

        # Deduped default-derived slug (auto-N suffix) still regenerates on rename.
        a = self._create_project("Demo App", root_cwd=str(self.repo_bs))
        b = self._create_project("Demo App", root_cwd=str(self.repo_wp))
        self.assertEqual(self._slug_of(a["id"]), "demo-app")
        self.assertEqual(self._slug_of(b["id"]), "demo-app-2")
        code, res = self._req("PATCH", f"/api/projects/{b['id']}", {"name": "Alpha Studio"})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "alpha-studio")

    # --- 2b. Custom slugs survive renames ------------------------------------

    def test_custom_slug_survives_rename_until_blanked(self):
        p = self._create_project("WolfePack", slug="wp-custom", root_cwd=str(self.repo_bs))
        self.assertEqual(self._slug_of(p["id"]), "wp-custom")

        code, res = self._req("PATCH", f"/api/projects/{p['id']}", {"name": "WolfePack v2"})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "wp-custom")

        code, res = self._req(
            "PATCH", f"/api/projects/{p['id']}", {"name": "WolfePack v3", "slug": "wp-custom"}
        )
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "wp-custom")

        # Explicitly blanking the slug regenerates from the name.
        code, res = self._req(
            "PATCH", f"/api/projects/{p['id']}", {"name": "WolfePack v3", "slug": ""}
        )
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "wolfepack-v3")

    # --- 2c. Explicit slug edits: normalization + dedup ----------------------

    def test_explicit_slug_normalization_and_dedup(self):
        p = self._create_project("Handle Proj", root_cwd=str(self.repo_bs))
        pid = p["id"]

        # Leading # stripped, lowercased, underscores preserved.
        code, res = self._req("PATCH", f"/api/projects/{pid}", {"slug": "#My_Custom_Handle"})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "my_custom_handle")

        # Slugify path for values with spaces/punctuation.
        code, res = self._req("PATCH", f"/api/projects/{pid}", {"slug": "#New Handle!!"})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "new-handle")

        # resolve_project_target resolves both plain and #-prefixed slugs.
        for target in ("#new-handle", "new-handle"):
            hit = _bridge.resolve_project_target(target)
            self.assertIsNotNone(hit)
            self.assertEqual(hit["id"], pid)

    def test_explicit_slug_collision_dedupes(self):
        a = self._create_project("Project A", slug="wolfepack", root_cwd=str(self.repo_bs))
        b = self._create_project("Project B", root_cwd=str(self.repo_wp))
        c = self._create_project("Project C", root_cwd=str(self.repo_gm))

        code, res = self._req("PATCH", f"/api/projects/{b['id']}", {"slug": "wolfepack"})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "wolfepack-2")

        code, res = self._req("PATCH", f"/api/projects/{c['id']}", {"slug": "#wolfepack"})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "wolfepack-3")
        self.assertEqual(self._slug_of(a["id"]), "wolfepack", "owner slug must be untouched")

    def test_rename_collision_auto_dedupes(self):
        a = self._create_project("Neon Lab", slug="neon-lab", root_cwd=str(self.repo_bs))
        b = self._create_project("Other Proj", root_cwd=str(self.repo_wp))
        code, res = self._req("PATCH", f"/api/projects/{b['id']}", {"name": "Neon Lab"})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "neon-lab-2")
        self.assertEqual(self._slug_of(a["id"]), "neon-lab")

    def test_64_char_colliding_slug_truncates_cleanly_on_dedup(self):
        max_slug = "a" * 64
        a = self._create_project("Long One", slug=max_slug, root_cwd=str(self.repo_bs))
        b = self._create_project("Long Two", root_cwd=str(self.repo_wp))
        c = self._create_project("Long Three", root_cwd=str(self.repo_gm))

        # Explicit 64-char colliding slug must dedupe within 64 chars (not HTTP 400).
        code, res = self._req("PATCH", f"/api/projects/{b['id']}", {"slug": max_slug})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], ("a" * 62) + "-2")
        self.assertLessEqual(len(res["project"]["slug"]), 64)

        # Long-name rename colliding with the same 64-char base also dedupes cleanly.
        code, res = self._req("PATCH", f"/api/projects/{c['id']}", {"name": "a" * 70})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], ("a" * 62) + "-3")
        self.assertLessEqual(len(res["project"]["slug"]), 64)
        self.assertEqual(self._slug_of(a["id"]), max_slug)

    def test_slug_rename_updates_bridge_target(self):
        p = self._create_project("Mars Base", root_cwd=str(self.repo_bs))
        code, res = self._req("PATCH", f"/api/projects/{p['id']}", {"slug": "#red-planet"})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["project"]["slug"], "red-planet")
        hit = _bridge.resolve_project_target("#red-planet")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["id"], p["id"])
        self.assertIsNone(_bridge.resolve_project_target("#mars-base"), "old slug must stop resolving")


# ---------------------------------------------------------------------------
# 3. Project settings modal UI (static + Playwright E2E)
# ---------------------------------------------------------------------------


class TestProjectSettingsModalUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = INDEX_HTML.read_bytes()
        cls.text = cls.raw.decode("utf-8")
        cls.js = _extract_inline_js(cls.text)

    def test_index_hygiene_and_js_syntax(self) -> None:
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        with tempfile.TemporaryDirectory() as tmpdir:
            out = pathlib.Path(tmpdir) / "seat_slug_inline.js"
            out.write_text(self.js, encoding="utf-8", newline="\n")
            res = subprocess.run([node, "--check", str(out)], capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, "index.html inline JS syntax error:\n" + res.stderr)

    def test_slug_and_lead_thread_markup_and_helpers_present(self) -> None:
        for dom_id in ("pmSlugInput", "pmLeadThreadSelect"):
            self.assertIn(f'id="{dom_id}"', self.text, f"project modal missing #{dom_id}")
        for css_cls in ("pm-slug-wrap", "pm-slug-prefix"):
            self.assertIn(css_cls, self.text, f"missing .{css_cls}")
        for fn in ("populateLeadThreadSelect", "slugifyProjectName", "syncComposerAfterProjectsUpdate"):
            self.assertIn(fn, self.js, f"missing JS helper {fn}")
        self.assertIn("pm-slug-wrap input", self.text, "slug input styling missing")
        self.assertIn("dataset.projectSlug", self.text, "rail tile slug dataset missing")

    def test_slug_prefix_and_auto_option_present(self) -> None:
        self.assertIn("pm-slug-prefix", self.text)
        self.assertIn("(Auto - boot fresh seat on demand)", self.text)


# --- SeatSlug-E2E ---


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestSeatSlugPlaywrightE2E(_HermeticSeatSlugMixin, unittest.TestCase):
    """Live-server E2E: the Edit Project modal slug + lead-seat selector."""

    _pw = None
    _browser = None

    @classmethod
    def setUpClass(cls) -> None:
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._browser is not None:
            cls._browser.close()
        if cls._pw is not None:
            cls._pw.stop()

    def setUp(self) -> None:
        self._setup_hermetic(start_http=False)
        # Two projects so the rail has tiles and the edit target exists.
        self.bs, _ = _projects.create_project(
            {
                "name": "AcmeApp",
                "slug": "acme-app",
                "root_cwd": str(self.repo_bs),
                "lead_alpha_handle": "sara",
            }
        )
        self.wp, _ = _projects.create_project(
            {
                "name": "WolfePack",
                "slug": "wolfepack",
                "root_cwd": str(self.repo_wp),
                "lead_alpha_handle": "sara",
            }
        )
        # A live antigravity session for the same project: patch the agy store
        # (real sessions come from ~/.gemini brain transcripts, not runs_dir).
        self._agy_tid = "antigravity:e2e-agy-conv"
        agy_session = {
            "id": self._agy_tid,
            "source": "antigravity",
            "run_id": None,
            "session_id": "e2e-agy-conv",
            "is_subagent": False,
            "role": "alpha",
            "provider_id": "antigravity",
            "model": "antigravity-pro",
            "resolved_model": "antigravity-pro",
            "label": "Agy WP",
            "display_title": "Agy WP",
            "cwd": str(self.repo_wp),
            "status": "idle",
            "can_reply": False,
            "is_warm": False,
        }
        agy_store = getattr(_server, "_agy_store", None)
        if agy_store is not None and hasattr(agy_store, "list_antigravity_sessions"):
            self._stack.enter_context(
                mock.patch.object(agy_store, "list_antigravity_sessions", lambda *a, **kw: [agy_session])
            )
        # Start HTTP after the patch so /api/sessions includes the agy session.
        self._start_http()

        self._context = self._browser.new_context(viewport={"width": 1440, "height": 900})
        self.page = self._context.new_page()
        self._console_msgs = []
        self._page_errors = []
        self.page.on(
            "console",
            lambda msg: self._console_msgs.append({"type": msg.type, "text": msg.text}),
        )
        self.page.on("pageerror", lambda err: self._page_errors.append(str(err)))

    def tearDown(self) -> None:
        self._drain_ui_errors(self)
        try:
            self._context.close()
        finally:
            self._teardown_hermetic()

    def _drain_ui_errors(self, ctx: unittest.TestCase) -> None:
        console_bad = []
        for entry in self._console_msgs:
            if entry["type"] != "error":
                continue
            text = entry["text"]
            low = text.lower()
            if "favicon" in low or "sw.js" in low or "service_worker" in low:
                continue
            console_bad.append(text)
        page_errs = list(self._page_errors)
        self._console_msgs.clear()
        self._page_errors.clear()
        ctx.assertEqual(page_errs, [], f"uncaught page errors: {page_errs}")
        ctx.assertEqual(console_bad, [], f"console errors: {console_bad}")

    def _goto(self) -> None:
        self.page.goto(self.base_url + "/", wait_until="domcontentloaded")
        self.page.wait_for_selector("#sessionList .session-item, #sessionList > div", timeout=20000)
        self.page.wait_for_selector("#projectRailList .rail-tile", timeout=10000)

    def _api_get(self, path: str):
        return self.page.evaluate(
            "async (p) => { const r = await fetch(p); return await r.json(); }", path
        )

    def _project_by_slug(self, slug: str):
        data = self._api_get("/api/projects")
        for p in data.get("projects", []):
            if p.get("slug") == slug:
                return p
        return None

    def _open_edit_modal(self, project_id: str) -> None:
        self.page.click(f'#projectRailList [data-rail-project="{project_id}"]')
        self.page.wait_for_selector("#projectContextHeader .ctx-name", timeout=10000)
        # The Edit button lives on the project card in the Projects view (Command / Projects).
        self.page.click('#navTabs [data-view="command"]')
        self.page.click('#commandSidebar [data-view="projects"]')
        self.page.wait_for_selector(f'#projectsList [data-proj-edit="{project_id}"]', timeout=10000)
        self.page.click(f'#projectsList [data-proj-edit="{project_id}"]')
        self.page.wait_for_selector("#projectModal.open", timeout=10000)

    def test_edit_modal_seat_select_slug_autoupdate_and_save(self) -> None:
        pid = self.wp["id"]
        alpha_tid = self._seed_harness_session(
            "e2e-alpha", cwd=self.repo_wp, role="alpha", project_id=pid, label="Alpha WP"
        )
        beta_tid = self._seed_harness_session(
            "e2e-beta", cwd=self.repo_wp, role="beta", project_id=pid, label="Beta WP"
        )
        self._seed_harness_session(
            "e2e-arch", cwd=self.repo_wp, role="pup", project_id=pid, archived=True
        )
        self._seed_harness_session(
            "e2e-stopped", cwd=self.repo_wp, role="pup", project_id=pid, status="stopped"
        )
        _write_json(self.config_path, {
            "warm_sessions_enabled": True,
            "archived_ids": ["harness:e2e-arch"],
        })
        # Assign the agy session to the EDITED project so its exclusion from
        # #pmLeadThreadSelect can only come from the antigravity-source rule,
        # not from project scoping.
        _projects.assign_thread_project(self._agy_tid, pid)

        self._goto()
        self._open_edit_modal(pid)

        # Default option first, then alpha before beta; excluded threads absent.
        sel = self.page.locator("#pmLeadThreadSelect")
        self.assertEqual(sel.input_value(), "", "default should be the auto-boot option")
        options = sel.locator("option")
        self.assertEqual(options.nth(0).get_attribute("value"), "")
        values = [options.nth(i).get_attribute("value") for i in range(options.count())]
        self.assertIn(alpha_tid, values)
        self.assertIn(beta_tid, values)
        self.assertLess(values.index(alpha_tid), values.index(beta_tid), "alpha must list before beta")
        for excluded in (self._agy_tid, "harness:e2e-arch", "harness:e2e-stopped"):
            self.assertNotIn(excluded, values, f"{excluded} must not be offered")

        # Name edits auto-update the slug while it is default-derived.
        self.page.fill("#pmNameInput", "Renamed Pack")
        self.assertEqual(self.page.input_value("#pmSlugInput"), "renamed-pack")
        # Manually editing the slug stops auto-update for subsequent name edits.
        self.page.fill("#pmSlugInput", "my-handle")
        self.page.fill("#pmNameInput", "Renamed Again")
        self.assertEqual(self.page.input_value("#pmSlugInput"), "my-handle")

        # Bind the alpha seat, then save with a fresh auto slug.
        self.page.select_option("#pmLeadThreadSelect", alpha_tid)
        self.page.fill("#pmNameInput", "Seat Slug Pack")
        self.page.fill("#pmSlugInput", "seat-slug-pack")
        self.page.click("#saveProjectModalBtn")
        self.page.wait_for_selector("#projectModal.open", state="detached", timeout=10000)

        saved = self._project_by_slug("seat-slug-pack")
        self.assertIsNotNone(saved, "renamed project not persisted under the new slug")
        self.assertEqual(saved["lead_thread_id"], alpha_tid)
        self.assertNotEqual(saved["name"], "WolfePack")
        self.assertEqual(saved["name"], "Seat Slug Pack")

        # Rail tile and composer # autocomplete reflect the new slug without reload.
        tile = self.page.locator(f'#projectRailList [data-rail-project="{pid}"]')
        self.assertEqual(tile.get_attribute("data-project-slug"), "seat-slug-pack")
        self.assertIn("#seat-slug-pack", tile.get_attribute("title") or "")
        # A stale-slug resolve attempt would 404 server-side; the composer
        # popover is client-side, so switch back to Threads and check it lists the new slug.
        self.page.click('#navTabs [data-view="threads"]')
        self.page.locator("#sessionList .session-item").first.click()
        reply = self.page.locator("#replyInput")
        reply.click()
        reply.fill("")
        reply.type("#seat")
        ac = self.page.locator("#composerAutocomplete")
        ac.wait_for(state="visible", timeout=10000)
        self.assertIn("#seat-slug-pack", ac.inner_text())

        # Reopen: saved live seat stays selected across an unrelated description edit.
        self._open_edit_modal(pid)
        self.assertEqual(self.page.locator("#pmLeadThreadSelect").input_value(), alpha_tid)
        self.page.fill("#pmDescInput", "desc touch")
        self.page.click("#saveProjectModalBtn")
        self.page.wait_for_selector("#projectModal.open", state="detached", timeout=10000)
        after = self._project_by_slug("seat-slug-pack")
        self.assertEqual(after["lead_thread_id"], alpha_tid, "unrelated edit must not clear live seat")

        # Saved seat absent from the live session list: modal must synthesize a
        # preserved "(saved)" option and keep it across an unrelated edit.
        ghost_tid = "harness:e2e-missing-seat"
        _projects.update_project(pid, {"lead_thread_id": ghost_tid})
        self._goto()
        self._open_edit_modal(pid)
        self.assertEqual(self.page.locator("#pmLeadThreadSelect").input_value(), ghost_tid)
        ghost_opt_text = self.page.locator(
            f'#pmLeadThreadSelect option[value="{ghost_tid}"]'
        ).inner_text()
        self.assertIn("(saved)", ghost_opt_text)
        self.page.fill("#pmDescInput", "desc touch with offline seat")
        self.page.click("#saveProjectModalBtn")
        self.page.wait_for_selector("#projectModal.open", state="detached", timeout=10000)
        after_ghost = self._project_by_slug("seat-slug-pack")
        self.assertEqual(
            after_ghost["lead_thread_id"],
            ghost_tid,
            "unrelated edit must not clear a saved seat absent from the live list",
        )
        self._drain_ui_errors(self)


if __name__ == "__main__":
    unittest.main()
