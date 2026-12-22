#!/usr/bin/env python3
"""wp-bl9.3: Pack registered domain-Alpha schema tests (Phase 1 + Phase 2).

Coverage (all hermetic — every test uses its own ``tempfile`` store and the
shared sandbox is activated at import, so nothing ever touches
``~/.claude/`` or ``~/.wolfepack/``):

1. Seat normalization: canonical shape, strict rejections (duplicate handles,
   duplicate thread ids, handleless seats, non-object entries, invalid roles,
   invalid domains, the seat cap) and safe permissive skipping.
2. Legacy single-Alpha Packs: derive the effective registered seat on read
   with zero migration.
3. Mirror invariants: ``lead_alpha_handle``/``lead_thread_id`` exactly follow
   the default seat at Pack level; project level follows the primary Pack.
4. Atomic legacy-setter translation for registered seats:
   ``set_project_lead_seat``, top-level ``update_project`` patches and
   ``update_project_pack`` payloads.
5. Thread-attribution hygiene: every registered seat thread maps to its
   project (``thread_projects``) and Pack (``thread_packs``) through
   create/add/update/setter paths, ``merge_projects`` folds and Den Lead
   promotion.
6. Deterministic default resolution and the reusable enumeration helpers
   (``list_pack_domain_alphas``, ``resolve_pack_default_domain_alpha``,
   ``list_project_domain_alphas``, ``resolve_default_domain_alpha``).
7. No privilege paths: seat fields are registration metadata — junk keys are
   dropped, in-repo overrides cannot register seats, and seat-level stack
   declarations never escalate a Pack's or project's stack.
8. Phase 2 — seat label schema (CEO clarification): ``label_affinity`` is
   canonical and ``labels`` the compatible alias; canonical wins when both
   are supplied; the normalized output exposes both keys as distinct lists.
9. Phase 2 — read-only nested ``model_stack_id`` on roster edits (both
   ``update_project_pack`` and whole-``packs`` rewrites): registered seats
   keep their stored stack (omission inherits it, an equal value is a no-op
   echo), new seats inherit the Pack stack, and a differing value raises
   atomically; Den Lead payloads whitelist roster fields out; registration
   paths keep their declared-stack semantics.
10. Phase 2 — roster-only PATCH default invariants and authority bounds:
    the default resolves to a registered handle (an explicit ``null``
    re-resolves deterministically), removing the default seat without a
    replacement is rejected, teardown returns a legacy Pack, and seat
    role/thread bindings never manufacture Alpha authority.
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import projects as _projects  # noqa: E402


def _write_text(path: pathlib.Path, text: str) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _read_json(path: pathlib.Path) -> dict:
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


class _DomainAlphaBase(unittest.TestCase):
    """Tempfile-backed store helpers; every call passes explicit paths."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.repo = self.root / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _load(self):
        return _projects.load_projects_state(path=self.index_path, projects_dir=self.pdir)

    def _create_project(self, **payload):
        payload.setdefault("name", "AcmeApp")
        payload.setdefault("slug", "acme-app")
        payload.setdefault("root_cwd", str(self.repo))
        payload.setdefault("model_stack_id", "claude")
        proj, _state = _projects.create_project(
            payload, path=self.index_path, projects_dir=self.pdir
        )
        return proj

    def _create_seated_project(self):
        """A project whose primary Pack registers two domain-Alpha seats."""
        return self._create_project(
            lead_alpha_handle="sara",
            lead_thread_id="t_sara",
            packs=[
                {
                    "name": "Claude",
                    "slug": "claude",
                    "model_stack_id": "claude",
                    "domain_alphas": [
                        {
                            "handle": "Sara",
                            "domain": "Web",
                            "labels": ["frontend"],
                            "thread_id": "t_sara",
                            "role": "alpha",
                        },
                        {
                            "handle": "torin",
                            "thread_id": "t_torin",
                            "model_stack_id": "neon",
                            "role": "beta",
                        },
                    ],
                }
            ],
        )


# ---------------------------------------------------------------------------
# 1. Seat normalization (pure functions — no disk)
# ---------------------------------------------------------------------------


class TestSeatNormalization(unittest.TestCase):
    def test_canonical_seat_shape_and_stack_fallback(self):
        seats = _projects._normalize_domain_alpha_list(
            [
                {
                    "handle": "Sara",
                    "domain": "Web Frontend",
                    "labels": ["frontend", "api"],
                    "thread_id": " t_sara ",
                    "role": " alpha ",
                }
            ],
            fallback_stack_id="claude",
        )
        self.assertEqual(len(seats), 1)
        seat = seats[0]
        self.assertEqual(
            set(seat),
            {
                "handle",
                "domain",
                "label_affinity",
                "labels",
                "thread_id",
                "model_stack_id",
                "role",
            },
        )
        self.assertEqual(seat["handle"], "sara")
        self.assertEqual(seat["domain"], "web-frontend")
        self.assertEqual(seat["labels"], ["frontend", "api"])
        self.assertEqual(seat["label_affinity"], ["frontend", "api"])
        self.assertEqual(seat["thread_id"], "t_sara")
        self.assertEqual(seat["role"], "alpha")
        self.assertEqual(seat["model_stack_id"], "claude")  # Pack stack fallback

    def test_seat_keeps_its_own_stack(self):
        seats = _projects._normalize_domain_alpha_list(
            [{"handle": "torin", "model_stack_id": "neon"}], fallback_stack_id="claude"
        )
        self.assertEqual(seats[0]["model_stack_id"], "neon")

    def test_lenient_read_skips_junk_and_dedupes(self):
        raw = [
            "junk",
            {"domain": "web"},  # no handle
            {"handle": "sara", "thread_id": "t1"},
            {"handle": "SARA"},  # duplicate handle
            {"handle": "vela", "thread_id": "t1"},  # duplicate thread id
            {"handle": "pup1", "role": "supreme-overlord"},  # unknown role
        ]
        seats = _projects._normalize_domain_alpha_list(raw, strict=False)
        self.assertEqual([s["handle"] for s in seats], ["sara", "pup1"])
        self.assertEqual(seats[0]["thread_id"], "t1")
        self.assertEqual(seats[1]["role"], "alpha")  # unknown role coerced

    def test_strict_rejects_bad_entries(self):
        bad = {
            "duplicate handle": [{"handle": "sara"}, {"handle": "SARA"}],
            "duplicate thread id": [
                {"handle": "sara", "thread_id": "t1"},
                {"handle": "torin", "thread_id": "t1"},
            ],
            "handleless seat": [{"domain": "web"}],
            "non-object entry": ["sara"],
            "null entry": [None],
            "invalid role": [{"handle": "sara", "role": "wizard"}],
            "invalid domain": [{"handle": "sara", "domain": "###"}],
        }
        for label, raw in bad.items():
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    _projects._normalize_domain_alpha_list(raw, strict=True)

    def test_non_list_rejected_strict_skipped_lenient(self):
        with self.assertRaises(ValueError):
            _projects._normalize_domain_alpha_list({"handle": "sara"}, strict=True)
        self.assertEqual(_projects._normalize_domain_alpha_list({"handle": "sara"}), [])
        self.assertEqual(_projects._normalize_domain_alpha_list(None), [])

    def test_seat_cap(self):
        many = [
            {"handle": f"alpha{i}"}
            for i in range(_projects.MAX_DOMAIN_ALPHAS_PER_PACK + 1)
        ]
        with self.assertRaises(ValueError):
            _projects._normalize_domain_alpha_list(many, strict=True)
        lenient = _projects._normalize_domain_alpha_list(many, strict=False)
        self.assertEqual(len(lenient), _projects.MAX_DOMAIN_ALPHAS_PER_PACK)

    def test_junk_keys_never_survive_normalization(self):
        # Seat fields are registration metadata: untrusted extra keys
        # (privilege-looking ones) are dropped, never carried into the record.
        seats = _projects._normalize_domain_alpha_list(
            [{"handle": "sara", "admin": True, "permissions": ["*"], "tier": "den_lead"}],
            strict=False,
        )
        self.assertEqual(
            set(seats[0]),
            {
                "handle",
                "domain",
                "label_affinity",
                "labels",
                "thread_id",
                "model_stack_id",
                "role",
            },
        )


# ---------------------------------------------------------------------------
# 2. Deterministic default resolution rules
# ---------------------------------------------------------------------------


class TestDefaultResolution(unittest.TestCase):
    def test_resolution_rules(self):
        seats = [
            {"handle": "sara", "thread_id": "t1"},
            {"handle": "torin", "thread_id": "t2"},
        ]
        resolve = _projects._resolve_pack_default_seat_handle
        # 1. The declared default wins.
        self.assertEqual(resolve("torin", "sara", seats), "torin")
        # 2. The legacy lead mirror picks the default when none is declared.
        self.assertEqual(resolve(None, "torin", seats), "torin")
        self.assertEqual(resolve("@Sara", None, seats), "sara")
        # 3. Otherwise the first seat in registration order.
        self.assertEqual(resolve(None, None, seats), "sara")
        # Unresolvable references never poison resolution.
        self.assertEqual(resolve("ghost", "ghost2", seats), "sara")
        # Empty seats -> "" (the caller keeps the legacy lead fields).
        self.assertEqual(resolve("sara", "sara", []), "")


# ---------------------------------------------------------------------------
# 3. Legacy derivation (zero migration)
# ---------------------------------------------------------------------------


class TestLegacyDerivation(unittest.TestCase):
    def test_legacy_pack_derives_effective_seat(self):
        pack = {
            "lead_alpha_handle": "wolfe",
            "lead_thread_id": "t_wolfe",
            "model_stack_id": "claude",
            "domain_alphas": [],
            "default_alpha": None,
        }
        seats = _projects.list_pack_domain_alphas(pack)
        self.assertEqual(len(seats), 1)
        seat = seats[0]
        self.assertEqual(seat["handle"], "wolfe")
        self.assertEqual(seat["thread_id"], "t_wolfe")
        self.assertEqual(seat["domain"], "")
        self.assertEqual(seat["role"], "alpha")
        self.assertEqual(seat["model_stack_id"], "claude")
        self.assertTrue(seat["is_default"])
        default = _projects.resolve_pack_default_domain_alpha(pack)
        self.assertEqual(default["handle"], "wolfe")
        self.assertTrue(default["is_default"])

    def test_derived_seat_does_not_mutate_pack(self):
        pack = {"lead_alpha_handle": "wolfe", "lead_thread_id": "t_wolfe"}
        seats = _projects.list_pack_domain_alphas(pack)
        seats[0]["handle"] = "hacked"
        self.assertEqual(pack["lead_alpha_handle"], "wolfe")
        self.assertNotIn("domain_alphas", pack)

    def test_pack_without_seats_or_lead_is_empty(self):
        self.assertEqual(_projects.list_pack_domain_alphas({"domain_alphas": []}), [])
        self.assertEqual(_projects.list_pack_domain_alphas({}), [])
        self.assertIsNone(_projects.resolve_pack_default_domain_alpha({"domain_alphas": []}))

    def test_thread_only_legacy_pack_still_derives(self):
        pack = {"lead_thread_id": "t_wolfe"}
        seats = _projects.list_pack_domain_alphas(pack)
        self.assertEqual(len(seats), 1)
        self.assertEqual(seats[0]["handle"], "")
        self.assertEqual(seats[0]["thread_id"], "t_wolfe")

    def test_non_dict_inputs_are_safe(self):
        self.assertEqual(_projects.list_pack_domain_alphas(None), [])
        self.assertEqual(_projects.list_pack_domain_alphas("sara"), [])
        self.assertEqual(_projects.list_project_domain_alphas(None), [])
        self.assertIsNone(_projects.resolve_default_domain_alpha("proj"))


# ---------------------------------------------------------------------------
# 4. Store roundtrip, mirrors and strict/permissive writes
# ---------------------------------------------------------------------------


class TestRegisteredSeatStore(_DomainAlphaBase):
    def test_create_and_reload_roundtrip(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        self.assertEqual([s["handle"] for s in pack["domain_alphas"]], ["sara", "torin"])
        self.assertEqual(pack["default_alpha"], "sara")
        # Exact mirrors of the default seat.
        self.assertEqual(pack["lead_alpha_handle"], "sara")
        self.assertEqual(pack["lead_thread_id"], "t_sara")
        # Seat-level fields normalized; the Pack stack is only a fallback.
        sara, torin = pack["domain_alphas"]
        self.assertEqual(sara["domain"], "web")
        self.assertEqual(sara["labels"], ["frontend"])
        self.assertEqual(sara["model_stack_id"], "claude")
        self.assertEqual(torin["model_stack_id"], "neon")
        self.assertEqual(torin["role"], "beta")
        self.assertEqual(torin["domain"], "")
        # Project-level mirrors follow the primary Pack.
        self.assertEqual(proj["lead_alpha_handle"], "sara")
        self.assertEqual(proj["lead_thread_id"], "t_sara")

        reloaded = self._load()
        proj2 = next(p for p in reloaded["projects"] if p["id"] == proj["id"])
        pack2 = _projects.get_primary_pack(proj2)
        self.assertEqual(pack2["domain_alphas"], pack["domain_alphas"])
        self.assertEqual(pack2["default_alpha"], "sara")
        self.assertEqual(pack2["lead_alpha_handle"], "sara")
        self.assertEqual(pack2["lead_thread_id"], "t_sara")

    def test_legacy_index_loads_without_migration(self):
        index = {
            "projects": [
                {
                    "id": "proj_legacy",
                    "name": "LegacyApp",
                    "slug": "legacy-app",
                    "root_cwd": str(self.repo),
                    "lead_alpha_handle": "wolfe",
                    "lead_thread_id": "t_wolfe",
                }
            ],
            "thread_projects": {"t_wolfe": "proj_legacy"},
        }
        _write_text(self.index_path, json.dumps(index, indent=2) + "\n")
        state = self._load()
        proj = next(p for p in state["projects"] if p["id"] == "proj_legacy")
        pack = _projects.get_primary_pack(proj)
        # Zero migration artifacts: no seats were materialized.
        self.assertEqual(pack["domain_alphas"], [])
        self.assertIsNone(pack["default_alpha"])
        # The lead fields stay the source of truth and keep working.
        self.assertEqual(pack["lead_alpha_handle"], "wolfe")
        self.assertEqual(pack["lead_thread_id"], "t_wolfe")
        # The effective-seat enumeration derives the single legacy seat.
        seats = _projects.list_pack_domain_alphas(pack)
        self.assertEqual([s["handle"] for s in seats], ["wolfe"])
        self.assertTrue(seats[0]["is_default"])
        self.assertEqual(_projects.resolve_default_domain_alpha(proj)["thread_id"], "t_wolfe")

    def test_strict_write_rejects_invalid_seat_payloads(self):
        proj = self._create_project(lead_alpha_handle="sara", lead_thread_id="t_sara")
        bad = {
            "duplicate handles": [{"handle": "sara"}, {"handle": "SARA"}],
            "duplicate thread ids": [
                {"handle": "sara", "thread_id": "tx1"},
                {"handle": "torin", "thread_id": "tx1"},
            ],
            "handleless seat": [{"domain": "web"}],
            "non-object seat": ["sara"],
            "non-list seats": {"handle": "sara"},
            "invalid role": [{"handle": "sara", "role": "wizard"}],
            "too many seats": [
                {"handle": f"alpha{i}"}
                for i in range(_projects.MAX_DOMAIN_ALPHAS_PER_PACK + 1)
            ],
            "invalid default reference": [{"handle": "sara"}],
        }
        for i, (label, seats) in enumerate(bad.items()):
            with self.subTest(label=label):
                payload = {
                    "name": f"Pack{i}",
                    "slug": f"pack-{i}",
                    "domain_alphas": seats,
                }
                if label == "invalid default reference":
                    payload["default_alpha"] = "ghost"
                with self.assertRaises(ValueError):
                    _projects.add_project_pack(
                        proj["id"],
                        payload,
                        path=self.index_path,
                        projects_dir=self.pdir,
                    )
        # Nothing persisted: the project still has only its synthesized Pack.
        state = self._load()
        proj2 = next(p for p in state["projects"] if p["id"] == proj["id"])
        self.assertEqual(len(proj2["packs"]), 1)

    def test_default_alpha_must_reference_registered_seat(self):
        proj = self._create_project(lead_alpha_handle="sara", lead_thread_id="t_sara")
        with self.assertRaises(ValueError):
            _projects.add_project_pack(
                proj["id"],
                {
                    "name": "Ghost",
                    "slug": "ghost",
                    "domain_alphas": [{"handle": "sara"}],
                    "default_alpha": "ghost",
                },
                path=self.index_path,
                projects_dir=self.pdir,
            )
        pack, proj2, state = _projects.add_project_pack(
            proj["id"],
            {
                "name": "Seated",
                "slug": "seated",
                "domain_alphas": [
                    {"handle": "sara", "thread_id": "tx1"},
                    {"handle": "torin", "thread_id": "tx2"},
                ],
                "default_alpha": "torin",
            },
            path=self.index_path,
            projects_dir=self.pdir,
        )
        self.assertEqual(pack["default_alpha"], "torin")
        self.assertEqual(pack["lead_alpha_handle"], "torin")
        self.assertEqual(pack["lead_thread_id"], "tx2")
        # The project mirror still follows the *primary* Pack (unchanged).
        self.assertEqual(proj2["lead_alpha_handle"], "sara")
        # Both seat threads are attributed.
        self.assertEqual(state["thread_projects"]["tx1"], proj["id"])
        self.assertEqual(state["thread_projects"]["tx2"], proj["id"])
        self.assertEqual(proj2["thread_packs"]["tx1"], pack["id"])
        self.assertEqual(proj2["thread_packs"]["tx2"], pack["id"])

    def test_permissive_load_repairs_corrupt_seat_data(self):
        index = {
            "projects": [
                {
                    "id": "proj_junk",
                    "name": "JunkApp",
                    "slug": "junk-app",
                    "root_cwd": str(self.repo),
                    "lead_alpha_handle": "torin",
                    "lead_thread_id": "t_torin",
                    "packs": [
                        {
                            "name": "Seated",
                            "slug": "seated",
                            "model_stack_id": "claude",
                            # Legacy pack records carry their own lead mirror;
                            # seat resolution reads it as the tie-breaker.
                            "lead_alpha_handle": "torin",
                            "lead_thread_id": "t_torin",
                            "domain_alphas": [
                                {"handle": "sara", "thread_id": "t_sara"},
                                {"handle": "SARA", "thread_id": "t_dup"},  # dup handle
                                {"handle": "torin", "thread_id": "t_torin"},
                                {"handle": "vela", "thread_id": "t_sara"},  # dup thread
                                "junk",
                                {"domain": "ghost"},
                                {"handle": "pup1", "role": "wizard"},
                            ],
                            "default_alpha": "ghost-default",
                        }
                    ],
                }
            ],
            "thread_projects": {},
        }
        _write_text(self.index_path, json.dumps(index, indent=2) + "\n")
        state = self._load()
        proj = next(p for p in state["projects"] if p["id"] == "proj_junk")
        pack = _projects.get_primary_pack(proj)
        seats = pack["domain_alphas"]
        # Junk skipped, duplicates dropped, valid seats kept in order.
        self.assertEqual([s["handle"] for s in seats], ["sara", "torin", "pup1"])
        self.assertEqual(seats[2]["role"], "alpha")
        # The invalid default reference falls back deterministically: the lead
        # mirror ("torin") names a seat, so torin becomes the default.
        self.assertEqual(pack["default_alpha"], "torin")
        self.assertEqual(pack["lead_alpha_handle"], "torin")
        self.assertEqual(pack["lead_thread_id"], "t_torin")

    def test_top_level_payload_cannot_inject_pack_schema_fields(self):
        proj = self._create_seated_project()
        updated, _state = _projects.update_project(
            proj["id"],
            {"domain_alphas": [{"handle": "ghost"}], "default_alpha": "ghost"},
            path=self.index_path,
            projects_dir=self.pdir,
        )
        # Seats live on Packs only; a top-level payload cannot create them.
        self.assertNotIn("domain_alphas", updated)
        self.assertNotIn("default_alpha", updated)
        pack = _projects.get_primary_pack(updated)
        self.assertEqual([s["handle"] for s in pack["domain_alphas"]], ["sara", "torin"])


# ---------------------------------------------------------------------------
# 5. Legacy setter translation (atomic)
# ---------------------------------------------------------------------------


class TestLegacySetterTranslation(_DomainAlphaBase):
    def test_set_project_lead_seat_switches_default_atomically(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        updated, state = _projects.set_project_lead_seat(
            pid,
            lead_alpha_handle="torin",
            lead_thread_id="t_torin_v2",
            path=self.index_path,
            projects_dir=self.pdir,
        )
        pack = _projects.get_primary_pack(updated)
        self.assertEqual(pack["default_alpha"], "torin")
        self.assertEqual(pack["lead_alpha_handle"], "torin")
        self.assertEqual(pack["lead_thread_id"], "t_torin_v2")
        # The other seat is untouched.
        sara = next(s for s in pack["domain_alphas"] if s["handle"] == "sara")
        self.assertEqual(sara["thread_id"], "t_sara")
        # Project mirrors follow the primary Pack.
        self.assertEqual(updated["lead_alpha_handle"], "torin")
        self.assertEqual(updated["lead_thread_id"], "t_torin_v2")
        # Thread attribution stays current.
        self.assertEqual(state["thread_projects"]["t_torin_v2"], pid)
        self.assertEqual(updated["thread_packs"]["t_torin_v2"], pack["id"])
        # ...and survives a reload.
        reloaded = self._load()
        pack2 = _projects.get_primary_pack(
            next(p for p in reloaded["projects"] if p["id"] == pid)
        )
        self.assertEqual(pack2["default_alpha"], "torin")
        self.assertEqual(pack2["lead_thread_id"], "t_torin_v2")

    def test_set_project_lead_seat_registers_new_seat(self):
        proj = self._create_seated_project()
        updated, state = _projects.set_project_lead_seat(
            proj["id"],
            lead_alpha_handle="vela",
            lead_thread_id="t_vela",
            path=self.index_path,
            projects_dir=self.pdir,
        )
        pack = _projects.get_primary_pack(updated)
        vela = next(s for s in pack["domain_alphas"] if s["handle"] == "vela")
        self.assertEqual(vela["thread_id"], "t_vela")
        self.assertEqual(vela["model_stack_id"], "claude")  # inherits the Pack stack
        self.assertEqual(vela["role"], "alpha")
        self.assertEqual(vela["domain"], "")
        self.assertEqual(pack["default_alpha"], "vela")
        self.assertEqual(updated["lead_alpha_handle"], "vela")
        self.assertEqual(updated["lead_thread_id"], "t_vela")
        self.assertEqual(state["thread_projects"]["t_vela"], proj["id"])
        self.assertEqual(updated["thread_packs"]["t_vela"], pack["id"])

    def test_set_project_lead_seat_rejects_thread_clash_and_persists_nothing(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        with self.assertRaises(ValueError):
            _projects.set_project_lead_seat(
                pid,
                lead_alpha_handle="torin",
                lead_thread_id="t_sara",
                path=self.index_path,
                projects_dir=self.pdir,
            )
        state = self._load()
        pack = _projects.get_primary_pack(
            next(p for p in state["projects"] if p["id"] == pid)
        )
        # Atomic: the default and every seat binding are unchanged on disk.
        self.assertEqual(pack["default_alpha"], "sara")
        self.assertEqual(pack["lead_alpha_handle"], "sara")
        self.assertEqual(pack["lead_thread_id"], "t_sara")
        torin = next(s for s in pack["domain_alphas"] if s["handle"] == "torin")
        self.assertEqual(torin["thread_id"], "t_torin")

    def test_set_project_lead_seat_clear_thread_unbinds_default_only(self):
        proj = self._create_seated_project()
        updated, _state = _projects.set_project_lead_seat(
            proj["id"],
            lead_thread_id="",
            path=self.index_path,
            projects_dir=self.pdir,
        )
        pack = _projects.get_primary_pack(updated)
        sara = next(s for s in pack["domain_alphas"] if s["handle"] == "sara")
        self.assertIsNone(sara["thread_id"])
        self.assertIsNone(pack["lead_thread_id"])
        self.assertEqual(pack["default_alpha"], "sara")  # identity intact
        torin = next(s for s in pack["domain_alphas"] if s["handle"] == "torin")
        self.assertEqual(torin["thread_id"], "t_torin")  # other seat untouched

    def test_set_project_lead_seat_cannot_clear_handle_on_seated_pack(self):
        proj = self._create_seated_project()
        for value in ("", None):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    _projects.set_project_lead_seat(
                        proj["id"],
                        lead_alpha_handle=value,
                        path=self.index_path,
                        projects_dir=self.pdir,
                    )

    def test_legacy_pack_setter_path_unchanged(self):
        # Seatless Packs keep the exact legacy behaviour (direct mirror writes).
        proj = self._create_project(lead_alpha_handle="sara", lead_thread_id="t_sara")
        updated, state = _projects.set_project_lead_seat(
            proj["id"],
            lead_alpha_handle="wolfe",
            lead_thread_id="t_wolfe",
            path=self.index_path,
            projects_dir=self.pdir,
        )
        pack = _projects.get_primary_pack(updated)
        self.assertEqual(pack["lead_alpha_handle"], "wolfe")
        self.assertEqual(pack["lead_thread_id"], "t_wolfe")
        self.assertEqual(pack["domain_alphas"], [])
        self.assertIsNone(pack["default_alpha"])
        self.assertEqual(updated["lead_alpha_handle"], "wolfe")
        self.assertEqual(state["thread_projects"]["t_wolfe"], proj["id"])
        seats = _projects.list_pack_domain_alphas(pack)
        self.assertEqual([s["handle"] for s in seats], ["wolfe"])

    def test_update_project_top_level_lead_write_translates(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        updated, state = _projects.update_project(
            pid,
            {"lead_alpha_handle": "torin"},
            path=self.index_path,
            projects_dir=self.pdir,
        )
        pack = _projects.get_primary_pack(updated)
        self.assertEqual(pack["default_alpha"], "torin")
        self.assertEqual(pack["lead_alpha_handle"], "torin")
        self.assertEqual(pack["lead_thread_id"], "t_torin")  # torin's existing thread
        # Project-level mirrors follow the primary Pack.
        self.assertEqual(updated["lead_alpha_handle"], "torin")
        self.assertEqual(updated["lead_thread_id"], "t_torin")
        sara = next(s for s in pack["domain_alphas"] if s["handle"] == "sara")
        self.assertEqual(sara["thread_id"], "t_sara")
        self.assertEqual(state["thread_projects"]["t_torin"], pid)

    def test_update_project_top_level_thread_clear_translates(self):
        proj = self._create_seated_project()
        updated, _state = _projects.update_project(
            proj["id"],
            {"lead_thread_id": None},
            path=self.index_path,
            projects_dir=self.pdir,
        )
        pack = _projects.get_primary_pack(updated)
        sara = next(s for s in pack["domain_alphas"] if s["handle"] == "sara")
        self.assertIsNone(sara["thread_id"])
        self.assertIsNone(updated["lead_thread_id"])
        torin = next(s for s in pack["domain_alphas"] if s["handle"] == "torin")
        self.assertEqual(torin["thread_id"], "t_torin")

    def test_update_project_pack_canonical_seat_edit(self):
        proj = self._create_project(lead_alpha_handle="sara", lead_thread_id="t_sara")
        pack, _proj2, _state1 = _projects.add_project_pack(
            proj["id"],
            {
                "name": "Seated",
                "slug": "seated",
                "domain_alphas": [
                    {"handle": "sara", "thread_id": "tx1"},
                    {"handle": "torin", "thread_id": "tx2"},
                ],
            },
            path=self.index_path,
            projects_dir=self.pdir,
        )
        self.assertEqual(pack["default_alpha"], "sara")  # first seat, none declared
        updated_pack, updated_proj, state2 = _projects.update_project_pack(
            proj["id"],
            pack["id"],
            {
                "domain_alphas": [{"handle": "vela", "thread_id": "tx3", "role": "pup"}],
                "default_alpha": "vela",
            },
            path=self.index_path,
            projects_dir=self.pdir,
        )
        self.assertEqual([s["handle"] for s in updated_pack["domain_alphas"]], ["vela"])
        self.assertEqual(updated_pack["default_alpha"], "vela")
        self.assertEqual(updated_pack["lead_alpha_handle"], "vela")
        self.assertEqual(updated_pack["lead_thread_id"], "tx3")
        self.assertEqual(updated_pack["domain_alphas"][0]["role"], "pup")
        self.assertEqual(state2["thread_projects"]["tx3"], proj["id"])
        self.assertEqual(updated_proj["thread_packs"]["tx3"], updated_pack["id"])

    def test_update_project_pack_legacy_lead_write_switches_default(self):
        proj = self._create_project()
        pack, _p2, _s1 = _projects.add_project_pack(
            proj["id"],
            {
                "name": "Seated",
                "slug": "seated",
                "domain_alphas": [
                    {"handle": "sara", "thread_id": "tx1"},
                    {"handle": "torin", "thread_id": "tx2"},
                ],
                "default_alpha": "sara",
            },
            path=self.index_path,
            projects_dir=self.pdir,
        )
        updated_pack, _p3, _s2 = _projects.update_project_pack(
            proj["id"],
            pack["id"],
            {"lead_alpha_handle": "torin"},
            path=self.index_path,
            projects_dir=self.pdir,
        )
        self.assertEqual(updated_pack["default_alpha"], "torin")
        self.assertEqual(updated_pack["lead_alpha_handle"], "torin")
        self.assertEqual(updated_pack["lead_thread_id"], "tx2")
        sara = next(s for s in updated_pack["domain_alphas"] if s["handle"] == "sara")
        self.assertEqual(sara["thread_id"], "tx1")

    def test_update_project_pack_legacy_thread_write_rejects_clash(self):
        proj = self._create_project()
        pack, _p2, _s1 = _projects.add_project_pack(
            proj["id"],
            {
                "name": "Seated",
                "slug": "seated",
                "domain_alphas": [
                    {"handle": "sara", "thread_id": "tx1"},
                    {"handle": "torin", "thread_id": "tx2"},
                ],
                "default_alpha": "sara",
            },
            path=self.index_path,
            projects_dir=self.pdir,
        )
        with self.assertRaises(ValueError):
            _projects.update_project_pack(
                proj["id"],
                pack["id"],
                {"lead_thread_id": "tx2"},
                path=self.index_path,
                projects_dir=self.pdir,
            )
        # Atomic: nothing changed on disk.
        state = self._load()
        p2 = next(x for x in state["projects"] if x["id"] == proj["id"])
        pk = _projects.get_project_pack(p2, pack["id"])
        self.assertEqual(pk["default_alpha"], "sara")
        self.assertEqual(pk["lead_thread_id"], "tx1")


# ---------------------------------------------------------------------------
# 6. Thread attribution hygiene, cascade rename, merge & Den Lead
# ---------------------------------------------------------------------------


class TestThreadAttributionHygiene(_DomainAlphaBase):
    def test_seat_threads_mapped_on_create_add_and_setter(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        pack = _projects.get_primary_pack(proj)
        state = self._load()
        # create_project: every seat thread is attributed.
        for seat in pack["domain_alphas"]:
            self.assertEqual(state["thread_projects"][seat["thread_id"]], pid)
            self.assertEqual(proj["thread_packs"][seat["thread_id"]], pack["id"])
        # add_project_pack: the new Pack's seats are attributed too.
        pack2, proj2, state2 = _projects.add_project_pack(
            pid,
            {
                "name": "Neon",
                "slug": "neon",
                "model_stack_id": "neon",
                "domain_alphas": [{"handle": "vela", "thread_id": "t_vela"}],
                "lead_alpha_handle": "vela",
            },
            path=self.index_path,
            projects_dir=self.pdir,
        )
        self.assertEqual(state2["thread_projects"]["t_vela"], pid)
        self.assertEqual(proj2["thread_packs"]["t_vela"], pack2["id"])
        # set_project_lead_seat rebind: the new thread is attributed.
        updated, state3 = _projects.set_project_lead_seat(
            pid,
            lead_alpha_handle="sara",
            lead_thread_id="t_sara_v2",
            path=self.index_path,
            projects_dir=self.pdir,
        )
        self.assertEqual(state3["thread_projects"]["t_sara_v2"], pid)
        self.assertEqual(updated["thread_packs"]["t_sara_v2"], pack["id"])
        self.assertEqual(updated["thread_packs"]["t_torin"], pack["id"])

    def test_update_project_keeps_seat_thread_attribution(self):
        proj = self._create_seated_project()
        updated, state = _projects.update_project(
            proj["id"],
            {"name": "AcmeApp Renamed"},
            path=self.index_path,
            projects_dir=self.pdir,
        )
        pack = _projects.get_primary_pack(updated)
        for seat in pack["domain_alphas"]:
            self.assertEqual(state["thread_projects"][seat["thread_id"]], proj["id"])
            self.assertEqual(updated["thread_packs"][seat["thread_id"]], pack["id"])

    def test_cascade_rename_updates_seats_and_mirrors(self):
        proj = self._create_seated_project()
        result = _projects.cascade_alpha_handle_rename(
            "Sara",
            "sarah",
            path=self.index_path,
            projects_dir=self.pdir,
            den_lead_path=self.root / "den-lead.json",
        )
        state = self._load()
        p = next(x for x in state["projects"] if x["id"] == proj["id"])
        pack = _projects.get_primary_pack(p)
        handles = sorted(s["handle"] for s in pack["domain_alphas"])
        self.assertEqual(handles, ["sarah", "torin"])
        sarah = next(s for s in pack["domain_alphas"] if s["handle"] == "sarah")
        self.assertEqual(sarah["thread_id"], "t_sara")  # binding survives the rename
        self.assertEqual(pack["default_alpha"], "sarah")
        self.assertEqual(pack["lead_alpha_handle"], "sarah")
        self.assertEqual(pack["lead_thread_id"], "t_sara")
        self.assertEqual(p["lead_alpha_handle"], "sarah")  # project mirror
        self.assertIn(
            {"project_id": proj["id"], "pack_id": pack["id"]}, result["updated_packs"]
        )

    def test_cascade_rename_skips_colliding_seat_rename(self):
        proj = self._create_seated_project()  # seats: sara (default), torin
        _projects.cascade_alpha_handle_rename(
            "sara",
            "torin",
            path=self.index_path,
            projects_dir=self.pdir,
            den_lead_path=self.root / "den-lead.json",
        )
        state = self._load()
        p = next(x for x in state["projects"] if x["id"] == proj["id"])
        pack = _projects.get_primary_pack(p)
        # Uniqueness wins: no duplicate seats, mirrors stay consistent.
        handles = sorted(s["handle"] for s in pack["domain_alphas"])
        self.assertEqual(handles, ["sara", "torin"])
        self.assertEqual(pack["default_alpha"], "sara")
        self.assertEqual(pack["lead_alpha_handle"], "sara")
        self.assertEqual(pack["lead_thread_id"], "t_sara")

    def test_den_lead_promotion_unbinds_seat_thread(self):
        proj = self._create_seated_project()
        _projects.update_den_lead(
            {"alpha_handle": "sara", "thread_id": "t_sara", "model_stack_id": "claude"},
            path=self.index_path,
            projects_dir=self.pdir,
        )
        state = self._load()
        p = next(x for x in state["projects"] if x["id"] == proj["id"])
        pack = _projects.get_primary_pack(p)
        sara = next(s for s in pack["domain_alphas"] if s["handle"] == "sara")
        self.assertIsNone(sara["thread_id"])
        self.assertIsNone(pack["lead_thread_id"])  # default mirror cleared
        torin = next(s for s in pack["domain_alphas"] if s["handle"] == "torin")
        self.assertEqual(torin["thread_id"], "t_torin")  # other seat untouched
        self.assertEqual(pack["default_alpha"], "sara")  # identity intact
        self.assertNotIn("t_sara", state["thread_projects"])
        self.assertEqual(state["thread_projects"]["t_torin"], proj["id"])

    def test_merge_projects_remaps_seat_threads_and_keeps_seats(self):
        target = self._create_project(
            name="TargetApp",
            slug="target-app",
            lead_alpha_handle="sara",
            lead_thread_id="t_target",
        )
        source = self._create_project(
            name="SourceApp",
            slug="source-app",
            model_stack_id="neon",
            lead_alpha_handle="vela",
            lead_thread_id="t_vela",
            packs=[
                {
                    "name": "Local",
                    "slug": "local",
                    "model_stack_id": "local-qwen4",
                    "domain_alphas": [
                        {"handle": "vela", "thread_id": "t_vela"},
                        {"handle": "pup1", "thread_id": "t_pup1", "role": "pup"},
                    ],
                }
            ],
        )
        result = _projects.merge_projects(
            target["id"],
            [source["id"]],
            path=self.index_path,
            projects_dir=self.pdir,
        )
        self.assertTrue(result.get("ok"))
        state = self._load()
        tproj = next(p for p in state["projects"] if p["id"] == target["id"])
        self.assertNotIn(source["id"], {p["id"] for p in state["projects"]})
        folded = next(
            pk
            for pk in tproj["packs"]
            if any(s.get("handle") == "vela" for s in pk.get("domain_alphas") or [])
        )
        handles = sorted(s["handle"] for s in folded["domain_alphas"])
        self.assertEqual(handles, ["pup1", "vela"])
        vela = next(s for s in folded["domain_alphas"] if s["handle"] == "vela")
        self.assertEqual(vela["thread_id"], "t_vela")
        self.assertEqual(vela["model_stack_id"], "local-qwen4")
        pup1 = next(s for s in folded["domain_alphas"] if s["handle"] == "pup1")
        self.assertEqual(pup1["role"], "pup")
        # Seat threads are attributed to the target project and the folded Pack.
        self.assertEqual(state["thread_projects"]["t_vela"], target["id"])
        self.assertEqual(state["thread_projects"]["t_pup1"], target["id"])
        self.assertEqual(result["thread_projects"]["t_vela"], target["id"])
        self.assertEqual(tproj["thread_packs"]["t_vela"], folded["id"])
        self.assertEqual(tproj["thread_packs"]["t_pup1"], folded["id"])
        # The target's own mirrors are unaffected.
        self.assertEqual(tproj["lead_alpha_handle"], "sara")
        self.assertEqual(tproj["lead_thread_id"], "t_target")


# ---------------------------------------------------------------------------
# 7. Reusable enumeration helpers + no privilege paths
# ---------------------------------------------------------------------------


class TestEnumerationHelpers(_DomainAlphaBase):
    def test_list_project_domain_alphas_order_and_association(self):
        proj = self._create_seated_project()
        _projects.add_project_pack(
            proj["id"],
            {
                "name": "Neon",
                "slug": "neon",
                "model_stack_id": "neon",
                "domain_alphas": [{"handle": "vela", "thread_id": "t_vela"}],
                "lead_alpha_handle": "vela",
            },
            path=self.index_path,
            projects_dir=self.pdir,
        )
        state = self._load()
        p = next(x for x in state["projects"] if x["id"] == proj["id"])
        seats = _projects.list_project_domain_alphas(p)
        # Primary Pack first, then registration order.
        self.assertEqual([s["handle"] for s in seats], ["sara", "torin", "vela"])
        self.assertTrue(seats[0]["is_default"])
        self.assertTrue(seats[0]["is_primary_pack"])
        self.assertFalse(seats[2]["is_primary_pack"])
        self.assertEqual(seats[2]["pack_slug"], "neon")
        for seat in seats:
            self.assertEqual(seat["project_id"], p["id"])
            self.assertTrue(seat["pack_id"])

    def test_resolve_default_domain_alpha_project_level(self):
        proj = self._create_seated_project()
        default = _projects.resolve_default_domain_alpha(proj)
        self.assertEqual(default["handle"], "sara")
        self.assertEqual(default["thread_id"], "t_sara")
        self.assertEqual(default["project_id"], proj["id"])
        self.assertEqual(default["pack_id"], _projects.get_primary_pack(proj)["id"])
        self.assertTrue(default["is_primary_pack"])
        # Mutating the returned copy cannot touch the stored record.
        default["handle"] = "hacked"
        self.assertEqual(
            _projects.resolve_default_domain_alpha(proj)["handle"], "sara"
        )

    def test_project_without_any_lead_has_no_default(self):
        proj = self._create_project()
        self.assertEqual(_projects.list_project_domain_alphas(proj), [])
        self.assertIsNone(_projects.resolve_default_domain_alpha(proj))

    def test_in_repo_overrides_cannot_register_seats(self):
        # The safe-override allow-list is the only door apply_in_repo_overrides
        # honors; seat/lead/stack/pack fields are never among them.
        unsafe = {
            "domain_alphas",
            "default_alpha",
            "lead_alpha_handle",
            "lead_thread_id",
            "model_stack_id",
            "packs",
        }
        self.assertFalse(unsafe & set(_projects.SAFE_IN_REPO_OVERRIDE_FIELDS))
        proj = self._create_seated_project()
        effective, applied = _projects.apply_in_repo_overrides(proj)
        # Nothing seat-related was overridden (the repo has no override file).
        self.assertEqual(applied, {})
        self.assertEqual(
            [s["handle"] for s in _projects.get_primary_pack(effective)["domain_alphas"]],
            ["sara", "torin"],
        )

    def test_seat_stack_does_not_escalate_pack_or_project(self):
        proj = self._create_seated_project()
        # torin's seat declares the "neon" stack; the Pack and project stay
        # on their own stack — a seat registration grants no authority.
        self.assertEqual(proj["model_stack_id"], "claude")
        self.assertEqual(_projects.get_primary_pack(proj)["model_stack_id"], "claude")
        torin = next(
            s
            for s in _projects.get_primary_pack(proj)["domain_alphas"]
            if s["handle"] == "torin"
        )
        self.assertEqual(torin["model_stack_id"], "neon")  # metadata only

    def test_role_tokens_are_bounded(self):
        self.assertEqual(
            _projects.VALID_DOMAIN_ALPHA_ROLES, ("alpha", "beta", "pup", "reviewer", "lead")
        )


# ---------------------------------------------------------------------------
# 8. Phase 2 — seat label schema: canonical ``label_affinity``, alias ``labels``
# ---------------------------------------------------------------------------


class TestSeatLabelSchema(unittest.TestCase):
    def _seat(self, raw, **kwargs):
        seats = _projects._normalize_domain_alpha_list([raw], **kwargs)
        self.assertEqual(len(seats), 1)
        return seats[0]

    def test_legacy_alias_input_populates_both_keys(self):
        seat = self._seat({"handle": "sara", "labels": ["frontend", "api"]})
        self.assertEqual(seat["labels"], ["frontend", "api"])
        self.assertEqual(seat["label_affinity"], ["frontend", "api"])

    def test_canonical_input_populates_both_keys(self):
        seat = self._seat({"handle": "sara", "label_affinity": ["api"]})
        self.assertEqual(seat["label_affinity"], ["api"])
        self.assertEqual(seat["labels"], ["api"])

    def test_canonical_wins_when_both_supplied(self):
        seat = self._seat(
            {"handle": "sara", "label_affinity": ["canonical"], "labels": ["alias"]}
        )
        self.assertEqual(seat["label_affinity"], ["canonical"])
        self.assertEqual(seat["labels"], ["canonical"])

    def test_explicit_empty_canonical_wins_over_alias(self):
        # ``label_affinity: []`` counts as supplied: canonical precedence is
        # about the key, not truthiness.
        seat = self._seat({"handle": "sara", "label_affinity": [], "labels": ["alias"]})
        self.assertEqual(seat["label_affinity"], [])
        self.assertEqual(seat["labels"], [])

    def test_neither_key_yields_empty_lists(self):
        seat = self._seat({"handle": "sara"})
        self.assertEqual(seat["label_affinity"], [])
        self.assertEqual(seat["labels"], [])

    def test_comma_string_and_case_normalization_apply_to_both_keys(self):
        seat = self._seat({"handle": "sara", "labels": "API, frontend , API"})
        self.assertEqual(seat["label_affinity"], ["api", "frontend"])
        self.assertEqual(seat["labels"], ["api", "frontend"])

    def test_output_lists_are_distinct_objects(self):
        seat = self._seat({"handle": "sara", "labels": ["frontend"]})
        self.assertIsNot(seat["label_affinity"], seat["labels"])
        seat["labels"].append("mutated")
        self.assertEqual(seat["label_affinity"], ["frontend"])  # canonical unaffected

    def test_strict_rejects_bad_label_types(self):
        with self.assertRaises(ValueError):
            _projects._normalize_domain_alpha_list(
                [{"handle": "sara", "label_affinity": 123}], strict=True
            )
        seat = self._seat({"handle": "sara", "label_affinity": 123})
        self.assertEqual(seat["label_affinity"], [])
        self.assertEqual(seat["labels"], [])


# ---------------------------------------------------------------------------
# 9. Phase 2 — nested seat ``model_stack_id`` is read-only on roster edits
# ---------------------------------------------------------------------------


class TestRosterStackReadonly(_DomainAlphaBase):
    def _roster_edit(self, proj, pack, seats, **extra):
        payload = {"domain_alphas": seats}
        payload.update(extra)
        return _projects.update_project_pack(
            proj["id"], pack["id"], payload,
            path=self.index_path, projects_dir=self.pdir,
        )

    def _reload_pack(self, pid, ref):
        state = self._load()
        p = next(x for x in state["projects"] if x["id"] == pid)
        return _projects.get_project_pack(p, ref)

    def test_existing_seat_stack_change_rejected_atomically(self):
        proj = self._create_seated_project()  # sara/claude (default), torin/neon
        pack = _projects.get_primary_pack(proj)
        with self.assertRaisesRegex(ValueError, "read-only"):
            self._roster_edit(
                proj, pack,
                [
                    {"handle": "sara", "thread_id": "t_sara"},
                    {"handle": "torin", "thread_id": "t_torin", "model_stack_id": "claude"},
                ],
            )
        # Atomic: the stored roster and every stack are untouched.
        pk2 = self._reload_pack(proj["id"], pack["id"])
        self.assertEqual(
            [(s["handle"], s["model_stack_id"]) for s in pk2["domain_alphas"]],
            [("sara", "claude"), ("torin", "neon")],
        )
        self.assertEqual(pk2["default_alpha"], "sara")

    def test_equal_stack_echo_accepted(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        updated_pack, _p2, _s2 = self._roster_edit(
            proj, pack,
            [
                {"handle": "sara", "thread_id": "t_sara", "model_stack_id": "claude"},
                {"handle": "torin", "thread_id": "t_torin", "model_stack_id": "neon"},
            ],
        )
        self.assertEqual(
            [(s["handle"], s["model_stack_id"]) for s in updated_pack["domain_alphas"]],
            [("sara", "claude"), ("torin", "neon")],
        )

    def test_omitted_stack_inherits_registered_not_pack_fallback(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        updated_pack, _p2, _s2 = self._roster_edit(
            proj, pack,
            [
                {"handle": "torin", "thread_id": "t_torin"},  # omitted: keeps neon
                {"handle": "sara", "thread_id": "t_sara"},  # omitted: keeps claude
            ],
        )
        self.assertEqual(
            [(s["handle"], s["model_stack_id"]) for s in updated_pack["domain_alphas"]],
            [("torin", "neon"), ("sara", "claude")],
        )

    def test_new_seat_declaring_different_stack_rejected(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        with self.assertRaisesRegex(ValueError, "read-only"):
            self._roster_edit(
                proj, pack,
                [
                    {"handle": "sara", "thread_id": "t_sara"},
                    {"handle": "torin", "thread_id": "t_torin"},
                    {"handle": "vela", "thread_id": "txv", "model_stack_id": "neon"},
                ],
            )
        pk2 = self._reload_pack(proj["id"], pack["id"])
        self.assertEqual([s["handle"] for s in pk2["domain_alphas"]], ["sara", "torin"])

    def test_new_seat_omitting_stack_inherits_pack_stack(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        updated_pack, _p2, _s2 = self._roster_edit(
            proj, pack,
            [
                {"handle": "sara", "thread_id": "t_sara"},
                {"handle": "torin", "thread_id": "t_torin"},
                {"handle": "vela", "thread_id": "txv"},
            ],
        )
        vela = next(s for s in updated_pack["domain_alphas"] if s["handle"] == "vela")
        self.assertEqual(vela["model_stack_id"], "claude")  # Pack stack, not "neon"
        # An equal declared value on a new seat is a no-op echo.
        updated_pack2, _p3, _s3 = self._roster_edit(
            proj, pack,
            [
                {"handle": "sara", "thread_id": "t_sara"},
                {"handle": "torin", "thread_id": "t_torin"},
                {"handle": "vela", "thread_id": "txv", "model_stack_id": "claude"},
            ],
        )
        vela2 = next(s for s in updated_pack2["domain_alphas"] if s["handle"] == "vela")
        self.assertEqual(vela2["model_stack_id"], "claude")

    def test_payload_seat_dicts_are_never_mutated(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        payload_seats = [
            {"handle": "sara", "thread_id": "t_sara"},
            {"handle": "torin", "thread_id": "t_torin"},
        ]
        self._roster_edit(proj, pack, payload_seats)
        # Enforcement works on copies: the caller's entries stay as supplied.
        self.assertNotIn("model_stack_id", payload_seats[0])
        self.assertNotIn("model_stack_id", payload_seats[1])

    def test_packs_rewrite_matched_pack_enforced(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        with self.assertRaisesRegex(ValueError, "read-only"):
            _projects.update_project(
                proj["id"],
                {
                    "packs": [
                        {
                            "id": pack["id"],
                            "slug": "claude",
                            "name": "Claude",
                            "domain_alphas": [
                                {"handle": "sara", "thread_id": "t_sara"},
                                {"handle": "torin", "thread_id": "t_torin",
                                 "model_stack_id": "claude"},
                            ],
                        }
                    ]
                },
                path=self.index_path, projects_dir=self.pdir,
            )
        pk2 = self._reload_pack(proj["id"], pack["id"])
        self.assertEqual(
            [(s["handle"], s["model_stack_id"]) for s in pk2["domain_alphas"]],
            [("sara", "claude"), ("torin", "neon")],
        )

    def test_packs_rewrite_matched_by_slug_equal_echo_ok(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        updated, _state = _projects.update_project(
            proj["id"],
            {
                "packs": [
                    {
                        "id": pack["id"],
                        "slug": "claude",
                        "name": "Claude",
                        "domain_alphas": [
                            {"handle": "sara", "thread_id": "t_sara"},
                            {"handle": "torin", "thread_id": "t_torin",
                             "model_stack_id": "neon"},
                        ],
                    }
                ]
            },
            path=self.index_path, projects_dir=self.pdir,
        )
        pk2 = _projects.get_primary_pack(updated)
        self.assertEqual(
            [(s["handle"], s["model_stack_id"]) for s in pk2["domain_alphas"]],
            [("sara", "claude"), ("torin", "neon")],
        )

    def test_packs_rewrite_unmatched_pack_is_registration(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        new_seat = {"handle": "vela", "thread_id": "txv", "model_stack_id": "neon"}
        updated, _state = _projects.update_project(
            proj["id"],
            {
                "packs": [
                    {
                        "id": pack["id"],
                        "slug": "claude",
                        "name": "Claude",
                        "domain_alphas": [
                            {"handle": "sara", "thread_id": "t_sara"},
                            {"handle": "torin", "thread_id": "t_torin"},
                        ],
                    },
                    {
                        "id": "pack_brand_new",
                        "slug": "brand-new",
                        "name": "Brand New",
                        "model_stack_id": "claude",
                        "domain_alphas": [new_seat],
                    },
                ]
            },
            path=self.index_path, projects_dir=self.pdir,
        )
        # Registration semantics survive: the unmatched Pack keeps its declared
        # seat stack; the matched Pack's roster edit inherits the stored stacks.
        brand = next(pk for pk in updated["packs"] if pk["slug"] == "brand-new")
        self.assertEqual(brand["domain_alphas"][0]["model_stack_id"], "neon")
        primary = _projects.get_primary_pack(updated)
        self.assertEqual(
            [(s["handle"], s["model_stack_id"]) for s in primary["domain_alphas"]],
            [("sara", "claude"), ("torin", "neon")],
        )
        # No enforcement was needed on the unmatched Pack: payload untouched.
        self.assertEqual(new_seat["model_stack_id"], "neon")

    def test_packs_rewrite_omitting_seats_is_full_replacement(self):
        # A whole-``packs`` rewrite replaces each matched Pack record
        # wholesale (pre-existing semantics, same as name/priority): a
        # payload Pack that omits ``domain_alphas`` deletes the roster, and
        # the lead fields come from the payload record. Enforcement stays
        # out — there are no nested seat entries to check, so no copies are
        # made and the payload dict is untouched. UI round-trips send the
        # full record.
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        raw_pack = {"id": pack["id"], "slug": "claude", "name": "Claude Renamed"}
        updated, _state = _projects.update_project(
            proj["id"], {"packs": [raw_pack]},
            path=self.index_path, projects_dir=self.pdir,
        )
        pk2 = _projects.get_primary_pack(updated)
        self.assertEqual(pk2["name"], "Claude Renamed")
        self.assertEqual(pk2["domain_alphas"], [])
        self.assertIsNone(pk2["default_alpha"])
        self.assertEqual(set(raw_pack), {"id", "slug", "name"})  # no enforcement copies

    def test_den_lead_payload_whitelists_roster_fields(self):
        self._create_seated_project()
        record = _projects.update_den_lead(
            {
                "alpha_handle": "sara",
                "domain_alphas": [{"handle": "ghost", "model_stack_id": "neon"}],
                "default_alpha": "ghost",
                "lead_alpha_handle": "ghost",
                "lead_thread_id": "t_ghost",
            },
            path=self.index_path, projects_dir=self.pdir,
            den_lead_path=self.root / "den-lead.json",
        )
        self.assertEqual(
            set(record),
            {
                "version",
                "alpha_handle",
                "thread_id",
                "model_stack_id",
                "scope",
                "direct_wake_policy",
                "can_solve_alpha_permissions",
                "updated_at",
            },
        )
        self.assertEqual(record["alpha_handle"], "sara")
        # The whitelist holds on reload too: roster fields never persist.
        reloaded = _projects.load_den_lead(
            path=self.index_path, projects_dir=self.pdir,
            den_lead_path=self.root / "den-lead.json",
        )
        self.assertEqual(set(reloaded), set(record))
        self.assertEqual(reloaded["alpha_handle"], "sara")

    def test_den_lead_promotion_of_non_default_seat_thread_unbinds_only_that_seat(self):
        proj = self._create_seated_project()  # default sara/t_sara; torin/t_torin
        pack = _projects.get_primary_pack(proj)
        _projects.update_den_lead(
            {"alpha_handle": "torin", "thread_id": "t_torin", "model_stack_id": "claude"},
            path=self.index_path, projects_dir=self.pdir,
            den_lead_path=self.root / "den-lead.json",
        )
        state = self._load()
        p = next(x for x in state["projects"] if x["id"] == proj["id"])
        pk = _projects.get_project_pack(p, pack["id"])
        sara = next(s for s in pk["domain_alphas"] if s["handle"] == "sara")
        torin = next(s for s in pk["domain_alphas"] if s["handle"] == "torin")
        self.assertIsNone(torin["thread_id"])  # promoted seat unbinds
        self.assertEqual(sara["thread_id"], "t_sara")  # default untouched
        self.assertEqual(pk["default_alpha"], "sara")
        self.assertEqual(pk["lead_thread_id"], "t_sara")  # mirrors stay on the default
        self.assertEqual(p["lead_thread_id"], "t_sara")
        self.assertNotIn("t_torin", state["thread_projects"])
        self.assertEqual(state["thread_projects"]["t_sara"], proj["id"])


# ---------------------------------------------------------------------------
# 10. Phase 2 — roster-only PATCH default invariants & authority bounds
# ---------------------------------------------------------------------------


class TestRosterDefaultInvariants(_DomainAlphaBase):
    def test_roster_edit_keeps_default_and_mirrors(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        updated_pack, updated_proj, _state = _projects.update_project_pack(
            proj["id"], pack["id"],
            {
                "domain_alphas": [
                    {"handle": "sara", "thread_id": "t_sara"},
                    {"handle": "torin", "thread_id": "t_torin"},
                ]
            },
            path=self.index_path, projects_dir=self.pdir,
        )
        self.assertEqual(updated_pack["default_alpha"], "sara")
        self.assertEqual(updated_pack["lead_alpha_handle"], "sara")
        self.assertEqual(updated_pack["lead_thread_id"], "t_sara")
        self.assertEqual(updated_proj["lead_alpha_handle"], "sara")
        self.assertEqual(updated_proj["lead_thread_id"], "t_sara")

    def test_removing_default_seat_without_replacement_rejected(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        with self.assertRaises(ValueError):
            _projects.update_project_pack(
                proj["id"], pack["id"],
                {"domain_alphas": [{"handle": "torin", "thread_id": "t_torin"}]},
                path=self.index_path, projects_dir=self.pdir,
            )
        # Atomic: the stored roster is unchanged.
        state = self._load()
        p = next(x for x in state["projects"] if x["id"] == proj["id"])
        pk = _projects.get_project_pack(p, pack["id"])
        self.assertEqual([s["handle"] for s in pk["domain_alphas"]], ["sara", "torin"])
        self.assertEqual(pk["default_alpha"], "sara")
        self.assertEqual(pk["lead_thread_id"], "t_sara")

    def test_removing_default_with_replacement_follows_mirrors(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        updated_pack, updated_proj, _state = _projects.update_project_pack(
            proj["id"], pack["id"],
            {
                "domain_alphas": [{"handle": "torin", "thread_id": "t_torin"}],
                "default_alpha": "torin",
            },
            path=self.index_path, projects_dir=self.pdir,
        )
        self.assertEqual(updated_pack["default_alpha"], "torin")
        self.assertEqual(updated_pack["lead_alpha_handle"], "torin")
        self.assertEqual(updated_pack["lead_thread_id"], "t_torin")
        self.assertEqual(updated_proj["lead_alpha_handle"], "torin")
        self.assertEqual(updated_proj["lead_thread_id"], "t_torin")

    def test_explicit_null_default_re_resolves_to_registered_handle(self):
        proj = self._create_seated_project()
        pid = proj["id"]
        pack = _projects.get_primary_pack(proj)
        # Move the default to torin first, then re-resolve with an explicit null.
        _projects.set_project_lead_seat(
            pid, lead_alpha_handle="torin",
            path=self.index_path, projects_dir=self.pdir,
        )
        updated_pack, updated_proj, _state = _projects.update_project_pack(
            pid, pack["id"],
            {
                "domain_alphas": [
                    {"handle": "sara", "thread_id": "t_sara"},
                    {"handle": "torin", "thread_id": "t_torin"},
                ],
                "default_alpha": None,
            },
            path=self.index_path, projects_dir=self.pdir,
        )
        # The lead mirror ("torin") names a registered seat: it picks the
        # default deterministically — never an unregistered handle.
        self.assertEqual(updated_pack["default_alpha"], "torin")
        self.assertEqual(updated_pack["lead_alpha_handle"], "torin")
        self.assertEqual(updated_pack["lead_thread_id"], "t_torin")
        self.assertEqual(updated_proj["lead_thread_id"], "t_torin")

    def test_teardown_to_legacy_pack_preserves_lead_fields(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        updated_pack, _p2, _s2 = _projects.update_project_pack(
            proj["id"], pack["id"],
            {"domain_alphas": [], "default_alpha": None},
            path=self.index_path, projects_dir=self.pdir,
        )
        self.assertEqual(updated_pack["domain_alphas"], [])
        self.assertIsNone(updated_pack["default_alpha"])
        # Legacy Pack: the lead fields stay the source of truth.
        self.assertEqual(updated_pack["lead_alpha_handle"], "sara")
        self.assertEqual(updated_pack["lead_thread_id"], "t_sara")
        state = self._load()
        p = next(x for x in state["projects"] if x["id"] == proj["id"])
        pk = _projects.get_project_pack(p, pack["id"])
        self.assertEqual(pk["lead_alpha_handle"], "sara")
        self.assertEqual([s["handle"] for s in _projects.list_pack_domain_alphas(pk)], ["sara"])

    def test_teardown_with_stale_default_rejected(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        with self.assertRaises(ValueError):
            _projects.update_project_pack(
                proj["id"], pack["id"],
                {"domain_alphas": []},  # stale default_alpha "sara" dangles
                path=self.index_path, projects_dir=self.pdir,
            )
        state = self._load()
        p = next(x for x in state["projects"] if x["id"] == proj["id"])
        pk = _projects.get_project_pack(p, pack["id"])
        self.assertEqual([s["handle"] for s in pk["domain_alphas"]], ["sara", "torin"])
        self.assertEqual(pk["default_alpha"], "sara")


class TestSeatAuthorityBoundaries(_DomainAlphaBase):
    def test_non_default_lead_role_seat_does_not_move_mirrors(self):
        # A seat declaring role="lead" is registration metadata only: the
        # mirrors follow the default seat, never the role token.
        self._create_project(
            lead_alpha_handle="sara",
            lead_thread_id="t_sara",
            packs=[
                {
                    "name": "Claude",
                    "slug": "claude",
                    "model_stack_id": "claude",
                    "domain_alphas": [
                        {"handle": "sara", "thread_id": "t_sara", "role": "alpha"},
                        {"handle": "torin", "thread_id": "t_torin", "role": "lead"},
                    ],
                }
            ],
        )
        state = self._load()
        p = state["projects"][0]
        pack = _projects.get_primary_pack(p)
        self.assertEqual(pack["default_alpha"], "sara")
        self.assertEqual(pack["lead_alpha_handle"], "sara")
        self.assertEqual(pack["lead_thread_id"], "t_sara")
        self.assertEqual(p["lead_alpha_handle"], "sara")
        self.assertEqual(p["lead_thread_id"], "t_sara")
        torin = next(s for s in pack["domain_alphas"] if s["handle"] == "torin")
        self.assertEqual(torin["role"], "lead")  # kept as inert metadata

    def test_reordering_seats_never_makes_non_default_thread_the_lead(self):
        proj = self._create_seated_project()
        pack = _projects.get_primary_pack(proj)
        # torin first in registration order; the declared/mirror default (sara)
        # still wins the mirrors.
        updated_pack, updated_proj, state2 = _projects.update_project_pack(
            proj["id"], pack["id"],
            {
                "domain_alphas": [
                    {"handle": "torin", "thread_id": "t_torin"},
                    {"handle": "sara", "thread_id": "t_sara"},
                ]
            },
            path=self.index_path, projects_dir=self.pdir,
        )
        self.assertEqual(updated_pack["default_alpha"], "sara")
        self.assertEqual(updated_pack["lead_thread_id"], "t_sara")
        self.assertEqual(updated_proj["lead_thread_id"], "t_sara")
        # The non-default seat thread is attributed through the thread maps
        # only — it never appears as a lead_thread_id.
        lead_threads = {p.get("lead_thread_id") for p in state2["projects"]}
        lead_threads |= {
            pk.get("lead_thread_id") for p in state2["projects"] for pk in p.get("packs") or []
        }
        self.assertNotIn("t_torin", lead_threads)
        self.assertEqual(state2["thread_projects"]["t_torin"], proj["id"])
        self.assertEqual(updated_proj["thread_packs"]["t_torin"], pack["id"])

    def test_seat_cannot_carry_privilege_keys_into_the_record(self):
        proj = self._create_project(
            lead_alpha_handle="sara",
            lead_thread_id="t_sara",
            packs=[
                {
                    "name": "Claude",
                    "slug": "claude",
                    "model_stack_id": "claude",
                    "domain_alphas": [
                        {
                            "handle": "vela",
                            "thread_id": "t_vela",
                            "role": "alpha",
                            "tier": "den_lead",
                            "admin": True,
                            "permissions": ["*"],
                            "can_solve_alpha_permissions": False,
                        }
                    ],
                }
            ],
        )
        pack = _projects.get_primary_pack(proj)
        seat = pack["domain_alphas"][0]
        self.assertEqual(
            set(seat),
            {
                "handle",
                "domain",
                "label_affinity",
                "labels",
                "thread_id",
                "model_stack_id",
                "role",
            },
        )
        self.assertEqual(seat["model_stack_id"], "claude")  # Pack fallback only
        # The Den Lead config is untouched by any seat registration.
        den = _projects.load_den_lead(
            path=self.index_path, projects_dir=self.pdir,
            den_lead_path=self.root / "den-lead.json",
        )
        self.assertIsNone(den["alpha_handle"])
        self.assertTrue(den["can_solve_alpha_permissions"])


if __name__ == "__main__":
    unittest.main(verbosity=2)