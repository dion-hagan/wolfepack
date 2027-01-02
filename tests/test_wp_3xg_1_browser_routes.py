"""Hermetic unit & route-dispatch tests for wp-3xg.1 Gate-3 contracts & browser routes."""
from __future__ import annotations

import base64
import io
import json
import pathlib
import queue
import struct
import sys
import types
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import browser_routes as br_routes  # noqa: E402

CORE_CONTRACTS_PATH = WOLFEDEN_DIR / "core-contracts.json"

PRIOR_14_SLOTS = (
    "nav.primary",
    "inbox.card.<mime>",
    "bead.detail.tab",
    "header.status",
    "settings.section",
    "thread.card",
    "cockpit.widget",
    "composer.action",
    "command.palette",
    "compute.provider",
    "guide.section",
    "onboarding.steps",
    "desktop.trayItem",
    "mobile.card",
)


# --- Standalone fake broker matching the exact wp-3xg.1 contract --------------


class BrowserError(RuntimeError):
    code = "browser_error"
    status = 400

    def __init__(self, message: str, *, code: str | None = None, status: int | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status


class BrowserValidationError(BrowserError):
    code = "validation_error"
    status = 400


class BrowserPermissionError(BrowserError):
    code = "permission_denied"
    status = 403


class BrowserNotFoundError(BrowserError):
    code = "not_found"
    status = 404


class BrowserConflictError(BrowserError):
    code = "conflict"
    status = 409


class FakeBroker:
    def __init__(self) -> None:
        self.profiles: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.frames: dict[str, dict[str, Any]] = {}
        self.audits: dict[str, list[dict[str, Any]]] = {}
        self.subscribers: dict[str, list[queue.Queue[Any]]] = {}
        self.inputs: list[tuple[str, dict[str, Any]]] = []
        self._seq = 0

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq}"

    def _audit(self, session_id: str, action: str, actor_tier: str, detail: dict[str, Any] | None = None) -> None:
        self.audits.setdefault(session_id, []).append({
            "action": action,
            "actor_tier": actor_tier,
            "detail": detail or {},
        })

    def list_profiles(self) -> list[dict[str, Any]]:
        return list(self.profiles.values())

    def create_profile(
        self,
        label: str,
        *,
        project_id: str = "",
        allowed_domains: list[str] | None = None,
        capability_scopes: list[str] | None = None,
        denied_scopes: list[str] | None = None,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        if not str(label).strip():
            raise BrowserValidationError("label is required", code="invalid_label")
        pid = profile_id or self._next_id("prof")
        rec = {
            "profile_id": pid,
            "label": label,
            "project_id": project_id,
            "allowed_domains": list(allowed_domains or []),
            "capability_scopes": list(capability_scopes or []),
            "denied_scopes": list(denied_scopes or []),
        }
        self.profiles[pid] = rec
        return dict(rec)

    def get_profile(self, profile_id: str) -> dict[str, Any] | None:
        rec = self.profiles.get(profile_id)
        return dict(rec) if rec else None

    def delete_profile(self, profile_id: str, *, confirm_name: str | None = None) -> dict[str, Any]:
        rec = self.profiles.get(profile_id)
        if not rec:
            raise BrowserNotFoundError(f"profile {profile_id} not found", code="profile_not_found")
        if confirm_name != rec["label"]:
            raise BrowserValidationError("confirm_name does not match profile label", code="confirm_name_mismatch")
        del self.profiles[profile_id]
        return {"deleted": True, "profile_id": profile_id}

    def start_session(
        self,
        profile_id: str,
        *,
        project_id: str = "",
        initial_url: str = "about:blank",
        requested_scopes: list[str] | None = None,
        thread_id: str = "",
        start_in_human_takeover: bool = False,
        actor_tier: str = "human",
        actor_handle: str = "",
    ) -> dict[str, Any]:
        if profile_id not in self.profiles:
            raise BrowserNotFoundError(f"profile {profile_id} not found", code="profile_not_found")
        sid = self._next_id("sess")
        sess = {
            "session_id": sid,
            "profile_id": profile_id,
            "project_id": project_id,
            "url": initial_url,
            "scopes": list(requested_scopes or []),
            "thread_id": thread_id,
            "state": "HUMAN_TAKEOVER" if start_in_human_takeover else "AGENT_CONTROL",
            "popout_visible": False,
            "actor_tier": actor_tier,
            "actor_handle": actor_handle,
        }
        self.sessions[sid] = sess
        self.audits[sid] = []
        self._audit(sid, "session_started", actor_tier, {"url": initial_url})
        return dict(sess)

    def list_sessions(self, *, project_id: str | None = None) -> list[dict[str, Any]]:
        items = list(self.sessions.values())
        if project_id:
            items = [s for s in items if s.get("project_id") == project_id]
        return [dict(s) for s in items]

    def get_session(self, session_id: str) -> dict[str, Any]:
        sess = self.sessions.get(session_id)
        if not sess:
            raise BrowserNotFoundError(f"session {session_id} not found", code="session_not_found")
        return dict(sess)

    def execute_action(
        self,
        session_id: str,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        actor_tier: str = "alpha",
        actor_handle: str = "",
        thread_id: str = "",
    ) -> dict[str, Any]:
        sess = self.sessions.get(session_id)
        if not sess:
            raise BrowserNotFoundError(f"session {session_id} not found", code="session_not_found")
        if sess["state"] == "HUMAN_TAKEOVER" and actor_tier != "human":
            raise BrowserConflictError("session is in HUMAN_TAKEOVER", code="human_takeover_active")
        if not action:
            raise BrowserValidationError("action is required", code="invalid_action")
        self._audit(session_id, f"action:{action}", actor_tier, params or {})
        return {"action": action, "params": params or {}, "state": sess["state"]}

    def request_takeover(
        self,
        session_id: str,
        *,
        reason: str = "human_requested",
        actor_tier: str = "human",
        actor_handle: str = "",
    ) -> dict[str, Any]:
        sess = self.sessions.get(session_id)
        if not sess:
            raise BrowserNotFoundError(f"session {session_id} not found", code="session_not_found")
        sess["state"] = "HUMAN_TAKEOVER"
        self._audit(session_id, "takeover", actor_tier, {"reason": reason})
        return dict(sess)

    def resume_agent(self, session_id: str, *, actor_tier: str = "human", actor_handle: str = "") -> dict[str, Any]:
        if actor_tier != "human":
            raise BrowserPermissionError("human only", code="human_only")
        sess = self.sessions.get(session_id)
        if not sess:
            raise BrowserNotFoundError(f"session {session_id} not found", code="session_not_found")
        sess["state"] = "AGENT_CONTROL"
        self._audit(session_id, "resume", actor_tier)
        return dict(sess)

    def forward_human_input(self, session_id: str, event: dict[str, Any], *, actor_tier: str = "human") -> dict[str, Any]:
        if actor_tier != "human":
            raise BrowserPermissionError("human only", code="human_only")
        if session_id not in self.sessions:
            raise BrowserNotFoundError(f"session {session_id} not found", code="session_not_found")
        self.inputs.append((session_id, dict(event)))
        self._audit(session_id, "human_input", actor_tier, event)
        return {"forwarded": True, "event": dict(event)}

    def toggle_popout(self, session_id: str, *, visible: bool = True, actor_tier: str = "human") -> dict[str, Any]:
        if actor_tier != "human":
            raise BrowserPermissionError("human only", code="human_only")
        sess = self.sessions.get(session_id)
        if not sess:
            raise BrowserNotFoundError(f"session {session_id} not found", code="session_not_found")
        sess["popout_visible"] = bool(visible)
        self._audit(session_id, "popout", actor_tier, {"visible": bool(visible)})
        return dict(sess)

    def cancel_session(
        self,
        session_id: str,
        *,
        reason: str = "cancelled",
        actor_tier: str = "human",
        actor_handle: str = "",
    ) -> dict[str, Any]:
        sess = self.sessions.get(session_id)
        if not sess:
            raise BrowserNotFoundError(f"session {session_id} not found", code="session_not_found")
        sess["state"] = "STOPPED"
        self._audit(session_id, "cancel", actor_tier, {"reason": reason})
        return dict(sess)

    def push_frame(self, session_id: str, data_b64: str = "AAAA", width: int = 800, height: int = 600) -> dict[str, Any]:
        frame = {
            "mime": "image/jpeg",
            "data_b64": data_b64,
            "ts_utc": "2027-01-02T13:00:00Z",
            "width": width,
            "height": height,
            "seq": len(self.audits.get(session_id, [])) + 1,
        }
        self.frames[session_id] = frame
        for q in list(self.subscribers.get(session_id, [])):
            q.put({"type": "frame", **frame})
        return frame

    def get_latest_frame(self, session_id: str) -> dict[str, Any] | None:
        return self.frames.get(session_id)

    def subscribe_stream(self, session_id: str) -> queue.Queue[Any]:
        q: queue.Queue[Any] = queue.Queue()
        self.subscribers.setdefault(session_id, []).append(q)
        return q

    def unsubscribe_stream(self, session_id: str, q: queue.Queue[Any]) -> None:
        subs = self.subscribers.get(session_id, [])
        if q in subs:
            subs.remove(q)

    def read_session_audit(self, session_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        if session_id not in self.sessions:
            raise BrowserNotFoundError(f"session {session_id} not found", code="session_not_found")
        return list(self.audits.get(session_id, [])[-limit:])


# --- Fake HTTP handler --------------------------------------------------------


class FakeHandler:
    def __init__(
        self,
        *,
        caller: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
    ) -> None:
        self._caller = caller
        self.headers = dict(headers or {})
        self._body = body
        self._raw_body = raw_body
        if body is not None and not any(k.lower() == "content-length" for k in self.headers):
            self.headers["Content-Length"] = str(len(json.dumps(body).encode("utf-8")))
        elif raw_body is not None and not any(k.lower() == "content-length" for k in self.headers):
            self.headers["Content-Length"] = str(len(raw_body))
        self.status: int | None = None
        self.status_message: str | None = None
        self.response_headers: dict[str, str] = {}
        self.json_body: Any = None
        self.wfile = io.BytesIO()
        self.rfile = io.BytesIO(raw_body or b"")
        self.close_connection = False
        self.drained = False

    def _require_authenticated_caller(self, *, drain_body: bool = False) -> dict[str, Any] | None:
        if self._caller is None:
            self._json(401, {"ok": False, "error": "human_auth_required"})
            return None
        if self._caller.get("kind") == "invalid_token":
            self._json(401, {"ok": False, "error": "invalid_thread_token"})
            return None
        if not self._caller.get("authenticated", True):
            self._json(401, {"ok": False, "error": "human_auth_required"})
            return None
        return self._caller

    def _drain_unread_body(self) -> None:
        self.drained = True

    def _read_json_body(self, *, max_bytes: int = 512 * 1024) -> dict[str, Any]:
        if self._body is None:
            if self._raw_body is not None:
                return json.loads(self._raw_body.decode("utf-8"))
            return {}
        return self._body

    def _json(self, status: int, payload: Any) -> None:
        self.status = status
        self.json_body = payload

    def send_response(self, code: int, message: str | None = None) -> None:
        self.status = code
        self.status_message = message

    def send_header(self, key: str, value: str) -> None:
        self.response_headers[key] = value

    def end_headers(self) -> None:
        pass


HUMAN = {"kind": "human", "authenticated": True, "tier": "human", "thread_id": "", "project_id": "", "alpha_handle": ""}
DEN_LEAD = {"kind": "agent", "authenticated": True, "tier": "den_lead", "thread_id": "t_den", "project_id": "", "alpha_handle": "wolfe"}
ALPHA_A = {"kind": "agent", "authenticated": True, "tier": "alpha", "thread_id": "t_a", "project_id": "proj_a", "alpha_handle": "torin"}
ALPHA_B = {"kind": "agent", "authenticated": True, "tier": "alpha", "thread_id": "t_b", "project_id": "proj_b", "alpha_handle": "koda"}
PUP = {"kind": "agent", "authenticated": True, "tier": "pup", "thread_id": "t_pup", "project_id": "proj_a", "alpha_handle": "nora"}


def _parse_parts(path: str) -> list[str]:
    return [seg for seg in path.split("/") if seg]


def _srv(*, demo_mode: bool = False) -> Any:
    return types.SimpleNamespace(DEMO_MODE=demo_mode)


# --- 1. Gate-3 Core Contracts -------------------------------------------------


def test_core_contracts_gate3_registry() -> None:
    data = json.loads(CORE_CONTRACTS_PATH.read_text(encoding="utf-8"))
    contracts = data["contracts"]
    slots = data["v1UiSlots"]

    assert len(contracts) == 20
    assert contracts["ui.slots"] == "1.1.0"
    assert contracts["browser.session"] == "1.0.0"

    assert len(slots) == 15
    for prior in PRIOR_14_SLOTS:
        assert prior in slots, f"prior UI slot {prior!r} missing"
    assert slots["workspace.dock"] == {
        "exclusive": True,
        "maxOwners": 1,
        "backingModule": "js/four-page-shell.js",
    }


# --- 2. Unrelated routes fall through -----------------------------------------


def test_unrelated_routes_return_false() -> None:
    broker = FakeBroker()
    h = FakeHandler(caller=HUMAN)
    assert br_routes.handle_get_browser(h, "/api/jobs", _parse_parts("/api/jobs"), {}, broker=broker) is False
    assert br_routes.handle_post_browser(h, "/api/tasks", _parse_parts("/api/tasks"), {}, broker=broker) is False
    assert br_routes.handle_delete_browser(h, "/api/tasks/1", _parse_parts("/api/tasks/1"), {}, broker=broker) is False


# --- 3. Auth, Demo Mode & Tier-3 boundaries -----------------------------------


def test_unauthenticated_and_invalid_token_rejected() -> None:
    broker = FakeBroker()
    h_unauth = FakeHandler(caller=None)
    assert br_routes.handle_get_browser(h_unauth, "/api/browser/profiles", broker=broker) is True
    assert h_unauth.status == 401

    h_bad = FakeHandler(caller={"kind": "invalid_token", "authenticated": False})
    assert br_routes.handle_post_browser(h_bad, "/api/browser/profiles", broker=broker) is True
    assert h_bad.status == 401


def test_demo_mode_blocks_mutations() -> None:
    broker = FakeBroker()
    srv = _srv(demo_mode=True)
    h1 = FakeHandler(caller=HUMAN, body={"label": "Demo"})
    assert br_routes.handle_post_browser(h1, "/api/browser/profiles", broker=broker, srv=srv) is True
    assert h1.status == 403
    assert h1.json_body["error"] == "demo_mode"

    h2 = FakeHandler(caller=HUMAN)
    assert br_routes.handle_delete_browser(h2, "/api/browser/profiles/p1", broker=broker, srv=srv) is True
    assert h2.status == 403
    assert h2.json_body["error"] == "demo_mode"


@pytest.mark.parametrize("agent", [DEN_LEAD, ALPHA_A, PUP], ids=["den_lead", "alpha", "pup"])
def test_human_only_endpoints_reject_all_agents(agent: dict[str, Any]) -> None:
    broker = FakeBroker()
    prof = broker.create_profile("Work", project_id="proj_a")
    sess = broker.start_session(prof["profile_id"], project_id="proj_a")
    sid = sess["session_id"]

    checks = [
        ("POST", "/api/browser/profiles", {"label": "X"}),
        ("DELETE", f"/api/browser/profiles/{prof['profile_id']}", {"confirm_name": "Work"}),
        ("POST", f"/api/browser/sessions/{sid}/resume", {}),
        ("POST", f"/api/browser/sessions/{sid}/popout", {"visible": True}),
        ("POST", f"/api/browser/sessions/{sid}/input", {"kind": "click", "x": 5, "y": 5}),
        ("GET", f"/api/browser/sessions/{sid}/stream", None),
        ("GET", f"/api/browser/sessions/{sid}/frame", None),
    ]
    for method, path, body in checks:
        h = FakeHandler(caller=agent, body=body)
        if method == "GET":
            handled = br_routes.handle_get_browser(h, path, _parse_parts(path), {}, broker=broker)
        elif method == "POST":
            handled = br_routes.handle_post_browser(h, path, _parse_parts(path), {}, body=body, broker=broker)
        else:
            handled = br_routes.handle_delete_browser(h, path, _parse_parts(path), {}, body=body, broker=broker)
        assert handled is True
        assert h.status == 403, f"{agent['tier']} should get 403 on {method} {path}, got {h.status}"
        assert h.json_body["error"] == "human_only"


def test_pup_forbidden_on_sessions_and_profiles() -> None:
    broker = FakeBroker()
    prof = broker.create_profile("Work", project_id="proj_a")
    sess = broker.start_session(prof["profile_id"], project_id="proj_a")
    sid = sess["session_id"]

    for method, path, body in (
        ("GET", "/api/browser/profiles", None),
        ("GET", "/api/browser/sessions", None),
        ("POST", "/api/browser/sessions", {"profile_id": prof["profile_id"]}),
        ("GET", f"/api/browser/sessions/{sid}", None),
        ("POST", f"/api/browser/sessions/{sid}/action", {"action": "navigate"}),
        ("POST", f"/api/browser/sessions/{sid}/takeover", {}),
        ("POST", f"/api/browser/sessions/{sid}/cancel", {}),
        ("GET", f"/api/browser/sessions/{sid}/audit", None),
    ):
        h = FakeHandler(caller=PUP, body=body)
        if method == "GET":
            br_routes.handle_get_browser(h, path, _parse_parts(path), {}, broker=broker)
        else:
            br_routes.handle_post_browser(h, path, _parse_parts(path), {}, body=body, broker=broker)
        assert h.status == 403, f"pup should get 403 on {method} {path}, got {h.status}"
        assert h.json_body["error"] == "pup_forbidden"


def test_project_alpha_scope_isolation() -> None:
    broker = FakeBroker()
    prof_b = broker.create_profile("ProjB", project_id="proj_b")
    sess_b = broker.start_session(prof_b["profile_id"], project_id="proj_b")

    h_list = FakeHandler(caller=ALPHA_A)
    br_routes.handle_get_browser(h_list, "/api/browser/sessions", broker=broker)
    assert h_list.status == 200
    assert h_list.json_body["sessions"] == []

    h_get = FakeHandler(caller=ALPHA_A)
    br_routes.handle_get_browser(h_get, f"/api/browser/sessions/{sess_b['session_id']}", broker=broker)
    assert h_get.status == 403
    assert h_get.json_body["error"] == "project_scope_violation"

    h_start = FakeHandler(caller=ALPHA_A, body={"profile_id": prof_b["profile_id"], "project_id": "proj_b"})
    br_routes.handle_post_browser(h_start, "/api/browser/sessions", broker=broker)
    assert h_start.status == 403
    assert h_start.json_body["error"] == "project_scope_violation"


# --- 4. Happy-path lifecycle --------------------------------------------------


def test_full_http_lifecycle() -> None:
    broker = FakeBroker()

    # Create profile (human)
    h = FakeHandler(caller=HUMAN, body={"label": "Docs Browser", "project_id": "proj_a", "allowed_domains": ["example.com"]})
    assert br_routes.handle_post_browser(h, "/api/browser/profiles", broker=broker) is True
    assert h.status == 201
    pid = h.json_body["profile"]["profile_id"]

    # Create second profile for query-param delete test
    h2 = FakeHandler(caller=HUMAN, body={"label": "Temp Profile"})
    br_routes.handle_post_browser(h2, "/api/browser/profiles", broker=broker)
    pid2 = h2.json_body["profile"]["profile_id"]

    # Alpha starts session
    h = FakeHandler(caller=ALPHA_A, body={"profile_id": pid, "initial_url": "https://example.com"})
    br_routes.handle_post_browser(h, "/api/browser/sessions", broker=broker)
    assert h.status == 201
    sid = h.json_body["session"]["session_id"]
    assert h.json_body["session"]["project_id"] == "proj_a"

    # Frame before any frame pushed -> 204
    h = FakeHandler(caller=HUMAN)
    br_routes.handle_get_browser(h, f"/api/browser/sessions/{sid}/frame", broker=broker)
    assert h.status == 204

    # Push frame -> 200
    broker.push_frame(sid, data_b64="RkFHRQ==")
    h = FakeHandler(caller=HUMAN)
    br_routes.handle_get_browser(h, f"/api/browser/sessions/{sid}/frame", broker=broker)
    assert h.status == 200
    assert h.json_body["frame"]["data_b64"] == "RkFHRQ=="

    # Agent action succeeds while in AGENT_CONTROL
    h = FakeHandler(caller=ALPHA_A, body={"action": "click", "params": {"selector": "#go"}})
    br_routes.handle_post_browser(h, f"/api/browser/sessions/{sid}/action", broker=broker)
    assert h.status == 200
    assert h.json_body["action"] == "click"

    # Takeover
    h = FakeHandler(caller=HUMAN, body={"reason": "login_wall"})
    br_routes.handle_post_browser(h, f"/api/browser/sessions/{sid}/takeover", broker=broker)
    assert h.status == 200
    assert h.json_body["session"]["state"] == "HUMAN_TAKEOVER"

    # Agent action blocked with 409 during HUMAN_TAKEOVER
    h = FakeHandler(caller=ALPHA_A, body={"action": "click", "params": {"selector": "#go"}})
    br_routes.handle_post_browser(h, f"/api/browser/sessions/{sid}/action", broker=broker)
    assert h.status == 409
    assert h.json_body["error"] == "human_takeover_active"

    # Human input forwarded
    h = FakeHandler(caller=HUMAN, body={"kind": "click", "x": 100, "y": 200})
    br_routes.handle_post_browser(h, f"/api/browser/sessions/{sid}/input", broker=broker)
    assert h.status == 200
    assert len(broker.inputs) == 1

    # Human toggles popout
    h = FakeHandler(caller=HUMAN, body={"visible": True})
    br_routes.handle_post_browser(h, f"/api/browser/sessions/{sid}/popout", broker=broker)
    assert h.status == 200
    assert h.json_body["session"]["popout_visible"] is True

    # Human resumes agent
    h = FakeHandler(caller=HUMAN)
    br_routes.handle_post_browser(h, f"/api/browser/sessions/{sid}/resume", broker=broker)
    assert h.status == 200
    assert h.json_body["session"]["state"] == "AGENT_CONTROL"

    # Audit log readable by Alpha
    h = FakeHandler(caller=ALPHA_A)
    br_routes.handle_get_browser(h, f"/api/browser/sessions/{sid}/audit", query={"limit": ["50"]}, broker=broker)
    assert h.status == 200
    actions = [e["action"] for e in h.json_body["entries"]]
    assert "session_started" in actions
    assert "takeover" in actions
    assert "resume" in actions

    # Cancel session
    h = FakeHandler(caller=ALPHA_A, body={"reason": "done"})
    br_routes.handle_post_browser(h, f"/api/browser/sessions/{sid}/cancel", broker=broker)
    assert h.status == 200
    assert h.json_body["session"]["state"] == "STOPPED"

    # Delete profile fails without matching confirm_name (400)
    h = FakeHandler(caller=HUMAN, body={})
    br_routes.handle_delete_browser(h, f"/api/browser/profiles/{pid}", broker=broker)
    assert h.status == 400
    assert h.json_body["error"] == "confirm_name_mismatch"

    # Delete profile succeeds with body confirm_name
    h = FakeHandler(caller=HUMAN, body={"confirm_name": "Docs Browser"})
    br_routes.handle_delete_browser(h, f"/api/browser/profiles/{pid}", broker=broker)
    assert h.status == 200
    assert h.json_body["deleted"] is True

    # Delete profile succeeds with query confirm_name
    h = FakeHandler(caller=HUMAN, headers={})
    br_routes.handle_delete_browser(
        h,
        f"/api/browser/profiles/{pid2}",
        query={"confirm_name": ["Temp Profile"]},
        broker=broker,
    )
    assert h.status == 200
    assert h.json_body["deleted"] is True


# --- 5. WebSocket RFC 6455 & SSE streaming ------------------------------------


def test_ws_accept_key_rfc6455_vector() -> None:
    # Official RFC 6455 Section 1.3 test vector
    assert br_routes.compute_ws_accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def test_ws_frame_encode_decode_roundtrip() -> None:
    short_payload = b'{"type":"state"}'
    encoded = br_routes.encode_ws_frame(short_payload, opcode=0x1)
    stream = io.BytesIO(encoded)
    assert br_routes.decode_ws_frame(stream.read) == (0x1, short_payload)

    # Medium (>125 bytes) masked client frame
    med_payload = b"x" * 300
    mask = b"\x01\x02\x03\x04"
    masked_bytes = bytes(b ^ mask[i & 3] for i, b in enumerate(med_payload))
    client_frame = struct.pack("!BBH", 0x81, 0x80 | 126, len(med_payload)) + mask + masked_bytes
    stream2 = io.BytesIO(client_frame)
    assert br_routes.decode_ws_frame(stream2.read) == (0x1, med_payload)


def test_ws_cross_origin_rejected_and_missing_key_rejected() -> None:
    broker = FakeBroker()
    prof = broker.create_profile("Stream")
    sess = broker.start_session(prof["profile_id"])
    sid = sess["session_id"]

    h_bad_origin = FakeHandler(
        caller=HUMAN,
        headers={
            "Upgrade": "websocket",
            "Host": "127.0.0.1:8787",
            "Origin": "http://evil.example:9999",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        },
    )
    br_routes.handle_get_browser(h_bad_origin, f"/api/browser/sessions/{sid}/stream", broker=broker)
    assert h_bad_origin.status == 403
    assert h_bad_origin.json_body["error"] == "origin_mismatch"

    h_no_key = FakeHandler(
        caller=HUMAN,
        headers={
            "Upgrade": "websocket",
            "Host": "127.0.0.1:8787",
            "Origin": "http://127.0.0.1:8787",
        },
    )
    br_routes.handle_get_browser(h_no_key, f"/api/browser/sessions/{sid}/stream", broker=broker)
    assert h_no_key.status == 400
    assert h_no_key.json_body["error"] == "missing_websocket_key"


def test_ws_handshake_and_input_forwarding() -> None:
    broker = FakeBroker()
    prof = broker.create_profile("WS")
    sess = broker.start_session(prof["profile_id"])
    sid = sess["session_id"]

    msg_bytes = json.dumps({"type": "input", "kind": "click", "x": 12, "y": 34}).encode("utf-8")
    mask = b"\x11\x22\x33\x44"
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(msg_bytes))
    in_frame = struct.pack("!BB", 0x81, 0x80 | len(msg_bytes)) + mask + masked
    close_frame = struct.pack("!BB", 0x88, 0x80) + mask

    # Put a sentinel into the subscriber queue after verifying 101 by using a custom rfile?
    # Note: FakeHandler.rfile is BytesIO (no fileno), so we test the live queue -> WS push + unsubscribe cleanly.
    h = FakeHandler(
        caller=HUMAN,
        headers={
            "Upgrade": "websocket",
            "Host": "127.0.0.1:8787",
            "Origin": "http://127.0.0.1:8787",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        },
        raw_body=in_frame + close_frame,
    )
    broker.push_frame(sid, data_b64=base64.b64encode(b"jpeg").decode("ascii"))
    orig_sub = broker.subscribe_stream

    def _sub_and_stop(session_id: str) -> queue.Queue[Any]:
        q = orig_sub(session_id)
        q.put(None)  # end stream cleanly after initial snapshot
        return q

    broker.subscribe_stream = _sub_and_stop  # type: ignore[method-assign]
    br_routes.handle_get_browser(h, f"/api/browser/sessions/{sid}/stream", broker=broker)
    assert h.status == 101
    assert h.response_headers["Sec-WebSocket-Accept"] == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
    assert h.response_headers["Upgrade"] == "websocket"
    out = io.BytesIO(h.wfile.getvalue())
    op1, p1 = br_routes.decode_ws_frame(out.read)
    op2, p2 = br_routes.decode_ws_frame(out.read)
    assert op1 == 0x1 and json.loads(p1.decode("utf-8"))["type"] == "state"
    assert op2 == 0x1 and json.loads(p2.decode("utf-8"))["type"] == "frame"
    assert broker.subscribers.get(sid, []) == []


def test_sse_stream_event_format_once() -> None:
    broker = FakeBroker()
    prof = broker.create_profile("SSE")
    sess = broker.start_session(prof["profile_id"])
    sid = sess["session_id"]
    broker.push_frame(sid, data_b64="SU1H")

    h = FakeHandler(caller=HUMAN)
    br_routes.handle_get_browser(
        h,
        f"/api/browser/sessions/{sid}/stream",
        query={"once": ["1"]},
        broker=broker,
    )
    assert h.status == 200
    assert "text/event-stream" in h.response_headers["Content-Type"]
    raw = h.wfile.getvalue().decode("utf-8")
    assert raw.startswith("retry: 250\n\n")
    assert "event: state\ndata: " in raw
    assert "event: frame\ndata: " in raw
    assert '"data_b64": "SU1H"' in raw
    assert broker.subscribers.get(sid, []) == []
