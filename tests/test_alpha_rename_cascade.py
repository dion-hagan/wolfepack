#!/usr/bin/env python3
"""wp-4y0.36 test suite: Human-only Alpha rename cascade + Bridge live display names.

100% hermetic: every roster / project / bridge / config path is redirected into a
TemporaryDirectory (shared sandbox + explicit module patches). Zero writes to the
live ~/.claude/ or ~/.wolfepack/ state.

Covers the five deliverables of the Bead:
1. ``council.rename_alpha`` — handle rename with alias preservation (``torin``
   stays resolvable after becoming ``rook``), whole-word ``@old`` peer-mention
   rewrite, built-in refusal, and collision / missing / invalid / no-op rejections.
2. ``council.resolve_alpha_display`` — the canonical handle OR a preserved alias
   resolves to the live display identity (``torin`` -> ``Rook``).
3. ``projects.cascade_alpha_handle_rename`` — ``lead_alpha_handle`` cascade across
   the project.json manifests, the wolfeden-projects.json index, every ``packs[]``
   entry and ``den-lead.json``; fail-fast on an invalid target; case-insensitive
   and ``@``-tolerant matching; no-op when the handle does not change.
4. Bridge display enrichment — write-time stamping, read-time re-resolution of
   historical records (``from_alpha_handle="torin"`` -> ``from_alpha_name="Rook"``)
   and formatters showing "(Rook @torin)".
5. ``POST /api/alphas/<handle>/rename`` over HTTP — Human-only (401
   unauthenticated; 403 ``human_approval_required`` for Alpha/Beta/Pup/Den Lead
   tokens), the full cascade end-to-end, live thread label + custom_titles
   rewrite preserving role suffixes, the 404/400/409 error paths, and a
   name-only rename that skips the cascade.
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

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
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
import server as _server  # noqa: E402

# Peer Sara's prompt exercises the whole-word mention rules: "@torin" and "@TORIN"
# rewrite, while "@torin-ops" / "@torin2" (word-boundary negatives) must survive.
SARA_PROMPT_OLD = "Coordinate with @torin and @TORIN; skip @torin-ops and @torin2."
SARA_PROMPT_NEW = "Coordinate with @rook and @rook; skip @torin-ops and @torin2."

RENAME_PATH = "/api/alphas/torin/rename"


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path: pathlib.Path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


class _RenameCascadeMixin:
    """Isolates roster/projects/bridge/config state in a TemporaryDirectory."""

    def _setup(self, *, start_http=True):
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
        self.den_lead_path = self.root / "den-lead.json"

        # wolfeden.json: a custom title for Torin's Acme seat (suffix must survive).
        _write_json(self.config_path, {
            "warm_sessions_enabled": True,
            "custom_titles": {"harness:torin-acme": "Torin · AcmeApp (custom seat)"},
        })
        # Roster: the custom drift-case Alpha "Torin" (with a pre-existing alias)
        # plus peer "Sara". Built-ins (wolfe/neon/codex) are seeded by council on
        # first load — every assertion targets specific handles, not the roster size.
        _write_json(self.alphas_path, {"alphas": [
            {
                "handle": "torin",
                "name": "Torin",
                "emoji": "",
                "model": "claude-opus",
                "aliases": ["tori"],
                "persona_prompt": "You are Torin, Project Lead of AcmeApp. Ping @sara for help.",
            },
            {
                "handle": "sara",
                "name": "Sara",
                "model": "claude-opus",
                "aliases": ["phantom"],
                "persona_prompt": SARA_PROMPT_OLD,
            },
        ]})
        # Den Lead singleton bound to Torin.
        _write_json(self.den_lead_path, {"alpha_handle": "torin", "thread_id": "harness:torin-den"})

        self.repo_acme = self.root / "repo_acme-app"
        self.repo_acme.mkdir(parents=True, exist_ok=True)
        self.repo_wp = self.root / "repo_wolfepack"
        self.repo_wp.mkdir(parents=True, exist_ok=True)

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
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

        # Projects: AcmeApp is led by Torin (top-level mirror + two Packs);
        # WolfePack is led by Sara and must never be touched by a Torin rename.
        self.acme, _ = _projects.create_project({
            "name": "AcmeApp",
            "slug": "acme-app",
            "root_cwd": str(self.repo_acme),
            "lead_alpha_handle": "torin",
            "primary_pack_id": "pack_torin_main",
            "packs": [
                {
                    "id": "pack_torin_main",
                    "slug": "torin-main",
                    "name": "Torin Main",
                    "lead_alpha_handle": "torin",
                    "lead_thread_id": "harness:torin-acme",
                    "state": "active",
                    "priority": 1,
                },
                {
                    "id": "pack_sara_side",
                    "slug": "sara-side",
                    "name": "Sara Side",
                    "lead_alpha_handle": "sara",
                    "state": "active",
                    "priority": 2,
                },
            ],
        })
        self.wp, _ = _projects.create_project({
            "name": "WolfePack",
            "slug": "wolfepack",
            "root_cwd": str(self.repo_wp),
            "lead_alpha_handle": "sara",
        })

        # Live harness threads: Torin's project-lead seat and the Den Lead seat
        # (both owned by "torin"), plus an unrelated Sara seat that must NOT be
        # touched by a Torin rename.
        self.tid_acme = self._seed_harness_session(
            "torin-acme", cwd=self.repo_acme, role="alpha",
            project_id=self.acme["id"], label="Torin · AcmeApp",
        )
        self.tid_den = self._seed_harness_session(
            "torin-den", cwd=self.repo_wp, role="den_lead", label="Torin · Den Lead",
        )
        self.tid_sara = self._seed_harness_session(
            "sara-wp", cwd=self.repo_wp, role="alpha",
            project_id=self.wp["id"], label="Sara · WolfePack",
        )
        _server._invalidate_sessions_cache()

        self._httpd = None
        self.base_url = ""
        if start_http:
            self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
            port = self._httpd.server_address[1]
            self.base_url = f"http://127.0.0.1:{port}"
            self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
            self._thread.start()

    def _teardown(self):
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
            "session_id": "11111111-1111-4111-8111-111111111111",
            "started_at": "2026-12-18T10:00:00Z",
            "updated_at": "2026-12-18T10:01:00Z",
        }
        if project_id:
            meta["project_id"] = project_id
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        (self.runs_dir / f"{run_id}.events.jsonl").write_text("", encoding="utf-8")
        tid = f"harness:{run_id}"
        if project_id:
            _projects.assign_thread_project(tid, project_id)
        return tid

    def _human_headers(self) -> dict:
        return {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}

    def _roster(self) -> list:
        # council writes a bare list; the initial seed is {"alphas": [...]}. Both shapes
        # are valid on disk depending on whether _load_or_seed_alphas has rewritten it.
        data = _read_json(self.alphas_path)
        return data["alphas"] if isinstance(data, dict) else data

    def _manifest(self, project_id: str) -> dict:
        return _read_json(self.pdir / project_id / "project.json")

    def _index(self) -> dict:
        return _read_json(self.index_path)


# ---------------------------------------------------------------------------
# 1. Council unit tests: rename_alpha + resolve_alpha_display
# ---------------------------------------------------------------------------


class TestRenameUnit(_RenameCascadeMixin, unittest.TestCase):
    def setUp(self):
        self._setup(start_http=False)

    def tearDown(self):
        self._teardown()

    def test_rename_alpha_unit_flow(self):
        # Mixed-case + padded inputs normalize; the old handle is preserved as an
        # alias next to the pre-existing one.
        result = _council.rename_alpha("Torin", new_handle=" Rook ", new_name=" Rook ")
        self.assertEqual(result["old_handle"], "torin")
        self.assertEqual(result["new_handle"], "rook")
        self.assertEqual(result["alpha"]["handle"], "rook")
        self.assertEqual(result["alpha"]["name"], "Rook")
        self.assertEqual(result["alpha"]["aliases"], ["tori", "torin"])
        self.assertEqual(result["updated_peer_prompts"], ["sara"])

        # The roster file on disk carries the new identity + preserved alias.
        roster = self._roster()
        handles = [str(a.get("handle")) for a in roster]
        self.assertIn("rook", handles)
        self.assertNotIn("torin", handles)
        rook = next(a for a in roster if a["handle"] == "rook")
        self.assertEqual(rook["name"], "Rook")
        self.assertIn("torin", rook["aliases"])
        self.assertIn("tori", rook["aliases"])

        # Peer prompt: whole-word @mentions rewritten, boundary negatives intact.
        sara = next(a for a in roster if a["handle"] == "sara")
        self.assertEqual(sara["persona_prompt"], SARA_PROMPT_NEW)

    def test_resolve_alpha_display(self):
        # Before the rename the canonical handle resolves; aliases resolve too.
        d0 = _council.resolve_alpha_display("torin")
        self.assertEqual(d0["handle"], "torin")
        self.assertEqual(d0["display_name"], "Torin")
        d0b = _council.resolve_alpha_display("@TORI")
        self.assertEqual(d0b["handle"], "torin")

        # After the rename the RETIRED handle and alias resolve to the live name.
        _council.rename_alpha("torin", new_handle="rook", new_name="Rook", new_emoji="🦅")
        d1 = _council.resolve_alpha_display("torin")
        self.assertEqual(d1["handle"], "rook")
        self.assertEqual(d1["name"], "Rook")
        self.assertEqual(d1["display_name"], "🦅 Rook")
        self.assertIn("torin", d1["aliases"])
        d2 = _council.resolve_alpha_display("rook")
        self.assertEqual(d2["display_name"], "🦅 Rook")
        d3 = _council.resolve_alpha_display("tori")
        self.assertEqual(d3["handle"], "rook")

        # Unknown handles and empty rosters degrade to an empty record.
        d4 = _council.resolve_alpha_display("nobody-here")
        self.assertEqual(d4["display_name"], "")
        self.assertEqual(d4["aliases"], [])
        d5 = _council.resolve_alpha_display("torin", alphas=[])
        self.assertEqual(d5["display_name"], "")

    def test_rename_alpha_refusals(self):
        # Built-in Alphas are never renamed (the roster seeder would resurrect them).
        for builtin in sorted(_council._BUILTIN_HANDLES):
            with self.assertRaises(ValueError, msg="built-in %s" % builtin):
                _council.rename_alpha(builtin, new_name="X")

        # Missing source Alpha.
        with self.assertRaises(LookupError):
            _council.rename_alpha("ghost", new_name="X")

        # Collision with another Alpha's canonical handle / preserved alias.
        with self.assertRaises(_council.AlphaHandleExistsError):
            _council.rename_alpha("torin", new_handle="sara")
        with self.assertRaises(_council.AlphaHandleExistsError):
            _council.rename_alpha("torin", new_handle="phantom")

        # Invalid target handles.
        for bad in ("Rook!", "1rook", "r", "a" * 33, "ro ok", "ro.ok"):
            with self.assertRaises(ValueError, msg=bad):
                _council.rename_alpha("torin", new_handle=bad)

        # Nothing to change, and an oversized emoji.
        with self.assertRaises(ValueError):
            _council.rename_alpha("torin")
        with self.assertRaises(ValueError):
            _council.rename_alpha("torin", new_handle="   ", new_name=None, new_emoji="")
        with self.assertRaises(ValueError):
            _council.rename_alpha("torin", new_emoji="x" * 17)

        # None of the refusals touched the roster.
        torin = next(a for a in self._roster() if a["handle"] == "torin")
        self.assertEqual(torin["name"], "Torin")
        self.assertEqual(torin["aliases"], ["tori"])
        sara = next(a for a in self._roster() if a["handle"] == "sara")
        self.assertEqual(sara["persona_prompt"], SARA_PROMPT_OLD)

        # A name-only rename keeps the handle, appends no alias, and skips peers.
        r = _council.rename_alpha("sara", new_name="Sarah")
        self.assertEqual(r["old_handle"], "sara")
        self.assertEqual(r["new_handle"], "sara")
        self.assertEqual(r["updated_peer_prompts"], [])
        self.assertEqual(r["alpha"]["handle"], "sara")
        self.assertEqual(r["alpha"]["name"], "Sarah")
        self.assertEqual(r["alpha"]["aliases"], ["phantom"])

    def test_cascade_projects_unit(self):
        # Fail-fast BEFORE any write: an invalid target leaves every file intact.
        with self.assertRaises(ValueError):
            _projects.cascade_alpha_handle_rename("torin", "BAD HANDLE!")
        self.assertEqual(self._manifest(self.acme["id"])["lead_alpha_handle"], "torin")
        with self.assertRaises(ValueError):
            _projects.cascade_alpha_handle_rename("", "rook")

        # Same-handle cascade is a no-op.
        noop = _projects.cascade_alpha_handle_rename("torin", "torin")
        self.assertEqual(
            noop, {"updated_projects": [], "updated_packs": [], "updated_den_lead": False}
        )
        self.assertEqual(self._manifest(self.acme["id"])["lead_alpha_handle"], "torin")

        # The real cascade: case-insensitive + "@"-tolerant old handle.
        res = _projects.cascade_alpha_handle_rename("@TORIN", "rook")
        self.assertEqual(res["updated_projects"], [self.acme["id"]])
        self.assertEqual(
            res["updated_packs"],
            [{"project_id": self.acme["id"], "pack_id": "pack_torin_main"}],
        )
        self.assertTrue(res["updated_den_lead"])

        # Manifest: top-level mirror + primary Pack re-pointed; sibling Pack intact.
        manifest = self._manifest(self.acme["id"])
        self.assertEqual(manifest["lead_alpha_handle"], "rook")
        packs = {p["id"]: p for p in manifest["packs"]}
        self.assertEqual(packs["pack_torin_main"]["lead_alpha_handle"], "rook")
        self.assertEqual(packs["pack_sara_side"]["lead_alpha_handle"], "sara")

        # Index: AcmeApp re-pointed, WolfePack (led by Sara) untouched.
        index = self._index()
        ia = next(p for p in index["projects"] if p["id"] == self.acme["id"])
        iw = next(p for p in index["projects"] if p["id"] == self.wp["id"])
        self.assertEqual(ia["lead_alpha_handle"], "rook")
        self.assertEqual(iw["lead_alpha_handle"], "sara")
        self.assertEqual(self._manifest(self.wp["id"])["lead_alpha_handle"], "sara")

        # Den Lead singleton re-pointed, and the read path agrees.
        self.assertEqual(_read_json(self.den_lead_path)["alpha_handle"], "rook")
        self.assertEqual(_projects.load_den_lead()["alpha_handle"], "rook")
        state = _projects.load_projects_state()
        sa = next(p for p in state["projects"] if p["id"] == self.acme["id"])
        self.assertEqual(sa["lead_alpha_handle"], "rook")

    def test_bridge_display_enrichment(self):
        _council.rename_alpha("torin", new_handle="rook", new_name="Rook")
        roster = _council.list_alphas()

        # Both sides resolve through the roster (canonical OR preserved alias).
        rec = _bridge.enrich_bridge_record_display(
            {"from_alpha_handle": "torin", "to_alpha_handle": "sara", "subject": "s"},
            alphas=roster,
        )
        self.assertEqual(rec["from_alpha_name"], "Rook")
        self.assertEqual(rec["to_alpha_name"], "Sara")

        # The input record is never mutated (deep copy).
        raw = {"from_alpha_handle": "torin"}
        out = _bridge.enrich_bridge_record_display(raw, alphas=roster)
        self.assertNotIn("from_alpha_name", raw)
        self.assertEqual(out["from_alpha_name"], "Rook")

        # Unresolvable handle falls back to the raw handle; absent handle -> "".
        rec2 = _bridge.enrich_bridge_record_display(
            {"from_alpha_handle": "ghost", "to_alpha_handle": ""}, alphas=roster
        )
        self.assertEqual(rec2["from_alpha_name"], "ghost")
        self.assertEqual(rec2["to_alpha_name"], "")

        # Write-time stamping: a memo sent by the retired handle carries "Rook".
        target = _bridge.resolve_project_target("acme-app")
        created = _bridge.create_bridge_message(
            target,
            {"subject": "Historical memo", "body": "Sent by Torin before the rename."},
            mode="inbox",
            from_project_id=self.wp["id"],
            from_project_name="WolfePack",
            from_alpha_handle="torin",
            from_thread_id=self.tid_den,
            to_thread_id=self.tid_acme,
        )
        self.assertEqual(created["from_alpha_handle"], "torin")
        self.assertEqual(created["from_alpha_name"], "Rook")
        # Receiver stamped from the (not-yet-cascaded) project lead, resolved via alias.
        self.assertEqual(created["to_alpha_handle"], "torin")
        self.assertEqual(created["to_alpha_name"], "Rook")

        # Read-time enrichment: list + single fetch + audit log all show "Rook".
        msgs = _bridge.list_inbox(self.acme["id"], status="all")
        memo = next(m for m in msgs if m["subject"] == "Historical memo")
        self.assertEqual(memo["from_alpha_name"], "Rook")
        one = _bridge.get_bridge_message(self.acme["id"], memo["id"])
        self.assertEqual(one["from_alpha_name"], "Rook")
        entries = _bridge.list_bridge_log()
        log_memo = next(e for e in entries if e.get("subject") == "Historical memo")
        self.assertEqual(log_memo["from_alpha_name"], "Rook")

        # Formatters show the live display name next to the historical handle.
        env = _bridge.format_dispatch_envelope(created)
        self.assertIn("(Rook @torin)", env)
        note = _bridge.format_reply_note({
            "id": "brg_x",
            "to_project_name": "AcmeApp",
            "to_alpha_handle": "torin",
            "to_alpha_name": "Rook",
            "subject": "s",
            "status": "replied",
            "reply": None,
        })
        self.assertIn("(Rook @torin)", note)
        # When name and handle match, the classic "(@handle)" form is unchanged.
        plain = _bridge.format_dispatch_envelope({
            "id": "brg_y",
            "from_project_name": "P",
            "from_alpha_handle": "wolfe",
            "from_alpha_name": "Wolfe",
            "to_project_id": "x",
            "kind": "status",
            "priority": "normal",
            "hop_count": 0,
            "subject": "s",
            "body": "b",
            "refs": [],
        })
        self.assertIn("P (@wolfe)", plain)
        self.assertNotIn("(Wolfe @wolfe)", plain)


# ---------------------------------------------------------------------------
# 2. HTTP endpoint tests: POST /api/alphas/<handle>/rename
# ---------------------------------------------------------------------------


class TestRenameHTTP(_RenameCascadeMixin, unittest.TestCase):
    def setUp(self):
        self._setup(start_http=True)
        self.human = self._human_headers()

    def tearDown(self):
        self._teardown()

    def test_human_rename_full_cascade(self):
        code, body = self._req(
            "POST", RENAME_PATH, {"new_handle": "rook", "new_name": "Rook"}, headers=self.human
        )
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["old_handle"], "torin")
        self.assertEqual(body["new_handle"], "rook")
        self.assertEqual(body["alpha"]["handle"], "rook")
        self.assertEqual(body["alpha"]["name"], "Rook")
        self.assertIn("torin", body["alpha"]["aliases"])
        self.assertIn("tori", body["alpha"]["aliases"])
        self.assertEqual(body["updated_peer_prompts"], ["sara"])
        handles = [str(a.get("handle")) for a in body["alphas"]]
        self.assertIn("rook", handles)
        self.assertNotIn("torin", handles)

        # Cascade summary: AcmeApp top-level + primary Pack + Den Lead.
        self.assertEqual(body["cascade"]["updated_projects"], [self.acme["id"]])
        self.assertEqual(
            body["cascade"]["updated_packs"],
            [{"project_id": self.acme["id"], "pack_id": "pack_torin_main"}],
        )
        self.assertTrue(body["cascade"]["updated_den_lead"])

        # Live thread metadata: labels rewritten, suffixes preserved, unrelated
        # Sara seat untouched, meta updated_at untouched (sidebar order stable).
        threads = body["threads_updated"]
        self.assertEqual(set(threads["run_meta"]), {self.tid_acme, self.tid_den})
        self.assertEqual(threads["custom_titles"], [self.tid_acme])
        meta_a = _read_json(self.runs_dir / "torin-acme.meta.json")
        self.assertEqual(meta_a["label"], "Rook · AcmeApp")
        self.assertEqual(meta_a["updated_at"], "2026-12-18T10:01:00Z")
        meta_d = _read_json(self.runs_dir / "torin-den.meta.json")
        self.assertEqual(meta_d["label"], "Rook · Den Lead")
        meta_s = _read_json(self.runs_dir / "sara-wp.meta.json")
        self.assertEqual(meta_s["label"], "Sara · WolfePack")
        cfg = _read_json(self.config_path)
        self.assertEqual(
            cfg["custom_titles"][self.tid_acme], "Rook · AcmeApp (custom seat)"
        )
        self.assertTrue(cfg["warm_sessions_enabled"])

        # Roster file: alias preservation + peer prompt rewrite.
        rook = next(a for a in self._roster() if a["handle"] == "rook")
        self.assertEqual(rook["name"], "Rook")
        self.assertIn("torin", rook["aliases"])
        sara = next(a for a in self._roster() if a["handle"] == "sara")
        self.assertEqual(sara["persona_prompt"], SARA_PROMPT_NEW)

        # Projects: manifest + index + den-lead all re-pointed; WolfePack intact.
        manifest = self._manifest(self.acme["id"])
        self.assertEqual(manifest["lead_alpha_handle"], "rook")
        packs = {p["id"]: p for p in manifest["packs"]}
        self.assertEqual(packs["pack_torin_main"]["lead_alpha_handle"], "rook")
        self.assertEqual(packs["pack_sara_side"]["lead_alpha_handle"], "sara")
        index = self._index()
        ia = next(p for p in index["projects"] if p["id"] == self.acme["id"])
        iw = next(p for p in index["projects"] if p["id"] == self.wp["id"])
        self.assertEqual(ia["lead_alpha_handle"], "rook")
        self.assertEqual(iw["lead_alpha_handle"], "sara")
        self.assertEqual(_read_json(self.den_lead_path)["alpha_handle"], "rook")

    def test_agent_callers_get_403(self):
        # Every agent tier — Alpha, Beta, Pup and Den Lead — is Human-only.
        for tier, handle in (
            ("alpha", "torin"),
            ("beta", ""),
            ("pup", ""),
            ("den_lead", "torin"),
        ):
            with self.subTest(tier=tier):
                hdr = self._auth_header(
                    "harness:agent-%s" % tier, project_id="", tier=tier, alpha_handle=handle
                )
                code, body = self._req(
                    "POST", RENAME_PATH, {"new_name": "Nope"}, headers=hdr
                )
                self.assertEqual(code, 403, (tier, body))
                self.assertEqual(body.get("code"), "human_approval_required")

        # The roster is untouched after the refusals.
        torin = next(a for a in self._roster() if a["handle"] == "torin")
        self.assertEqual(torin["name"], "Torin")
        self.assertEqual(self._manifest(self.acme["id"])["lead_alpha_handle"], "torin")
        self.assertEqual(_read_json(self.den_lead_path)["alpha_handle"], "torin")

    def test_unauthenticated_gets_401(self):
        code, body = self._req("POST", RENAME_PATH, {"new_name": "Nope"})
        self.assertEqual(code, 401, body)
        self.assertEqual(body.get("code"), "human_auth_required")

    def test_duplicate_handle_gets_409(self):
        # Collision with another Alpha's canonical handle.
        code, body = self._req(
            "POST", RENAME_PATH, {"new_handle": "sara"}, headers=self.human
        )
        self.assertEqual(code, 409, body)
        self.assertEqual(body.get("code"), "handle_already_exists")
        # Collision with another Alpha's preserved alias.
        code2, body2 = self._req(
            "POST", RENAME_PATH, {"new_handle": "phantom"}, headers=self.human
        )
        self.assertEqual(code2, 409, body2)
        self.assertEqual(body2.get("code"), "handle_already_exists")

        # Nothing was mutated by the rejected attempts.
        torin = next(a for a in self._roster() if a["handle"] == "torin")
        self.assertEqual(torin["name"], "Torin")
        sara = next(a for a in self._roster() if a["handle"] == "sara")
        self.assertEqual(sara["persona_prompt"], SARA_PROMPT_OLD)
        self.assertEqual(self._manifest(self.acme["id"])["lead_alpha_handle"], "torin")

    def test_missing_source_gets_404(self):
        code, body = self._req(
            "POST", "/api/alphas/ghost/rename", {"new_name": "X"}, headers=self.human
        )
        self.assertEqual(code, 404, body)
        self.assertEqual(body.get("error"), "alpha not found")

    def test_invalid_inputs_get_400(self):
        # No rename fields at all.
        code, body = self._req("POST", RENAME_PATH, {}, headers=self.human)
        self.assertEqual(code, 400, body)
        # Invalid handle characters / shape (council validation).
        code, body = self._req("POST", RENAME_PATH, {"new_handle": "Rook!"}, headers=self.human)
        self.assertEqual(code, 400, body)
        code, body = self._req("POST", RENAME_PATH, {"new_handle": "1rook"}, headers=self.human)
        self.assertEqual(code, 400, body)
        # 25 chars: passes the council regex (<=32) but project bindings cap at 24,
        # and the endpoint refuses BEFORE the roster write so nothing half-applies.
        code, body = self._req(
            "POST", RENAME_PATH, {"new_handle": "r" + "o" * 24}, headers=self.human
        )
        self.assertEqual(code, 400, body)
        self.assertIn("24", body.get("error", ""))
        # Built-in Alpha rename is refused.
        code, body = self._req(
            "POST", "/api/alphas/wolfe/rename", {"new_name": "X"}, headers=self.human
        )
        self.assertEqual(code, 400, body)
        # Malformed JSON body.
        req = urllib.request.Request(
            self.base_url + RENAME_PATH,
            data=b"{oops",
            headers={**self.human, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                code = resp.status
        except urllib.error.HTTPError as exc:
            code = exc.code
        self.assertEqual(code, 400)

        # The roster survived every rejected attempt.
        torin = next(a for a in self._roster() if a["handle"] == "torin")
        self.assertEqual(torin["name"], "Torin")
        wolfe = next(a for a in self._roster() if a["handle"] == "wolfe")
        self.assertNotEqual(wolfe["name"], "X")

    def test_name_only_rename_skips_cascade(self):
        code, body = self._req(
            "POST", RENAME_PATH, {"new_name": "Torin II"}, headers=self.human
        )
        self.assertEqual(code, 200, body)
        self.assertEqual(body["old_handle"], "torin")
        self.assertEqual(body["new_handle"], "torin")
        self.assertEqual(
            body["cascade"],
            {"updated_projects": [], "updated_packs": [], "updated_den_lead": False, "updated_tokens": 0},
        )
        self.assertEqual(body["updated_peer_prompts"], [])

        # Roster: name updated, handle and alias list untouched.
        torin = next(a for a in self._roster() if a["handle"] == "torin")
        self.assertEqual(torin["name"], "Torin II")
        self.assertEqual(torin["aliases"], ["tori"])
        sara = next(a for a in self._roster() if a["handle"] == "sara")
        self.assertEqual(sara["persona_prompt"], SARA_PROMPT_OLD)

        # Thread titles follow the new display name, suffixes preserved.
        meta_a = _read_json(self.runs_dir / "torin-acme.meta.json")
        self.assertEqual(meta_a["label"], "Torin II · AcmeApp")
        meta_d = _read_json(self.runs_dir / "torin-den.meta.json")
        self.assertEqual(meta_d["label"], "Torin II · Den Lead")
        cfg = _read_json(self.config_path)
        self.assertEqual(cfg["custom_titles"][self.tid_acme], "Torin II · AcmeApp (custom seat)")

        # No binding was re-pointed.
        self.assertEqual(self._manifest(self.acme["id"])["lead_alpha_handle"], "torin")
        self.assertEqual(_read_json(self.den_lead_path)["alpha_handle"], "torin")

    def test_bridge_records_resolve_retired_handle(self):
        # A historical memo stamped with the pre-rename handle (written while the
        # roster still says "Torin").
        target = _bridge.resolve_project_target("acme-app")
        _bridge.create_bridge_message(
            target,
            {"subject": "Old memo", "body": "Written while the Alpha was still Torin."},
            mode="inbox",
            from_project_id=self.wp["id"],
            from_project_name="WolfePack",
            from_alpha_handle="torin",
            from_thread_id=self.tid_den,
            to_thread_id=self.tid_acme,
        )
        code, body = self._req(
            "POST", RENAME_PATH, {"new_handle": "rook", "new_name": "Rook"}, headers=self.human
        )
        self.assertEqual(code, 200, body)

        # Read-time enrichment resolves the retired handle to the live name —
        # on the list, the single fetch and the audit log alike.
        msgs = _bridge.list_inbox(self.acme["id"], status="all")
        memo = next(m for m in msgs if m["subject"] == "Old memo")
        self.assertEqual(memo["from_alpha_handle"], "torin")
        self.assertEqual(memo["from_alpha_name"], "Rook")
        self.assertEqual(memo["to_alpha_handle"], "torin")
        self.assertEqual(memo["to_alpha_name"], "Rook")
        one = _bridge.get_bridge_message(self.acme["id"], memo["id"])
        self.assertEqual(one["from_alpha_name"], "Rook")
        entries = _bridge.list_bridge_log()
        log_memo = next(e for e in entries if e.get("subject") == "Old memo")
        self.assertEqual(log_memo["from_alpha_name"], "Rook")
        # The dispatch envelope for a re-delivery shows "(Rook @torin)".
        env = _bridge.format_dispatch_envelope(
            _bridge.enrich_bridge_record_display(memo, _council.list_alphas())
        )
        self.assertIn("(Rook @torin)", env)

    def test_rename_cascades_runtime_tokens_preserving_den_lead_tier(self):
        # MF-1: live Alpha and Den Lead tokens must have alpha_handle rewritten
        # in-place so Den Lead tier re-resolution never fails closed to pup.
        dl_tok = _server._issue_thread_token(
            self.tid_den, project_id="", tier="den_lead", alpha_handle="torin"
        )
        al_tok = _server._issue_thread_token(
            self.tid_acme, project_id=self.acme["id"], tier="alpha", alpha_handle="torin"
        )
        other_tok = _server._issue_thread_token(
            "harness:sara-wp", project_id=self.wp["id"], tier="alpha", alpha_handle="sara"
        )
        code, body = self._req(
            "POST", RENAME_PATH, {"new_handle": "rook", "new_name": "Rook"}, headers=self.human
        )
        self.assertEqual(code, 200, body)
        self.assertGreaterEqual(body["cascade"].get("updated_tokens", 0), 2)
        dl_rec = _server._lookup_thread_token(dl_tok)
        al_rec = _server._lookup_thread_token(al_tok)
        other_rec = _server._lookup_thread_token(other_tok)
        self.assertEqual(dl_rec["alpha_handle"], "rook")
        self.assertEqual(dl_rec["tier"], "den_lead")
        self.assertEqual(al_rec["alpha_handle"], "rook")
        self.assertEqual(other_rec["alpha_handle"], "sara")


if __name__ == "__main__":
    unittest.main(verbosity=2)