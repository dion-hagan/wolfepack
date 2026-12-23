"""Hermetic tests for the Live Agent Hierarchy Comms Tree backend (wp-06a.36).

Covers ``GET /api/comms-tree`` (``comms_tree_routes.handle_get_comms_tree``) end
to end through the real WolfeDen HTTP dispatcher, plus the pure
``build_comms_tree`` assembly:

* auth + project fences — browser/human, Den Lead, project-scoped agents and
  the Halo-style device token (no Halo-specific credential exists; a device
  rides a thread bearer token and stays fenced to its project),
* node tiers (role vocabulary + Den Lead binding override), handles, model and
  preview precedence,
* delegation / callback / bridge / channel edges,
* closing_soon ranking (top four, recently-closed window), clean feature
  names, null ETA/progress,
* source degradation (bd failure, corrupt channel log, missing bridge log,
  session-scan failure) and the read-only guarantee (a GET never writes).

Sandbox + fake-bd pattern mirrors ``tests/test_channels_http.py``.
"""

from __future__ import annotations

import datetime
import hashlib
import http.client
import json
import os
import pathlib
import re
import sys
import threading
import urllib.parse
from unittest import mock

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

# Activate the sandbox BEFORE importing any wolfeden backend module so module-level
# state paths are redirected away from live ~/.wolfepack, ~/.claude, ~/.gemini.
_isolation.install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import channels as _channels  # noqa: E402
import channels_routes as _channels_routes  # noqa: E402
import comms_tree_routes as _ctr  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402

from tests.test_beads_store import _FAKE_BD_TEMPLATE, _fake_bead  # noqa: E402


# ---------------------------------------------------------------------------
# Shared fixtures helpers
# ---------------------------------------------------------------------------

NOW = datetime.datetime(2026, 12, 22, 12, 0, 0, tzinfo=datetime.timezone.utc)

_ROSTER_SEED = [
    {
        "handle": "rook",
        "name": "Rook",
        "aliases": ["torin"],
        "model": "claude-opus",
        "pack_id": "claude",
    },
    {
        "handle": "sage",
        "name": "Sage",
        "aliases": [],
        "model": "claude-opus",
        "pack_id": "claude",
    },
]


def _iso_z(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sess(sid: str, role: str, pid: str, status: str = "running", **extra) -> dict:
    row = {
        "id": sid,
        "role": role,
        "status": status,
        "project_id": pid,
        "display_title": sid,
        "started_at": "2026-12-22T10:00:00Z",
    }
    row.update(extra)
    return row


def _snap(path: pathlib.Path):
    """Content fingerprint of a file or directory tree, for no-write assertions."""
    if not path.exists():
        return None
    if path.is_file():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    out: dict = {}
    for p in sorted(path.rglob("*")):
        rel = str(p.relative_to(path))
        out[rel] = (
            "<dir>" if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
        )
    return out


class _StubHandler:
    """Minimal handler stand-in for pure path-shape tests (no HTTP)."""

    def __init__(self, caller=None):
        self.responses: list = []
        self._caller = caller

    def _json(self, status, payload):
        self.responses.append((status, payload))

    def _require_authenticated_caller(self, *, drain_body=False):
        if self._caller is None:
            self.responses.append((401, {"code": "human_auth_required"}))
            return None
        return self._caller


class _CommsTreeHarness:
    """Sandboxed HTTP scaffolding for the comms-tree route (channels-harness style)."""

    ENV_KEYS = (
        "WOLFEPACK_BD_BIN",
        "WOLFEPACK_PROJECTS_DIR",
        "WOLFEPACK_DEN_LEAD_PATH",
        "WOLFEPACK_RUNTIME_TOKENS_PATH",
        "WOLFEPACK_BRIDGE_LOG_PATH",
        "WOLFEPACK_TASKS_LOG_DIR",
        "WOLFEPACK_PR_BINDINGS_FILE",
        "FAKE_BD_MODE",
    )

    def __init__(self, tmp_path):
        self.tmp = pathlib.Path(tmp_path).resolve() / "comms-tree"
        self._patchers = []
        self._saved_env = {}

    # -- lifecycle -----------------------------------------------------------

    def start(self):
        self.tmp.mkdir(parents=True, exist_ok=True)
        self._saved_env = {key: os.environ.get(key) for key in self.ENV_KEYS}

        self.repo_a = self._mkrepo("repo-a")
        self.repo_b = self._mkrepo("repo-b")
        self.repo_c = self._mkrepo("repo-c")

        # Fake cross-platform bd CLI (a .py target runs under sys.executable).
        self.bd_db_path = self.tmp / "fake-bd-db.json"
        self.bd_db_path.write_text("[]\n", encoding="utf-8", newline="\n")
        self.bd_script = self.tmp / "fake_bd.py"
        self.bd_script.write_text(
            _FAKE_BD_TEMPLATE.replace("__DB_PATH__", json.dumps(str(self.bd_db_path))),
            encoding="utf-8",
            newline="\n",
        )

        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir()
        task_logs = self.tmp / "task-logs"
        task_logs.mkdir()
        self.bridge_path = self.tmp / "bridge-log.jsonl"
        self.config_path = self.tmp / "wolfeden.json"
        os.environ["WOLFEPACK_BD_BIN"] = str(self.bd_script)
        os.environ.pop("FAKE_BD_MODE", None)
        os.environ["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        os.environ["WOLFEPACK_DEN_LEAD_PATH"] = str(self.projects_dir / "den-lead.json")
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_BRIDGE_LOG_PATH"] = str(self.bridge_path)
        os.environ["WOLFEPACK_TASKS_LOG_DIR"] = str(task_logs)
        os.environ["WOLFEPACK_PR_BINDINGS_FILE"] = str(self.tmp / "absent-bindings.json")

        self.roster_path = self.tmp / "alphas.json"
        self.roster_path.write_text(
            json.dumps(_ROSTER_SEED, indent=2) + "\n", encoding="utf-8", newline="\n"
        )

        def _patch(target, attr, **kwargs):
            patcher = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(patcher)
            return patcher.start()

        _patch(_server, "WOLFEDEN_CONFIG_PATH", new=self.config_path)
        _patch(_server, "RUNTIME_TOKENS_PATH", new=self.tmp / "runtime-tokens-global.json")
        _patch(_server, "DEMO_MODE", new=False)
        _patch(_projects, "PROJECTS_PATH", new=self.projects_dir / "projects.json")
        _patch(_projects, "PROJECTS_DIR", new=self.projects_dir)
        _patch(_projects, "DEN_LEAD_PATH", new=self.projects_dir / "den-lead.json")
        _patch(_council, "ALPHAS_PATH", new=self.roster_path)
        _patch(_server, "_compute_spend_guard", return_value={})
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)
        self.sessions_mock = _patch(_server, "_list_sessions", return_value=[])

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _channels_routes._reset_state()

        self.proj_a = self._mk_project("Repo A", "repo-a", self.repo_a)
        self.proj_b = self._mk_project("Repo B", "repo-b", self.repo_b)
        self.proj_c = self._mk_project("Repo C", "repo-c", self.repo_c)
        self.pid_a = str(self.proj_a["id"])
        self.pid_b = str(self.proj_b["id"])
        self.pid_c = str(self.proj_c["id"])

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self._server_thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )
        self._server_thread.start()

    def stop(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        try:
            self._server_thread.join(timeout=5)
        except Exception:
            pass
        for patcher in reversed(self._patchers):
            try:
                patcher.stop()
            except Exception:
                pass
        _channels_routes._reset_state()
        try:
            _server._reset_runtime_tokens_cache()
            _server._invalidate_sessions_cache()
        except Exception:
            pass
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

    def _q(self, **params):
        return urllib.parse.urlencode(
            {k: str(v) for k, v in params.items() if v is not None}
        )

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.httpd.server_address[1], timeout=20
        )
        try:
            if headers is None:
                hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
            else:
                hdrs = dict(headers)
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                hdrs["Content-Type"] = "application/json"
                hdrs["Content-Length"] = str(len(data))
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
        finally:
            conn.close()
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = {"_raw": raw.decode("utf-8", "replace")}
        return status, parsed

    def _token(self, thread_id, *, project_id=None, tier=None, alpha_handle=None):
        return _server._issue_thread_token(
            thread_id, project_id=project_id, tier=tier, alpha_handle=alpha_handle
        )

    def _auth(self, token):
        return {"Authorization": "Bearer " + str(token)}

    def _tree(self, pid=None, headers=None, **params):
        qs = self._q(project_id=pid, **params)
        path = "/api/comms-tree" + (("?" + qs) if qs else "")
        return self._req("GET", path, headers=headers)

    def _seed_beads(self, rows):
        self.bd_db_path.write_text(
            json.dumps(list(rows), indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        # The beads store caches list rows per cwd; a re-seed must never be stale.
        _beads_store.invalidate_beads_cache()

    def _set_sessions(self, sessions):
        self.sessions_mock.return_value = [dict(s) for s in sessions]

    def _bind_den_lead(self, thread_id="harness:ct-den-lead", handle="rook"):
        _projects.update_den_lead({"alpha_handle": handle, "thread_id": thread_id})

    def _write_bridge_log(self, entries):
        lines = [json.dumps(e) for e in entries]
        self.bridge_path.write_text(
            "\n".join(lines) + "\n", encoding="utf-8", newline="\n"
        )

    def _mk_channel(self, slug="ct-lab", pid=None):
        body = {
            "project_id": pid or self.pid_a,
            "slug": slug,
            "title": slug.replace("-", " ").title(),
        }
        status, resp = self._req("POST", "/api/channels", body)
        assert status == 201, resp
        return resp["channel"]

    def _post_msg(self, cid, body, token=None, pid=None):
        payload = {"project_id": pid or self.pid_a, "body": body}
        headers = self._auth(token) if token is not None else None
        return self._req(
            "POST", "/api/channels/" + cid + "/messages", payload, headers=headers
        )

    def _snapshot_state(self):
        return {
            "projects": _snap(self.projects_dir),
            "bd_db": _snap(self.bd_db_path),
            "bridge": _snap(self.bridge_path),
            "config": _snap(self.config_path),
            "den_lead": _snap(self.projects_dir / "den-lead.json"),
            "tokens": _snap(self.tmp / "runtime-tokens.json"),
            "tokens_global": _snap(self.tmp / "runtime-tokens-global.json"),
        }


@pytest.fixture
def h(tmp_path):
    harness = _CommsTreeHarness(tmp_path)
    harness.start()
    try:
        yield harness
    finally:
        harness.stop()


# ---------------------------------------------------------------------------
# 1. Auth & project fences (HTTP)
# ---------------------------------------------------------------------------


class TestCommsTreeAuthAndFencing:
    def test_unauthenticated_is_rejected(self, h):
        # wp-06a.41: a bare loopback GET now rides the strict read-only
        # exception (tests/test_comms_tree_hud_scope.py covers it), so this
        # fence test carries a proxy-hop header instead: a forwarded request
        # is no longer "strictly loopback" and must fail closed with 401.
        conn = http.client.HTTPConnection(
            "127.0.0.1", h.httpd.server_address[1], timeout=15
        )
        try:
            conn.request(
                "GET",
                "/api/comms-tree?project_id=" + h.pid_a,
                headers={"X-Forwarded-For": "203.0.113.10"},
            )
            resp = conn.getresponse()
            status = resp.status
            body = json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()
        assert status == 401
        assert body.get("code") == "human_auth_required"

    def test_invalid_bearer_is_rejected(self, h):
        status, body = h._req(
            "GET",
            "/api/comms-tree?project_id=" + h.pid_a,
            headers={"Authorization": "Bearer not-a-real-token"},
        )
        assert status == 401
        assert body.get("code") == "invalid_thread_token"

    def test_human_must_name_project(self, h):
        status, body = h._req("GET", "/api/comms-tree")
        assert status == 400
        assert body.get("code") == "project_id_required"

    def test_human_names_existing_project(self, h):
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        assert body["project_id"] == h.pid_a
        assert body["project_name"] == "Repo A"
        assert body["project_slug"] == "repo-a"

    def test_pid_param_is_an_alias(self, h):
        status, body = h._req(
            "GET", "/api/comms-tree?" + h._q(pid=h.pid_a)
        )
        assert status == 200, body
        assert body["project_id"] == h.pid_a

    def test_human_browser_reads_across_projects(self, h):
        # The browser fence is "name the project": any existing project is
        # readable by the human owner session.
        status_a, body_a = h._tree(pid=h.pid_a)
        status_b, body_b = h._tree(pid=h.pid_b)
        assert (status_a, status_b) == (200, 200)
        assert body_a["project_slug"] == "repo-a"
        assert body_b["project_slug"] == "repo-b"

    def test_unknown_project_is_404(self, h):
        status, body = h._tree(pid="does-not-exist")
        assert status == 404
        assert body.get("code") == "project_not_found"

    def test_subpath_is_404(self, h):
        status, body = h._req("GET", "/api/comms-tree/extra?project_id=" + h.pid_a)
        assert status == 404
        assert body.get("code") == "not_found"

    def test_scoped_agent_defaults_to_own_project(self, h):
        token = h._token("harness:ct-pup-a", project_id=h.pid_a, tier="pup")
        status, body = h._tree(headers=h._auth(token))
        assert status == 200, body
        assert body["project_id"] == h.pid_a

    def test_scoped_agent_cross_project_denied(self, h):
        token = h._token("harness:ct-pup-a", project_id=h.pid_a, tier="pup")
        status, body = h._tree(pid=h.pid_b, headers=h._auth(token))
        assert status == 403
        assert body.get("code") == "cross_project_denied"

    def test_den_lead_reads_across_projects(self, h):
        h._bind_den_lead()
        token = h._token(
            "harness:ct-den-lead", tier="den_lead", alpha_handle="rook"
        )
        status_a, body_a = h._tree(pid=h.pid_a, headers=h._auth(token))
        status_b, body_b = h._tree(pid=h.pid_b, headers=h._auth(token))
        assert (status_a, status_b) == (200, 200), (body_a, body_b)
        assert body_a["project_slug"] == "repo-a"
        assert body_b["project_slug"] == "repo-b"
        # Den Lead must still name a project.
        status_none, body_none = h._tree(headers=h._auth(token))
        assert status_none == 400
        assert body_none.get("code") == "project_id_required"

    def test_handler_shape_mismatch_returns_false(self):
        stub = _StubHandler()
        assert _ctr.handle_get_comms_tree(
            stub, "/api/other", ["api", "other"], {}, srv=None
        ) is False
        assert _ctr.handle_get_comms_tree(
            stub, "/api/comms-tre", ["api", "comms-tre"], {}, srv=None
        ) is False
        assert _ctr.handle_get_comms_tree(stub, "/api", ["api"], {}, srv=None) is False
        assert stub.responses == []

    def test_handler_subpath_404_without_auth(self):
        stub = _StubHandler()
        assert _ctr.handle_get_comms_tree(
            stub, "/api/comms-tree/x", ["api", "comms-tree", "x"], {}, srv=None
        ) is True
        assert stub.responses and stub.responses[0][0] == 404

    def test_handler_unauthenticated_shape_matches(self):
        stub = _StubHandler(caller=None)
        assert _ctr.handle_get_comms_tree(
            stub, "/api/comms-tree", ["api", "comms-tree"], {}, srv=None
        ) is True
        assert stub.responses and stub.responses[0][0] == 401


# ---------------------------------------------------------------------------
# 2. Schema & nodes (HTTP)
# ---------------------------------------------------------------------------


class TestCommsTreeSchemaAndNodes:
    def test_schema_shape(self, h):
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        assert body["ok"] is True
        assert body["schema_version"] == "comms_tree.v1"
        assert _ctr.SCHEMA_VERSION == "comms_tree.v1"
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", body["generated_at"])
        for key in ("nodes", "edges", "closing_soon"):
            assert isinstance(body[key], list), key

    def test_nodes_scoped_tiers_and_handles(self, h):
        h._bind_den_lead()
        h._set_sessions([
            _sess("harness:ct-den-lead", "beta", h.pid_a, status="idle"),
            _sess("harness:ct-alpha", "alpha", h.pid_a,
                  alpha_handle="rook", display_title="Rook"),
            _sess("harness:ct-beta", "beta", h.pid_a, parent_id="harness:ct-alpha"),
            _sess("harness:ct-pup", "pup", h.pid_a, parent_id="harness:ct-beta"),
            _sess("harness:ct-rev", "reviewer", h.pid_a),
            _sess("harness:ct-x", "chaotic-unknown", h.pid_a),
            _sess("harness:ct-sub", "pup", h.pid_a, is_subagent=True),
            _sess("harness:ct-b1", "pup", h.pid_b),
        ])
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        by_id = {n["id"]: n for n in body["nodes"]}
        assert set(by_id) == {
            "harness:ct-den-lead", "harness:ct-alpha", "harness:ct-beta",
            "harness:ct-pup", "harness:ct-rev", "harness:ct-x",
        }
        assert by_id["harness:ct-den-lead"]["tier"] == "den_lead"
        assert by_id["harness:ct-den-lead"]["handle"] == "rook"
        assert by_id["harness:ct-alpha"]["tier"] == "alpha"
        assert by_id["harness:ct-alpha"]["handle"] == "rook"
        assert by_id["harness:ct-beta"]["tier"] == "beta"
        assert by_id["harness:ct-pup"]["tier"] == "pup"
        assert by_id["harness:ct-rev"]["tier"] == "reviewer"
        # Unknown role vocabulary falls back to pup.
        assert by_id["harness:ct-x"]["tier"] == "pup"
        for node in body["nodes"]:
            assert node["project_slug"] == "repo-a"

    def test_nodes_sorted_by_tier_rank(self, h):
        h._set_sessions([
            _sess("harness:ct-pup", "pup", h.pid_a),
            _sess("harness:ct-rev", "reviewer", h.pid_a),
            _sess("harness:ct-beta", "beta", h.pid_a),
            _sess("harness:ct-alpha", "alpha", h.pid_a, alpha_handle="rook"),
        ])
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        tiers = [n["tier"] for n in body["nodes"]]
        assert tiers == ["alpha", "beta", "reviewer", "pup"]

    def test_archived_threads_excluded_by_default(self, h):
        h.config_path.write_text(
            json.dumps({"archived_ids": ["harness:ct-arch"]}),
            encoding="utf-8", newline="\n",
        )
        h._set_sessions([
            _sess("harness:ct-live", "alpha", h.pid_a, alpha_handle="rook"),
            _sess("harness:ct-flagged", "pup", h.pid_a, archived=True),
            _sess("harness:ct-arch", "pup", h.pid_a),
        ])
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        ids = {n["id"] for n in body["nodes"]}
        # A directly-archived flag is honored even with an empty GC'd list,
        # and the config-listed id is honored too.
        assert ids == {"harness:ct-live"}

        status2, body2 = h._tree(pid=h.pid_a, include_archived="1")
        assert status2 == 200, body2
        ids2 = {n["id"] for n in body2["nodes"]}
        assert ids2 == {"harness:ct-live", "harness:ct-flagged", "harness:ct-arch"}

    def test_archived_flag_honored_without_config_ids(self, h):
        # No wolfeden.json at all: archived_ids resolves to empty, but the
        # session's own ``archived`` flag must still exclude it (the fix under
        # test: the filter is not gated on a non-empty config list).
        h._set_sessions([
            _sess("harness:ct-live", "alpha", h.pid_a, alpha_handle="rook"),
            _sess("harness:ct-flagged", "pup", h.pid_a, archived=True),
        ])
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        assert {n["id"] for n in body["nodes"]} == {"harness:ct-live"}


# ---------------------------------------------------------------------------
# 3. Edges (HTTP)
# ---------------------------------------------------------------------------


class TestCommsTreeEdgesHttp:
    def test_delegation_and_callback_edges(self, h):
        h._set_sessions([
            _sess("harness:ct-alpha", "alpha", h.pid_a, alpha_handle="rook"),
            _sess("harness:ct-live-child", "pup", h.pid_a,
                  parent_id="harness:ct-alpha", status="running"),
            _sess("harness:ct-done-child", "pup", h.pid_a,
                  parent_id="harness:ct-alpha", status="done",
                  finished_at="2026-12-22T11:30:00Z"),
        ])
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        edges = {(e["kind"], e["from"], e["to"]): e for e in body["edges"]}
        del_live = edges[("delegation", "harness:ct-alpha", "harness:ct-live-child")]
        assert del_live["active"] is True
        assert del_live["label"] == "delegated"
        del_done = edges[("delegation", "harness:ct-alpha", "harness:ct-done-child")]
        assert del_done["active"] is False
        cb = edges[("callback", "harness:ct-done-child", "harness:ct-alpha")]
        assert cb["active"] is True  # parent still live
        assert cb["timestamp"] == "2026-12-22T11:30:00Z"
        assert cb["label"] == "reported back"

    def test_callback_inactive_when_parent_terminal(self, h):
        h._set_sessions([
            _sess("harness:ct-alpha", "alpha", h.pid_a, status="stopped"),
            _sess("harness:ct-done-child", "pup", h.pid_a,
                  parent_id="harness:ct-alpha", status="done"),
        ])
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        cbs = [e for e in body["edges"] if e["kind"] == "callback"]
        assert len(cbs) == 1
        assert cbs[0]["active"] is False

    def test_bridge_edges(self, h):
        h._set_sessions([
            _sess("harness:ct-alpha", "alpha", h.pid_a, alpha_handle="rook"),
            _sess("harness:ct-beta", "beta", h.pid_a),
            _sess("harness:ct-b1", "pup", h.pid_b),
        ])
        h._write_bridge_log([
            {
                "id": "brg_unread", "from_thread_id": "harness:ct-alpha",
                "to_thread_id": "harness:ct-beta",
                "from_project_id": h.pid_a, "to_project_id": h.pid_a,
                "subject": "status sync", "created_at": "2026-12-22T11:00:00Z",
                "status": "unread",
            },
            {
                "id": "brg_read", "from_thread_id": "harness:ct-beta",
                "to_thread_id": "harness:ct-alpha",
                "from_project_id": h.pid_a, "to_project_id": h.pid_a,
                "subject": "ack", "created_at": "2026-12-22T11:05:00Z",
                "status": "read",
            },
            {
                # Endpoint outside this tree -> no edge.
                "id": "brg_out", "from_thread_id": "harness:ct-alpha",
                "to_thread_id": "harness:ct-b1",
                "from_project_id": h.pid_a, "to_project_id": h.pid_b,
                "subject": "cross", "created_at": "2026-12-22T11:10:00Z",
                "status": "unread",
            },
        ])
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        bridges = {e["id"]: e for e in body["edges"] if e["kind"] == "bridge"}
        assert set(bridges) == {"bridge:brg_unread", "bridge:brg_read"}
        assert bridges["bridge:brg_unread"]["active"] is True
        assert bridges["bridge:brg_unread"]["label"] == "status sync"
        assert bridges["bridge:brg_read"]["active"] is False

    def test_bridge_log_missing_yields_no_bridge_edges(self, h):
        h._set_sessions([
            _sess("harness:ct-alpha", "alpha", h.pid_a, alpha_handle="rook"),
            _sess("harness:ct-beta", "beta", h.pid_a),
        ])
        # No bridge log file written at all.
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        assert [e for e in body["edges"] if e["kind"] == "bridge"] == []

    def test_channel_mention_edge(self, h):
        h._set_sessions([
            _sess("harness:ct-alpha", "alpha", h.pid_a,
                  alpha_handle="rook", display_title="Rook"),
            _sess("harness:ct-sage", "beta", h.pid_a, alpha_handle="sage"),
        ])
        chan = h._mk_channel(slug="ct-lab")
        token = h._token(
            "harness:ct-alpha", project_id=h.pid_a, tier="alpha", alpha_handle="rook"
        )
        status, resp = h._post_msg(chan["id"], "@sage ship the widget", token=token)
        assert status in (200, 201), resp
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        chans = [e for e in body["edges"] if e["kind"] == "channel"]
        assert len(chans) == 1, chans
        edge = chans[0]
        assert edge["from"] == "harness:ct-alpha"
        assert edge["to"] == "harness:ct-sage"
        assert edge["label"] == "mentioned in #ct-lab"
        assert edge["active"] is True

    def test_channel_edge_inactive_when_author_terminal(self, h):
        h._set_sessions([
            _sess("harness:ct-alpha", "alpha", h.pid_a,
                  alpha_handle="rook", status="done"),
            _sess("harness:ct-sage", "beta", h.pid_a, alpha_handle="sage"),
        ])
        chan = h._mk_channel(slug="ct-lab2")
        # Author the message directly through the channels module (the session
        # is terminal, but the persisted message still exists).
        _channels.post_message(
            h.pid_a,
            chan["id"],
            body="@sage still here",
            author={"thread_id": "harness:ct-alpha", "role": "alpha",
                    "display_name": "Rook", "handle": "rook"},
        )
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        chans = [e for e in body["edges"] if e["kind"] == "channel"]
        assert len(chans) == 1, chans
        assert chans[0]["active"] is False

    def test_edges_sorted_by_kind_then_id(self, h):
        h._set_sessions([
            _sess("harness:ct-alpha", "alpha", h.pid_a, alpha_handle="rook"),
            _sess("harness:ct-beta", "beta", h.pid_a, parent_id="harness:ct-alpha"),
        ])
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        keys = [(e["kind"], e["id"]) for e in body["edges"]]
        assert keys == sorted(keys)


# ---------------------------------------------------------------------------
# 4. closing_soon (HTTP, real ETA engine over the fake bd)
# ---------------------------------------------------------------------------


class TestCommsTreeClosingSoonHttp:
    def test_closing_soon_from_beads(self, h):
        # The route stamps generated_at/closing windows from the real clock, so
        # the "recently closed" seed must be relative to *now*, not the unit
        # test's frozen NOW.
        recent_close = _iso_z(
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=5)
        )
        h._seed_beads([
            _fake_bead("wp-ct.1", "in_progress",
                       title="Ship widget (wp-ct.1)", assignee="torin"),
            _fake_bead("wp-ct.2", "closed",
                       title="[wp-ct.2] Polish HUD (wp-ct.2)",
                       closed_at=recent_close),
            _fake_bead("wp-ct.3", "open", title="Research caching"),
        ])
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        closing = body["closing_soon"]
        assert len(closing) == 3
        ids = [row["bead_id"] for row in closing]
        # in_progress first, then the recently closed, then open.
        assert ids == ["wp-ct.1", "wp-ct.2", "wp-ct.3"]
        by_id = {row["bead_id"]: row for row in closing}
        assert by_id["wp-ct.1"]["feature_name"] == "Ship widget"
        assert by_id["wp-ct.1"]["owner"] == "torin"
        assert by_id["wp-ct.1"]["recently_closed"] is False
        assert by_id["wp-ct.2"]["feature_name"] == "Polish HUD"
        assert by_id["wp-ct.2"]["recently_closed"] is True
        assert by_id["wp-ct.2"]["eta_iso"] is None
        assert by_id["wp-ct.3"]["feature_name"] == "Research caching"
        for row in closing:
            assert row["project_name"] == "Repo A"
            assert row["project_slug"] == "repo-a"
            eta = row["eta_iso"]
            assert eta is None or re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", eta
            ), eta

    def test_bd_failure_degrades_to_empty(self, h):
        h._seed_beads([_fake_bead("wp-ct.1", "in_progress")])
        # Replace the fake bd with a hard-failing stub.
        h.bd_script.write_text(
            "import sys\nsys.stderr.write('fake bd boom\\n')\nsys.exit(1)\n",
            encoding="utf-8", newline="\n",
        )
        _beads_store.invalidate_beads_cache()
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        assert body["closing_soon"] == []


# ---------------------------------------------------------------------------
# 5. Degradation & read-only guarantees (HTTP)
# ---------------------------------------------------------------------------


class TestCommsTreeDegradation:
    def test_sessions_scan_failure_degrades(self, h):
        h.sessions_mock.side_effect = RuntimeError("scan boom")
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        assert body["nodes"] == []
        assert body["edges"] == []

    def test_corrupt_channel_log_degrades(self, h):
        h._set_sessions([
            _sess("harness:ct-alpha", "alpha", h.pid_a, alpha_handle="rook"),
            _sess("harness:ct-sage", "beta", h.pid_a, alpha_handle="sage"),
        ])
        chan = h._mk_channel(slug="ct-corrupt")
        status, resp = h._post_msg(chan["id"], "hello before the corruption")
        assert status in (200, 201), resp
        jsonl = h.projects_dir / h.pid_a / "channels" / (chan["id"] + ".jsonl")
        assert jsonl.is_file(), "channel seed did not create a jsonl log"
        jsonl.write_text("this is not json\n{{{oops\n", encoding="utf-8", newline="\n")
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        assert [e for e in body["edges"] if e["kind"] == "channel"] == []

    def test_project_without_channels_dir_is_ok(self, h):
        # repo-c has no channels state on disk at all.
        status, body = h._tree(pid=h.pid_c)
        assert status == 200, body
        assert body["nodes"] == []
        assert body["edges"] == []

    def test_get_writes_no_state(self, h):
        h._bind_den_lead()
        h._set_sessions([
            _sess("harness:ct-alpha", "alpha", h.pid_a, alpha_handle="rook"),
            _sess("harness:ct-sage", "beta", h.pid_a, alpha_handle="sage"),
        ])
        chan = h._mk_channel(slug="ct-quiet")
        token = h._token(
            "harness:ct-alpha", project_id=h.pid_a, tier="alpha", alpha_handle="rook"
        )
        status, resp = h._post_msg(chan["id"], "@sage quiet check", token=token)
        assert status in (200, 201), resp
        h._seed_beads([_fake_bead("wp-ct.9", "in_progress", title="Quiet")])
        h._write_bridge_log([{
            "id": "brg_q", "from_thread_id": "harness:ct-alpha",
            "to_thread_id": "harness:ct-sage",
            "from_project_id": h.pid_a, "to_project_id": h.pid_a,
            "subject": "q", "created_at": "2026-12-22T11:00:00Z", "status": "unread",
        }])

        before = h._snapshot_state()
        status, body = h._tree(pid=h.pid_a)
        after = h._snapshot_state()
        assert status == 200, body
        assert before == after, "GET /api/comms-tree mutated on-disk state"
        # Sanity: the tree did surface the seeded channel + bridge data.
        kinds = {e["kind"] for e in body["edges"]}
        assert "channel" in kinds and "bridge" in kinds


# ---------------------------------------------------------------------------
# 6. Hierarchy retrieval for the intended callers (browser / Den Lead / Halo)
# ---------------------------------------------------------------------------


class TestHierarchyRetrieval:
    def _seed_hierarchy(self, h):
        h._bind_den_lead()
        h._set_sessions([
            _sess("harness:ct-den-lead", "den_lead", h.pid_a, status="idle"),
            _sess("harness:ct-alpha", "alpha", h.pid_a,
                  alpha_handle="rook", parent_id="harness:ct-den-lead"),
            _sess("harness:ct-beta", "beta", h.pid_a, parent_id="harness:ct-alpha"),
            _sess("harness:ct-pup", "pup", h.pid_a, parent_id="harness:ct-beta"),
        ])

    def test_browser_gets_full_hierarchy(self, h):
        self._seed_hierarchy(h)
        status, body = h._tree(pid=h.pid_a)
        assert status == 200, body
        tiers = {n["id"]: n["tier"] for n in body["nodes"]}
        assert tiers == {
            "harness:ct-den-lead": "den_lead",
            "harness:ct-alpha": "alpha",
            "harness:ct-beta": "beta",
            "harness:ct-pup": "pup",
        }
        dels = [e for e in body["edges"] if e["kind"] == "delegation"]
        assert {(e["from"], e["to"]) for e in dels} == {
            ("harness:ct-den-lead", "harness:ct-alpha"),
            ("harness:ct-alpha", "harness:ct-beta"),
            ("harness:ct-beta", "harness:ct-pup"),
        }
        assert all(e["active"] for e in dels)

    def test_den_lead_gets_hierarchy_in_any_project(self, h):
        self._seed_hierarchy(h)
        token = h._token(
            "harness:ct-den-lead", tier="den_lead", alpha_handle="rook"
        )
        status_a, body_a = h._tree(pid=h.pid_a, headers=h._auth(token))
        assert status_a == 200, body_a
        assert len(body_a["nodes"]) == 4
        # Project B has no sessions: an empty but valid tree.
        status_b, body_b = h._tree(pid=h.pid_b, headers=h._auth(token))
        assert status_b == 200, body_b
        assert body_b["nodes"] == []

    def test_halo_device_token_is_fenced_to_one_project(self, h):
        # Halo (the Fire TV Cube HUD) has no dedicated credential in the server:
        # it rides an ordinary thread bearer token, so it sees its own project's
        # hierarchy and nothing else.
        self._seed_hierarchy(h)
        halo_token = h._token(
            "harness:ct-halo", project_id=h.pid_a, tier="alpha", alpha_handle="rook"
        )
        status_own, body_own = h._tree(pid=h.pid_a, headers=h._auth(halo_token))
        assert status_own == 200, body_own
        assert len(body_own["nodes"]) == 4
        status_cross, body_cross = h._tree(pid=h.pid_b, headers=h._auth(halo_token))
        assert status_cross == 403
        assert body_cross.get("code") == "cross_project_denied"


# ---------------------------------------------------------------------------
# 7. Pure assembly: nodes (unit)
# ---------------------------------------------------------------------------


class TestBuildNodesUnit:
    def test_tier_role_vocabulary(self):
        sessions = [
            _sess("t-dl-role", "den_lead", "p"),
            _sess("t-alpha", "alpha", "p"),
            _sess("t-orch", "orchestrator", "p"),
            _sess("t-beta", "beta", "p"),
            _sess("t-manager", "manager", "p"),
            _sess("t-rev", "reviewer", "p"),
            _sess("t-pup", "pup", "p"),
            _sess("t-worker", "worker", "p"),
            _sess("t-scout", "scout", "p"),
            _sess("t-weird", "", "p"),
        ]
        tree = _ctr.build_comms_tree(
            sessions=sessions, project_id="p", now=NOW
        )
        tiers = {n["id"]: n["tier"] for n in tree["nodes"]}
        assert tiers == {
            "t-dl-role": "den_lead",
            "t-alpha": "alpha", "t-orch": "alpha",
            "t-beta": "beta", "t-manager": "beta",
            "t-rev": "reviewer",
            "t-pup": "pup", "t-worker": "pup", "t-scout": "pup",
            "t-weird": "pup",
        }

    def test_subagents_and_duplicates_excluded(self):
        sessions = [
            _sess("dup", "pup", "p"),
            _sess("dup", "pup", "p", status="done"),
            _sess("sub", "pup", "p", is_subagent=True),
            {"id": "", "role": "pup"},
            "not-a-dict",
        ]
        tree = _ctr.build_comms_tree(sessions=sessions, project_id="p", now=NOW)
        assert [n["id"] for n in tree["nodes"]] == ["dup"]

    def test_den_lead_binding_overrides_role_and_handle(self):
        sessions = [_sess("t-bind", "beta", "p")]
        tree = _ctr.build_comms_tree(
            sessions=sessions, project_id="p",
            den_lead={"thread_id": "t-bind", "alpha_handle": "rook"},
            now=NOW,
        )
        node = tree["nodes"][0]
        assert node["tier"] == "den_lead"
        assert node["handle"] == "rook"

    def test_label_fallbacks(self):
        sessions = [
            {"id": "l1", "role": "pup", "display_title": "Title One", "label": "Lab"},
            {"id": "l2", "role": "pup", "label": "Lab Two"},
            {"id": "l3", "role": "pup"},
        ]
        tree = _ctr.build_comms_tree(sessions=sessions, project_id="p", now=NOW)
        labels = {n["id"]: n["label"] for n in tree["nodes"]}
        assert labels == {"l1": "Title One", "l2": "Lab Two", "l3": "l3"}

    def test_model_precedence(self):
        sessions = [
            {"id": "m1", "role": "pup", "model": "want",
             "resolved_model": "got", "actual_model": "ran"},
            {"id": "m2", "role": "pup", "resolved_model": "got2"},
            {"id": "m3", "role": "pup", "actual_model": "ran3"},
            {"id": "m4", "role": "pup"},
        ]
        tree = _ctr.build_comms_tree(sessions=sessions, project_id="p", now=NOW)
        models = {n["id"]: n["model"] for n in tree["nodes"]}
        assert models == {"m1": "want", "m2": "got2", "m3": "ran3", "m4": None}

    def test_preview_precedence_and_truncation(self):
        long_text = "x" * 400
        sessions = [
            {"id": "p1", "role": "pup", "status_preview": "first",
             "last_assistant_snippet": "second", "blocker_summary": "third"},
            {"id": "p2", "role": "pup", "last_assistant_snippet": "second"},
            {"id": "p3", "role": "pup", "blocker_summary": "third"},
            {"id": "p4", "role": "pup"},
            {"id": "p5", "role": "pup", "status_preview": long_text},
        ]
        tree = _ctr.build_comms_tree(sessions=sessions, project_id="p", now=NOW)
        previews = {n["id"]: n["preview"] for n in tree["nodes"]}
        assert previews["p1"] == "first"
        assert previews["p2"] == "second"
        assert previews["p3"] == "third"
        assert previews["p4"] is None
        assert previews["p5"] == "x" * _ctr.PREVIEW_MAX_CHARS

    def test_handle_resolution_paths(self):
        sessions = [
            {"id": "h1", "role": "pup", "alpha_handle": "@Rook"},
            {"id": "h2", "role": "beta", "display_title": "Sage"},
            {"id": "h3", "role": "pup", "label": "torin"},  # roster alias
            {"id": "h4", "role": "pup", "display_title": "Nobody Here"},
        ]
        tree = _ctr.build_comms_tree(
            sessions=sessions, project_id="p", roster=_ROSTER_SEED, now=NOW
        )
        handles = {n["id"]: n["handle"] for n in tree["nodes"]}
        assert handles["h1"] == "rook"
        assert handles["h2"] == "sage"
        assert handles["h3"] == "rook"
        assert handles["h4"] is None

    def test_project_fields_on_payload_and_nodes(self):
        project = {"name": "Repo A", "slug": "repo-a", "root_cwd": "/tmp/x"}
        tree = _ctr.build_comms_tree(
            sessions=[_sess("t1", "pup", "p")], project_id="p",
            project=project, now=NOW,
        )
        assert tree["project_name"] == "Repo A"
        assert tree["project_slug"] == "repo-a"
        assert tree["nodes"][0]["project_slug"] == "repo-a"

    def test_generated_at_follows_now(self):
        tree = _ctr.build_comms_tree(sessions=[], project_id="p", now=NOW)
        assert tree["generated_at"] == "2026-12-22T12:00:00Z"


# ---------------------------------------------------------------------------
# 8. Pure assembly: edges (unit)
# ---------------------------------------------------------------------------


class TestBuildEdgesUnit:
    def _build(self, sessions, bridge_entries=None, channel_rows=None):
        tree = _ctr.build_comms_tree(
            sessions=sessions, project_id="p",
            bridge_entries=bridge_entries or [],
            channel_rows=channel_rows or [],
            now=NOW,
        )
        return tree["edges"]

    def test_delegation_active_while_child_live(self):
        sessions = [
            _sess("par", "alpha", "p"),
            _sess("kid-blocked", "pup", "p", parent_id="par", status="blocked"),
            _sess("kid-done", "pup", "p", parent_id="par", status="completed"),
        ]
        edges = self._build(sessions)
        dels = {(e["from"], e["to"]): e for e in edges if e["kind"] == "delegation"}
        assert dels[("par", "kid-blocked")]["active"] is True
        assert dels[("par", "kid-done")]["active"] is False

    def test_delegation_timestamp_prefers_started_at(self):
        sessions = [
            _sess("par", "alpha", "p"),
            {"id": "kid", "role": "pup", "status": "running", "parent_id": "par",
             "started_at": "2026-12-22T09:00:00Z", "created_at": "2026-12-22T08:00:00Z"},
        ]
        edges = self._build(sessions)
        dele = [e for e in edges if e["kind"] == "delegation"][0]
        assert dele["timestamp"] == "2026-12-22T09:00:00Z"

    def test_callback_uses_finished_at_then_updated_at(self):
        sessions = [
            _sess("par", "alpha", "p"),
            {"id": "k1", "role": "pup", "status": "done", "parent_id": "par",
             "finished_at": "2026-12-22T10:00:00Z", "updated_at": "2026-12-22T10:05:00Z"},
            {"id": "k2", "role": "pup", "status": "error", "parent_id": "par",
             "updated_at": "2026-12-22T10:06:00Z"},
        ]
        edges = self._build(sessions)
        cbs = {(e["from"], e["to"]): e for e in edges if e["kind"] == "callback"}
        assert cbs[("k1", "par")]["timestamp"] == "2026-12-22T10:00:00Z"
        assert cbs[("k2", "par")]["timestamp"] == "2026-12-22T10:06:00Z"

    def test_bridge_edge_label_and_active(self):
        sessions = [_sess("a1", "alpha", "p"), _sess("a2", "beta", "p")]
        entries = [
            {"id": "b1", "from_thread_id": "a1", "to_thread_id": "a2",
             "subject": "x" * 200, "created_at": "2026-12-22T11:00:00Z",
             "status": "unread"},
            {"id": "", "from_thread_id": "a2", "to_thread_id": "a1",
             "subject": "", "created_at": None, "status": "read"},
        ]
        edges = self._build(sessions, bridge_entries=entries)
        bridges = {e["id"]: e for e in edges if e["kind"] == "bridge"}
        assert set(bridges) == {"bridge:b1", "bridge:brg_unknown"}
        assert bridges["bridge:b1"]["label"] == "x" * 120
        assert bridges["bridge:b1"]["timestamp"] == "2026-12-22T11:00:00Z"
        assert bridges["bridge:b1"]["active"] is True
        assert bridges["bridge:brg_unknown"]["label"] == "bridge memo"
        assert bridges["bridge:brg_unknown"]["timestamp"] is None
        assert bridges["bridge:brg_unknown"]["active"] is False

    def test_bridge_endpoints_must_both_be_nodes(self):
        sessions = [_sess("a1", "alpha", "p")]
        entries = [
            {"id": "b1", "from_thread_id": "a1", "to_thread_id": "ghost",
             "subject": "s", "status": "unread"},
            {"id": "b2", "from_thread_id": "", "to_thread_id": "a1",
             "subject": "s", "status": "unread"},
        ]
        edges = self._build(sessions, bridge_entries=entries)
        assert [e for e in edges if e["kind"] == "bridge"] == []

    def _channel_row(self, author_tid, mentions, ts, slug="lab", author_status="running"):
        return {
            "channel": {"slug": slug},
            "message": {
                "ts": ts,
                "author": {"thread_id": author_tid},
                "mentions": mentions,
            },
        }

    def test_channel_edge_keeps_newest_per_pair(self):
        sessions = [
            _sess("a1", "alpha", "p", alpha_handle="rook", status="running"),
            _sess("a2", "beta", "p", alpha_handle="sage", status="running"),
        ]
        rows = [
            self._channel_row("a1", ["sage"], "2026-12-22T10:00:00Z"),
            self._channel_row("a1", ["sage"], "2026-12-22T11:00:00Z"),
            self._channel_row("a1", ["sage"], "2026-12-22T09:00:00Z"),
        ]
        edges = self._build(sessions, channel_rows=rows)
        chans = [e for e in edges if e["kind"] == "channel"]
        assert len(chans) == 1
        assert chans[0]["timestamp"] == "2026-12-22T11:00:00Z"
        assert chans[0]["id"] == "channel:a1:a2"
        assert chans[0]["label"] == "mentioned in #lab"

    def test_channel_edge_skips_unknown_self_and_foreign_authors(self):
        sessions = [
            _sess("a1", "alpha", "p", alpha_handle="rook"),
            _sess("a2", "beta", "p", alpha_handle="sage"),
        ]
        rows = [
            self._channel_row("a1", ["nobody"], "2026-12-22T10:00:00Z"),
            self._channel_row("a1", ["rook"], "2026-12-22T10:01:00Z"),  # self
            self._channel_row("ghost", ["sage"], "2026-12-22T10:02:00Z"),
            {"channel": {"slug": "lab"}, "message": {"ts": "t", "author": {"thread_id": "a1"},
                                                     "mentions": "not-a-list"}},
            self._channel_row("a1", None, "2026-12-22T10:03:00Z"),
        ]
        edges = self._build(sessions, channel_rows=rows)
        assert [e for e in edges if e["kind"] == "channel"] == []

    def test_channel_edge_active_requires_both_live(self):
        sessions = [
            _sess("a1", "alpha", "p", alpha_handle="rook", status="done"),
            _sess("a2", "beta", "p", alpha_handle="sage", status="running"),
        ]
        rows = [self._channel_row("a1", ["sage"], "2026-12-22T10:00:00Z")]
        edges = self._build(sessions, channel_rows=rows)
        chans = [e for e in edges if e["kind"] == "channel"]
        assert len(chans) == 1
        assert chans[0]["active"] is False

    def test_channel_label_without_slug(self):
        sessions = [
            _sess("a1", "alpha", "p", alpha_handle="rook"),
            _sess("a2", "beta", "p", alpha_handle="sage"),
        ]
        rows = [{
            "channel": {},
            "message": {"ts": "2026-12-22T10:00:00Z",
                        "author": {"thread_id": "a1"}, "mentions": ["sage"]},
        }]
        edges = self._build(sessions, channel_rows=rows)
        chans = [e for e in edges if e["kind"] == "channel"]
        assert len(chans) == 1
        assert chans[0]["label"] == "mentioned"


# ---------------------------------------------------------------------------
# 9. Pure assembly: closing_soon ranking & fields (unit)
# ---------------------------------------------------------------------------


def _eta(minutes=None, landing=None):
    return {"total_eta_minutes": minutes, "estimated_landing_at": landing}


class TestClosingSoonUnit:
    def _closing(self, beads, eta_map=None, project=None, now=NOW):
        tree = _ctr.build_comms_tree(
            sessions=[], project_id="p", project=project,
            beads=beads, eta_map=eta_map or {}, now=now,
        )
        return tree["closing_soon"]

    def test_full_ranking_order(self):
        beads = [
            _fake_bead("ip-a", "in_progress"),
            _fake_bead("ip-b", "in_progress"),
            _fake_bead("ip-c", "in_progress"),
            _fake_bead("rc-a", "closed",
                       closed_at=_iso_z(NOW - datetime.timedelta(hours=5))),
            _fake_bead("rc-b", "closed",
                       closed_at=_iso_z(NOW - datetime.timedelta(hours=20))),
            _fake_bead("op-a", "open"),
            _fake_bead("bl-a", "blocked"),
        ]
        eta_map = {
            "ip-a": _eta(60), "ip-b": _eta(10), "ip-c": _eta(30),
            "op-a": _eta(5), "bl-a": _eta(999),
        }
        rows = self._closing(beads, eta_map, project={"name": "Repo A", "slug": "repo-a"})
        ids = [r["bead_id"] for r in rows]
        # in_progress by nearest ETA, then recently closed (most recent first),
        # then open by ETA, then blocked. Top four only.
        assert ids == ["ip-b", "ip-c", "ip-a", "rc-a"]
        assert rows[0]["status"] == "in_progress"
        assert rows[3]["status"] == "closed"
        assert rows[3]["recently_closed"] is True
        assert rows[3]["eta_iso"] is None
        for row in rows:
            assert row["project_name"] == "Repo A"
            assert row["project_slug"] == "repo-a"

    def test_recently_closed_sorts_before_open(self):
        beads = [
            _fake_bead("rc", "closed",
                       closed_at=_iso_z(NOW - datetime.timedelta(hours=2))),
            _fake_bead("op", "open"),
            _fake_bead("bl", "blocked"),
        ]
        rows = self._closing(beads, {"op": _eta(1)})
        ids = [r["bead_id"] for r in rows]
        assert ids == ["rc", "op", "bl"]

    def test_window_bounds(self):
        beads = [
            _fake_bead("in-window", "closed",
                       closed_at=_iso_z(NOW - datetime.timedelta(hours=47))),
            _fake_bead("out-window", "closed",
                       closed_at=_iso_z(NOW - datetime.timedelta(hours=49))),
        ]
        rows = self._closing(beads)
        assert [r["bead_id"] for r in rows] == ["in-window"]

    def test_missing_closed_at_excluded(self):
        beads = [_fake_bead("no-stamp", "closed")]
        assert self._closing(beads) == []

    def test_max_four_cap(self):
        beads = [_fake_bead("ip-%d" % i, "in_progress") for i in range(6)]
        eta_map = {"ip-%d" % i: _eta(i + 1) for i in range(6)}
        rows = self._closing(beads, eta_map)
        assert len(rows) == 4
        assert [r["bead_id"] for r in rows] == ["ip-0", "ip-1", "ip-2", "ip-3"]

    def test_eta_passthrough_and_null(self):
        beads = [
            _fake_bead("e1", "in_progress"),
            _fake_bead("e2", "in_progress"),
        ]
        landing = "2026-12-22T12:12:00Z"
        rows = self._closing(beads, {"e1": _eta(12, landing)})
        by_id = {r["bead_id"]: r for r in rows}
        assert by_id["e1"]["eta_iso"] == landing
        assert by_id["e2"]["eta_iso"] is None  # engine unavailable for this bead

    def test_bad_eta_value_ranks_last(self):
        beads = [
            _fake_bead("bad", "in_progress"),
            _fake_bead("good", "in_progress"),
        ]
        eta_map = {"bad": _eta("not-a-number"), "good": _eta(5)}
        rows = self._closing(beads, eta_map)
        assert [r["bead_id"] for r in rows] == ["good", "bad"]

    def test_progress_epic_leaf_and_rounding(self):
        beads = [
            _fake_bead("epic", "in_progress",
                       dependencies=[{"type": "parent-child", "depends_on_id": "kid-1"}]),
            _fake_bead("kid-1", "closed", parent="epic"),
            _fake_bead("kid-2", "open", parent="epic"),
            _fake_bead("leaf", "in_progress"),
            _fake_bead("epic3", "in_progress"),
            _fake_bead("kid3-a", "closed", parent="epic3"),
            _fake_bead("kid3-b", "open", parent="epic3"),
            _fake_bead("kid3-c", "open", parent="epic3"),
        ]
        eta_map = {"epic": _eta(1), "leaf": _eta(2), "epic3": _eta(3)}
        rows = self._closing(beads, eta_map)
        by_id = {r["bead_id"]: r for r in rows}
        assert by_id["epic"]["progress_pct"] == 50
        assert by_id["leaf"]["progress_pct"] is None
        assert by_id["epic3"]["progress_pct"] == 33

    def test_owner_verbatim_and_null(self):
        beads = [
            _fake_bead("o1", "in_progress", assignee="  torin  "),
            _fake_bead("o2", "in_progress"),
        ]
        rows = self._closing(beads, {"o1": _eta(1), "o2": _eta(2)})
        by_id = {r["bead_id"]: r for r in rows}
        assert by_id["o1"]["owner"] == "torin"
        assert by_id["o2"]["owner"] is None


class TestFeatureNameUnit:
    @pytest.mark.parametrize("title,bead_id,expected", [
        ("Ship widget (wp-ct.1)", "wp-ct.1", "Ship widget"),
        ("[wp-ct.1] Polish HUD", "wp-ct.1", "Polish HUD"),
        ("wp-ct.1: Ship widget", "wp-ct.1", "Ship widget"),
        ("<wp-ct.1> Ship widget", "wp-ct.1", "Ship widget"),
        ("Ship widget — wp-ct.1", "wp-ct.1", "Ship widget"),
        # A longer id that merely starts with the bead id must survive.
        ("Ship wp-ct.10 thing", "wp-ct.1", "Ship wp-ct.10 thing"),
        ("Initiative: Foo", "wp-ct.1", "Foo"),
        ("Initiative: Foo (wp-ct.1)", "wp-ct.1", "Foo"),
        ("wp-ct.1", "wp-ct.1", None),
        ("", "wp-ct.1", None),
        ("   ", "wp-ct.1", None),
    ])
    def test_feature_name(self, title, bead_id, expected):
        assert _ctr._feature_name({"title": title}, bead_id) == expected


# ---------------------------------------------------------------------------
# 10. Pure assembly: degradation tolerance (unit)
# ---------------------------------------------------------------------------


class TestAssemblyToleranceUnit:
    def test_junk_inputs_degrade_to_empty_lists(self):
        tree = _ctr.build_comms_tree(
            sessions=["junk", None, {"id": ""}],
            project_id="p",
            project=None,
            den_lead=None,
            roster=["junk"],
            beads=["junk", None],
            eta_map="junk",
            bridge_entries=["junk"],
            channel_rows=["junk"],
            now=NOW,
        )
        assert tree["ok"] is True
        assert tree["nodes"] == []
        assert tree["edges"] == []
        assert tree["closing_soon"] == []
        assert tree["project_name"] is None

    def test_collectors_degrade_without_srv(self):
        assert _ctr._collect_sessions(None, "p", include_archived=False) == []
        assert _ctr._read_config(None) == {}
        assert _ctr._allowed_roots(None) == []
        assert _ctr._allowed_roots({}) == []

    def test_allowed_roots_from_project(self):
        roots = _ctr._allowed_roots({
            "root_cwd": "/base",
            "cwd": "/other",
            "extra_dirs": [{"path": "/extra"}, "/plain", {"dir": "/diry"}, ""],
        })
        assert roots == ["/base", "/extra", "/plain", "/diry"]