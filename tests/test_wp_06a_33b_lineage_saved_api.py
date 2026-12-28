"""Hermetic verification suite for wp-06a.33 Slice B:
Durable Shift-Lineage Artifacts & Unified Saved/Favorites API.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox, is_under_live_home_state

install_test_sandbox()

import artifacts_lineage as _artifacts_lineage  # noqa: E402
import projects as _projects  # noqa: E402
import server as _server  # noqa: E402
import visual_inbox as _visual_inbox  # noqa: E402
from tests.test_wolfeden_e2e_smoke import _HermeticE2EServerMixin  # noqa: E402

MINIMAL_PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def _file_uri(path: pathlib.Path) -> str:
    return path.resolve().as_uri()


def _write_harness_shift(
    runs_dir: pathlib.Path,
    run_id: str,
    *,
    project_id: str,
    cwd: pathlib.Path,
    shift_number: int,
    rotated_from: str | None = None,
    prior_session_ids: list[str] | None = None,
    archived: bool = False,
    items: list[dict] | None = None,
    label: str | None = None,
    started_at: str = "2026-12-20T00:00:00Z",
    updated_at: str = "2026-12-20T00:05:00Z",
) -> str:
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "run_id": run_id,
        "label": label or f"Shift {shift_number}",
        "project_id": project_id,
        "cwd": str(cwd),
        "role": "alpha",
        "status": "archived" if archived else "idle",
        "archived": archived,
        "shift_number": shift_number,
        "rotated_from": rotated_from,
        "prior_session_ids": list(prior_session_ids or []),
        "started_at": started_at,
        "updated_at": updated_at,
    }
    meta_path = runs_dir / f"{run_id}.meta.json"
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")

    ev_path = runs_dir / f"{run_id}.events.jsonl"
    lines: list[str] = []
    for it in (items or []):
        role = it.get("kind", "assistant")
        ts = it.get("timestamp", updated_at)
        text = it.get("text", "")
        if role == "user":
            ev = {"type": "user", "message": {"role": "user", "content": text}, "timestamp": ts}
        else:
            ev = {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
                "timestamp": ts,
            }
        lines.append(json.dumps(ev))
    ev_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n")
    return f"harness:{run_id}"


class _LineageSavedHermeticMixin(_HermeticE2EServerMixin):
    def setUp(self):
        self._orig_patches: list[tuple[object, str, object]] = []
        self._orig_env: dict[str, str | None] = {}
        self._tmpdir = tempfile.TemporaryDirectory(prefix="wp06a33b-")
        self.root = pathlib.Path(self._tmpdir.name).resolve()

        self.alpha_dir = self.root / "proj-alpha"
        self.beta_dir = self.root / "proj-beta"
        self.outside_dir = self.root / "outside"
        self.runs_dir = self.root / "runs"
        self.state_file = self.root / ".wolfepack" / "visual-inbox-state.json"
        self.projects_file = self.root / ".claude" / "wolfeden-projects.json"
        self.projects_dir = self.root / ".wolfepack" / "projects"
        self.tokens_file = self.root / ".wolfepack" / "runtime-tokens.json"

        for d in (self.alpha_dir / "docs", self.beta_dir / "docs", self.outside_dir, self.runs_dir, self.projects_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._patch_env("WOLFEPACK_VISUAL_INBOX_STATE_FILE", str(self.state_file))
        self._patch_env("WOLFEPACK_PROJECTS_DIR", str(self.projects_dir))
        self._patch_env("WOLFEPACK_RUNTIME_TOKENS_PATH", str(self.tokens_file))
        self._patch(_server, "RUNS_DIR", self.runs_dir)
        self._patch(_server, "EXTRA_RUNS_DIRS", ())
        self._patch(_server, "PROJECTS_DIR", self.root / ".claude" / "projects")
        self._patch(_server, "RUNTIME_TOKENS_PATH", self.tokens_file)
        self._patch(_projects, "PROJECTS_PATH", self.projects_file)
        self._patch(_projects, "PROJECTS_DIR", self.projects_dir)
        self._patch(_visual_inbox, "DEFAULT_INBOX_STATE_PATH", self.state_file)
        self._patch(_server, "DEMO_MODE", False)

        # Register Project A and Project B cleanly inside sandbox.
        self.proj_a_id = "proj-alpha"
        self.proj_b_id = "proj-beta"
        projects_state = {
            "version": 1,
            "projects": [
                {
                    "id": self.proj_a_id,
                    "name": "Alpha Project",
                    "slug": "alpha",
                    "root_cwd": str(self.alpha_dir),
                    "cwd": str(self.alpha_dir),
                },
                {
                    "id": self.proj_b_id,
                    "name": "Beta Project",
                    "slug": "beta",
                    "root_cwd": str(self.beta_dir),
                    "cwd": str(self.beta_dir),
                },
            ],
            "thread_projects": {},
        }
        self.projects_file.parent.mkdir(parents=True, exist_ok=True)
        self.projects_file.write_text(json.dumps(projects_state, indent=2) + "\n", encoding="utf-8", newline="\n")

        # Create workspace & hostile fixture files.
        self.alpha_md = self.alpha_dir / "docs" / "architecture.md"
        self.alpha_md.write_text("# Alpha Spec\n\nSafe workspace markdown.\n", encoding="utf-8", newline="\n")
        self.alpha_pdf = self.alpha_dir / "docs" / "summary.pdf"
        self.alpha_pdf.write_bytes(MINIMAL_PDF_BYTES)
        self.alpha_env = self.alpha_dir / ".env"
        self.alpha_env.write_text("API_KEY=super-secret-value\n", encoding="utf-8", newline="\n")
        self.alpha_secret_md = self.alpha_dir / "docs" / "my-secrets.md"
        self.alpha_secret_md.write_text("# Secrets\n\nShould never extract.\n", encoding="utf-8", newline="\n")
        self.beta_md = self.beta_dir / "docs" / "beta-private.md"
        self.beta_md.write_text("# Beta Private\n\nBelongs to project B.\n", encoding="utf-8", newline="\n")
        self.outside_md = self.outside_dir / "outside.md"
        self.outside_md.write_text("# Outside\n\nOutside workspace fence.\n", encoding="utf-8", newline="\n")

        # Build a 7-shift lineage chain in Project A (s1..s6 archived, s7 active).
        self.shift_ids: list[str] = []
        prev_id: str | None = None
        for idx in range(1, 8):
            rid = f"alpha-shift-{idx}"
            ts = f"2026-12-20T0{idx}:00:00Z"
            items: list[dict] = [
                {"kind": "user", "timestamp": ts, "text": f"Create a design report card for shift {idx}"},
                {
                    "kind": "assistant",
                    "timestamp": ts,
                    "text": (
                        f"```html mockup\n"
                        f"<div><h2>Shift {idx} Report Card</h2><p>Durable artifact from shift {idx}.</p></div>\n"
                        f"```\n"
                    ),
                },
            ]
            if idx == 1:
                items.append({
                    "kind": "assistant",
                    "timestamp": ts,
                    "text": (
                        f"Docs: [Alpha Spec]({_file_uri(self.alpha_md)}) and "
                        f"[Alpha PDF]({_file_uri(self.alpha_pdf)})\n"
                        f"Hostile: [Env]({_file_uri(self.alpha_env)}) "
                        f"[Secret]({_file_uri(self.alpha_secret_md)}) "
                        f"[Traversal](file://{self.alpha_dir.as_posix()}/../outside/outside.md) "
                        f"[Outside]({_file_uri(self.outside_md)}) "
                        f"[BetaDoc]({_file_uri(self.beta_md)})\n"
                    ),
                })
            if idx == 4:
                items.append({
                    "kind": "assistant",
                    "timestamp": ts,
                    "text": (
                        "```action-card\n"
                        '{"title": "Approve Shift 4 Rollout", "options": ["Ship", "Hold"]}\n'
                        "```\n\n"
                        "```python\n"
                        "# compute shift ratio\n"
                        "def shift_ratio(done, total):\n"
                        "    return round(done / total, 2) if total else 0.0\n"
                        "```\n"
                    ),
                })
            cid = _write_harness_shift(
                self.runs_dir,
                rid,
                project_id=self.proj_a_id,
                cwd=self.alpha_dir,
                shift_number=idx,
                rotated_from=prev_id,
                archived=(idx < 7),
                items=items,
                label=f"Alpha Shift {idx}",
                started_at=ts,
                updated_at=ts,
            )
            self.shift_ids.append(cid)
            prev_id = cid

        # Mixed-project lineage: top shift is in Project B, archived ancestor is in Project A.
        self.mixed_ancestor_id = _write_harness_shift(
            self.runs_dir,
            "mixed-ancestor-a",
            project_id=self.proj_a_id,
            cwd=self.alpha_dir,
            shift_number=1,
            archived=True,
            items=[{
                "kind": "assistant",
                "timestamp": "2026-12-21T01:00:00Z",
                "text": "```html mockup\n<div><h2>Project A Secret Card</h2><p>Must not leak to B.</p></div>\n```",
            }],
        )
        self.mixed_top_id = _write_harness_shift(
            self.runs_dir,
            "mixed-top-b",
            project_id=self.proj_b_id,
            cwd=self.beta_dir,
            shift_number=2,
            rotated_from=self.mixed_ancestor_id,
            archived=False,
            items=[{
                "kind": "assistant",
                "timestamp": "2026-12-21T02:00:00Z",
                "text": "```html mockup\n<div><h2>Project B Top Card</h2><p>Top shift.</p></div>\n```",
            }],
        )

        # Cycle lineage: c1 <-> c2
        self.cycle_1_id = _write_harness_shift(
            self.runs_dir,
            "cycle-1",
            project_id=self.proj_a_id,
            cwd=self.alpha_dir,
            shift_number=1,
            rotated_from="harness:cycle-2",
            archived=True,
            items=[{
                "kind": "assistant",
                "timestamp": "2026-12-22T01:00:00Z",
                "text": "```html mockup\n<div><h2>Cycle One Card</h2><p>Cycle guard test.</p></div>\n```",
            }],
        )
        self.cycle_2_id = _write_harness_shift(
            self.runs_dir,
            "cycle-2",
            project_id=self.proj_a_id,
            cwd=self.alpha_dir,
            shift_number=2,
            rotated_from=self.cycle_1_id,
            prior_session_ids=[self.cycle_1_id],
            archived=False,
            items=[{
                "kind": "assistant",
                "timestamp": "2026-12-22T02:00:00Z",
                "text": "```html mockup\n<div><h2>Cycle Two Card</h2><p>Cycle guard test.</p></div>\n```",
            }],
        )

        # Reset caches and start ephemeral server.
        _visual_inbox.clear_inbox_cache()
        self._clear_runs_cache()
        self._start_server()

        # Auth headers.
        self.human_hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        tok_a = _server._issue_thread_token("harness:alpha-agent", project_id=self.proj_a_id, tier="alpha")
        tok_b = _server._issue_thread_token("harness:beta-agent", project_id=self.proj_b_id, tier="alpha")
        self.alpha_hdrs = {"Authorization": f"Bearer {tok_a}"}
        self.beta_hdrs = {"Authorization": f"Bearer {tok_b}"}

    def tearDown(self):
        self._stop_server()
        _visual_inbox.clear_inbox_cache()
        for key, old in reversed(list(self._orig_env.items())):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        for obj, attr, old in reversed(self._orig_patches):
            setattr(obj, attr, old)
        self._tmpdir.cleanup()

    def _clear_runs_cache(self):
        cache = getattr(_server, "_ALL_RUNS_DIRS_CACHE", None)
        if isinstance(cache, dict):
            cache["key"] = None
            cache["ts"] = 0.0

    def _patch(self, obj, attr, value):
        self._orig_patches.append((obj, attr, getattr(obj, attr)))
        setattr(obj, attr, value)

    def _patch_env(self, key, value):
        self._orig_env[key] = os.environ.get(key)
        os.environ[key] = value

    def _api(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req_headers: dict[str, str] = {}
        if data is not None:
            req_headers["Content-Type"] = "application/json"
        if headers is not None:
            req_headers.update(headers)
        else:
            req_headers.update(self.human_hdrs)
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=req_headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class TestLineageAndSavedAPI(_LineageSavedHermeticMixin, unittest.TestCase):
    def test_sandbox_isolation(self):
        self.assertFalse(is_under_live_home_state(self.state_file))
        self.assertFalse(is_under_live_home_state(_visual_inbox.DEFAULT_INBOX_STATE_PATH))
        self.assertFalse(is_under_live_home_state(self.runs_dir))

    def test_seven_shift_lineage_no_five_shift_cap_and_ordering(self):
        top_enc = urllib.parse.quote(self.shift_ids[-1], safe="")
        st, payload = self._api("GET", f"/api/sessions/{top_enc}/artifacts?include_prior=1", headers=self.alpha_hdrs)
        self.assertEqual(st, 200, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["session_id"], self.shift_ids[-1])
        self.assertEqual(payload["lineage_count"], 7)
        self.assertFalse(payload["truncated"])

        lineage_shifts = [entry["shift_number"] for entry in payload["lineage"]]
        self.assertEqual(lineage_shifts, [1, 2, 3, 4, 5, 6, 7])

        artifacts = payload["artifacts"]
        seen_shifts = {a["shift_number"] for a in artifacts}
        self.assertEqual(seen_shifts, {1, 2, 3, 4, 5, 6, 7})

        # Confirm shift 1 HTML, Markdown, and PDF are all hydrated (beyond 5-shift cap).
        shift_1_titles = [a["title"] for a in artifacts if a["shift_number"] == 1]
        self.assertTrue(any("Shift 1 Report Card" in t for t in shift_1_titles), shift_1_titles)
        shift_1_types = {a["type"] for a in artifacts if a["shift_number"] == 1}
        self.assertTrue({"html", "markdown", "pdf"}.issubset(shift_1_types), shift_1_types)

        # Confirm shift 4 card + code blocks are also extracted.
        shift_4_types = {a["type"] for a in artifacts if a["shift_number"] == 4}
        self.assertTrue({"html", "card", "code"}.issubset(shift_4_types), shift_4_types)

        # include_prior=0 limits to top shift only.
        st_single, single = self._api("GET", f"/api/sessions/{top_enc}/artifacts?include_prior=0", headers=self.alpha_hdrs)
        self.assertEqual(st_single, 200, single)
        self.assertEqual(single["lineage_count"], 1)
        self.assertEqual({a["shift_number"] for a in single["artifacts"]}, {7})

    def test_cycle_guard_and_safety_cap(self):
        cyc_enc = urllib.parse.quote(self.cycle_2_id, safe="")
        st, payload = self._api("GET", f"/api/sessions/{cyc_enc}/artifacts?include_prior=1", headers=self.alpha_hdrs)
        self.assertEqual(st, 200, payload)
        self.assertEqual(payload["lineage_count"], 2)
        self.assertEqual({e["session_id"] for e in payload["lineage"]}, {self.cycle_1_id, self.cycle_2_id})

        # Unit test: 105-shift chain hits the high 100-shift safety cap cleanly.
        cap_dir = self.root / "cap-runs"
        prev = None
        last = ""
        for i in range(1, 106):
            last = _write_harness_shift(
                cap_dir,
                f"cap-shift-{i}",
                project_id=self.proj_a_id,
                cwd=self.alpha_dir,
                shift_number=i,
                rotated_from=prev,
                archived=(i < 105),
            )
            prev = last
        self._patch(_server, "RUNS_DIR", cap_dir)
        self._clear_runs_cache()
        root_meta = _artifacts_lineage._load_session_meta_only(last, _server)
        shifts, truncated = _artifacts_lineage._walk_shift_lineage(last, root_meta, _server, include_prior=True)
        self.assertEqual(len(shifts), _artifacts_lineage.MAX_LINEAGE_SHIFTS)
        self.assertTrue(truncated)

    def test_safe_file_uri_extraction_rejects_hostile_and_cross_project_paths(self):
        top_enc = urllib.parse.quote(self.shift_ids[-1], safe="")
        st, payload = self._api("GET", f"/api/sessions/{top_enc}/artifacts?include_prior=1", headers=self.alpha_hdrs)
        self.assertEqual(st, 200, payload)
        artifacts = payload["artifacts"]

        blob = json.dumps(artifacts).lower()
        self.assertNotIn("super-secret-value", blob)
        self.assertNotIn("/.env", blob.replace("\\", "/"))
        self.assertNotIn("my-secrets.md", blob)
        self.assertNotIn("outside.md", blob)
        self.assertNotIn("beta-private.md", blob)
        self.assertNotIn("belongs to project b", blob)

        file_paths = [a.get("file_path") for a in artifacts if a.get("file_path")]
        self.assertIn(os.path.realpath(self.alpha_md), [os.path.realpath(p) for p in file_paths])
        self.assertIn(os.path.realpath(self.alpha_pdf), [os.path.realpath(p) for p in file_paths])

    def test_cross_project_fencing_and_auth(self):
        top_enc = urllib.parse.quote(self.shift_ids[-1], safe="")
        mixed_enc = urllib.parse.quote(self.mixed_top_id, safe="")

        # Unauthenticated & invalid bearer -> 401
        st_u, body_u = self._api("GET", f"/api/sessions/{top_enc}/artifacts", headers={})
        self.assertEqual(st_u, 401, body_u)
        st_i, body_i = self._api("GET", "/api/artifacts/saved", headers={"Authorization": "Bearer bad-token"})
        self.assertEqual(st_i, 401, body_i)

        # Project B cannot read Project A lineage
        st_x, body_x = self._api("GET", f"/api/sessions/{top_enc}/artifacts?include_prior=1", headers=self.beta_hdrs)
        self.assertEqual(st_x, 403, body_x)
        self.assertEqual(body_x.get("code"), "cross_project_denied")

        # Project B cannot read mixed lineage whose archived ancestor belongs to Project A
        st_m, body_m = self._api("GET", f"/api/sessions/{mixed_enc}/artifacts?include_prior=1", headers=self.beta_hdrs)
        self.assertEqual(st_m, 403, body_m)
        self.assertEqual(body_m.get("code"), "cross_project_denied")

        # Project B cannot list Project A's saved artifacts
        st_ls, body_ls = self._api("GET", f"/api/artifacts/saved?project_id={self.proj_a_id}", headers=self.beta_hdrs)
        self.assertEqual(st_ls, 403, body_ls)
        self.assertEqual(body_ls.get("code"), "cross_project_denied")

        # Project B cannot save under Project A
        st_ps, body_ps = self._api(
            "POST",
            "/api/artifacts/saved",
            {"artifact_key": "proj_a_key_1", "title": "Spoof", "type": "html", "project_id": self.proj_a_id},
            headers=self.beta_hdrs,
        )
        self.assertEqual(st_ps, 403, body_ps)
        self.assertEqual(body_ps.get("code"), "cross_project_denied")

        # Project A saves a valid artifact; Project B cannot overwrite or delete it.
        st_ok, _ = self._api(
            "POST",
            "/api/artifacts/saved",
            {"artifact_key": "proj_a_owned_1", "title": "Alpha Card", "type": "html", "project_id": self.proj_a_id},
            headers=self.alpha_hdrs,
        )
        self.assertEqual(st_ok, 200)

        st_ow, body_ow = self._api(
            "POST",
            "/api/artifacts/saved",
            {"artifact_key": "proj_a_owned_1", "title": "Hijack", "type": "html", "project_id": self.proj_b_id},
            headers=self.beta_hdrs,
        )
        self.assertEqual(st_ow, 403, body_ow)
        self.assertEqual(body_ow.get("code"), "cross_project_denied")

        st_del, body_del = self._api("DELETE", "/api/artifacts/saved/proj_a_owned_1", headers=self.beta_hdrs)
        self.assertEqual(st_del, 403, body_del)
        self.assertEqual(body_del.get("code"), "cross_project_denied")

        # Project B list does not leak Project A's saved artifact.
        st_bl, body_bl = self._api("GET", "/api/artifacts/saved", headers=self.beta_hdrs)
        self.assertEqual(st_bl, 200, body_bl)
        self.assertEqual(body_bl["saved_keys"], [])

    def test_unified_save_list_unsave_persistence_and_reflection(self):
        top_enc = urllib.parse.quote(self.shift_ids[-1], safe="")
        st, initial = self._api("GET", f"/api/sessions/{top_enc}/artifacts?include_prior=1", headers=self.alpha_hdrs)
        self.assertEqual(st, 200, initial)
        shift_1_card = next(a for a in initial["artifacts"] if a["shift_number"] == 1 and a["type"] == "html")
        art_key = shift_1_card["artifact_key"]
        self.assertFalse(shift_1_card["saved"])

        # Mark an inbox item reviewed first so we verify state co-existence.
        st_rev, _ = self._api(
            "POST",
            f"/api/inbox/outputs/{art_key}/review",
            {"reviewed": True},
            headers=self.human_hdrs,
        )
        self.assertEqual(st_rev, 200)

        # Reject unsafe paths on POST /api/artifacts/saved.
        for bad_path in (
            f"{self.alpha_dir}/../outside/outside.md",
            str(self.alpha_env),
            _file_uri(self.outside_md),
        ):
            st_bad, _ = self._api(
                "POST",
                "/api/artifacts/saved",
                {
                    "artifact_key": "bad_path_key",
                    "title": "Bad Path",
                    "type": "markdown",
                    "session_id": self.shift_ids[0],
                    "project_id": self.proj_a_id,
                    "path": bad_path,
                },
                headers=self.alpha_hdrs,
            )
            self.assertEqual(st_bad, 403, f"expected 403 for {bad_path}, got {st_bad}")

        # Save artifact (created=True).
        st_save, save_res = self._api(
            "POST",
            "/api/artifacts/saved",
            {
                "artifact_key": art_key,
                "title": shift_1_card["title"],
                "type": "html",
                "session_id": shift_1_card["session_id"],
                "project_id": self.proj_a_id,
                "meta": {"shift_number": 1},
            },
            headers=self.alpha_hdrs,
        )
        self.assertEqual(st_save, 200, save_res)
        self.assertTrue(save_res["saved"])
        self.assertTrue(save_res["created"])
        first_saved_at = save_res["artifact"]["saved_at"]

        # Idempotent re-save preserves saved_at and reports created=False.
        st_resave, resave_res = self._api(
            "POST",
            "/api/artifacts/saved",
            {
                "artifact_key": art_key,
                "title": "Shift 1 Report Card Updated",
                "type": "html",
                "session_id": shift_1_card["session_id"],
                "project_id": self.proj_a_id,
            },
            headers=self.alpha_hdrs,
        )
        self.assertEqual(st_resave, 200, resave_res)
        self.assertFalse(resave_res["created"])
        self.assertEqual(resave_res["artifact"]["saved_at"], first_saved_at)

        # Verify durable visual-inbox-state.json has BOTH reviewed and saved_artifacts, no .tmp leftover.
        disk_state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertIn(art_key, disk_state["reviewed"])
        self.assertIn(art_key, disk_state["saved_artifacts"])
        self.assertEqual(list(self.state_file.parent.glob("*.tmp")), [])

        # Clear caches and verify saved: true is reflected in lineage API AND Inbox API.
        _visual_inbox.clear_inbox_cache()
        st_after, after = self._api("GET", f"/api/sessions/{top_enc}/artifacts?include_prior=1", headers=self.alpha_hdrs)
        self.assertEqual(st_after, 200, after)
        reloaded_card = next(a for a in after["artifacts"] if a["artifact_key"] == art_key)
        self.assertTrue(reloaded_card["saved"])
        self.assertIn(art_key, after["saved_keys"])

        st_inb, inbox_payload = self._api("GET", "/api/inbox/outputs?include_all=1", headers=self.human_hdrs)
        self.assertEqual(st_inb, 200, inbox_payload)
        inbox_match = next((it for it in inbox_payload["items"] if it["id"] == art_key), None)
        if inbox_match is not None:
            self.assertTrue(inbox_match["saved"])
            self.assertEqual(inbox_match["artifact_key"], art_key)

        # List endpoint returns saved artifact.
        st_list, list_res = self._api("GET", "/api/artifacts/saved", headers=self.alpha_hdrs)
        self.assertEqual(st_list, 200, list_res)
        self.assertEqual(list_res["saved_keys"], [art_key])
        self.assertEqual(list_res["count"], 1)

        # Delete (unsave) removes it durably.
        st_del, del_res = self._api(
            "DELETE",
            f"/api/artifacts/saved/{urllib.parse.quote(art_key, safe='')}",
            headers=self.alpha_hdrs,
        )
        self.assertEqual(st_del, 200, del_res)
        self.assertTrue(del_res["deleted"])
        self.assertFalse(del_res["saved"])
        self.assertEqual(del_res["saved_keys"], [])

        disk_after = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertIn(art_key, disk_after["reviewed"])  # reviewed untouched!
        self.assertNotIn(art_key, disk_after["saved_artifacts"])

        st_recheck, recheck = self._api("GET", f"/api/sessions/{top_enc}/artifacts?include_prior=1", headers=self.alpha_hdrs)
        self.assertEqual(st_recheck, 200, recheck)
        rechecked_card = next(a for a in recheck["artifacts"] if a["artifact_key"] == art_key)
        self.assertFalse(rechecked_card["saved"])

        # Deleting missing key -> 404.
        st_404, _ = self._api("DELETE", f"/api/artifacts/saved/{art_key}", headers=self.alpha_hdrs)
        self.assertEqual(st_404, 404)

    def test_demo_mode_rejects_saved_mutations(self):
        self._patch(_server, "DEMO_MODE", True)
        st_post, body_post = self._api(
            "POST",
            "/api/artifacts/saved",
            {"artifact_key": "demo_key", "title": "Demo", "type": "html"},
            headers=self.human_hdrs,
        )
        self.assertEqual(st_post, 403, body_post)
        self.assertEqual(body_post.get("code"), "demo_mode")

        st_del, body_del = self._api("DELETE", "/api/artifacts/saved/demo_key", headers=self.human_hdrs)
        self.assertEqual(st_del, 403, body_del)
        self.assertEqual(body_del.get("code"), "demo_mode")


if __name__ == "__main__":
    unittest.main()
