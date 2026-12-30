"""Hermetic tests for wp-06a.82: Consistent Alpha PFPs across rotated chats.

Covers all 3 layers:
  1. Backend shift-rotation carry-over (project/pack/domain_alphas/alpha_seats
     lead_thread_id updates + alpha_handle/lead_alpha_handle stamping on new meta)
     and serialization backfill (_enrich_harness_entry + _load_session_meta_light)
     including multi-hop rotated_from chains, cycle guards, and non-Alpha guards.
  2. Frontend emoji-pfp-picker.js: resolveHandleFromState (rotated_from chains,
     cycle guard, domain_alphas/alpha_seats/pack/project/denLead/roster),
     resolveTargetForMeta (senderName/display_title prefix fallback guarded against
     pups/betas), renderAssistantRoleHtml/syncHeaderAvatar/enhanceTeamDenAvatars
     stamping data-epfp-handle consistently.
  3. Frontend alpha-self-pfp.js: resolveHandleForNode parity across message,
     header, sidebar, and roster nodes (both delegating to WolfeDenEmojiPfpPicker
     and via standalone fallback), plus applyLiveAvatars portrait overlays.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import projects as _projects  # noqa: E402
import server as _server  # noqa: E402
import thread_rotation as _rot  # noqa: E402

PICKER_JS = WOLFEDEN_DIR / "js" / "emoji-pfp-picker.js"
ALPHA_JS = WOLFEDEN_DIR / "js" / "alpha-self-pfp.js"
ROT_PY = WOLFEDEN_DIR / "thread_rotation.py"
SERVER_PY = WOLFEDEN_DIR / "server.py"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"


def _run_node(script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not available on PATH")
    with tempfile.TemporaryDirectory(prefix="wd-wp06a82-") as tmpdir:
        entry = pathlib.Path(tmpdir) / "runner.js"
        entry.write_bytes(script.replace("\r\n", "\n").encode("utf-8"))
        return subprocess.run(
            [node, str(entry)],
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
        )


def _write_json(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


class _IsolatedProjectsWrapper:
    """Bind projects.py calls strictly to a temp directory."""

    def __init__(self, tmp_root: pathlib.Path):
        self.projects_path = tmp_root / "projects.json"
        self.projects_dir = tmp_root / "projects"
        self.den_lead_path = tmp_root / "den-lead.json"
        self.projects_dir.mkdir(parents=True, exist_ok=True)

    def load_projects_state(self):
        return _projects.load_projects_state(path=self.projects_path, projects_dir=self.projects_dir)

    def load_den_lead(self):
        return _projects.load_den_lead(
            path=self.projects_path, projects_dir=self.projects_dir, den_lead_path=self.den_lead_path
        )

    def update_den_lead(self, payload):
        return _projects.update_den_lead(
            payload, path=self.projects_path, projects_dir=self.projects_dir, den_lead_path=self.den_lead_path
        )

    def create_project(self, payload):
        return _projects.create_project(payload, path=self.projects_path, projects_dir=self.projects_dir)

    def update_project(self, project_id, payload):
        return _projects.update_project(project_id, payload, path=self.projects_path, projects_dir=self.projects_dir)

    def update_project_pack(self, project_id, pack_id, payload):
        return _projects.update_project_pack(
            project_id, pack_id, payload, path=self.projects_path, projects_dir=self.projects_dir
        )

    def assign_thread_project(self, thread_id, project_id, *, pack_id=None):
        return _projects.assign_thread_project(
            thread_id, project_id, pack_id=pack_id, path=self.projects_path, projects_dir=self.projects_dir
        )

    def get_project(self, project_id):
        return _projects.get_project(
            project_id, path=self.projects_path, projects_dir=self.projects_dir, include_overrides=False
        )


class _DummyWarmPool:
    def is_busy(self, _cid):
        return False

    def info(self, _cid):
        return None

    def stop(self, _cid):
        return None


class _DummySSEHub:
    def __init__(self):
        self.events = []

    def publish(self, event_type, payload):
        self.events.append((event_type, payload))


class _DummyCouncil:
    def __init__(self, alphas, alphas_path: pathlib.Path):
        self._alphas = alphas
        self.ALPHAS_PATH = alphas_path
        import threading
        self._ALPHAS_LOCK = threading.Lock()

    def list_alphas(self):
        return list(self._alphas)

    def _atomic_write_json(self, target, payload):
        _write_json(pathlib.Path(target), payload)


class StaticAndGuardrailTests(unittest.TestCase):
    def test_lf_endings_and_no_bom(self):
        for p in (ROT_PY, SERVER_PY, PICKER_JS, ALPHA_JS, pathlib.Path(__file__)):
            raw = p.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {p}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {p}")

    def test_node_syntax_check(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        for js in (PICKER_JS, ALPHA_JS):
            proc = subprocess.run([node, "--check", str(js)], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, f"node --check failed for {js}: {proc.stderr}")

    def test_monolith_freeze_strict(self):
        python_bin = shutil.which("python") or shutil.which("python3") or sys.executable
        proc = subprocess.run(
            [python_bin, str(FREEZE_SCRIPT), "--strict"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"monolith-freeze failed:\n{proc.stdout}\n{proc.stderr}")


class BackendRotationAndBackfillTests(unittest.TestCase):
    def _make_srv(self, tmp_root: pathlib.Path, proj_wrap: _IsolatedProjectsWrapper, alphas: list[dict]):
        runs_dir = tmp_root / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        alphas_path = tmp_root / "alphas.json"
        _write_json(alphas_path, {"alphas": alphas})
        counter = {"n": 0}

        def _new_run_id():
            counter["n"] += 1
            return f"rot-new-{counter['n']}"

        def _find_harness_files(run_id):
            return runs_dir / f"{run_id}.meta.json", runs_dir / f"{run_id}.events.jsonl"

        def _update_harness_meta_atomic(meta_path, updates, run_id=None):
            cur = json.loads(pathlib.Path(meta_path).read_text(encoding="utf-8"))
            cur.update(updates)
            _write_json(pathlib.Path(meta_path), cur)

        import datetime
        import threading
        lock = threading.Lock()
        srv = types.SimpleNamespace(
            DEMO_MODE=False,
            RUNS_DIR=runs_dir,
            _projects=proj_wrap,
            _council=_DummyCouncil(alphas, alphas_path),
            _WARM_POOL=_DummyWarmPool(),
            _SIDEBAR_SSE_HUB=_DummySSEHub(),
            _meta_lock_for=lambda _rid: lock,
            _find_harness_files=_find_harness_files,
            _pid_alive=lambda _pid: False,
            _list_sessions=lambda: [],
            _enrich_harness_entry=lambda m, rid: {**m, "id": f"harness:{rid}", "run_id": rid},
            _build_compaction_brief=lambda _src, _rid, note="": "handoff brief",
            _strip_nul_bytes=lambda s: s,
            _new_run_id=_new_run_id,
            _utcnow=lambda: datetime.datetime.now(datetime.timezone.utc),
            _iso=lambda dt: dt.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            _update_harness_meta_atomic=_update_harness_meta_atomic,
            _validate_thread_id=lambda raw: str(raw or "").strip(),
        )
        return srv, runs_dir

    def test_rotation_updates_project_pack_domain_alphas_and_stamps_handle(self):
        with tempfile.TemporaryDirectory(prefix="wd-wp06a82-rot-") as td:
            tmp_root = pathlib.Path(td)
            proj_wrap = _IsolatedProjectsWrapper(tmp_root)
            proj, _state = proj_wrap.create_project({
                "name": "WolfePack",
                "slug": "wolfepack",
                "root_cwd": str(tmp_root),
                "lead_alpha_handle": "torin",
                "lead_thread_id": "harness:torin-gen1",
                "packs": [{
                    "name": "Primary",
                    "slug": "primary",
                    "lead_alpha_handle": "torin",
                    "lead_thread_id": "harness:torin-gen1",
                    "default_alpha": "torin",
                    "domain_alphas": [
                        {"handle": "torin", "domain": "platform", "thread_id": "harness:torin-gen1", "role": "alpha"},
                        {"handle": "sable", "domain": "ui", "thread_id": "harness:sable-gen1", "role": "alpha"},
                    ],
                }],
            })
            pid = proj["id"]
            alphas = [
                {"handle": "torin", "name": "Torin", "thread_id": "harness:torin-gen1"},
                {"handle": "sable", "name": "Sable", "thread_id": "harness:sable-gen1"},
            ]
            srv, runs_dir = self._make_srv(tmp_root, proj_wrap, alphas)

            # Simulate gen1 -> gen2 already rotated WITHOUT updating project.lead_thread_id.
            _write_json(runs_dir / "torin-gen1.meta.json", {
                "run_id": "torin-gen1",
                "role": "alpha",
                "status": "done",
                "cwd": str(tmp_root),
                "project_id": pid,
                "label": "Torin · WolfePack",
                "display_title": "Torin · WolfePack",
                "rotated_to": "harness:torin-gen2",
            })
            _write_json(runs_dir / "torin-gen2.meta.json", {
                "run_id": "torin-gen2",
                "role": "alpha",
                "status": "done",
                "cwd": str(tmp_root),
                "project_id": pid,
                "label": "Torin · WolfePack",
                "display_title": "Torin · WolfePack",
                "rotated_from": "harness:torin-gen1",
                "shift_number": 2,
            })

            with mock.patch.object(_rot, "_transfer_thread_prefs", return_value="Torin · WolfePack"):
                res = _rot.rotate_harness_thread("torin-gen2", srv=srv, trigger_recall=False)

            self.assertTrue(res["ok"])
            self.assertTrue(res["rotated"])
            new_id = res["new_id"]
            new_run = res["new_run_id"]
            new_meta = json.loads((runs_dir / f"{new_run}.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(new_meta.get("alpha_handle"), "torin")
            self.assertEqual(new_meta.get("lead_alpha_handle"), "torin")

            updated_proj = proj_wrap.get_project(pid)
            self.assertEqual(updated_proj["lead_thread_id"], new_id)
            pack = updated_proj["packs"][0]
            self.assertEqual(pack["lead_thread_id"], new_id)
            seats = {s["handle"]: s["thread_id"] for s in pack["domain_alphas"]}
            self.assertEqual(seats["torin"], new_id)
            self.assertEqual(seats["sable"], "harness:sable-gen1")

            # Rotating a non-default domain_alphas seat (sable) updates ONLY sable's seat!
            _write_json(runs_dir / "sable-gen1.meta.json", {
                "run_id": "sable-gen1",
                "role": "alpha",
                "status": "done",
                "cwd": str(tmp_root),
                "project_id": pid,
                "label": "Sable · UI",
                "display_title": "Sable · UI",
            })
            with mock.patch.object(_rot, "_transfer_thread_prefs", return_value="Sable · UI"):
                res_sable = _rot.rotate_harness_thread("sable-gen1", srv=srv, trigger_recall=False)
            self.assertTrue(res_sable["rotated"])
            sable_meta = json.loads((runs_dir / f"{res_sable['new_run_id']}.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(sable_meta.get("alpha_handle"), "sable")
            updated_proj2 = proj_wrap.get_project(pid)
            self.assertEqual(updated_proj2["lead_thread_id"], new_id)
            self.assertEqual(updated_proj2["packs"][0]["lead_thread_id"], new_id)
            seats2 = {s["handle"]: s["thread_id"] for s in updated_proj2["packs"][0]["domain_alphas"]}
            self.assertEqual(seats2["torin"], new_id)
            self.assertEqual(seats2["sable"], res_sable["new_id"])

    def test_carry_over_handles_proj_alpha_seats_shape_and_beta_never_inherits(self):
        updated_calls = []

        class _MockProjects:
            def load_projects_state(self):
                return {
                    "projects": [{
                        "id": "proj_1",
                        "lead_thread_id": "harness:old-lead",
                        "lead_alpha_handle": "torin",
                        "alpha_seats": [
                            {"handle": "mica", "thread_id": "harness:old-mica"},
                        ],
                        "packs": [],
                    }]
                }

            def update_project(self, pid, patch):
                updated_calls.append((pid, patch))

        srv = types.SimpleNamespace(_projects=_MockProjects())
        summary = _rot.carry_over_project_lead_links(srv, {"harness:old-mica"}, "harness:new-mica", project_id="proj_1")
        self.assertEqual(summary["projects_updated"], ["proj_1"])
        self.assertEqual(summary["lead_alpha_handle"], "mica")
        self.assertEqual(updated_calls[0][1]["alpha_seats"][0]["thread_id"], "harness:new-mica")

        # Beta role must never inherit an Alpha handle from title prefix or chain.
        self.assertEqual(
            _rot.resolve_session_alpha_handle(
                {"id": "harness:beta1", "role": "beta", "display_title": "Torin · Epic", "rotated_from": "harness:old-lead"},
                srv=srv,
                alphas=[{"handle": "torin", "name": "Torin"}],
            ),
            "",
        )

    def test_resolve_and_server_serialization_backfill_chain_cycle_and_guards(self):
        with tempfile.TemporaryDirectory(prefix="wd-wp06a82-bf-") as td:
            tmp_root = pathlib.Path(td)
            proj_wrap = _IsolatedProjectsWrapper(tmp_root)
            proj, _ = proj_wrap.create_project({
                "name": "WolfePack",
                "slug": "wolfepack",
                "root_cwd": str(tmp_root),
                "lead_alpha_handle": "torin",
                "lead_thread_id": "harness:t-gen1",
            })
            runs_dir = tmp_root / "runs"
            runs_dir.mkdir(parents=True, exist_ok=True)
            _write_json(runs_dir / "t-gen1.meta.json", {"run_id": "t-gen1", "role": "alpha", "status": "done", "cwd": str(tmp_root)})
            _write_json(runs_dir / "t-gen2.meta.json", {"run_id": "t-gen2", "role": "alpha", "status": "done", "cwd": str(tmp_root), "rotated_from": "harness:t-gen1"})
            _write_json(runs_dir / "t-gen3.meta.json", {"run_id": "t-gen3", "role": "alpha", "status": "done", "cwd": str(tmp_root), "rotated_from": "harness:t-gen2", "label": "Torin · WolfePack"})
            _write_json(runs_dir / "pup-1.meta.json", {"run_id": "pup-1", "role": "pup", "status": "done", "cwd": str(tmp_root), "label": "Torin · Fix button"})
            _write_json(runs_dir / "title-alpha.meta.json", {"run_id": "title-alpha", "role": "alpha", "status": "done", "cwd": str(tmp_root), "label": "Mica · Research"})
            # Cycle guard files
            _write_json(runs_dir / "cyc-a.meta.json", {"run_id": "cyc-a", "role": "alpha", "status": "done", "cwd": str(tmp_root), "rotated_from": "harness:cyc-b"})
            _write_json(runs_dir / "cyc-b.meta.json", {"run_id": "cyc-b", "role": "alpha", "status": "done", "cwd": str(tmp_root), "rotated_from": "harness:cyc-a"})

            alphas = [
                {"handle": "torin", "name": "Torin"},
                {"handle": "mica", "name": "Mica"},
            ]
            dummy_council = _DummyCouncil(alphas, tmp_root / "alphas.json")

            with (
                mock.patch.object(_server, "RUNS_DIR", runs_dir),
                mock.patch.object(_server, "_find_harness_files", side_effect=lambda rid: (runs_dir / f"{rid}.meta.json", runs_dir / f"{rid}.events.jsonl")),
                mock.patch.object(_server, "_projects", proj_wrap),
                mock.patch.object(_server, "_council", dummy_council),
                mock.patch.object(_server, "_WARM_POOL", _DummyWarmPool()),
            ):
                gen3_raw = json.loads((runs_dir / "t-gen3.meta.json").read_text(encoding="utf-8"))
                enriched = _server._enrich_harness_entry(gen3_raw, "t-gen3")
                self.assertEqual(enriched["alpha_handle"], "torin")

                light = _server._load_session_meta_light("harness", "t-gen3")
                self.assertEqual(light["alpha_handle"], "torin")

                # Title prefix fallback for Alpha role
                title_raw = json.loads((runs_dir / "title-alpha.meta.json").read_text(encoding="utf-8"))
                self.assertEqual(_server._enrich_harness_entry(title_raw, "title-alpha")["alpha_handle"], "mica")

                # Pup must NOT impersonate Torin even when prefixed with "Torin · ..."
                pup_raw = json.loads((runs_dir / "pup-1.meta.json").read_text(encoding="utf-8"))
                self.assertIsNone(_server._enrich_harness_entry(pup_raw, "pup-1")["alpha_handle"])
                self.assertIsNone(_server._load_session_meta_light("harness", "pup-1")["alpha_handle"])

                # Circular rotated_from terminates cleanly with None
                cyc_raw = json.loads((runs_dir / "cyc-a.meta.json").read_text(encoding="utf-8"))
                self.assertIsNone(_server._enrich_harness_entry(cyc_raw, "cyc-a")["alpha_handle"])

                # Explicit meta alpha_handle on an unrelated Alpha wins directly
                self.assertEqual(
                    _server._enrich_harness_entry(
                        {"run_id": "exp-1", "role": "alpha", "status": "done", "cwd": str(tmp_root), "alpha_handle": "@Sable"},
                        "exp-1",
                    )["alpha_handle"],
                    "sable",
                )

                # Confirm project fixture exists and wasn't mutated during read-only backfill
                self.assertEqual(proj_wrap.get_project(proj["id"])["lead_thread_id"], "harness:t-gen1")


class FrontendHandleResolutionTests(unittest.TestCase):
    def test_picker_and_alpha_self_pfp_parity(self):
        script = f"""
const assert = require("assert");
const picker = require({json.dumps(str(PICKER_JS))});
const aspfp = require({json.dumps(str(ALPHA_JS))});

function makeEl(tag, attrs, text) {{
  const attrMap = Object.assign({{}}, attrs || {{}});
  const classSet = new Set((attrMap.class || "").split(/\\s+/).filter(Boolean));
  const children = [];
  const el = {{
    tagName: String(tag || "div").toUpperCase(),
    textContent: text || "",
    parentNode: null,
    children,
    classList: {{
      add(c) {{ classSet.add(c); }},
      remove(c) {{ classSet.delete(c); }},
      contains(c) {{ return classSet.has(c); }},
      toggle(c, on) {{ const next = on === undefined ? !classSet.has(c) : Boolean(on); if (next) classSet.add(c); else classSet.delete(c); return next; }},
    }},
    get className() {{ return Array.from(classSet).join(" "); }},
    set className(v) {{ classSet.clear(); String(v || "").split(/\\s+/).filter(Boolean).forEach(c => classSet.add(c)); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(attrMap, k) ? String(attrMap[k]) : null; }},
    setAttribute(k, v) {{ attrMap[k] = String(v); if (k === "class") this.className = v; }},
    removeAttribute(k) {{ delete attrMap[k]; }},
    appendChild(c) {{ c.parentNode = el; children.push(c); return c; }},
    removeChild(c) {{ const i = children.indexOf(c); if (i >= 0) children.splice(i, 1); c.parentNode = null; return c; }},
    insertBefore(c, ref) {{ c.parentNode = el; const i = children.indexOf(ref); if (i >= 0) children.splice(i, 0, c); else children.push(c); return c; }},
    addEventListener() {{}},
    closest(sel) {{
      let cur = el;
      const parts = sel.split(",").map(s => s.trim());
      while (cur) {{
        for (const p of parts) {{
          if (p === ".td-roster-row[data-roster-session]" && cur.classList.contains("td-roster-row") && cur.getAttribute("data-roster-session") !== null) return cur;
          if (p === ".session-item[data-id]" && cur.classList.contains("session-item") && cur.getAttribute("data-id") !== null) return cur;
          if (p === ".bbg-burst[data-bbg-sender]" && cur.classList.contains("bbg-burst") && cur.getAttribute("data-bbg-sender") !== null) return cur;
          if (p === ".council-speaker" && cur.classList.contains("council-speaker")) return cur;
        }}
        cur = cur.parentNode;
      }}
      return null;
    }},
    querySelector(sel) {{
      if (sel === ".aspfp-img") return children.find(c => c.classList.contains("aspfp-img")) || null;
      if (sel === ".aspfp-user-img") return children.find(c => c.classList.contains("aspfp-user-img")) || null;
      if (sel === ".header-left") return children.find(c => c.classList.contains("header-left")) || null;
      if (sel === "#hdrTitle") {{
        for (const c of children) {{
          if (c.getAttribute("id") === "hdrTitle") return c;
          const nested = c.querySelector(sel);
          if (nested) return nested;
        }}
        return null;
      }}
      if (sel === ".epfp-header-avatar") return children.find(c => c.classList.contains("epfp-header-avatar")) || null;
      if (sel === ".td-avatar-monogram") return children.find(c => c.classList.contains("td-avatar-monogram")) || null;
      if (sel === ".td-avatar-wrap .td-avatar-monogram") {{
        const wrap = children.find(c => c.classList.contains("td-avatar-wrap"));
        return wrap ? wrap.querySelector(".td-avatar-monogram") : null;
      }}
      if (sel === ".epfp-sidebar-avatar") return children.find(c => c.classList.contains("epfp-sidebar-avatar")) || null;
      return null;
    }},
    querySelectorAll(sel) {{
      if (sel === ".aspfp-img") return children.filter(c => c.classList.contains("aspfp-img"));
      return [];
    }},
  }};
  return el;
}}

const state = {{
  alphas: [
    {{ handle: "torin", name: "Torin", avatar_url: "/api/alphas/torin/avatar", self_description: "Platform Lead" }},
    {{ handle: "sable", name: "Sable", avatar_url: "/api/alphas/sable/avatar" }},
    {{ handle: "mica", name: "Mica", avatar_url: "/api/alphas/mica/avatar" }},
  ],
  denLead: {{ thread_id: "harness:sara-1", alpha_handle: "sara" }},
  projects: [{{
    id: "proj_wp",
    lead_alpha_handle: "torin",
    lead_thread_id: "harness:torin-gen1",
    alpha_seats: [{{ handle: "mica", thread_id: "harness:mica-seat" }}],
    packs: [{{
      id: "pack_1",
      lead_alpha_handle: "torin",
      lead_thread_id: "harness:torin-gen1",
      domain_alphas: [
        {{ handle: "torin", thread_id: "harness:torin-gen1" }},
        {{ handle: "sable", thread_id: "harness:sable-old" }},
      ],
    }}],
  }}],
  sessions: [
    {{ id: "harness:torin-gen1", role: "alpha", display_title: "Torin · WolfePack" }},
    {{ id: "harness:torin-gen2", role: "alpha", display_title: "Torin · WolfePack", rotated_from: "harness:torin-gen1" }},
    {{ id: "harness:torin-gen3", role: "alpha", display_title: "Torin · WolfePack", rotated_from: "harness:torin-gen2" }},
    {{ id: "harness:sable-new", role: "alpha", display_title: "Sable · UI", rotated_from: "harness:sable-old" }},
    {{ id: "harness:mica-new", role: "alpha", display_title: "Mica · Ops", rotated_from: "harness:mica-seat" }},
    {{ id: "harness:sara-2", role: "den_lead", display_title: "Sara · Den", rotated_from: "harness:sara-1" }},
    {{ id: "harness:title-only", role: "alpha", display_title: "Torin · Fresh" }},
    {{ id: "harness:pup-torin", role: "pup", display_title: "Torin · Fix bug" }},
    {{ id: "harness:beta-torin", role: "beta", display_title: "Torin · Epic" }},
    {{ id: "harness:cyc-a", role: "alpha", rotated_from: "harness:cyc-b" }},
    {{ id: "harness:cyc-b", role: "alpha", rotated_from: "harness:cyc-a" }},
  ],
}};

const rosterRow = makeEl("div", {{ class: "td-roster-row", "data-roster-session": "harness:torin-gen3" }});
const rosterMono = makeEl("span", {{ class: "td-avatar-monogram" }}, "T");
rosterRow.appendChild(rosterMono);

const sideItem = makeEl("div", {{ class: "session-item", "data-id": "harness:torin-gen3" }});
const sideWrap = makeEl("div", {{ class: "td-avatar-wrap" }});
const sideMono = makeEl("span", {{ class: "td-avatar-monogram" }}, "T");
sideWrap.appendChild(sideMono);
sideItem.appendChild(sideWrap);
const classicSide = makeEl("span", {{ class: "epfp-sidebar-avatar", "data-epfp-name": "Torin" }}, "T");
sideItem.appendChild(classicSide);

const pupRow = makeEl("div", {{ class: "td-roster-row", "data-roster-session": "harness:pup-torin" }});
const pupMono = makeEl("span", {{ class: "td-avatar-monogram" }}, "P");
pupRow.appendChild(pupMono);

const hdr = makeEl("div", {{ class: "thread-header" }});
const hdrLeft = makeEl("div", {{ class: "header-left" }});
const hdrTitle = makeEl("span", {{ id: "hdrTitle" }}, "Torin · WolfePack");
hdrLeft.appendChild(hdrTitle);
hdr.appendChild(hdrLeft);

const fakeDoc = {{
  body: makeEl("body"),
  createElement(tag) {{ return makeEl(tag); }},
  querySelectorAll(sel) {{
    if (sel === ".td-roster-row[data-roster-session]") return [rosterRow, pupRow];
    if (sel === ".session-item[data-id]") return [sideItem];
    if (sel === ".epfp-user-avatar, .td-user-avatar") return [];
    if (sel.includes(".td-avatar-monogram")) {{
      const hdrBtn = hdrLeft.querySelector(".epfp-header-avatar");
      return [rosterMono, sideMono, pupMono].concat(hdrBtn ? [hdrBtn] : []);
    }}
    return [];
  }},
}};

const fakeFetch = async (url) => {{
  if (String(url).includes("/api/alphas/avatar-config")) {{
    return {{ ok: true, status: 200, json: async () => ({{ ok: true, config: {{ alpha_auto_pfp_enabled: true, style_words: [] }} }}) }};
  }}
  if (String(url).includes("?meta=1")) {{
    return {{ ok: true, status: 200, json: async () => ({{ ok: true, meta: {{ status: "ready", updated_at: "2026-12-30T00:00:00Z" }} }}) }};
  }}
  return {{ ok: false, status: 404, json: async () => ({{}}) }};
}};

picker.init({{ doc: fakeDoc, getState: () => state, fetchImpl: fakeFetch }});

// 1. rotated_from chain resolution (2 hops, domain_alphas, alpha_seats, denLead, cycle guard)
assert.strictEqual(picker.resolveHandleFromState("harness:torin-gen3", [], state), "torin");
assert.strictEqual(picker.resolveHandleFromState("harness:sable-new", [], state), "sable");
assert.strictEqual(picker.resolveHandleFromState("harness:mica-new", [], state), "mica");
assert.strictEqual(picker.resolveHandleFromState("harness:sara-2", [], state), "sara");
assert.strictEqual(picker.resolveHandleFromState("harness:cyc-a", [], state), "");

// 2. resolveTargetForMeta name fallback (Alpha YES, Pup/Beta NO)
assert.strictEqual(picker.resolveTargetForMeta({{ id: "harness:title-only", role: "alpha", display_title: "Torin · Fresh" }}, state.alphas).handle, "torin");
assert.strictEqual(picker.resolveTargetForMeta({{ id: "harness:pup-torin", role: "pup", display_title: "Torin · Fix bug" }}, state.alphas).handle, "");
assert.strictEqual(picker.resolveTargetForMeta({{ id: "harness:beta-torin", role: "beta", display_title: "Torin · Epic" }}, state.alphas).handle, "");

// 3. renderAssistantRoleHtml stamps data-epfp-handle on message avatars
const msgHtml = picker.renderAssistantRoleHtml(
  {{ sender_meta: {{}} }},
  {{ id: "harness:torin-gen3", role: "alpha", display_title: "Torin · WolfePack" }},
  state.alphas,
  "gemini",
  "gemini",
  "12:00",
  "gemini",
  "G"
);
assert.ok(msgHtml.includes('data-epfp-handle="torin"'), "message HTML missing data-epfp-handle=torin: " + msgHtml);

const pupMsgHtml = picker.renderAssistantRoleHtml(
  {{ sender_meta: {{}} }},
  {{ id: "harness:pup-torin", role: "pup", display_title: "Torin · Fix bug" }},
  state.alphas,
  "basalt",
  "basalt",
  "12:01",
  "local",
  "B"
);
assert.ok(!pupMsgHtml.includes('data-epfp-handle="torin"'), "pup HTML must not impersonate torin: " + pupMsgHtml);

// 4. syncHeaderAvatar stamps data-epfp-handle="torin"
picker.syncHeaderAvatar(hdr, {{ id: "harness:torin-gen3", role: "alpha", display_title: "Torin · WolfePack" }}, state.alphas);
const hdrBtn = hdrLeft.querySelector(".epfp-header-avatar");
assert.ok(hdrBtn, "header avatar button missing");
assert.strictEqual(hdrBtn.getAttribute("data-epfp-handle"), "torin");

// 5. enhanceTeamDenAvatars stamps data-epfp-handle="torin" on roster & sidebar monograms (not pup!)
picker.enhanceTeamDenAvatars(fakeDoc);
assert.strictEqual(rosterMono.getAttribute("data-epfp-handle"), "torin");
assert.strictEqual(sideMono.getAttribute("data-epfp-handle"), "torin");
assert.strictEqual(classicSide.getAttribute("data-epfp-handle"), "torin");
assert.strictEqual(pupMono.getAttribute("data-epfp-handle"), null);

// 6. alpha-self-pfp.js standalone fallback (BEFORE setting globalThis.WolfeDenEmojiPfpPicker)
delete globalThis.WolfeDenEmojiPfpPicker;
aspfp.reset();
aspfp.init({{ doc: fakeDoc, getState: () => state, fetchImpl: fakeFetch }});
const rawRosterMono = makeEl("span", {{ class: "td-avatar-monogram" }}, "T");
const rawRosterRow = makeEl("div", {{ class: "td-roster-row", "data-roster-session": "harness:torin-gen3" }});
rawRosterRow.appendChild(rawRosterMono);
const rawSideMono = makeEl("span", {{ class: "td-avatar-monogram" }}, "T");
const rawSideWrap = makeEl("div", {{ class: "td-avatar-wrap" }});
const rawSideItem = makeEl("div", {{ class: "session-item", "data-id": "harness:sable-new" }});
rawSideWrap.appendChild(rawSideMono);
rawSideItem.appendChild(rawSideWrap);
const rawPupMono = makeEl("span", {{ class: "td-avatar-monogram" }}, "P");
const rawPupRow = makeEl("div", {{ class: "td-roster-row", "data-roster-session": "harness:pup-torin" }});
rawPupRow.appendChild(rawPupMono);
const rawTitleMono = makeEl("span", {{ class: "td-avatar-monogram" }}, "T");
const rawTitleRow = makeEl("div", {{ class: "td-roster-row", "data-roster-session": "harness:title-only" }});
rawTitleRow.appendChild(rawTitleMono);

assert.strictEqual(aspfp.resolveHandleForNode(rawRosterMono), "torin");
assert.strictEqual(aspfp.resolveHandleForNode(rawSideMono), "sable");
assert.strictEqual(aspfp.resolveHandleForNode(rawTitleMono), "torin");
assert.strictEqual(aspfp.resolveHandleForNode(rawPupMono), "");

// 7. alpha-self-pfp.js delegating to globalThis.WolfeDenEmojiPfpPicker + applyLiveAvatars overlay
globalThis.WolfeDenEmojiPfpPicker = picker;
(async () => {{
  await aspfp.loadConfig();
  assert.strictEqual(aspfp.resolveHandleForNode(rawRosterMono), "torin");
  assert.strictEqual(aspfp.resolveHandleForNode(rawSideMono), "sable");
  assert.strictEqual(aspfp.resolveHandleForNode(rawTitleMono), "torin");
  assert.strictEqual(aspfp.resolveHandleForNode(rawPupMono), "");
  assert.strictEqual(aspfp.resolveHandleForNode(hdrBtn), "torin");

  aspfp.applyLiveAvatars(fakeDoc);
  assert.ok(rosterMono.classList.contains("has-aspfp-img"), "roster monogram missing overlay");
  assert.ok(sideMono.classList.contains("has-aspfp-img"), "sidebar monogram missing overlay");
  assert.ok(hdrBtn.classList.contains("has-aspfp-img"), "header button missing overlay");
  assert.ok(!pupMono.classList.contains("has-aspfp-img"), "pup monogram must NOT get Torin overlay");
  console.log("OK_PARITY");
}})().catch(err => {{ console.error(err); process.exit(1); }});
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("OK_PARITY", proc.stdout)


if __name__ == "__main__":
    unittest.main()
