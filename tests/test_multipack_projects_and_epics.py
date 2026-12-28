#!/usr/bin/env python3
"""Hermetic test suite for Phase 1 Multi-Pack Projects v3, Merge API,
Bridge #project/pack addressing, Per-Pack Den Lead Sovereignty, Atomic Bead
Claiming, and Section 5.4 Initiatives/Epics.

Hermeticity (Standing Rule #7):
- Installs ``tests._isolation.install_test_sandbox()`` before importing any
  WolfeDen backend module.
- Isolates all storage (projects index/manifests, den-lead, bridge log, runtime
  tokens, runs, config, alphas, profiles, fake ``bd`` DB) inside per-test
  ``tempfile.TemporaryDirectory()`` folders.
- Zero live ``~/.claude/`` or ``~/.wolfepack/`` mutation; zero external network
  calls; all HTTP servers bind to ``("127.0.0.1", 0)``.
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

import beads_store as _beads_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import permissions as _permissions  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


# ---------------------------------------------------------------------------
# Cross-platform fake `bd` 1.4.0 CLI supporting epics, --parent, parent-child
# ---------------------------------------------------------------------------

_FAKE_BD_V14_TEMPLATE = r'''#!/usr/bin/env python3
"""Fake `bd` 1.4.0 CLI stub with native epic, --parent & parent-child deps."""
import datetime
import json
import os
import sys

DB_PATH = __DB_PATH__
KNOWN_FLAGS = {
    "status", "assignee", "notes", "priority", "title", "description",
    "add-label", "remove-label", "reason", "type", "labels", "deps",
    "label", "limit", "parent",
}
BOOL_FLAGS = {"json", "all", "force"}


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _fail(msg, code=1):
    sys.stderr.write("fake bd: " + msg + "\n")
    raise SystemExit(code)


def _load():
    try:
        with open(DB_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _save(beads):
    tmp = DB_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(beads, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, DB_PATH)


def _emit(payload):
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")


def _parse(argv):
    pos = []
    parsed = {}
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok.startswith("--") and tok[2:] in BOOL_FLAGS:
            parsed.setdefault(tok[2:], []).append("1")
            i += 1
        elif tok.startswith("--") and tok[2:] in KNOWN_FLAGS:
            if i + 1 >= len(argv):
                _fail("missing value for " + tok)
            parsed.setdefault(tok[2:], []).append(argv[i + 1])
            i += 2
        elif tok.startswith("-"):
            _fail("unknown flag: " + tok)
        else:
            pos.append(tok)
            i += 1
    return pos, parsed


def _one(parsed, name, default=None):
    vals = parsed.get(name)
    return vals[0] if vals else default


def _find(beads, bid):
    for b in beads:
        if str(b.get("id")) == bid:
            return b
    _fail("bead not found: " + bid)


def _next_id(beads):
    existing = {str(b.get("id")) for b in beads}
    n = len(beads) + 1
    while f"wp-{n:03d}" in existing:
        n += 1
    return f"wp-{n:03d}"


def _is_ready(bead, by_id):
    if str(bead.get("status") or "").lower() != "open":
        return False
    for dep in (bead.get("dependencies") or []):
        if isinstance(dep, dict):
            dtype = str(dep.get("type") or dep.get("dependency_type") or "blocks").lower()
            if dtype == "parent-child":
                continue
            target = str(dep.get("depends_on_id") or dep.get("id") or "")
            dep_b = by_id.get(target)
            if dep_b is None or str(dep_b.get("status") or "").lower() != "closed":
                return False
    return True


def main():
    argv = sys.argv[1:]
    if not argv or argv[0] in ("--version", "version"):
        sys.stdout.write("bd version 1.4.0 (fake)\n")
        return 0
    cmd, rest = argv[0], argv[1:]
    beads = _load()
    if cmd in ("list", "ready"):
        _pos, parsed = _parse(rest)
        ready_only = cmd == "ready"
        status = _one(parsed, "status")
        assignee = _one(parsed, "assignee")
        label = _one(parsed, "label")
        limit = _one(parsed, "limit")
        show_all = bool(_one(parsed, "all"))
        by_id = {str(b["id"]): b for b in beads}
        out = []
        for b in beads:
            st = str(b.get("status") or "").lower()
            if ready_only:
                if not _is_ready(b, by_id):
                    continue
            elif status and st != status.lower():
                continue
            elif not status and not show_all and st == "closed":
                continue
            if assignee and str(b.get("assignee") or "") != assignee:
                continue
            if label and label not in [str(x) for x in (b.get("labels") or [])]:
                continue
            out.append(b)
        if limit is not None:
            out = out[: max(0, int(limit))]
        _emit(out)
        return 0
    if cmd == "show":
        pos, _ = _parse(rest)
        if not pos:
            _fail("show requires id")
        for b in beads:
            if str(b.get("id")) == pos[0]:
                _emit(b)
                return 0
        _emit([])
        return 0
    if cmd == "create":
        _pos, parsed = _parse(rest)
        title = _one(parsed, "title")
        if not title:
            _fail("create requires --title")
        bid = _next_id(beads)
        labels = [x.strip() for x in (_one(parsed, "labels", "") or "").split(",") if x.strip()]
        parent = _one(parsed, "parent")
        deps = []
        for raw_dep in [x.strip() for x in (_one(parsed, "deps", "") or "").split(",") if x.strip()]:
            if ":" in raw_dep:
                dt, did = raw_dep.split(":", 1)
            else:
                dt, did = "blocks", raw_dep
            deps.append({"issue_id": bid, "depends_on_id": did, "type": dt})
        if parent:
            deps.append({"issue_id": bid, "depends_on_id": parent, "type": "parent-child"})
        now = _now()
        bead = {
            "id": bid,
            "title": title,
            "status": "open",
            "priority": int(_one(parsed, "priority", "2")) if str(_one(parsed, "priority", "2")).isdigit() else _one(parsed, "priority", "2"),
            "labels": labels,
            "assignee": _one(parsed, "assignee"),
            "description": _one(parsed, "description", ""),
            "issue_type": _one(parsed, "type", "task"),
            "dependencies": deps,
            "created_at": now,
            "updated_at": now,
        }
        if parent:
            bead["parent"] = parent
        beads.append(bead)
        _save(beads)
        _emit(bead)
        return 0
    if cmd == "update":
        pos, parsed = _parse(rest)
        if not pos:
            _fail("update requires id")
        b = _find(beads, pos[0])
        if _one(parsed, "status"):
            b["status"] = _one(parsed, "status").lower()
        if _one(parsed, "assignee") is not None:
            b["assignee"] = _one(parsed, "assignee")
        if _one(parsed, "priority"):
            b["priority"] = _one(parsed, "priority")
        if _one(parsed, "title"):
            b["title"] = _one(parsed, "title")
        if _one(parsed, "description") is not None:
            b["description"] = _one(parsed, "description")
        if _one(parsed, "type"):
            b["issue_type"] = _one(parsed, "type").lower()
        if parsed.get("notes"):
            b.setdefault("notes", []).extend(parsed["notes"])
        for lab in (parsed.get("add-label") or []):
            if lab not in b.setdefault("labels", []):
                b["labels"].append(lab)
        for lab in (parsed.get("remove-label") or []):
            b["labels"] = [x for x in b.get("labels", []) if x != lab]
        b["updated_at"] = _now()
        _save(beads)
        _emit(b)
        return 0
    if cmd == "dep":
        pos, parsed = _parse(rest)
        if len(pos) < 3 or pos[0] not in ("add", "remove"):
            _fail("usage: dep add|remove child parent")
        action, child_id, dep_id = pos[0], pos[1], pos[2]
        child = _find(beads, child_id)
        _find(beads, dep_id)
        dep_type = _one(parsed, "type", "blocks")
        deps = child.setdefault("dependencies", [])
        if action == "add":
            if not any(d.get("depends_on_id") == dep_id and d.get("type") == dep_type for d in deps):
                deps.append({"issue_id": child_id, "depends_on_id": dep_id, "type": dep_type})
            if dep_type == "parent-child":
                child["parent"] = dep_id
        else:
            child["dependencies"] = [d for d in deps if d.get("depends_on_id") != dep_id]
        child["updated_at"] = _now()
        _save(beads)
        _emit({"issue_id": child_id, "depends_on_id": dep_id, "type": dep_type})
        return 0
    if cmd == "close":
        pos, parsed = _parse(rest)
        if not pos:
            _fail("close requires id")
        b = _find(beads, pos[0])
        if b.get("assignee") and not _one(parsed, "force"):
            _fail("assigned bead requires --force")
        b["status"] = "closed"
        b["updated_at"] = _now()
        _save(beads)
        _emit(b)
        return 0
    _fail("unknown command: " + cmd)


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path: pathlib.Path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


class _HermeticMultipackBase(unittest.TestCase):
    """Shared hermetic WolfeDen HTTP + fake-bd harness."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-3mv-test-", ignore_cleanup_errors=True)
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
        self.repo_gamma = self.tmp / "repo-gamma"
        for d in (self.repo_acme, self.repo_nova, self.repo_gamma):
            d.mkdir(parents=True, exist_ok=True)

        self.bd_db_path = self.tmp / "fake-bd-db.json"
        self.bd_script = self.tmp / "fake_bd.py"
        self.bd_script.write_text(
            _FAKE_BD_V14_TEMPLATE.replace("__DB_PATH__", repr(str(self.bd_db_path))),
            encoding="utf-8",
            newline="\n",
        )
        _write_json(self.bd_db_path, [])

        _write_json(
            self.config_path,
            {
                "default_cwd": str(self.repo_acme),
                "warm_sessions_enabled": False,
                "archived_ids": [],
                "pinned_ids": [],
            },
        )
        _write_json(
            self.alphas_path,
            {
                "alphas": [
                    {"handle": "sara", "name": "Sara", "model": "claude-opus"},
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
                    {"id": "local-qwen4", "name": "Local", "slots": {"alpha": "local-basalt"}},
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
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
                    "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log_path),
                    "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                    "WOLFEPACK_DEN_LEAD_PATH": str(self.den_lead_path),
                    "WOLFEPACK_BD_BIN": str(self.bd_script),
                },
            )
        )

        _server._reset_runtime_tokens_cache()
        _server._invalidate_sessions_cache()
        _bridge.reset_cooldown_cache()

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

    def _req(self, method: str, path: str, body=None, *, headers=None):
        url = self.base_url + path
        if headers is None:
            # headers=None models the owner's browser driving the UI; tests that mean
            # an agent or an anonymous caller pass headers explicitly (e.g. the
            # Bearer/Den Lead headers below). H9 (wp-h9q.2) gates every mutating
            # route behind the per-process Human session token, so a tokenless owner
            # request would 401 before reaching the handler under test.
            req_headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        else:
            req_headers = dict(headers)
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
            "started_at": "2026-12-19T10:00:00Z",
            "updated_at": "2026-12-19T10:01:00Z",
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

    def _auth_header(self, thread_id: str, *, project_id: str, tier: str, alpha_handle: str = "") -> dict:
        tok = _server._issue_thread_token(
            thread_id, project_id=project_id, tier=tier, alpha_handle=alpha_handle
        )
        return {"Authorization": f"Bearer {tok}"}


# ---------------------------------------------------------------------------
# 1. Project Schema v3 & Lossless v2 -> v3 Upgrade + Mirrors
# ---------------------------------------------------------------------------


class TestProjectsV3AndMirrors(_HermeticMultipackBase):
    def test_hermetic_paths_never_touch_live_home(self):
        self.assertTrue(str(_projects.PROJECTS_PATH.resolve()).startswith(str(self.tmp)))
        self.assertTrue(str(_projects.PROJECTS_DIR.resolve()).startswith(str(self.tmp)))
        self.assertTrue(str(_bridge.BRIDGE_LOG_PATH.resolve()).startswith(str(self.tmp)))
        self.assertFalse(_isolation.is_under_live_home_state(_projects.PROJECTS_PATH))
        self.assertFalse(_isolation.is_under_live_home_state(_projects.PROJECTS_DIR))

    def test_lossless_v2_to_v3_upgrade_and_top_level_mirrors(self):
        v2_manifest = {
            "version": 2,
            "id": "proj_v2legacy",
            "slug": "acme-legacy",
            "name": "Acme Legacy",
            "description": "Migrated from v2",
            "status": "active",
            "color": "#6bc48c",
            "root_cwd": str(self.repo_acme),
            "cwd": str(self.repo_acme),
            "extra_dirs": [],
            "isolation_mode": "write_fenced",
            "lead_alpha_handle": "vela",
            "lead_thread_id": "harness:legacy-seat-1",
            "model_stack_id": "neon",
            "pending_stack_proposal": None,
            "repo_slug": "acme/legacy",
            "check_cmd": "pytest -q",
            "bridge_policy": dict(_projects.DEFAULT_BRIDGE_POLICY),
            "permission_delegation": dict(_projects.DEFAULT_PERMISSION_DELEGATION),
            "created_at": "2026-12-01T00:00:00Z",
            "updated_at": "2026-12-02T00:00:00Z",
        }
        _write_json(self.projects_dir / "proj_v2legacy" / "project.json", v2_manifest)
        _write_json(
            self.projects_path,
            {"projects": [v2_manifest], "thread_projects": {"harness:legacy-seat-1": "proj_v2legacy"}},
        )

        state = _projects.load_projects_state()
        self.assertEqual(len(state["projects"]), 1)
        proj = state["projects"][0]

        # Upgraded to v3 with single synthesized default active Pack.
        self.assertEqual(proj["version"], 3)
        self.assertEqual(len(proj["packs"]), 1)
        pack = proj["packs"][0]
        self.assertEqual(pack["id"], "pack_neon")
        self.assertEqual(pack["slug"], "neon")
        self.assertEqual(pack["model_stack_id"], "neon")
        self.assertEqual(pack["lead_alpha_handle"], "vela")
        self.assertEqual(pack["lead_thread_id"], "harness:legacy-seat-1")
        self.assertEqual(pack["state"], "active")
        self.assertEqual(pack["priority"], 1)
        self.assertEqual(proj["primary_pack_id"], "pack_neon")
        self.assertEqual(proj["pack_policy"]["mode"], "single")
        self.assertEqual(proj["legacy_slug_aliases"], [])
        self.assertEqual(proj["thread_packs"].get("harness:legacy-seat-1"), "pack_neon")

        # Backwards-compatible top-level mirrors match primary active pack.
        self.assertEqual(proj["model_stack_id"], "neon")
        self.assertEqual(proj["lead_alpha_handle"], "vela")
        self.assertEqual(proj["lead_thread_id"], "harness:legacy-seat-1")

        # Updating top-level fields via legacy v2 caller propagates to primary pack.
        updated, _ = _projects.update_project(
            "proj_v2legacy",
            {"model_stack_id": "claude", "lead_alpha_handle": "wolfe"},
        )
        self.assertEqual(updated["model_stack_id"], "claude")
        self.assertEqual(updated["lead_alpha_handle"], "wolfe")
        self.assertEqual(updated["packs"][0]["model_stack_id"], "claude")
        self.assertEqual(updated["packs"][0]["lead_alpha_handle"], "wolfe")


# ---------------------------------------------------------------------------
# 2. Pack CRUD & Failover HTTP APIs
# ---------------------------------------------------------------------------


class TestPackCrudAndFailoverHTTP(_HermeticMultipackBase):
    def test_pack_crud_delete_guards_and_failover(self):
        proj, _ = _projects.create_project(
            {
                "name": "AcmeApp",
                "slug": "acme-app",
                "root_cwd": str(self.repo_acme),
                "model_stack_id": "neon",
                "lead_alpha_handle": "torin",
            }
        )
        pid = proj["id"]
        primary_pack_id = proj["primary_pack_id"]

        # GET /api/projects and GET /api/projects/<id>/packs expose v3 shape + mirrors.
        st, body = self._req("GET", "/api/projects")
        self.assertEqual(st, 200)
        p_out = next(p for p in body["projects"] if p["id"] == pid)
        self.assertEqual(p_out["version"], 3)
        self.assertEqual(p_out["model_stack_id"], "neon")
        self.assertEqual(len(p_out["packs"]), 1)

        st, packs_body = self._req("GET", f"/api/projects/{pid}/packs")
        self.assertEqual(st, 200)
        self.assertEqual(packs_body["primary_pack_id"], primary_pack_id)

        # Deleting the last pack is refused (409 last_pack).
        st, del_last = self._req("DELETE", f"/api/projects/{pid}/packs/{primary_pack_id}")
        self.assertEqual(st, 409)
        self.assertEqual(del_last["code"], "last_pack")

        # POST /api/projects/<id>/packs attaches a standby Claude pack.
        st, created = self._req(
            "POST",
            f"/api/projects/{pid}/packs",
            {
                "name": "Claude",
                "slug": "claude",
                "model_stack_id": "claude",
                "lead_alpha_handle": "wolfe",
                "state": "standby",
                "priority": 2,
                "concurrency_cap": 4,
                "label_affinity": ["backend", "migrations"],
            },
        )
        self.assertEqual(st, 201)
        claude_pack = created["pack"]
        self.assertEqual(claude_pack["id"], "pack_claude")
        self.assertEqual(created["project"]["pack_policy"]["mode"], "failover")
        self.assertEqual(claude_pack["label_affinity"], ["backend", "migrations"])

        # Duplicate pack slug rejected with 400.
        st, dup = self._req("POST", f"/api/projects/{pid}/packs", {"name": "Claude 2", "slug": "claude"})
        self.assertEqual(st, 400)

        # PATCH /api/projects/<id>/packs/<pack_id> updates concurrency & affinity.
        st, patched = self._req(
            "PATCH",
            f"/api/projects/{pid}/packs/pack_claude",
            {"concurrency_cap": 5, "label_affinity": ["backend", "api"]},
        )
        self.assertEqual(st, 200)
        self.assertEqual(patched["pack"]["concurrency_cap"], 5)
        self.assertEqual(patched["pack"]["label_affinity"], ["backend", "api"])

        # Seed a live lead seat for pack_claude and test POST /api/projects/<id>/failover.
        claude_seat = self._seed_harness_session(
            "seat-claude-1", cwd=self.repo_acme, role="alpha", project_id=pid, pack_id="pack_claude", status="done"
        )
        _projects.set_project_lead_seat(pid, lead_alpha_handle="wolfe", lead_thread_id=claude_seat, pack_id="pack_claude")

        delivered_notes = []

        def _fake_deliver(tid, text, *, is_bridge_reply=False):
            delivered_notes.append((tid, text))
            return True, ""

        with mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=_fake_deliver):
            st, fo = self._req(
                "POST",
                f"/api/projects/{pid}/failover",
                {
                    "target_pack_id": "pack_claude",
                    "reason": "Neon quota at 92%",
                    "drain_current_state": "draining",
                    "notify_lead": True,
                },
            )
        self.assertEqual(st, 200)
        self.assertEqual(fo["event"]["event"], "pack_failover")
        self.assertEqual(fo["event"]["from_pack_id"], primary_pack_id)
        self.assertEqual(fo["event"]["to_pack_id"], "pack_claude")
        self.assertTrue(fo["notified"])
        self.assertEqual(len(delivered_notes), 1)
        self.assertEqual(delivered_notes[0][0], claude_seat)

        # Project mirrors now point to pack_claude; old pack is draining; audit logged.
        self.assertEqual(fo["project"]["primary_pack_id"], "pack_claude")
        self.assertEqual(fo["project"]["model_stack_id"], "claude")
        self.assertEqual(fo["project"]["lead_alpha_handle"], "wolfe")
        self.assertEqual(fo["project"]["lead_thread_id"], claude_seat)
        old_pack = _projects.get_project_pack(fo["project"], primary_pack_id)
        self.assertEqual(old_pack["state"], "draining")
        events = _projects.list_pack_events(pid)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "pack_failover")

        # Running-thread guard on DELETE pack: refused (409) unless reassigned or forced.
        running_tid = self._seed_harness_session(
            "beta-running-neon", cwd=self.repo_acme, role="beta", project_id=pid, pack_id=primary_pack_id, status="running"
        )
        st, blocked = self._req("DELETE", f"/api/projects/{pid}/packs/{primary_pack_id}")
        self.assertEqual(st, 409)
        self.assertEqual(blocked["code"], "pack_has_running_threads")
        self.assertIn(running_tid, blocked["running_thread_ids"])

        # Reassigning to pack_claude succeeds (200) and moves thread_packs entry.
        st, deleted = self._req(
            "DELETE",
            f"/api/projects/{pid}/packs/{primary_pack_id}?reassign_to_pack_id=pack_claude",
        )
        self.assertEqual(st, 200)
        self.assertEqual(deleted["deleted_pack"]["id"], primary_pack_id)
        self.assertEqual(deleted["project"]["thread_packs"].get(running_tid), "pack_claude")
        self.assertEqual(len(deleted["project"]["packs"]), 1)


# ---------------------------------------------------------------------------
# 3. Zero-Loss Consolidation: POST /api/projects/merge
# ---------------------------------------------------------------------------


class TestProjectsMergeHTTP(_HermeticMultipackBase):
    def test_merge_dry_run_and_zero_loss_consolidation(self):
        target, _ = _projects.create_project(
            {
                "name": "AcmeApp",
                "slug": "acme-app",
                "root_cwd": str(self.repo_acme),
                "model_stack_id": "neon",
                "lead_alpha_handle": "torin",
            }
        )
        src_claude, _ = _projects.create_project(
            {
                "name": "AcmeApp Claude",
                "slug": "acme-claude",
                "root_cwd": str(self.repo_acme),
                "model_stack_id": "claude",
                "lead_alpha_handle": "wolfe",
            }
        )
        src_local, _ = _projects.create_project(
            {
                "name": "AcmeApp Local",
                "slug": "acme-local",
                "root_cwd": str(self.repo_acme),
                "model_stack_id": "local-qwen4",
                "lead_alpha_handle": "vela",
            }
        )

        t_id, c_id, l_id = target["id"], src_claude["id"], src_local["id"]

        # Seed threads, beads-links, permissions, and inbox memos across all 3 projects.
        t_tid = self._seed_harness_session("t-neon-1", cwd=self.repo_acme, role="beta", project_id=t_id)
        c_tid = self._seed_harness_session("t-claude-1", cwd=self.repo_acme, role="beta", project_id=c_id)
        l_tid = self._seed_harness_session("t-local-1", cwd=self.repo_acme, role="beta", project_id=l_id)

        _beads_store.TaskLinkStore(t_id, state_dir=self.projects_dir).link_thread("wp-101", t_tid, role="beta")
        _beads_store.TaskLinkStore(c_id, state_dir=self.projects_dir).link_thread("wp-102", c_tid, role="beta")
        _beads_store.TaskLinkStore(c_id, state_dir=self.projects_dir).link_pr("wp-101", pr_number=42, branch="feat/merge")
        _beads_store.TaskLinkStore(l_id, state_dir=self.projects_dir).link_thread("wp-103", l_tid, role="beta")

        _permissions.add_project_permission_rule(t_id, "Bash(pytest *)", projects_dir=self.projects_dir)
        _permissions.add_project_permission_rule(c_id, "Bash(pytest *)", projects_dir=self.projects_dir)
        _permissions.add_project_permission_rule(c_id, "Bash(ruff check *)", projects_dir=self.projects_dir)
        _permissions.add_project_permission_rule(l_id, "Bash(go test *)", projects_dir=self.projects_dir)

        _bridge.create_bridge_message(
            src_claude,
            {"subject": "Claude memo", "body": "History from claude stack", "kind": "fyi", "priority": "normal"},
            mode="inbox",
            from_project_id="proj_ext",
            from_project_name="External",
            projects_dir=self.projects_dir,
            log_path=self.bridge_log_path,
        )
        _bridge.create_bridge_message(
            src_local,
            {"subject": "Local memo", "body": "History from local stack", "kind": "handoff", "priority": "high"},
            mode="inbox",
            from_project_id="proj_ext",
            from_project_name="External",
            projects_dir=self.projects_dir,
            log_path=self.bridge_log_path,
        )

        # 1) dry_run: true previews merge with ZERO disk mutations.
        st, dry = self._req(
            "POST",
            "/api/projects/merge",
            {
                "target_project_id": t_id,
                "source_project_ids": [c_id, l_id],
                "pack_assignments": {
                    c_id: {"name": "Claude", "slug": "claude", "state": "standby"},
                    l_id: {"id": "pack_local", "name": "Local 5090", "slug": "local", "state": "standby"},
                },
                "dry_run": True,
            },
        )
        self.assertEqual(st, 200)
        self.assertTrue(dry["dry_run"])
        prev = dry["preview"]
        self.assertEqual(len(prev["packs_added"]), 2)
        self.assertEqual(prev["threads_remapped"], 2)
        self.assertGreaterEqual(prev["beads_links_merged"], 3)
        self.assertEqual(prev["permission_rules_merged"], 2)  # ruff + go test (pytest deduped)
        self.assertEqual(prev["inbox_messages_merged"], 2)
        self.assertIn("acme-claude", prev["aliases_added"])
        self.assertIn("acme-local", prev["aliases_added"])

        # Confirm zero mutations on disk after dry_run.
        st_after_dry = _projects.load_projects_state()
        self.assertEqual(len(st_after_dry["projects"]), 3)
        self.assertEqual(st_after_dry["thread_projects"][c_tid], c_id)

        # 2) Real merge (dry_run: false).
        st, merged = self._req(
            "POST",
            "/api/projects/merge",
            {
                "target_project_id": t_id,
                "source_project_ids": [c_id, l_id],
                "pack_assignments": {
                    c_id: {"name": "Claude", "slug": "claude", "state": "standby"},
                    l_id: {"id": "pack_local", "name": "Local 5090", "slug": "local", "state": "standby"},
                },
                "dry_run": False,
            },
        )
        self.assertEqual(st, 200)
        self.assertFalse(merged["dry_run"])
        self.assertTrue(pathlib.Path(merged["backup_path"]).is_file())

        # Reload from disk: only 1 consolidated project remains, sources archived (not rediscovered).
        reloaded = _projects.load_projects_state()
        self.assertEqual(len(reloaded["projects"]), 1)
        cons = reloaded["projects"][0]
        self.assertEqual(cons["id"], t_id)
        self.assertEqual(len(cons["packs"]), 3)
        self.assertEqual(cons["pack_policy"]["mode"], "failover")
        self.assertIn("acme-claude", cons["legacy_slug_aliases"])
        self.assertIn("acme-local", cons["legacy_slug_aliases"])

        # Threads remapped to target project AND folded packs.
        self.assertEqual(reloaded["thread_projects"][c_tid], t_id)
        self.assertEqual(reloaded["thread_projects"][l_tid], t_id)
        self.assertEqual(cons["thread_packs"][c_tid], "pack_claude")
        self.assertEqual(cons["thread_packs"][l_tid], "pack_local")

        # Beads links merged with pack_id stamped & PR preserved.
        links = _beads_store.TaskLinkStore(t_id, state_dir=self.projects_dir).get_links()
        self.assertIn("wp-101", links)
        self.assertEqual(links["wp-101"]["pr_number"], 42)
        self.assertEqual(links["wp-102"]["pack_id"], "pack_claude")
        self.assertEqual(links["wp-103"]["pack_id"], "pack_local")

        # Permissions unioned without duplicates.
        perms = _permissions.load_project_permissions(t_id, projects_dir=self.projects_dir)
        rule_strs = {r["rule"] for r in perms["rules"]}
        self.assertEqual(rule_strs, {"Bash(pytest *)", "Bash(ruff check *)", "Bash(go test *)"})

        # Inbox history preserved.
        inbox_msgs = _bridge.list_inbox(t_id, status="all", projects_dir=self.projects_dir)
        subjects = {m["subject"] for m in inbox_msgs}
        self.assertEqual(subjects, {"Claude memo", "Local memo"})

        # Legacy slug aliases resolve over HTTP & Bridge to consolidated Project + matching Pack.
        st, via_alias = self._req("GET", "/api/projects/acme-claude")
        self.assertEqual(st, 200)
        self.assertEqual(via_alias["project"]["id"], t_id)

        resolved_proj, resolved_pack = _bridge.resolve_project_pack_target("#acme-claude")
        self.assertEqual(resolved_proj["id"], t_id)
        self.assertEqual(resolved_pack["id"], "pack_claude")


# ---------------------------------------------------------------------------
# 4. Bridge #project & #project/pack + Per-Pack Den Lead Sovereignty
# ---------------------------------------------------------------------------


class TestBridgePerPackAndDenLeadSovereignty(_HermeticMultipackBase):
    def test_bridge_pack_routing_and_per_pack_den_lead_sovereignty(self):
        # Create sender project + multi-pack target project.
        sender_proj, _ = _projects.create_project(
            {
                "name": "NovaApp",
                "slug": "nova-app",
                "root_cwd": str(self.repo_nova),
                "lead_alpha_handle": "sara",
            }
        )
        acme, _ = _projects.create_project(
            {
                "name": "AcmeApp",
                "slug": "acme-app",
                "root_cwd": str(self.repo_acme),
                "model_stack_id": "neon",
                "lead_alpha_handle": "torin",
            }
        )
        _projects.add_project_pack(
            acme["id"],
            {
                "name": "Claude",
                "slug": "claude",
                "model_stack_id": "claude",
                "lead_alpha_handle": "wolfe",
                "state": "active",
                "priority": 2,
            },
        )

        # Seed live seats: sender alpha, acme/neon lead, acme/claude lead.
        sender_tid = self._seed_harness_session(
            "nova-lead", cwd=self.repo_nova, role="alpha", project_id=sender_proj["id"]
        )
        neon_lead_tid = self._seed_harness_session(
            "acme-neon-lead", cwd=self.repo_acme, role="alpha", project_id=acme["id"], pack_id="pack_neon"
        )
        claude_lead_tid = self._seed_harness_session(
            "acme-claude-lead", cwd=self.repo_acme, role="alpha", project_id=acme["id"], pack_id="pack_claude"
        )
        _projects.set_project_lead_seat(acme["id"], lead_alpha_handle="torin", lead_thread_id=neon_lead_tid, pack_id="pack_neon")
        _projects.set_project_lead_seat(acme["id"], lead_alpha_handle="wolfe", lead_thread_id=claude_lead_tid, pack_id="pack_claude")

        sender_hdr = self._auth_header(sender_tid, project_id=sender_proj["id"], tier="alpha", alpha_handle="sara")

        # 1) #project routes to primary pack (pack_neon).
        st, r1 = self._req(
            "POST",
            "/api/projects/acme-app/bridge/inbox",
            {"subject": "Primary memo", "body": "For primary pack", "kind": "fyi"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 201)
        self.assertEqual(r1["to_pack_id"], "pack_neon")
        self.assertEqual(r1["bridge"]["to_pack_id"], "pack_neon")
        self.assertEqual(r1["bridge"]["to_alpha_handle"], "torin")

        # 2) #project/pack path routes directly to pack_claude.
        st, r2 = self._req(
            "POST",
            "/api/projects/acme-app/claude/bridge/inbox",
            {"subject": "Claude path memo", "body": "Targeted via path", "kind": "request"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 201)
        self.assertEqual(r2["to_pack_id"], "pack_claude")
        self.assertEqual(r2["bridge"]["to_pack_slug"], "claude")
        self.assertEqual(r2["bridge"]["to_alpha_handle"], "wolfe")

        # 3) Explicit target_pack_id payload routes directly to pack_claude.
        st, r3 = self._req(
            "POST",
            "/api/projects/acme-app/bridge/inbox",
            {"subject": "Claude payload memo", "body": "Targeted via payload", "target_pack_id": "pack_claude"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 201)
        self.assertEqual(r3["to_pack_id"], "pack_claude")

        # 4) Unknown pack returns 404 pack_not_found.
        st, bad = self._req(
            "POST",
            "/api/projects/acme-app/does-not-exist/bridge/inbox",
            {"subject": "Miss", "body": "Missing pack"},
            headers=sender_hdr,
        )
        self.assertEqual(st, 404)
        self.assertEqual(bad["code"], "pack_not_found")

        # 5) GET /api/projects/<slug>/<pack>/bridge/inbox filters to that pack.
        st, claude_inbox = self._req("GET", "/api/projects/acme-app/claude/bridge/inbox")
        self.assertEqual(st, 200)
        self.assertEqual(claude_inbox["pack_id"], "pack_claude")
        self.assertEqual(len(claude_inbox["messages"]), 2)
        self.assertTrue(all(m["to_pack_id"] == "pack_claude" for m in claude_inbox["messages"]))

        # 6) Dispatch to #acme-app/claude wakes pack_claude's live seat (NOT pack_neon's!).
        woken = []

        def _fake_deliver(tid, text, *, is_bridge_reply=False):
            woken.append((tid, text))
            return True, ""

        with mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=_fake_deliver):
            st, disp = self._req(
                "POST",
                "/api/projects/acme-app/claude/bridge/dispatch",
                {"subject": "Urgent claude dispatch", "body": "Wake wolfe", "kind": "request", "priority": "urgent"},
                headers=sender_hdr,
            )
        self.assertEqual(st, 202)
        self.assertEqual(disp["to_thread_id"], claude_lead_tid)
        self.assertEqual(disp["to_pack_id"], "pack_claude")
        self.assertEqual(woken[0][0], claude_lead_tid)
        self.assertIn("pack: claude", woken[0][1])

        # 7) Per-Pack Den Lead Sovereignty (only_when_no_live_lead):
        #    Take pack_claude's lead offline while pack_neon's lead remains LIVE.
        _projects.set_project_lead_seat(acme["id"], lead_thread_id="", pack_id="pack_claude")
        _projects.update_den_lead(
            {
                "alpha_handle": "sara",
                "thread_id": "harness:den-lead-1",
                "direct_wake_policy": "only_when_no_live_lead",
            }
        )
        den_hdr = self._auth_header("harness:den-lead-1", project_id="", tier="den_lead", alpha_handle="sara")

        beta_neon = self._seed_harness_session(
            "beta-in-neon", cwd=self.repo_acme, role="beta", project_id=acme["id"], pack_id="pack_neon"
        )
        beta_claude = self._seed_harness_session(
            "beta-in-claude", cwd=self.repo_acme, role="beta", project_id=acme["id"], pack_id="pack_claude"
        )

        # Den Lead replying to pack_neon's Beta -> REFUSED (403 live_lead_seat_exists, pack_id=pack_neon).
        st, denied_reply = self._req(
            "POST",
            f"/api/sessions/{urllib.parse.quote(beta_neon, safe='')}/reply",
            {"message": "Direct steer into live neon pack"},
            headers=den_hdr,
        )
        self.assertEqual(st, 403)
        self.assertEqual(denied_reply["code"], "live_lead_seat_exists")
        self.assertEqual(denied_reply["pack_id"], "pack_neon")

        # Den Lead launching directly into pack_neon -> REFUSED (403 live_lead_seat_exists).
        st, denied_launch = self._req(
            "POST",
            "/api/runs/launch",
            {
                "project_id": acme["id"],
                "pack_id": "pack_neon",
                "cwd": str(self.repo_acme),
                "tier": "beta",
                "prompt": "Direct launch into live neon pack",
            },
            headers=den_hdr,
        )
        self.assertEqual(st, 403)
        self.assertEqual(denied_launch["code"], "live_lead_seat_exists")
        self.assertEqual(denied_launch["pack_id"], "pack_neon")

        # Den Lead launching into OFFLINE pack_claude -> ALLOWED (202) and audited with to_pack_id=pack_claude!
        with mock.patch.object(
            _server,
            "_execute_launch",
            return_value=(202, {"ok": True, "id": "harness:den-woke-claude"}),
        ):
            st, ok_launch = self._req(
                "POST",
                "/api/runs/launch",
                {
                    "project_id": acme["id"],
                    "pack_id": "pack_claude",
                    "cwd": str(self.repo_acme),
                    "tier": "beta",
                    "prompt": "Emergency launch into offline claude pack",
                },
                headers=den_hdr,
            )
        self.assertEqual(st, 202)
        self.assertTrue(ok_launch["ok"])

        # Den Lead replying into OFFLINE pack_claude's Beta -> ALLOWED (202) & audited!
        fake_proc = mock.MagicMock()
        fake_proc.pid = 4242
        with mock.patch.object(_server, "_launch_worker", return_value=fake_proc):
            st, ok_reply = self._req(
                "POST",
                f"/api/sessions/{urllib.parse.quote(beta_claude, safe='')}/reply",
                {"message": "Direct wake into offline claude pack"},
                headers=den_hdr,
            )
        self.assertEqual(st, 202, ok_reply)

        log_entries = _bridge.list_bridge_log(limit=20, project_id=acme["id"])
        den_wakes = [e for e in log_entries if e.get("event") == "den_direct_wake"]
        self.assertGreaterEqual(len(den_wakes), 2)
        self.assertTrue(all(e.get("to_pack_id") == "pack_claude" for e in den_wakes))


# ---------------------------------------------------------------------------
# 5. Beads pack_id, Atomic Claim (409 Collision) & Section 5.4 Epics/Initiatives
# ---------------------------------------------------------------------------


class TestBeadsClaimAndEpicsHTTP(_HermeticMultipackBase):
    def setUp(self):
        super().setUp()
        self.proj, _ = _projects.create_project(
            {
                "name": "AcmeApp",
                "slug": "acme-app",
                "root_cwd": str(self.repo_acme),
                "model_stack_id": "neon",
                "lead_alpha_handle": "torin",
            }
        )
        _projects.add_project_pack(
            self.proj["id"],
            {
                "name": "Claude",
                "slug": "claude",
                "model_stack_id": "claude",
                "lead_alpha_handle": "wolfe",
                "state": "active",
            },
        )
        self.pid = self.proj["id"]

    def test_atomic_claim_409_collision_force_and_thread_race(self):
        st, created = self._req(
            "POST",
            "/api/beads",
            {"project_id": self.pid, "title": "Implement multi-pack claim", "priority": 1},
        )
        self.assertEqual(st, 201)
        bid = created["bead"]["id"]

        beta_neon = self._seed_harness_session(
            "beta-kestrel", cwd=self.repo_acme, role="beta", project_id=self.pid, pack_id="pack_neon", status="running"
        )
        beta_claude = self._seed_harness_session(
            "beta-bram", cwd=self.repo_acme, role="beta", project_id=self.pid, pack_id="pack_claude", status="running"
        )

        # First claim succeeds (200), stamps pack_id + assignee + thread_id, sets in_progress.
        st, c1 = self._req(
            "POST",
            f"/api/beads/{bid}/claim",
            {
                "project_id": self.pid,
                "pack_id": "pack_neon",
                "assignee": "kestrel",
                "thread_id": beta_neon,
                "role": "beta",
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(c1["pack_id"], "pack_neon")
        self.assertEqual(c1["link"]["claimed_by_assignee"], "kestrel")
        self.assertEqual(c1["link"]["claimed_by_thread_id"], beta_neon)
        self.assertEqual(c1["bead"]["status"], "in_progress")

        # Idempotent re-claim by same owner succeeds (200).
        st, c_idem = self._req(
            "POST",
            f"/api/beads/{bid}/claim",
            {"project_id": self.pid, "pack_id": "pack_neon", "assignee": "kestrel", "thread_id": beta_neon},
        )
        self.assertEqual(st, 200)

        # Second Pack trying to claim -> 409 already_claimed!
        st, conflict = self._req(
            "POST",
            f"/api/beads/{bid}/claim",
            {
                "project_id": self.pid,
                "pack_id": "pack_claude",
                "assignee": "bram",
                "thread_id": beta_claude,
            },
        )
        self.assertEqual(st, 409)
        self.assertEqual(conflict["code"], "already_claimed")
        self.assertEqual(conflict["claimed_by"]["pack_id"], "pack_neon")
        self.assertEqual(conflict["claimed_by"]["assignee"], "kestrel")

        # Force override transfers claim cleanly.
        st, forced = self._req(
            "POST",
            f"/api/beads/{bid}/claim",
            {
                "project_id": self.pid,
                "pack_id": "pack_claude",
                "assignee": "bram",
                "thread_id": beta_claude,
                "force": True,
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(forced["pack_id"], "pack_claude")
        self.assertEqual(forced["link"]["claimed_by_assignee"], "bram")

        # Concurrent thread-safety race directly on TaskLinkStore.claim_bead.
        store = _beads_store.TaskLinkStore(self.pid, state_dir=self.projects_dir)
        barrier = threading.Barrier(2)
        results = []
        lock = threading.Lock()

        def _racer(pack_id, assignee, tid):
            barrier.wait()
            try:
                store.claim_bead("wp-race-1", pack_id=pack_id, assignee=assignee, thread_id=tid)
                with lock:
                    results.append(("ok", pack_id))
            except _beads_store.BeadClaimConflictError:
                with lock:
                    results.append(("conflict", pack_id))

        t1 = threading.Thread(target=_racer, args=("pack_neon", "kestrel", beta_neon))
        t2 = threading.Thread(target=_racer, args=("pack_claude", "bram", beta_claude))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        outcomes = sorted(r[0] for r in results)
        self.assertEqual(outcomes, ["conflict", "ok"])

    def test_epics_initiatives_parent_rollups_and_filtering(self):
        # Create an Epic via POST /api/beads (issue_type="epic").
        st, epic_res = self._req(
            "POST",
            "/api/beads",
            {
                "project_id": self.pid,
                "title": "Initiative: Multi-Pack v3",
                "issue_type": "epic",
                "priority": 1,
                "labels": ["initiative"],
            },
        )
        self.assertEqual(st, 201)
        epic_id = epic_res["bead"]["id"]
        self.assertEqual(epic_res["bead"]["issue_type"], "epic")

        # Child 1 created directly with --parent <epic_id> and claimed (in_progress).
        st, c1_res = self._req(
            "POST",
            "/api/beads",
            {
                "project_id": self.pid,
                "title": "Phase 1 backend",
                "parent": epic_id,
                "pack_id": "pack_neon",
            },
        )
        self.assertEqual(st, 201)
        c1_id = c1_res["bead"]["id"]
        self.assertEqual(c1_res["bead"]["parent"], epic_id)

        # Child 2 created standalone, then attached via PATCH /api/beads/<id> {parent, issue_type}.
        st, c2_res = self._req("POST", "/api/beads", {"project_id": self.pid, "title": "Phase 2 UI"})
        self.assertEqual(st, 201)
        c2_id = c2_res["bead"]["id"]
        st, p2 = self._req(
            "PATCH",
            f"/api/beads/{c2_id}",
            {"project_id": self.pid, "parent": epic_id, "issue_type": "feature", "status": "blocked", "assignee": "maren"},
        )
        self.assertEqual(st, 200)

        # Child 3 created with parent and closed.
        st, c3_res = self._req("POST", "/api/beads", {"project_id": self.pid, "title": "Spec approved", "parent": epic_id})
        self.assertEqual(st, 201)
        c3_id = c3_res["bead"]["id"]
        st, _ = self._req("POST", f"/api/beads/{c3_id}/close", {"project_id": self.pid, "reason": "done"})
        self.assertEqual(st, 200)

        # Child 4 open with parent (should still be READY in fallback check, NOT blocked by open Epic!).
        st, c4_res = self._req("POST", "/api/beads", {"project_id": self.pid, "title": "Phase 3 failover", "parent": epic_id})
        self.assertEqual(st, 201)
        c4_id = c4_res["bead"]["id"]

        # Standalone bead using initiative:<slug> label fallback (no explicit parent Epic).
        st, init_res = self._req(
            "POST",
            "/api/beads",
            {
                "project_id": self.pid,
                "title": "Auth token rotation",
                "labels": ["initiative:auth-v2", "security"],
            },
        )
        self.assertEqual(st, 201)
        init_bead_id = init_res["bead"]["id"]

        # Claim child 1 so it is in_progress with active agent "kestrel".
        st, _ = self._req(
            "POST",
            f"/api/beads/{c1_id}/claim",
            {"project_id": self.pid, "pack_id": "pack_neon", "assignee": "kestrel"},
        )
        self.assertEqual(st, 200)

        # GET /api/beads?enriched=1 exposes parent_id, epic_id, issue_type & child rollups!
        st, listed = self._req("GET", f"/api/beads?project_id={self.pid}&enriched=1")
        self.assertEqual(st, 200)
        by_id = {b["id"]: b for b in listed["beads"]}

        epic_row = by_id[epic_id]
        self.assertEqual(epic_row["issue_type"], "epic")
        self.assertIsNone(epic_row["parent_id"])
        self.assertIsNone(epic_row["epic_id"])
        self.assertEqual(epic_row["children_total"], 4)
        self.assertEqual(epic_row["children_closed"], 1)
        self.assertEqual(epic_row["children_in_progress"], 1)
        self.assertEqual(epic_row["children_blocked"], 1)
        self.assertIn("kestrel", epic_row["active_agents"])
        self.assertIn("maren", epic_row["active_agents"])

        self.assertEqual(by_id[c1_id]["parent_id"], epic_id)
        self.assertEqual(by_id[c1_id]["epic_id"], epic_id)
        self.assertEqual(by_id[c1_id]["wolfeden"]["pack_id"], "pack_neon")
        self.assertEqual(by_id[c2_id]["parent_id"], epic_id)
        self.assertEqual(by_id[c2_id]["issue_type"], "feature")
        self.assertEqual(by_id[init_bead_id]["epic_id"], "initiative:auth-v2")
        self.assertIsNone(by_id[init_bead_id]["parent_id"])

        # ?epic_id=<epic_id> returns only that Epic's 4 children.
        st, filtered_epic = self._req("GET", f"/api/beads?project_id={self.pid}&enriched=1&epic_id={epic_id}")
        self.assertEqual(st, 200)
        self.assertEqual({b["id"] for b in filtered_epic["beads"]}, {c1_id, c2_id, c3_id, c4_id})

        # ?initiative=auth-v2 returns the initiative:<slug> fallback bead.
        st, filtered_init = self._req("GET", f"/api/beads?project_id={self.pid}&enriched=1&initiative=auth-v2")
        self.assertEqual(st, 200)
        self.assertEqual([b["id"] for b in filtered_init["beads"]], [init_bead_id])

        # ?pack_id=pack_neon filters cleanly by pack.
        st, filtered_pack = self._req("GET", f"/api/beads?project_id={self.pid}&enriched=1&pack_id=pack_neon")
        self.assertEqual(st, 200)
        self.assertEqual([b["id"] for b in filtered_pack["beads"]], [c1_id])

        # Fallback ready check does NOT treat parent-child link to an open Epic as blocking!
        ready = _beads_store._fallback_ready_beads(listed["beads"])
        self.assertIn(c4_id, {b["id"] for b in ready})


if __name__ == "__main__":
    unittest.main()
