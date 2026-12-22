#!/usr/bin/env python3
"""Hermetic HTTP/SSE integration tests for Initiative & System Channels (wp-m2a.2 Phase 2).

Covers, against a real in-process WolfeDen HTTP server plus the fake cross-platform
``bd`` CLI stub from ``tests/test_beads_store.py``:

1. Auth & project fencing on every ``/api/channels*`` route: unauthenticated reads
   and writes -> 401, wrong bearer/human token -> 401 ``invalid_thread_token``,
   human without ``project_id`` -> 400 ``project_id_required``, scoped-agent
   cross-project access -> 403 ``cross_project_denied``, channel management
   restricted to Human/Alpha/Den Lead -> 403 ``alpha_only``, den-lead binding
   creation, pup locks on system/read-only channels -> 403 ``pup_forbidden``.
2. Listing/unread: lazy seeding of a fresh project's system channels, kind/status
   filters, cursors, ``GET /unread`` totals, message query filters (since/before/
   limit/kind) and body validation.
3. Create/sync/PATCH/archive/read: slug + kind validation, reserved slugs,
   wake-policy patching with clamping, archive/unarchive log lines, monotonic
   read cursors, epic reconciliation via ``POST /api/channels/sync``.
4. Slack-style 1-level threading (flattened roots, reply pills, thread views) and
   0-token reactions (sidecar ``reactions.json``, toggles, read-time merge).
5. @mention bounded-delta wakes: zero-wake default, live-seat resolution, alias
   handles, broadcast refusal, self/policy/pup-fence/cap/cooldown suppression,
   hop limit, pulse ``lock_drain`` deferral, paid-route + busy delivery mapping,
   the 10-message/2048-byte delta window, and the wake envelope shape.
6. SSE fan-out on ``_SIDEBAR_SSE_HUB``: channel_created/updated/archived,
   channel_message (with ``reply_summary``), channel_reaction, dedup silence,
   unsubscribe.
7. 0-token Bead hooks: child transition lines threaded per burst, epic channel
   provisioning on create, close-summary archiving, and the no-op guards.
8. 0-token Pulse hooks: boot auto-resume, lock_drain/wind_down transitions,
   clean-skip silence, plus the HTTP ``/api/pulse/status`` and ``/api/pulse/trigger``
   wiring and its restart authorization.
9. Mention resolution + delivery helper statuses, and the passive
   ``[Channels: ...]`` digest header for Alpha/Beta turns.

Hermeticity: everything lives under pytest's ``tmp_path`` (fake bd db, projects
dir, den-lead file, roster, token files, task logs); module globals and
``WOLFEPACK_*`` env vars are patched/saved and restored; the tests._isolation
sandbox is installed before any wolfeden import; the only network use is the
loopback test server. Zero writes to ``~/.wolfepack`` and zero contact with a
live ``:4100``.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import queue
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
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402

from tests.test_beads_store import _FAKE_BD_TEMPLATE, _fake_bead  # noqa: E402


# ---------------------------------------------------------------------------
# Fakes & fixtures
# ---------------------------------------------------------------------------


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
    """Empty approvals registry so nothing reads live state."""

    def list_for_project(self, project_id):
        return []

    def list_all(self, *, project_id=None):
        return []


class _FakePulseService:
    """Controllable Pulse stand-in: status dict + queued trigger results."""

    def __init__(self):
        self.status = {"phase": "idle", "drift_commits": 0}
        self.trigger_results = [{"triggered": False}]
        self.calls = []

    def get_status(self):
        return dict(self.status)

    def trigger_now(self, *, force=False, reason=""):
        self.calls.append({"force": force, "reason": reason})
        if self.trigger_results:
            return dict(self.trigger_results.pop(0))
        return {"triggered": False}


_ROOK_SEAT = {
    "id": "harness:rook-seat",
    "role": "alpha",
    "status": "idle",
    "display_title": "Rook",
    "alpha_handle": "rook",
}

_ROSTER_SEED = [
    {
        "handle": "rook",
        "name": "Rook",
        "aliases": ["torin"],
        "emoji": "🦅",
        "gender": "neutral",
        "traits": ["watchful"],
        "model": "claude-opus",
        "pack_id": "claude",
        "color": "#c0ffee",
    },
    {
        "handle": "sage",
        "name": "Sage",
        "aliases": [],
        "emoji": "🌿",
        "gender": "neutral",
        "traits": ["measured"],
        "model": "claude-opus",
        "pack_id": "claude",
        "color": "#8fbc8f",
    },
    {
        "handle": "finch",
        "name": "Finch",
        "aliases": [],
        "emoji": "🐦",
        "gender": "neutral",
        "traits": ["swift"],
        "model": "claude-sonnet",
        "pack_id": "claude",
        "color": "#f4a460",
    },
]


class _ChannelsHarness:
    """Shared scaffolding: tmp dirs, fake bd, patched module state, HTTP server.

    Mirrors the beads-routes harness but is driven by a pytest ``tmp_path``
    fixture (``start``/``stop`` instead of unittest addCleanup).
    """

    ENV_KEYS = (
        "WOLFEPACK_BD_BIN",
        "WOLFEPACK_PROJECTS_DIR",
        "WOLFEPACK_DEN_LEAD_PATH",
        "WOLFEPACK_PR_BINDINGS_FILE",
        "WOLFEPACK_RUNTIME_TOKENS_PATH",
        "WOLFEPACK_TASKS_LOG_DIR",
        "FAKE_BD_MODE",
    )

    def __init__(self, tmp_path):
        self.tmp = pathlib.Path(tmp_path).resolve() / "chan-http"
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
        os.environ["WOLFEPACK_BD_BIN"] = str(self.bd_script)
        os.environ.pop("FAKE_BD_MODE", None)
        os.environ["WOLFEPACK_PROJECTS_DIR"] = str(self.projects_dir)
        os.environ["WOLFEPACK_DEN_LEAD_PATH"] = str(self.projects_dir / "den-lead.json")
        os.environ["WOLFEPACK_PR_BINDINGS_FILE"] = str(self.tmp / "absent-bindings.json")
        os.environ["WOLFEPACK_RUNTIME_TOKENS_PATH"] = str(self.tmp / "runtime-tokens.json")
        os.environ["WOLFEPACK_TASKS_LOG_DIR"] = str(task_logs)

        self.roster_path = self.tmp / "alphas.json"
        self.roster_path.write_text(
            json.dumps(_ROSTER_SEED, indent=2) + "\n", encoding="utf-8", newline="\n"
        )

        def _patch(target, attr, **kwargs):
            patcher = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(patcher)
            return patcher.start()

        _patch(_server, "WOLFEDEN_CONFIG_PATH", new=self.tmp / "wolfeden.json")
        _patch(_server, "RUNTIME_TOKENS_PATH", new=self.tmp / "runtime-tokens-global.json")
        _patch(_server, "WOLFEDEN_TASKS_PATH", new=self.tmp / "tasks.json")
        _patch(_server, "DEMO_MODE", new=False)
        _patch(_projects, "PROJECTS_PATH", new=self.projects_dir / "projects.json")
        _patch(_projects, "PROJECTS_DIR", new=self.projects_dir)
        _patch(_projects, "DEN_LEAD_PATH", new=self.projects_dir / "den-lead.json")
        _patch(_council, "ALPHAS_PATH", new=self.roster_path)
        _patch(_server, "_compute_spend_guard", return_value={})
        _patch(_server, "_APPROVALS", new=_FakeApprovals())
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)
        self.sessions_mock = _patch(
            _server, "_list_sessions", return_value=[dict(_ROOK_SEAT)]
        )
        self.delivery_mock = _patch(
            _server,
            "_deliver_parent_callback_to_thread",
            new=mock.Mock(return_value=(True, "")),
        )
        self.banner_mock = _patch(
            _server, "_get_pulse_status_for_banner", return_value=None
        )
        self.pulse_fake = _FakePulseService()
        _patch(_server, "_get_pulse_service", return_value=self.pulse_fake)
        self.pr_fake = _FakePrMonitor()
        _patch(_server, "_get_pr_monitor", return_value=self.pr_fake)
        _patch(_server, "_notify_ready_queue_watcher", return_value=None)

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _server._RECENT_LAUNCH_TS[:] = []
        _channels_routes._reset_state()

        self.proj_a = self._mk_project(
            "Repo A", "repo-a", self.repo_a,
            lead_thread_id=_ROOK_SEAT["id"], lead_alpha_handle="rook",
        )
        self.proj_b = self._mk_project("Repo B", "repo-b", self.repo_b)
        self.proj_c = self._mk_project("Repo C", "repo-c", self.repo_c)
        self.pid_a = str(self.proj_a["id"])
        self.pid_b = str(self.proj_b["id"])
        self.pid_c = str(self.proj_c["id"])

        _channels.ensure_system_channels(self.pid_a)
        _channels.ensure_system_channels(self.pid_b)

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
            "127.0.0.1", self.httpd.server_address[1], timeout=15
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

    def _seed_beads(self, rows):
        self.bd_db_path.write_text(
            json.dumps(list(rows), indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        # The beads store caches list/get rows per cwd; a re-seed of the fake db
        # must never be read stale by reconciliation or the channel hooks.
        _beads_store.invalidate_beads_cache()

    def _set_sessions(self, sessions):
        self.sessions_mock.return_value = [dict(s) for s in sessions]

    def _sse(self):
        q = _server._SIDEBAR_SSE_HUB.subscribe()
        assert q is not None, "SSE hub refused the subscription"
        return q

    def _drain(self, q):
        items = []
        while True:
            try:
                items.append(q.get_nowait())
            except queue.Empty:
                return items

    def _chan_events(self, q):
        return [
            (name, payload)
            for (name, payload) in self._drain(q)
            if str(name).startswith("channel_")
        ]

    def _mk_channel(self, slug="research-lab", **extra):
        body = {"project_id": self.pid_a, "slug": slug,
                "title": slug.replace("-", " ").title()}
        body.update(extra)
        status, resp = self._req("POST", "/api/channels", body)
        assert status == 201, resp
        return resp["channel"]

    def _post(self, cid, body, headers=None, **extra):
        payload = {"project_id": self.pid_a, "body": body}
        payload.update(extra)
        return self._req(
            "POST", "/api/channels/" + cid + "/messages", payload, headers=headers
        )

    def _msgs(self, pid, cid, *, include_replies=False):
        return _channels.list_messages(
            pid, cid, include_replies=include_replies
        )["messages"]

    def _bodies(self, pid, cid):
        return [m["body"] for m in self._msgs(pid, cid)]


@pytest.fixture
def h(tmp_path):
    harness = _ChannelsHarness(tmp_path)
    harness.start()
    try:
        yield harness
    finally:
        harness.stop()


# ---------------------------------------------------------------------------
# 1. Auth & project fencing
# ---------------------------------------------------------------------------


class TestChannelAuthAndFencing:
    def test_reads_require_authentication(self, h):
        q = h._q(project_id=h.pid_a)
        status, body = h._req("GET", "/api/channels?" + q, headers={})
        assert status == 401 and body["code"] == "human_auth_required", body
        status, body = h._req(
            "GET", "/api/channels?" + q,
            headers={"Authorization": "Bearer not-a-real-token"},
        )
        assert status == 401 and body["code"] == "invalid_thread_token", body
        status, body = h._req(
            "GET", "/api/channels?" + q,
            headers={"X-WolfeDen-Human-Token": "wrong-human-token"},
        )
        assert status == 401 and body["code"] == "invalid_thread_token", body

    def test_writes_require_authentication(self, h):
        status, body = h._req(
            "POST", "/api/channels", {"project_id": h.pid_a, "slug": "ghost"},
            headers={},
        )
        assert status == 401 and body["code"] == "human_auth_required", body
        status, body = h._req(
            "PATCH", "/api/channels/ch_sys_deploys",
            {"project_id": h.pid_a, "title": "x"}, headers={},
        )
        assert status == 401 and body["code"] == "human_auth_required", body

    def test_human_must_name_project(self, h):
        status, body = h._req("GET", "/api/channels")
        assert status == 400 and body["code"] == "project_id_required", body
        status, body = h._req("GET", "/api/channels/unread")
        assert status == 400 and body["code"] == "project_id_required", body
        status, body = h._req("GET", "/api/channels/ch_sys_deploys")
        assert status == 400 and body["code"] == "project_id_required", body
        status, body = h._req("POST", "/api/channels", {"slug": "no-name"})
        assert status == 400 and body["code"] == "project_id_required", body

    def test_cross_project_denied(self, h):
        tok = h._token("harness:beta-a", project_id=h.pid_a, tier="beta")
        hdrs = h._auth(tok)
        status, body = h._req(
            "GET", "/api/channels?" + h._q(project_id=h.pid_b), headers=hdrs
        )
        assert status == 403 and body["code"] == "cross_project_denied", body
        status, body = h._req(
            "GET",
            "/api/channels/ch_sys_deploys/messages?" + h._q(project_id=h.pid_b),
            headers=hdrs,
        )
        assert status == 403 and body["code"] == "cross_project_denied", body
        status, body = h._req(
            "POST", "/api/channels/ch_sys_deploys/messages",
            {"project_id": h.pid_b, "body": "hello"}, headers=hdrs,
        )
        assert status == 403 and body["code"] == "cross_project_denied", body
        status, body = h._req(
            "GET", "/api/channels/unread?" + h._q(project_id=h.pid_b), headers=hdrs
        )
        assert status == 403 and body["code"] == "cross_project_denied", body

    def test_scoped_agent_defaults_to_own_project(self, h):
        tok = h._token("harness:beta-a", project_id=h.pid_a, tier="beta")
        status, body = h._req("GET", "/api/channels", headers=h._auth(tok))
        assert status == 200 and body["project_id"] == h.pid_a, body
        ids = {c["id"] for c in body["channels"]}
        assert {"ch_sys_ops_pulse", "ch_sys_deploys"} <= ids

    def test_mutations_restricted_to_human_alpha_denlead(self, h):
        for tier in ("beta", "pup"):
            tok = h._token("harness:t-" + tier, project_id=h.pid_a, tier=tier)
            hdrs = h._auth(tok)
            status, body = h._req(
                "POST", "/api/channels",
                {"project_id": h.pid_a, "slug": "no-" + tier}, headers=hdrs,
            )
            assert status == 403 and body["code"] == "alpha_only", (tier, body)
            status, body = h._req(
                "POST", "/api/channels/sync", {"project_id": h.pid_a}, headers=hdrs
            )
            assert status == 403 and body["code"] == "alpha_only", (tier, body)
            status, body = h._req(
                "POST", "/api/channels/ch_sys_deploys/archive",
                {"project_id": h.pid_a}, headers=hdrs,
            )
            assert status == 403 and body["code"] == "alpha_only", (tier, body)
            status, body = h._req(
                "PATCH", "/api/channels/ch_sys_deploys",
                {"project_id": h.pid_a, "title": "x"}, headers=hdrs,
            )
            assert status == 403 and body["code"] == "alpha_only", (tier, body)

    def test_den_lead_binding_may_create(self, h):
        den_path = _projects.DEN_LEAD_PATH
        den_path.write_text(
            json.dumps({"thread_id": "harness:den-x", "alpha_handle": "sage"}),
            encoding="utf-8", newline="\n",
        )
        tok = h._token("harness:den-x", project_id=h.pid_a, tier="den_lead")
        status, body = h._req(
            "POST", "/api/channels",
            {"project_id": h.pid_a, "slug": "den-made", "title": "Den Made"},
            headers=h._auth(tok),
        )
        assert status == 201, body
        assert body["channel"]["created_by"] == "sage"

    def test_pup_locked_channels(self, h):
        tok = h._token("harness:pup-x", project_id=h.pid_a, tier="pup")
        hdrs = h._auth(tok)
        status, body = h._req(
            "POST", "/api/channels/ch_sys_ops_pulse/messages",
            {"project_id": h.pid_a, "body": "hello ops"}, headers=hdrs,
        )
        assert status == 403 and body["code"] == "pup_forbidden", body
        quiet = h._mk_channel(slug="quiet-room", title="Quiet Room")
        status, body = h._req(
            "PATCH", "/api/channels/" + quiet["id"],
            {"project_id": h.pid_a, "read_only_for_pups": True},
        )
        assert status == 200 and body["channel"]["read_only_for_pups"] is True, body
        status, body = h._req(
            "POST", "/api/channels/" + quiet["id"] + "/messages",
            {"project_id": h.pid_a, "body": "hi"}, headers=hdrs,
        )
        assert status == 403 and body["code"] == "pup_forbidden", body
        open_room = h._mk_channel(slug="open-room", title="Open Room")
        status, body = h._req(
            "POST", "/api/channels/" + open_room["id"] + "/messages",
            {"project_id": h.pid_a, "body": "pup here"}, headers=hdrs,
        )
        assert status == 201, body
        assert body["message"]["author"]["role"] == "pup"
        assert body["message"]["author"]["kind"] == "agent"


# ---------------------------------------------------------------------------
# 2. Listing, unread & message queries
# ---------------------------------------------------------------------------


class TestChannelListAndUnread:
    def test_list_lazy_seeds_system_channels(self, h):
        ch_dir = h.projects_dir / h.pid_c / "channels"
        assert not ch_dir.exists()
        status, body = h._req("GET", "/api/channels?" + h._q(project_id=h.pid_c))
        assert status == 200, body
        assert body["project_id"] == h.pid_c
        assert (ch_dir / "index.json").exists()
        by_id = {c["id"]: c for c in body["channels"]}
        assert set(by_id) == {"ch_sys_ops_pulse", "ch_sys_deploys"}
        for rec in by_id.values():
            assert rec["kind"] == "system"
            assert rec["status"] == "active"
            assert rec["read_only_for_pups"] is True
            assert rec["unread_count"] == 0
            assert rec["thread_count"] == 0
            assert rec["wake_policy"]["allow_agent_mentions"] is False
        assert isinstance(body["unread_by_channel"], dict)

    def test_kind_and_status_filters(self, h):
        status, body = h._req(
            "GET", "/api/channels?" + h._q(project_id=h.pid_a, kind="custom")
        )
        assert status == 200 and body["channels"] == []
        cid = h._mk_channel()["id"]
        status, body = h._req(
            "GET", "/api/channels?" + h._q(project_id=h.pid_a, kind="custom")
        )
        assert [c["id"] for c in body["channels"]] == [cid]
        status, body = h._req(
            "GET", "/api/channels?" + h._q(project_id=h.pid_a, kind="system")
        )
        assert len(body["channels"]) == 2
        status, body = h._req(
            "GET", "/api/channels?" + h._q(project_id=h.pid_a, kind="bogus")
        )
        assert status == 400 and body["code"] == "channel_error", body
        status, body = h._req(
            "GET", "/api/channels?" + h._q(project_id=h.pid_a, status="bogus")
        )
        assert status == 400 and body["code"] == "invalid_status", body
        h._req(
            "POST", "/api/channels/" + cid + "/archive",
            {"project_id": h.pid_a, "reason": "test"},
        )
        status, body = h._req(
            "GET", "/api/channels?" + h._q(project_id=h.pid_a, status="active")
        )
        assert cid not in {c["id"] for c in body["channels"]}
        status, body = h._req(
            "GET", "/api/channels?" + h._q(project_id=h.pid_a, status="archived")
        )
        archived_ids = {c["id"] for c in body["channels"]}
        assert cid in archived_ids
        assert all(c["status"] == "archived" for c in body["channels"])

    def test_list_shape_and_unread_counts(self, h):
        cid = h._mk_channel()["id"]
        for i in range(2):
            assert h._post(cid, "note %d" % i)[0] == 201
        tok = h._token("harness:beta-l", project_id=h.pid_a, tier="beta")
        status, body = h._req(
            "GET", "/api/channels?" + h._q(project_id=h.pid_a), headers=h._auth(tok)
        )
        assert status == 200, body
        assert body["unread_by_channel"][cid] == 2
        rec = next(c for c in body["channels"] if c["id"] == cid)
        assert rec["unread_count"] == 2
        assert rec["thread_count"] == 0
        assert rec["last_seq"] == 2
        assert rec["last_message_preview"]
        status, body = h._req("GET", "/api/channels?" + h._q(project_id=h.pid_a))
        human_rec = next(c for c in body["channels"] if c["id"] == cid)
        assert human_rec["unread_count"] == 0  # sender's own cursor advanced

    def test_get_one_channel_and_cursor(self, h):
        status, body = h._req(
            "GET", "/api/channels/ch_sys_deploys?" + h._q(project_id=h.pid_a)
        )
        assert status == 200, body
        assert body["channel"]["id"] == "ch_sys_deploys"
        assert body["cursor"] == {"last_read_seq": 0}
        status, body = h._req(
            "GET", "/api/channels/ch_nope?" + h._q(project_id=h.pid_a)
        )
        assert status == 404 and body["code"] == "channel_not_found", body
        status, body = h._req(
            "POST", "/api/channels/ch_sys_deploys/messages",
            {"project_id": h.pid_a, "body": "hello deploys"},
        )
        assert status == 201, body
        status, body = h._req(
            "GET", "/api/channels/ch_sys_deploys?" + h._q(project_id=h.pid_a)
        )
        assert body["cursor"]["last_read_seq"] == 1

    def test_unread_endpoint(self, h):
        for i in range(2):
            assert h._req(
                "POST", "/api/channels/ch_sys_deploys/messages",
                {"project_id": h.pid_a, "body": "deploy %d" % i},
            )[0] == 201
        tok = h._token("harness:beta-u", project_id=h.pid_a, tier="beta")
        status, body = h._req(
            "GET", "/api/channels/unread?" + h._q(project_id=h.pid_a),
            headers=h._auth(tok),
        )
        assert status == 200, body
        assert body["project_id"] == h.pid_a
        assert body["total_unread"] == 2
        row = next(r for r in body["channels"] if r["id"] == "ch_sys_deploys")
        assert row["unread_count"] == 2
        assert row["cursor_seq"] == 0
        assert row["last_seq"] == 2
        assert row["slug"] == "deploys" and row["kind"] == "system"
        status, body = h._req(
            "GET", "/api/channels/unread?" + h._q(project_id=h.pid_a)
        )
        assert status == 200 and body["total_unread"] == 0

    def test_messages_query_filters(self, h):
        cid = h._mk_channel()["id"]
        base = "/api/channels/" + cid + "/messages"
        for i in range(3):
            assert h._post(cid, "note %d" % i)[0] == 201
        assert h._post(cid, "ack here", kind="ack")[0] == 201
        status, body = h._req("GET", base + "?" + h._q(project_id=h.pid_a))
        assert status == 200, body
        assert body["channel_id"] == cid
        assert [m["seq"] for m in body["messages"]] == [1, 2, 3, 4]
        assert body["last_seq"] == 4 and body["has_more"] is False
        status, body = h._req(
            "GET", base + "?" + h._q(project_id=h.pid_a, since_seq=2)
        )
        assert [m["seq"] for m in body["messages"]] == [3, 4]
        status, body = h._req(
            "GET", base + "?" + h._q(project_id=h.pid_a, before_seq=3)
        )
        assert [m["seq"] for m in body["messages"]] == [1, 2]
        status, body = h._req(
            "GET", base + "?" + h._q(project_id=h.pid_a, limit=2)
        )
        assert [m["seq"] for m in body["messages"]] == [3, 4]
        assert body["has_more"] is True
        status, body = h._req(
            "GET", base + "?" + h._q(project_id=h.pid_a, kind="ack")
        )
        assert [m["seq"] for m in body["messages"]] == [4]
        status, body = h._req(
            "GET", base + "?" + h._q(project_id=h.pid_a, since_seq="abc")
        )
        assert status == 400 and body["code"] == "invalid_query", body
        status, body = h._req(
            "GET", base + "?" + h._q(project_id=h.pid_a, kind="bogus")
        )
        assert status == 400 and body["code"] == "channel_error", body
        status, body = h._req(
            "GET", "/api/channels/ch_nope/messages?" + h._q(project_id=h.pid_a)
        )
        assert status == 404 and body["code"] == "channel_not_found", body

    def test_message_body_validation(self, h):
        cid = h._mk_channel()["id"]
        base = "/api/channels/" + cid + "/messages"
        status, body = h._req("POST", base, {"project_id": h.pid_a})
        assert status == 400 and body["code"] == "body_required", body
        status, body = h._req("POST", base, {"project_id": h.pid_a, "body": "   "})
        assert status == 400 and body["code"] == "body_required", body
        status, body = h._req(
            "POST", base, {"project_id": h.pid_a, "body": "x", "kind": "bogus"}
        )
        assert status == 400 and body["code"] == "channel_error", body
        status, body = h._req(
            "POST", base, {"project_id": h.pid_a, "body": "y" * 4001}
        )
        assert status == 400 and body["code"] == "channel_error", body
        status, body = h._req(
            "POST", "/api/channels/ch_nope/messages",
            {"project_id": h.pid_a, "body": "hi"},
        )
        assert status == 404 and body["code"] == "channel_not_found", body


# ---------------------------------------------------------------------------
# 3. Create / sync / PATCH / archive / read
# ---------------------------------------------------------------------------


class TestChannelCreateSyncPatchArchive:
    def test_create_channel_validation(self, h):
        status, body = h._req(
            "POST", "/api/channels", {"project_id": h.pid_a, "slug": "ops-pulse"}
        )
        assert status == 409 and body["code"] == "channel_conflict", body
        status, body = h._req(
            "POST", "/api/channels", {"project_id": h.pid_a, "slug": "init-x"}
        )
        assert status == 409 and body["code"] == "channel_conflict", body
        status, body = h._req("POST", "/api/channels", {"project_id": h.pid_a})
        assert status == 400 and body["code"] == "slug_required", body
        status, body = h._req(
            "POST", "/api/channels",
            {"project_id": h.pid_a, "slug": "x", "kind": "system"},
        )
        assert status == 400 and body["code"] == "invalid_kind", body
        status, body = h._req(
            "POST", "/api/channels", {"project_id": h.pid_a, "slug": "Bad Slug!"}
        )
        assert status == 400 and body["code"] == "channel_error", body
        rec = h._mk_channel(slug="research-lab", title="Research Lab", topic="papers")
        assert rec["id"] == "ch_research_lab"
        assert rec["kind"] == "custom" and rec["status"] == "active"
        assert rec["read_only_for_pups"] is False
        assert rec["created_by"] == "human"
        assert rec["display_name"] == "#research-lab"
        assert rec["topic"] == "papers"
        assert not rec.get("initiative_id")
        status, body = h._req(
            "POST", "/api/channels",
            {"project_id": h.pid_a, "slug": "research-lab"},
        )
        assert status == 409 and body["code"] == "channel_conflict", body

    def test_patch_channel(self, h):
        cid = h._mk_channel()["id"]
        status, body = h._req("PATCH", "/api/channels/" + cid, {
            "project_id": h.pid_a, "title": "Research & Lab",
            "display_name": "#rlab", "topic": "papers", "pinned_summary": "p" * 300,
        })
        assert status == 200, body
        rec = body["channel"]
        assert rec["title"] == "Research & Lab"
        assert rec["display_name"] == "#rlab"
        assert 0 < len(rec["pinned_summary"]) <= 280
        status, body = h._req("PATCH", "/api/channels/" + cid, {
            "project_id": h.pid_a,
            "wake_policy": {"cooldown_sec": 99999, "allow_pup_mentions": True},
        })
        assert status == 200, body
        policy = body["channel"]["wake_policy"]
        assert policy["cooldown_sec"] == 3600  # clamped to the documented bound
        assert policy["allow_pup_mentions"] is True
        assert policy["allow_agent_mentions"] is True
        status, body = h._req(
            "PATCH", "/api/channels/" + cid, {"project_id": h.pid_a}
        )
        assert status == 400 and body["code"] == "no_updates", body
        status, body = h._req(
            "PATCH", "/api/channels/" + cid, {"project_id": h.pid_a, "nope": 1}
        )
        assert status == 400 and body["code"] == "no_updates", body
        status, body = h._req(
            "PATCH", "/api/channels/" + cid,
            {"project_id": h.pid_a, "wake_policy": {"bogus": 1}},
        )
        assert status == 400 and body["code"] == "channel_error", body
        status, body = h._req(
            "PATCH", "/api/channels/ch_nope",
            {"project_id": h.pid_a, "title": "x"},
        )
        assert status == 404 and body["code"] == "channel_not_found", body

    def test_archive_and_unarchive(self, h):
        cid = h._mk_channel()["id"]
        status, body = h._req(
            "POST", "/api/channels/" + cid + "/archive",
            {"project_id": h.pid_a, "reason": "done for now"},
        )
        assert status == 200, body
        rec = body["channel"]
        assert rec["status"] == "archived" and rec["archived_at"]
        assert "Channel #research-lab archived by human: done for now" in h._bodies(
            h.pid_a, cid
        )
        status, body = h._post(cid, "hello?")
        assert status == 409 and body["code"] == "channel_archived", body
        status, body = h._req(
            "POST", "/api/channels/" + cid + "/archive",
            {"project_id": h.pid_a, "archived": False},
        )
        assert status == 200 and body["channel"]["status"] == "active", body
        assert "Channel #research-lab restored by human" in h._bodies(h.pid_a, cid)
        status, body = h._req(
            "POST", "/api/channels/ch_sys_deploys/archive", {"project_id": h.pid_a}
        )
        assert status == 400 and body["code"] == "channel_error", body
        status, body = h._req(
            "POST", "/api/channels/ch_nope/archive", {"project_id": h.pid_a}
        )
        assert status == 404 and body["code"] == "channel_not_found", body

    def test_read_endpoint(self, h):
        cid = h._mk_channel()["id"]
        assert h._post(cid, "one")[0] == 201
        assert h._post(cid, "two")[0] == 201
        tok = h._token("harness:beta-r", project_id=h.pid_a, tier="beta")
        hdrs = h._auth(tok)
        status, body = h._req(
            "POST", "/api/channels/" + cid + "/read",
            {"project_id": h.pid_a, "seq": 1}, headers=hdrs,
        )
        assert status == 200 and body["last_read_seq"] == 1, body
        status, body = h._req(
            "POST", "/api/channels/" + cid + "/read",
            {"project_id": h.pid_a}, headers=hdrs,
        )
        assert status == 200 and body["last_read_seq"] == 2, body
        status, body = h._req(
            "POST", "/api/channels/" + cid + "/read",
            {"project_id": h.pid_a, "seq": 1}, headers=hdrs,
        )
        assert body["last_read_seq"] == 2  # monotonic, never moves backward
        status, body = h._req(
            "POST", "/api/channels/" + cid + "/read",
            {"project_id": h.pid_a, "seq": "abc"}, headers=hdrs,
        )
        assert status == 400 and body["code"] == "invalid_seq", body
        status, body = h._req(
            "POST", "/api/channels/ch_nope/read",
            {"project_id": h.pid_a}, headers=hdrs,
        )
        assert status == 404 and body["code"] == "channel_not_found", body
        status, body = h._req(
            "GET", "/api/channels/unread?" + h._q(project_id=h.pid_a), headers=hdrs
        )
        assert body["total_unread"] == 0

    def test_sync_endpoint(self, h):
        q = h._sse()
        h._seed_beads([
            _fake_bead(
                "wp-t9", issue_type="epic", labels=["initiative"],
                title="Initiative wp-t9",
            ),
        ])
        status, body = h._req("POST", "/api/channels/sync", {"project_id": h.pid_a})
        assert status == 200, body
        assert [c["id"] for c in body["created"]] == ["ch_init_wp-t9"]
        assert body["archived"] == [] and body["reopened"] == []
        events = h._chan_events(q)
        assert [name for name, _ in events] == ["channel_created"]
        assert events[0][1]["channel"]["id"] == "ch_init_wp-t9"
        # Second sync is a no-op.
        status, body = h._req("POST", "/api/channels/sync", {"project_id": h.pid_a})
        assert body["created"] == []
        assert body["archived"] == [] and body["reopened"] == []
        # Closing the epic archives the channel on the next sync.
        h._seed_beads([
            _fake_bead(
                "wp-t9", status="closed", issue_type="epic",
                labels=["initiative"], title="Initiative wp-t9",
            ),
        ])
        status, body = h._req("POST", "/api/channels/sync", {"project_id": h.pid_a})
        assert [c["id"] for c in body["archived"]] == ["ch_init_wp-t9"]
        assert body["created"] == [] and body["reopened"] == []
        events = h._chan_events(q)
        assert [name for name, _ in events] == ["channel_archived"]
        assert events[0][1]["status"] == "archived"
        # Reopening restores it.
        h._seed_beads([
            _fake_bead(
                "wp-t9", issue_type="epic", labels=["initiative"],
                title="Initiative wp-t9",
            ),
        ])
        status, body = h._req("POST", "/api/channels/sync", {"project_id": h.pid_a})
        assert [c["id"] for c in body["reopened"]] == ["ch_init_wp-t9"]
        msgs = h._bodies(h.pid_a, "ch_init_wp-t9")
        assert "Initiative wp-t9 closed — archiving channel." in msgs
        assert "Initiative reopened — channel restored" in msgs


# ---------------------------------------------------------------------------
# 4. Threading & reactions
# ---------------------------------------------------------------------------


class TestChannelThreadingAndReactions:
    def test_reply_flattening_and_errors(self, h):
        cid = h._mk_channel()["id"]
        base = "/api/channels/" + cid + "/messages"
        m1 = h._post(cid, "root message")[1]["message"]
        m2 = h._post(cid, "first reply", reply_to_msg_id=m1["id"])[1]["message"]
        m3 = h._post(cid, "reply to reply", reply_to_msg_id=m2["id"])[1]["message"]
        assert m1["thread_root_id"] is None and m1["reply_to_msg_id"] is None
        assert m2["thread_root_id"] == m1["id"]
        assert m2["reply_to_msg_id"] == m1["id"]
        # 1-level threading: a reply to a reply keeps the ORIGINAL root.
        assert m3["thread_root_id"] == m1["id"]
        assert m3["reply_to_msg_id"] == m2["id"]
        # An explicit root matching the flattened root is fine.
        m4 = h._post(
            cid, "explicit root", reply_to_msg_id=m1["id"], thread_root_id=m1["id"]
        )[1]["message"]
        assert m4["thread_root_id"] == m1["id"]
        # Unknown reply target / root.
        status, body = h._req("POST", base, {
            "project_id": h.pid_a, "body": "x", "reply_to_msg_id": "cmsg_nope",
        })
        assert status == 400 and body["code"] == "channel_error", body
        status, body = h._req("POST", base, {
            "project_id": h.pid_a, "body": "x", "thread_root_id": "cmsg_nope",
        })
        assert status == 400 and body["code"] == "channel_error", body
        # Explicit root conflicting with the flattened root.
        m5 = h._post(cid, "second root")[1]["message"]
        status, body = h._req("POST", base, {
            "project_id": h.pid_a, "body": "x",
            "reply_to_msg_id": m2["id"], "thread_root_id": m5["id"],
        })
        assert status == 400 and body["code"] == "channel_error", body

    def test_thread_views(self, h):
        cid = h._mk_channel()["id"]
        m1 = h._post(cid, "root")[1]["message"]
        h._post(cid, "reply a", reply_to_msg_id=m1["id"])
        h._post(cid, "reply b", reply_to_msg_id=m1["id"])
        base = "/api/channels/" + cid + "/messages"
        status, body = h._req("GET", base + "?" + h._q(project_id=h.pid_a))
        assert status == 200
        # Default view: top-level only, with the thread pill on the root.
        assert [m["id"] for m in body["messages"]] == [m1["id"]]
        pill = body["messages"][0]
        assert pill["reply_count"] == 2
        assert pill["reply_authors"] == ["Human"]
        assert pill["last_reply_at"]
        assert pill["reactions"] == {}
        status, body = h._req(
            "GET", base + "?" + h._q(project_id=h.pid_a, include_replies=1)
        )
        assert [m["body"] for m in body["messages"]] == ["root", "reply a", "reply b"]
        assert "reply_count" not in body["messages"][1]
        status, body = h._req(
            "GET",
            base + "?" + h._q(project_id=h.pid_a, thread_root_id=m1["id"]),
        )
        assert [m["body"] for m in body["messages"]] == ["root", "reply a", "reply b"]
        status, body = h._req(
            "GET",
            base + "?" + h._q(project_id=h.pid_a, thread_root_id="cmsg_nope"),
        )
        assert status == 400 and body["code"] == "channel_error", body
        status, body = h._req("GET", "/api/channels?" + h._q(project_id=h.pid_a))
        rec = next(c for c in body["channels"] if c["id"] == cid)
        assert rec["thread_count"] == 1

    def test_roster_enrichment_at_read_time(self, h):
        cid = h._mk_channel()["id"]
        base = "/api/channels/" + cid + "/messages"
        # A legacy token (alias handle) with no live roster entry of its own.
        tok = h._token(
            "harness:legacy-1", project_id=h.pid_a, tier="beta", alpha_handle="torin"
        )
        status, body = h._req(
            "POST", base,
            {"project_id": h.pid_a, "body": "legacy hello"}, headers=h._auth(tok),
        )
        assert status == 201, body
        stored = body["message"]["author"]
        assert stored["handle"] == "torin"
        assert stored["display_name"] == "Torin"
        assert "avatar_emoji" not in stored
        # The JSONL history is never rewritten.
        raw = h._msgs(h.pid_a, cid)[0]["author"]
        assert raw["display_name"] == "Torin"
        assert "avatar_emoji" not in raw
        # GET overlays the live roster (Sable's §5.2 refinement).
        status, body = h._req("GET", base + "?" + h._q(project_id=h.pid_a))
        author = body["messages"][0]["author"]
        assert author["handle"] == "torin"
        assert author["display_name"] == "Rook"
        assert author["avatar_emoji"] == "🦅"
        # Human authors pass through untouched.
        h._post(cid, "human hi")
        status, body = h._req("GET", base + "?" + h._q(project_id=h.pid_a))
        last = body["messages"][-1]["author"]
        assert last["kind"] == "human" and last["display_name"] == "Human"
        assert "avatar_emoji" not in last
        # Reply pills are enriched too.
        root = h._post(cid, "root for legacy reply")[1]["message"]
        assert h._req("POST", base, {
            "project_id": h.pid_a, "body": "reply from legacy",
            "reply_to_msg_id": root["id"],
        }, headers=h._auth(tok))[0] == 201
        status, body = h._req(
            "GET", base + "?" + h._q(project_id=h.pid_a, include_replies=1)
        )
        root_view = next(
            m for m in body["messages"] if m["body"] == "root for legacy reply"
        )
        assert root_view["reply_authors"] == ["Rook"]

    def test_reactions_toggle_sidecar_and_merge(self, h):
        cid = h._mk_channel()["id"]
        base = "/api/channels/" + cid + "/messages"
        mid = h._post(cid, "react to me")[1]["message"]["id"]
        react_url = "/api/channels/" + cid + "/react"
        status, body = h._req("POST", react_url, {
            "project_id": h.pid_a, "msg_id": mid, "emoji": "👍",
        })
        assert status == 200, body
        assert body["added"] is True
        assert body["actors"] == ["human"]
        assert body["reactions"] == {"👍": ["human"]}
        # The sidecar file holds the durable state.
        sidecar = h.projects_dir / h.pid_a / "channels" / "reactions.json"
        assert sidecar.exists()
        data = json.loads(sidecar.read_text(encoding="utf-8"))
        assert data["reactions"][cid][mid]["👍"] == ["human"]
        # A second actor adds.
        tok = h._token("harness:beta-x", project_id=h.pid_a, tier="beta")
        status, body = h._req("POST", react_url, {
            "project_id": h.pid_a, "msg_id": mid, "emoji": "👍",
        }, headers=h._auth(tok))
        assert body["added"] is True
        assert sorted(body["actors"]) == sorted(["human", "harness:beta-x"])
        # The same actor toggles off.
        status, body = h._req("POST", react_url, {
            "project_id": h.pid_a, "msg_id": mid, "emoji": "👍",
        }, headers=h._auth(tok))
        assert body["added"] is False and body["actors"] == ["human"]
        # Human toggles off -> the message's reaction map empties.
        status, body = h._req("POST", react_url, {
            "project_id": h.pid_a, "msg_id": mid, "emoji": "👍",
        })
        assert body["added"] is False and body["actors"] == []
        assert body["reactions"] == {}
        # GET merges reactions back onto the message.
        status, body = h._req("POST", react_url, {
            "project_id": h.pid_a, "msg_id": mid, "emoji": "🎉",
        })
        assert body["added"] is True
        status, body = h._req("GET", base + "?" + h._q(project_id=h.pid_a))
        assert body["messages"][0]["reactions"] == {"🎉": ["human"]}
        # Error mapping.
        status, body = h._req("POST", react_url, {
            "project_id": h.pid_a, "msg_id": "cmsg_nope", "emoji": "👍",
        })
        assert status == 404 and body["code"] == "channel_not_found", body
        status, body = h._req("POST", react_url, {
            "project_id": h.pid_a, "emoji": "👍",
        })
        assert status == 400 and body["code"] == "reaction_required", body
        status, body = h._req("POST", react_url, {
            "project_id": h.pid_a, "msg_id": mid,
        })
        assert status == 400 and body["code"] == "reaction_required", body
        status, body = h._req("POST", "/api/channels/ch_nope/react", {
            "project_id": h.pid_a, "msg_id": mid, "emoji": "👍",
        })
        assert status == 404 and body["code"] == "channel_not_found", body


# ---------------------------------------------------------------------------
# 5. @mention bounded-delta wakes
# ---------------------------------------------------------------------------


class TestChannelMentionWakes:
    def test_zero_wake_default(self, h):
        cid = h._mk_channel()["id"]
        status, body = h._post(cid, "standup notes, nothing urgent")
        assert status == 201, body
        assert body["wakes"] == []
        assert body["message"]["wake_results"] == []
        assert body["message"]["mentions"] == []
        h.delivery_mock.assert_not_called()

    def test_mention_wakes_live_alpha_seat(self, h):
        cid = h._mk_channel()["id"]
        status, body = h._post(cid, "@rook can you review the draft?")
        assert status == 201, body
        wakes = body["wakes"]
        assert len(wakes) == 1
        w = wakes[0]
        assert w["handle"] == "rook"
        assert w["status"] == "woken"
        assert w["target_thread_id"] == "harness:rook-seat"
        assert w["hop_count"] == 1
        assert w["delta_count"] >= 1 and w["delta_bytes"] > 0
        assert body["message"]["wake_results"][0]["status"] == "woken"
        h.delivery_mock.assert_called_once()
        delivered_tid, delivered_prompt = h.delivery_mock.call_args[0]
        assert delivered_tid == "harness:rook-seat"
        assert delivered_prompt.startswith(
            "[Channel Mention | #research-lab | hop: 1/2 | delta: 1/1 msgs ("
        )
        assert "[#1 " in delivered_prompt
        assert "Human]: @rook can you review the draft?" in delivered_prompt
        assert "Pinned: " not in delivered_prompt
        assert delivered_prompt.endswith(
            "Reply to channel (0 tokens unless you @mention): "
            "POST /api/channels/%s/messages" % cid
        )
        assert len(delivered_prompt.encode("utf-8")) <= 4096

    def test_alias_mention_resolves_same_seat(self, h):
        cid = h._mk_channel()["id"]
        status, body = h._post(cid, "@torin please weigh in")
        assert status == 201
        w = body["wakes"][0]
        assert w["handle"] == "torin" and w["status"] == "woken"
        assert w["target_thread_id"] == "harness:rook-seat"

    def test_unknown_handle_no_delivery(self, h):
        cid = h._mk_channel()["id"]
        status, body = h._post(cid, "@nobody there")
        assert status == 201
        w = body["wakes"][0]
        assert w["handle"] == "nobody" and w["status"] == "unknown_handle"
        assert "nobody" in w.get("reason", "")
        assert "target_thread_id" not in w
        h.delivery_mock.assert_not_called()

    def test_broadcast_handles_never_wake(self, h):
        cid = h._mk_channel()["id"]
        status, body = h._post(cid, "@all standup in 5 @everyone @here too")
        assert status == 201
        statuses = [(w["handle"], w["status"]) for w in body["wakes"]]
        assert statuses == [
            ("all", "ignored_broadcast"),
            ("everyone", "ignored_broadcast"),
            ("here", "ignored_broadcast"),
        ]
        h.delivery_mock.assert_not_called()

    def test_self_mention_suppressed(self, h):
        cid = h._mk_channel()["id"]
        tok = h._token(
            "harness:rook-seat", project_id=h.pid_a, tier="alpha", alpha_handle="rook"
        )
        status, body = h._post(
            cid, "@rook reminder to self", headers=h._auth(tok)
        )
        assert status == 201
        w = body["wakes"][0]
        assert w["status"] == "suppressed_self"
        assert w["target_thread_id"] == "harness:rook-seat"
        h.delivery_mock.assert_not_called()

    def test_cooldown_and_human_bypass(self, h):
        cid = h._mk_channel()["id"]
        tok_a = h._token("harness:beta-a", project_id=h.pid_a, tier="beta")
        tok_b = h._token("harness:beta-b", project_id=h.pid_a, tier="beta")
        status, body = h._post(cid, "@rook first", headers=h._auth(tok_a))
        assert body["wakes"][0]["status"] == "woken"
        status, body = h._post(cid, "@rook second", headers=h._auth(tok_b))
        w = body["wakes"][0]
        assert w["status"] == "suppressed_cooldown"
        assert w["target_thread_id"] == "harness:rook-seat"
        assert 1 <= w["retry_after_sec"] <= 30
        status, body = h._post(cid, "@rook third")  # human bypasses cooldown
        assert body["wakes"][0]["status"] == "woken"
        assert h.delivery_mock.call_count == 2

    def test_pup_fence_suppresses_wake(self, h):
        cid = h._mk_channel()["id"]
        tok = h._token("harness:pup-w", project_id=h.pid_a, tier="pup")
        status, body = h._post(
            cid, "@rook blocked on this", headers=h._auth(tok)
        )
        assert status == 201
        w = body["wakes"][0]
        assert w["status"] == "suppressed_pup_fence"
        assert w["target_thread_id"] == "harness:rook-seat"
        h.delivery_mock.assert_not_called()

    def test_fanout_cap_two_agents(self, h):
        h._set_sessions([
            dict(_ROOK_SEAT),
            {"id": "harness:sage-seat", "role": "alpha", "status": "idle",
             "display_title": "Sage", "alpha_handle": "sage",
             "project_id": h.pid_a},
            {"id": "harness:finch-seat", "role": "alpha", "status": "idle",
             "display_title": "Finch", "alpha_handle": "finch",
             "project_id": h.pid_a},
        ])
        cid = h._mk_channel()["id"]
        tok = h._token("harness:beta-cap", project_id=h.pid_a, tier="beta")
        status, body = h._post(
            cid, "@rook one @sage two @finch three", headers=h._auth(tok)
        )
        assert status == 201, body
        got = [(w["handle"], w["status"]) for w in body["wakes"]]
        assert got == [
            ("rook", "woken"),
            ("sage", "woken"),
            ("finch", "suppressed_mention_cap"),
        ]
        assert h.delivery_mock.call_count == 2

    def test_suppress_wake_and_kind_gate(self, h):
        cid = h._mk_channel()["id"]
        status, body = h._post(cid, "@rook quiet please", suppress_wake=True)
        assert status == 201
        assert body["wakes"] == [{"handle": "rook", "status": "suppressed_no_wake"}]
        status, body = h._post(cid, "@rook quiet again", no_wake=True)
        assert body["wakes"] == [{"handle": "rook", "status": "suppressed_no_wake"}]
        status, body = h._post(cid, "@rook ack only", kind="ack")
        assert status == 201
        assert body["wakes"] == [{"handle": "rook", "status": "suppressed_no_wake"}]
        h.delivery_mock.assert_not_called()
        status, body = h._post(cid, "@rook loud now")
        assert body["wakes"][0]["status"] == "woken"
        assert h.delivery_mock.call_count == 1

    def test_delivery_failure_mapping(self, h):
        cid = h._mk_channel()["id"]
        # Paid-route refusal (wp-4y0.30 gate) maps to skipped_paid_route_blocked.
        h.delivery_mock.return_value = (False, "paid route blocked: requires confirmation")
        status, body = h._post(cid, "@rook paid?")
        w = body["wakes"][0]
        assert w["status"] == "skipped_paid_route_blocked"
        assert w["target_thread_id"] == "harness:rook-seat"
        # Any other refusal maps to callback_blocked.
        h.delivery_mock.return_value = (False, "session busy")
        status, body = h._post(cid, "@rook busy?")
        assert body["wakes"][0]["status"] == "callback_blocked"
        # A busy session raising RuntimeError also maps to callback_blocked.
        h.delivery_mock.side_effect = RuntimeError("runtime busy")
        status, body = h._post(cid, "@rook again?")
        assert body["wakes"][0]["status"] == "callback_blocked"
        assert "runtime busy" in body["wakes"][0]["reason"]
        h.delivery_mock.side_effect = None
        # Failed deliveries never advance the cooldown cursor: 3 attempts total.
        assert h.delivery_mock.call_count == 3
        # The direct helper without srv reports delivery unavailable.
        res = _channels_routes.wake_channel_target(
            target_thread_id="harness:x", prompt="p",
            channel={}, message={}, hop_count=1,
        )
        assert res == {
            "ok": False, "status": "wake_failed", "reason": "delivery unavailable",
        }

    def test_lock_drain_defers_wakes(self, h):
        h.banner_mock.return_value = {"phase": "lock_drain"}
        cid = h._mk_channel()["id"]
        status, body = h._post(cid, "@rook during drain")
        assert status == 201
        assert body["wakes"] == [{"handle": "rook", "status": "deferred_pulse_drain"}]
        h.delivery_mock.assert_not_called()
        # The message still lands while the drain gate is up.
        assert body["message"]["seq"] == 1

    def test_system_channel_policy(self, h):
        tok = h._token("harness:beta-s", project_id=h.pid_a, tier="beta")
        status, body = h._req(
            "POST", "/api/channels/ch_sys_ops_pulse/messages",
            {"project_id": h.pid_a, "body": "@rook ops question?"},
            headers=h._auth(tok),
        )
        assert status == 201, body
        w = body["wakes"][0]
        assert w["status"] == "suppressed_policy"
        assert w["target_thread_id"] == "harness:rook-seat"
        status, body = h._req(
            "POST", "/api/channels/ch_sys_ops_pulse/messages",
            {"project_id": h.pid_a, "body": "@rook ops question again?"},
        )
        assert body["wakes"][0]["status"] == "woken"  # human bypasses policy
        assert h.delivery_mock.call_count == 1

    def test_hop_limit(self, h):
        cid = h._mk_channel()["id"]
        status, body = h._req("PATCH", "/api/channels/" + cid, {
            "project_id": h.pid_a, "wake_policy": {"max_hops": 0},
        })
        assert status == 200 and body["channel"]["wake_policy"]["max_hops"] == 0, body
        tok = h._token("harness:beta-h", project_id=h.pid_a, tier="beta")
        status, body = h._post(cid, "@rook too deep", headers=h._auth(tok))
        assert body["wakes"] == [{"handle": "rook", "status": "suppressed_hop_limit"}]
        h.delivery_mock.assert_not_called()

    def test_bounded_delta_window(self, h):
        cid = h._mk_channel()["id"]
        for i in range(12):
            assert h._post(cid, "filler %02d" % i)[0] == 201
        status, body = h._post(cid, "@rook final")
        w = body["wakes"][0]
        assert w["status"] == "woken"
        assert w["delta_count"] == 10  # newest 10 of 13 unread
        assert w["delta_bytes"] <= 2048
        delivered = h.delivery_mock.call_args[0][1]
        assert "delta: 10/13 msgs (" in delivered
        assert "[#13 " in delivered  # the trigger line is always present
        assert "[#3 " not in delivered  # oldest trimmed out of the window

    def test_archived_channel_post_409(self, h):
        cid = h._mk_channel()["id"]
        assert h._req(
            "POST", "/api/channels/" + cid + "/archive", {"project_id": h.pid_a}
        )[0] == 200
        status, body = h._post(cid, "@rook hello?")
        assert status == 409 and body["code"] == "channel_archived", body
        h.delivery_mock.assert_not_called()


# ---------------------------------------------------------------------------
# 6. SSE fan-out
# ---------------------------------------------------------------------------


class TestChannelSSE:
    def test_lifecycle_events(self, h):
        q = h._sse()
        status, body = h._req("POST", "/api/channels", {
            "project_id": h.pid_a, "slug": "research-lab", "title": "Research Lab",
        })
        assert status == 201, body
        events = h._chan_events(q)
        assert len(events) == 1 and events[0][0] == "channel_created"
        assert events[0][1]["project_id"] == h.pid_a
        assert events[0][1]["channel"]["id"] == "ch_research_lab"
        cid = "ch_research_lab"
        status, body = h._req("PATCH", "/api/channels/" + cid, {
            "project_id": h.pid_a, "title": "Renamed",
        })
        assert status == 200
        events = h._chan_events(q)
        assert len(events) == 1 and events[0][0] == "channel_updated"
        assert events[0][1]["channel"]["title"] == "Renamed"
        status, body = h._req("POST", "/api/channels/" + cid + "/archive", {
            "project_id": h.pid_a, "reason": "bye",
        })
        assert status == 200
        events = h._chan_events(q)
        assert len(events) == 1 and events[0][0] == "channel_archived"
        payload = events[0][1]
        assert payload["project_id"] == h.pid_a
        assert payload["channel_id"] == cid
        assert payload["slug"] == "research-lab"
        assert payload["status"] == "archived" and payload["archived_at"]

    def test_message_events_and_reply_summary(self, h):
        cid = h._mk_channel()["id"]
        q = h._sse()  # subscribe after creation: this test tracks message events only
        status, body = h._post(cid, "plain post")
        assert status == 201
        events = h._chan_events(q)
        assert len(events) == 1 and events[0][0] == "channel_message"
        payload = events[0][1]
        assert payload["project_id"] == h.pid_a
        assert payload["channel_id"] == cid
        assert payload["slug"] == "research-lab"
        assert payload["message"]["id"] == body["message"]["id"]
        assert "reply_summary" not in payload  # not threaded
        m1 = body["message"]
        h._post(cid, "a reply", reply_to_msg_id=m1["id"])
        events = h._chan_events(q)
        assert len(events) == 1
        summary = events[0][1]["reply_summary"]
        assert summary["thread_root_id"] == m1["id"]
        assert summary["reply_count"] == 1
        m2 = h._post(cid, "another reply", reply_to_msg_id=m1["id"])[1]["message"]
        events = h._chan_events(q)
        summary = events[0][1]["reply_summary"]
        assert summary["reply_count"] == 2
        assert summary["last_reply_at"] == m2["ts"]
        # A deduped repost is 200 and publishes nothing.
        first = h._post(cid, "redeploy event", dedup_key="dep-1")
        assert first[0] == 201 and first[1]["deduped"] is False
        h._drain(q)  # consume the channel_message from the first post
        again = h._post(cid, "redeploy event", dedup_key="dep-1")
        assert again[0] == 200 and again[1]["deduped"] is True
        assert again[1]["message"]["id"] == first[1]["message"]["id"]
        assert again[1]["wakes"] == []
        assert h._chan_events(q) == []

    def test_reaction_event(self, h):
        cid = h._mk_channel()["id"]
        q = h._sse()  # subscribe after creation: this test tracks reaction events only
        mid = h._post(cid, "react me")[1]["message"]["id"]
        status, body = h._req("POST", "/api/channels/" + cid + "/react", {
            "project_id": h.pid_a, "msg_id": mid, "emoji": "👍",
        })
        assert status == 200
        events = h._chan_events(q)
        names = [name for name, _ in events]
        assert names == ["channel_message", "channel_reaction"]
        payload = events[-1][1]
        assert payload["project_id"] == h.pid_a
        assert payload["channel_id"] == cid
        assert payload["msg_id"] == mid
        assert payload["reactions"] == {"👍": ["human"]}

    def test_unsubscribe_silences(self, h):
        q = h._sse()
        _server._SIDEBAR_SSE_HUB.unsubscribe(q)
        cid = h._mk_channel()["id"]
        h._post(cid, "after unsubscribe")
        assert h._drain(q) == []


# ---------------------------------------------------------------------------
# 7. Bead lifecycle hooks (0 tokens)
# ---------------------------------------------------------------------------


class TestChannelBeadHooks:
    def test_child_transition_lines_threaded(self, h):
        h._seed_beads([
            _fake_bead(
                "wp-t1", issue_type="epic", labels=["initiative"],
                title="Initiative wp-t1",
            ),
            _fake_bead("bd-0002", depends_on=["wp-t1"]),
        ])
        status, body = h._req("PATCH", "/api/beads/bd-0002", {
            "project_id": h.pid_a, "status": "in_progress", "assignee": "sage",
        })
        assert status == 200, body
        cid = "ch_init_wp-t1"
        status, body = h._req(
            "GET", "/api/channels/" + cid + "?" + h._q(project_id=h.pid_a)
        )
        assert status == 200, body
        assert body["channel"]["kind"] == "initiative"
        assert body["channel"]["initiative_id"] == "wp-t1"
        msgs = h._msgs(h.pid_a, cid, include_replies=True)
        assert msgs[0]["body"] == (
            "Channel provisioned for Initiative wp-t1: Initiative wp-t1"
        )
        assert msgs[0]["kind"] == "system"
        assert msgs[1]["body"] == "● bd-0002 [P2] open -> in_progress (claimed by sage)"
        assert msgs[1]["kind"] == "bead_event"
        assert msgs[1]["author"]["kind"] == "system"
        assert msgs[1]["thread_root_id"] is None  # first burst line posts flat
        # Closing the child threads under the first event line.
        status, body = h._req("POST", "/api/beads/bd-0002/close", {
            "project_id": h.pid_a, "reason": "shipped",
        })
        assert status == 200, body
        msgs = h._msgs(h.pid_a, cid, include_replies=True)
        assert len(msgs) == 3
        assert msgs[2]["body"] == "✓ bd-0002 closed — shipped"
        assert msgs[2]["kind"] == "bead_event"
        assert msgs[2]["thread_root_id"] == msgs[1]["id"]
        assert msgs[2]["reply_to_msg_id"] == msgs[1]["id"]

    def test_epic_create_via_http_provisions_channel(self, h):
        q = h._sse()
        status, body = h._req("POST", "/api/beads", {
            "project_id": h.pid_a, "title": "Initiative Channels",
            "issue_type": "epic", "labels": ["initiative"],
        })
        assert status == 201, body
        bead = body["bead"]
        assert bead["id"] == "bd-0001"
        assert bead["issue_type"] == "epic"
        cid = "ch_init_bd-0001"
        status, body = h._req(
            "GET", "/api/channels/" + cid + "?" + h._q(project_id=h.pid_a)
        )
        assert status == 200, body
        assert body["channel"]["initiative_id"] == "bd-0001"
        msgs = h._msgs(h.pid_a, cid)
        assert len(msgs) == 1
        assert msgs[0]["body"] == (
            "Channel provisioned for Initiative bd-0001: Initiative Channels"
        )
        assert msgs[0]["kind"] == "system"
        events = h._chan_events(q)
        assert len(events) == 1 and events[0][0] == "channel_created"
        assert events[0][1]["channel"]["id"] == cid

    def test_child_created_with_deps_gets_line(self, h):
        h._seed_beads([
            _fake_bead(
                "wp-t1", issue_type="epic", labels=["initiative"],
                title="Initiative wp-t1",
            ),
        ])
        status, body = h._req("POST", "/api/beads", {
            "project_id": h.pid_a, "title": "Child task", "deps": ["wp-t1"],
        })
        assert status == 201, body
        assert body["bead"]["id"] == "bd-0002"
        msgs = h._msgs(h.pid_a, "ch_init_wp-t1")
        assert [m["body"] for m in msgs] == [
            "Channel provisioned for Initiative wp-t1: Initiative wp-t1",
            "● bd-0002 [P2] open (created)",
        ]
        assert msgs[1]["kind"] == "bead_event"
        assert msgs[1]["thread_root_id"] is None

    def test_epic_close_archives_channel(self, h):
        h._seed_beads([
            _fake_bead(
                "wp-t2", issue_type="epic", labels=["initiative"],
                title="Initiative wp-t2",
            ),
        ])
        status, body = h._req("POST", "/api/channels/sync", {"project_id": h.pid_a})
        assert status == 200
        assert [c["id"] for c in body["created"]] == ["ch_init_wp-t2"]
        q = h._sse()
        status, body = h._req("POST", "/api/beads/wp-t2/close", {
            "project_id": h.pid_a, "reason": "done",
        })
        assert status == 200, body
        rec = _channels.get_channel(h.pid_a, "ch_init_wp-t2")
        assert rec["status"] == "archived"
        msgs = h._msgs(h.pid_a, "ch_init_wp-t2")
        assert msgs[-1]["body"] == "Initiative wp-t2 closed — archiving channel."
        assert msgs[-1]["kind"] == "summary"
        events = h._chan_events(q)
        names = [name for name, _ in events]
        assert names == ["channel_archived", "channel_message"]
        assert events[0][1]["channel_id"] == "ch_init_wp-t2"
        assert events[0][1]["status"] == "archived"
        assert events[1][1]["message"]["body"] == (
            "Initiative wp-t2 closed — archiving channel."
        )
        status, body = h._post("ch_init_wp-t2", "post on archived?")
        assert status == 409 and body["code"] == "channel_archived", body

    def test_created_bead_without_parent_is_noop(self, h):
        h._seed_beads([])
        status, body = h._req("POST", "/api/beads", {
            "project_id": h.pid_a, "title": "Orphan task",
        })
        assert status == 201, body
        assert body["bead"]["id"] == "bd-0001"
        status, body = h._req("GET", "/api/channels?" + h._q(project_id=h.pid_a))
        assert status == 200
        assert {c["id"] for c in body["channels"]} == {
            "ch_sys_ops_pulse", "ch_sys_deploys",
        }

    def test_direct_emit_noop_cases(self, h):
        srv = _server
        cwd = str(h.repo_a)
        # A bead with no parent at all.
        assert _channels_routes.emit_bead_channel_event(
            "created", project_id=h.pid_a, bead=_fake_bead("bd-x"),
            project_cwd=cwd, srv=srv,
        ) is False
        # Parent exists but is not an initiative epic.
        h._seed_beads([
            _fake_bead("wp-t3"),
            _fake_bead("bd-y", depends_on=["wp-t3"]),
        ])
        assert _channels_routes.emit_bead_channel_event(
            "created", project_id=h.pid_a,
            bead=_fake_bead("bd-y", depends_on=["wp-t3"]),
            project_cwd=cwd, srv=srv,
        ) is False
        # Parent epic is closed: archived history stays untouched.
        h._seed_beads([
            _fake_bead(
                "wp-t4", status="closed", issue_type="epic", labels=["initiative"],
            ),
            _fake_bead("bd-z", depends_on=["wp-t4"]),
        ])
        assert _channels_routes.emit_bead_channel_event(
            "updated", project_id=h.pid_a,
            bead=_fake_bead(
                "bd-z", depends_on=["wp-t4"], status="in_progress",
            ),
            project_cwd=cwd, old_status="open", srv=srv,
        ) is False
        # A closed epic without a channel is never provisioned just to archive.
        h._seed_beads([
            _fake_bead(
                "wp-t5", status="closed", issue_type="epic", labels=["initiative"],
            ),
        ])
        assert _channels_routes.emit_bead_channel_event(
            "closed", project_id=h.pid_a,
            bead=_fake_bead(
                "wp-t5", status="closed", issue_type="epic", labels=["initiative"],
            ),
            project_cwd=cwd, srv=srv,
        ) is False
        assert _channels.get_channel(h.pid_a, "ch_init_wp-t5") is None
        # Missing project cwd, invalid project id, and an empty bead: all False.
        h._seed_beads([
            _fake_bead(
                "wp-t6", issue_type="epic", labels=["initiative"],
            ),
            _fake_bead("bd-w", depends_on=["wp-t6"]),
        ])
        assert _channels_routes.emit_bead_channel_event(
            "created", project_id=h.pid_a,
            bead=_fake_bead("bd-w", depends_on=["wp-t6"]),
            project_cwd="", srv=srv,
        ) is False
        assert _channels_routes.emit_bead_channel_event(
            "created", project_id="bad pid!",
            bead=_fake_bead(
                "wp-t7", issue_type="epic", labels=["initiative"],
            ),
            project_cwd=cwd, srv=srv,
        ) is False
        assert _channels_routes.emit_bead_channel_event(
            "created", project_id=h.pid_a, bead={}, project_cwd=cwd, srv=srv,
        ) is False
        # Nothing was written for any of the no-op cases. Checked on disk rather
        # than via GET /api/channels: the listing lazily reconciles open epics by
        # design (spec §2), which would provision ch_init_wp-t6 from the seeded db.
        ch_dir = h.projects_dir / h.pid_a / "channels"
        init_files = (
            sorted(p.name for p in ch_dir.glob("ch_init_*.jsonl"))
            if ch_dir.exists() else []
        )
        assert init_files == []


# ---------------------------------------------------------------------------
# 8. Pulse lifecycle hooks (0 tokens)
# ---------------------------------------------------------------------------


def _den_line_count(h):
    path = h.projects_dir / "den" / "channels" / "ch_sys_ops_pulse.jsonl"
    if not path.exists():
        return 0
    text = path.read_text(encoding="utf-8").strip()
    return len([ln for ln in text.splitlines() if ln.strip()])


class TestChannelPulseHooks:
    def test_boot_resume_line(self, h):
        q = h._sse()
        assert _channels_routes.emit_pulse_channel_event(
            result={"ran": True, "woken": ["harness:a", "harness:b"],
                    "already_consumed": False},
            srv=_server,
        ) is True
        msgs = h._msgs(_channels.DEN_PROJECT_ID, "ch_sys_ops_pulse")
        assert len(msgs) == 1
        assert msgs[0]["body"] == "▶ Pulse online after restart — resumed 2 thread(s)"
        assert msgs[0]["kind"] == "pulse_event"
        assert msgs[0]["author"]["kind"] == "system"
        events = h._chan_events(q)
        assert [name for name, _ in events] == ["channel_message"]

    def test_already_consumed_is_noop(self, h):
        assert _channels_routes.emit_pulse_channel_event(
            result={"ran": True, "woken": ["a"], "already_consumed": True},
            srv=_server,
        ) is False
        assert _den_line_count(h) == 0

    def test_errors_and_rollback_suffix(self, h):
        assert _channels_routes.emit_pulse_channel_event(
            result={"ran": True, "woken": ["a"], "errors": ["e1", "e2"],
                    "rolled_back": True},
            srv=_server,
        ) is True
        msgs = h._msgs(_channels.DEN_PROJECT_ID, "ch_sys_ops_pulse")
        assert msgs[-1]["body"] == (
            "▶ Pulse online after restart — resumed 1 thread(s) "
            "(2 error(s)) — rolled back"
        )

    def test_lock_drain_transition_once(self, h):
        assert _channels_routes.emit_pulse_channel_event(
            status={"phase": "lock_drain"}, srv=_server,
        ) is True
        msgs = h._msgs(_channels.DEN_PROJECT_ID, "ch_sys_ops_pulse")
        assert msgs[-1]["body"] == "🔒 Pulse entering lock_drain — restart cycle armed"
        # The same phase again is not a transition: no second line.
        assert _channels_routes.emit_pulse_channel_event(
            status={"phase": "lock_drain"}, srv=_server,
        ) is False
        assert len(h._msgs(_channels.DEN_PROJECT_ID, "ch_sys_ops_pulse")) == 1

    def test_wind_down_drift_line(self, h):
        assert _channels_routes.emit_pulse_channel_event(
            status={"phase": "wind_down", "drift_commits": 3}, srv=_server,
        ) is True
        msgs = h._msgs(_channels.DEN_PROJECT_ID, "ch_sys_ops_pulse")
        assert msgs[-1]["body"] == (
            "🌙 Pulse wind_down — 3 drift commit(s) pending restart"
        )
        # Same phase with no drift left: no line.
        assert _channels_routes.emit_pulse_channel_event(
            status={"phase": "wind_down", "drift_commits": 0}, srv=_server,
        ) is False
        assert len(h._msgs(_channels.DEN_PROJECT_ID, "ch_sys_ops_pulse")) == 1

    def test_clean_skip_is_noop(self, h):
        assert _channels_routes.emit_pulse_channel_event(
            result={"triggered": False, "reason": "no drift"}, srv=_server,
        ) is False
        assert _den_line_count(h) == 0

    def test_triggered_with_reason_suffix(self, h):
        assert _channels_routes.emit_pulse_channel_event(
            result={"triggered": True, "phase": "lock_drain",
                    "reason": "manual drain"},
            srv=_server,
        ) is True
        msgs = h._msgs(_channels.DEN_PROJECT_ID, "ch_sys_ops_pulse")
        assert msgs[-1]["body"] == (
            "🔒 Pulse entering lock_drain — restart cycle armed (manual drain)"
        )

    def test_http_pulse_status_transition(self, h):
        q = h._sse()
        h.pulse_fake.status = {"phase": "lock_drain"}
        status, body = h._req("GET", "/api/pulse/status")
        assert status == 200 and body["phase"] == "lock_drain", body
        msgs = h._msgs(_channels.DEN_PROJECT_ID, "ch_sys_ops_pulse")
        assert len(msgs) == 1
        assert msgs[0]["body"] == "🔒 Pulse entering lock_drain — restart cycle armed"
        events = h._chan_events(q)
        assert [name for name, _ in events] == ["channel_message"]
        # Polling again with the same phase adds no line.
        status, body = h._req("GET", "/api/pulse/status")
        assert status == 200
        assert len(h._msgs(_channels.DEN_PROJECT_ID, "ch_sys_ops_pulse")) == 1

    def test_http_pulse_trigger(self, h):
        h.pulse_fake.trigger_results = [
            {"triggered": True, "phase": "lock_drain", "reason": "manual drain"},
            {"triggered": False, "reason": "no drift"},
        ]
        status, body = h._req("POST", "/api/pulse/trigger", {
            "force": True, "reason": "manual drain",
        })
        assert status == 202, body
        assert body["triggered"] is True
        assert h.pulse_fake.calls == [{"force": True, "reason": "manual drain"}]
        msgs = h._msgs(_channels.DEN_PROJECT_ID, "ch_sys_ops_pulse")
        assert msgs[-1]["body"] == (
            "🔒 Pulse entering lock_drain — restart cycle armed (manual drain)"
        )
        # A clean skip answers 200 and posts nothing new.
        status, body = h._req("POST", "/api/pulse/trigger", {"force": False})
        assert status == 200, body
        assert body["triggered"] is False
        assert len(h._msgs(_channels.DEN_PROJECT_ID, "ch_sys_ops_pulse")) == 1
        # Validation + authorization.
        status, body = h._req("POST", "/api/pulse/trigger", {"force": "yes"})
        assert status == 400, body
        tok = h._token("harness:beta-p", project_id=h.pid_a, tier="beta")
        status, body = h._req(
            "POST", "/api/pulse/trigger", {"force": True}, headers=h._auth(tok)
        )
        assert status == 403 and body["code"] == "restart_forbidden", body
        status, body = h._req(
            "POST", "/api/pulse/trigger", {"force": True}, headers={}
        )
        assert status == 401 and body["code"] == "human_auth_required", body


# ---------------------------------------------------------------------------
# 9. Mention resolution, delivery helper & passive digest
# ---------------------------------------------------------------------------


class TestChannelMentionResolution:
    def test_resolve_ok_and_aliases(self, h):
        res = _channels_routes.resolve_channel_mention("rook", h.pid_a, srv=_server)
        assert res == {"status": "ok", "target_thread_id": "harness:rook-seat"}
        res = _channels_routes.resolve_channel_mention("TORIN", h.pid_a, srv=_server)
        assert res["status"] == "ok"
        assert res["target_thread_id"] == "harness:rook-seat"
        res = _channels_routes.resolve_channel_mention("@rook", h.pid_a, srv=_server)
        assert res["target_thread_id"] == "harness:rook-seat"

    def test_resolve_failures(self, h):
        res = _channels_routes.resolve_channel_mention("", h.pid_a, srv=_server)
        assert res == {"status": "unknown_handle", "reason": "empty_mention"}
        res = _channels_routes.resolve_channel_mention("nobody", h.pid_a, srv=_server)
        assert res["status"] == "unknown_handle"
        assert "nobody" in res["reason"]
        # The same handle in another project has no live seat there.
        res = _channels_routes.resolve_channel_mention("rook", h.pid_b, srv=_server)
        assert res["status"] == "unknown_handle"
        assert "live thread" in res["reason"]

    def test_wake_channel_target_statuses(self, h):
        res = _channels_routes.wake_channel_target(
            target_thread_id="harness:rook-seat", prompt="p",
            channel={}, message={}, hop_count=1, srv=_server,
        )
        assert res == {"ok": True}
        h.delivery_mock.assert_called_once_with("harness:rook-seat", "p")
        h.delivery_mock.return_value = (False, "needs confirm")
        res = _channels_routes.wake_channel_target(
            target_thread_id="t", prompt="p", channel={}, message={},
            hop_count=1, srv=_server,
        )
        assert res["ok"] is False
        assert res["status"] == "skipped_paid_route_blocked"
        h.delivery_mock.side_effect = RuntimeError("busy session")
        res = _channels_routes.wake_channel_target(
            target_thread_id="t", prompt="p", channel={}, message={},
            hop_count=1, srv=_server,
        )
        assert res == {
            "ok": False, "status": "callback_blocked", "reason": "busy session",
        }
        h.delivery_mock.side_effect = ValueError("boom")
        res = _channels_routes.wake_channel_target(
            target_thread_id="t", prompt="p", channel={}, message={},
            hop_count=1, srv=_server,
        )
        assert res["status"] == "wake_failed"
        assert "ValueError" in res["reason"]


class TestPassiveDigest:
    def test_beta_gets_digest_header(self, h):
        cid = h._mk_channel()["id"]
        h._post(cid, "weekly sync notes")
        expected_line = (
            "[Channels: #research-lab (1 new) — "
            "GET /api/channels/%s/messages?since=0]" % cid
        )
        out = _channels_routes.passive_digest_header(
            h.pid_a, "harness:beta-d", "beta", "status update"
        )
        assert out.startswith(expected_line), out
        assert out.endswith("\n\nstatus update")
        assert len(out.splitlines()[0]) <= 180

    def test_digest_skips(self, h):
        cid = h._mk_channel()["id"]
        h._post(cid, "notes")
        # Non Alpha/Beta roles are untouched.
        assert _channels_routes.passive_digest_header(
            h.pid_a, "harness:beta-d", "pup", "x"
        ) == "x"
        assert _channels_routes.passive_digest_header(
            h.pid_a, "harness:beta-d", "human", "x"
        ) == "x"
        # A body that already carries a digest is untouched.
        assert _channels_routes.passive_digest_header(
            h.pid_a, "harness:beta-d", "beta", "[Channels: old]\n\nx"
        ) == "[Channels: old]\n\nx"
        # No project / no thread / invalid project: untouched.
        assert _channels_routes.passive_digest_header(
            "", "harness:beta-d", "beta", "x"
        ) == "x"
        assert _channels_routes.passive_digest_header(
            h.pid_a, "", "beta", "x"
        ) == "x"
        assert _channels_routes.passive_digest_header(
            "bad pid!", "harness:beta-d", "beta", "x"
        ) == "x"
        # Once the thread has read the channel, the digest goes silent.
        _channels.mark_read(h.pid_a, cid, thread_id="harness:beta-d", seq=1)
        assert _channels_routes.passive_digest_header(
            h.pid_a, "harness:beta-d", "beta", "x"
        ) == "x"


class TestReviewHardeningM1AndS4:
    def _setup_two_seats(self, h):
        sage_seat = {
            "id": "harness:sage-seat",
            "role": "alpha",
            "status": "idle",
            "project_id": h.pid_a,
            "display_title": "Sage",
            "alpha_handle": "sage",
        }
        rook_seat = dict(_ROOK_SEAT, project_id=h.pid_a)
        h._set_sessions([rook_seat, sage_seat])
        tok_rook = h._token(rook_seat["id"], project_id=h.pid_a, tier="alpha", alpha_handle="rook")
        tok_sage = h._token(sage_seat["id"], project_id=h.pid_a, tier="alpha", alpha_handle="sage")
        return h._auth(tok_rook), h._auth(tok_sage)

    def test_explicit_hop_count_trips_default_max_hops(self, h):
        hdr_rook, _hdr_sage = self._setup_two_seats(h)
        cid = h._mk_channel()["id"]
        status, body = h._post(cid, "ping @sage at hop 2", headers=hdr_rook, hop_count=2)
        assert status == 201, body
        assert body["wakes"] and body["wakes"][0]["status"] == "suppressed_hop_limit", body["wakes"]

    def test_server_side_hop_inheritance_breaks_agent_ping_pong(self, h):
        hdr_rook, hdr_sage = self._setup_two_seats(h)
        cid = h._mk_channel()["id"]
        # Disable cooldown for this test so only the hop breaker halts the loop.
        st_p, bp = h._req("PATCH", f"/api/channels/{cid}", {
            "project_id": h.pid_a,
            "wake_policy": {"cooldown_sec": 0, "max_hops": 2},
        })
        assert st_p == 200, bp
        # Hop 1: Rook -> @sage (woken at hop 1)
        st1, b1 = h._post(cid, "hey @sage check this", headers=hdr_rook)
        assert st1 == 201 and b1["wakes"][0]["status"] == "woken" and b1["wakes"][0]["hop_count"] == 1, b1
        # Hop 2: Sage replies -> @rook WITHOUT passing hop_count (server inherits hop=1 -> delivers hop=2)
        st2, b2 = h._post(cid, "back to @rook", headers=hdr_sage)
        assert st2 == 201 and b2["wakes"][0]["status"] == "woken" and b2["wakes"][0]["hop_count"] == 2, b2
        # Hop 3: Rook replies -> @sage WITHOUT passing hop_count (server inherits hop=2 -> suppressed!)
        st3, b3 = h._post(cid, "ping @sage again", headers=hdr_rook)
        assert st3 == 201 and b3["wakes"][0]["status"] == "suppressed_hop_limit", b3

    def test_read_only_for_pups_rejects_string_bool(self, h):
        cid = h._mk_channel()["id"]
        status, body = h._req("PATCH", f"/api/channels/{cid}", {
            "project_id": h.pid_a,
            "read_only_for_pups": "false",
        })
        assert status == 400, body
