"""Hermetic unit tests for wp-1j5.20: recursive & split-GGUF model auto-detect
in scripts/lan-node.py and llama-cpp fallback in scripts/compute-server.py.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
LAN_NODE_PATH = REPO_ROOT / "scripts" / "lan-node.py"
COMPUTE_SERVER_PATH = REPO_ROOT / "scripts" / "compute-server.py"


def _load_mod(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lan_node = _load_mod("lan_node_wp1j520_test", LAN_NODE_PATH)
compute_server = _load_mod("compute_server_wp1j520_test", COMPUTE_SERVER_PATH)


def _touch(path: pathlib.Path, content: bytes = b"gguf") -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


class TestDetectDefaultGgufModel(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_recursive_split_gguf_picks_part_one(self) -> None:
        models_dir = self.root / "models"
        part1 = _touch(
            models_dir
            / "qwen4-35b-a3b"
            / "Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"
        )
        _touch(
            models_dir
            / "qwen4-35b-a3b"
            / "Qwen4-35B-A3B-UD-IQ4_XS-00002-of-00002.gguf"
        )
        result = lan_node.detect_default_gguf_model(models_dir)
        self.assertEqual(pathlib.Path(result), part1)

    def test_skips_mmproj_files_even_when_alphabetically_first(self) -> None:
        models_dir = self.root / "models"
        _touch(models_dir / "mmproj-F16.gguf")
        _touch(models_dir / "aaa-model-mmproj-bf16.gguf")
        _touch(models_dir / "sub" / "MMPROJ-model-q8.GGUF")
        real_model = _touch(models_dir / "sub" / "z-model.gguf")
        result = lan_node.detect_default_gguf_model(models_dir)
        self.assertEqual(pathlib.Path(result), real_model)

    def test_only_mmproj_returns_empty(self) -> None:
        models_dir = self.root / "models"
        _touch(models_dir / "mmproj-F16.gguf")
        _touch(models_dir / "nested" / "Qwen4-mmproj-BF16.gguf")
        self.assertEqual(lan_node.detect_default_gguf_model(models_dir), "")

    def test_skips_secondary_shards_when_part_one_absent(self) -> None:
        models_dir = self.root / "models"
        _touch(models_dir / "model-00002-of-00003.gguf")
        _touch(models_dir / "nested" / "model-00003-of-00003.GGUF")
        _touch(models_dir / "nested" / "model-00000-of-00002.gguf")
        _touch(models_dir / "nested" / "model-00001-of-00000.gguf")
        self.assertEqual(lan_node.detect_default_gguf_model(models_dir), "")

    def test_single_file_flat_and_nested(self) -> None:
        nested_dir = self.root / "nested_only"
        nested_model = _touch(nested_dir / "sub" / "model.gguf")
        self.assertEqual(
            pathlib.Path(lan_node.detect_default_gguf_model(nested_dir)), nested_model
        )

        mixed_dir = self.root / "mixed"
        flat_model = _touch(mixed_dir / "top.gguf")
        _touch(mixed_dir / "sub" / "aaa.gguf")
        _touch(mixed_dir / "aaa-00001-of-00002.gguf")
        # Top-level single-file wins deterministically over split or nested files.
        self.assertEqual(
            pathlib.Path(lan_node.detect_default_gguf_model(mixed_dir)), flat_model
        )

    def test_ignores_hidden_and_non_gguf_files(self) -> None:
        models_dir = self.root / "models"
        _touch(models_dir / ".hidden.gguf")
        _touch(models_dir / ".hidden_dir" / "model.gguf")
        _touch(models_dir / "README.md")
        _touch(models_dir / "model.gguf.part")
        _touch(models_dir / "model.bin")
        (models_dir / "dir_named.gguf").mkdir(parents=True, exist_ok=True)
        self.assertEqual(lan_node.detect_default_gguf_model(models_dir), "")

    def test_case_insensitive_gguf_suffix_and_split_regex(self) -> None:
        models_dir = self.root / "models"
        part1 = _touch(models_dir / "sub" / "Model-00001-OF-00002.GGUF")
        _touch(models_dir / "sub" / "Model-00002-OF-00002.GGUF")
        self.assertEqual(pathlib.Path(lan_node.detect_default_gguf_model(models_dir)), part1)

    def test_custom_models_dir_does_not_fall_back_to_hf_cache(self) -> None:
        empty_models = self.root / "custom_empty"
        empty_models.mkdir()
        hf_cache = self.root / "hf_hub"
        _touch(hf_cache / "models--org--repo" / "snapshots" / "abc123" / "model.gguf")
        self.assertEqual(
            lan_node.detect_default_gguf_model(empty_models, hf_cache_dir=hf_cache), ""
        )

    def test_hf_cache_fallback_when_default_models_dir_empty(self) -> None:
        fake_home = self.root / "fake_home"
        fake_home.mkdir()
        hf_cache = self.root / "hf_hub"
        _touch(hf_cache / "loose-top.gguf")
        _touch(hf_cache / "models--org--repo" / "snapshots" / "abc123" / "mmproj-F16.gguf")
        _touch(
            hf_cache
            / "models--org--repo"
            / "snapshots"
            / "abc123"
            / "model-00002-of-00002.gguf"
        )
        snap_part1 = _touch(
            hf_cache
            / "models--org--repo"
            / "snapshots"
            / "abc123"
            / "model-00001-of-00002.gguf"
        )
        with mock.patch.object(lan_node.pathlib.Path, "home", return_value=fake_home):
            result = lan_node.detect_default_gguf_model(hf_cache_dir=hf_cache)
        self.assertEqual(pathlib.Path(result), snap_part1)

    def test_hf_cache_default_home_path_when_no_args(self) -> None:
        fake_home = self.root / "fake_home"
        snap = _touch(
            fake_home
            / ".cache"
            / "huggingface"
            / "hub"
            / "models--org--repo"
            / "snapshots"
            / "rev1"
            / "model.gguf"
        )
        with mock.patch.object(lan_node.pathlib.Path, "home", return_value=fake_home):
            result = lan_node.detect_default_gguf_model()
        self.assertEqual(pathlib.Path(result), snap)

    def test_hf_cache_skips_broken_and_outside_symlinks(self) -> None:
        fake_home = self.root / "fake_home"
        fake_home.mkdir()
        hf_cache = self.root / "hf_hub"
        outside_file = _touch(self.root / "outside.gguf")
        snap_dir = hf_cache / "models--org--repo" / "snapshots" / "abc123"
        snap_dir.mkdir(parents=True)
        blob = _touch(hf_cache / "models--org--repo" / "blobs" / "deadbeef")

        broken_link = snap_dir / "aaa-broken.gguf"
        outside_link = snap_dir / "bbb-outside.gguf"
        inside_link = snap_dir / "ccc-valid.gguf"

        symlinks_supported = True
        try:
            broken_link.symlink_to(snap_dir / "does-not-exist.gguf")
            outside_link.symlink_to(outside_file)
            inside_link.symlink_to(blob)
        except OSError:
            symlinks_supported = False

        if symlinks_supported:
            with mock.patch.object(lan_node.pathlib.Path, "home", return_value=fake_home):
                result = lan_node.detect_default_gguf_model(hf_cache_dir=hf_cache)
            self.assertEqual(pathlib.Path(result), inside_link)
        else:
            # Verify the symlink bounds branch deterministically even on unprivileged Windows.
            target_file = _touch(snap_dir / "aaa-outside-mock.gguf")
            orig_is_symlink = pathlib.Path.is_symlink
            orig_resolve = pathlib.Path.resolve

            def fake_is_symlink(self_path: pathlib.Path) -> bool:
                if self_path == target_file:
                    return True
                return orig_is_symlink(self_path)

            def fake_resolve(self_path: pathlib.Path, strict: bool = False) -> pathlib.Path:
                if self_path == target_file:
                    return outside_file
                return orig_resolve(self_path, strict=strict)

            with (
                mock.patch.object(lan_node.pathlib.Path, "home", return_value=fake_home),
                mock.patch.object(pathlib.Path, "is_symlink", fake_is_symlink),
                mock.patch.object(pathlib.Path, "resolve", fake_resolve),
            ):
                self.assertEqual(
                    lan_node.detect_default_gguf_model(hf_cache_dir=hf_cache), ""
                )


class TestComputeServerGgufFallback(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self._tmp.name)
        env_patcher = mock.patch.dict(
            os.environ, {"WOLFEPACK_HOME": str(self.home)}, clear=False
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _run(self, argv):
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with mock.patch.object(compute_server, "_read_server_token", return_value=(None, None)):
            with redirect_stdout(buf_out), redirect_stderr(buf_err):
                rc = compute_server.main(argv)
        return rc, buf_out.getvalue(), buf_err.getvalue()

    def test_llama_cpp_auto_falls_back_to_detected_gguf(self) -> None:
        detected = str(
            self.home / "models" / "qwen4" / "Qwen4-35B-A3B-00001-of-00002.gguf"
        )
        with mock.patch.object(
            compute_server._ln, "detect_default_gguf_model", return_value=f"  {detected}  "
        ) as detect_mock:
            rc, out, err = self._run(["--engine", "llama-cpp", "--dry-run", "--json"])
        self.assertEqual(rc, 0, err)
        detect_mock.assert_called_once_with()
        payload = json.loads(out)
        self.assertEqual(payload["model"], detected)
        self.assertEqual(payload["command"][payload["command"].index("-m") + 1], detected)

    def test_llama_cpp_missing_model_error_mentions_howl_node_init(self) -> None:
        with mock.patch.object(
            compute_server._ln, "detect_default_gguf_model", return_value=""
        ):
            rc, out, _err = self._run(["--engine", "llama-cpp", "--dry-run", "--json"])
        self.assertEqual(rc, 2)
        error_msg = json.loads(out)["error"]
        self.assertIn("--model is required", error_msg)
        self.assertIn("howl node init", error_msg)
        self.assertNotIn("lan-node.py init", error_msg)

    def test_non_llama_cpp_does_not_auto_fallback_to_gguf(self) -> None:
        with mock.patch.object(
            compute_server._ln,
            "detect_default_gguf_model",
            return_value="/models/should-not-be-used.gguf",
        ) as detect_mock:
            rc, out, _err = self._run(["--engine", "vllm", "--dry-run", "--json"])
        self.assertEqual(rc, 2)
        detect_mock.assert_not_called()
        error_msg = json.loads(out)["error"]
        self.assertIn("howl node init", error_msg)
        self.assertNotIn("lan-node.py init", error_msg)


if __name__ == "__main__":
    unittest.main()
