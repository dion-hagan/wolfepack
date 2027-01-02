"""Hermetic tests for the reference example plugins in ``plugins/examples/`` (wp-3qi.16).

Acceptance requirements covered here:

1. **100% contract coverage** — the union of contracts across ``plugins/*``
   and ``plugins/examples/*`` covers every key in ``core-contracts.json``.
2. **Validation** — every example passes ``validate_manifest`` (ok=True) and
   ``preflight_plugin`` (verdict ``READY``).
3. **Export** — every example passes ``plugin_export.export_plugin`` (verdict
   ``PASS``, zero Gate 1/2/3 violations) into a temp dir.
4. **Clean discovery** — every Wave 1-3 surface example is discovered with
   ``errors == []`` when ``plugins/examples/`` is the bundled dir.
5. **Zero live clutter** — default repo discovery never returns an example.
6. **Compiling stubs** — every stub ``.py`` under ``plugins/examples/``
   compiles with ``py_compile``.
"""

from __future__ import annotations

import copy
import json
import pathlib
import py_compile
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import plugin_chat_cards  # noqa: E402
import plugin_companion_cards  # noqa: E402
import plugin_composer_actions  # noqa: E402
import plugin_compute_providers  # noqa: E402
import plugin_contracts as pc  # noqa: E402
import plugin_cockpit_widgets  # noqa: E402
import plugin_export  # noqa: E402
import plugin_guide_extensions  # noqa: E402
import plugin_jobs  # noqa: E402
import plugin_notifiers  # noqa: E402
import plugin_personas  # noqa: E402
import plugin_saved_views  # noqa: E402
import plugin_schedules  # noqa: E402

EXAMPLES_DIR = REPO_ROOT / "plugins" / "examples"
BUNDLED_DIR = REPO_ROOT / "plugins"
TEXT_SUFFIXES = {".json", ".md", ".py", ".html"}

EXPECTED_EXAMPLE_DIRS = {
    "community.wolfepack.chat-cards",
    "community.wolfepack.declarative-schedules",
    "community.wolfepack.async-jobs",
    "community.wolfepack.alert-notifiers",
    "community.wolfepack.saved-views",
    "community.wolfepack.cockpit-widgets",
    "community.wolfepack.composer-actions",
    "community.wolfepack.persona-pack",
    "community.wolfepack.compute-provider",
    "community.wolfepack.guide-extensions",
    "community.wolfepack.companion-cards",
    "community.wolfepack.ui-slots-and-routes",
    "community.wolfepack.browser-workspace",
}

# (discover fn, payload list key, expected plugin id) per Wave 1-3 surface.
DISCOVERY_CASES = [
    (plugin_chat_cards.discover_chat_cards, "cards", "community.wolfepack.chat-cards"),
    (plugin_schedules.discover_plugin_schedules, "schedules", "community.wolfepack.declarative-schedules"),
    (plugin_jobs.discover_plugin_jobs, "jobs", "community.wolfepack.async-jobs"),
    (plugin_notifiers.discover_plugin_notifiers, "notifiers", "community.wolfepack.alert-notifiers"),
    (plugin_saved_views.discover_plugin_saved_views, "views", "community.wolfepack.saved-views"),
    (plugin_cockpit_widgets.discover_cockpit_widgets, "widgets", "community.wolfepack.cockpit-widgets"),
    (plugin_composer_actions.discover_composer_actions, "actions", "community.wolfepack.composer-actions"),
    (plugin_personas.discover_plugin_personas, "personas", "community.wolfepack.persona-pack"),
    (plugin_compute_providers.discover_compute_providers, "providers", "community.wolfepack.compute-provider"),
    (plugin_guide_extensions.discover_guide_extensions, "guideSections", "community.wolfepack.guide-extensions"),
    (plugin_companion_cards.discover_companion_cards, "mobileCards", "community.wolfepack.companion-cards"),
]


def _example_dirs() -> list[pathlib.Path]:
    """Example plugin dirs: direct children of plugins/examples with a plugin.json."""
    return sorted(p for p in EXAMPLES_DIR.iterdir() if p.is_dir() and (p / "plugin.json").is_file())


def _example_manifests() -> list[tuple[pathlib.Path, dict]]:
    out: list[tuple[pathlib.Path, dict]] = []
    for d in _example_dirs():
        raw = (d / "plugin.json").read_bytes()
        out.append((d, json.loads(raw.decode("utf-8"))))
    return out


def _plugin_dirs_under(root: pathlib.Path) -> list[pathlib.Path]:
    """Direct children with a plugin.json — exactly what discovery scans."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and (p / "plugin.json").is_file())


def _example_pids() -> set[str]:
    return {str(m.get("id", "")) for _d, m in _example_manifests()}


class TestExampleInventory(unittest.TestCase):
    def test_thirteen_examples_present_with_matching_ids(self) -> None:
        dirs = _example_dirs()
        self.assertEqual({d.name for d in dirs}, EXPECTED_EXAMPLE_DIRS)
        for d, manifest in _example_manifests():
            self.assertTrue(pc.is_valid_plugin_id(manifest["id"]), manifest["id"])
            self.assertEqual(manifest["id"], d.name, f"folder/id mismatch: {d.name}")

    def test_text_files_utf8_lf_without_bom(self) -> None:
        checked = 0
        for path in sorted(EXAMPLES_DIR.rglob("*")):
            if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
                continue
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM in {path}")
            self.assertNotIn(b"\r", raw, f"CR byte in {path}")
            raw.decode("utf-8")
            checked += 1
        self.assertGreaterEqual(checked, 25)

    def test_stub_python_files_compile(self) -> None:
        # cfile goes to a temp dir so no __pycache__ is left inside plugins/.
        with tempfile.TemporaryDirectory() as tmp:
            cfile_root = pathlib.Path(tmp)
            stubs = sorted(EXAMPLES_DIR.rglob("*.py"))
            self.assertGreaterEqual(len(stubs), 8)
            for i, path in enumerate(stubs):
                py_compile.compile(str(path), cfile=str(cfile_root / f"stub-{i}.pyc"), doraise=True)

    def test_readme_indexes_every_example(self) -> None:
        readme = (EXAMPLES_DIR / "README.md").read_text(encoding="utf-8")
        for name in sorted(EXPECTED_EXAMPLE_DIRS):
            self.assertIn(name, readme)


class TestExampleValidation(unittest.TestCase):
    def test_every_example_validates_and_preflights_ready(self) -> None:
        for d, manifest in _example_manifests():
            res = pc.validate_manifest(manifest)
            self.assertTrue(res["ok"], f"{d.name}: {res['errors']}")
            pf = pc.preflight_plugin(copy.deepcopy(manifest))
            self.assertEqual(pf["verdict"], "READY", f"{d.name}: {pf['reasons']}")
            self.assertFalse(pf["blocksUpdate"], f"{d.name}: {pf['reasons']}")

    def test_subprocess_examples_ship_their_worker_entry(self) -> None:
        for d, manifest in _example_manifests():
            runtime = manifest.get("runtime") or {}
            if runtime.get("kind") != "subprocess_rpc":
                continue
            entry = d / str(runtime.get("entry") or "")
            self.assertTrue(entry.is_file(), f"{d.name}: runtime entry missing")


class TestContractAndSlotCoverage(unittest.TestCase):
    def test_examples_plus_live_plugins_cover_every_registered_contract(self) -> None:
        reg = pc.load_core_contracts()
        registered = set(reg["contracts"])
        union: set[str] = set()
        for root in (BUNDLED_DIR, EXAMPLES_DIR):
            for pdir in _plugin_dirs_under(root):
                manifest = json.loads((pdir / "plugin.json").read_text(encoding="utf-8"))
                union |= set((manifest.get("contracts") or {}).keys())
        self.assertEqual(union - registered, set(), "unknown contract keys declared")
        self.assertEqual(registered - union, set(), "contracts without any example")

    def test_every_registered_ui_slot_is_demonstrated(self) -> None:
        reg = pc.load_core_contracts()
        slots = set(reg["v1UiSlots"])
        claimed: set[str] = set()
        kind_slots: set[str] = set()
        for _d, manifest in _example_manifests():
            contributes = manifest.get("contributes") or {}
            for key in ("uiSlots", "chatCards", "cockpitWidgets", "mobileCards"):
                for entry in contributes.get(key) or []:
                    claimed.add(str(entry.get("slot")))
            for entry in contributes.get("composerActions") or []:
                placement = str(entry.get("placement") or "")
                if placement in ("composer", "both"):
                    claimed.add("composer.action")
                if placement in ("palette", "both"):
                    claimed.add("command.palette")
            if contributes.get("computeProviders"):
                kind_slots.add("compute.provider")
            if contributes.get("guideSections"):
                kind_slots.add("guide.section")
            if contributes.get("onboardingSteps"):
                kind_slots.add("onboarding.steps")
            if contributes.get("trayItems"):
                kind_slots.add("desktop.trayItem")
        demonstrated = claimed | kind_slots
        # inbox.card.<mime> is a wildcard pattern slot; examples claim a concrete mime.
        if "inbox.card.<mime>" in slots:
            self.assertTrue(
                any(s.startswith("inbox.card.") for s in claimed),
                "no example claims an inbox.card.* slot",
            )
            slots.discard("inbox.card.<mime>")
        self.assertEqual(slots - demonstrated, set(), "registered slots without an example")


class TestExampleExport(unittest.TestCase):
    def test_every_example_exports_pass_with_zero_gate_violations(self) -> None:
        for d, manifest in _example_manifests():
            pid = str(manifest["id"])
            with tempfile.TemporaryDirectory() as out:
                report = plugin_export.export_plugin(pid, plugins_dir=EXAMPLES_DIR, output_dir=out)
                self.assertEqual(report["verdict"], "PASS", f"{d.name}: {report}")
                g1 = report["gates"]["gate1_pii_redaction"]
                self.assertEqual(g1["status"], "clean", f"{pid}: {g1['matches']}")
                self.assertEqual(g1["matches"], [], f"{pid}: gate1 matches")
                g2 = report["gates"]["gate2_secret_blocker"]
                self.assertEqual(g2["status"], "pass", f"{pid}: {g2['violations']}")
                g3 = report["gates"]["gate3_zone_audit"]
                self.assertEqual(g3["status"], "pass", f"{pid}: {g3['violations']}")
                bi = report["bundle_integrity"]
                self.assertEqual(bi["status"], "pass", f"{pid}: {bi['violations']}")
                self.assertTrue(report["output"]["written"], pid)
                out_path = pathlib.Path(out)
                self.assertTrue((out_path / pid / "plugin.json").is_file(), pid)
                self.assertTrue((out_path / f"{pid}.zip").is_file(), pid)


class TestExampleDiscoveryClean(unittest.TestCase):
    def test_every_surface_discovers_its_example_without_errors(self) -> None:
        for discover_fn, payload_key, pid in DISCOVERY_CASES:
            with tempfile.TemporaryDirectory() as user:
                payload = discover_fn(bundled_dir=EXAMPLES_DIR, user_dir=user)
            self.assertTrue(payload["ok"], f"{pid}: {payload}")
            self.assertEqual(payload["errors"], [], f"{pid}: discovery errors")
            records = payload[payload_key]
            self.assertTrue(
                any(r.get("pluginId") == pid for r in records),
                f"{pid}: not found in {payload_key}",
            )

    def test_guide_and_companion_examples_surface_both_lists(self) -> None:
        with tempfile.TemporaryDirectory() as user:
            guide = plugin_guide_extensions.discover_guide_extensions(
                bundled_dir=EXAMPLES_DIR, user_dir=user
            )
            companion = plugin_companion_cards.discover_companion_cards(
                bundled_dir=EXAMPLES_DIR, user_dir=user
            )
        guide_pid = "community.wolfepack.guide-extensions"
        companion_pid = "community.wolfepack.companion-cards"
        self.assertTrue(any(r.get("pluginId") == guide_pid for r in guide["guideSections"]))
        self.assertTrue(any(r.get("pluginId") == guide_pid for r in guide["onboardingSteps"]))
        self.assertTrue(any(r.get("pluginId") == companion_pid for r in companion["trayItems"]))
        self.assertTrue(any(r.get("pluginId") == companion_pid for r in companion["mobileCards"]))


class TestZeroLiveClutter(unittest.TestCase):
    """Default repo discovery (bundled_dir=plugins/) must never surface an example."""

    def test_no_discovery_module_returns_example_entries(self) -> None:
        pids = _example_pids()
        self.assertEqual(len(pids), 13)
        for discover_fn, _payload_key, _pid in DISCOVERY_CASES:
            with tempfile.TemporaryDirectory() as user:
                payload = discover_fn(bundled_dir=BUNDLED_DIR, user_dir=user)
            name = discover_fn.__module__
            for key, value in payload.items():
                if not isinstance(value, list) or not value:
                    continue
                if not all(isinstance(r, dict) and "pluginId" in r for r in value):
                    continue
                leaked = {r["pluginId"] for r in value} & pids
                self.assertEqual(leaked, set(), f"{name}: {key} leaked examples")
            for err in payload.get("errors") or []:
                self.assertNotIn("examples", json.dumps(err), f"{name}: error mentions examples dir")


if __name__ == "__main__":
    unittest.main()