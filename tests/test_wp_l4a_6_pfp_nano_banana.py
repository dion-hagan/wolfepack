#!/usr/bin/env python3
"""Hermetic tests for wp-l4a.6: real $0 Antigravity Nano Banana CLI + ffmpeg libwebp fallback.

All `agy` invocations are mocked (`subprocess.run`). The only optional live binary
check is a tiny synthetic 2x2 PNG -> 512x512 WebP conversion through `ffmpeg` if
`ffmpeg` is installed on PATH (never touches network, `agy`, or live `~/.wolfepack`).
"""
from __future__ import annotations

import builtins
import json
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import avatar_pipeline as _ap  # noqa: E402
import avatar_routes as _ar  # noqa: E402

#: Minimal structurally valid WebP bytes for mocked encoder checks.
_STUB_WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 28


def _make_tiny_png(width: int = 2, height: int = 2) -> bytes:
    """Build a valid uncompressed RGB PNG using only Python stdlib."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + (b"\x33\x66\x99" * width) for _ in range(height))
    idat = zlib.compress(raw_rows)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _completed(returncode: int = 0, stdout: bytes = b"", stderr: bytes = b"") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class _RecordingHandler:
    def __init__(self):
        self.calls: list[tuple[int, dict]] = []

    def _json(self, status: int, body: dict) -> None:
        self.calls.append((status, body))


class _L4a6Base(unittest.TestCase):
    _ENV_KEYS = (
        "WOLFEPACK_AVATARS_DIR",
        "WOLFEPACK_AVATAR_CONFIG_PATH",
        "WOLFEPACK_NANO_BANANA_ARGS",
        "WOLFEPACK_AGY_BIN",
        "WOLFE_AGY_BIN",
    )

    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in self._ENV_KEYS}
        tmp = tempfile.TemporaryDirectory(prefix="wp-l4a-6-")
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name).resolve()
        os.environ["WOLFEPACK_AVATARS_DIR"] = str(self.tmp / "avatars")
        os.environ["WOLFEPACK_AVATAR_CONFIG_PATH"] = str(self.tmp / "avatar-config.json")
        for key in self._ENV_KEYS[2:]:
            os.environ.pop(key, None)
        self.addCleanup(self._restore_env)
        _ap.reset_rate_limit_state()
        self.addCleanup(_ap.reset_rate_limit_state)

    def _restore_env(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class TestNanoBananaCliInvocation(_L4a6Base):
    def test_default_generator_uses_real_agy_flags_and_stdin_prompt(self):
        generated_webp = self.tmp / "generated.webp"
        generated_webp.write_bytes(_STUB_WEBP)
        out_path = self.tmp / "out.webp"
        payload = json.dumps({"result": str(generated_webp)}).encode("utf-8")

        with mock.patch.object(_ap, "_find_agy_bin", return_value="agy-mock"), \
                mock.patch.object(_ap.subprocess, "run", return_value=_completed(0, stdout=payload)) as run:
            res = _ap.default_generator("Editorial portrait of a wolf", out_path, 512)

        self.assertIs(res["ok"], True)
        self.assertEqual(res["provider"], _ap.PROVIDER_NANO_BANANA)
        self.assertEqual(res["encoder"], "passthrough")
        self.assertTrue(out_path.is_file())
        self.assertEqual(out_path.read_bytes(), _STUB_WEBP)
        # External generated file must NOT be deleted when staging work_dir is cleaned up.
        self.assertTrue(generated_webp.is_file())

        self.assertEqual(run.call_count, 1)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "agy-mock")
        self.assertNotIn("image", cmd)
        self.assertNotIn("generate", cmd)
        self.assertEqual(cmd[cmd.index("--mode") + 1], "accept-edits")
        self.assertEqual(cmd[cmd.index("--input-format") + 1], "text")
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "json")
        self.assertNotIn("--print-timeout", cmd)
        self.assertIn("--dangerously-skip-permissions", cmd)
        self.assertIs(run.call_args.kwargs.get("shell"), False)

        stdin_text = run.call_args.kwargs["input"].decode("utf-8")
        self.assertIn("image-generator", stdin_text)
        self.assertIn("Nano Banana", stdin_text)
        self.assertIn("Do NOT call OpenRouter", stdin_text)
        self.assertIn("Editorial portrait of a wolf", stdin_text)

    def test_auth_error_maps_to_503_unavailable(self):
        out_path = self.tmp / "out.webp"
        with mock.patch.object(_ap, "_find_agy_bin", return_value="agy-mock"), \
                mock.patch.object(
                    _ap.subprocess, "run",
                    return_value=_completed(1, stderr=b"Error: not logged in. Please run `agy login`."),
                ):
            res = _ap.default_generator("brief", out_path, 512)

        self.assertIs(res["ok"], False)
        self.assertEqual(res["code"], "nano_banana_unavailable")
        handler = _RecordingHandler()
        _ar._send_pipeline_error(handler, res)
        self.assertEqual(handler.calls[0][0], 503)

    def test_env_override_still_blocks_paid_providers(self):
        for bad in ("openrouter", "openai", "replicate", "stability", "midjourney"):
            with self.subTest(bad=bad):
                os.environ["WOLFEPACK_NANO_BANANA_ARGS"] = json.dumps(["--model", bad])
                with self.assertRaises(_ap.AvatarProviderForbiddenError):
                    _ap._nano_banana_args()


class TestGeneratedImagePathParsing(_L4a6Base):
    def _run_with_stdout(self, stdout_text: str):
        out_path = self.tmp / "out.webp"
        with mock.patch.object(_ap, "_find_agy_bin", return_value="agy-mock"), \
                mock.patch.object(
                    _ap.subprocess, "run",
                    return_value=_completed(0, stdout=stdout_text.encode("utf-8")),
                ):
            return _ap.default_generator("brief", out_path, 512), out_path

    def test_plain_path_with_quotes_and_backticks(self):
        img = self.tmp / "portrait.webp"
        img.write_bytes(_STUB_WEBP)
        res, out_path = self._run_with_stdout(f"Saved at `{img}`")
        self.assertIs(res["ok"], True)
        self.assertEqual(out_path.read_bytes(), _STUB_WEBP)

    def test_file_uri_output(self):
        subdir = self.tmp / "sub dir"
        subdir.mkdir(parents=True, exist_ok=True)
        img = subdir / "portrait.webp"
        img.write_bytes(_STUB_WEBP)
        uri = img.as_uri()
        res, out_path = self._run_with_stdout(json.dumps({"response": f"Done: {uri}"}))
        self.assertIs(res["ok"], True)
        self.assertEqual(out_path.read_bytes(), _STUB_WEBP)

    def test_nested_json_output(self):
        img = self.tmp / "nested.webp"
        img.write_bytes(_STUB_WEBP)
        payload = json.dumps({"meta": {"file_path": str(img)}, "status": "ok"})
        res, out_path = self._run_with_stdout(payload)
        self.assertIs(res["ok"], True)
        self.assertEqual(out_path.read_bytes(), _STUB_WEBP)

    def test_missing_file_returns_503_unavailable(self):
        missing = self.tmp / "does-not-exist.png"
        res, out_path = self._run_with_stdout(str(missing))
        self.assertIs(res["ok"], False)
        self.assertEqual(res["code"], "nano_banana_unavailable")
        self.assertFalse(out_path.exists())
        handler = _RecordingHandler()
        _ar._send_pipeline_error(handler, res)
        self.assertEqual(handler.calls[0][0], 503)

    def test_invalid_extension_returns_503_unavailable(self):
        bad = self.tmp / "not-an-image.txt"
        bad.write_text("hello", encoding="utf-8")
        res, out_path = self._run_with_stdout(str(bad))
        self.assertIs(res["ok"], False)
        self.assertEqual(res["code"], "nano_banana_unavailable")
        self.assertFalse(out_path.exists())

    def test_traversal_path_is_rejected_with_503(self):
        valid, reason = _ap._validate_image_candidate(str(self.tmp / ".." / "evil.png"))
        self.assertIsNone(valid)
        self.assertIn("traversal", reason.lower())

        res, _ = self._run_with_stdout(str(self.tmp / ".." / "evil.png"))
        self.assertIs(res["ok"], False)
        self.assertEqual(res["code"], "nano_banana_unavailable")

    def test_empty_image_file_returns_503_unavailable(self):
        empty = self.tmp / "empty.png"
        empty.write_bytes(b"")
        res, _ = self._run_with_stdout(str(empty))
        self.assertIs(res["ok"], False)
        self.assertEqual(res["code"], "nano_banana_unavailable")

    def test_oversized_image_file_returns_503_unavailable(self):
        huge = self.tmp / "huge.png"
        huge.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        with mock.patch.object(_ap, "_MAX_RAW_IMAGE_BYTES", 16):
            valid, reason = _ap._validate_image_candidate(str(huge))
            self.assertIsNone(valid)
            self.assertIn("size limit", reason.lower())
            res, out_path = self._run_with_stdout(str(huge))
        self.assertIs(res["ok"], False)
        self.assertEqual(res["code"], "nano_banana_unavailable")
        self.assertFalse(out_path.exists())

    def test_symlink_image_candidate_is_rejected_with_503(self):
        target = self.tmp / "real.webp"
        target.write_bytes(_STUB_WEBP)
        link = self.tmp / "link.webp"
        link.write_bytes(_STUB_WEBP)

        real_is_symlink = pathlib.Path.is_symlink

        def _fake_is_symlink(p: pathlib.Path) -> bool:
            if p == link:
                return True
            return real_is_symlink(p)

        with mock.patch.object(pathlib.Path, "is_symlink", autospec=True, side_effect=_fake_is_symlink):
            valid, reason = _ap._validate_image_candidate(str(link))
            self.assertIsNone(valid)
            self.assertIn("symlink", reason.lower())

            res, out_path = self._run_with_stdout(str(link))
        self.assertIs(res["ok"], False)
        self.assertEqual(res["code"], "nano_banana_unavailable")
        self.assertFalse(out_path.exists())
        handler = _RecordingHandler()
        _ar._send_pipeline_error(handler, res)
        self.assertEqual(handler.calls[0][0], 503)

    def test_relative_filename_resolves_against_work_dir(self):
        out_path = self.tmp / "out.webp"
        payload = json.dumps({"result": "portrait.webp"}).encode("utf-8")

        def _fake_run(cmd, **kwargs):
            cwd = pathlib.Path(kwargs["cwd"])
            (cwd / "portrait.webp").write_bytes(_STUB_WEBP)
            return _completed(0, stdout=payload)

        with mock.patch.object(_ap, "_find_agy_bin", return_value="agy-mock"), \
                mock.patch.object(_ap.subprocess, "run", side_effect=_fake_run):
            res = _ap.default_generator("brief", out_path, 512)

        self.assertIs(res["ok"], True, res)
        self.assertEqual(res["encoder"], "passthrough")
        self.assertEqual(out_path.read_bytes(), _STUB_WEBP)


class TestFfmpegWebpFallback(_L4a6Base):
    def _block_pillow(self):
        real_import = builtins.__import__

        def _fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "PIL" or name.startswith("PIL."):
                raise ImportError("PIL blocked for hermetic fallback test")
            return real_import(name, globals, locals, fromlist, level)

        return mock.patch.object(builtins, "__import__", side_effect=_fake_import)

    def test_encode_webp_falls_back_to_ffmpeg_with_explicit_argv(self):
        raw_png = self.tmp / "raw.png"
        raw_png.write_bytes(_make_tiny_png())
        out_webp = self.tmp / "out.webp"

        def _fake_which(tool: str):
            return "ffmpeg-mock" if tool == "ffmpeg" else None

        def _fake_run(cmd, **kwargs):
            # Write stub WebP to the temp output path (last argv item).
            pathlib.Path(cmd[-1]).write_bytes(_STUB_WEBP)
            return _completed(0)

        with self._block_pillow(), \
                mock.patch.object(_ap.shutil, "which", side_effect=_fake_which), \
                mock.patch.object(_ap.subprocess, "run", side_effect=_fake_run) as run:
            res = _ap._encode_webp(raw_png, out_webp, 512)

        self.assertIs(res["ok"], True)
        self.assertEqual(res["encoder"], "ffmpeg")
        self.assertEqual(out_webp.read_bytes(), _STUB_WEBP)

        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "ffmpeg-mock")
        self.assertEqual(cmd[1:4], ["-y", "-i", str(raw_png)])
        self.assertIn("-vf", cmd)
        self.assertEqual(cmd[cmd.index("-vf") + 1],
                         "scale=512:512:force_original_aspect_ratio=increase,crop=512:512")
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "libwebp")
        self.assertEqual(cmd[cmd.index("-quality") + 1], "88")
        self.assertEqual(cmd[cmd.index("-f") + 1], "webp")
        self.assertIs(run.call_args.kwargs.get("shell"), False)

    def test_encode_webp_reports_unavailable_when_all_encoders_missing(self):
        raw_png = self.tmp / "raw.png"
        raw_png.write_bytes(_make_tiny_png())
        out_webp = self.tmp / "out.webp"

        with self._block_pillow(), \
                mock.patch.object(_ap.shutil, "which", return_value=None):
            res = _ap._encode_webp(raw_png, out_webp, 512)

        self.assertIs(res["ok"], False)
        self.assertEqual(res["code"], "webp_encoder_unavailable")
        self.assertIn("ffmpeg", res["error"].lower())
        self.assertFalse(out_webp.exists())

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed on PATH")
    def test_live_ffmpeg_libwebp_encodes_tiny_png(self):
        real_ffmpeg = shutil.which("ffmpeg")
        raw_png = self.tmp / "tiny.png"
        raw_png.write_bytes(_make_tiny_png(4, 4))
        out_webp = self.tmp / "tiny.webp"

        def _only_ffmpeg(tool: str):
            return real_ffmpeg if tool == "ffmpeg" else None

        with self._block_pillow(), \
                mock.patch.object(_ap.shutil, "which", side_effect=_only_ffmpeg):
            res = _ap._encode_webp(raw_png, out_webp, 512)

        self.assertIs(res["ok"], True, res)
        self.assertEqual(res["encoder"], "ffmpeg")
        data = out_webp.read_bytes()
        self.assertEqual(data[:4], b"RIFF")
        self.assertEqual(data[8:12], b"WEBP")
        self.assertGreater(len(data), 16)

    def test_encode_webp_rejects_non_webp_garbage_from_ffmpeg(self):
        raw_png = self.tmp / "raw.png"
        raw_png.write_bytes(_make_tiny_png())
        out_webp = self.tmp / "out.webp"

        def _fake_which(tool: str):
            return "ffmpeg-mock" if tool == "ffmpeg" else None

        def _fake_run(cmd, **kwargs):
            pathlib.Path(cmd[-1]).write_bytes(b"NOT_A_WEBP_FILE_GARBAGE")
            return _completed(0)

        with self._block_pillow(), \
                mock.patch.object(_ap.shutil, "which", side_effect=_fake_which), \
                mock.patch.object(_ap.subprocess, "run", side_effect=_fake_run):
            res = _ap._encode_webp(raw_png, out_webp, 512)

        self.assertIs(res["ok"], False)
        self.assertEqual(res["code"], "webp_encoder_unavailable")
        self.assertFalse(out_webp.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
