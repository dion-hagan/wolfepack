#!/usr/bin/env python3
"""Hermetic HTTP integration tests for Repo-Default Memory Templates & Reset
(wp-36c.3 Phase 2): the extracted ``packages/wolfeden/memory_routes.py`` module
wired into ``server.py``.

Covers, against a real in-process WolfeDen HTTP server (``:0``, loopback only):

1. ``GET /api/memory/defaults`` — the per-kind repo-default vs current bundle
   (``user`` / ``memory`` / ``rules``), each carrying ``default_content`` /
   ``default_tokens`` / ``current_content`` / ``current_tokens`` /
   ``matches_default``. Read-only and unauthenticated, exactly like the twin
   ``GET /api/memory`` read, and it never creates the memory store on disk.
2. ``POST /api/memory/reset`` auth — unauthenticated -> 401, an
   agent/Alpha/Pup bearer token -> 403 ``human_approval_required``, and
   ``DEMO_MODE=True`` -> 403.
3. ``POST /api/memory/reset`` body validation — missing/false ``confirm`` ->
   400 ``confirm_required``, unknown ``kind`` -> 400, unknown ``mode`` -> 400,
   and a budget overrun -> 400 ``budget_exceeded``; nothing is written on any
   refusal.
4. ``POST /api/memory/reset`` happy paths — Human auth + ``confirm: true``
   resets ``rules`` to the repo default and snapshots the previous content into
   a timestamped ``backups/RULES-*.md`` file, ``mode="clear"`` writes the clean
   stub, and ``kind="all"`` resets all three docs; each answers
   ``200 {**result, "state": <memory_state>}``.

Hermeticity: the ``tests._isolation`` sandbox is installed before any wolfeden
import, so ``WOLFEPACK_MEMORY_DIR`` (and every other state path) points at a
throwaway temp dir; every write lands under the sandbox's ``.wolfepack/memory``.
The only network use is the loopback test server; the live ``~/.wolfepack`` and
a live ``:4100`` are never contacted. Resets run with ``sync`` left at its
default (``True``), so provider fan-out writes only into the sandboxed home.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import re
import sys
import threading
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

import memory_store as _memory_store  # noqa: E402
import server as _server  # noqa: E402

_BACKUP_NAME_RE = re.compile(r"^RULES-\d{8}T\d{6}Z\.md$")


class _MemoryHarness:
    """Minimal in-process WolfeDen server with the memory store fenced in temp.

    ``WOLFEPACK_MEMORY_DIR`` is repointed at a fresh per-test directory (the
    isolation sandbox's own memory dir is process-shared, so a ``config.json``
    budget written by one test would otherwise leak into the next). The store
    resolves the env var at call time, so no module patching is needed: a
    reset's backups, docs and fan-out all land under this test's temp dir.
    """

    def __init__(self, tmp_path):
        self.tmp = pathlib.Path(tmp_path).resolve() / "memory-http"
        self._patchers = []
        self._saved_env = None

    # -- lifecycle -----------------------------------------------------------

    def start(self):
        self.tmp.mkdir(parents=True, exist_ok=True)
        self._saved_env = os.environ.get("WOLFEPACK_MEMORY_DIR")
        self.mem_dir = self.tmp / "memory"
        os.environ["WOLFEPACK_MEMORY_DIR"] = str(self.mem_dir)
        # Every memory-store write for these tests must stay out of live home state.
        assert not _isolation.is_under_live_home_state(self.mem_dir), self.mem_dir

        def _patch(target, attr, **kwargs):
            patcher = mock.patch.object(target, attr, **kwargs)
            self._patchers.append(patcher)
            return patcher.start()

        _patch(_server, "DEMO_MODE", new=False)
        _patch(_server.WolfeDenHandler, "log_message", return_value=None)

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()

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
        try:
            _server._reset_runtime_tokens_cache()
            _server._invalidate_sessions_cache()
        except Exception:
            pass
        if self._saved_env is None:
            os.environ.pop("WOLFEPACK_MEMORY_DIR", None)
        else:
            os.environ["WOLFEPACK_MEMORY_DIR"] = self._saved_env

    # -- helpers -------------------------------------------------------------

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

    def _token(self, thread_id, *, tier=None, alpha_handle=None):
        return _server._issue_thread_token(thread_id, tier=tier, alpha_handle=alpha_handle)

    def _auth(self, token):
        return {"Authorization": "Bearer " + str(token)}

    def _reset(self, body, headers=None):
        return self._req("POST", "/api/memory/reset", body, headers=headers)

    def _doc(self, name):
        return self.mem_dir / name

    def _backups(self, kind):
        backup_dir = self.mem_dir / "backups"
        if not backup_dir.is_dir():
            return []
        return sorted(backup_dir.glob(f"{kind.upper()}-*.md"))


@pytest.fixture
def h(tmp_path):
    harness = _MemoryHarness(tmp_path)
    harness.start()
    try:
        yield harness
    finally:
        harness.stop()


# ---------------------------------------------------------------------------
# GET /api/memory/defaults
# ---------------------------------------------------------------------------


class TestMemoryDefaults:
    def test_defaults_bundle_shape_and_fresh_store(self, h):
        status, body = h._req("GET", "/api/memory/defaults", headers={})
        assert status == 200 and body["ok"] is True, body
        defaults = body["defaults"]
        assert set(defaults) == {"user", "memory", "rules"}
        for kind, entry in defaults.items():
            assert set(entry) == {
                "default_content",
                "default_tokens",
                "current_content",
                "current_tokens",
                "matches_default",
            }, kind
            assert entry["default_content"].strip(), kind
            assert entry["default_tokens"] == _memory_store.estimate_tokens(
                entry["default_content"]
            ), kind
            # A pure read on a missing store: nothing seeded, nothing matches.
            assert entry["current_content"] == ""
            assert entry["current_tokens"] == 0
            assert entry["matches_default"] is False
        # The bundle read must not have created the store on disk.
        assert not h.mem_dir.exists()

    def test_defaults_requires_no_credentials(self, h):
        # No human token, no bearer token: still 200 (mirrors GET /api/memory).
        status, body = h._req("GET", "/api/memory/defaults", headers={})
        assert status == 200 and body["ok"] is True, body

    def test_defaults_reflects_reset(self, h):
        status, body = h._reset({"kind": "all", "confirm": True, "sync": False})
        assert status == 200, body
        status, body = h._req("GET", "/api/memory/defaults")
        assert status == 200, body
        for kind in ("user", "memory", "rules"):
            assert body["defaults"][kind]["matches_default"] is True, kind
            assert body["defaults"][kind]["current_content"] == (
                _memory_store.get_repo_default(kind)
            ), kind


# ---------------------------------------------------------------------------
# POST /api/memory/reset — auth
# ---------------------------------------------------------------------------


class TestMemoryResetAuth:
    def test_unauthenticated_rejected(self, h):
        status, body = h._reset({"kind": "rules", "confirm": True}, headers={})
        assert status == 401, body
        assert body["code"] == "human_auth_required", body

    def test_invalid_bearer_token_rejected(self, h):
        status, body = h._reset(
            {"kind": "rules", "confirm": True},
            headers={"Authorization": "Bearer not-a-real-token"},
        )
        assert status == 401, body
        assert body["code"] == "invalid_thread_token", body

    def test_agent_tokens_forbidden(self, h):
        for tid, tier in (
            ("harness:alpha-x", "alpha"),
            ("harness:beta-x", "beta"),
            ("harness:pup-x", "pup"),
            ("harness:den-x", "den_lead"),
        ):
            tok = h._token(tid, tier=tier)
            status, body = h._reset(
                {"kind": "rules", "confirm": True}, headers=h._auth(tok)
            )
            assert status == 403, (tier, body)
            assert body["code"] == "human_approval_required", (tier, body)

    def test_demo_mode_forbidden(self, h):
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, body = h._reset({"kind": "rules", "confirm": True})
        assert status == 403, body
        assert "demo" in body["error"].lower(), body


# ---------------------------------------------------------------------------
# POST /api/memory/reset — body validation
# ---------------------------------------------------------------------------


class TestMemoryResetValidation:
    def test_missing_confirm_rejected(self, h):
        status, body = h._reset({"kind": "rules"})
        assert status == 400, body
        assert body["code"] == "confirm_required", body
        assert not h.mem_dir.exists()

    def test_false_confirm_rejected(self, h):
        for bad_confirm in (False, "true", "false", "1", 1, 0, None):
            status, body = h._reset({"kind": "rules", "confirm": bad_confirm})
            assert status == 400, (bad_confirm, body)
            assert body["code"] == "confirm_required", (bad_confirm, body)
        assert not h.mem_dir.exists()

    def test_non_object_json_body_rejected(self, h):
        status, body = h._reset(["not", "an", "object"])
        assert status == 400 and body["ok"] is False, body
        assert not h.mem_dir.exists()

    def test_invalid_json_rejected(self, h):
        conn = http.client.HTTPConnection(
            "127.0.0.1", h.httpd.server_address[1], timeout=15
        )
        try:
            data = b"{not json"
            conn.request(
                "POST", "/api/memory/reset", body=data,
                headers={
                    _server.HUMAN_SESSION_HEADER: _server.get_human_session_token(),
                    "Content-Type": "application/json",
                    "Content-Length": str(len(data)),
                },
            )
            resp = conn.getresponse()
            status = resp.status
            payload = json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()
        assert status == 400 and payload["ok"] is False, payload

    def test_unknown_kind_rejected(self, h):
        status, body = h._reset({"kind": "bogus", "confirm": True})
        assert status == 400, body
        assert body["code"] == "invalid_reset", body
        assert not h.mem_dir.exists()

    def test_unknown_mode_rejected(self, h):
        status, body = h._reset({"kind": "rules", "mode": "wipe", "confirm": True})
        assert status == 400, body
        assert body["code"] == "invalid_reset", body

    def test_budget_overrun_rejected(self, h):
        h.mem_dir.mkdir(parents=True, exist_ok=True)
        (h.mem_dir / "config.json").write_text(
            json.dumps({"rules_budget": 100}), encoding="utf-8", newline="\n"
        )
        (h.mem_dir / "RULES.md").write_text(
            "# Mine\n\n- [2026-01-01] Custom\n", encoding="utf-8", newline="\n"
        )
        status, body = h._reset({"kind": "rules", "confirm": True})
        assert status == 400, body
        assert body["code"] == "budget_exceeded", body
        assert body["kind"] == "rules" and body["budget"] == 100, body
        # Refused before writing: the custom doc survives and no backup exists.
        assert "Custom" in h._doc("RULES.md").read_text(encoding="utf-8")
        assert h._backups("rules") == []


# ---------------------------------------------------------------------------
# POST /api/memory/reset — happy paths
# ---------------------------------------------------------------------------


class TestMemoryResetHappyPath:
    def test_reset_rules_to_default_with_backup(self, h):
        h.mem_dir.mkdir(parents=True, exist_ok=True)
        (h.mem_dir / "RULES.md").write_text(
            "# My Ledger\n\n- [2026-01-01] My custom rule\n",
            encoding="utf-8", newline="\n",
        )
        status, body = h._reset({"kind": "rules", "confirm": True, "sync": False})
        assert status == 200 and body["ok"] is True, body
        assert body["mode"] == "default", body
        assert [r["kind"] for r in body["reset"]] == ["rules"], body
        # Timestamped backup holds the pre-reset content.
        assert set(body["backups"]) == {"rules"}, body
        backup = pathlib.Path(body["backups"]["rules"])
        assert backup.is_file() and _BACKUP_NAME_RE.match(backup.name), backup.name
        assert "My custom rule" in backup.read_text(encoding="utf-8")
        assert h._backups("rules") == [backup]
        # The doc now carries the repo default.
        assert h._doc("RULES.md").read_text(encoding="utf-8") == (
            _memory_store.get_repo_default("rules")
        )
        # The response's embedded state read initializes the store (default
        # initialize=True, exactly like GET /api/memory), so the siblings are
        # seeded from their repo defaults rather than left absent.
        assert h._doc("USER.md").is_file()
        assert h._doc("MEMORY.md").is_file()
        # The response embeds the refreshed memory state.
        assert "state" in body and body["state"]["rules"]["kind"] == "rules", body
        assert body["state"]["rules"]["content"] == _memory_store.get_repo_default("rules")

    def test_clear_memory_writes_stub_with_backup(self, h):
        h.mem_dir.mkdir(parents=True, exist_ok=True)
        (h.mem_dir / "MEMORY.md").write_text(
            "# Durable\n\nSome remembered fact.\n", encoding="utf-8", newline="\n"
        )
        status, body = h._reset(
            {"kind": "memory", "mode": "clear", "confirm": True, "sync": False}
        )
        assert status == 200, body
        assert body["mode"] == "clear", body
        assert [r["kind"] for r in body["reset"]] == ["memory"], body
        assert h._doc("MEMORY.md").read_text(encoding="utf-8") == (
            _memory_store.get_clear_template("memory")
        )
        assert set(body["backups"]) == {"memory"}, body
        assert "remembered fact" in pathlib.Path(
            body["backups"]["memory"]
        ).read_text(encoding="utf-8")
        assert "state" in body and body["state"]["memory"]["kind"] == "memory"

    def test_reset_all_three_docs(self, h):
        _memory_store.ensure_initialized(h.mem_dir)  # seed all three
        (h.mem_dir / "USER.md").write_text("# Mine\n", encoding="utf-8", newline="\n")
        status, body = h._reset({"kind": "all", "confirm": True, "sync": False})
        assert status == 200, body
        assert [r["kind"] for r in body["reset"]] == ["user", "memory", "rules"], body
        assert set(body["backups"]) == {"user", "memory", "rules"}, body
        for kind, name in (("user", "USER.md"), ("memory", "MEMORY.md"), ("rules", "RULES.md")):
            assert h._doc(name).read_text(encoding="utf-8") == (
                _memory_store.get_repo_default(kind)
            ), kind
        assert body["state"]["total_tokens"] >= 0

    def test_default_mode_and_kind_defaults(self, h):
        # kind omitted -> "" -> reset refuses (no silent 'all'); mode omitted -> 'default'.
        status, body = h._reset({"confirm": True, "sync": False})
        assert status == 400, body
        assert body["code"] == "invalid_reset", body

    def test_missing_doc_creates_without_backup(self, h):
        status, body = h._reset({"kind": "rules", "confirm": True, "sync": False})
        assert status == 200, body
        assert body["backups"] == {}, body
        assert body["reset"][0]["backed_up"] is False, body
        assert h._doc("RULES.md").is_file()

    def test_reset_sync_true_fans_out_to_isolated_providers(self, h, tmp_path):
        fake_home = tmp_path / "sync-home"
        (fake_home / ".claude" / "rules").mkdir(parents=True)
        with mock.patch.object(pathlib.Path, "home", staticmethod(lambda: fake_home)):
            status, body = h._reset({"kind": "rules", "confirm": True, "sync": True})
        assert status == 200, body
        assert isinstance(body.get("sync"), dict), body
        written_paths = [w["path"] for w in body["sync"].get("written", [])]
        assert any(str(fake_home) in p for p in written_paths), written_paths


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
