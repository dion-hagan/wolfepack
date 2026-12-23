"""wp-06a.41: strict-loopback read exception & ``?scope=fleet`` for GET /api/comms-tree.

Covers, through the real WolfeDen HTTP dispatcher and the pure builders:

* the strict-loopback read-only exception — a credential-free GET from
  127.0.0.1/::1 rides it (the ``halo-voice hud`` terminal path); any
  credential header, proxy/forward hop header, agent-identity header, foreign
  or missing ``Host``, or non-loopback peer disables it and the normal
  fail-closed auth path answers (401),
* ``?scope=fleet`` — Human / strict-loopback / Den Lead callers get the whole
  fleet under ``comms_tree.v1`` with ``scope: "fleet"`` (flat ``nodes[]``,
  ``projects[]`` summary, attributed ``closing_soon``); project-scoped agents
  and every other tier fail closed with ``403 cross_project_denied``,
* the single-project payload keeps its pre-wp-06a.41 shape byte-for-byte (no
  ``scope`` key), ``include_archived`` parsing is unchanged, and a fleet GET
  never writes state.

Harness + fake-bd pattern mirrors ``tests/test_comms_tree_routes.py``.
"""

from __future__ import annotations

import pathlib
import sys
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

import comms_tree_routes as _ctr  # noqa: E402
import server as _server  # noqa: E402

from tests.test_beads_store import _fake_bead  # noqa: E402
from tests.test_comms_tree_routes import (  # noqa: E402
    NOW,
    _CommsTreeHarness,
    _ROSTER_SEED,
    _iso_z,
    _sess,
)


@pytest.fixture
def h(tmp_path):
    harness = _CommsTreeHarness(tmp_path)
    harness.start()
    try:
        yield harness
    finally:
        harness.stop()


# ---------------------------------------------------------------------------
# Boundary stubs (pure caller-resolution tests, no HTTP)
# ---------------------------------------------------------------------------


class _BoundaryStub:
    """Handler stand-in recording whether the normal auth path was consulted."""

    def __init__(self, *, peer="127.0.0.1", headers=None, remote_addr=None,
                 drop_headers_attr=False):
        self.client_address = (peer, 54321)
        self._remote_addr = remote_addr
        if not drop_headers_attr:
            self.headers = dict(headers or {})
        self.responses: list = []
        self.auth_called = False

    def _json(self, status, payload):
        self.responses.append((status, payload))

    def _require_authenticated_caller(self, *, drain_body=False):
        self.auth_called = True
        self._json(401, {"code": "human_auth_required"})
        return None

    def _lan_hub_remote_addr(self):
        return str(self._remote_addr or "")


def _bare_stub(headers=None, **kwargs):
    """A strictly bare loopback stub; ``headers`` override/add request headers."""
    hdrs = {"Host": "127.0.0.1:4100"}
    hdrs.update(headers or {})
    return _BoundaryStub(headers=hdrs, **kwargs)


class TestLoopbackExceptionBoundary:
    @pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "::ffff:127.0.0.1"])
    def test_loopback_peers_ride_the_exception(self, peer):
        stub = _bare_stub(peer=peer)
        caller = _ctr._resolve_route_caller(stub)
        assert stub.auth_called is False
        # The synthetic caller is human-shaped so the existing Human fence
        # (project_id required, any project readable) applies unchanged.
        assert caller == {
            "kind": "human",
            "authenticated": True,
            "thread_id": "",
            "tier": "human",
            "project_id": "",
            "alpha_handle": "",
            "scope": "den",
        }

    @pytest.mark.parametrize("peer", ["192.168.1.50", "10.0.0.7", "203.0.113.9"])
    def test_lan_peers_fail_closed(self, peer):
        stub = _bare_stub(peer=peer)
        assert _ctr._resolve_route_caller(stub) is None
        assert stub.auth_called is True
        assert stub.responses == [(401, {"code": "human_auth_required"})]

    @pytest.mark.parametrize("header", [
        "Authorization",
        "X-WolfeDen-Thread-Id",
        "X-WolfeDen-Human-Token",
        "Cookie",
        "X-Forwarded-For",
        "Forwarded",
        "X-Forwarded-Proto",
        "X-Forwarded-Host",
        "X-WolfeDen-Client-IP",
        "X-WolfeDen-Public-Host",
        "X-WolfeDen-Public-Port",
    ])
    def test_presented_headers_disable_the_exception(self, header):
        stub = _bare_stub(headers={header: "203.0.113.10"})
        assert _ctr._resolve_route_caller(stub) is None
        assert stub.auth_called is True

    @pytest.mark.parametrize("header,value", [
        ("X-WolfeDen-Role", "pup"),
        ("X-WolfeDen-Actor", "den_lead"),
        ("X-WolfeDen-Scope", "project"),
    ])
    def test_agent_identity_headers_disable_the_exception(self, header, value):
        stub = _bare_stub(headers={header: value})
        assert _ctr._resolve_route_caller(stub) is None
        assert stub.auth_called is True

    def test_human_scope_header_alone_stays_bare(self):
        # ``X-WolfeDen-Scope: human`` presents no credential and claims no
        # agent tier: the loopback exception still applies.
        stub = _bare_stub(headers={"X-WolfeDen-Scope": "human"})
        caller = _ctr._resolve_route_caller(stub)
        assert stub.auth_called is False
        assert caller is not None and caller["kind"] == "human"

    @pytest.mark.parametrize("host", [
        "127.0.0.1:4100", "localhost:4100", "[::1]:4100", "127.0.0.1", "localhost",
    ])
    def test_loopback_hosts_ride(self, host):
        stub = _bare_stub(headers={"Host": host})
        assert _ctr._resolve_route_caller(stub) is not None
        assert stub.auth_called is False

    @pytest.mark.parametrize("host", ["evil.example", "192.168.1.50:4100", ""])
    def test_foreign_or_empty_host_fails_closed(self, host):
        # DNS-rebinding defense: a re-pointed DNS name still connects over a
        # loopback peer, but its Host names the attacker's origin.
        stub = _bare_stub(headers={"Host": host})
        assert _ctr._resolve_route_caller(stub) is None
        assert stub.auth_called is True

    def test_missing_host_fails_closed(self):
        stub = _bare_stub(headers={})
        del stub.headers["Host"]
        assert _ctr._resolve_route_caller(stub) is None
        assert stub.auth_called is True

    def test_stub_without_headers_attribute_fails_closed(self):
        stub = _BoundaryStub(drop_headers_attr=True)
        assert _ctr._resolve_route_caller(stub) is None
        assert stub.auth_called is True

    def test_proxy_supplied_addr_overrides_socket_peer(self):
        # LAN-proxy mode: the effective peer is the forwarded address even
        # though the socket peer is loopback.
        stub = _bare_stub(peer="127.0.0.1", remote_addr="192.168.1.50")
        assert _ctr._resolve_route_caller(stub) is None
        assert stub.auth_called is True

    def test_handler_route_rejects_bare_without_project(self):
        # The exception yields a Human-shaped caller: the existing fence still
        # requires an explicit project_id (400, not 401) on the default scope.
        stub = _bare_stub()
        handled = _ctr.handle_get_comms_tree(
            stub, "/api/comms-tree", ["api", "comms-tree"], {}, srv=None,
        )
        assert handled is True
        assert stub.auth_called is False
        assert stub.responses == [
            (400, {"ok": False, "error": "project_id is required",
                   "code": "project_id_required"}),
        ]


class TestFleetScopeRefusal:
    def test_human_allowed(self):
        assert _ctr._fleet_scope_refusal(_ctr._loopback_readonly_caller()) is None

    def test_den_lead_allowed(self):
        caller = {"kind": "agent", "authenticated": True, "tier": "den_lead"}
        assert _ctr._fleet_scope_refusal(caller) is None

    def test_scoped_agent_refused(self):
        caller = {"kind": "agent", "authenticated": True, "tier": "pup",
                  "project_id": "p1"}
        status, body = _ctr._fleet_scope_refusal(caller)
        assert status == 403
        assert body["code"] == "cross_project_denied"
        assert body["ok"] is False

    def test_unscoped_agent_refused(self):
        # Fail closed: only Den Lead agents ride the fleet scope.
        caller = {"kind": "agent", "authenticated": True, "tier": "alpha",
                  "project_id": ""}
        status, _body = _ctr._fleet_scope_refusal(caller)
        assert status == 403

    def test_unauthenticated_refused(self):
        status, _body = _ctr._fleet_scope_refusal(
            {"kind": "unauthenticated", "authenticated": False})
        assert status == 403

    def test_non_dict_refused_defensively(self):
        status, _body = _ctr._fleet_scope_refusal(None)
        assert status == 401


# ---------------------------------------------------------------------------
# HTTP: the strict-loopback read exception
# ---------------------------------------------------------------------------


class TestLoopbackReadExceptionHttp:
    def test_bare_loopback_default_project_200(self, h):
        h._set_sessions([_sess("harness:ct-a1", "pup", h.pid_a)])
        status, body = h._req(
            "GET", "/api/comms-tree?project_id=" + h.pid_a, headers={}
        )
        assert status == 200, body
        assert body["ok"] is True
        assert body["schema_version"] == "comms_tree.v1"
        assert body["project_id"] == h.pid_a
        assert body["project_slug"] == "repo-a"
        assert "scope" not in body  # default payload shape unchanged

    def test_bare_loopback_without_project_400(self, h):
        status, body = h._req("GET", "/api/comms-tree", headers={})
        assert status == 400
        assert body.get("code") == "project_id_required"

    def test_bare_loopback_fleet_200(self, h):
        h._bind_den_lead(thread_id="harness:ct-den-lead", handle="rook")
        h._set_sessions([
            _sess("harness:ct-den-lead", "alpha", "", alpha_handle="rook"),
            _sess("harness:ct-a1", "pup", h.pid_a),
            _sess("harness:ct-b1", "beta", h.pid_b),
        ])
        status, body = h._req("GET", "/api/comms-tree?scope=fleet", headers={})
        assert status == 200, body
        assert body["scope"] == "fleet"
        assert body["project_id"] == ""
        assert {p["slug"] for p in body["projects"]} == {"repo-a", "repo-b", "repo-c"}
        by_id = {n["id"]: n for n in body["nodes"]}
        assert by_id["harness:ct-den-lead"]["tier"] == "den_lead"
        assert by_id["harness:ct-a1"]["project_slug"] == "repo-a"
        assert by_id["harness:ct-b1"]["project_slug"] == "repo-b"

    def test_forwarded_for_header_disables_exception(self, h):
        status, body = h._req(
            "GET", "/api/comms-tree?project_id=" + h.pid_a,
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        assert status == 401
        assert body.get("code") == "human_auth_required"

    def test_forwarded_header_disables_exception(self, h):
        status, body = h._req(
            "GET", "/api/comms-tree?project_id=" + h.pid_a,
            headers={"Forwarded": "for=203.0.113.10"},
        )
        assert status == 401
        assert body.get("code") == "human_auth_required"

    def test_lan_peer_disables_exception(self, h):
        # The socket peer is loopback, but the LAN-proxy view of the client is
        # not: the request is not "strictly loopback" and must fail closed.
        with mock.patch.object(
            _server.WolfeDenHandler, "_lan_hub_remote_addr",
            return_value="192.168.1.50",
        ):
            status, body = h._req(
                "GET", "/api/comms-tree?project_id=" + h.pid_a, headers={}
            )
        assert status == 401
        assert body.get("code") == "human_auth_required"

    def test_bearer_credential_disables_exception(self, h):
        status, body = h._req(
            "GET", "/api/comms-tree?project_id=" + h.pid_a,
            headers={"Authorization": "Bearer not-a-real-token"},
        )
        assert status == 401
        assert body.get("code") == "invalid_thread_token"

    def test_thread_id_header_disables_exception(self, h):
        # A presented thread id is an agent identity, never a bare terminal.
        status, body = h._req(
            "GET", "/api/comms-tree?project_id=" + h.pid_a,
            headers={"X-WolfeDen-Thread-Id": "harness:ct-some-thread"},
        )
        assert status == 401
        assert body.get("code") == "human_auth_required"

    def test_rebinding_host_disables_exception(self, h):
        # DNS-rebinding defense: loopback peer + foreign Host is refused.
        status, body = h._req(
            "GET", "/api/comms-tree?project_id=" + h.pid_a,
            headers={"Host": "evil.example"},
        )
        assert status == 401
        assert body.get("code") == "human_auth_required"


# ---------------------------------------------------------------------------
# HTTP: ?scope=fleet
# ---------------------------------------------------------------------------


class TestFleetScopeHttp:
    def test_human_fleet_200(self, h):
        h._set_sessions([_sess("harness:ct-a1", "pup", h.pid_a)])
        status, body = h._req("GET", "/api/comms-tree?scope=fleet")
        assert status == 200, body
        assert body["scope"] == "fleet"
        assert body["schema_version"] == "comms_tree.v1"
        assert body["project_id"] == ""
        assert {p["slug"] for p in body["projects"]} == {"repo-a", "repo-b", "repo-c"}

    def test_den_lead_fleet_200(self, h):
        h._bind_den_lead(thread_id="harness:ct-den-lead", handle="rook")
        token = h._token("harness:ct-den-lead", tier="den_lead", alpha_handle="rook")
        h._set_sessions([
            _sess("harness:ct-den-lead", "beta", h.pid_a, status="idle"),
            _sess("harness:ct-a1", "pup", h.pid_a),
            _sess("harness:ct-b1", "beta", h.pid_b),
        ])
        status, body = h._req(
            "GET", "/api/comms-tree?scope=fleet", headers=h._auth(token)
        )
        assert status == 200, body
        assert body["scope"] == "fleet"
        by_id = {n["id"]: n for n in body["nodes"]}
        assert by_id["harness:ct-den-lead"]["tier"] == "den_lead"
        assert by_id["harness:ct-den-lead"]["project_slug"] == "repo-a"
        assert by_id["harness:ct-b1"]["project_slug"] == "repo-b"

    def test_unmapped_den_lead_rides_fleet(self, h):
        # The Den Lead thread maps to no project: it still rides the fleet via
        # the unmapped-remainder scan, with a null project_slug.
        h._bind_den_lead(thread_id="harness:ct-den-lead", handle="rook")
        h._set_sessions([
            _sess("harness:ct-den-lead", "alpha", "", alpha_handle="rook"),
            _sess("harness:ct-a1", "pup", h.pid_a),
        ])
        status, body = h._req("GET", "/api/comms-tree?scope=fleet", headers={})
        assert status == 200, body
        by_id = {n["id"]: n for n in body["nodes"]}
        dl = by_id["harness:ct-den-lead"]
        assert dl["tier"] == "den_lead"
        assert dl["handle"] == "rook"
        assert dl["project_slug"] is None

    def test_scoped_agent_fleet_403(self, h):
        token = h._token("harness:ct-a1", project_id=h.pid_a, tier="pup")
        status, body = h._req(
            "GET", "/api/comms-tree?scope=fleet", headers=h._auth(token)
        )
        assert status == 403
        assert body.get("code") == "cross_project_denied"

    def test_scoped_agent_own_project_fleet_403(self, h):
        token = h._token("harness:ct-a1", project_id=h.pid_a, tier="pup")
        status, body = h._req(
            "GET",
            "/api/comms-tree?scope=fleet&project_id=" + h.pid_a,
            headers=h._auth(token),
        )
        assert status == 403
        assert body.get("code") == "cross_project_denied"

    def test_scoped_agent_cross_project_403(self, h):
        token = h._token("harness:ct-a1", project_id=h.pid_a, tier="pup")
        status, body = h._req(
            "GET", "/api/comms-tree?project_id=" + h.pid_b, headers=h._auth(token)
        )
        assert status == 403
        assert body.get("code") == "cross_project_denied"

    def test_scoped_agent_own_project_single_200(self, h):
        # The default single-project fence is untouched by wp-06a.41.
        h._set_sessions([_sess("harness:ct-a1", "pup", h.pid_a)])
        token = h._token("harness:ct-a1", project_id=h.pid_a, tier="pup")
        status, body = h._req(
            "GET", "/api/comms-tree?project_id=" + h.pid_a, headers=h._auth(token)
        )
        assert status == 200, body
        assert "scope" not in body

    def test_scope_project_matches_default_payload(self, h):
        h._set_sessions([_sess("harness:ct-a1", "pup", h.pid_a)])
        s_def, b_def = h._req("GET", "/api/comms-tree?project_id=" + h.pid_a)
        s_proj, b_proj = h._req(
            "GET", "/api/comms-tree?project_id=" + h.pid_a + "&scope=project"
        )
        assert (s_def, s_proj) == (200, 200)
        assert "scope" not in b_def
        assert "scope" not in b_proj
        b_def.pop("generated_at")
        b_proj.pop("generated_at")
        assert b_def == b_proj

    def test_unknown_scope_falls_back_to_single_project(self, h):
        h._set_sessions([_sess("harness:ct-a1", "pup", h.pid_a)])
        status, body = h._req(
            "GET", "/api/comms-tree?project_id=" + h.pid_a + "&scope=bogus"
        )
        assert status == 200, body
        assert body["project_id"] == h.pid_a
        assert "scope" not in body

    def test_fleet_include_archived(self, h):
        h._set_sessions([
            _sess("harness:ct-live", "pup", h.pid_a),
            _sess("harness:ct-arch", "pup", h.pid_a, status="stopped", archived=True),
        ])
        status, body = h._req("GET", "/api/comms-tree?scope=fleet", headers={})
        assert status == 200, body
        ids = {n["id"] for n in body["nodes"]}
        assert "harness:ct-live" in ids
        assert "harness:ct-arch" not in ids
        for value in ("0", "false"):
            status, body = h._req(
                "GET",
                "/api/comms-tree?scope=fleet&include_archived=" + value,
                headers={},
            )
            assert status == 200, body
            ids = {n["id"] for n in body["nodes"]}
            assert "harness:ct-arch" not in ids
        for value in ("1", "true"):
            status, body = h._req(
                "GET",
                "/api/comms-tree?scope=fleet&include_archived=" + value,
                headers={},
            )
            assert status == 200, body
            ids = {n["id"] for n in body["nodes"]}
            assert "harness:ct-arch" in ids

    def test_fleet_without_den_lead_binding_is_graceful(self, h):
        h._set_sessions([_sess("harness:ct-a1", "pup", h.pid_a)])
        status, body = h._req("GET", "/api/comms-tree?scope=fleet", headers={})
        assert status == 200, body
        assert body["scope"] == "fleet"
        assert all(n["tier"] != "den_lead" for n in body["nodes"])

    def test_fleet_closing_soon_has_project_attribution(self, h):
        h._seed_beads([
            _fake_bead("wp-f.1", "in_progress", title="Fleet one"),
            _fake_bead("wp-f.2", "open", title="Fleet two"),
        ])
        status, body = h._req("GET", "/api/comms-tree?scope=fleet", headers={})
        assert status == 200, body
        rows = body["closing_soon"]
        assert {r["bead_id"] for r in rows} == {"wp-f.1", "wp-f.2"}
        for row in rows:
            # The shared fake-bd db serves every project the same rows, so
            # first-project-wins attribution is expected; the invariant is that
            # every row resolves to a real project (never null).
            assert row["project_slug"] in {"repo-a", "repo-b", "repo-c"}
            assert row["project_name"] in {"Repo A", "Repo B", "Repo C"}

    def test_fleet_get_writes_no_state(self, h):
        h._bind_den_lead()
        h._seed_beads([_fake_bead("wp-f.1", "in_progress", title="Fleet bead")])
        h._set_sessions([
            _sess("harness:ct-a1", "pup", h.pid_a),
            _sess("harness:ct-b1", "beta", h.pid_b),
        ])
        before = h._snapshot_state()
        status, body = h._req("GET", "/api/comms-tree?scope=fleet", headers={})
        assert status == 200, body
        assert h._snapshot_state() == before


# ---------------------------------------------------------------------------
# Pure assembly: build_fleet_comms_tree
# ---------------------------------------------------------------------------


def _fleet_groups():
    return [
        {"project": {"id": "p1", "name": "Repo A", "slug": "repo-a"},
         "sessions": [
             _sess("s-dl", "beta", "p1", alpha_handle="rook"),
             _sess("s-a1", "pup", "p1"),
         ]},
        {"project": {"id": "p2", "name": "Repo B", "slug": "repo-b"},
         "sessions": [_sess("s-b1", "alpha", "p2", alpha_handle="sage")]},
        {"project": None,
         "sessions": [_sess("s-dl-unmapped", "alpha", "", alpha_handle="rook")]},
    ]


class TestBuildFleetPure:
    def test_shape_and_projects_summary(self):
        payload = _ctr.build_fleet_comms_tree(
            project_groups=_fleet_groups(),
            den_lead={"thread_id": "s-dl", "alpha_handle": "rook"},
            roster=_ROSTER_SEED,
            beads=[],
            now=NOW,
        )
        assert payload["ok"] is True
        assert payload["schema_version"] == "comms_tree.v1"
        assert payload["scope"] == "fleet"
        assert payload["generated_at"] == _iso_z(NOW)
        assert payload["project_id"] == ""
        assert payload["project_name"] is None
        assert payload["project_slug"] is None
        assert [p["id"] for p in payload["projects"]] == ["p1", "p2"]
        assert [p["slug"] for p in payload["projects"]] == ["repo-a", "repo-b"]
        assert [p["name"] for p in payload["projects"]] == ["Repo A", "Repo B"]

    def test_tier_override_and_slug_attribution(self):
        payload = _ctr.build_fleet_comms_tree(
            project_groups=_fleet_groups(),
            den_lead={"thread_id": "s-dl", "alpha_handle": "rook"},
            roster=_ROSTER_SEED,
            now=NOW,
        )
        by_id = {n["id"]: n for n in payload["nodes"]}
        assert by_id["s-dl"]["tier"] == "den_lead"
        assert by_id["s-dl"]["handle"] == "rook"
        assert by_id["s-dl"]["project_slug"] == "repo-a"
        assert by_id["s-a1"]["project_slug"] == "repo-a"
        assert by_id["s-b1"]["project_slug"] == "repo-b"
        assert by_id["s-dl-unmapped"]["project_slug"] is None

    def test_global_tier_sort(self):
        payload = _ctr.build_fleet_comms_tree(
            project_groups=_fleet_groups(),
            den_lead={"thread_id": "s-dl", "alpha_handle": "rook"},
            roster=_ROSTER_SEED,
            now=NOW,
        )
        ranks = [_ctr._TIER_RANK.get(n["tier"], 9) for n in payload["nodes"]]
        assert ranks == sorted(ranks)
        assert ranks[0] == 0  # Den Lead leads the fleet

    def test_dedupe_shared_session_ids(self):
        dup = _sess("same-id", "pup", "p1")
        groups = [
            {"project": {"id": "p1", "name": "A", "slug": "a"}, "sessions": [dup]},
            {"project": {"id": "p2", "name": "B", "slug": "b"}, "sessions": [dup]},
        ]
        payload = _ctr.build_fleet_comms_tree(project_groups=groups, now=NOW)
        ids = [n["id"] for n in payload["nodes"]]
        assert ids.count("same-id") == 1

    def test_closing_attribution_per_bead(self):
        beads = [
            _fake_bead("wp-f.1", "in_progress", title="Fleet one"),
            _fake_bead("wp-f.2", "open", title="Fleet two"),
        ]
        pmap = {
            "wp-f.1": {"id": "p1", "name": "Repo A", "slug": "repo-a"},
            "wp-f.2": {"id": "p2", "name": "Repo B", "slug": "repo-b"},
        }
        payload = _ctr.build_fleet_comms_tree(
            beads=beads, project_by_bead=pmap, now=NOW)
        rows = {r["bead_id"]: r for r in payload["closing_soon"]}
        assert rows["wp-f.1"]["project_slug"] == "repo-a"
        assert rows["wp-f.1"]["project_name"] == "Repo A"
        assert rows["wp-f.2"]["project_slug"] == "repo-b"
        assert rows["wp-f.2"]["project_name"] == "Repo B"

    def test_single_project_payload_unchanged(self):
        # Backward compatibility: without project_by_bead every row falls back
        # to *the* project and no ``scope`` key appears.
        payload = _ctr.build_comms_tree(
            sessions=[], project_id="p1",
            project={"id": "p1", "name": "Repo A", "slug": "repo-a"},
            beads=[_fake_bead("wp-f.1", "in_progress")],
            now=NOW,
        )
        assert "scope" not in payload
        row = payload["closing_soon"][0]
        assert row["project_slug"] == "repo-a"
        assert row["project_name"] == "Repo A"