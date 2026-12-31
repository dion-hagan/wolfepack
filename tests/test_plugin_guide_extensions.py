"""Hermetic tests for Living Guide, Glossary & Onboarding extension plugins (wp-3qi.15, Wave 3B).

Covers:
1. ``TestGuideExtensionsDiscovery`` -- declarative + subprocess_rpc discovery,
   frozen schema ``wolfeden-plugin-guide-extensions.v1``, inline ``markdown``
   and safe ``.md`` ``entry`` loading, missing/oversized/non-UTF-8/NUL/non-file/
   symlink/traversal/escape refusal, deterministic ``(order, pluginId, id)``
   sorting, user-over-bundled override, duplicate plugin id keeping first,
   ``MANIFEST_TOO_LARGE``, symlinked plugin dir / manifest refusal, crash
   isolation (``RecursionError``, malformed/BOM JSON, ``OSError`` with host path
   redaction, ``PREFLIGHT_NOT_READY``), and the 100-error cap.
2. ``TestHandleGetPluginGuideExtensions`` -- real ephemeral loopback HTTP
   handler verifying exact ``GET /api/plugins/guide-extensions`` returns 200
   with ``Cache-Control: no-store`` and returns ``False`` for unrelated paths.

100% hermetic: uses temp directories and an ephemeral loopback port.
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import plugin_contracts as pc  # noqa: E402
import plugin_guide_extensions as pge  # noqa: E402


def _mk_guide_section(
    section_id: str = "glossary-beads",
    title: str = "Beads Glossary",
    **overrides,
) -> dict:
    section: dict = {
        "id": section_id,
        "title": title,
    }
    if "markdown" not in overrides and "entry" not in overrides:
        section["markdown"] = "# Beads\n\nA unit of tracked work.\n"
    section.update(overrides)
    return section


def _mk_onboarding_step(
    step_id: str = "first-bead",
    title: str = "Open your first bead",
    description: str = "Claim a ready bead from the board.",
    **overrides,
) -> dict:
    step: dict = {
        "id": step_id,
        "title": title,
        "description": description,
    }
    step.update(overrides)
    return step


def _mk_manifest(
    plugin_id: str = "local.guide-demo",
    *,
    runtime_kind: str = "declarative",
    guide_sections: list[dict] | None = None,
    onboarding_steps: list[dict] | None = None,
    **overrides,
) -> dict:
    runtime: dict = {"kind": runtime_kind}
    if runtime_kind == "subprocess_rpc":
        runtime["entry"] = "worker.py"
    contributes: dict = {}
    if guide_sections is not None:
        contributes["guideSections"] = guide_sections
    if onboarding_steps is not None:
        contributes["onboardingSteps"] = onboarding_steps
    manifest: dict = {
        "schema": pc.MANIFEST_SCHEMA,
        "id": plugin_id,
        "name": "Guide Demo",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": {"ui.guide_extensions": "^1.0.0"},
        "runtime": runtime,
        "contributes": contributes,
    }
    manifest.update(overrides)
    return manifest


def _write_plugin(
    root: pathlib.Path,
    dirname: str,
    manifest: dict,
    files: dict[str, bytes | str] | None = None,
) -> pathlib.Path:
    pdir = root / dirname
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "plugin.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    for rel, content in (files or {}).items():
        fp = pdir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            fp.write_bytes(content)
        else:
            fp.write_text(content, encoding="utf-8", newline="\n")
    return pdir


class TestGuideExtensionsDiscovery(unittest.TestCase):
    def test_declarative_and_subprocess_discovery_frozen_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"

            _write_plugin(
                bundled,
                "local.decl-guide",
                _mk_manifest(
                    "local.decl-guide",
                    runtime_kind="declarative",
                    name="Decl Guide",
                    version="1.2.3",
                    guide_sections=[
                        _mk_guide_section(
                            "beads-101",
                            "Beads 101",
                            section="glossary",
                            order=10,
                            summary="Core bead vocabulary.",
                            markdown="# Beads\n\nTracked work items.\n",
                        ),
                    ],
                    onboarding_steps=[
                        _mk_onboarding_step(
                            "step-a",
                            "Claim a bead",
                            "Pick one ready bead.",
                            order=20,
                            actionLabel="Open board",
                            actionHref="/beads",
                        ),
                    ],
                ),
            )
            _write_plugin(
                user,
                "local.rpc-guide",
                _mk_manifest(
                    "local.rpc-guide",
                    runtime_kind="subprocess_rpc",
                    name="RPC Guide",
                    version="2.0.0",
                    guide_sections=[
                        _mk_guide_section(
                            "faq_file",
                            "File FAQ",
                            entry="docs/faq.md",
                        ),
                    ],
                    onboarding_steps=[
                        _mk_onboarding_step(
                            "step_minimal",
                            "Minimal step",
                            "Only required fields set.",
                        ),
                    ],
                ),
                {"docs/faq.md": "# FAQ\n\nUse <tag> safely in docs.\n"},
            )
            # Unrelated plugin without guideSections/onboardingSteps is ignored silently.
            _write_plugin(
                user,
                "local.unrelated",
                {
                    "schema": pc.MANIFEST_SCHEMA,
                    "id": "local.unrelated",
                    "name": "Unrelated",
                    "version": "1.0.0",
                    "origin": "local",
                    "trustTier": "sandboxed_rpc",
                    "contracts": {"ui.guide_extensions": "^1.0.0"},
                    "runtime": {"kind": "declarative"},
                    "contributes": {},
                },
            )

            res = pge.discover_guide_extensions(bundled_dir=bundled, user_dir=user)

        self.assertTrue(res["ok"])
        self.assertEqual(res["schema"], "wolfeden-plugin-guide-extensions.v1")
        self.assertEqual(res["errors"], [])
        self.assertEqual(len(res["guideSections"]), 2)
        self.assertEqual(len(res["onboardingSteps"]), 2)

        self.assertEqual(
            res["guideSections"][0],
            {
                "id": "beads-101",
                "key": "guide:local.decl-guide:beads-101",
                "pluginId": "local.decl-guide",
                "pluginName": "Decl Guide",
                "pluginVersion": "1.2.3",
                "source": "bundled",
                "title": "Beads 101",
                "section": "glossary",
                "order": 10,
                "summary": "Core bead vocabulary.",
                "markdown": "# Beads\n\nTracked work items.\n",
            },
        )
        self.assertEqual(
            res["guideSections"][1],
            {
                "id": "faq_file",
                "key": "guide:local.rpc-guide:faq_file",
                "pluginId": "local.rpc-guide",
                "pluginName": "RPC Guide",
                "pluginVersion": "2.0.0",
                "source": "user",
                "title": "File FAQ",
                "section": "guide",
                "order": 100,
                "summary": "",
                "markdown": "# FAQ\n\nUse <tag> safely in docs.\n",
            },
        )

        self.assertEqual(
            res["onboardingSteps"][0],
            {
                "id": "step-a",
                "key": "onboarding:local.decl-guide:step-a",
                "pluginId": "local.decl-guide",
                "pluginName": "Decl Guide",
                "pluginVersion": "1.2.3",
                "source": "bundled",
                "title": "Claim a bead",
                "description": "Pick one ready bead.",
                "order": 20,
                "actionLabel": "Open board",
                "actionHref": "/beads",
            },
        )
        self.assertEqual(
            res["onboardingSteps"][1],
            {
                "id": "step_minimal",
                "key": "onboarding:local.rpc-guide:step_minimal",
                "pluginId": "local.rpc-guide",
                "pluginName": "RPC Guide",
                "pluginVersion": "2.0.0",
                "source": "user",
                "title": "Minimal step",
                "description": "Only required fields set.",
                "order": 100,
                "actionLabel": "",
                "actionHref": "",
            },
        )

    def test_entry_md_boundary_and_invalid_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            _write_plugin(
                user,
                "local.entry-checks",
                _mk_manifest(
                    "local.entry-checks",
                    guide_sections=[
                        _mk_guide_section("exact-64k", "Exact 64 KiB", entry="docs/exact.md"),
                        _mk_guide_section("too-big", "Too Big", entry="docs/big.md"),
                        _mk_guide_section("missing-md", "Missing", entry="docs/missing.md"),
                        _mk_guide_section("dir-md", "Directory", entry="docs/fake.md"),
                        _mk_guide_section("bad-utf8", "Bad UTF-8", entry="docs/bad.md"),
                        _mk_guide_section("nul-md", "NUL byte", entry="docs/nul.md"),
                        _mk_guide_section(
                            "inline-and-bad-entry",
                            "Both",
                            markdown="# Fallback\n",
                            entry="docs/nope.md",
                        ),
                        _mk_guide_section(
                            "inline-and-good-entry",
                            "Good Override",
                            markdown="# Inline\n",
                            entry="docs/from-file.md",
                        ),
                    ],
                ),
                {
                    "docs/exact.md": b"a" * 65536,
                    "docs/big.md": b"a" * 65537,
                    "docs/bad.md": b"\xff\xfeinvalid",
                    "docs/nul.md": b"hello\x00world",
                    "docs/from-file.md": "# From File\n",
                },
            )
            (user / "local.entry-checks" / "docs" / "fake.md").mkdir(parents=True)

            res = pge.discover_guide_extensions(bundled_dir=base / "bundled", user_dir=user)

        self.assertEqual(
            [s["id"] for s in res["guideSections"]],
            ["exact-64k", "inline-and-good-entry"],
        )
        self.assertEqual(len(res["guideSections"][0]["markdown"]), 65536)
        self.assertEqual(res["guideSections"][1]["markdown"], "# From File\n")

        err_by_prefix = {e["message"].split(":")[0]: e["code"] for e in res["errors"]}
        self.assertEqual(err_by_prefix["too-big"], "GUIDE_SECTION_ENTRY_TOO_LARGE")
        self.assertEqual(err_by_prefix["missing-md"], "GUIDE_SECTION_ENTRY_MISSING")
        self.assertEqual(err_by_prefix["dir-md"], "GUIDE_SECTION_ENTRY_NOT_FILE")
        self.assertEqual(err_by_prefix["bad-utf8"], "GUIDE_SECTION_ENTRY_INVALID")
        self.assertEqual(err_by_prefix["nul-md"], "GUIDE_SECTION_ENTRY_INVALID")
        self.assertEqual(err_by_prefix["inline-and-bad-entry"], "GUIDE_SECTION_ENTRY_MISSING")

    def test_entry_symlink_parent_symlink_and_escape_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            secret = base / "secret.md"
            secret.write_text("# Secret\n", encoding="utf-8")

            pdir = _write_plugin(
                user,
                "local.sym-entry",
                _mk_manifest(
                    "local.sym-entry",
                    guide_sections=[
                        _mk_guide_section("sym-leaf", "Sym Leaf", entry="docs/sym.md"),
                        _mk_guide_section("sym-parent", "Sym Parent", entry="linked/doc.md"),
                        _mk_guide_section("esc-resolve", "Esc Resolve", entry="safe/esc.md"),
                        _mk_guide_section("good-sib", "Good Sibling", markdown="# Alive\n"),
                    ],
                ),
                {
                    "docs/sym.md": "# placeholder\n",
                    "linked/doc.md": "# placeholder\n",
                    "safe/esc.md": "# ok\n",
                },
            )
            leaf_path = pdir / "docs" / "sym.md"
            parent_dir = pdir / "linked"
            esc_path = pdir / "safe" / "esc.md"

            orig_is_symlink = pathlib.Path.is_symlink
            orig_resolve = pathlib.Path.resolve

            def _fake_is_symlink(self_path):
                if self_path in (leaf_path, parent_dir):
                    return True
                return orig_is_symlink(self_path)

            def _fake_resolve(self_path, strict=False):
                if self_path == esc_path:
                    return secret
                return orig_resolve(self_path, strict=strict)

            with (
                mock.patch.object(pathlib.Path, "is_symlink", _fake_is_symlink),
                mock.patch.object(pathlib.Path, "resolve", _fake_resolve),
            ):
                res = pge.discover_guide_extensions(bundled_dir=bundled, user_dir=user)

        self.assertEqual([s["id"] for s in res["guideSections"]], ["good-sib"])
        err_by_prefix = {e["message"].split(":")[0]: e["code"] for e in res["errors"]}
        self.assertEqual(err_by_prefix["sym-leaf"], "GUIDE_SECTION_ENTRY_SYMLINK")
        self.assertEqual(err_by_prefix["sym-parent"], "GUIDE_SECTION_ENTRY_SYMLINK")
        self.assertEqual(err_by_prefix["esc-resolve"], "GUIDE_SECTION_ENTRY_ESCAPE")

    def test_entry_traversal_rejected_by_validator(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            _write_plugin(
                user,
                "local.trav-entry",
                _mk_manifest(
                    "local.trav-entry",
                    guide_sections=[_mk_guide_section("trav", "Traversal", entry="../secret.md")],
                ),
            )
            res = pge.discover_guide_extensions(bundled_dir=base / "bundled", user_dir=user)

        self.assertEqual(res["guideSections"], [])
        self.assertEqual(res["errors"][0]["code"], "INVALID_GUIDE_SECTION_ENTRY")

    def test_deterministic_order_sorting(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                bundled,
                "local.a-first",
                _mk_manifest(
                    "local.a-first",
                    guide_sections=[_mk_guide_section("z-sec", "Z", order=5)],
                    onboarding_steps=[_mk_onboarding_step("z-step", "Z", "d", order=5)],
                ),
            )
            _write_plugin(
                user,
                "local.sort-demo",
                _mk_manifest(
                    "local.sort-demo",
                    guide_sections=[
                        _mk_guide_section("zeta", "Zeta", order=5),
                        _mk_guide_section("alpha", "Alpha", order=5),
                        _mk_guide_section("later", "Later", order=50),
                    ],
                    onboarding_steps=[
                        _mk_onboarding_step("zeta-s", "Zeta", "d", order=5),
                        _mk_onboarding_step("alpha-s", "Alpha", "d", order=5),
                        _mk_onboarding_step("later-s", "Later", "d", order=50),
                    ],
                ),
            )
            res = pge.discover_guide_extensions(bundled_dir=bundled, user_dir=user)

        self.assertEqual(res["errors"], [])
        self.assertEqual(
            [(s["order"], s["pluginId"], s["id"]) for s in res["guideSections"]],
            [
                (5, "local.a-first", "z-sec"),
                (5, "local.sort-demo", "alpha"),
                (5, "local.sort-demo", "zeta"),
                (50, "local.sort-demo", "later"),
            ],
        )
        self.assertEqual(
            [(s["order"], s["pluginId"], s["id"]) for s in res["onboardingSteps"]],
            [
                (5, "local.a-first", "z-step"),
                (5, "local.sort-demo", "alpha-s"),
                (5, "local.sort-demo", "zeta-s"),
                (50, "local.sort-demo", "later-s"),
            ],
        )

    def test_user_overrides_bundled_for_same_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            bundled = base / "bundled"
            user = base / "user"
            _write_plugin(
                bundled,
                "local.same-plugin",
                _mk_manifest(
                    "local.same-plugin",
                    version="1.0.0",
                    guide_sections=[_mk_guide_section("sec-v1", "V1", markdown="# v1\n")],
                    onboarding_steps=[_mk_onboarding_step("step-v1", "Step V1", "v1")],
                ),
            )
            _write_plugin(
                user,
                "local.same-plugin",
                _mk_manifest(
                    "local.same-plugin",
                    version="2.0.0",
                    guide_sections=[_mk_guide_section("sec-v2", "V2", markdown="# v2\n")],
                    onboarding_steps=[_mk_onboarding_step("step-v2", "Step V2", "v2")],
                ),
            )
            res = pge.discover_guide_extensions(bundled_dir=bundled, user_dir=user)

        self.assertEqual(res["errors"], [])
        self.assertEqual(len(res["guideSections"]), 1)
        self.assertEqual(res["guideSections"][0]["id"], "sec-v2")
        self.assertEqual(res["guideSections"][0]["source"], "user")
        self.assertEqual(res["guideSections"][0]["pluginVersion"], "2.0.0")
        self.assertEqual(len(res["onboardingSteps"]), 1)
        self.assertEqual(res["onboardingSteps"][0]["id"], "step-v2")
        self.assertEqual(res["onboardingSteps"][0]["source"], "user")

    def test_duplicate_plugin_id_in_same_root_keeps_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            _write_plugin(
                user,
                "aaa-first",
                _mk_manifest(
                    "local.dup-id",
                    version="1.0.0",
                    guide_sections=[_mk_guide_section("first", "First")],
                ),
            )
            _write_plugin(
                user,
                "zzz-second",
                _mk_manifest(
                    "local.dup-id",
                    version="2.0.0",
                    guide_sections=[_mk_guide_section("second", "Second")],
                ),
            )
            res = pge.discover_guide_extensions(bundled_dir=base / "bundled", user_dir=user)

        self.assertEqual([s["id"] for s in res["guideSections"]], ["first"])
        self.assertEqual([e["code"] for e in res["errors"]], ["DUPLICATE_PLUGIN_ID"])

    def test_symlinked_plugin_dir_and_manifest_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            sym_dir = _write_plugin(
                user,
                "local.sym-dir",
                _mk_manifest(
                    "local.sym-dir",
                    guide_sections=[_mk_guide_section("s1", "S1")],
                ),
            )
            sym_manifest_dir = _write_plugin(
                user,
                "local.sym-manifest",
                _mk_manifest(
                    "local.sym-manifest",
                    guide_sections=[_mk_guide_section("s2", "S2")],
                ),
            )
            sym_manifest = sym_manifest_dir / "plugin.json"

            orig_is_symlink = pathlib.Path.is_symlink

            def _fake_is_symlink(self_path):
                if self_path in (sym_dir, sym_manifest):
                    return True
                return orig_is_symlink(self_path)

            with mock.patch.object(pathlib.Path, "is_symlink", _fake_is_symlink):
                res = pge.discover_guide_extensions(bundled_dir=base / "bundled", user_dir=user)

        self.assertEqual(res["guideSections"], [])
        err_by_id = {e["pluginId"]: e["code"] for e in res["errors"]}
        self.assertEqual(err_by_id["local.sym-dir"], "PLUGIN_SYMLINK_SKIPPED")
        self.assertEqual(err_by_id["local.sym-manifest"], "MANIFEST_SYMLINK_ESCAPE")

    def test_hostile_plugins_manifest_too_large_recursion_redaction_and_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"

            _write_plugin(
                user,
                "local.survivor",
                _mk_manifest(
                    "local.survivor",
                    guide_sections=[_mk_guide_section("alive", "Alive")],
                ),
            )

            huge = user / "local.huge"
            huge.mkdir(parents=True)
            (huge / "plugin.json").write_bytes(b" " * (1_000_000 + 1))

            deep = user / "local.deep-json"
            deep.mkdir(parents=True)
            (deep / "plugin.json").write_text(
                '{"a":' * 6000 + "1" + "}" * 6000, encoding="utf-8"
            )

            bom = user / "local.bom-json"
            bom.mkdir(parents=True)
            (bom / "plugin.json").write_bytes(
                b"\xef\xbb\xbf" + json.dumps(_mk_manifest("local.bom-json")).encode("utf-8")
            )

            _write_plugin(
                user,
                "local.not-ready",
                _mk_manifest(
                    "local.not-ready",
                    guide_sections=[_mk_guide_section("nr", "Not Ready")],
                ),
            )

            read_err_manifest = (
                _write_plugin(
                    user,
                    "local.read-err",
                    _mk_manifest(
                        "local.read-err",
                        guide_sections=[_mk_guide_section("re", "Read Err")],
                    ),
                )
                / "plugin.json"
            )

            orig_open = pathlib.Path.open
            orig_preflight = pc.preflight_plugin

            def _fake_open(self_path, *args, **kwargs):
                if self_path == read_err_manifest:
                    raise OSError(
                        r"Denied C:\Users\SecretOwner\plugins\local.read-err\plugin.json"
                    )
                return orig_open(self_path, *args, **kwargs)

            def _fake_preflight(manifest, *args, **kwargs):
                if manifest.get("id") == "local.not-ready":
                    return {"verdict": "BLOCKED"}
                return orig_preflight(manifest, *args, **kwargs)

            with (
                mock.patch.object(pathlib.Path, "open", _fake_open),
                mock.patch.object(pc, "preflight_plugin", side_effect=_fake_preflight),
            ):
                res = pge.discover_guide_extensions(bundled_dir=base / "bundled", user_dir=user)

        self.assertTrue(res["ok"])
        self.assertEqual([s["pluginId"] for s in res["guideSections"]], ["local.survivor"])
        err_by_id = {e["pluginId"]: e for e in res["errors"]}
        self.assertEqual(err_by_id["local.huge"]["code"], "MANIFEST_TOO_LARGE")
        self.assertEqual(err_by_id["local.deep-json"]["code"], "MANIFEST_PARSE_ERROR")
        self.assertEqual(err_by_id["local.bom-json"]["code"], "MANIFEST_PARSE_ERROR")
        self.assertEqual(err_by_id["local.not-ready"]["code"], "PREFLIGHT_NOT_READY")
        self.assertEqual(err_by_id["local.read-err"]["code"], "MANIFEST_READ_ERROR")
        for err in res["errors"]:
            self.assertNotIn("C:\\", err["message"])
            self.assertNotIn("SecretOwner", err["message"])
            self.assertNotIn(str(user), err["message"])

    def test_error_cap_at_100(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            user = base / "user"
            for i in range(115):
                d = user / f"local.bad-{i:03d}"
                d.mkdir(parents=True)
                (d / "plugin.json").write_text("{not-json", encoding="utf-8")
            res = pge.discover_guide_extensions(bundled_dir=base / "bundled", user_dir=user)
        self.assertEqual(len(res["errors"]), 100)

    def test_default_user_plugins_dir_env_resolution(self):
        with mock.patch.dict(
            os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": "/custom/plugins"}, clear=False
        ):
            self.assertEqual(pge.default_user_plugins_dir(), pathlib.Path("/custom/plugins"))
        env = dict(os.environ)
        env.pop("WOLFEPACK_USER_PLUGINS_DIR", None)
        env["WOLFEPACK_HOME"] = "/custom/wolfepack"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                pge.default_user_plugins_dir(), pathlib.Path("/custom/wolfepack/plugins")
            )


class TestHandleGetPluginGuideExtensions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        base = pathlib.Path(cls._tmp.name)
        cls._bundled = base / "bundled"
        cls._user = base / "user"
        _write_plugin(
            cls._user,
            "local.http-demo",
            _mk_manifest(
                "local.http-demo",
                guide_sections=[
                    _mk_guide_section("hello-guide", "Hello Guide", entry="docs/hello.md"),
                ],
                onboarding_steps=[
                    _mk_onboarding_step("hello-step", "Hello Step", "Get started."),
                ],
            ),
            {"docs/hello.md": "# Hello\n\nWelcome to WolfeDen.\n"},
        )

        class _Handler(http.server.BaseHTTPRequestHandler):
            def _json(self, status, payload, extra_headers=None):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if pge.handle_get_plugin_guide_extensions(self, self.path):
                    return
                self._json(418, {"handled": False})

            def log_message(self, format, *args):  # noqa: A002
                pass

        cls.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls._thread.join(timeout=5)
        cls._tmp.cleanup()

    def _get(self, raw_path: str):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        try:
            conn.request("GET", raw_path)
            resp = conn.getresponse()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, headers, resp.read()
        finally:
            conn.close()

    def test_exact_route_and_unrelated_passthrough(self):
        with (
            mock.patch.dict(os.environ, {"WOLFEPACK_USER_PLUGINS_DIR": str(self._user)}),
            mock.patch.object(pge, "default_bundled_plugins_dir", return_value=self._bundled),
        ):
            status, headers, body = self._get("/api/plugins/guide-extensions")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("cache-control"), "no-store")
            payload = json.loads(body.decode("utf-8"))
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["schema"], "wolfeden-plugin-guide-extensions.v1")
            self.assertEqual(payload["errors"], [])
            self.assertEqual(len(payload["guideSections"]), 1)
            self.assertEqual(
                payload["guideSections"][0]["markdown"], "# Hello\n\nWelcome to WolfeDen.\n"
            )
            self.assertEqual(len(payload["onboardingSteps"]), 1)
            self.assertEqual(payload["onboardingSteps"][0]["id"], "hello-step")

            for other_path in (
                "/api/plugins/guide-extensions/extra",
                "/api/plugins/cockpit-widgets",
                "/api/plugins/themes",
            ):
                with self.subTest(path=other_path):
                    st, _hdrs, b = self._get(other_path)
                    self.assertEqual(st, 418)
                    self.assertEqual(json.loads(b.decode("utf-8")), {"handled": False})


if __name__ == "__main__":
    unittest.main()
