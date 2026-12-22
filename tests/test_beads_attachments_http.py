#!/usr/bin/env python3
"""Hermetic HTTP tests for the Bead Attachments & Progression Story routes (wp-ew5.1 Phase 2).

Covers, 100% against a real in-process WolfeDen HTTP server, the fake
cross-platform ``bd`` CLI stub from ``tests/test_beads_store.py`` and the
Phase-1 sidecar store (``beads_attachments.py``):

1. Full CRUD over HTTP: POST inline HTML/SVG/MD + base64 PNG + a workspace
   pointer (and ``snapshot_from_file``), GET ``/attachments`` with kind/stage
   filters, GET ``/content`` verifying raw bytes + ``Content-Type`` +
   ``nosniff``/``no-store`` and ``Content-Security-Policy: sandbox`` on
   HTML/SVG, DELETE removing the manifest entry + snapshot blob while a
   pointer's workspace file is never touched.
2. Auth & security: 401 unauthenticated / invalid token, 403 cross-project
   agent, 403 Pup delete (Pups may post), 403 Den Lead delete (project
   convention), 403/400 path escape and protected-secret (``.env``) refusal,
   demo mode blocking writes while reads stay open, and author resolution from
   the caller token + session table (never from the body).
3. ``dedupe=true`` idempotency (200 ``{"deduped": true}`` on a sha256 hit).
4. Enrichment: ``GET /api/beads/<id>`` returns ``wolfeden.attachments[]``,
   ``wolfeden.attachment_count`` and a chronological ``wolfeden.story[]``
   combining created + started + notes + PR/CI + staged attachments + closed;
   the enriched list and both batch preview paths stamp
   ``wolfeden.attachment_count``.

Hermeticity: the ``tests._isolation`` sandbox is installed at module import;
every temp dir, fake ``bd`` script, project manifest, link store, token file
and task-log dir lives in a ``tempfile.TemporaryDirectory``; module globals
are patched per test and restored; ``WOLFEPACK_*`` env vars are saved and
restored; the network is never touched beyond the loopback test server.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing any wolfeden backend module so module-level
# state paths are redirected away from live ~/.wolfepack, ~/.claude, ~/.gemini.
_isolation.install_test_sandbox()

import beads_attachments as _ba  # noqa: E402
import beads_store as _beads_store  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402

from tests.test_beads_store import _FAKE_BD_TEMPLATE, _fake_bead, _sess  # noqa: E402

ATT_ID_RE = re.compile(r"^att_[0-9a-f]{10}$")
STORY_ID_RE = re.compile(r"^(created|status|note|pr|ci|attachment|closed)-\d{3}$")

# A real 1x1 transparent PNG, plus the text payloads the routes must sniff/serve.
PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
PNG_BYTES = base64.b64decode(PNG_B64)
HTML_TEXT = (
    "<!doctype html><html><body><h1>Mockup</h1>"
    "<script>window.stolen = 1;</script></body></html>"
)
SVG_TEXT = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>'
MD_TEXT = "# Review report\n\nTwo reviewers signed off.\n"


class _FakePrMonitor:
    """In-test stand-in for the module-level PR monitor singleton."""

    def __init__(self):
        self.bindings = []

    def list_bindings(self, *, active_only=False):
        out = [dict(b) for b in self.bindings]
        if active_only:
            out = [b for b in out if b.get("active")]
        return out


class _FakeApprovals:
    """Empty approvals registry so the cockpit never reads live state."""

    def list_for_project(self, project_id):
        return []

    def list_all(self, *, project_id=None):
        return []


class _AttachmentsHttpHarness(unittest.TestCase):
    """Shared scaffolding: temp dirs, fake bd, patched module state, HTTP server."""

    ENV_KEYS = (
        "WOLFEPACK_BD_BIN",
        "WOLFEPACK_PROJECTS_DIR",
        "WOLFEPACK_DEN_LEAD_PATH",
        "WOLFEPACK_PR_BINDINGS_FILE",
        "WOLFEPACK_RUNTIME_TOKENS_PATH",
        "WOLFEPACK_TASKS_LOG_DIR",
        "FAKE_BD_MODE",
    )

    def setUp(self):
        self._saved_env = {key: os.environ.get(key) for key in self.ENV_KEYS}
        tmp = tempfile.TemporaryDirectory(prefix="beads-attach-http-")
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()

        # Two project repos plus a directory that is inside no fence.
        self.repo_a = self._mkrepo("repo-a")
        self.repo_b = self._mkrepo("repo-b")
        self.elsewhere = self.tmp / "elsewhere"
        self.elsewhere.mkdir()

        # Fake cross-platform bd CLI (a .py target runs under sys.executable).
        self.bd_db_path = self.tmp / "fake-bd-db.json"
        self.bd_script = self.tmp / "fake_bd.py"
        self.bd_script.write_text(
            _FAKE_BD_TEMPLATE.replace("__DB_PATH__", json.dumps(str(self.bd_db_path))),
            encoding="utf-8",
            newline="\n",
        )

        projects_dir = self.tmp / "projects"
        projects_dir.mkdir()
        task_logs = self.tmp / "task-logs"
        task_logs.mkdir()
        os.environ["WOLFEPACK_BD_BIN"] = str(self.bd_script)
        os.environ.pop("FAKE_BD_MODE", None)
        os.environ["WOLFEPACK_PROJECTS_DIR"] = str(projects_dir)
        os.environ["WOLFEPACK_DEN_LEAD_PATH"] = str(projects_dir / "den-lead.json")
        os.environ["WOLFEPACK_PR_BINDINGS_FILE"] = str(self.tmp / "absent-bindings.json")
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_TASKS_LOG_DIR"] = str(task_logs)
        self.addCleanup(self._restore_env)

        # Module-level state: storage paths, demo mode, session/PR/approval sources.
        self._patchers = []

        def _patch(target, attr, **kwargs):
            patcher = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(patcher)
            return patcher.start()

        _patch(_server, "WOLFEDEN_CONFIG_PATH", new=self.tmp / "wolfeden.json")
        _patch(_server, "RUNTIME_TOKENS_PATH", new=self.tmp / "runtime-tokens-global.json")
        _patch(_server, "WOLFEDEN_TASKS_PATH", new=self.tmp / "tasks.json")
        _patch(_server, "DEMO_MODE", new=False)
        _patch(_projects, "PROJECTS_PATH", new=projects_dir / "projects.json")
        _patch(_projects, "PROJECTS_DIR", new=projects_dir)
        _patch(_projects, "DEN_LEAD_PATH", new=projects_dir / "den-lead.json")
        _patch(_server, "_compute_spend_guard", return_value={})
        _patch(_server, "_APPROVALS", new=_FakeApprovals())
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)
        self._sessions_mock = _patch(_server, "_list_sessions", return_value=[])
        self.pr_fake = _FakePrMonitor()
        _patch(_server, "_get_pr_monitor", return_value=self.pr_fake)

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _server._RECENT_LAUNCH_TS[:] = []

        self.proj_a = self._mk_project("Repo A", "repo-a", self.repo_a)
        self.proj_b = self._mk_project("Repo B", "repo-b", self.repo_b)
        self.pid_a = self._pid(self.proj_a)
        self.pid_b = self._pid(self.proj_b)

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()
        self.addCleanup(self._teardown_harness)

    # -- teardown ----------------------------------------------------------------

    def _teardown_harness(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        self._server_thread.join(timeout=5)
        for patcher in reversed(self._patchers):
            try:
                patcher.stop()
            except Exception:
                pass
        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- helpers -----------------------------------------------------------------

    def _mkrepo(self, name):
        repo = self.tmp / name
        (repo / ".git").mkdir(parents=True)
        return repo

    def _mk_project(self, name, slug, root_cwd, **extra):
        payload = {"name": name, "slug": slug, "root_cwd": str(root_cwd)}
        payload.update(extra)
        project, _state = _projects.create_project(payload)
        return project

    def _pid(self, project):
        return str(project["id"])

    def _q(self, **params):
        return urllib.parse.urlencode({k: str(v) for k, v in params.items() if v is not None})

    def _req_full(self, method, path, body=None, headers=None):
        """Request returning ``(status, lowercase-header-dict, raw-bytes, parsed-json)``."""
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=20)
        try:
            if headers is None:
                hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
            else:
                hdrs = dict(headers)
            data = None
            if body is not None:
                data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
                hdrs["Content-Length"] = str(len(data))
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            resp_headers = {str(k).lower(): str(v) for k, v in resp.getheaders()}
        finally:
            conn.close()
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = None
        return status, resp_headers, raw, parsed

    def _req(self, method, path, body=None, headers=None):
        status, _headers, raw, parsed = self._req_full(method, path, body=body, headers=headers)
        if parsed is None and raw:
            parsed = {"_raw": raw.decode("utf-8", "replace")}
        return status, parsed

    def _token(self, thread_id, *, project_id=None, tier=None, alpha_handle=None):
        return _server._issue_thread_token(
            thread_id, project_id=project_id, tier=tier, alpha_handle=alpha_handle
        )

    def _auth(self, token):
        return {"Authorization": "Bearer " + str(token)}

    def _seed_beads(self, rows):
        self.bd_db_path.write_text(
            json.dumps(list(rows), indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        for repo in (self.repo_a, self.repo_b):
            try:
                _beads_store.invalidate_beads_cache(str(repo))
            except Exception:
                pass

    def _set_sessions(self, sessions):
        self._sessions_mock.return_value = [dict(s) for s in sessions]

    def _post_attachment(self, bead_id, payload, *, headers=None):
        body = dict(payload)
        body.setdefault("project_id", self.pid_a)
        return self._req("POST", f"/api/beads/{bead_id}/attachments", body, headers=headers)

    def _store(self):
        return _ba.get_store()

    def _blob_dir(self, bead_id):
        return self._store().blob_dir(self.pid_a, bead_id)


class TestAttachmentsCrud(_AttachmentsHttpHarness):
    def test_post_inline_html_snapshot_and_content_stream(self):
        html_bytes = HTML_TEXT.encode("utf-8")
        status, body = self._post_attachment("bd-0001", {
            "title": "Layout mockup",
            "kind": "mockup",
            "stage": "design",
            "summary": "First pass at the board layout",
            "content": HTML_TEXT,
        })
        self.assertEqual(status, 201, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["created"])
        att = body["attachment"]
        self.assertRegex(att["id"], ATT_ID_RE)
        self.assertEqual(att["bead_id"], "bd-0001")
        self.assertEqual(att["project_id"], self.pid_a)
        self.assertEqual(att["kind"], "mockup")
        self.assertEqual(att["stage"], "design")
        self.assertEqual(att["mime_type"], "text/html")  # sniffed from the doctype
        self.assertEqual(att["storage_mode"], "snapshot")
        self.assertIsNone(att["file_path"])
        self.assertTrue(str(att["snapshot_relpath"]).endswith(".html"))
        self.assertEqual(att["sha256"], hashlib.sha256(html_bytes).hexdigest())
        self.assertEqual(att["size_bytes"], len(html_bytes))
        # The Phase-1 store normalizes an empty author thread_id to None.
        self.assertEqual(att["author"], {
            "kind": "human", "handle": "human", "display_name": "Human", "thread_id": None,
        })
        self.assertEqual(att["source"], {"origin": "upload", "thread_id": None, "card_id": None})
        self.assertTrue(att["created_at"])

        # The sidecar lives inside the temp sandbox, never in live home state.
        manifest = self._store().manifest_path(self.pid_a)
        self.assertTrue(str(manifest).startswith(str(self.tmp)))
        self.assertTrue(manifest.is_file())

        # List: exactly the one record, with the route envelope the UI expects.
        status, listing = self._req(
            "GET", f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a)
        )
        self.assertEqual(status, 200, listing)
        self.assertTrue(listing["ok"])
        self.assertEqual(listing["bead_id"], "bd-0001")
        self.assertEqual(listing["project_id"], self.pid_a)
        self.assertEqual([a["id"] for a in listing["attachments"]], [att["id"]])

        # Content: raw bytes, correct type, nosniff + no-store + CSP sandbox.
        status, hdrs, raw, _parsed = self._req_full(
            "GET",
            f"/api/beads/bd-0001/attachments/{att['id']}/content?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw, html_bytes)
        self.assertEqual(hdrs.get("content-type"), "text/html")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        self.assertEqual(hdrs.get("content-security-policy"), "sandbox")

    def test_post_base64_png_roundtrip_without_csp(self):
        status, body = self._post_attachment("bd-0002", {
            "title": "Board screenshot",
            "kind": "screenshot",
            "stage": "verification",
            "content_base64": PNG_B64,
        })
        self.assertEqual(status, 201, body)
        att = body["attachment"]
        self.assertEqual(att["mime_type"], "image/png")
        self.assertEqual(att["size_bytes"], len(PNG_BYTES))
        self.assertEqual(att["sha256"], hashlib.sha256(PNG_BYTES).hexdigest())
        status, hdrs, raw, _parsed = self._req_full(
            "GET",
            f"/api/beads/bd-0002/attachments/{att['id']}/content?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw, PNG_BYTES)
        self.assertEqual(hdrs.get("content-type"), "image/png")
        # Binary images cannot script the origin: no sandbox header required.
        self.assertNotIn("content-security-policy", hdrs)

    def test_post_over_1mb_base64_uses_the_raised_route_limit(self):
        # 2 MB of binary behind the PNG magic: over the generic 1 MB POST cap,
        # under the attachments route's raised limit.
        big = PNG_BYTES + os.urandom(2_000_000)
        status, body = self._post_attachment("bd-0003", {
            "title": "Bulk capture",
            "kind": "other",
            "content_base64": base64.b64encode(big).decode("ascii"),
        })
        self.assertEqual(status, 201, body)
        self.assertEqual(body["attachment"]["size_bytes"], len(big))
        status, _hdrs, raw, _parsed = self._req_full(
            "GET",
            f"/api/beads/bd-0003/attachments/{body['attachment']['id']}/content?"
            + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw, big)

    def test_post_svg_gets_csp_sandbox_and_markdown_keeps_its_mime(self):
        status, body = self._post_attachment("bd-0004", {
            "title": "Icon sketch",
            "kind": "design",
            "stage": "design",
            "content": SVG_TEXT,
        })
        self.assertEqual(status, 201, body)
        svg_att = body["attachment"]
        self.assertEqual(svg_att["mime_type"], "image/svg+xml")
        status, hdrs, raw, _parsed = self._req_full(
            "GET",
            f"/api/beads/bd-0004/attachments/{svg_att['id']}/content?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw, SVG_TEXT.encode("utf-8"))
        self.assertEqual(hdrs.get("content-type"), "image/svg+xml")
        self.assertEqual(hdrs.get("content-security-policy"), "sandbox")

        status, body = self._post_attachment("bd-0004", {
            "title": "Review report",
            "kind": "report",
            "stage": "review",
            "mime_type": "text/markdown",
            "content": MD_TEXT,
        })
        self.assertEqual(status, 201, body)
        md_att = body["attachment"]
        self.assertEqual(md_att["mime_type"], "text/markdown")
        status, hdrs, raw, _parsed = self._req_full(
            "GET",
            f"/api/beads/bd-0004/attachments/{md_att['id']}/content?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw, MD_TEXT.encode("utf-8"))
        self.assertEqual(hdrs.get("content-type"), "text/markdown")
        self.assertNotIn("content-security-policy", hdrs)

    def test_list_filters_by_kind_and_stage(self):
        status, body = self._req(
            "GET", f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a)
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["attachments"], [], "an untouched bead lists no attachments")

        seeds = [
            {"title": "Layout mockup", "kind": "mockup", "stage": "design", "content": HTML_TEXT},
            {"title": "Review report", "kind": "report", "stage": "review", "content": MD_TEXT},
            {"title": "Board shot", "kind": "screenshot", "stage": "verification", "content_base64": PNG_B64},
        ]
        posted = {}
        for seed in seeds:
            status, body = self._post_attachment("bd-0001", seed)
            self.assertEqual(status, 201, body)
            posted[seed["kind"]] = body["attachment"]["id"]

        def ids_of(**params):
            status, body = self._req(
                "GET",
                f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a, **params),
            )
            self.assertEqual(status, 200, body)
            return {a["id"] for a in body["attachments"]}

        self.assertEqual(ids_of(kind="mockup"), {posted["mockup"]})
        self.assertEqual(ids_of(stage="review"), {posted["report"]})
        self.assertEqual(ids_of(kind="report", stage="review"), {posted["report"]})
        self.assertEqual(ids_of(kind="mockup", stage="review"), set())
        self.assertEqual(ids_of(), set(posted.values()))
        # An unknown filter value is a 400, never a silent empty list.
        status, body = self._req(
            "GET",
            f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a, kind="bogus"),
        )
        self.assertEqual(status, 400, body)
        status, body = self._req(
            "GET",
            f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a, stage="bogus"),
        )
        self.assertEqual(status, 400, body)

    def test_unknown_subshape_and_content_404(self):
        # /attachments/<att_id> without /content is not our shape: the server's
        # generic 404 answers (the delegation must fall through, not 500).
        status, body = self._req("GET", "/api/beads/bd-0001/attachments/att_0000000001?" + self._q(project_id=self.pid_a))
        self.assertEqual(status, 404)
        self.assertEqual(body.get("error"), "not found")
        # A well-formed content URL for a missing attachment is a store 404.
        status, body = self._req(
            "GET",
            f"/api/beads/bd-0001/attachments/att_0000000000/content?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 404, body)
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "attachment_not_found")

    def test_post_workspace_pointer_content_and_delete_safety(self):
        (self.repo_a / "docs").mkdir()
        report = self.repo_a / "docs" / "report.md"
        report.write_text(MD_TEXT, encoding="utf-8", newline="\n")

        status, body = self._post_attachment("bd-0001", {
            "title": "Review report",
            "kind": "report",
            "stage": "review",
            "file_path": "docs/report.md",
        })
        self.assertEqual(status, 201, body)
        att = body["attachment"]
        self.assertEqual(att["storage_mode"], "pointer")
        self.assertEqual(att["file_path"], "docs/report.md")
        self.assertIsNone(att["snapshot_relpath"])
        self.assertEqual(att["mime_type"], "text/markdown")

        status, hdrs, raw, _parsed = self._req_full(
            "GET",
            f"/api/beads/bd-0001/attachments/{att['id']}/content?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw, MD_TEXT.encode("utf-8"))
        self.assertEqual(hdrs.get("content-type"), "text/markdown")

        # DELETE drops the manifest entry but NEVER the workspace file.
        status, body = self._req(
            "DELETE",
            f"/api/beads/bd-0001/attachments/{att['id']}?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["deleted"])
        self.assertTrue(report.is_file(), "deleting a pointer must not touch the workspace file")
        status, body = self._req(
            "GET", f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a)
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["attachments"], [])
        status, body = self._req(
            "GET",
            f"/api/beads/bd-0001/attachments/{att['id']}/content?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 404, body)

    def test_post_snapshot_from_file_survives_source_removal(self):
        (self.repo_a / "docs").mkdir()
        notes = self.repo_a / "docs" / "notes.md"
        notes.write_text(MD_TEXT, encoding="utf-8", newline="\n")
        status, body = self._post_attachment("bd-0002", {
            "title": "Snapshot notes",
            "kind": "doc",
            "file_path": "docs/notes.md",
            "snapshot_from_file": True,
        })
        self.assertEqual(status, 201, body)
        att = body["attachment"]
        self.assertEqual(att["storage_mode"], "snapshot")
        self.assertIsNone(att["file_path"])
        blob = self._blob_dir("bd-0002") / str(att["snapshot_relpath"])
        self.assertTrue(blob.is_file())

        notes.unlink()  # the worktree file goes away; the snapshot must not
        status, _hdrs, raw, _parsed = self._req_full(
            "GET",
            f"/api/beads/bd-0002/attachments/{att['id']}/content?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 200)
        self.assertEqual(raw, MD_TEXT.encode("utf-8"))

        status, body = self._req(
            "DELETE",
            f"/api/beads/bd-0002/attachments/{att['id']}?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 200, body)
        self.assertFalse(blob.exists())

    def test_delete_snapshot_removes_blob_and_entry(self):
        status, body = self._post_attachment("bd-0001", {
            "title": "Layout mockup", "kind": "mockup", "stage": "design", "content": HTML_TEXT,
        })
        self.assertEqual(status, 201, body)
        att = body["attachment"]
        blob = self._blob_dir("bd-0001") / str(att["snapshot_relpath"])
        self.assertTrue(blob.is_file())

        status, body = self._req(
            "DELETE",
            f"/api/beads/bd-0001/attachments/{att['id']}?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {"ok": True, "deleted": True})
        self.assertFalse(blob.exists())
        status, body = self._req(
            "GET", f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a)
        )
        self.assertEqual(body["attachments"], [])
        # A second delete is a clean 404.
        status, body = self._req(
            "DELETE",
            f"/api/beads/bd-0001/attachments/{att['id']}?" + self._q(project_id=self.pid_a),
        )
        self.assertEqual(status, 404, body)
        self.assertEqual(body["code"], "attachment_not_found")

    def test_post_validation_errors(self):
        cases = [
            # (path bead id, payload, expected code)
            ("bd-0001", {"title": "no payload at all"}, "invalid_attachment"),
            ("bd-0001", {"title": "both", "content": "a", "file_path": "docs/report.md"}, "invalid_attachment"),
            ("bd-0001", {"title": "bad kind", "kind": "bogus", "content": "a"}, "invalid_attachment"),
            ("bd-0001", {"title": "bad stage", "stage": "bogus", "content": "a"}, "invalid_attachment"),
            ("bd-0001", {"title": "bad b64", "content_base64": "!!!not-base64!!!"}, "invalid_attachment"),
            ("bad@id", {"title": "bad bead id", "content": "a"}, "invalid_attachment"),
        ]
        for bead_id, payload, expected_code in cases:
            body = dict(payload)
            body.setdefault("project_id", self.pid_a)
            status, resp = self._req("POST", f"/api/beads/{bead_id}/attachments", body)
            self.assertEqual(status, 400, (bead_id, payload, resp))
            self.assertFalse(resp["ok"])
            self.assertEqual(resp.get("code"), expected_code, (bead_id, payload, resp))
        # A missing project_id is refused by the beads fence itself, whose 4xx
        # shape is {"error", "code"} with no "ok" key — same as every beads route.
        status, resp = self._req(
            "POST", "/api/beads/bd-0001/attachments", {"title": "no project", "content": "a"}
        )
        self.assertEqual(status, 400, resp)
        self.assertEqual(resp.get("code"), "missing_project_id", resp)
        self.assertIn("error", resp)

    def test_dedupe_true_is_idempotent(self):
        payload = {"title": "Same bytes", "kind": "doc", "content": MD_TEXT, "dedupe": True}
        status, first = self._post_attachment("bd-0001", payload)
        self.assertEqual(status, 201, first)
        self.assertTrue(first["created"])
        status, second = self._post_attachment("bd-0001", payload)
        self.assertEqual(status, 200, second)
        self.assertFalse(second["created"])
        self.assertTrue(second["deduped"])
        self.assertEqual(second["attachment"]["id"], first["attachment"]["id"])
        # Without dedupe the same bytes become a second record.
        status, third = self._post_attachment("bd-0001", {k: v for k, v in payload.items() if k != "dedupe"})
        self.assertEqual(status, 201, third)
        self.assertNotEqual(third["attachment"]["id"], first["attachment"]["id"])
        status, listing = self._req(
            "GET", f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a)
        )
        self.assertEqual(len(listing["attachments"]), 2)


class TestAttachmentsAuthAndSecurity(_AttachmentsHttpHarness):
    def test_unauthenticated_requests_are_401(self):
        status, body = self._post_attachment("bd-0001", {
            "title": "Seeded by the human", "kind": "doc", "content": MD_TEXT,
        })
        self.assertEqual(status, 201, body)
        att_id = body["attachment"]["id"]

        status, body = self._req(
            "GET", f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a), headers={}
        )
        self.assertEqual(status, 401, body)
        self.assertEqual(body.get("code"), "human_auth_required")

        status, body = self._req(
            "GET",
            f"/api/beads/bd-0001/attachments/{att_id}/content?" + self._q(project_id=self.pid_a),
            headers={},
        )
        self.assertEqual(status, 401, body)

        status, body = self._req(
            "POST", "/api/beads/bd-0001/attachments",
            {"project_id": self.pid_a, "title": "x", "content": "a"}, headers={},
        )
        self.assertEqual(status, 401, body)

        status, body = self._req(
            "DELETE",
            f"/api/beads/bd-0001/attachments/{att_id}?" + self._q(project_id=self.pid_a),
            headers={},
        )
        self.assertEqual(status, 401, body)

    def test_invalid_thread_token_is_401(self):
        status, body = self._req(
            "GET",
            f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a),
            headers={"Authorization": "Bearer deadbeef" * 8},
        )
        self.assertEqual(status, 401, body)
        self.assertEqual(body.get("code"), "invalid_thread_token")

    def test_cross_project_agent_is_403(self):
        token_a = self._token("harness:beta-a", project_id=self.pid_a, tier="beta")
        # The agent's own project stays readable without an explicit project_id.
        status, body = self._req(
            "GET", "/api/beads/bd-0001/attachments", headers=self._auth(token_a)
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["project_id"], self.pid_a)
        # Asking for another project is refused on both read and write.
        status, body = self._req(
            "GET",
            f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_b),
            headers=self._auth(token_a),
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")
        status, body = self._req(
            "POST", "/api/beads/bd-0001/attachments",
            {"project_id": self.pid_b, "title": "sneaky", "content": "a"},
            headers=self._auth(token_a),
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

    def test_pup_may_post_but_not_delete(self):
        token_pup = self._token("harness:pup-x", project_id=self.pid_a, tier="pup")
        status, body = self._req(
            "POST", "/api/beads/bd-0001/attachments",
            {"project_id": self.pid_a, "title": "Pup capture", "kind": "screenshot", "content_base64": PNG_B64},
            headers=self._auth(token_pup),
        )
        self.assertEqual(status, 201, body)
        att = body["attachment"]
        self.assertEqual(att["author"]["kind"], "agent")
        self.assertEqual(att["author"]["thread_id"], "harness:pup-x")
        status, body = self._req(
            "DELETE",
            f"/api/beads/bd-0001/attachments/{att['id']}?" + self._q(project_id=self.pid_a),
            headers=self._auth(token_pup),
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "pup_forbidden")

    def test_den_lead_is_read_only_like_every_beads_mutation(self):
        # Project convention: the beads fence (mutate=True) refuses Den Lead on
        # every mutation; attachment deletes follow it rather than inventing an
        # exception. Reads stay open. The Den Lead seat is registered in the
        # den-lead file and its token carries no project scope (read-all).
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": "harness:den-lead"})
        token_dl = self._token("harness:den-lead", project_id="", tier="den_lead",
                               alpha_handle="sara")
        status, body = self._req(
            "GET", f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a),
            headers=self._auth(token_dl),
        )
        self.assertEqual(status, 200, body)
        status, body = self._req(
            "DELETE",
            f"/api/beads/bd-0001/attachments/att_0000000001?" + self._q(project_id=self.pid_a),
            headers=self._auth(token_dl),
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "den_lead_read_only")

    def test_beta_agent_may_delete(self):
        token_beta = self._token("harness:beta-a", project_id=self.pid_a, tier="beta")
        status, body = self._post_attachment("bd-0001", {
            "title": "Human file", "kind": "doc", "content": MD_TEXT,
        })
        self.assertEqual(status, 201, body)
        att_id = body["attachment"]["id"]
        status, body = self._req(
            "DELETE",
            f"/api/beads/bd-0001/attachments/{att_id}?" + self._q(project_id=self.pid_a),
            headers=self._auth(token_beta),
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["deleted"])

    def test_demo_mode_blocks_writes_but_not_reads(self):
        status, body = self._post_attachment("bd-0001", {
            "title": "Pre-demo file", "kind": "doc", "content": MD_TEXT,
        })
        self.assertEqual(status, 201, body)
        att_id = body["attachment"]["id"]
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, body = self._req(
                "POST", "/api/beads/bd-0001/attachments",
                {"project_id": self.pid_a, "title": "demo", "content": "a"},
            )
            self.assertEqual(status, 403, body)
            self.assertEqual(body.get("code"), "demo_mode")
            status, body = self._req(
                "DELETE",
                f"/api/beads/bd-0001/attachments/{att_id}?" + self._q(project_id=self.pid_a),
            )
            self.assertEqual(status, 403, body)
            self.assertEqual(body.get("code"), "demo_mode")
            status, body = self._req(
                "GET", f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a)
            )
            self.assertEqual(status, 200, body)

    def test_path_escape_and_secret_files_are_refused(self):
        (self.repo_a / "docs").mkdir()
        (self.repo_a / ".env").write_text("SECRET=hunter2\n", encoding="utf-8", newline="\n")
        outside = self.elsewhere / "secret.txt"
        outside.write_text("leaked\n", encoding="utf-8", newline="\n")

        # '..' traversal is a validation refusal (400) ...
        status, body = self._post_attachment("bd-0001", {
            "title": "traversal", "file_path": "docs/../../elsewhere/secret.txt",
        })
        self.assertEqual(status, 400, body)
        # ... while an absolute path outside the fence and a protected secret
        # name are fence refusals (403).
        status, body = self._post_attachment("bd-0001", {
            "title": "absolute escape", "file_path": str(outside),
        })
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "fence_denied")
        status, body = self._post_attachment("bd-0001", {
            "title": "secret grab", "file_path": ".env",
        })
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "fence_denied")
        # A missing workspace file is a 400, and nothing was recorded.
        status, body = self._post_attachment("bd-0001", {
            "title": "missing", "file_path": "docs/nope.md",
        })
        self.assertEqual(status, 400, body)
        status, listing = self._req(
            "GET", f"/api/beads/bd-0001/attachments?" + self._q(project_id=self.pid_a)
        )
        self.assertEqual(listing["attachments"], [])

    def test_agent_author_comes_from_token_and_session_table(self):
        token_wolf = self._token(
            "harness:alpha-w", project_id=self.pid_a, tier="alpha", alpha_handle="wolf"
        )
        self._set_sessions([
            _sess("harness:alpha-w", role="alpha", status="running", project_id=self.pid_a,
                  display_title="Wolfe"),
        ])
        status, body = self._req(
            "POST", "/api/beads/bd-0001/attachments",
            {"project_id": self.pid_a, "title": "Alpha file", "content": MD_TEXT,
             "author": {"kind": "human", "handle": "spoofed"}},
            headers=self._auth(token_wolf),
        )
        self.assertEqual(status, 201, body)
        author = body["attachment"]["author"]
        self.assertEqual(author, {
            "kind": "agent", "handle": "wolf", "display_name": "Wolfe",
            "thread_id": "harness:alpha-w",
        }, "the body's author claim must never override the caller")


class TestAttachmentsEnrichment(_AttachmentsHttpHarness):
    def _seed_story_bead(self):
        self._seed_beads([
            _fake_bead(
                "bd-0001",
                status="closed",
                created_at="2026-12-20T09:00:00Z",
                started_at="2026-12-20T09:30:00Z",
                updated_at="2026-12-20T09:30:00Z",
                closed_at="2026-12-21T16:00:00Z",
                closed_reason="merged and verified",
                notes=["Scoped the sidecar layout."],
                comments=[{
                    "text": "Design mockup approved in review.",
                    "created_at": "2026-12-20T11:00:00Z",
                    "author": {"kind": "human", "handle": "dion", "display_name": "Dion"},
                }],
            ),
        ])
        self._set_sessions([
            _sess("harness:pup-x", role="pup", status="running", project_id=self.pid_a),
        ])

    def _link_pr(self):
        self.pr_fake.bindings = [{
            "thread_id": "harness:pup-x", "repo": "o/r", "pr_number": 42,
            "url": "https://github.com/o/r/pull/42", "head_ref": "rowan/attach",
            "ci_state": "PASS", "active": True, "failing_checks": [],
        }]
        status, body = self._req("POST", "/api/beads/bd-0001/links", {
            "project_id": self.pid_a, "thread_id": "harness:pup-x", "role": "pup",
        })
        self.assertEqual(status, 200, body)
        status, body = self._req("POST", "/api/beads/bd-0001/links", {
            "project_id": self.pid_a, "pr_number": 42, "pr_url": "https://github.com/o/r/pull/42",
            "branch": "rowan/attach", "pr_repo": "o/r", "ci_status": "pending",
        })
        self.assertEqual(status, 200, body)

    def test_single_bead_story_is_chronological_and_complete(self):
        self._seed_story_bead()
        self._link_pr()
        mockup = self._post_attachment("bd-0001", {
            "title": "Layout mockup", "kind": "mockup", "stage": "design", "content": SVG_TEXT,
        })[1]["attachment"]
        report = self._post_attachment("bd-0001", {
            "title": "Review report", "kind": "report", "stage": "review", "content": MD_TEXT,
        })[1]["attachment"]

        status, body = self._req("GET", "/api/beads/bd-0001?" + self._q(project_id=self.pid_a))
        self.assertEqual(status, 200, body)
        we = body["bead"]["wolfeden"]
        self.assertEqual(we["attachment_count"], 2)
        self.assertEqual({a["id"] for a in we["attachments"]}, {mockup["id"], report["id"]})

        story = we["story"]
        timestamps = [item["ts"] for item in story]
        self.assertEqual(timestamps, sorted(timestamps), "story must stay chronological")
        by_type: dict[str, list] = {}
        for item in story:
            self.assertRegex(item["id"], STORY_ID_RE)
            by_type.setdefault(item["event_type"], []).append(item)

        # created + started + 2 notes + PR opened + CI + 2 attachments + closed = 9.
        self.assertEqual([i["ts"] for i in by_type["created"]], ["2026-12-20T09:00:00Z"])
        self.assertEqual(by_type["created"][0]["stage"], "scoping")
        self.assertEqual([i["ts"] for i in by_type["status"]], ["2026-12-20T09:30:00Z"])
        notes = by_type["note"]
        self.assertEqual([i["ts"] for i in notes], ["2026-12-20T09:00:00Z", "2026-12-20T11:00:00Z"])
        self.assertEqual(len(notes), 2, "bead comments must merge exactly once, never double")
        self.assertEqual(notes[1]["stage"], "review")
        self.assertEqual(notes[1]["author"]["handle"], "dion")
        self.assertEqual(notes[1]["author"]["kind"], "human")
        self.assertEqual(len(by_type["pr"]), 1)
        self.assertIn("opened", by_type["pr"][0]["title"])
        self.assertEqual(by_type["pr"][0]["ref"], "https://github.com/o/r/pull/42")
        self.assertEqual(len(by_type["ci"]), 1)
        self.assertIn("pass", by_type["ci"][0]["title"])
        att_items = by_type["attachment"]
        self.assertEqual(len(att_items), 2)
        self.assertEqual({i["attachment_id"] for i in att_items}, {mockup["id"], report["id"]})
        self.assertEqual({i["stage"] for i in att_items}, {"design", "review"})
        self.assertEqual(len(by_type["closed"]), 1)
        self.assertIn("merged and verified", by_type["closed"][0]["summary"])
        self.assertEqual(by_type["closed"][0]["ts"], "2026-12-21T16:00:00Z")
        self.assertEqual(len(story), 9)

    def test_single_bead_without_attachments_still_gets_a_story(self):
        self._seed_story_bead()
        status, body = self._req("GET", "/api/beads/bd-0001?" + self._q(project_id=self.pid_a))
        self.assertEqual(status, 200, body)
        we = body["bead"]["wolfeden"]
        self.assertEqual(we["attachments"], [])
        self.assertEqual(we["attachment_count"], 0)
        story = we["story"]
        self.assertTrue(story)
        self.assertEqual([i["ts"] for i in story], sorted(i["ts"] for i in story))
        types = {i["event_type"] for i in story}
        self.assertLessEqual({"created", "status", "note", "closed"}, types)

    def test_enriched_list_stamps_attachment_counts(self):
        self._seed_beads([_fake_bead("bd-0001"), _fake_bead("bd-0002")])
        self._post_attachment("bd-0001", {
            "title": "Shot", "kind": "screenshot", "stage": "verification", "content": MD_TEXT,
        })
        status, body = self._req(
            "GET", "/api/beads?" + self._q(project_id=self.pid_a, enriched="1")
        )
        self.assertEqual(status, 200, body)
        by_id = {b["id"]: b for b in body["beads"]}
        self.assertEqual(by_id["bd-0001"]["wolfeden"]["attachment_count"], 1)
        self.assertEqual(by_id["bd-0002"]["wolfeden"]["attachment_count"], 0)

    def test_batch_preview_stamps_counts_on_both_paths(self):
        self._seed_beads([_fake_bead("bd-0001"), _fake_bead("bd-0002")])
        self._post_attachment("bd-0001", {
            "title": "Shot", "kind": "screenshot", "stage": "verification", "content": MD_TEXT,
        })
        ids = self._q(ids="bd-0001,bd-0002")

        # Project-scoped agent path.
        token_beta = self._token("harness:beta-a", project_id=self.pid_a, tier="beta")
        status, body = self._req(
            "GET", f"/api/beads/batch?{ids}&" + self._q(project_id=self.pid_a),
            headers=self._auth(token_beta),
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["beads"]["bd-0001"]["wolfeden"]["attachment_count"], 1)
        self.assertEqual(body["beads"]["bd-0002"]["wolfeden"]["attachment_count"], 0)

        # Human cross-project path (grouped per resolved project).
        status, body = self._req("GET", f"/api/beads/batch?{ids}&" + self._q(project_id=self.pid_a))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["beads"]["bd-0001"]["wolfeden"]["attachment_count"], 1)
        self.assertEqual(body["beads"]["bd-0002"]["wolfeden"]["attachment_count"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)