"""Hermetic tests for the wp-ew5.1 Bead attachments sidecar store & story builder.

Covers:
  - inline snapshot attachments (HTML, SVG, Markdown, binary PNG): atomic manifest +
    blob creation, ``read_attachment_content`` round-trip, ``list_attachments`` kind and
    stage filtering, ``attachment_counts``, and ``delete_attachment`` cleaning the blob.
  - ``snapshot_from_file`` durability across worktree removal.
  - workspace-fenced pointer attachments: a valid in-fence file attaches, and
    ``delete_attachment`` removes the manifest entry WITHOUT deleting the workspace file.
  - the security fence: ``..`` traversal, out-of-fence absolute paths, symlink escape,
    protected secret names, malformed ids, and oversized snapshots.
  - hash deduplication (``dedupe=True``) returning ``(existing, False)``.
  - ``build_progression_story``: created + started + notes + PR/CI + staged attachments +
    closed, in strict UTC chronological order, without mutating its inputs.
  - Safe Janitor protection for ``beads-attachments.json`` and the snapshot directory.

Every test writes only under ``tempfile.mkdtemp``; nothing touches live ``~/.wolfepack``.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, is_under_live_home_state  # noqa: E402

install_test_sandbox()

import beads_attachments as ba  # noqa: E402
import janitor as _jan  # noqa: E402


def _symlinks_supported() -> bool:
    """Probe once: Windows needs Developer Mode or admin for ``os.symlink``."""
    probe = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-symlink-probe-"))
    try:
        target = probe / "target.txt"
        target.write_text("x", encoding="utf-8")
        link = probe / "link.txt"
        try:
            os.symlink(str(target), str(link))
        except (OSError, NotImplementedError, AttributeError):
            return False
        return link.is_symlink()
    finally:
        shutil.rmtree(str(probe), ignore_errors=True)


SYMLINKS_SUPPORTED = _symlinks_supported()
requires_symlinks = unittest.skipUnless(SYMLINKS_SUPPORTED, "os.symlink is not permitted here")

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
HTML_TEXT = "<!doctype html>\n<html><body><h1>Preview</h1></body></html>\n"
SVG_TEXT = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><circle r="4"/></svg>\n'
MD_TEXT = "# Bead attachments\n\n- [x] sidecar store\n- [ ] HTTP routes\n"


class AttachmentsTestBase(unittest.TestCase):
    """Shared hermetic fixtures: a throwaway projects dir and workspace."""

    PROJECT_ID = "wp-ew5"
    BEAD_ID = "wp-ew5.1"

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-beads-att-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.projects_dir = self.tmp / "projects"
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.store = ba.BeadAttachmentsStore(projects_dir=self.projects_dir)

    # -- helpers ----------------------------------------------------------------------------

    def write_workspace_file(self, name: str, text: str = "hello\n") -> pathlib.Path:
        path = self.workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def read_manifest(self) -> dict:
        path = self.projects_dir / self.PROJECT_ID / ba.MANIFEST_FILENAME
        self.assertTrue(path.is_file(), f"manifest missing at {path}")
        return json.loads(path.read_text(encoding="utf-8"))

    def blob_paths(self) -> list[pathlib.Path]:
        root = self.projects_dir / self.PROJECT_ID / ba.ATTACHMENTS_DIR_NAME
        if not root.is_dir():
            return []
        return sorted(p for p in root.rglob("*") if p.is_file())

    def assertHermetic(self) -> None:
        """Nothing may have landed in the live home state directories."""
        self.assertFalse(is_under_live_home_state(self.projects_dir))
        self.assertFalse(is_under_live_home_state(self.workspace))


class TestSnapshotAttachments(AttachmentsTestBase):
    def test_inline_html_svg_markdown_png_snapshots(self) -> None:
        cases = [
            ("Layout mockup", "mockup", "design", "text/html", HTML_TEXT, ".html"),
            ("Icon draft", "design", "design", "image/svg+xml", SVG_TEXT, ".svg"),
            ("Build report", "report", "build", "text/markdown", MD_TEXT, ".md"),
            ("Device screenshot", "screenshot", "verification", "image/png", PNG_BYTES, ".png"),
        ]
        for title, kind, stage, mime, payload, ext in cases:
            with self.subTest(kind=kind):
                record, created = self.store.add_attachment(
                    self.PROJECT_ID,
                    self.BEAD_ID,
                    title=title,
                    kind=kind,
                    stage=stage,
                    summary=f"{title} summary",
                    mime_type=mime,
                    content=payload if isinstance(payload, str) else None,
                    content_bytes=payload if isinstance(payload, bytes) else None,
                )
                self.assertTrue(created)
                self.assertEqual(record["storage_mode"], "snapshot")
                self.assertEqual(record["kind"], kind)
                self.assertEqual(record["stage"], stage)
                self.assertEqual(record["mime_type"], mime)
                self.assertEqual(record["project_id"], self.PROJECT_ID)
                self.assertEqual(record["bead_id"], self.BEAD_ID)
                self.assertRegex(record["id"], ba.ATT_ID_RE)
                self.assertRegex(record["sha256"], ba.SHA256_RE)
                self.assertEqual(
                    record["size_bytes"],
                    len(payload.encode("utf-8") if isinstance(payload, str) else payload),
                )
                self.assertRegex(record["created_at"], ba.ISO_UTC_RE)
                self.assertTrue(record["snapshot_relpath"].endswith(ext))
                self.assertIsNone(record["file_path"])

                blob = self.store.blob_dir(self.PROJECT_ID, self.BEAD_ID) / record["snapshot_relpath"]
                self.assertTrue(blob.is_file(), f"blob missing: {blob}")
                data, read_mime, read_rec = self.store.read_attachment_content(
                    self.PROJECT_ID, self.BEAD_ID, record["id"]
                )
                expected = payload.encode("utf-8") if isinstance(payload, str) else payload
                self.assertEqual(data, expected)
                self.assertEqual(read_mime, mime)
                self.assertEqual(read_rec["id"], record["id"])

        self.assertEqual(len(self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID)), 4)
        self.assertEqual(len(self.blob_paths()), 4)
        self.assertHermetic()

    def test_manifest_shape_and_no_temp_files_left(self) -> None:
        self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Doc", content="body\n")
        manifest = self.read_manifest()
        self.assertEqual(manifest["schema"], ba.ATTACHMENTS_SCHEMA)
        self.assertEqual(manifest["project_id"], self.PROJECT_ID)
        self.assertRegex(manifest["updated_at"], ba.ISO_UTC_RE)
        self.assertIn(self.BEAD_ID, manifest["by_bead"])
        self.assertEqual(len(manifest["by_bead"][self.BEAD_ID]), 1)
        # Atomic writes leave no sibling temp file behind.
        leftovers = [p.name for p in (self.projects_dir / self.PROJECT_ID).iterdir() if p.name.startswith(".")]
        self.assertEqual(leftovers, [])

    def test_mime_sniffed_when_not_given(self) -> None:
        _rec_html, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="h", content=HTML_TEXT)
        self.assertEqual(_rec_html["mime_type"], "text/html")
        rec_svg, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="s", content=SVG_TEXT)
        self.assertEqual(rec_svg["mime_type"], "image/svg+xml")
        rec_md, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="m", content=MD_TEXT)
        self.assertEqual(rec_md["mime_type"], "text/markdown")
        rec_png, _ = self.store.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, title="p", content_bytes=PNG_BYTES
        )
        self.assertEqual(rec_png["mime_type"], "image/png")
        rec_diff, _ = self.store.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, title="d", content="diff --git a/x b/x\n--- a/x\n+++ b/x\n"
        )
        self.assertEqual(rec_diff["mime_type"], "text/x-diff")

    def test_list_attachments_filters_by_kind_and_stage(self) -> None:
        self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Mock", kind="mockup", stage="design", content="a")
        self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Report", kind="report", stage="review", content="b")
        self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Shot", kind="screenshot", stage="verification", content_bytes=PNG_BYTES)
        self.store.add_attachment(self.PROJECT_ID, "wp-ew5.2", title="Other bead", content="c")

        everything = self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID)
        self.assertEqual(len(everything), 3)
        self.assertEqual([r["title"] for r in everything], ["Mock", "Report", "Shot"])

        only_design = self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID, kind="design")
        self.assertEqual([r["title"] for r in only_design], [])
        only_mockup = self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID, kind="mockup")
        self.assertEqual([r["title"] for r in only_mockup], ["Mock"])

        only_build_stage = self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID, stage="review")
        self.assertEqual([r["title"] for r in only_build_stage], ["Report"])
        both = self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID, kind="screenshot", stage="verification")
        self.assertEqual([r["title"] for r in both], ["Shot"])

        # Filters return copies: mutating them must not disturb the store.
        everything[0]["title"] = "MUTATED"
        self.assertEqual(self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID)[0]["title"], "Mock")

    def test_attachment_counts(self) -> None:
        self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="a", content="1")
        self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="b", content="2")
        self.store.add_attachment(self.PROJECT_ID, "wp-ew5.2", title="c", content="3")

        counts = self.store.attachment_counts(self.PROJECT_ID)
        self.assertEqual(counts, {self.BEAD_ID: 2, "wp-ew5.2": 1})

        requested = self.store.attachment_counts(self.PROJECT_ID, [self.BEAD_ID, "wp-ew5.9"])
        self.assertEqual(requested, {self.BEAD_ID: 2, "wp-ew5.9": 0})

        self.assertEqual(self.store.attachment_counts(self.PROJECT_ID, "wp-ew5.2"), {"wp-ew5.2": 1})
        self.assertEqual(self.store.attachment_counts("wp-empty"), {})

    def test_delete_attachment_removes_blob(self) -> None:
        record, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Doc", content="body\n")
        blob = self.store.blob_dir(self.PROJECT_ID, self.BEAD_ID) / record["snapshot_relpath"]
        self.assertTrue(blob.is_file())

        self.assertTrue(self.store.delete_attachment(self.PROJECT_ID, self.BEAD_ID, record["id"]))
        self.assertFalse(blob.exists())
        self.assertIsNone(self.store.get_attachment(self.PROJECT_ID, self.BEAD_ID, record["id"]))
        self.assertEqual(self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID), [])
        self.assertEqual(self.blob_paths(), [])
        # The bead bucket is dropped entirely once its last attachment goes.
        self.assertNotIn(self.BEAD_ID, self.read_manifest()["by_bead"])

        self.assertFalse(self.store.delete_attachment(self.PROJECT_ID, self.BEAD_ID, record["id"]))

    def test_get_attachment_unknown_returns_none(self) -> None:
        self.assertIsNone(self.store.get_attachment(self.PROJECT_ID, self.BEAD_ID, "att_0000000000"))

    def test_snapshot_from_file_survives_worktree_removal(self) -> None:
        source = self.write_workspace_file("report.md", MD_TEXT)
        record, created = self.store.add_attachment(
            self.PROJECT_ID,
            self.BEAD_ID,
            title="Build report",
            kind="report",
            file_path=str(source),
            allowed_roots=[str(self.workspace)],
            snapshot_from_file=True,
        )
        self.assertTrue(created)
        self.assertEqual(record["storage_mode"], "snapshot")
        self.assertIsNone(record["file_path"])
        self.assertEqual(record["size_bytes"], source.stat().st_size)

        # The whole point: remove the worktree and the attachment still reads back.
        shutil.rmtree(str(self.workspace))
        self.assertFalse(self.workspace.exists())
        data, mime, _rec = self.store.read_attachment_content(self.PROJECT_ID, self.BEAD_ID, record["id"])
        self.assertEqual(data, MD_TEXT.encode("utf-8"))
        self.assertEqual(mime, "text/markdown")

    def test_snapshot_extension_comes_from_mime_not_filename(self) -> None:
        source = self.write_workspace_file("notes.txt", "plain\n")
        record, _ = self.store.add_attachment(
            self.PROJECT_ID,
            self.BEAD_ID,
            title="Notes",
            mime_type="text/html",
            file_path=str(source),
            allowed_roots=[str(self.workspace)],
            snapshot_from_file=True,
        )
        self.assertEqual(record["snapshot_relpath"], f"{record['id']}.html")
        self.assertEqual(record["mime_type"], "text/html")


class TestPointerAttachments(AttachmentsTestBase):
    def test_pointer_attach_and_delete_keeps_workspace_file(self) -> None:
        source = self.write_workspace_file("diagram.svg", SVG_TEXT)
        record, created = self.store.add_attachment(
            self.PROJECT_ID,
            self.BEAD_ID,
            title="Flow diagram",
            kind="diagram",
            stage="design",
            file_path="diagram.svg",
            allowed_roots=[str(self.workspace)],
            base_dir=str(self.workspace),
        )
        self.assertTrue(created)
        self.assertEqual(record["storage_mode"], "pointer")
        self.assertEqual(record["file_path"], "diagram.svg")
        self.assertIsNone(record["snapshot_relpath"])
        self.assertEqual(record["size_bytes"], source.stat().st_size)
        self.assertRegex(record["sha256"], ba.SHA256_RE)
        self.assertEqual(self.blob_paths(), [], "a pointer must not copy anything")

        data, mime, _rec = self.store.read_attachment_content(
            self.PROJECT_ID, self.BEAD_ID, record["id"], allowed_roots=[str(self.workspace)]
        )
        self.assertEqual(data, SVG_TEXT.encode("utf-8"))
        self.assertEqual(mime, "image/svg+xml")

        self.assertTrue(self.store.delete_attachment(self.PROJECT_ID, self.BEAD_ID, record["id"]))
        self.assertTrue(source.is_file(), "delete_attachment must never unlink a pointer target")
        self.assertEqual(source.read_text(encoding="utf-8"), SVG_TEXT)
        self.assertIsNone(self.store.get_attachment(self.PROJECT_ID, self.BEAD_ID, record["id"]))

    def test_pointer_without_allowed_roots_is_refused(self) -> None:
        source = self.write_workspace_file("doc.md", "x\n")
        with self.assertRaises(ValueError):
            self.store.add_attachment(
                self.PROJECT_ID, self.BEAD_ID, title="Doc", file_path=str(source)
            )

    def test_read_pointer_without_allowed_roots_is_refused(self) -> None:
        source = self.write_workspace_file("doc.md", "x\n")
        record, _ = self.store.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, title="Doc", file_path=str(source),
            allowed_roots=[str(self.workspace)],
        )
        with self.assertRaises(ValueError):
            self.store.read_attachment_content(self.PROJECT_ID, self.BEAD_ID, record["id"])

    def test_missing_pointer_target_raises_file_not_found(self) -> None:
        source = self.write_workspace_file("temp.md", "x\n")
        record, _ = self.store.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, title="Doc", file_path=str(source),
            allowed_roots=[str(self.workspace)],
        )
        source.unlink()
        with self.assertRaises(FileNotFoundError):
            self.store.read_attachment_content(
                self.PROJECT_ID, self.BEAD_ID, record["id"], allowed_roots=[str(self.workspace)]
            )

    def test_missing_snapshot_blob_raises_file_not_found(self) -> None:
        record, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Doc", content="x\n")
        blob = self.store.blob_dir(self.PROJECT_ID, self.BEAD_ID) / record["snapshot_relpath"]
        blob.unlink()
        with self.assertRaises(FileNotFoundError):
            self.store.read_attachment_content(self.PROJECT_ID, self.BEAD_ID, record["id"])

    def test_unknown_attachment_raises_file_not_found(self) -> None:
        with self.assertRaises(FileNotFoundError):
            self.store.read_attachment_content(self.PROJECT_ID, self.BEAD_ID, "att_0000000000")

    def test_tampered_snapshot_blob_fails_hash_check(self) -> None:
        record, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Doc", content="original\n")
        blob = self.store.blob_dir(self.PROJECT_ID, self.BEAD_ID) / record["snapshot_relpath"]
        blob.write_bytes(b"tampered\n")
        with self.assertRaises(ba.BeadAttachmentsError):
            self.store.read_attachment_content(self.PROJECT_ID, self.BEAD_ID, record["id"])

    def test_read_attachment_content_requires_ids(self) -> None:
        with self.assertRaises(ValueError):
            self.store.read_attachment_content("../escape", self.BEAD_ID, "att_0000000000")
        with self.assertRaises(ValueError):
            self.store.read_attachment_content(self.PROJECT_ID, self.BEAD_ID, "not-an-att-id")


class TestSecurityFence(AttachmentsTestBase):
    def test_rejects_dotdot_traversal(self) -> None:
        for bad in ("../secret.md", "sub/../../secret.md", "..\\secret.md"):
            with self.subTest(path=bad):
                with self.assertRaises(ValueError):
                    self.store.add_attachment(
                        self.PROJECT_ID, self.BEAD_ID, title="X", file_path=bad,
                        allowed_roots=[str(self.workspace)],
                    )

    def test_rejects_out_of_fence_absolute_path(self) -> None:
        outside = self.tmp / "outside.md"
        outside.write_text("secret\n", encoding="utf-8")
        with self.assertRaises(PermissionError):
            self.store.add_attachment(
                self.PROJECT_ID, self.BEAD_ID, title="X", file_path=str(outside),
                allowed_roots=[str(self.workspace)],
            )

    def test_rejects_protected_secret_names(self) -> None:
        secrets = [".env", ".env.local", ".credentials.json", "id_rsa", "id_ed25519", "server.pem", "signing.key", "auth.json"]
        for name in secrets:
            with self.subTest(name=name):
                path = self.workspace / name
                path.write_text("SECRET\n", encoding="utf-8")
                self.assertTrue(ba.is_protected_secret_name(path))
                with self.assertRaises(PermissionError):
                    self.store.add_attachment(
                        self.PROJECT_ID, self.BEAD_ID, title="X", file_path=str(path),
                        allowed_roots=[str(self.workspace)],
                    )

    def test_rejects_bad_project_bead_and_att_ids(self) -> None:
        bad_projects = ["", "..", "a/b", "a\\b", "x\x00y", "-lead", "p" * 65, None, 12]
        for bad in bad_projects:
            with self.subTest(project_id=bad):
                with self.assertRaises(ValueError):
                    self.store.list_attachments(bad, self.BEAD_ID)
        bad_beads = ["", "..", "a/b", "a\\b", "-flag", "b" * 129, "x\x00y", None]
        for bad in bad_beads:
            with self.subTest(bead_id=bad):
                with self.assertRaises(ValueError):
                    self.store.list_attachments(self.PROJECT_ID, bad)
        bad_atts = ["", "att_", "att_ZZ00000000", "att_000000000", "att_00000000000", "../../x", "att_000000000/.."]
        for bad in bad_atts:
            with self.subTest(att_id=bad):
                with self.assertRaises(ValueError):
                    self.store.get_attachment(self.PROJECT_ID, self.BEAD_ID, bad)

    def test_rejects_oversized_inline_snapshot(self) -> None:
        oversized = b"\x00" * (ba.MAX_SNAPSHOT_BYTES + 1)
        with self.assertRaises(ValueError):
            self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Big", content_bytes=oversized)
        self.assertEqual(self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID), [])
        self.assertEqual(self.blob_paths(), [])

    def test_rejects_oversized_snapshot_from_file(self) -> None:
        source = self.write_workspace_file("big.md", "x" * 200)
        with mock.patch.object(ba, "MAX_SNAPSHOT_BYTES", 64):
            with self.assertRaises(ValueError):
                self.store.add_attachment(
                    self.PROJECT_ID, self.BEAD_ID, title="Big", file_path=str(source),
                    allowed_roots=[str(self.workspace)], snapshot_from_file=True,
                )
        self.assertEqual(self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID), [])

    def test_rejects_content_and_file_path_together(self) -> None:
        source = self.write_workspace_file("doc.md", "x\n")
        with self.assertRaises(ValueError):
            self.store.add_attachment(
                self.PROJECT_ID, self.BEAD_ID, title="X", content="inline",
                file_path=str(source), allowed_roots=[str(self.workspace)],
            )

    def test_rejects_missing_payload(self) -> None:
        with self.assertRaises(ValueError):
            self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="X")

    @requires_symlinks
    def test_rejects_symlink_escape_on_attach(self) -> None:
        outside = self.tmp / "outside.md"
        outside.write_text("secret\n", encoding="utf-8")
        link = self.workspace / "sneaky.md"
        os.symlink(str(outside), str(link))
        with self.assertRaises(PermissionError):
            self.store.add_attachment(
                self.PROJECT_ID, self.BEAD_ID, title="X", file_path=str(link),
                allowed_roots=[str(self.workspace)],
            )

    @requires_symlinks
    def test_read_refuses_when_pointer_target_becomes_a_symlink(self) -> None:
        source = self.write_workspace_file("doc.md", "original\n")
        record, _ = self.store.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, title="Doc", file_path=str(source),
            allowed_roots=[str(self.workspace)],
        )
        outside = self.tmp / "outside.md"
        outside.write_text("secret\n", encoding="utf-8")
        source.unlink()
        os.symlink(str(outside), str(source))
        with self.assertRaises(PermissionError):
            self.store.read_attachment_content(
                self.PROJECT_ID, self.BEAD_ID, record["id"], allowed_roots=[str(self.workspace)]
            )

    @requires_symlinks
    def test_manifest_symlink_is_refused(self) -> None:
        self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Doc", content="x\n")
        manifest = self.projects_dir / self.PROJECT_ID / ba.MANIFEST_FILENAME
        elsewhere = self.tmp / "elsewhere.json"
        manifest.unlink()
        os.symlink(str(elsewhere), str(manifest))
        with self.assertRaises(PermissionError):
            self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID)

    def test_snapshot_relpath_cannot_escape(self) -> None:
        for bad_rel in ("../../etc/passwd", "/absolute/x.html", "a/../../b.html", ""):
            with self.subTest(rel=bad_rel):
                with self.assertRaises((ValueError, PermissionError)):
                    self.store._blob_path(self.PROJECT_ID, self.BEAD_ID, "att_0000000000", bad_rel)

    def test_within_roots_helper(self) -> None:
        self.assertTrue(ba._within_roots(self.workspace.resolve(), [str(self.workspace)]))
        self.assertTrue(ba._within_roots(self.workspace / "sub" / "x.md", [str(self.workspace)]))
        self.assertFalse(ba._within_roots(self.tmp.resolve(), [str(self.workspace)]))
        self.assertFalse(ba._within_roots(self.workspace.resolve(), [str(self.tmp / "other")]))


class TestDedupe(AttachmentsTestBase):
    def test_dedupe_returns_existing_without_duplicating(self) -> None:
        first, created_a = self.store.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, title="Report", kind="report", content="same payload\n", dedupe=True
        )
        self.assertTrue(created_a)
        second, created_b = self.store.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, title="Different title", kind="doc", content="same payload\n", dedupe=True
        )
        self.assertFalse(created_b)
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["title"], "Report", "dedupe must not rename the existing record")
        self.assertEqual(len(self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID)), 1)
        self.assertEqual(len(self.blob_paths()), 1)

    def test_without_dedupe_duplicates_are_kept(self) -> None:
        a, created_a = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="A", content="same\n")
        b, created_b = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="B", content="same\n")
        self.assertTrue(created_a)
        self.assertTrue(created_b)
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual(a["sha256"], b["sha256"])
        self.assertEqual(len(self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID)), 2)

    def test_dedupe_is_scoped_to_one_bead(self) -> None:
        a, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="A", content="same\n", dedupe=True)
        b, created = self.store.add_attachment(self.PROJECT_ID, "wp-ew5.2", title="B", content="same\n", dedupe=True)
        self.assertTrue(created, "dedupe must not swallow an identical payload on a different bead")
        self.assertNotEqual(a["id"], b["id"])

    def test_dedupe_matches_pointer_payloads_too(self) -> None:
        source = self.write_workspace_file("doc.md", "identical\n")
        pointer, created_p = self.store.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, title="P", file_path=str(source),
            allowed_roots=[str(self.workspace)], dedupe=True,
        )
        self.assertTrue(created_p)
        snapshot, created_s = self.store.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, title="S", content="identical\n", dedupe=True
        )
        self.assertFalse(created_s)
        self.assertEqual(snapshot["id"], pointer["id"])


class TestFieldValidation(AttachmentsTestBase):
    def test_kind_and_stage_vocabulary(self) -> None:
        for bad in ("", "photo", None, 5):
            with self.subTest(kind=bad):
                with self.assertRaises(ValueError):
                    self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="X", kind=bad, content="x")
        # A missing or empty stage is not an error: it normalizes to the default.
        for bad in ("shipping", 7, ["build"], {"stage": "build"}):
            with self.subTest(stage=bad):
                with self.assertRaises(ValueError):
                    self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="X", stage=bad, content="x")

    def test_stage_defaults_and_normalizes(self) -> None:
        rec_default, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="X", content="x")
        self.assertEqual(rec_default["stage"], ba.DEFAULT_STAGE)
        self.assertEqual(rec_default["kind"], ba.DEFAULT_KIND)
        rec_upper, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Y", stage="  REVIEW ", content="y")
        self.assertEqual(rec_upper["stage"], "review")
        rec_empty, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Z", stage="", content="z")
        self.assertEqual(rec_empty["stage"], ba.DEFAULT_STAGE)

    def test_title_and_summary_limits(self) -> None:
        with self.assertRaises(ValueError):
            self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="", content="x")
        with self.assertRaises(ValueError):
            self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="t" * (ba.MAX_TITLE_LEN + 1), content="x")
        with self.assertRaises(ValueError):
            self.store.add_attachment(
                self.PROJECT_ID, self.BEAD_ID, title="X", summary="s" * (ba.MAX_SUMMARY_LEN + 1), content="x"
            )
        rec, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="X", summary="  ok  ", content="x")
        self.assertEqual(rec["summary"], "ok")

    def test_author_and_source_defaults(self) -> None:
        rec, _ = self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="X", content="x")
        self.assertEqual(rec["author"], {"kind": "agent", "handle": "", "display_name": "Agent", "thread_id": None})
        self.assertEqual(rec["source"], {"origin": "upload", "thread_id": None, "card_id": None})

        rec2, _ = self.store.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, title="Y", content="y",
            author={"kind": "HUMAN", "handle": "dion", "thread_id": "thr-1"},
            source={"origin": "chat_card", "card_id": "card-9"},
        )
        self.assertEqual(rec2["author"]["kind"], "human")
        self.assertEqual(rec2["author"]["display_name"], "dion")
        self.assertEqual(rec2["author"]["thread_id"], "thr-1")
        self.assertEqual(rec2["source"]["origin"], "chat_card")
        self.assertEqual(rec2["source"]["card_id"], "card-9")

        with self.assertRaises(ValueError):
            self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Z", content="z", author={"kind": "robot"})
        with self.assertRaises(ValueError):
            self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="Z", content="z", source={"origin": "telepathy"})

    def test_created_at_is_normalized_to_strict_utc(self) -> None:
        rec, _ = self.store.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, title="X", content="x", created_at="2026-12-20T09:00:00+02:00"
        )
        self.assertEqual(rec["created_at"], "2026-12-20T07:00:00Z")
        with self.assertRaises(ValueError):
            self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="X", content="x", created_at="not-a-date")

    def test_new_att_id_shape_is_unique(self) -> None:
        ids = {ba.new_att_id() for _ in range(200)}
        self.assertEqual(len(ids), 200)
        for att_id in ids:
            self.assertRegex(att_id, ba.ATT_ID_RE)

    def test_corrupt_manifest_raises_instead_of_hiding_data(self) -> None:
        self.store.add_attachment(self.PROJECT_ID, self.BEAD_ID, title="X", content="x")
        manifest = self.projects_dir / self.PROJECT_ID / ba.MANIFEST_FILENAME
        manifest.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ba.BeadAttachmentsError):
            self.store.list_attachments(self.PROJECT_ID, self.BEAD_ID)

    def test_module_helpers_mirror_the_store(self) -> None:
        record, created = ba.add_attachment(
            self.PROJECT_ID, self.BEAD_ID, projects_dir=self.projects_dir, title="Helper", content="x\n"
        )
        self.assertTrue(created)
        self.assertEqual(len(ba.list_attachments(self.PROJECT_ID, self.BEAD_ID, projects_dir=self.projects_dir)), 1)
        self.assertEqual(ba.attachment_counts(self.PROJECT_ID, projects_dir=self.projects_dir), {self.BEAD_ID: 1})
        self.assertEqual(ba.get_attachment(self.PROJECT_ID, self.BEAD_ID, record["id"], projects_dir=self.projects_dir)["id"], record["id"])
        data, _mime, _rec = ba.read_attachment_content(self.PROJECT_ID, self.BEAD_ID, record["id"], projects_dir=self.projects_dir)
        self.assertEqual(data, b"x\n")
        self.assertTrue(ba.delete_attachment(self.PROJECT_ID, self.BEAD_ID, record["id"], projects_dir=self.projects_dir))


class TestProgressionStory(unittest.TestCase):
    def _fixtures(self):
        bead = {
            "id": "wp-ew5.1",
            "title": "Per-project Bead attachments sidecar store",
            "status": "closed",
            "created_at": "2026-12-20T09:00:00Z",
            "started_at": "2026-12-20T09:30:00Z",
            "closed_at": "2026-12-21T16:00:00Z",
            "close_reason": "merged and verified",
            "notes": "Scoped the sidecar layout.",
            "comments": [
                {
                    "text": "Design mockup approved in review.",
                    "created_at": "2026-12-20T11:00:00Z",
                    "author": {"kind": "human", "handle": "dion", "display_name": "Dion"},
                },
                {"text": "Fixed the atomic write bug.", "created_at": "2026-12-20T14:00:00Z"},
            ],
        }
        attachments = [
            {
                "id": "att_0000000001", "title": "Layout mockup", "summary": "First pass",
                "stage": "design", "kind": "mockup", "mime_type": "image/svg+xml",
                "created_at": "2026-12-20T10:00:00Z",
                "author": {"kind": "agent", "handle": "wolf", "display_name": "Wolfe", "thread_id": "t-1"},
            },
            {
                "id": "att_0000000002", "title": "Review report", "summary": "Two reviewers",
                "stage": "review", "kind": "report", "mime_type": "text/markdown",
                "created_at": "2026-12-21T08:00:00Z",
                "author": {"kind": "agent", "handle": "basalt", "display_name": "Basalt"},
            },
        ]
        link_record = {"thread_ids": ["thr-alpha"], "active_beta_id": "beta-1", "pr_url": "", "pr_number": None}
        pr_pill = {
            "repo": "wolfepack/wolfepack", "pr_number": 412,
            "url": "https://github.com/wolfepack/wolfepack/pull/412",
            "ci_status": "pass", "pr_state": "MERGED",
            "opened_at": "2026-12-21T07:00:00Z", "merged_at": "2026-12-21T15:30:00Z",
        }
        return bead, attachments, link_record, pr_pill

    def test_story_is_chronological_and_complete(self) -> None:
        bead, attachments, link_record, pr_pill = self._fixtures()
        story = ba.build_progression_story(bead, attachments=attachments, link_record=link_record, pr_pill=pr_pill)

        timestamps = [item["ts"] for item in story]
        self.assertEqual(timestamps, sorted(timestamps), "story must be strictly non-decreasing in ts")
        # created + started + 3 notes + 2 attachments + pr(open, merged) + ci + closed
        self.assertEqual(len(story), 11)

        by_type: dict[str, list[dict]] = {}
        for item in story:
            by_type.setdefault(item["event_type"], []).append(item)

        self.assertEqual([i["ts"] for i in by_type["created"]], ["2026-12-20T09:00:00Z"])
        self.assertEqual(by_type["created"][0]["stage"], "scoping")
        self.assertEqual([i["ts"] for i in by_type["status"]], ["2026-12-20T09:30:00Z"])
        self.assertEqual(by_type["status"][0]["stage"], "build")

        notes = by_type["note"]
        self.assertEqual([i["ts"] for i in notes], ["2026-12-20T09:00:00Z", "2026-12-20T11:00:00Z", "2026-12-20T14:00:00Z"])
        self.assertEqual(notes[1]["stage"], "review", "'approved in review' must infer the review stage")
        self.assertEqual(notes[1]["author"]["handle"], "dion")
        self.assertEqual(notes[1]["author"]["kind"], "human")
        self.assertEqual(notes[2]["author"]["kind"], "agent")

        att_items = by_type["attachment"]
        self.assertEqual([i["ts"] for i in att_items], ["2026-12-20T10:00:00Z", "2026-12-21T08:00:00Z"])
        self.assertEqual([i["stage"] for i in att_items], ["design", "review"])
        self.assertEqual(att_items[0]["attachment_id"], "att_0000000001")
        self.assertEqual(att_items[0]["kind"], "mockup")
        self.assertEqual(att_items[0]["mime_type"], "image/svg+xml")
        self.assertEqual(att_items[0]["ref"], "att_0000000001")
        self.assertEqual(att_items[1]["title"], "Review report")

        pr_items = by_type["pr"]
        self.assertEqual([i["stage"] for i in pr_items], ["review", "verification"])
        self.assertIn("opened", pr_items[0]["title"])
        self.assertIn("merged", pr_items[1]["title"])
        self.assertEqual(pr_items[0]["ref"], "https://github.com/wolfepack/wolfepack/pull/412")
        self.assertEqual([i["stage"] for i in by_type["ci"]], ["verification"])
        self.assertIn("pass", by_type["ci"][0]["title"])

        self.assertEqual(len(by_type["closed"]), 1)
        self.assertEqual(by_type["closed"][0]["stage"], "closed")
        self.assertIn("merged and verified", by_type["closed"][0]["summary"])
        self.assertEqual(by_type["closed"][0]["ts"], "2026-12-21T16:00:00Z")

        # Bead-level events carry the linked thread as their ref.
        self.assertEqual(by_type["created"][0]["ref"], "thr-alpha")

    def test_story_does_not_mutate_its_inputs(self) -> None:
        bead, attachments, link_record, pr_pill = self._fixtures()
        before = copy.deepcopy((bead, attachments, link_record, pr_pill))
        ba.build_progression_story(bead, attachments=attachments, link_record=link_record, pr_pill=pr_pill)
        self.assertEqual((bead, attachments, link_record, pr_pill), before)
        # Returned items must not alias the input dicts either.
        story = ba.build_progression_story(bead, attachments=attachments)
        story[0]["author"]["handle"] = "MUTATED"
        story[0]["title"] = "MUTATED"
        self.assertEqual(bead, before[0])

    def test_story_item_schema_is_stable(self) -> None:
        bead, attachments, _link, pr_pill = self._fixtures()
        story = ba.build_progression_story(bead, attachments=attachments, pr_pill=pr_pill)
        for item in story:
            self.assertRegex(item["id"], r"^(created|status|note|pr|ci|attachment|closed)-\d{3}$")
            self.assertRegex(item["ts"], ba.ISO_UTC_RE)
            self.assertIn(item["stage"], ba.VALID_STAGES)
            self.assertIn(item["event_type"], ba._EVENT_TYPES)
            self.assertIsInstance(item["title"], str)
            self.assertIsInstance(item["summary"], str)
            self.assertEqual(set(item["author"]), {"display_name", "handle", "kind"})
            self.assertIn("ref", item)
        ids = [item["id"] for item in story]
        self.assertEqual(len(ids), len(set(ids)), "story item ids must be unique")

    def test_story_is_deterministic_across_calls(self) -> None:
        bead, attachments, link_record, pr_pill = self._fixtures()
        first = ba.build_progression_story(bead, attachments=attachments, link_record=link_record, pr_pill=pr_pill)
        second = ba.build_progression_story(bead, attachments=attachments, link_record=link_record, pr_pill=pr_pill)
        self.assertEqual(first, second)

    def test_story_handles_empty_and_unparseable_inputs(self) -> None:
        self.assertEqual(ba.build_progression_story({}), [])
        self.assertEqual(ba.build_progression_story({"id": "x"}), [])
        # An event with no usable timestamp is dropped rather than placed by guess.
        story = ba.build_progression_story({"id": "x", "status": "in_progress"})
        self.assertEqual(story, [])
        story = ba.build_progression_story({"id": "x", "created_at": "garbage", "closed_at": "2026-12-21T16:00:00Z"})
        self.assertEqual([i["event_type"] for i in story], ["closed"])
        with self.assertRaises(ValueError):
            ba.build_progression_story("not a bead")

    def test_story_tolerates_malformed_entries(self) -> None:
        bead = {"id": "x", "created_at": "2026-12-20T09:00:00Z", "notes": ["", None, 42, {"text": "Real note", "created_at": "2026-12-20T10:00:00Z"}]}
        story = ba.build_progression_story(bead, attachments=[None, "nope", {"title": "No ts", "stage": "build"}], comments=["plain string comment"])
        self.assertEqual([i["event_type"] for i in story], ["created", "note", "note"])

    def test_story_pr_from_link_record_when_no_pill(self) -> None:
        bead = {"id": "x", "created_at": "2026-12-20T09:00:00Z"}
        link = {"pr_url": "https://github.com/o/r/pull/7", "pr_number": 7, "thread_ids": ["t-9"]}
        story = ba.build_progression_story(bead, link_record=link)
        self.assertEqual([i["event_type"] for i in story], ["created", "pr"])
        self.assertEqual(story[1]["ref"], "https://github.com/o/r/pull/7")

    def test_blocked_status_maps_to_build_stage(self) -> None:
        bead = {"id": "x", "created_at": "2026-12-20T09:00:00Z", "status": "blocked", "started_at": "2026-12-20T09:15:00Z"}
        story = ba.build_progression_story(bead)
        self.assertEqual([(i["event_type"], i["stage"]) for i in story], [("created", "scoping"), ("status", "build")])

    def test_infer_note_stage(self) -> None:
        cases = {
            "Merged the PR and shipped it": "closed",
            "Reviewer left feedback, must-fix items": "review",
            "CI is green after the smoke test": "verification",
            "Updated the layout mockup": "design",
            "Filed the bead and scoped the work": "scoping",
            "Implemented the atomic write": "build",
            "nothing keyword-ish here": "build",
            "": "build",
            None: "build",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(ba.infer_note_stage(text), expected)

    def test_story_accepts_real_attachment_records(self) -> None:
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-story-att-"))
        self.addCleanup(shutil.rmtree, str(tmp), ignore_errors=True)
        store = ba.BeadAttachmentsStore(projects_dir=tmp)
        record, _ = store.add_attachment(
            "wp-ew5", "wp-ew5.1", title="Mockup", kind="mockup", stage="design",
            content=SVG_TEXT, created_at="2026-12-20T10:00:00Z",
            author={"kind": "agent", "handle": "wolf", "display_name": "Wolfe"},
        )
        bead = {"id": "wp-ew5.1", "created_at": "2026-12-20T09:00:00Z"}
        story = ba.build_progression_story(bead, attachments=store.list_attachments("wp-ew5", "wp-ew5.1"))
        self.assertEqual([(i["event_type"], i["stage"]) for i in story], [("created", "scoping"), ("attachment", "design")])
        self.assertEqual(story[1]["attachment_id"], record["id"])
        self.assertEqual(story[1]["mime_type"], "image/svg+xml")


class TestSafeJanitorProtection(unittest.TestCase):
    def test_manifest_and_snapshot_dir_are_protected(self) -> None:
        self.assertIn(ba.MANIFEST_FILENAME, _jan.PROTECTED_FILENAMES)
        self.assertIn(ba.ATTACHMENTS_DIR_NAME, _jan.PROTECTED_DIR_NAMES)

        paths = [
            "beads-attachments.json",
            pathlib.Path("C:/state/wp-ew5/beads-attachments.json"),
            pathlib.Path("C:/state/wp-ew5/beads-attachments/wp-ew5.1/att_1234567890.html"),
            "C:\\state\\wp-ew5\\beads-attachments\\wp-ew5.1\\att_1234567890.png",
            pathlib.Path("/home/dev/.wolfepack/projects/wp-ew5/beads-attachments/wp-ew5.2/att_aabbccddeeff.md"),
        ]
        for path in paths:
            with self.subTest(path=str(path)):
                self.assertTrue(_jan.is_protected_path(path))

    def test_unrelated_project_files_stay_sweepable(self) -> None:
        # The guard must not turn into a blanket project-directory exemption.
        self.assertFalse(_jan.is_protected_path(pathlib.Path("C:/state/wp-ew5/beads-links.json")))
        self.assertFalse(_jan.is_protected_path(pathlib.Path("C:/state/wp-ew5/notes.md")))
        self.assertFalse(_jan.is_protected_path(pathlib.Path("C:/state/wp-ew5/beads-attachments-backup/x.html")))

    def test_janitor_artifact_walk_skips_the_sidecar(self) -> None:
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-janitor-att-"))
        self.addCleanup(shutil.rmtree, str(tmp), ignore_errors=True)
        project = tmp / "wp-ew5"
        sidecar = project / ba.ATTACHMENTS_DIR_NAME / "wp-ew5.1"
        sidecar.mkdir(parents=True, exist_ok=True)
        (sidecar / "att_1234567890.html").write_text("<html></html>", encoding="utf-8")
        (project / "beads-attachments.json").write_text("{}", encoding="utf-8")
        (project / "stale-artifact.bin").write_bytes(b"x")

        found = {p.name for p in _jan._iter_files_depth(project, depth=1)}
        self.assertIn("stale-artifact.bin", found)
        self.assertNotIn("beads-attachments.json", found)
        self.assertNotIn("att_1234567890.html", found)


class TestCuratedCaptureAndHtmlTitles(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-wp-ew5-5-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.store = ba.BeadAttachmentsStore(projects_dir=self.tmp)

    def test_extract_html_title_precedence_and_cleanup(self) -> None:
        doc_with_title = (
            "<!doctype html><html><head>"
            "<script>var x = '<title>Fake Script Title</title>';</script>"
            "<style>/* <h1>Fake Style</h1> */</style>"
            "<!-- <h1>Comment Heading</h1> -->"
            "<title>  Quarterly &amp; Release   <span>Report</span> </title>"
            "</head><body><h1>Ignored H1</h1></body></html>"
        )
        self.assertEqual(ba.extract_html_title(doc_with_title), "Quarterly & Release Report")

        doc_h1 = "<html><body><h1>   <span>UI</span> Audit &mdash; v2  </h1><h2>Sub</h2></body></html>"
        self.assertEqual(ba.extract_html_title(doc_h1), "UI Audit — v2")

        doc_h2 = "<html><body><h1>   </h1><h2>Design   Review</h2><h3>Sub</h3></body></html>"
        self.assertEqual(ba.extract_html_title(doc_h2), "Design Review")

        doc_h3 = "<html><body><h3>Fallback   Heading</h3></body></html>"
        self.assertEqual(ba.extract_html_title(doc_h3), "Fallback Heading")

        long_heading = "<h1>" + ("A" * 260) + "</h1>"
        extracted_long = ba.extract_html_title(long_heading)
        self.assertIsNotNone(extracted_long)
        self.assertEqual(len(extracted_long), ba.MAX_TITLE_LEN)

        self.assertIsNone(ba.extract_html_title("<div><p>No heading here</p></div>"))
        self.assertIsNone(ba.extract_html_title(""))
        self.assertIsNone(ba.extract_html_title(None))

    def test_captures_broadened_curated_tags_with_real_titles(self) -> None:
        text = "\n".join([
            "```html report",
            "<!doctype html><html><head><title>Perf Benchmark Report</title></head><body><h1>Perf</h1></body></html>",
            "```",
            "```HTML Update",
            "<div><h2>Weekly Shipping Update</h2></div>",
            "```",
            "```html spec",
            "<html><body><h1>Plugin <span>System</span> Spec</h1></body></html>",
            "```",
            "```html summary",
            "<html><body><h3>Milestone Summary</h3></body></html>",
            "```",
            "```html",
            "<!-- bead-attach: design -->",
            "<html><body><h1>Marked Design Card</h1></body></html>",
            "```",
        ])
        created = ba.capture_curated_deliverables_from_text(
            "wp-ew5", "wp-ew5.5", text, author="bram", thread_id="th_1", store_dir=self.tmp
        )
        self.assertEqual(len(created), 5)
        by_title = {rec["title"]: rec["kind"] for rec in created}
        self.assertEqual(by_title, {
            "Perf Benchmark Report": "report",
            "Weekly Shipping Update": "report",
            "Plugin System Spec": "design",
            "Milestone Summary": "report",
            "Marked Design Card": "design",
        })

    def test_strictly_excludes_status_pulse_and_exclude_markers(self) -> None:
        text = "\n".join([
            "```html status",
            "<h1>Active Run Status</h1>",
            "```",
            "```html",
            "<h1>Unlabeled Card</h1>",
            "```",
            "```html report",
            "<title>Pulse Sprint Checkpoint</title><div>ok</div>",
            "```",
            "```html update",
            "<title>Pulse checkpoint — 2026-12-31</title><div>ok</div>",
            "```",
            "```html summary",
            "<!-- Pulse Sprint Checkpoint --><h1>Overview</h1>",
            "```",
            "```html report",
            "<!-- inbox:exclude --><h1>Do Not Attach</h1>",
            "```",
            "```html spec",
            "<!-- bead-attach:exclude --><h1>Excluded Spec</h1>",
            "```",
            "```html summary",
            "<h1>Heartbeat Status</h1>",
            "```",
            "```html update",
            "<h1>Wind-Down Note</h1>",
            "```",
            "```html",
            "<!-- bead-attach: status --><h1>Wrong Tag</h1>",
            "```",
        ])
        created = ba.capture_curated_deliverables_from_text(
            "wp-ew5", "wp-ew5.5", text, store_dir=self.tmp
        )
        self.assertEqual(created, [])

    def test_add_attachment_upgrades_generic_html_title_only(self) -> None:
        html_doc = "<!doctype html><html><head><title>Real Architecture Spec</title></head><body><h1>Arch</h1></body></html>"
        rec_generic, _ = self.store.add_attachment(
            "wp-ew5", "wp-ew5.5", title="HTML mockup", kind="mockup", content=html_doc,
        )
        self.assertEqual(rec_generic["title"], "Real Architecture Spec")

        rec_report, _ = self.store.add_attachment(
            "wp-ew5", "wp-ew5.5", title="Attached report", kind="report", content="<html><body><h1>Q4 Audit</h1></body></html>",
        )
        self.assertEqual(rec_report["title"], "Q4 Audit")

        rec_explicit, _ = self.store.add_attachment(
            "wp-ew5", "wp-ew5.5", title="Custom Reviewer Title", kind="report", content="<html><body><h1>Inner</h1></body></html>",
        )
        self.assertEqual(rec_explicit["title"], "Custom Reviewer Title")

        # Pointer attachment with generic HTML title also upgrades
        html_file = self.tmp / "doc.html"
        html_file.write_text("<html><head><title>Pointer Title</title></head><body></body></html>", encoding="utf-8")
        rec_ptr, _ = self.store.add_attachment(
            "wp-ew5", "wp-ew5.5", title="HTML design", kind="design",
            file_path=str(html_file), allowed_roots=[self.tmp],
        )
        self.assertEqual(rec_ptr["title"], "Pointer Title")


if __name__ == "__main__":
    unittest.main(verbosity=2)