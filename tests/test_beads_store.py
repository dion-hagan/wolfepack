#!/usr/bin/env python3
"""Hermetic test suite for ``packages/wolfeden/beads_store.py`` (Track 2, Queue #3).

Covers, 100% in-process or against a fake cross-platform ``bd`` CLI stub:

1. ``bd`` CLI detection & graceful degradation (missing binary, version-probe
   fallback, runner timeouts/OSError, ``bd_not_found`` client results).
2. Typed ``bd --json`` DAG wrapper: full create -> dep -> ready -> update ->
   close -> unblock lifecycle through a real subprocess fake ``bd``, module-level
   convenience wrappers, runtime error codes (``invalid_json``, ``bd_error``,
   ``bd_timeout``, ``not_found``) and the ``bd 1.4.0`` flag semantics (``--all``
   lists closed beads, ``--force`` closes assigned beads).
3. Security & validation: flag-injection beads ids raise ``ValueError`` *before*
   any subprocess runs; project-cwd fencing; status/priority/label/timeout
   validators.
4. Atomic ``TaskLinkStore`` persistence (UTF-8 LF, no BOM, no temp leftovers,
   corrupt-file recovery), ``clear_active_beta`` on close, and ``enrich_beads``
   thread/PR/CI pill merging.
5. ``build_cockpit_snapshot`` Health Cockpit aggregation: DAG/pack/PR-CI/approvals/
   workload-guard counts, project scoping, ``srv``-injection, raising-``srv``
   degradation, archived-session exclusion, and the ``bd ready`` open-bead
   fallback.

Hermeticity: the ``tests._isolation`` sandbox is installed at module import (so
``python tests/test_beads_store.py`` standalone is as hermetic as pytest); every
temp dir, fake ``bd`` script and ``TaskLinkStore`` file lives in a
``tempfile.TemporaryDirectory``; the network is never touched.
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from tests import _isolation
except ImportError:  # pragma: no cover - only when run as a bare script
    sys.path.insert(0, str(ROOT))
    from tests import _isolation

# Activate the sandbox BEFORE importing any wolfeden backend module so module-level
# state paths are redirected away from live ~/.wolfepack, ~/.claude, ~/.gemini.
_isolation.install_test_sandbox()

import beads_store  # noqa: E402

get_sandbox_root = _isolation.get_sandbox_root
is_under_live_home_state = _isolation.is_under_live_home_state

# --- fake cross-platform `bd` CLI stub ------------------------------------------
# A small Python script written into a temp dir per test; ``resolve_bd_command``
# dispatches ``.py`` targets under ``sys.executable``, so it runs as a real
# subprocess on Windows/macOS/Linux. The bead database is a JSON array at the
# path baked in below; FAKE_BD_MODE injects faults through the environment.

_FAKE_BD_TEMPLATE = r'''#!/usr/bin/env python3
"""Fake `bd` CLI stub for hermetic beads_store tests."""
import datetime
import json
import os
import sys
import time

DB_PATH = __DB_PATH__
VERSION_LINE = "bd version 0.42.0-fake"
KNOWN_FLAGS = {
    "status", "assignee", "notes", "priority", "title", "description",
    "add-label", "remove-label", "reason", "type", "labels", "deps",
    "label", "limit",
}
# Boolean flags take no value: --json, --all (list closed beads too, bd 1.4.0)
# and --force (close an assigned bead, bd 1.4.0).
BOOL_FLAGS = {"json", "all", "force"}


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _fail(msg, code=1):
    sys.stderr.write("fake bd: " + msg + "\n")
    raise SystemExit(code)


def _load_beads():
    try:
        with open(DB_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _save_beads(beads):
    tmp = DB_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(beads, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, DB_PATH)


def _emit(payload):
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")


def _parse(argv):
    """Split argv into (positional, {flag: [values]}).

    Boolean flags (BOOL_FLAGS) record "1" with no value; value flags consume
    the next argv token; unknown -/-- flags fail like the real CLI.
    """
    positional = []
    parsed = {}
    i = 0
    while i < len(argv):
        token = argv[i]
        if token.startswith("--") and token[2:] in BOOL_FLAGS:
            parsed.setdefault(token[2:], []).append("1")
            i += 1
        elif token.startswith("--") and token[2:] in KNOWN_FLAGS:
            name = token[2:]
            if i + 1 >= len(argv):
                _fail("missing value for " + token)
            parsed.setdefault(name, []).append(argv[i + 1])
            i += 2
        elif token.startswith("-"):
            _fail("unknown flag: " + token)
        else:
            positional.append(token)
            i += 1
    return positional, parsed


def _one(parsed, name, default=None):
    values = parsed.get(name)
    return values[0] if values else default


def _find(beads, bead_id):
    for bead in beads:
        if str(bead.get("id")) == bead_id:
            return bead
    _fail("bead not found: " + bead_id)


def _next_id(beads):
    existing = {str(b.get("id")) for b in beads}
    n = len(beads) + 1
    while "bd-%04d" % n in existing:
        n += 1
    return "bd-%04d" % n


def _dep_spec_id(spec):
    return spec.split(":", 1)[1] if ":" in spec else spec


def _status_of(bead):
    return str(bead.get("status") or "").strip().lower()


def _is_ready(bead, by_id):
    if _status_of(bead) != "open":
        return False
    deps = bead.get("depends_on")
    if not isinstance(deps, list):
        return False
    for dep in deps:
        dep_bead = by_id.get(str(dep))
        if dep_bead is None or _status_of(dep_bead) != "closed":
            return False
    return True


def cmd_list(beads, argv, ready_only):
    _positional, parsed = _parse(argv)
    status = _one(parsed, "status")
    assignee = _one(parsed, "assignee")
    label = _one(parsed, "label")
    limit_raw = _one(parsed, "limit")
    show_all = bool(_one(parsed, "all"))
    by_id = {str(b.get("id")): b for b in beads}
    out = []
    for bead in beads:
        if ready_only:
            if not _is_ready(bead, by_id):
                continue
        elif status and _status_of(bead) != status.strip().lower():
            continue
        elif not status and not show_all and _status_of(bead) == "closed":
            # bd 1.4.0 hides closed beads unless --all (or --status closed) is passed.
            continue
        if assignee and str(bead.get("assignee") or "") != assignee:
            continue
        if label:
            labels = bead.get("labels")
            if not isinstance(labels, list) or label not in [str(x) for x in labels]:
                continue
        out.append(bead)
    if limit_raw is not None:
        try:
            limit = int(limit_raw)
        except ValueError:
            _fail("bad --limit: " + str(limit_raw))
        out = out[: max(0, limit)]
    _emit(out)
    return 0


def cmd_show(beads, argv):
    positional, _parsed = _parse(argv)
    if len(positional) != 1:
        _fail("usage: fake bd show <id>")
    for bead in beads:
        if str(bead.get("id")) == positional[0]:
            _emit(bead)
            return 0
    _emit([])
    return 0


def cmd_create(beads, argv):
    _positional, parsed = _parse(argv)
    title = _one(parsed, "title")
    if not title:
        _fail("create requires --title")
    now = _now()
    labels = [x.strip() for x in (_one(parsed, "labels", "") or "").split(",") if x.strip()]
    deps = [_dep_spec_id(x.strip()) for x in (_one(parsed, "deps", "") or "").split(",") if x.strip()]
    bead = {
        "id": _next_id(beads),
        "title": title,
        "status": "open",
        "priority": _one(parsed, "priority", "2"),
        "labels": labels,
        "assignee": _one(parsed, "assignee"),
        "description": _one(parsed, "description", ""),
        "issue_type": _one(parsed, "type", "task"),
        "depends_on": deps,
        "notes": [],
        "created_at": now,
        "updated_at": now,
    }
    beads.append(bead)
    _save_beads(beads)
    _emit(bead)
    return 0


def cmd_update(beads, argv):
    positional, parsed = _parse(argv)
    if not positional:
        _fail("update requires <id>")
    bead = _find(beads, positional[0])
    status = _one(parsed, "status")
    if status:
        bead["status"] = status.strip().lower()
    assignee = _one(parsed, "assignee")
    if assignee is not None:
        bead["assignee"] = assignee
    notes = parsed.get("notes")
    if notes:
        if not isinstance(bead.get("notes"), list):
            bead["notes"] = []
        bead["notes"].extend(notes)
    priority = _one(parsed, "priority")
    if priority:
        bead["priority"] = priority
    title = _one(parsed, "title")
    if title:
        bead["title"] = title
    description = _one(parsed, "description")
    if description is not None:
        bead["description"] = description
    add_labels = parsed.get("add-label") or []
    if add_labels:
        labels = bead.get("labels") if isinstance(bead.get("labels"), list) else []
        for lab in add_labels:
            if lab not in labels:
                labels.append(lab)
        bead["labels"] = labels
    remove_labels = parsed.get("remove-label") or []
    if remove_labels:
        labels = bead.get("labels") if isinstance(bead.get("labels"), list) else []
        bead["labels"] = [x for x in labels if x not in remove_labels]
    bead["updated_at"] = _now()
    _save_beads(beads)
    _emit(bead)
    return 0


def cmd_close(beads, argv):
    positional, parsed = _parse(argv)
    if not positional:
        _fail("close requires <id>")
    bead = _find(beads, positional[0])
    assignee = str(bead.get("assignee") or "").strip()
    if assignee and not _one(parsed, "force"):
        # bd 1.4.0 refuses to close an assigned bead without --force.
        _fail("assignee is " + assignee + ", actor is unknown; use --force", code=1)
    bead["status"] = "closed"
    reason = _one(parsed, "reason")
    if reason:
        bead["closed_reason"] = reason
    bead["updated_at"] = _now()
    _save_beads(beads)
    _emit(bead)
    return 0


def cmd_dep(beads, argv):
    positional, parsed = _parse(argv)
    if len(positional) < 3 or positional[0] not in ("add", "remove"):
        _fail("usage: fake bd dep add|remove <id> <dep_id> [--type ...]")
    action, bead_id, dep_id = positional[0], positional[1], positional[2]
    bead = _find(beads, bead_id)
    _find(beads, dep_id)
    if action == "add":
        deps = bead.get("depends_on") if isinstance(bead.get("depends_on"), list) else []
        if dep_id not in deps:
            deps.append(dep_id)
        bead["depends_on"] = deps
        dep_type = _one(parsed, "type", "blocks")
        dep_types = bead.get("dep_types") if isinstance(bead.get("dep_types"), dict) else {}
        dep_types[dep_id] = dep_type
        bead["dep_types"] = dep_types
    else:
        deps = bead.get("depends_on") if isinstance(bead.get("depends_on"), list) else []
        bead["depends_on"] = [x for x in deps if x != dep_id]
        dep_types = bead.get("dep_types") if isinstance(bead.get("dep_types"), dict) else {}
        dep_types.pop(dep_id, None)
        bead["dep_types"] = dep_types
    bead["updated_at"] = _now()
    _save_beads(beads)
    _emit({"ok": True, "bead_id": bead_id, "depends_on_id": dep_id})
    return 0


def main():
    argv = sys.argv[1:]
    mode = os.environ.get("FAKE_BD_MODE", "").strip().lower()
    if mode == "sleep":
        time.sleep(30)
        return 0
    if mode == "nonzero":
        _fail("simulated failure", code=3)
    if mode == "malformed_json":
        sys.stdout.write("this is not json {{{\n")
        return 0
    if mode == "empty_stdout":
        return 0
    if mode == "ready_fail" and argv[:1] == ["ready"]:
        _fail("ready is unavailable in fake mode", code=1)
    if mode == "no_dash_version":
        if "--version" in argv:
            _fail("unknown flag: --version", code=1)
        if argv[:1] == ["version"]:
            sys.stdout.write(VERSION_LINE + "\n")
            return 0
    if not argv:
        _fail("usage: fake bd <command>")
    beads = _load_beads()
    command = argv[0]
    rest = argv[1:]
    if command in ("--version", "version"):
        sys.stdout.write(VERSION_LINE + "\n")
        return 0
    if command == "list":
        return cmd_list(beads, rest, ready_only=False)
    if command == "ready":
        return cmd_list(beads, rest, ready_only=True)
    if command == "show":
        return cmd_show(beads, rest)
    if command == "create":
        return cmd_create(beads, rest)
    if command == "update":
        return cmd_update(beads, rest)
    if command == "close":
        return cmd_close(beads, rest)
    if command == "dep":
        return cmd_dep(beads, rest)
    _fail("unknown command: " + command)


if __name__ == "__main__":
    sys.exit(main())
'''


# --- shared helpers ---------------------------------------------------------------


def _fake_bead(bead_id, status="open", depends_on=None, **extra):
    """One seeded fake-db bead row (schema matches what the stub's commands emit)."""
    row = {
        "id": bead_id,
        "title": "Task " + bead_id,
        "status": status,
        "priority": "2",
        "labels": [],
        "assignee": None,
        "description": "",
        "issue_type": "task",
        "depends_on": list(depends_on or ()),
        "notes": [],
        "created_at": "2026-12-19T00:00:00Z",
        "updated_at": "2026-12-19T00:00:00Z",
    }
    row.update(extra)
    return row


def _sess(thread_id, role="pup", status="running", project_id="proj_x", **extra):
    row = {"id": thread_id, "role": role, "status": status, "project_id": project_id}
    row.update(extra)
    return row


class BeadsStoreTestBase(unittest.TestCase):
    """Temp-dir scaffolding: project cwd, state dir and the fake `bd` writer."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="beads-store-test-")
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name).resolve()
        self.project_cwd = self.root / "project"
        self.project_cwd.mkdir()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()

    def write_fake_bd(self, name="fake_bd.py"):
        """Write the fake `bd` CLI script; returns (script_path, db_path)."""
        db_path = self.root / "fake-bd-db.json"
        script = self.root / name
        script.write_text(
            _FAKE_BD_TEMPLATE.replace("__DB_PATH__", json.dumps(str(db_path))),
            encoding="utf-8",
            newline="\n",
        )
        return script, db_path

    def seed_db(self, db_path, beads):
        db_path.write_text(json.dumps(beads, indent=2), encoding="utf-8", newline="\n")

    def fake_client(self, script, timeout=5.0, **kwargs):
        return beads_store.BeadsClient(bd_bin=[sys.executable, str(script)], timeout=timeout, **kwargs)

    @contextlib.contextmanager
    def fake_bd_mode(self, mode):
        with mock.patch.dict(os.environ, {"FAKE_BD_MODE": mode}):
            yield


# --- A. bd CLI detection & graceful degradation -----------------------------------


class TestBdCliDetection(BeadsStoreTestBase):
    def test_detect_missing_cli(self):
        missing = str(self.root / "no-such-bd.exe")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WOLFEPACK_BD_BIN", None)
            result = beads_store.detect_beads_cli(bd_bin=missing)
            self.assertFalse(result["available"])
            self.assertIsNone(result["path"])
            self.assertIsNone(result["version"])
            self.assertTrue(result["error"])
            self.assertIn("gastownhall/beads", result["install_hint"])

            # Empty PATH (patched which) and cleared env: still never raises.
            with mock.patch.object(beads_store.shutil, "which", return_value=None):
                result = beads_store.detect_beads_cli()
                self.assertFalse(result["available"])
                self.assertIsNone(result["path"])
                self.assertIsNone(result["version"])
                self.assertIn("not found", result["error"])
                self.assertIn("gastownhall/beads", result["install_hint"])
                # Blank explicit specs fall through to PATH resolution.
                self.assertFalse(beads_store.detect_beads_cli(bd_bin="   ")["available"])
                self.assertFalse(beads_store.detect_beads_cli(bd_bin=[])["available"])

    def test_detect_never_raises_on_bad_specs(self):
        result = beads_store.detect_beads_cli(bd_bin=["bd\x00"])
        self.assertFalse(result["available"])
        self.assertIn("NUL", result["error"])
        result = beads_store.detect_beads_cli(bd_bin=5)
        self.assertFalse(result["available"])
        self.assertIn("bd_bin", result["error"])

    def test_detect_version_probe_fallback(self):
        probes = []

        def runner(argv, cwd, timeout):
            probes.append(list(argv))
            if argv[-1] == "--version":
                return (1, "", "unknown flag")
            if argv[-1] == "version":
                return (0, "bd version 7.7.7-fake\nsecond line\n", "")
            return (1, "", "unexpected probe")

        result = beads_store.detect_beads_cli(bd_bin=["bd-stub"], runner=runner)
        self.assertTrue(result["available"])
        self.assertEqual(result["version"], "bd version 7.7.7-fake")  # first line only
        self.assertEqual(result["path"], "bd-stub")
        self.assertIsNone(result["error"])
        self.assertEqual([p[-1] for p in probes], ["--version", "version"])

    def test_detect_runner_errors_degrade(self):
        cases = (
            (subprocess.TimeoutExpired(cmd="bd", timeout=5), "timed out"),
            (OSError("access denied"), "could not be run"),
            (FileNotFoundError("no such file"), "not found"),
        )
        for exc, fragment in cases:
            with self.subTest(error=type(exc).__name__):

                def runner(argv, cwd, timeout, _exc=exc):
                    raise _exc

                result = beads_store.detect_beads_cli(bd_bin=["bd-stub"], runner=runner)
                self.assertFalse(result["available"])
                self.assertIsNone(result["version"])
                self.assertIn(fragment, result["error"])
                self.assertIn("gastownhall/beads", result["install_hint"])

    def test_client_operations_when_bd_missing(self):
        client = beads_store.BeadsClient(bd_bin=str(self.root / "no-such-bd.exe"))
        detection = client.detect()
        self.assertFalse(detection["available"])
        self.assertIn("gastownhall/beads", detection["install_hint"])
        for result in (
            client.list_beads(self.project_cwd),
            client.get_bead(self.project_cwd, "bd-0001"),
            client.create_bead(self.project_cwd, "Title"),
            client.update_bead(self.project_cwd, "bd-0001", status="closed"),
            client.close_bead(self.project_cwd, "bd-0001"),
            client.add_dep(self.project_cwd, "bd-0001", "bd-0002"),
            client.remove_dep(self.project_cwd, "bd-0001", "bd-0002"),
        ):
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "bd_not_found")
            self.assertIn("gastownhall/beads", result["install_hint"])


# --- B. fake bd subprocess: detection variants + DAG lifecycle ---------------------


class TestFakeBdSubprocess(BeadsStoreTestBase):
    def test_detect_via_sequence_py_path_and_env(self):
        script, _db = self.write_fake_bd()
        result = beads_store.detect_beads_cli(bd_bin=[sys.executable, str(script)])
        self.assertTrue(result["available"])
        self.assertEqual(result["version"], "bd version 0.42.0-fake")
        self.assertIsNone(result["error"])
        self.assertTrue(result["path"])

        result = beads_store.detect_beads_cli(bd_bin=str(script))
        self.assertTrue(result["available"])
        self.assertEqual(result["version"], "bd version 0.42.0-fake")
        self.assertEqual(result["path"], str(script))

        with mock.patch.dict(os.environ, {"WOLFEPACK_BD_BIN": str(script)}):
            result = beads_store.detect_beads_cli()
        self.assertTrue(result["available"])
        self.assertEqual(result["version"], "bd version 0.42.0-fake")

        # Real-subprocess version-probe fallback when --version exits non-zero.
        with self.fake_bd_mode("no_dash_version"):
            result = beads_store.detect_beads_cli(bd_bin=[sys.executable, str(script)])
        self.assertTrue(result["available"])
        self.assertEqual(result["version"], "bd version 0.42.0-fake")

    def test_dag_lifecycle_with_fake_bd(self):
        script, _db = self.write_fake_bd()
        client = self.fake_client(script)
        cwd = self.project_cwd

        created = client.create_bead(
            cwd, "Foundation task", description="must land first", priority="P1", labels=["core", "p1"]
        )
        self.assertTrue(created["ok"])
        a_id = created["bead"]["id"]
        self.assertEqual(created["bead"]["status"], "open")
        self.assertEqual(created["bead"]["priority"], "1")
        self.assertEqual(created["bead"]["labels"], ["core", "p1"])
        self.assertEqual(created["bead"]["description"], "must land first")

        second = client.create_bead(cwd, "Blocked task", priority=2, labels=["p2"])
        self.assertTrue(second["ok"])
        b_id = second["bead"]["id"]
        self.assertNotEqual(a_id, b_id)

        dep = client.add_dep(cwd, b_id, a_id, dep_type="blocks")
        self.assertTrue(dep["ok"])
        self.assertEqual(dep["bead_id"], b_id)
        self.assertEqual(dep["depends_on_id"], a_id)
        self.assertEqual(dep["dep_type"], "blocks")

        ready = client.list_beads(cwd, ready_only=True)
        self.assertTrue(ready["ok"])
        self.assertTrue(ready["ready_only"])
        self.assertEqual([x["id"] for x in ready["beads"]], [a_id])  # B is blocked by A

        upd = client.update_bead(
            cwd, a_id, status="in_progress", assignee="rowan",
            notes="working on it", add_labels=["urgent"], remove_labels=["core"],
        )
        self.assertTrue(upd["ok"])
        self.assertEqual(upd["bead"]["status"], "in_progress")
        self.assertEqual(upd["bead"]["assignee"], "rowan")
        self.assertIn("urgent", upd["bead"]["labels"])
        self.assertNotIn("core", upd["bead"]["labels"])

        got = client.get_bead(cwd, a_id)
        self.assertTrue(got["ok"])
        self.assertEqual(got["bead"]["status"], "in_progress")
        self.assertEqual(got["bead"]["assignee"], "rowan")
        self.assertEqual(got["bead"]["notes"], ["working on it"])

        closed = client.close_bead(cwd, a_id, reason="merged PR #99")
        self.assertTrue(closed["ok"])
        self.assertEqual(closed["bead"]["status"], "closed")
        self.assertEqual(closed["bead"]["closed_reason"], "merged PR #99")

        ready2 = client.list_beads(cwd, ready_only=True)
        self.assertEqual([x["id"] for x in ready2["beads"]], [b_id])  # A closed -> B ready

        removed = client.remove_dep(cwd, b_id, a_id)
        self.assertTrue(removed["ok"])
        self.assertEqual(removed["depends_on_id"], a_id)
        got_b = client.get_bead(cwd, b_id)
        self.assertEqual(got_b["bead"]["depends_on"], [])

        # list filters: status / label / assignee / limit
        self.assertEqual([x["id"] for x in client.list_beads(cwd, status="closed")["beads"]], [a_id])
        self.assertEqual([x["id"] for x in client.list_beads(cwd, label="p2")["beads"]], [b_id])
        self.assertEqual([x["id"] for x in client.list_beads(cwd, assignee="rowan")["beads"]], [a_id])
        limited = client.list_beads(cwd, limit=1)
        self.assertEqual(limited["count"], 1)
        self.assertFalse(limited["ready_only"])

    def test_bd_140_list_all_and_close_force_semantics(self):
        # -- argv spy: the client emits the bd 1.4.0 flags verbatim -----------
        calls = []

        def spy(argv, cwd, timeout):
            calls.append(list(argv))
            return (0, "[]", "")

        spy_client = beads_store.BeadsClient(bd_bin=["bd-stub"], runner=spy)
        cwd = self.project_cwd

        spy_client.list_beads(cwd)
        self.assertIn("--all", calls[-1])
        self.assertNotIn("--status", calls[-1])
        spy_client.list_beads(cwd, status="open")
        self.assertIn("--status", calls[-1])
        self.assertEqual(calls[-1][calls[-1].index("--status") + 1], "open")
        self.assertNotIn("--all", calls[-1])
        spy_client.list_beads(cwd, ready_only=True)
        self.assertEqual(calls[-1][1], "ready")  # [0] is the bd binary
        self.assertNotIn("--all", calls[-1])
        spy_client.close_bead(cwd, "bd-0001")
        self.assertIn("--force", calls[-1])
        spy_client.close_bead(cwd, "bd-0001", force=False)
        self.assertNotIn("--force", calls[-1])
        # truthy/falsy non-bool force values forward the same way bool() sees them
        spy_client.close_bead(cwd, "bd-0001", force=1)
        self.assertIn("--force", calls[-1])
        spy_client.close_bead(cwd, "bd-0001", force=0)
        self.assertNotIn("--force", calls[-1])

        # module-level wrappers forward force (and default to True) accurately
        module_calls = []

        def module_spy(argv, cwd_, timeout):
            module_calls.append(list(argv))
            return (0, "{}", "")

        beads_store.close_bead(cwd, "bd-0001", force=False, bd_bin=["bd-stub"], runner=module_spy)
        self.assertNotIn("--force", module_calls[-1])
        beads_store.close_bead(cwd, "bd-0001", force=True, bd_bin=["bd-stub"], runner=module_spy)
        self.assertIn("--force", module_calls[-1])
        beads_store.close_bead(cwd, "bd-0001", bd_bin=["bd-stub"], runner=module_spy)
        self.assertIn("--force", module_calls[-1])  # default force=True

        # -- real fake-bd subprocess: closed-bead hiding and assigned closes --
        script, db = self.write_fake_bd()
        client = self.fake_client(script)
        self.seed_db(db, [
            _fake_bead("bd-0001", status="in_progress", assignee="rowan"),
            _fake_bead("bd-0002", status="open"),
            _fake_bead("bd-0003", status="closed"),
        ])

        # the bare CLI hides closed beads; --all mixes them back in (bd 1.4.0)
        bare = subprocess.run(
            [sys.executable, str(script), "list", "--json"],
            capture_output=True, text=True, cwd=str(cwd),
        )
        self.assertEqual(bare.returncode, 0, bare.stderr)
        self.assertEqual({b["id"] for b in json.loads(bare.stdout)}, {"bd-0001", "bd-0002"})
        listed = client.list_beads(cwd)
        self.assertTrue(listed["ok"])
        self.assertEqual(
            {b["id"] for b in listed["beads"]}, {"bd-0001", "bd-0002", "bd-0003"},
        )

        # closing an assigned bead without --force fails and changes nothing
        blocked = client.close_bead(cwd, "bd-0001", force=False)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["code"], "bd_error")
        self.assertIn("--force", blocked["stderr"])
        self.assertIn("rowan", blocked["stderr"])
        still = client.get_bead(cwd, "bd-0001")
        self.assertEqual(still["bead"]["status"], "in_progress")

        # the default force=True closes it; an unassigned bead needs no force
        forced = client.close_bead(cwd, "bd-0001")
        self.assertTrue(forced["ok"])
        self.assertEqual(forced["bead"]["status"], "closed")
        unassigned = client.close_bead(cwd, "bd-0002", force=False)
        self.assertTrue(unassigned["ok"])
        self.assertEqual(unassigned["bead"]["status"], "closed")

        # an explicit --status closed filter sees closed beads without --all
        closed_only = client.list_beads(cwd, status="closed")
        self.assertEqual(
            [b["id"] for b in closed_only["beads"]], ["bd-0001", "bd-0002", "bd-0003"],
        )

    def test_module_wrappers_end_to_end(self):
        script, _db = self.write_fake_bd()
        bin_arg = [sys.executable, str(script)]
        cwd = self.project_cwd

        one = beads_store.create_bead(cwd, "First", bd_bin=bin_arg, priority="P0")
        two = beads_store.create_bead(cwd, "Second", bd_bin=bin_arg)
        ids = [one["bead"]["id"], two["bead"]["id"]]
        self.assertEqual(one["bead"]["priority"], "0")

        dep = beads_store.add_dep(cwd, ids[1], ids[0], bd_bin=bin_arg)
        self.assertTrue(dep["ok"])
        self.assertEqual(dep["dep_type"], "blocks")  # default dep type

        ready = beads_store.list_beads(cwd, ready_only=True, bd_bin=bin_arg)
        self.assertEqual([b["id"] for b in ready["beads"]], [ids[0]])

        upd = beads_store.update_bead(cwd, ids[0], status="in_progress", bd_bin=bin_arg)
        self.assertEqual(upd["bead"]["status"], "in_progress")
        got = beads_store.get_bead(cwd, ids[0], bd_bin=bin_arg)
        self.assertEqual(got["bead"]["id"], ids[0])

        closed = beads_store.close_bead(cwd, ids[0], reason="done", bd_bin=bin_arg)
        self.assertEqual(closed["bead"]["status"], "closed")
        removed = beads_store.remove_dep(cwd, ids[1], ids[0], bd_bin=bin_arg)
        self.assertTrue(removed["ok"])

        listing = beads_store.list_beads(cwd, bd_bin=bin_arg)
        self.assertEqual(listing["count"], 2)
        self.assertFalse(listing["ready_only"])

    def test_runtime_error_modes(self):
        script, _db = self.write_fake_bd()
        client = self.fake_client(script)
        cwd = self.project_cwd

        with self.fake_bd_mode("malformed_json"):
            result = client.get_bead(cwd, "bd-0001")
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "invalid_json")
            self.assertIn("not valid JSON", result["error"])
            self.assertEqual(result["returncode"], 0)

        with self.fake_bd_mode("empty_stdout"):
            result = client.list_beads(cwd)
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "invalid_json")
            self.assertIn("empty output", result["error"])

        with self.fake_bd_mode("nonzero"):
            result = client.get_bead(cwd, "bd-0001")
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "bd_error")
            self.assertEqual(result["returncode"], 3)
            self.assertIn("simulated failure", result["stderr"])
            result = client.create_bead(cwd, "Boom")
            self.assertEqual(result["code"], "bd_error")

        result = client.get_bead(cwd, "bd-9999")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "not_found")
        self.assertEqual(result["bead_id"], "bd-9999")

    def test_timeout_maps_to_bd_timeout(self):
        script, _db = self.write_fake_bd()
        client = self.fake_client(script, timeout=0.3)
        with self.fake_bd_mode("sleep"):
            result = client.list_beads(self.project_cwd)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "bd_timeout")
        self.assertIn("timed out", result["error"])


# --- C. security & validation (must raise BEFORE any subprocess) -------------------


class TestValidation(BeadsStoreTestBase):
    def test_bead_id_and_project_id(self):
        self.assertEqual(beads_store.validate_bead_id("bd-0001"), "bd-0001")
        self.assertEqual(beads_store.validate_bead_id(" wp.a_b-C9 "), "wp.a_b-C9")
        for bad in (5, None, "", "   ", "--evil", "-x", "../etc", "a b", "wp\x001", "bd\n2", "x" * 129, "a..b"):
            with self.subTest(bad=repr(bad)[:24]):
                with self.assertRaises(ValueError):
                    beads_store.validate_bead_id(bad)
        self.assertEqual(beads_store.validate_project_id("proj_x"), "proj_x")
        for bad in (5, None, "", "-bad", "a..b", "x" * 65, "pro j"):
            with self.subTest(bad=repr(bad)[:24]):
                with self.assertRaises(ValueError):
                    beads_store.validate_project_id(bad)

    def test_thread_id(self):
        good = "harness:20261219-071412-a71aa2"
        self.assertEqual(beads_store.validate_thread_id(good), good)
        self.assertEqual(beads_store.validate_thread_id(" th-1 "), "th-1")
        self.assertEqual(
            beads_store.validate_thread_id("t" * beads_store.MAX_THREAD_ID_LEN),
            "t" * beads_store.MAX_THREAD_ID_LEN,
        )
        for bad in (5, None, "", "   ", "a b", "a\tb", "a\nb", "a\x00b", "t" * (beads_store.MAX_THREAD_ID_LEN + 1)):
            with self.subTest(bad=repr(bad)[:24]):
                with self.assertRaises(ValueError):
                    beads_store.validate_thread_id(bad)

    def test_status_priority_labels(self):
        self.assertEqual(beads_store.validate_status("open"), "open")
        self.assertEqual(beads_store.validate_status(" IN_PROGRESS "), "in_progress")
        for bad in (None, 5, "", "invalid", "OPENX"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    beads_store.validate_status(bad)

        self.assertEqual(beads_store.validate_priority(0), "0")
        self.assertEqual(beads_store.validate_priority(4), "4")
        self.assertEqual(beads_store.validate_priority("P2"), "2")
        self.assertEqual(beads_store.validate_priority("p3"), "3")
        self.assertEqual(beads_store.validate_priority(" 4 "), "4")
        for bad in (True, False, 5, -1, "P9", "", "  ", "high", None, 2.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    beads_store.validate_priority(bad)

        self.assertEqual(beads_store.validate_labels(None), [])
        self.assertEqual(beads_store.validate_labels("core,p1"), ["core", "p1"])
        self.assertEqual(beads_store.validate_labels(["p1", "p1", " p2 "]), ["p1", "p2"])
        self.assertEqual(beads_store.validate_labels(["a:b/c", "x-1_y"]), ["a:b/c", "x-1_y"])
        for bad in (["--flag"], ["a b"], [5], "bad label", ["x" * 65], 5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    beads_store.validate_labels(bad)

    def test_dep_type_spec_and_timeout(self):
        self.assertEqual(beads_store.validate_dep_type("blocks"), "blocks")
        self.assertEqual(beads_store.validate_dep_type("relates_to"), "relates_to")
        for bad in ("--bad", "-x", "a b", "a:b", "", 5, "x" * 49):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    beads_store.validate_dep_type(bad)

        self.assertEqual(beads_store.validate_dep_spec("bd-0001"), "bd-0001")
        self.assertEqual(beads_store.validate_dep_spec("blocks:bd-0002"), "blocks:bd-0002")
        for bad in ("", 5, "a:b:c", "--x:bd-1", "blocks:"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    beads_store.validate_dep_spec(bad)

        self.assertEqual(beads_store.validate_timeout(None), beads_store.DEFAULT_BD_TIMEOUT_SEC)
        self.assertEqual(beads_store.validate_timeout(0.5), 0.5)
        self.assertEqual(beads_store.validate_timeout(9999), beads_store.MAX_BD_TIMEOUT_SEC)
        for bad in (0, -1, True, False, float("nan"), float("inf"), "5", [], object()):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    beads_store.validate_timeout(bad)

    def test_validate_project_cwd(self):
        root = self.root
        child = self.project_cwd
        stray = self.root / "stray-fence"
        stray.mkdir()
        a_file = self.root / "a-file.txt"
        a_file.write_text("x", encoding="utf-8")

        self.assertEqual(beads_store.validate_project_cwd(str(root)), root)
        self.assertEqual(beads_store.validate_project_cwd(child), child.resolve())
        self.assertEqual(beads_store.validate_project_cwd(str(root), allowed_roots=[str(root)]), root)
        self.assertEqual(
            beads_store.validate_project_cwd(str(child), allowed_roots=[str(stray), str(root)]),
            child.resolve(),
        )
        for bad_cwd in (
            None, True, 5, "", "   ", str(self.root / "missing-dir"),
            str(a_file), str(root) + "\x00bad",
        ):
            with self.subTest(bad=repr(bad_cwd)[:30]):
                with self.assertRaises(ValueError):
                    beads_store.validate_project_cwd(bad_cwd)
        # Fence violations.
        with self.assertRaises(ValueError):
            beads_store.validate_project_cwd(str(root), allowed_roots=[str(stray)])
        with self.assertRaises(ValueError):
            beads_store.validate_project_cwd(str(root), allowed_roots=[])
        with self.assertRaises(ValueError):
            beads_store.validate_project_cwd(str(root), allowed_roots=str(stray))

    def _spy_client(self, **kwargs):
        calls = []

        def spy(argv, cwd, timeout):
            calls.append(list(argv))
            return (0, "{}", "")

        client = beads_store.BeadsClient(bd_bin=["bd-stub"], runner=spy, **kwargs)
        return client, calls

    def test_flag_injection_raises_before_subprocess(self):
        client, calls = self._spy_client()
        cwd = self.project_cwd
        bad_ids = ("--evil", "-x", "../etc", "a b", "wp\x001", "", "   ", "bd\n2")
        for bad in bad_ids:
            with self.subTest(bad=repr(bad)):
                for op in (
                    lambda b: client.get_bead(cwd, b),
                    lambda b: client.update_bead(cwd, b, status="open"),
                    lambda b: client.update_bead(cwd, b),
                    lambda b: client.close_bead(cwd, b),
                    lambda b: client.add_dep(cwd, "bd-0001", b),
                    lambda b: client.add_dep(cwd, b, "bd-0001"),
                    lambda b: client.remove_dep(cwd, b, "bd-0001"),
                    lambda b: client.remove_dep(cwd, "bd-0001", b),
                ):
                    with self.assertRaises(ValueError):
                        op(bad)
        self.assertEqual(calls, [])  # the runner was never invoked

        # Module-level wrappers validate before touching the default runner too.
        for bad in ("--evil", ""):
            with self.assertRaises(ValueError):
                beads_store.get_bead(cwd, bad, bd_bin=["bd-stub"])
            with self.assertRaises(ValueError):
                beads_store.update_bead(cwd, bad, status="open", bd_bin=["bd-stub"])

    def test_argument_validation_and_dep_rules(self):
        client, calls = self._spy_client()
        cwd = self.project_cwd
        for kwargs in (
            {"status": "invalid"}, {"assignee": "--x"}, {"label": "--y"},
            {"limit": 0}, {"limit": -1}, {"limit": True}, {"limit": 2.5}, {"limit": "3"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    client.list_beads(cwd, **kwargs)
        # update_bead with no fields.
        with self.assertRaises(ValueError):
            client.update_bead(cwd, "bd-0001")
        # add_dep self-dependency and invalid dep_type.
        with self.assertRaises(ValueError):
            client.add_dep(cwd, "bd-0001", "bd-0001")
        with self.assertRaises(ValueError):
            client.add_dep(cwd, "bd-0001", "bd-0002", dep_type="--bad")
        self.assertEqual(calls, [])

        # Client-level project fencing rejects a cwd outside allowed_roots.
        fenced, fenced_calls = self._spy_client(allowed_roots=[str(self.root / "elsewhere")])
        with self.assertRaises(ValueError):
            fenced.list_beads(cwd)
        self.assertEqual(fenced_calls, [])


# --- D. atomic TaskLinkStore persistence -------------------------------------------


class TestTaskLinkStore(BeadsStoreTestBase):
    def setUp(self):
        super().setUp()
        self.store = beads_store.TaskLinkStore("proj_x", state_dir=self.state_dir)

    def test_link_thread_dedupe_and_beta(self):
        rec = self.store.link_thread("bd-0001", "th-1")
        self.assertEqual(rec["thread_ids"], ["th-1"])
        self.assertIsNone(rec["active_beta_id"])
        rec = self.store.link_thread("bd-0001", "th-1")  # duplicate is a no-op
        self.assertEqual(rec["thread_ids"], ["th-1"])
        rec = self.store.link_thread("bd-0001", "th-2", role="beta")
        self.assertEqual(rec["thread_ids"], ["th-1", "th-2"])
        self.assertEqual(rec["active_beta_id"], "th-2")
        # explicit set_active_beta=False overrides the role auto-detection
        rec = self.store.link_thread("bd-0001", "th-3", role="beta", set_active_beta=False)
        self.assertEqual(rec["thread_ids"], ["th-1", "th-2", "th-3"])
        self.assertEqual(rec["active_beta_id"], "th-2")
        # set_active_beta=True works without a role
        rec = self.store.link_thread("bd-0001", "th-4", set_active_beta=True)
        self.assertEqual(rec["active_beta_id"], "th-4")
        self.assertTrue(rec["updated_at"].endswith("Z"))
        with self.assertRaises(ValueError):
            self.store.link_thread("--evil", "th-5")
        with self.assertRaises(ValueError):
            self.store.link_thread("bd-0001", "th 5")

    def test_atomic_persistence_and_reload(self):
        self.store.link_thread("bd-0001", "th-1", role="beta")
        self.store.link_pr(
            "bd-0001", pr_number=42, pr_url="https://github.com/wolfe/wolfepack/pull/42",
            branch="rowan/x", pr_repo="wolfe/wolfepack", ci_status="pass",
        )
        path = beads_store.project_links_path("proj_x", state_dir=self.state_dir)
        self.assertEqual(path, self.store.store_path)
        raw = path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))  # no BOM
        self.assertNotIn(b"\r\n", raw)  # LF only
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["version"], beads_store.LINKS_SCHEMA_VERSION)
        self.assertEqual(data["project_id"], "proj_x")
        self.assertIn("bd-0001", data["links"])
        # atomic write leaves no temp files behind
        leftovers = [p.name for p in path.parent.iterdir() if p.name != beads_store.LINKS_FILENAME]
        self.assertEqual(leftovers, [])
        # survives a fresh store instance
        reloaded = beads_store.TaskLinkStore("proj_x", state_dir=self.state_dir)
        rec = reloaded.get_link("bd-0001")
        self.assertEqual(rec["thread_ids"], ["th-1"])
        self.assertEqual(rec["active_beta_id"], "th-1")
        self.assertEqual(rec["pr_number"], 42)
        self.assertEqual(rec["pr_repo"], "wolfe/wolfepack")
        self.assertEqual(rec["ci_status"], "pass")
        self.assertEqual(list(reloaded.get_links()), ["bd-0001"])

    def test_unlink_and_delete(self):
        self.store.link_thread("bd-0001", "th-1")
        self.store.link_thread("bd-0001", "th-2", role="beta")
        rec = self.store.unlink_thread("bd-0001", "th-2")
        self.assertEqual(rec["thread_ids"], ["th-1"])
        self.assertIsNone(rec["active_beta_id"])  # cleared because it matched
        self.store.link_thread("bd-0001", "th-3", role="beta")
        rec = self.store.unlink_thread("bd-0001", "th-1")
        self.assertEqual(rec["thread_ids"], ["th-3"])
        self.assertEqual(rec["active_beta_id"], "th-3")  # non-active thread unlink keeps it
        self.assertIsNone(self.store.unlink_thread("bd-9999", "th-1"))
        rec = self.store.unlink_thread("bd-0001", "th-nope")
        self.assertEqual(rec["thread_ids"], ["th-3"])  # unknown thread: record unchanged
        self.assertTrue(self.store.delete_link("bd-0001"))
        self.assertFalse(self.store.delete_link("bd-0001"))
        self.assertIsNone(self.store.get_link("bd-0001"))
        self.assertEqual(self.store.get_links(), {})

    def test_clear_active_beta(self):
        # unknown bead: None, and no record is created
        self.assertIsNone(self.store.clear_active_beta("bd-missing"))
        self.assertIsNone(self.store.get_link("bd-missing"))
        self.assertEqual(self.store.get_links(), {})

        self.store.link_thread("bd-1", "th-beta", role="beta")
        self.store.link_thread("bd-1", "th-pup")
        self.store.link_pr("bd-1", pr_number=42, branch="rowan/x", pr_repo="wolfe/wolfepack")
        rec = self.store.clear_active_beta("bd-1")
        self.assertIsNone(rec["active_beta_id"])
        self.assertEqual(rec["thread_ids"], ["th-beta", "th-pup"])  # threads survive
        self.assertEqual(rec["pr_number"], 42)  # PR metadata survives
        self.assertEqual(rec["branch"], "rowan/x")
        self.assertEqual(rec["pr_repo"], "wolfe/wolfepack")
        # persisted: a fresh store reloads with the beta cleared but links intact
        reloaded = beads_store.TaskLinkStore("proj_x", state_dir=self.state_dir)
        rec2 = reloaded.get_link("bd-1")
        self.assertIsNone(rec2["active_beta_id"])
        self.assertEqual(rec2["thread_ids"], ["th-beta", "th-pup"])
        self.assertEqual(rec2["pr_number"], 42)
        # a second call when already cleared is a clean no-op returning the record
        rec3 = self.store.clear_active_beta("bd-1")
        self.assertIsNone(rec3["active_beta_id"])
        self.assertEqual(rec3["thread_ids"], ["th-beta", "th-pup"])
        with self.assertRaises(ValueError):
            self.store.clear_active_beta("--bad")

    def test_link_pr_persists_and_validates(self):
        rec = self.store.link_pr(
            "bd-0001", pr_number=7, pr_url="https://github.com/o/r/pull/7",
            branch="feat/x", pr_repo="o/r", ci_status="FAIL",
        )
        self.assertEqual(rec["pr_number"], 7)
        self.assertEqual(rec["ci_status"], "fail")  # lowercased
        self.assertEqual(rec["pr_repo"], "o/r")
        self.assertEqual(rec["branch"], "feat/x")
        # blank-string fields clear their values
        rec = self.store.link_pr("bd-0001", pr_url="   ", branch="", pr_repo="")
        self.assertIsNone(rec["pr_url"])
        self.assertIsNone(rec["branch"])
        self.assertIsNone(rec["pr_repo"])
        self.assertEqual(rec["pr_number"], 7)  # untouched
        for kwargs in (
            {"pr_number": 0}, {"pr_number": -1}, {"pr_number": True}, {"pr_number": "7"},
            {"pr_url": "ftp://github.com/o/r"}, {"pr_url": "github.com/o/r"}, {"pr_url": "https://x y"},
            {"pr_repo": "not-a-repo"}, {"pr_repo": "owner/repo/extra"}, {"pr_repo": "o/../r"},
            {"ci_status": "shipped"}, {"ci_status": 5},
            {"branch": "feat x"}, {"branch": "feat\x00x"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    self.store.link_pr("bd-0002", **kwargs)

    def test_corrupt_store_file_recovers(self):
        path = beads_store.project_links_path("proj_x", state_dir=self.state_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{corrupt json!!", encoding="utf-8")
        store = beads_store.TaskLinkStore("proj_x", state_dir=self.state_dir)
        self.assertEqual(store.get_links(), {})  # no raise, empty links
        rec = store.link_thread("bd-0001", "th-1")
        self.assertEqual(rec["thread_ids"], ["th-1"])
        data = json.loads(path.read_text(encoding="utf-8"))  # valid JSON again
        self.assertIn("bd-0001", data["links"])
        # other garbage shapes degrade to empty / filtered
        path.write_text("[1,2,3]", encoding="utf-8")
        self.assertEqual(store.get_links(), {})
        path.write_text(
            '{"links": {"--evil": {"thread_ids": ["t"]}, "bd-0002": {"thread_ids": ["t", 5, "t t"]}}}',
            encoding="utf-8",
        )
        links = store.get_links()
        self.assertEqual(list(links), ["bd-0002"])  # bad bead key dropped
        self.assertEqual(links["bd-0002"]["thread_ids"], ["t"])  # bad thread ids dropped


# --- D. enrich_beads: thread pills, active beta, PR/CI merge ------------------------


class TestEnrichBeads(BeadsStoreTestBase):
    def setUp(self):
        super().setUp()
        self.store = beads_store.TaskLinkStore("proj_x", state_dir=self.state_dir)

    def test_no_mutation_and_nondict_handling(self):
        beads = [{"id": "bd-1", "title": "one", "status": "open"}, "nope", 5]
        before = copy.deepcopy(beads)
        out = self.store.enrich_beads(beads)
        self.assertEqual(beads, before)  # input untouched
        self.assertEqual(len(out), 1)  # non-dicts skipped
        self.assertIsNot(out[0], beads[0])
        self.assertEqual(out[0]["title"], "one")
        self.assertEqual(out[0]["status"], "open")
        self.assertIn("wolfeden", out[0])
        self.assertNotIn("wolfeden", beads[0])
        self.assertEqual(self.store.enrich_beads(None), [])
        self.assertEqual(self.store.enrich_beads({"id": "bd-1"}), [])

    def test_thread_status_normalization(self):
        for bead_id, thread_id in (
            ("bd-run", "th-run"), ("bd-done", "th-done"), ("bd-prev", "th-prev"),
            ("bd-summary", "th-summary"), ("bd-err", "th-err"), ("bd-idle", "th-idle"),
            ("bd-partial", "th-partial"),
        ):
            self.store.link_thread(bead_id, thread_id)
        sessions = [
            {"id": "th-run", "role": "pup", "status": "running", "display_title": "Run", "resolved_model": "claude-sonnet"},
            {"id": "th-done", "role": "beta", "status": "completed"},
            {"id": "th-prev", "role": "pup", "status": "queued", "status_preview_kind": "blocked"},
            {"id": "th-summary", "role": "pup", "status": "active", "blocker_summary": "needs review"},
            {"id": "th-err", "role": "pup", "status": "failed"},
            {"id": "th-idle", "role": "pup"},
            {"id": "th-partial", "role": "pup", "status": "partial"},
        ]
        beads = [{"id": bid} for bid in ("bd-run", "bd-done", "bd-prev", "bd-summary", "bd-err", "bd-idle", "bd-partial")]
        by_id = {b["id"]: b for b in self.store.enrich_beads(beads, sessions=sessions)}
        expected = {
            "bd-run": ("running", False),
            "bd-done": ("done", False),
            "bd-prev": ("blocked", True),
            "bd-summary": ("blocked", True),
            "bd-err": ("error", False),
            "bd-idle": ("idle", False),
            "bd-partial": ("done", False),
        }
        for bead_id, (status, is_blocked) in expected.items():
            pill = by_id[bead_id]["wolfeden"]["threads"][0]
            self.assertEqual(pill["status"], status, bead_id)
            self.assertEqual(pill["is_blocked"], is_blocked, bead_id)
        run_pill = by_id["bd-run"]["wolfeden"]["threads"][0]
        self.assertEqual(run_pill["role"], "pup")
        self.assertEqual(run_pill["display_title"], "Run")
        self.assertEqual(run_pill["model"], "claude-sonnet")
        self.assertEqual(run_pill["raw_status"], "running")

    def test_missing_session_and_alias_resolution(self):
        self.store.link_thread("bd-1", "th-gone")
        self.store.link_thread("bd-2", "th-alias")
        sessions = [{"id": "th-main", "role": "beta", "status": "running", "alias_ids": ["th-alias"]}]
        out = {b["id"]: b for b in self.store.enrich_beads([{"id": "bd-1"}, {"id": "bd-2"}], sessions=sessions)}
        gone = out["bd-1"]["wolfeden"]["threads"][0]
        self.assertEqual(gone["id"], "th-gone")
        self.assertEqual(gone["status"], "idle")  # session gone -> idle stub
        self.assertEqual(gone["display_title"], "th-gone")
        self.assertFalse(gone["is_blocked"])
        alias = out["bd-2"]["wolfeden"]["threads"][0]
        self.assertEqual(alias["id"], "th-main")  # alias resolved to the session's real id

    def test_active_beta_resolution(self):
        self.store.link_thread("bd-1", "th-pup", role="pup")
        self.store.link_thread("bd-1", "th-beta", role="beta")
        self.store.link_thread("bd-2", "th-beta")  # no role at link time
        self.store.link_thread("bd-3", "th-lone")
        self.store.link_thread("bd-4", "th-gone-beta", role="beta")
        sessions = [
            {"id": "th-pup", "role": "pup", "status": "running"},
            {"id": "th-beta", "role": "beta", "status": "running"},
            {"id": "th-lone", "role": "scout", "status": "running"},
        ]
        beads = [{"id": bid} for bid in ("bd-1", "bd-2", "bd-3", "bd-4")]
        out = {b["id"]: b for b in self.store.enrich_beads(beads, sessions=sessions)}
        self.assertEqual(out["bd-1"]["wolfeden"]["active_beta"]["id"], "th-beta")  # stored
        self.assertEqual(out["bd-2"]["wolfeden"]["active_beta"]["id"], "th-beta")  # role scan
        self.assertIsNone(out["bd-3"]["wolfeden"]["active_beta"])  # no beta linked
        absent = out["bd-4"]["wolfeden"]["active_beta"]
        self.assertEqual(absent["id"], "th-gone-beta")
        self.assertEqual(absent["status"], "idle")  # stored beta whose session is gone

    def test_pr_pill_merge(self):
        self.store.link_thread("bd-t", "th-1")
        self.store.link_pr("bd-t", pr_number=42, pr_repo="wolfe/wolfepack", ci_status="pending")
        self.store.link_pr("bd-n", pr_number=7, pr_repo="o/r")  # match by (repo, number)
        self.store.link_pr("bd-b", branch="feat/x")  # match by branch == head_ref
        self.store.link_pr("bd-s", ci_status="fail")  # stored only, no binding
        bindings = [
            {"thread_id": "th-1", "repo": "wolfe/wolfepack", "pr_number": 42,
             "url": "https://github.com/wolfe/wolfepack/pull/42", "head_ref": "rowan/t",
             "ci_state": "fail", "failing_checks": ["lint"], "head_sha": "abc123", "pr_state": "open"},
            {"repo": "o/r", "pr_number": 7, "ci_state": "pending", "head_ref": "feat/n"},
            {"repo": "o/r", "pr_number": 8, "head_ref": "feat/x", "ci_state": "pass"},
        ]
        beads = [{"id": bid} for bid in ("bd-t", "bd-n", "bd-b", "bd-s", "bd-x")]
        out = {b["id"]: b for b in self.store.enrich_beads(beads, pr_states=bindings)}

        pill = out["bd-t"]["wolfeden"]["pr"]
        self.assertEqual(pill["pr_number"], 42)
        self.assertEqual(pill["repo"], "wolfe/wolfepack")
        self.assertEqual(pill["ci_status"], "fail")  # live ci_state beats stored "pending"
        self.assertEqual(pill["failing_checks"], ["lint"])
        self.assertEqual(pill["head_sha"], "abc123")
        self.assertEqual(pill["pr_state"], "open")
        self.assertEqual(pill["branch"], "rowan/t")

        pill = out["bd-n"]["wolfeden"]["pr"]
        self.assertEqual(pill["pr_number"], 7)
        self.assertEqual(pill["ci_status"], "pending")
        self.assertEqual(pill["branch"], "feat/n")  # binding head_ref fills the gap

        pill = out["bd-b"]["wolfeden"]["pr"]
        self.assertEqual(pill["pr_number"], 8)
        self.assertEqual(pill["ci_status"], "pass")

        pill = out["bd-s"]["wolfeden"]["pr"]
        self.assertEqual(pill["ci_status"], "fail")
        self.assertIsNone(pill["pr_number"])
        self.assertIsNone(pill["repo"])

        self.assertIsNone(out["bd-x"]["wolfeden"]["pr"])  # neither stored nor live

    def test_pr_bindings_dict_form_and_unknown_ci(self):
        self.store.link_thread("bd-1", "th-1")
        self.store.link_pr("bd-1", pr_number=3, ci_status="pass")
        bindings = {"th-1": {"thread_id": "th-1", "repo": "o/r", "pr_number": 3, "ci_state": "unknown"}}
        out = self.store.enrich_beads([{"id": "bd-1"}], pr_states=bindings)
        self.assertEqual(out[0]["wolfeden"]["pr"]["ci_status"], "pass")  # live "unknown" never overrides
        # garbage binding inputs are ignored, stored data still shapes the pill
        for garbage in ([5, "x", None], "nope", 5):
            out = self.store.enrich_beads([{"id": "bd-1"}], pr_states=garbage)
            self.assertEqual(out[0]["wolfeden"]["pr"]["ci_status"], "pass")


# --- E. Health Cockpit aggregator (build_cockpit_snapshot) --------------------------


class _FakeMonitor:
    def __init__(self, bindings):
        self._bindings = bindings

    def list_bindings(self):
        return list(self._bindings)


class _FakeApprovals:
    def __init__(self, items):
        self._items = items

    def list_for_project(self, project_id):
        return [a for a in self._items if a.get("project_id") == project_id]

    def list_all(self, project_id=None):
        return list(self._items)


class _FakeSrv:
    """Minimal stand-in for the WolfeDen server namespace injected as ``srv``."""

    def __init__(self, sessions, monitor, approvals, guard=None, resolver=None, config=None):
        self._sessions = sessions
        self._monitor = monitor
        self._APPROVALS = approvals
        self._guard = guard
        self._resolver = resolver
        self._config = config if config is not None else {}

    def _list_sessions(self):
        return list(self._sessions)

    def _get_pr_monitor(self):
        return self._monitor

    def _compute_workload_guard(self, sessions=None):
        return self._guard

    def _resolve_session_project_id(self, sess):
        return self._resolver(sess) if self._resolver else ""

    def _read_wolfeden_config(self):
        return self._config


class TestCockpitSnapshot(BeadsStoreTestBase):
    def test_snapshot_counts_enrichment_and_health(self):
        script, db = self.write_fake_bd()
        self.seed_db(db, [
            _fake_bead("bd-1001"),
            _fake_bead("bd-1002", depends_on=["bd-1001"]),          # blocked by open A
            _fake_bead("bd-1003", depends_on=["bd-1006"]),          # unblocked: dep closed
            _fake_bead("bd-1004", status="in_progress"),
            _fake_bead("bd-1005", status="blocked"),
            _fake_bead("bd-1006", status="closed"),
        ])
        client = self.fake_client(script)
        store = beads_store.TaskLinkStore("proj_x", state_dir=self.state_dir)
        store.link_thread("bd-1003", "th-beta", role="beta")
        store.link_pr("bd-1003", pr_number=42, pr_repo="wolfe/wolfepack", ci_status="pending")
        store.link_thread("bd-1004", "th-pup")
        sessions = [
            _sess("th-alpha", role="alpha"),
            _sess("th-beta", role="beta"),
            _sess("th-pup", role="pup"),
            _sess("th-blocked", role="pup", status="queued", blocker_summary="waiting on review"),
            _sess("th-other", role="beta", project_id="proj_other"),
        ]
        bindings = [
            {"thread_id": "th-beta", "repo": "wolfe/wolfepack", "pr_number": 42,
             "url": "https://github.com/wolfe/wolfepack/pull/42", "head_ref": "rowan/beta",
             "ci_state": "pass", "active": True, "pr_state": "open"},
            {"thread_id": "th-pup", "repo": "wolfe/wolfepack", "pr_number": 43,
             "ci_state": "fail", "failing_checks": ["lint"], "active": False},
            {"thread_id": "th-blocked", "pr_number": 44, "ci_state": "pending", "active": True},
            {"thread_id": "th-rogue", "pr_number": 45, "ci_state": "pass", "active": True},
        ]
        approvals = [
            {"id": "ap-1", "project_id": "proj_x", "kind": "merge"},
            {"id": "ap-2", "project_id": "proj_other"},
        ]
        snap = beads_store.build_cockpit_snapshot(
            {"id": "proj_x", "name": "Proj X", "slug": "proj-x", "root_cwd": str(self.project_cwd)},
            client=client,
            link_store=store,
            sessions=sessions,
            pr_bindings=bindings,
            approvals=approvals,
            workload_guard={"level": "ok", "enabled": True, "summary": "nominal", "counts": {"running_agents": 3}},
        )
        self.assertTrue(snap["ok"])
        self.assertTrue(snap["generated_at"].endswith("Z"))
        self.assertEqual(snap["project"]["id"], "proj_x")
        self.assertEqual(snap["project"]["name"], "Proj X")
        self.assertEqual(snap["project"]["slug"], "proj-x")
        self.assertEqual(snap["project"]["cwd"], str(self.project_cwd))

        dag = snap["dag"]
        self.assertTrue(dag["available"])
        self.assertIsNone(dag["error"])
        self.assertEqual(dag["total_count"], 6)
        self.assertEqual(dag["open_count"], 3)
        self.assertEqual(dag["in_progress_count"], 1)
        self.assertEqual(dag["blocked_count"], 1)
        self.assertEqual(dag["closed_count"], 1)
        self.assertEqual(dag["ready_count"], 2)
        self.assertEqual([b["id"] for b in dag["ready_tasks"]], ["bd-1001", "bd-1003"])

        by_id = {b["id"]: b for b in dag["ready_tasks"]}
        unlinked = by_id["bd-1001"]["wolfeden"]
        self.assertEqual(unlinked["threads"], [])
        self.assertIsNone(unlinked["active_beta"])
        self.assertIsNone(unlinked["pr"])
        linked = by_id["bd-1003"]["wolfeden"]
        self.assertEqual([t["id"] for t in linked["threads"]], ["th-beta"])
        self.assertEqual(linked["threads"][0]["status"], "running")
        self.assertEqual(linked["active_beta"]["id"], "th-beta")
        self.assertEqual(linked["pr"]["pr_number"], 42)
        self.assertEqual(linked["pr"]["repo"], "wolfe/wolfepack")
        self.assertEqual(linked["pr"]["ci_status"], "pass")  # live beats stored "pending"

        self.assertEqual([b["id"] for b in dag["in_progress_tasks"]], ["bd-1004"])
        inprog = dag["in_progress_tasks"][0]["wolfeden"]
        self.assertEqual(inprog["pr"]["ci_status"], "fail")
        self.assertEqual(inprog["pr"]["failing_checks"], ["lint"])
        self.assertEqual([b["id"] for b in dag["blocked_tasks"]], ["bd-1005"])

        pack = snap["pack"]
        self.assertEqual(pack["total_threads"], 4)  # th-other is another project
        self.assertEqual(pack["running_count"], 3)
        self.assertEqual(pack["active_alphas"], 1)
        self.assertEqual(pack["active_betas"], 1)
        self.assertEqual(pack["active_pups"], 1)
        self.assertEqual(pack["blocked_count"], 1)
        self.assertEqual(pack["blocked_threads"][0]["id"], "th-blocked")
        self.assertEqual(pack["pending_approvals_count"], 1)

        pr_ci = snap["pr_ci"]
        self.assertEqual(pr_ci["total_bound"], 3)  # th-rogue binding is out of scope
        self.assertEqual(pr_ci["active_count"], 2)
        self.assertEqual(pr_ci["passing_count"], 1)
        self.assertEqual(pr_ci["failing_count"], 1)
        self.assertEqual(pr_ci["pending_count"], 1)
        self.assertEqual(pr_ci["unknown_count"], 0)
        self.assertEqual([f["pr_number"] for f in pr_ci["failing_prs"]], [43])

        guard = snap["workload_guard"]
        self.assertEqual(guard["level"], "ok")
        self.assertTrue(guard["enabled"])
        self.assertEqual(guard["counts"], {"running_agents": 3})

        self.assertEqual(snap["health"]["status"], "attention")
        codes = {a["code"] for a in snap["health"]["alerts"]}
        self.assertEqual(codes, {"pr_ci_failing", "blocked_threads", "pending_approvals"})

    def test_snapshot_excludes_archived_sessions(self):
        script, db = self.write_fake_bd()
        self.seed_db(db, [
            _fake_bead("bd-4001"),                                     # open, ready
            _fake_bead("bd-4002", depends_on=["bd-4001"]),             # blocked by open dep
            _fake_bead("bd-4003", status="in_progress"),
            _fake_bead("bd-4004", status="closed"),
            _fake_bead("bd-4005", status="closed"),
            _fake_bead("bd-4006", status="closed"),
        ])
        client = self.fake_client(script)
        store = beads_store.TaskLinkStore("proj_x", state_dir=self.state_dir)
        # a historical (archived) thread stays visible on the bead it is linked to
        store.link_thread("bd-4001", "harness:arch-flag", role="pup")
        sessions = [
            _sess("harness:live-pup", role="pup", status="running"),
            _sess("harness:live-beta", role="beta", status="running"),
            # archived by the session flag (blocked by its stale summary, plus a running one)
            _sess("harness:arch-flag", role="pup", status="running",
                  archived=True, blocker_summary="old error"),
            _sess("harness:arch-flag-run", role="pup", status="running", archived=True),
            # archived via the persisted config: primary id match
            _sess("harness:arch-cfg", role="pup", status="blocked", blocker_summary="waiting"),
            # archived via the persisted config: alias id match
            _sess("harness:arch-new", role="beta", alias_ids=["harness:arch-alias-old"],
                  status_preview_kind="blocked"),
        ]
        srv = _FakeSrv(
            sessions=sessions,
            monitor=_FakeMonitor([]),
            approvals=_FakeApprovals([]),
            config={"archived_ids": ["harness:arch-cfg", "harness:arch-alias-old"]},
        )
        snap = beads_store.build_cockpit_snapshot(
            {"id": "proj_x", "root_cwd": str(self.project_cwd)}, srv, client=client, link_store=store,
        )
        self.assertTrue(snap["ok"])

        pack = snap["pack"]
        self.assertEqual(pack["total_threads"], 2)  # only the two live sessions count
        self.assertEqual(pack["running_count"], 2)
        self.assertEqual(pack["active_alphas"], 0)
        self.assertEqual(pack["active_betas"], 1)
        self.assertEqual(pack["active_pups"], 1)
        self.assertEqual(pack["blocked_count"], 0)  # archived blocked threads never count
        self.assertEqual(pack["blocked_threads"], [])

        # the DAG still lists everything (the fake bd enforces --all for closed beads)
        dag = snap["dag"]
        self.assertTrue(dag["available"])
        self.assertEqual(dag["total_count"], 6)
        self.assertEqual(dag["open_count"], 2)
        self.assertEqual(dag["in_progress_count"], 1)
        self.assertEqual(dag["closed_count"], 3)
        self.assertEqual([b["id"] for b in dag["ready_tasks"]], ["bd-4001"])
        we = dag["ready_tasks"][0]["wolfeden"]
        self.assertEqual([t["id"] for t in we["threads"]], ["harness:arch-flag"])
        self.assertEqual(we["threads"][0]["role"], "pup")  # resolved, not a missing-session stub
        self.assertIsNone(we["active_beta"])

        self.assertEqual(snap["health"]["status"], "healthy")
        self.assertEqual(snap["health"]["alerts"], [])

        # a raising config hook degrades safely: only the config-based archived
        # ids are lost; the archived=True flag sessions stay excluded
        class RaisingConfigSrv(_FakeSrv):
            def _read_wolfeden_config(self):
                raise RuntimeError("config boom")

        srv2 = RaisingConfigSrv(sessions=sessions, monitor=_FakeMonitor([]), approvals=_FakeApprovals([]))
        snap2 = beads_store.build_cockpit_snapshot(
            {"id": "proj_x", "root_cwd": str(self.project_cwd)}, srv2, client=client, link_store=store,
        )
        self.assertTrue(snap2["ok"])  # never crashes
        pack2 = snap2["pack"]
        self.assertEqual(pack2["total_threads"], 4)  # live pup+beta, arch-cfg, arch-new
        self.assertEqual(pack2["running_count"], 2)
        self.assertEqual(pack2["active_pups"], 1)
        self.assertEqual(pack2["active_betas"], 1)
        # the config-archived blocked threads are back in the blocked set
        self.assertEqual(pack2["blocked_count"], 2)
        self.assertEqual({t["id"] for t in pack2["blocked_threads"]}, {"harness:arch-cfg", "harness:arch-new"})
        self.assertIn("blocked_threads", {a["code"] for a in snap2["health"]["alerts"]})
        self.assertEqual(snap2["health"]["status"], "attention")

    def test_snapshot_project_scoping(self):
        missing = str(self.root / "no-such-bd.exe")
        sessions = [
            _sess("th-in", role="beta"),
            _sess("th-out", role="beta", project_id="proj_other"),
        ]
        bindings = [
            {"thread_id": "th-in", "repo": "o/r", "pr_number": 1, "ci_state": "pass", "active": True},
            {"thread_id": "th-out", "repo": "o/r", "pr_number": 2, "ci_state": "fail", "failing_checks": ["x"]},
        ]
        approvals = [{"id": "a1", "project_id": "proj_x"}, {"id": "a2", "project_id": "proj_other"}]
        snap = beads_store.build_cockpit_snapshot(
            {"id": "proj_x", "root_cwd": str(self.project_cwd)},
            bd_bin=missing, sessions=sessions, pr_bindings=bindings, approvals=approvals,
        )
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["pack"]["total_threads"], 1)
        self.assertEqual(snap["pack"]["active_betas"], 1)
        self.assertEqual(snap["pack"]["pending_approvals_count"], 1)
        self.assertEqual(snap["pack"]["pending_approvals"][0]["id"], "a1")
        self.assertEqual(snap["pr_ci"]["total_bound"], 1)
        self.assertEqual(snap["pr_ci"]["passing_count"], 1)
        self.assertEqual(snap["pr_ci"]["failing_count"], 0)
        self.assertEqual(snap["workload_guard"]["counts"]["running_agents"], 1)  # fallback guard

    def test_snapshot_without_bd_cli_degrades(self):
        missing = str(self.root / "no-such-bd.exe")
        project = {"id": "proj_x", "name": "X", "root_cwd": str(self.project_cwd)}
        base_sessions = [
            _sess("th-a", role="alpha"),
            _sess("th-b", role="beta"),
            _sess("th-p", role="pup"),
        ]
        with self.subTest(name="clean -> degraded"):
            snap = beads_store.build_cockpit_snapshot(
                project, bd_bin=missing, sessions=base_sessions, pr_bindings=[], approvals=[],
            )
            self.assertTrue(snap["ok"])
            self.assertFalse(snap["beads_cli"]["available"])
            self.assertIsNone(snap["beads_cli"]["path"])
            self.assertFalse(snap["dag"]["available"])
            self.assertEqual(snap["dag"]["ready_tasks"], [])
            self.assertTrue(snap["dag"]["error"])
            self.assertEqual(snap["pack"]["active_alphas"], 1)
            self.assertEqual(snap["pack"]["active_betas"], 1)
            self.assertEqual(snap["pack"]["active_pups"], 1)
            self.assertEqual(snap["pack"]["blocked_threads"], [])
            self.assertEqual(snap["pack"]["pending_approvals_count"], 0)
            self.assertEqual(snap["pr_ci"]["passing_count"], 0)
            self.assertEqual(snap["pr_ci"]["failing_count"], 0)
            self.assertEqual(snap["pr_ci"]["failing_prs"], [])
            self.assertFalse(snap["workload_guard"]["enabled"])  # fallback from sessions
            self.assertEqual(snap["workload_guard"]["counts"]["running_agents"], 3)
            self.assertEqual(snap["health"]["status"], "degraded")
            self.assertIn("bd_cli_missing", [a["code"] for a in snap["health"]["alerts"]])

        with self.subTest(name="warnings -> attention"):
            snap = beads_store.build_cockpit_snapshot(
                project, bd_bin=missing,
                sessions=base_sessions + [_sess("th-x", status="queued", blocker_summary="stuck")],
                pr_bindings=[{"thread_id": "th-p", "repo": "o/r", "pr_number": 5,
                              "ci_state": "fail", "failing_checks": ["x"]}],
                approvals=[{"id": "ap", "project_id": "proj_x"}],
            )
            self.assertEqual(snap["health"]["status"], "attention")
            self.assertEqual(snap["pr_ci"]["failing_count"], 1)
            self.assertEqual([f["pr_number"] for f in snap["pr_ci"]["failing_prs"]], [5])
            self.assertEqual(snap["pack"]["blocked_count"], 1)
            self.assertEqual(snap["pack"]["pending_approvals_count"], 1)
            codes = {a["code"] for a in snap["health"]["alerts"]}
            self.assertLessEqual({"pr_ci_failing", "blocked_threads", "pending_approvals", "bd_cli_missing"}, codes)

        with self.subTest(name="critical guard -> critical"):
            snap = beads_store.build_cockpit_snapshot(
                project, bd_bin=missing, sessions=base_sessions,
                workload_guard={"level": "critical", "summary": "overloaded", "enabled": True},
            )
            self.assertEqual(snap["health"]["status"], "critical")
            self.assertEqual(snap["workload_guard"]["level"], "critical")
            self.assertEqual(snap["health"]["alerts"][0]["code"], "workload_guard")
            self.assertEqual(snap["health"]["alerts"][0]["severity"], "critical")

    def test_snapshot_srv_injection(self):
        script, db = self.write_fake_bd()
        self.seed_db(db, [
            _fake_bead("bd-3001"),
            _fake_bead("bd-3002", depends_on=["bd-3001"]),
            _fake_bead("bd-3003", status="in_progress"),
        ])
        client = self.fake_client(script)
        store = beads_store.TaskLinkStore("proj_x", state_dir=self.state_dir)
        store.link_thread("bd-3001", "th-resolved")
        store.link_pr("bd-3001", pr_number=9, pr_repo="o/r", ci_status="pending")
        srv = _FakeSrv(
            sessions=[
                {"id": "th-resolved", "role": "beta", "status": "running"},  # no project_id
                {"id": "th-unrelated", "role": "pup", "status": "running"},
            ],
            monitor=_FakeMonitor([
                {"thread_id": "th-resolved", "repo": "o/r", "pr_number": 9, "ci_state": "pass", "active": True},
            ]),
            approvals=_FakeApprovals([
                {"id": "ap", "project_id": "proj_x"},
                {"id": "ap2", "project_id": "proj_y"},
            ]),
            guard={"level": "warn", "enabled": True, "summary": "high load"},
            resolver=lambda sess: "proj_x" if str(sess.get("id")) == "th-resolved" else "",
        )
        snap = beads_store.build_cockpit_snapshot(
            {"id": "proj_x", "root_cwd": str(self.project_cwd)}, srv, client=client, link_store=store,
        )
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["pack"]["total_threads"], 1)  # resolver scoped th-resolved in
        self.assertEqual(snap["pack"]["active_betas"], 1)
        self.assertEqual(snap["pack"]["pending_approvals_count"], 1)
        self.assertEqual(snap["pr_ci"]["total_bound"], 1)
        self.assertEqual(snap["pr_ci"]["passing_count"], 1)
        self.assertEqual(snap["workload_guard"]["level"], "warn")
        self.assertEqual(snap["health"]["status"], "attention")
        self.assertEqual([b["id"] for b in snap["dag"]["ready_tasks"]], ["bd-3001"])
        wolfeden = snap["dag"]["ready_tasks"][0]["wolfeden"]
        self.assertEqual(wolfeden["threads"][0]["id"], "th-resolved")
        self.assertEqual(wolfeden["active_beta"]["id"], "th-resolved")
        self.assertEqual(wolfeden["pr"]["ci_status"], "pass")  # live binding merged
        self.assertEqual([b["id"] for b in snap["dag"]["in_progress_tasks"]], ["bd-3003"])

    def test_snapshot_srv_hooks_that_raise_degrade(self):
        missing = str(self.root / "no-such-bd.exe")

        class RaisingApprovals:
            def list_for_project(self, project_id):
                raise RuntimeError("approvals boom")

            def list_all(self, project_id=None):
                raise RuntimeError("approvals boom")

        class RaisingSrv:
            _APPROVALS = RaisingApprovals()

            def _list_sessions(self):
                raise RuntimeError("sessions boom")

            def _get_pr_monitor(self):
                raise RuntimeError("monitor boom")

            def _compute_workload_guard(self, sessions=None):
                raise RuntimeError("guard boom")

            def _resolve_session_project_id(self, sess):
                raise RuntimeError("resolver boom")

        snap = beads_store.build_cockpit_snapshot(
            {"id": "proj_x", "root_cwd": str(self.project_cwd)}, RaisingSrv(), bd_bin=missing,
        )
        self.assertTrue(snap["ok"])  # never crashes
        self.assertEqual(snap["pack"]["total_threads"], 0)
        self.assertEqual(snap["pack"]["pending_approvals_count"], 0)
        self.assertEqual(snap["pr_ci"]["total_bound"], 0)
        self.assertFalse(snap["workload_guard"]["enabled"])
        self.assertEqual(snap["workload_guard"]["level"], "ok")
        self.assertEqual(snap["health"]["status"], "degraded")

        # approvals fallback: list_for_project raises -> list_all(project_id=...) is used
        class FallbackApprovals:
            def list_for_project(self, project_id):
                raise RuntimeError("no per-project listing")

            def list_all(self, project_id=None):
                return [{"id": "ap-fb", "project_id": project_id}]

        srv = _FakeSrv(sessions=[], monitor=_FakeMonitor([]), approvals=FallbackApprovals())
        snap = beads_store.build_cockpit_snapshot(
            {"id": "proj_x", "root_cwd": str(self.project_cwd)}, srv, bd_bin=missing,
        )
        self.assertEqual(snap["pack"]["pending_approvals_count"], 1)
        self.assertEqual(snap["pack"]["pending_approvals"][0]["id"], "ap-fb")

    def test_snapshot_ready_failure_falls_back_to_open_beads(self):
        script, db = self.write_fake_bd()
        self.seed_db(db, [
            _fake_bead("bd-2001"),
            _fake_bead("bd-2002", depends_on=["bd-2003"]),
            _fake_bead("bd-2003", status="closed"),
            _fake_bead("bd-2004", status="in_progress"),
        ])
        client = self.fake_client(script)
        # wp-fat.5: build_cockpit_snapshot derives ready beads in-memory from the
        # cached full list without invoking ``bd ready``, so a broken ``bd ready``
        # never degrades or slows /api/cockpit/health.
        with self.fake_bd_mode("ready_fail"):
            snap = beads_store.build_cockpit_snapshot(
                {"id": "proj_x", "root_cwd": str(self.project_cwd)},
                client=client,
                state_dir=self.state_dir,
                sessions=[],
                pr_bindings=[],
                approvals=[],
            )
        self.assertTrue(snap["ok"])
        dag = snap["dag"]
        self.assertTrue(dag["available"])
        self.assertIsNone(dag["error"])
        self.assertEqual(dag["total_count"], 4)
        self.assertEqual(dag["open_count"], 2)
        self.assertEqual(dag["in_progress_count"], 1)
        self.assertEqual(dag["closed_count"], 1)
        # In-memory derivation unblocks bd-2002 because its only dep (bd-2003) is closed.
        self.assertEqual(dag["ready_count"], 2)
        self.assertEqual([b["id"] for b in dag["ready_tasks"]], ["bd-2001", "bd-2002"])
        self.assertEqual(dag["ready_tasks"][0]["wolfeden"]["threads"], [])
        self.assertEqual(snap["health"]["status"], "healthy")


# --- hermeticity guard ----------------------------------------------------------------


class TestSandboxHygiene(BeadsStoreTestBase):
    def test_project_links_path_is_sandboxed(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("WOLFEPACK_PROJECTS_DIR", None)
            path = beads_store.project_links_path("proj_sandbox")
        sandbox_root = get_sandbox_root()
        self.assertIsNotNone(sandbox_root)
        self.assertFalse(is_under_live_home_state(path))
        self.assertTrue(sandbox_root in path.parents)
        self.assertEqual(path.name, beads_store.LINKS_FILENAME)
        self.assertIn("proj_sandbox", str(path))
        with self.assertRaises(ValueError):
            beads_store.project_links_path("../evil")
        with self.assertRaises(ValueError):
            beads_store.TaskLinkStore("--bad-id", state_dir=self.state_dir)


if __name__ == "__main__":
    unittest.main(verbosity=2)