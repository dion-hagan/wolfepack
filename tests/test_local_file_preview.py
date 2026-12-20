#!/usr/bin/env python3
"""Hermetic tests for the local file preview endpoint (Bead wp-duh).

Covers:
1. ``_parse_local_file_path`` unit behaviour: file:// URIs (drive + POSIX,
   percent-decoded, ``#L10-L20`` line fragments stripped by urlparse), raw
   Windows drive paths, and rejections for empty/whitespace/NUL input, ``..``
   traversal (unconditional, before realpath), UNC / protocol-relative /
   double-encoded network paths, remote file hosts and relative paths.
2. ``_is_sensitive_local_file`` denylist: .env and .env.* variants (only
   .env.example / .env.sample survive), key/cert/keystore extensions, SSH
   identity material, secret/credential/private-key substrings, auth dotfiles
   (.netrc/.npmrc/.pypirc/...) and blocked ancestor directories (.ssh, .aws,
   .gnupg, .kube, .docker, .vault-token, anything under .git/).
3. ``_is_allowed_local_file_type``: the extension allowlist, extensionless
   basenames (Makefile, Dockerfile, .gitignore, go.mod, ...), case
   insensitivity, and rejection of binaries/unknown types (.exe, .zip, .jpg,
   extensionless junk).
4. ``GET /api/local-file`` over a real ephemeral :0 WolfeDenServer: markdown
   and code files inside the project root_cwd and extra_dirs with exact JSON
   fields and no-store/nosniff headers; .env.example/.env.sample serve 200;
   secrets, .git/config, outside-root and traversal targets, UNC/network
   paths, symlink escapes (mocked realpath plus real os.symlink when
   permitted), directories, missing files (404), binary (415), oversize
   (413), disallowed types (403) and DEMO_MODE (403) all fail closed; plus
   guarantees that no allowed root ever references live home state and the
   file roots never drift from the image roots.
5. Frontend static invariants in packages/wolfeden/index.html: the
   #localFileModal* DOM ids and the el registry, the dialog role/aria-modal
   attributes, the md-file-link pill and modal CSS for the dark and light
   themes, the Escape-key close order (image lightbox first, report modal
   second, local file modal third) and file hygiene (no BOM, LF only).
6. Live Node.js execution of the code extracted verbatim from index.html:
   ``node --check`` over every inline <script> block; parseLocalFileLines
   and resolveLocalFileHref units; renderMarkdown file-link interception
   and the XSS audit (hostile labels, quote breakouts, remote/traversal/
   javascript: targets); the pure modal body helpers (byte formatting,
   extension mapping, line-numbered code view, error states); and the
   modal controller driven through a simulated DOM (open/fetch/render,
   Raw toggle + scroll, copy path, close + backdrop, 403 error state and
   the stale async race guard).

All state is sandboxed by tests._isolation.install_test_sandbox() plus a
per-test TemporaryDirectory and a per-test projects store: the live
~/.claude, ~/.wolfepack and ~/.gemini are never read or written. The Node
runners read index.html and execute throwaway JS files inside per-test
TemporaryDirectories; no server is started for them.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import shutil
import subprocess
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
INDEX_HTML = WOLFEDEN_DIR / "index.html"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox, is_under_live_home_state  # noqa: E402

install_test_sandbox()

import projects as _projects  # noqa: E402
import server as _server  # noqa: E402


# Known-good text payloads: the endpoint decodes UTF-8 and re-emits it in JSON,
# so exact-equality assertions prove the decode is lossless for valid UTF-8
# (including the multi-byte characters below) and that size_bytes/line_count
# describe exactly these bytes.
MD_TEXT = "# Preview\n\nSecond line with héllo — wörld.\n"
PY_TEXT = "def greet(name):\n    return f\"hello {name}\"\n"


def _file_url(path_str) -> str:
    """Build a /api/local-file URL with the path percent-encoded for the wire."""
    return "/api/local-file?path=" + urllib.parse.quote(str(path_str), safe="")


def _file_uri(path) -> str:
    """Build a file:/// URI from a native path (drive or POSIX), slash-normalised."""
    s = str(path).replace("\\", "/")
    if not s.startswith("/"):
        s = "/" + s
    return "file://" + s


def _extract_inline_js(html: str) -> str:
    """Concatenate every inline <script> block body (same style as wp-z20)."""
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


# ---------------------------------------------------------------------------
# 1. _parse_local_file_path unit tests
# ---------------------------------------------------------------------------


class TestParseLocalFilePathUnit(unittest.TestCase):
    def test_posix_file_uri_percent_decoded(self) -> None:
        with mock.patch("os.path.isabs", return_value=True):
            self.assertEqual(
                _server._parse_local_file_path("file:///Users/alice/my%20notes.md"),
                "/Users/alice/my notes.md",
            )

    def test_windows_drive_file_uri_strips_leading_slash(self) -> None:
        # The drive-letter regex makes C:/... absolute on any platform.
        self.assertEqual(
            _server._parse_local_file_path("file:///C:/code/my%20notes.md"),
            "C:/code/my notes.md",
        )

    def test_file_uri_line_fragment_is_stripped(self) -> None:
        # urlparse splits "#L10-L20" off into .fragment, so the previewed path
        # is the clean file path.
        self.assertEqual(
            _server._parse_local_file_path("file:///C:/code/notes.md#L10-L20"),
            "C:/code/notes.md",
        )
        with mock.patch("os.path.isabs", return_value=True):
            self.assertEqual(
                _server._parse_local_file_path("file:///Users/dion/notes.md#L3"),
                "/Users/dion/notes.md",
            )

    def test_raw_drive_letter_paths_are_absolute(self) -> None:
        self.assertEqual(_server._parse_local_file_path("C:/code/x.py"), "C:/code/x.py")
        self.assertEqual(_server._parse_local_file_path("C:\\code\\x.py"), "C:\\code\\x.py")

    def test_empty_and_whitespace_rejected(self) -> None:
        for bad in ("", "   ", "\t\n "):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    _server._parse_local_file_path(bad)

    def test_nul_and_percent00_rejected(self) -> None:
        for bad in ("\x00notes.md", "C:/a\x00b.md", "C:/a%00b.md", "file:///C:/a%00b.md"):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    _server._parse_local_file_path(bad)

    def test_non_string_rejected(self) -> None:
        for bad in (None, 123, pathlib.Path("C:/code/x.py")):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    _server._parse_local_file_path(bad)

    def test_relative_paths_rejected(self) -> None:
        for bad in ("../notes.md", "notes.md", "./notes.md", "sub/notes.md"):
            with self.subTest(bad=bad):
                with self.assertRaises(PermissionError):
                    _server._parse_local_file_path(bad)

    def test_traversal_rejected_before_anything_else(self) -> None:
        # Unconditional ".." rejection with the traversal message, regardless
        # of whether the target exists or sits inside an allowed root.
        cases = (
            "C:/a/../b.md",
            "C:\\a\\..\\b.md",
            "file:///C:/a/../b.md",
            "file:///C:/a/..%2Fb.md",  # percent-encoded segment inside a file URI
            "C:/..",
        )
        for bad in cases:
            with self.subTest(bad=bad):
                with self.assertRaises(PermissionError) as ctx:
                    _server._parse_local_file_path(bad)
                self.assertEqual(str(ctx.exception), "path traversal is not allowed")

    def test_traversal_rejected_on_posix_style_paths(self) -> None:
        with mock.patch("os.path.isabs", return_value=True):
            with self.assertRaises(PermissionError):
                _server._parse_local_file_path("/Users/a/../b.md")

    def test_remote_file_host_rejected(self) -> None:
        with self.assertRaises(PermissionError):
            _server._parse_local_file_path("file://evil-host/share/a.md")

    def test_unc_and_protocol_relative_rejected(self) -> None:
        for bad in ("\\\\evil\\share\\a.md", "//evil/share/a.md"):
            with self.subTest(bad=bad):
                with self.assertRaises(PermissionError):
                    _server._parse_local_file_path(bad)

    def test_double_encoded_unc_rejected(self) -> None:
        # One decode leaves //evil/... which the post-unquote re-check must catch.
        with self.assertRaises(PermissionError):
            _server._parse_local_file_path("%2F%2Fevil/share/a.md")

    def test_localhost_double_slash_network_path_rejected(self) -> None:
        with self.assertRaises(PermissionError):
            _server._parse_local_file_path("file://localhost//evil/share/a.md")


# ---------------------------------------------------------------------------
# 2. _is_sensitive_local_file unit tests
# ---------------------------------------------------------------------------


class TestSensitiveLocalFileUnit(unittest.TestCase):
    def test_env_files_denied_except_examples(self) -> None:
        for name in (".env", ".env.local", ".env.production", ".env.backup",
                     "prod.env", "staging.env", ".ENV", ".ENV.LOCAL", "C:/repo/.env"):
            with self.subTest(name=name):
                self.assertTrue(_server._is_sensitive_local_file(name), name)
        for name in (".env.example", ".env.sample",
                     "C:/repo/.env.example", "C:/repo/sub/.env.sample"):
            with self.subTest(name=name):
                self.assertFalse(_server._is_sensitive_local_file(name), name)

    def test_key_and_cert_extensions_denied(self) -> None:
        for name in ("server.pem", "priv.key", "cert.p12", "cert.pfx", "cert.jks",
                     "cert.keystore", "cert.pkcs12", "key.ppk", "vault.kdbx",
                     "tunnel.ovpn", "api.token", "SERVER.PEM", "tls.KEY"):
            with self.subTest(name=name):
                self.assertTrue(_server._is_sensitive_local_file(name), name)

    def test_ssh_identity_material_denied(self) -> None:
        for name in ("id_rsa", "id_rsa.pub", "id_ed25519", "id_ecdsa", "id_dsa",
                     "authorized_keys", "known_hosts", "deploy_rsa",
                     "host_ed25519", "sign_ecdsa", "gcp_key.json", "ID_RSA"):
            with self.subTest(name=name):
                self.assertTrue(_server._is_sensitive_local_file(name), name)

    def test_secret_credential_substrings_denied(self) -> None:
        for name in ("credentials.json", "aws_credentials.txt", "secrets.yaml",
                     "my_secret.md", "private_key.md", "privatekey.txt",
                     "Secrets.Final"):
            with self.subTest(name=name):
                self.assertTrue(_server._is_sensitive_local_file(name), name)

    def test_auth_files_denied(self) -> None:
        for name in (".netrc", "_netrc", ".npmrc", ".pypirc", ".htpasswd",
                     "shadow", "passwd", "master.key", "token.json",
                     "tokens.json", "auth.json", "service-account.json",
                     "C:/Users/x/.npmrc"):
            with self.subTest(name=name):
                self.assertTrue(_server._is_sensitive_local_file(name), name)

    def test_blocked_directories_denied(self) -> None:
        for path in ("C:/Users/u/.ssh/config", "C:/Users/u/.ssh/id_rsa",
                     "/home/u/.aws/credentials", "/home/u/.gnupg/secring.gpg",
                     "C:/repo/.kube/config", "C:/repo/.docker/config.json",
                     "/home/u/.vault-token", "C:/repo/.vault-token"):
            with self.subTest(path=path):
                self.assertTrue(_server._is_sensitive_local_file(path), path)

    def test_git_directory_denied_but_git_dotfiles_allowed(self) -> None:
        for path in ("C:/repo/.git/config", "C:/repo/.git/HEAD",
                     "C:/repo/.git/credentials", "/repo/.git/modules/x/config"):
            with self.subTest(path=path):
                self.assertTrue(_server._is_sensitive_local_file(path), path)
        for path in ("C:/repo/.gitignore", "C:/repo/.gitattributes",
                     "C:/repo/sub/.gitignore"):
            with self.subTest(path=path):
                self.assertFalse(_server._is_sensitive_local_file(path), path)

    def test_empty_path_denied(self) -> None:
        for path in ("", "/", "\\", None):
            with self.subTest(path=repr(path)):
                self.assertTrue(_server._is_sensitive_local_file(path))

    def test_plain_files_allowed(self) -> None:
        for path in ("README.md", "C:/repo/notes.markdown", "server.py",
                     "app.ts", "config.json", "Makefile", "Dockerfile",
                     "package.json", "main.go", "notes.txt"):
            with self.subTest(path=path):
                self.assertFalse(_server._is_sensitive_local_file(path), path)


# ---------------------------------------------------------------------------
# 3. _is_allowed_local_file_type unit tests
# ---------------------------------------------------------------------------


class TestAllowedLocalFileTypeUnit(unittest.TestCase):
    def test_allowed_extensions(self) -> None:
        for name in ("README.md", "notes.markdown", "notes.mdx", "server.py",
                     "app.ts", "config.json", "data.csv", "page.html",
                     "style.css", "query.graphql", "schema.proto", "main.tf",
                     "script.ps1", "lib.rs", "App.jsx", "notes.txt",
                     "README.MD", "Server.PY"):
            with self.subTest(name=name):
                self.assertTrue(_server._is_allowed_local_file_type(name), name)

    def test_extensionless_basenames_allowed(self) -> None:
        for name in ("Makefile", "Dockerfile", "Jenkinsfile", "Procfile",
                     "Justfile", "Rakefile", "Gemfile", "Brewfile", "README",
                     "LICENSE", "CHANGELOG", "TODO", "makefile", "COPYING",
                     "AUTHORS", "CONTRIBUTING", "NOTICE",
                     ".gitignore", ".gitattributes", ".editorconfig",
                     ".eslintrc", ".prettierrc", ".env.example", ".env.sample",
                     "go.mod", "go.sum", "Cargo.toml", "Cargo.lock",
                     "CMakeLists.txt"):
            with self.subTest(name=name):
                self.assertTrue(_server._is_allowed_local_file_type(name), name)

    def test_disallowed_types_rejected(self) -> None:
        for name in ("app.exe", "archive.zip", "photo.jpg", "movie.mp4",
                     "data.bin", "notes.docx", "setup.msi", "noext",
                     "archive.tar.gz", "binary.dat", ".npmrc", ""):
            with self.subTest(name=name):
                self.assertFalse(_server._is_allowed_local_file_type(name), name)

    def test_env_extension_is_not_a_type(self) -> None:
        # The type gate and the sensitive gate are independent: ".env" fails
        # the type allowlist too (the handler denies it as sensitive first).
        self.assertFalse(_server._is_allowed_local_file_type("secret.env"))
        self.assertFalse(_server._is_allowed_local_file_type("C:/repo/.env"))


# ---------------------------------------------------------------------------
# 4. GET /api/local-file over a real ephemeral server
# ---------------------------------------------------------------------------


class _LocalFileHTTPMixin:
    """Per-test sandbox dirs, an isolated projects store and a :0 server."""

    def _setup_hermetic_server(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name).resolve()
        self.proj_root = self.root / "proj"
        self.proj_root.mkdir(parents=True)
        self.extra_dir = self.root / "extra"
        self.extra_dir.mkdir(parents=True)
        self.default_cwd = self.root / "default_cwd"
        self.default_cwd.mkdir(parents=True)

        self._stack = contextlib.ExitStack()
        # Keep every allowed root deterministic and inside this tempdir.
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.object(_server, "DEFAULT_CWD_OVERRIDE", str(self.default_cwd)))
        # A per-test projects store so registrations never leak between tests.
        self._stack.enter_context(mock.patch.object(
            _projects, "PROJECTS_PATH", str(self.root / "wolfeden-projects.json")))
        self._stack.enter_context(mock.patch.object(
            _projects, "PROJECTS_DIR", str(self.root / "projects-manifests")))
        self._stack.enter_context(mock.patch.dict(os.environ, {
            "WOLFEPACK_PROJECTS_DIR": str(self.root / "projects-manifests"),
        }))

        self.project, _ = _projects.create_project({
            "name": "LocalFileHTTP",
            "root_cwd": str(self.proj_root),
            "extra_dirs": [{"path": str(self.extra_dir)}],
        })

        self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.base_url = "http://127.0.0.1:%d" % self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def _teardown_hermetic_server(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._thread.join(timeout=5)
        finally:
            self._stack.close()
            self._tmp.cleanup()

    def _get_raw(self, url_path: str):
        """Issue a GET; return (status, headers, body_bytes)."""
        req = urllib.request.Request(self.base_url + url_path, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def _get_file(self, path_str):
        return self._get_raw(_file_url(path_str))

    def _get_json(self, path_str):
        """GET a path and return (status, headers, decoded JSON payload)."""
        status, headers, body = self._get_file(path_str)
        payload = json.loads(body.decode("utf-8")) if body else None
        return status, headers, payload


class TestLocalFileHTTP(_LocalFileHTTPMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_hermetic_server()

    def tearDown(self) -> None:
        self._teardown_hermetic_server()

    # -- happy paths: exact JSON fields and headers ---------------------------

    def test_markdown_in_project_root_serves_exact_json(self) -> None:
        target = self.proj_root / "notes.md"
        target.write_bytes(MD_TEXT.encode("utf-8"))
        status, headers, payload = self._get_json(str(target))
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["path"], os.path.realpath(str(target)))
        self.assertEqual(payload["name"], "notes.md")
        self.assertEqual(payload["ext"], ".md")
        self.assertTrue(payload["is_markdown"])
        self.assertEqual(payload["size_bytes"], len(MD_TEXT.encode("utf-8")))
        self.assertFalse(payload["truncated"])
        self.assertEqual(payload["content"], MD_TEXT)
        self.assertEqual(payload["line_count"], 3)
        self.assertAlmostEqual(payload["mtime"], os.stat(str(target)).st_mtime, delta=1e-6)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("application/json", headers.get("Content-Type", ""))

    def test_code_file_in_project_root_is_not_markdown(self) -> None:
        target = self.proj_root / "server.py"
        target.write_bytes(PY_TEXT.encode("utf-8"))
        status, headers, payload = self._get_json(str(target))
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["name"], "server.py")
        self.assertEqual(payload["ext"], ".py")
        self.assertFalse(payload["is_markdown"])
        self.assertEqual(payload["size_bytes"], len(PY_TEXT.encode("utf-8")))
        self.assertFalse(payload["truncated"])
        self.assertEqual(payload["content"], PY_TEXT)
        self.assertEqual(payload["line_count"], 2)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")

    def test_markdown_in_extra_dirs_is_allowed(self) -> None:
        target = self.extra_dir / "README.md"
        target.write_bytes(b"# Extra dir readme\n")
        status, _, payload = self._get_json(str(target))
        self.assertEqual(status, 200)
        self.assertTrue(payload["is_markdown"])
        self.assertEqual(payload["content"], "# Extra dir readme\n")
        self.assertEqual(payload["line_count"], 1)

    def test_mdx_counts_as_markdown_and_txt_does_not(self) -> None:
        mdx = self.proj_root / "guide.mdx"
        mdx.write_bytes(b"# MDX guide\n")
        txt = self.proj_root / "plain.txt"
        txt.write_bytes(b"plain text\n")
        status, _, payload = self._get_json(str(mdx))
        self.assertEqual(status, 200)
        self.assertEqual(payload["ext"], ".mdx")
        self.assertTrue(payload["is_markdown"])
        status, _, payload = self._get_json(str(txt))
        self.assertEqual(status, 200)
        self.assertEqual(payload["ext"], ".txt")
        self.assertFalse(payload["is_markdown"])

    def test_file_uri_with_line_fragment_works(self) -> None:
        target = self.proj_root / "notes.md"
        target.write_bytes(MD_TEXT.encode("utf-8"))
        uri = _file_uri(target) + "#L10-L20"
        status, _, payload = self._get_json(uri)
        self.assertEqual(status, 200)
        self.assertEqual(payload["content"], MD_TEXT)
        self.assertEqual(payload["path"], os.path.realpath(str(target)))

    def test_percent_encoded_uri_with_spaces(self) -> None:
        target = self.proj_root / "my notes.md"
        target.write_bytes(b"spaced content\n")
        status, _, payload = self._get_json(_file_uri(target))
        self.assertEqual(status, 200)
        self.assertEqual(payload["content"], "spaced content\n")

    def test_env_example_and_sample_serve(self) -> None:
        example = self.proj_root / ".env.example"
        example.write_bytes(b"API_KEY=replace-me\n")
        sample = self.proj_root / ".env.sample"
        sample.write_bytes(b"API_KEY=replace-me\n")
        for target, ext in ((example, ".example"), (sample, ".sample")):
            with self.subTest(name=target.name):
                status, _, payload = self._get_json(str(target))
                self.assertEqual(status, 200)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["name"], target.name)
                self.assertEqual(payload["ext"], ext)
                self.assertFalse(payload["is_markdown"])
                self.assertEqual(payload["content"], "API_KEY=replace-me\n")

    # -- sensitive files (403) ---------------------------------------------------

    def test_sensitive_files_inside_root_are_403(self) -> None:
        names = (".env", ".env.local", ".env.production", "key.pem", "tls.key",
                 "id_rsa", "credentials.json", "secrets.yaml", ".npmrc",
                 "auth.json", "prod.env")
        for name in names:
            with self.subTest(name=name):
                target = self.proj_root / name
                target.write_bytes(b"SECRET=do-not-serve\n")
                status, _, payload = self._get_json(str(target))
                self.assertEqual(status, 403)
                self.assertFalse(payload["ok"])
                self.assertIn("sensitive", payload["error"])

    def test_git_config_inside_root_is_403(self) -> None:
        git_dir = self.proj_root / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_bytes(b"[core]\n\tbare = false\n")
        status, _, payload = self._get_json(str(git_dir / "config"))
        self.assertEqual(status, 403)
        self.assertIn("sensitive", payload["error"])

    # -- roots, traversal, network escapes (403) ----------------------------------

    def test_outside_root_is_403_without_existence_oracle(self) -> None:
        outside = self.root / "outside.md"
        outside.write_bytes(b"# outside\n")
        status, _, payload = self._get_json(str(outside))
        self.assertEqual(status, 403)
        self.assertIn("outside", payload["error"])
        # A non-existent outside-root path is 403 too, never 404: the root
        # check runs before any existence check.
        ghost = self.root / "definitely-missing.md"
        status, _, _ = self._get_json(str(ghost))
        self.assertEqual(status, 403)

    def test_traversal_is_403(self) -> None:
        outside = self.root / "outside.md"
        outside.write_bytes(b"# outside\n")
        probe = self.proj_root / ".." / "outside.md"
        status, _, payload = self._get_json(str(probe))
        self.assertEqual(status, 403)
        self.assertIn("traversal", payload["error"])
        # Traversal is unconditional: a missing target is 403, not 404.
        ghost = self.proj_root / ".." / "ghost.md"
        status, _, _ = self._get_json(str(ghost))
        self.assertEqual(status, 403)
        # Mid-path traversal is caught the same way.
        mid = self.proj_root / "sub" / ".." / "outside.md"
        status, _, _ = self._get_json(str(mid))
        self.assertEqual(status, 403)

    def test_relative_paths_are_403(self) -> None:
        for rel in ("notes.md", "./notes.md", "../notes.md", "sub/notes.md"):
            with self.subTest(rel=rel):
                status, _, _ = self._get_json(rel)
                self.assertEqual(status, 403)

    def test_remote_and_network_paths_are_403(self) -> None:
        cases = (
            "file://evil-host/share/README.md",
            "\\\\evil\\share\\README.md",
            "//evil/share/README.md",
            "%2F%2Fevil/share/README.md",  # double-encoded on the wire
            "file://localhost//evil/share/README.md",
        )
        for raw in cases:
            with self.subTest(path=raw):
                status, _, _ = self._get_json(raw)
                self.assertEqual(status, 403)

    def test_sibling_prefix_escape_is_403(self) -> None:
        # "<root>/proj-evil" shares the exact string prefix of the allowed
        # root "<root>/proj" but is a different directory.
        evil_dir = self.root / (self.proj_root.name + "-evil")
        evil_dir.mkdir(parents=True)
        target = evil_dir / "notes.md"
        target.write_bytes(b"# evil twin\n")
        status, _, _ = self._get_json(str(target))
        self.assertEqual(status, 403)

    # -- symlink escapes -----------------------------------------------------------

    def _mocked_realpath(self, mapping):
        """realpath stand-in that rewrites mapped paths and delegates the rest.

        Makes the symlink-escape tests deterministic on Windows, where
        os.symlink usually requires elevated privileges.
        """
        real_fn = os.path.realpath
        norm_map = {os.path.normcase(str(k)): str(v) for k, v in mapping.items()}

        def fake(path, *args, **kwargs):
            try:
                key = os.path.normcase(os.fspath(path))
            except TypeError:
                key = os.path.normcase(str(path))
            if key in norm_map:
                return norm_map[key]
            return real_fn(path, *args, **kwargs)

        return fake

    def test_symlink_to_outside_file_is_403_mocked(self) -> None:
        outside = self.root / "outside.md"
        outside.write_bytes(b"# outside\n")
        link = self.proj_root / "link.md"
        fake = self._mocked_realpath({str(link): str(outside)})
        with mock.patch("os.path.realpath", fake):
            status, _, payload = self._get_file(str(link))
        self.assertEqual(status, 403)
        self.assertIn("outside", json.loads(payload.decode("utf-8"))["error"])

    def test_symlink_to_env_file_is_403_mocked(self) -> None:
        secret = self.proj_root / ".env"
        secret.write_bytes(b"API_KEY=do-not-serve\n")
        link = self.proj_root / "ok.md"
        fake = self._mocked_realpath({str(link): str(secret)})
        with mock.patch("os.path.realpath", fake):
            status, _, payload = self._get_json(str(link))
        self.assertEqual(status, 403)
        self.assertIn("sensitive", payload["error"])

    def test_symlink_escapes_with_real_os_symlink(self) -> None:
        outside = self.root / "real-outside.md"
        outside.write_bytes(b"# outside\n")
        secret = self.proj_root / "real-secret.env"
        secret.write_bytes(b"API_KEY=do-not-serve\n")
        link_out = self.proj_root / "real-out.md"
        link_env = self.proj_root / "real-ok.md"
        try:
            os.symlink(str(outside), str(link_out))
            os.symlink(str(secret), str(link_env))
        except OSError as exc:
            self.skipTest("os.symlink not permitted on this system: %s" % exc)
        try:
            status, _, _ = self._get_file(str(link_out))
            self.assertEqual(status, 403)
            status, _, payload = self._get_file(str(link_env))
            self.assertEqual(status, 403)
            self.assertIn("sensitive", json.loads(payload.decode("utf-8"))["error"])
        finally:
            for link in (link_out, link_env):
                try:
                    link.unlink()
                except OSError:
                    pass

    # -- missing / directory / binary / size cap / demo mode / types ---------------

    def test_missing_file_inside_root_is_404(self) -> None:
        status, _, payload = self._get_json(str(self.proj_root / "nope.md"))
        self.assertEqual(status, 404)
        self.assertFalse(payload["ok"])
        self.assertIn("not found", payload["error"])

    def test_directory_named_like_file_is_403(self) -> None:
        folder = self.proj_root / "folder.md"
        folder.mkdir()
        status, _, payload = self._get_json(str(folder))
        self.assertEqual(status, 403)
        self.assertIn("regular file", payload["error"])

    def test_binary_file_is_415(self) -> None:
        target = self.proj_root / "data.txt"
        target.write_bytes(b"header\x00binary-payload")
        status, _, payload = self._get_json(str(target))
        self.assertEqual(status, 415)
        self.assertFalse(payload["ok"])
        self.assertIn("binary", payload["error"])

    def test_oversize_file_is_413(self) -> None:
        target = self.proj_root / "big.md"
        target.write_bytes(b"x" * (_server.MAX_LOCAL_FILE_BYTES + 16))
        status, _, payload = self._get_json(str(target))
        self.assertEqual(status, 413)
        self.assertFalse(payload["ok"])
        self.assertIn("exceeds", payload["error"])
        self.assertEqual(payload["size_bytes"], _server.MAX_LOCAL_FILE_BYTES + 16)
        self.assertEqual(payload["max_bytes"], _server.MAX_LOCAL_FILE_BYTES)

    def test_size_cap_is_read_dynamically(self) -> None:
        target = self.proj_root / "small.md"
        target.write_bytes(b"tiny\n")
        with mock.patch.object(_server, "MAX_LOCAL_FILE_BYTES", 4):
            status, _, payload = self._get_file(str(target))
        self.assertEqual(status, 413)
        self.assertIn("exceeds", json.loads(payload.decode("utf-8"))["error"])
        status, _, _ = self._get_file(str(target))
        self.assertEqual(status, 200)

    def test_demo_mode_returns_403(self) -> None:
        target = self.proj_root / "demo.md"
        target.write_bytes(b"# demo\n")
        with mock.patch.object(_server, "DEMO_MODE", True):
            status, _, payload = self._get_json(str(target))
        self.assertEqual(status, 403)
        self.assertIn("demo", payload["error"])

    def test_disallowed_types_are_403(self) -> None:
        for name in ("app.exe", "archive.zip", "photo.jpg", "noext", "binary.dat"):
            with self.subTest(name=name):
                target = self.proj_root / name
                target.write_bytes(b"payload")
                status, _, payload = self._get_json(str(target))
                self.assertEqual(status, 403)
                self.assertIn("file type", payload["error"])

    # -- bad requests (400) ---------------------------------------------------------

    def test_bad_requests_return_400(self) -> None:
        cases = {
            "missing_param": "/api/local-file",
            "empty_value": "/api/local-file?path=",
            "whitespace_value": "/api/local-file?path=%20",
            "nul_byte": "/api/local-file?path=%00",
            "double_encoded_nul": "/api/local-file?path=" + urllib.parse.quote("a%00b.md", safe=""),
        }
        for label, url in cases.items():
            with self.subTest(case=label):
                status, _, body = self._get_raw(url)
                self.assertEqual(status, 400)
                payload = json.loads(body.decode("utf-8"))
                self.assertFalse(payload["ok"])
                self.assertIn("error", payload)

    # -- hermetic guarantee ---------------------------------------------------------

    def test_file_roots_match_image_roots_and_exclude_live_home(self) -> None:
        claude_home = self.root / "claude_home"
        claude_home.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"CLAUDE_HOME": str(claude_home)}):
            file_roots = _server._local_file_allowed_roots()
            image_roots = _server._local_image_allowed_roots()
        self.assertTrue(file_roots)
        self.assertEqual(
            [os.path.normcase(r) for r in file_roots],
            [os.path.normcase(r) for r in image_roots],
            "file preview roots must never drift from image roots",
        )
        for r in file_roots:
            self.assertFalse(
                is_under_live_home_state(r),
                "live home state leaked into allowed roots: %s" % r,
            )
        norm_roots = [os.path.normcase(str(r)) for r in file_roots]
        self.assertIn(os.path.normcase(str(self.proj_root)), norm_roots)
        self.assertIn(os.path.normcase(str(self.extra_dir)), norm_roots)
        self.assertIn(
            os.path.normcase(str(pathlib.Path(_server.WOLFEDEN_CONFIG_PATH).parent)),
            norm_roots,
        )


# ---------------------------------------------------------------------------
# 5. Frontend static invariants (index.html)
# ---------------------------------------------------------------------------


class TestLocalFileFrontendStatics(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")

    def test_file_hygiene(self) -> None:
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF line endings")

    def test_local_file_modal_dom_elements_and_registry(self) -> None:
        self.assertIn(
            '<div class="modal-backdrop local-file-modal-backdrop" id="localFileModal" role="dialog" aria-modal="true"',
            self.html,
        )
        for elem_id in (
            "localFileModal",
            "localFileModalName",
            "localFileModalMeta",
            "localFileModalPath",
            "localFileModeToggle",
            "localFileRenderedBtn",
            "localFileRawBtn",
            "localFileCopyPathBtn",
            "localFileCloseBtn",
            "localFileModalStage",
            "localFileModalBody",
        ):
            self.assertIn('id="%s"' % elem_id, self.html)
            self.assertIn(
                '%s: document.getElementById("%s")' % (elem_id, elem_id),
                self.html,
                "el registry is missing %s" % elem_id,
            )

    def test_local_file_css_selectors(self) -> None:
        # Dark/base theme plus the light-theme overrides for the link pill and
        # the modal. The error state is styled through the shared
        # .local-file-state rules: the is-error class itself is emitted by
        # buildLocalFileErrorHtml (asserted below + covered in the JS units);
        # there is no dedicated ".local-file-state.is-error" CSS rule.
        for frag in (
            ".md .md-file-link {",
            ".md-file-link-label {",
            ".modal-backdrop.local-file-modal-backdrop {",
            ".local-file-modal-dialog {",
            ".local-file-modal-stage {",
            ".local-file-modal-body {",
            ".local-file-code-line.is-highlighted {",
            ".local-file-state {",
            ".local-file-state-badge {",
            ':root[data-theme="light"] .modal-backdrop.local-file-modal-backdrop,',
            ':root[data-theme="light"] .md .md-file-link,',
        ):
            self.assertIn(frag, self.html, "missing CSS rule: %s" % frag)
        self.assertIn('class="local-file-state is-error"', self.html)

    def test_escape_closes_lightbox_then_report_then_local_file(self) -> None:
        pattern = (
            r'if \(ev\.key === "Escape"\) \{\s*'
            r'if \(el\.imgLightboxModal && el\.imgLightboxModal\.classList\.contains\("open"\)\) \{ closeImgLightbox\(\); return; \}\s*'
            r'if \(el\.htmlReportModal && el\.htmlReportModal\.classList\.contains\("open"\)\) \{ closeHtmlReportModal\(\); return; \}\s*'
            r'if \(el\.localFileModal && el\.localFileModal\.classList\.contains\("open"\)\) \{ closeLocalFileModal\(\); return; \}'
        )
        self.assertIsNotNone(
            re.search(pattern, self.html),
            "Escape must close the image lightbox first, the HTML report modal "
            "second and the local file modal third",
        )


# ---------------------------------------------------------------------------
# 6. Node-executed JS units over the extracted local-file-preview code
# ---------------------------------------------------------------------------

_JS_LINE_RANGE_HREF = r'''
const assert = require("assert");

// --- parseLocalFileLines: "12" / "12-34" with an optional leading L ---
assert.deepStrictEqual(parseLocalFileLines("10"), { start: 10, end: 10 });
assert.deepStrictEqual(parseLocalFileLines("10-20"), { start: 10, end: 20 });
assert.deepStrictEqual(parseLocalFileLines("L10"), { start: 10, end: 10 });
assert.deepStrictEqual(parseLocalFileLines("L10-L20"), { start: 10, end: 20 });
assert.deepStrictEqual(parseLocalFileLines("l5-12"), { start: 5, end: 12 });
assert.deepStrictEqual(parseLocalFileLines(" 7 "), { start: 7, end: 7 });
assert.deepStrictEqual(parseLocalFileLines("L3-l9"), { start: 3, end: 9 });
["", "0", "20-10", "abc", "L0"].forEach(function (bad) {
  assert.strictEqual(parseLocalFileLines(bad), null, "invalid range must be null: " + JSON.stringify(bad));
});
assert.strictEqual(parseLocalFileLines(null), null);
assert.strictEqual(parseLocalFileLines(undefined), null);

// --- resolveLocalFileHref: accepted file URIs ---
let info = resolveLocalFileHref("file:///C:/code/README.md#L10-L20");
assert.ok(info, "windows drive URI with a line range must be accepted");
assert.strictEqual(info.path, "file:///C:/code/README.md");
assert.strictEqual(info.lineStart, 10);
assert.strictEqual(info.lineEnd, 20);
assert.strictEqual(info.linesAttr, "10-20");

info = resolveLocalFileHref("file:///Users/dion/notes.md#L5");
assert.ok(info, "POSIX file URI must be accepted");
assert.strictEqual(info.path, "file:///Users/dion/notes.md");
assert.strictEqual(info.lineStart, 5);
assert.strictEqual(info.lineEnd, 5);
assert.strictEqual(info.linesAttr, "5");

info = resolveLocalFileHref("file://localhost/tmp/a.py");
assert.ok(info, "localhost authority must be accepted");
assert.strictEqual(info.path, "file://localhost/tmp/a.py");
assert.strictEqual(info.linesAttr, "");

info = resolveLocalFileHref("file:///C:/code/a.md#heading");
assert.ok(info, "a non-line fragment must be accepted");
assert.strictEqual(info.path, "file:///C:/code/a.md");
assert.strictEqual(info.lineStart, 0);
assert.strictEqual(info.lineEnd, 0);
assert.strictEqual(info.linesAttr, "");

// --- resolveLocalFileHref: rejected targets ---
[
  "javascript:alert(1)",
  "data:text/html,<script>",
  "http://example.com",
  "file://evil-host/share/a.md",
  "file://\\server\\share\\a.md",
  "file://localhost//server/share/a.md",
  "file:///\\server\\share\\a.md",
  "file:///C:/a/../b.md",
  "file:///C:/a/%2e%2e/b.md",
  "file:///C:/a%00b.md",
  "",
].forEach(function (bad) {
  assert.strictEqual(resolveLocalFileHref(bad), null, "must reject: " + JSON.stringify(bad));
});

console.log("LOCAL_FILE_LINE_RANGE_OK");
'''

_JS_MARKDOWN_XSS = r'''
const assert = require("assert");

// a. A file:// link with a line range becomes a clickable preview pill.
let html = renderMarkdown("[notes.md](file:///C:/code/README.md#L10-L20)");
assert.ok(html.indexOf('<div class="md">') === 0, "renderMarkdown wraps in div.md: " + html.slice(0, 60));
assert.ok(html.indexOf('<a href="#" class="md-file-link" role="button"') !== -1, "file link pill: " + html);
assert.ok(html.indexOf('data-local-file-path="file:///C:/code/README.md"') !== -1, "path attribute: " + html);
assert.ok(html.indexOf('data-local-file-lines="10-20"') !== -1, "lines attribute: " + html);
assert.ok(html.indexOf('<span class="md-file-link-label">notes.md</span>') !== -1, "label span: " + html);
assert.ok(html.indexOf('href="file:') === -1, "the pill must never link directly to file://");

// b. Hostile label: escaped exactly once, zero live script tags.
html = renderMarkdown('[<script>alert(1)</script> & "x"](file:///C:/code/README.md)');
assert.strictEqual(html.split("<script").length - 1, 0, "zero live <script> tags: " + html);
assert.ok(html.indexOf("&lt;script&gt;") !== -1, "hostile label escaped once");
assert.ok(html.indexOf("&amp;amp;") === -1, "no double-escaped ampersand");
assert.ok(html.indexOf("&amp;") !== -1, "ampersand escaped exactly once");
assert.ok(html.indexOf('data-local-file-path="file:///C:/code/README.md"') !== -1, "the pill still resolves");

// c. Hostile URI: a quote breakout is neutralised inside the attributes.
html = renderMarkdown('[evil](file:///C:/a"onclick="alert(1).md)');
assert.ok(html.indexOf("&quot;onclick=&quot;") !== -1, "quotes escaped in attributes: " + html);
assert.strictEqual(html.indexOf('"onclick='), -1, "no unescaped onclick attribute breakout");
assert.strictEqual(html.indexOf('onclick="'), -1, "no live onclick attribute");
assert.ok(html.indexOf('<a href="#" class="md-file-link"') !== -1, "still a pill with href=#");

// d. Remote hosts and traversal targets stay plain text (no pill).
html = renderMarkdown("[remote](file://evil-host/share/a.md)");
assert.strictEqual(html.indexOf("md-file-link"), -1, "remote host must not become a pill: " + html);
assert.ok(html.indexOf("file://evil-host/share/a.md") !== -1, "remote link left as plain text");

html = renderMarkdown("[dotenv](file:///C:/a/../.env)");
assert.strictEqual(html.indexOf("md-file-link"), -1, "traversal target must not become a pill: " + html);
assert.ok(html.indexOf("file:///C:/a/../.env") !== -1, "traversal link left as plain text");

// e. javascript: links never become anchors at all.
html = renderMarkdown("[click](javascript:alert(1))");
assert.strictEqual(html.split("<a ").length - 1, 0, "no anchors for a javascript: URI: " + html);
assert.strictEqual(html.indexOf("md-file-link"), -1, "no file pill for javascript:");
assert.strictEqual(html.split("<script").length - 1, 0, "no live script tag");

console.log("LOCAL_FILE_MD_XSS_OK");
'''

_JS_MODAL_HELPERS = r'''
const assert = require("assert");

// --- formatLocalFileBytes ---
assert.strictEqual(formatLocalFileBytes(0), "0 B");
assert.strictEqual(formatLocalFileBytes(-5), "0 B");
assert.strictEqual(formatLocalFileBytes(512), "512 B");
assert.strictEqual(formatLocalFileBytes(1023), "1023 B");
assert.strictEqual(formatLocalFileBytes(2048), "2.0 KB");
assert.strictEqual(formatLocalFileBytes(2 * 1024 * 1024), "2.00 MB");
assert.strictEqual(formatLocalFileBytes(3 * 1024 * 1024 * 1024), "3.00 GB");

// --- extToHighlightLang ---
assert.strictEqual(extToHighlightLang(".py"), "python");
assert.strictEqual(extToHighlightLang(".ts"), "typescript");
assert.strictEqual(extToHighlightLang(".md"), "markdown");
assert.strictEqual(extToHighlightLang(".json"), "json");
assert.strictEqual(extToHighlightLang(".PY"), "python");
assert.strictEqual(extToHighlightLang("py"), "python");
assert.strictEqual(extToHighlightLang(".zzz"), "");
assert.strictEqual(extToHighlightLang(null), "");
assert.strictEqual(extToHighlightLang("", "app.ts"), "typescript");

// --- buildLocalFileCodeHtml: line numbers and the highlight range ---
let code = buildLocalFileCodeHtml("alpha\nbeta\ngamma\ndelta", "", { start: 2, end: 3 });
assert.ok(code.indexOf('<div class="local-file-code">') === 0, "code wrap: " + code.slice(0, 60));
assert.strictEqual(code.split('data-line="').length - 1, 4, "four numbered lines");
for (let n = 1; n <= 4; n++) {
  assert.ok(code.indexOf('<span class="local-file-ln">' + n + "</span>") !== -1, "line number " + n);
}
const segments = code.split('<div class="local-file-code-line');
assert.strictEqual(segments.length, 5, "one segment per line div");
assert.strictEqual(segments[1].indexOf("is-highlighted"), -1, "line 1 not highlighted");
assert.ok(segments[2].indexOf("is-highlighted") !== -1, "line 2 highlighted");
assert.ok(segments[3].indexOf("is-highlighted") !== -1, "line 3 highlighted");
assert.strictEqual(segments[4].indexOf("is-highlighted"), -1, "line 4 not highlighted");
assert.strictEqual(code.split("is-highlighted").length - 1, 2, "exactly two highlighted lines");

code = buildLocalFileCodeHtml("alpha\nbeta", "");
assert.strictEqual(code.split("is-highlighted").length - 1, 0, "no range -> no highlight");
code = buildLocalFileCodeHtml("a\r\nb\r\nc", "");
assert.strictEqual(code.split('data-line="').length - 1, 3, "CRLF normalised into 3 lines");

// --- buildLocalFileCodeHtml: XSS safety ---
code = buildLocalFileCodeHtml("<script>alert(1)</script>", "");
assert.strictEqual(code.split("<script").length - 1, 0, "unknown lang: no live script tag");
assert.ok(code.indexOf("&lt;script&gt;alert(1)&lt;/script&gt;") !== -1, "escaped code stays visible");
code = buildLocalFileCodeHtml("<script>alert(1)</script>", "python");
assert.strictEqual(code.split("<script").length - 1, 0, "known lang: the highlighter escapes too");
assert.strictEqual(code.split("<img").length - 1, 0, "no img injection");
assert.ok(code.indexOf("&lt;") !== -1, "angle brackets escaped");

// --- renderLocalFileBodyHtml ---
const mdPayload = { ok: true, is_markdown: true, ext: ".md", name: "notes.md", content: "# Hi\n\nSome **text**.\n" };
let body = renderLocalFileBodyHtml(mdPayload, "rendered", null);
assert.ok(body.indexOf('<div class="local-file-md-view">') === 0, "markdown rendered view: " + body.slice(0, 60));
assert.ok(body.indexOf('<div class="md">') !== -1, "renderMarkdown wrapper inside the view");
assert.ok(body.indexOf("Hi") !== -1, "markdown content visible");

body = renderLocalFileBodyHtml(mdPayload, "raw", { start: 1, end: 1 });
assert.ok(body.indexOf('<div class="local-file-code">') === 0, "raw mode renders the code view");
assert.ok(body.indexOf("is-highlighted") !== -1, "highlight applies in raw mode");

const codePayload = { ok: true, is_markdown: false, ext: ".py", name: "a.py", content: "print('hi')\n" };
body = renderLocalFileBodyHtml(codePayload, "rendered", null);
assert.ok(body.indexOf('<div class="local-file-code">') === 0, "non-markdown never renders the md view");
assert.strictEqual(body.indexOf("local-file-md-view"), -1, "no md view for code files");
body = renderLocalFileBodyHtml(codePayload, "raw", null);
assert.ok(body.indexOf('<div class="local-file-code">') === 0, "non-markdown raw mode is the code view");

const hostileMd = { ok: true, is_markdown: true, ext: ".md", name: "x.md", content: "<script>alert(1)</script> & <img src=x onerror=alert(1)>\n" };
body = renderLocalFileBodyHtml(hostileMd, "rendered", null);
assert.strictEqual(body.split("<script").length - 1, 0, "hostile markdown: no live script tag");
assert.strictEqual(body.split("<img").length - 1, 0, "hostile markdown: no live img tag");
assert.ok(body.indexOf("&lt;script&gt;") !== -1, "hostile markdown escaped once");

// --- buildLocalFileErrorHtml ---
assert.ok(buildLocalFileErrorHtml(403, "sensitive", "file:///a/.env").indexOf("Blocked (403)") !== -1);
assert.ok(buildLocalFileErrorHtml(404, "not found", "").indexOf("Not Found (404)") !== -1);
assert.ok(buildLocalFileErrorHtml(413, "too large", "").indexOf("Too Large (413)") !== -1);
assert.ok(buildLocalFileErrorHtml(415, "binary", "").indexOf("Binary File (415)") !== -1);
assert.ok(buildLocalFileErrorHtml(500, "boom", "").indexOf("Error (500)") !== -1);
assert.ok(buildLocalFileErrorHtml(0, "net", "").indexOf(">Error<") !== -1, "unknown/zero status -> plain Error");

let err = buildLocalFileErrorHtml(403, "<img src=x onerror=alert(1)>", 'C:/a"b.md');
assert.ok(err.indexOf('<div class="local-file-state is-error">') === 0, "error state wrap");
assert.strictEqual(err.split("<img").length - 1, 0, "hostile message escaped");
assert.ok(err.indexOf("&lt;img src=x onerror=alert(1)&gt;") !== -1, "escaped message visible");
assert.ok(err.indexOf("C:/a&quot;b.md") !== -1, "hostile path escaped");
err = buildLocalFileErrorHtml(404, "gone");
assert.strictEqual(err.indexOf("local-file-state-path"), -1, "no path span when reqPath is absent");

console.log("LOCAL_FILE_MODAL_HELPERS_OK");
'''

_JS_CONTROLLER_STUBS = r'''
// --- wp-duh simulated DOM stubs (test harness only) ---
const lfScroll = { calls: 0 };
const lfCopy = { texts: [], timers: [] };
const lfFetchLog = { calls: [] };
let lfFetchImpl = null;
let lfPrevented = 0;
const lfDocClicks = {};

function lfMakeResponse(status, payload) {
  return {
    ok: status >= 200 && status < 300,
    status: status,
    text: function () {
      return Promise.resolve(typeof payload === "string" ? payload : JSON.stringify(payload));
    },
  };
}

function lfMakeEl(name) {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const node = {
    lfName: name,
    style: {},
    textContent: "",
    innerHTML: "",
    scrollTop: 0,
    classList: {
      add: function (c) { classes.add(c); },
      remove: function (c) { classes.delete(c); },
      contains: function (c) { return classes.has(c); },
      toggle: function (c, force) {
        if (force === true) classes.add(c);
        else if (force === false) classes.delete(c);
        else if (classes.has(c)) classes.delete(c);
        else classes.add(c);
        return classes.has(c);
      },
    },
    setAttribute: function (k, v) { attrs[k] = String(v); },
    getAttribute: function (k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    addEventListener: function (type, fn) {
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(fn);
    },
    lfDispatch: function (type, ev) {
      (listeners[type] || []).slice().forEach(function (fn) { fn(ev); });
    },
    scrollIntoView: function () { lfScroll.calls += 1; },
  };
  if (name === "localFileModalBody") {
    node.querySelector = function (sel) {
      if (sel === ".local-file-code-line.is-highlighted" && node.innerHTML.indexOf("is-highlighted") !== -1) {
        return { scrollIntoView: function () { lfScroll.calls += 1; } };
      }
      return null;
    };
  }
  return node;
}

const lfEls = {};
[
  "localFileModal", "localFileModalName", "localFileModalMeta", "localFileModalPath",
  "localFileModeToggle", "localFileRenderedBtn", "localFileRawBtn", "localFileCopyPathBtn",
  "localFileCloseBtn", "localFileModalStage", "localFileModalBody",
].forEach(function (n) { lfEls[n] = lfMakeEl(n); });

global.window = { addEventListener: function () {} };
global.document = {
  addEventListener: function (type, fn) {
    if (!lfDocClicks[type]) lfDocClicks[type] = [];
    lfDocClicks[type].push(fn);
  },
};
global.el = lfEls;
global.copyString = function (text) { lfCopy.texts.push(text); return Promise.resolve(); };
global.fetch = function (url, opts) {
  lfFetchLog.calls.push({ url: url, opts: opts });
  if (lfFetchImpl) return lfFetchImpl(url, opts);
  return Promise.resolve(lfMakeResponse(200, { ok: true, path: url, content: "" }));
};
global.setTimeout = function (fn, ms) { lfCopy.timers.push(fn); return 0; };

function lfMakeLink(path, lines) {
  return {
    getAttribute: function (k) {
      if (k === "data-local-file-path") return path;
      if (k === "data-local-file-lines") return lines;
      return null;
    },
    closest: function (sel) {
      return sel === ".md-file-link[data-local-file-path]" ? this : null;
    },
  };
}

function lfFireDocClick(target) {
  const ev = {
    target: target,
    preventDefault: function () { lfPrevented += 1; },
    stopPropagation: function () {},
  };
  (lfDocClicks.click || []).forEach(function (fn) { fn(ev); });
}

function lfFlush() { return new Promise(function (res) { setImmediate(res); }); }
'''

_JS_CONTROLLER_SCENARIOS = r'''
// --- wp-duh modal controller scenarios (simulated DOM) ---
(async function () {
  try {
    const assert = require("assert");

    // ---------- (a) link click opens the modal, fetches and renders ----------
    lfFetchImpl = function () {
      return Promise.resolve(lfMakeResponse(200, {
        ok: true,
        path: "C:/code/README.md",
        name: "README.md",
        ext: ".md",
        is_markdown: true,
        content: "# Title\nsecond line\nthird line\n",
        size_bytes: 2048,
        line_count: 3,
        truncated: false,
      }));
    };
    lfFireDocClick(lfMakeLink("file:///C:/code/README.md", "2-3"));
    assert.strictEqual(lfPrevented, 1, "click on .md-file-link must preventDefault");
    assert.ok(lfEls.localFileModal.classList.contains("open"), "modal must open on link click");
    assert.strictEqual(lfFetchLog.calls.length, 1, "exactly one fetch issued");
    const calledUrl = lfFetchLog.calls[0].url;
    assert.strictEqual(calledUrl.indexOf("/api/local-file?path="), 0, "fetch hits /api/local-file");
    assert.ok(calledUrl.indexOf(encodeURIComponent("file:///C:/code/README.md")) !== -1, "path percent-encoded: " + calledUrl);
    assert.strictEqual(lfFetchLog.calls[0].opts.headers.Accept, "application/json", "JSON accept header");
    assert.ok(lfEls.localFileModalBody.innerHTML.indexOf("is-loading") !== -1, "loading placeholder while fetching");
    assert.strictEqual(lfEls.localFileModalName.textContent, "README.md", "basename shown immediately");
    await lfFlush();
    let body = lfEls.localFileModalBody.innerHTML;
    assert.ok(body.indexOf('<div class="local-file-md-view">') === 0, "markdown rendered in Rendered mode: " + body.slice(0, 120));
    assert.ok(body.indexOf('<div class="md">') !== -1, "renderMarkdown wrapper present");
    assert.ok(body.indexOf("Title") !== -1, "markdown content visible");
    assert.strictEqual(lfEls.localFileModalPath.textContent, "C:/code/README.md", "canonical server path displayed");
    const meta = lfEls.localFileModalMeta.textContent;
    assert.ok(meta.indexOf("3 lines") !== -1, "line count in meta: " + meta);
    assert.ok(meta.indexOf("2.0 KB") !== -1, "formatted size in meta: " + meta);
    assert.ok(meta.indexOf("L2-L3") !== -1, "line range in meta: " + meta);
    assert.strictEqual(lfEls.localFileModeToggle.style.display, "", "mode toggle visible for markdown");
    assert.ok(lfEls.localFileRenderedBtn.classList.contains("active"), "Rendered button active");
    assert.strictEqual(lfEls.localFileRenderedBtn.getAttribute("aria-selected"), "true");
    assert.strictEqual(lfEls.localFileRawBtn.getAttribute("aria-selected"), "false");
    assert.strictEqual(lfScroll.calls, 0, "no scroll request in rendered mode");

    // ---------- (b) Raw toggle re-renders as code and scrolls ----------
    lfEls.localFileRawBtn.lfDispatch("click", {});
    body = lfEls.localFileModalBody.innerHTML;
    assert.ok(body.indexOf('<div class="local-file-code">') === 0, "raw mode renders the code view: " + body.slice(0, 120));
    assert.strictEqual(body.split("is-highlighted").length - 1, 2, "lines 2-3 highlighted");
    assert.ok(lfEls.localFileRawBtn.classList.contains("active"), "Raw button active");
    assert.ok(!lfEls.localFileRenderedBtn.classList.contains("active"), "Rendered button inactive");
    assert.strictEqual(lfEls.localFileRawBtn.getAttribute("aria-selected"), "true");
    assert.strictEqual(lfEls.localFileRenderedBtn.getAttribute("aria-selected"), "false");
    assert.ok(lfScroll.calls >= 1, "scrollIntoView called for the highlighted range");
    lfEls.localFileRenderedBtn.lfDispatch("click", {});
    body = lfEls.localFileModalBody.innerHTML;
    assert.ok(body.indexOf('<div class="local-file-md-view">') === 0, "switching back re-renders markdown");
    assert.strictEqual(body.indexOf("local-file-code"), -1, "code view gone after switching back");

    // ---------- (c) Copy Path copies the canonical path ----------
    lfEls.localFileCopyPathBtn.lfDispatch("click", {});
    assert.strictEqual(lfCopy.texts.length, 1, "copyString called once");
    assert.strictEqual(lfCopy.texts[0], "C:/code/README.md", "canonical displayPath copied");
    await lfFlush();
    assert.strictEqual(lfEls.localFileCopyPathBtn.textContent, "Copied", "button shows Copied");
    assert.ok(lfEls.localFileCopyPathBtn.classList.contains("copied"), "copied class added");
    assert.strictEqual(lfCopy.timers.length, 1, "reset timer scheduled");
    lfCopy.timers[0]();
    assert.strictEqual(lfEls.localFileCopyPathBtn.textContent, "Copy Path", "button label resets");
    assert.ok(!lfEls.localFileCopyPathBtn.classList.contains("copied"), "copied class removed");

    // ---------- (d) close button and backdrop click ----------
    lfEls.localFileCloseBtn.lfDispatch("click", {});
    assert.ok(!lfEls.localFileModal.classList.contains("open"), "close button closes the modal");
    assert.strictEqual(lfEls.localFileModalBody.innerHTML, "", "body cleared on close");
    lfFireDocClick(lfMakeLink("file:///C:/code/README.md", ""));
    await lfFlush();
    assert.ok(lfEls.localFileModal.classList.contains("open"), "modal reopens on the next link click");
    lfEls.localFileModal.lfDispatch("click", { target: lfEls.localFileModalStage });
    assert.ok(lfEls.localFileModal.classList.contains("open"), "a click inside the dialog does not close");
    lfEls.localFileModal.lfDispatch("click", { target: lfEls.localFileModal });
    assert.ok(!lfEls.localFileModal.classList.contains("open"), "backdrop click closes");

    // ---------- (e) 403 blocked file renders the error state ----------
    lfFetchImpl = function () {
      return Promise.resolve(lfMakeResponse(403, { ok: false, error: "sensitive file type is blocked" }));
    };
    lfFireDocClick(lfMakeLink("file:///C:/repo/.env", ""));
    await lfFlush();
    body = lfEls.localFileModalBody.innerHTML;
    assert.ok(lfEls.localFileModal.classList.contains("open"), "modal stays open on error");
    assert.ok(body.indexOf('<div class="local-file-state is-error">') === 0, "error state rendered: " + body.slice(0, 120));
    assert.ok(body.indexOf("Blocked (403)") !== -1, "403 badge label");
    assert.ok(body.indexOf("sensitive file type is blocked") !== -1, "server error message");
    assert.ok(body.indexOf("file:///C:/repo/.env") !== -1, "requested path shown");
    assert.strictEqual(lfEls.localFileModalMeta.textContent, "403", "meta shows the status");
    assert.strictEqual(lfEls.localFileModeToggle.style.display, "none", "mode toggle hidden on error");
    assert.strictEqual(lfEls.localFileModalName.textContent, ".env", "basename of the blocked file");

    // ---------- (f) stale async race guard ----------
    lfEls.localFileCloseBtn.lfDispatch("click", {});
    let resolveSlowA = null;
    const slowAPromise = new Promise(function (res) { resolveSlowA = res; });
    lfFetchImpl = function (url) {
      if (url.indexOf(encodeURIComponent("file:///C:/code/slow-a.md")) !== -1) {
        return slowAPromise; // resolves only after B has rendered
      }
      return Promise.resolve(lfMakeResponse(200, {
        ok: true, path: "C:/code/fast-b.md", name: "fast-b.md", ext: ".md",
        is_markdown: true, content: "# B content marker\n", size_bytes: 64,
        line_count: 1, truncated: false,
      }));
    };
    lfFireDocClick(lfMakeLink("file:///C:/code/slow-a.md", ""));
    lfFireDocClick(lfMakeLink("file:///C:/code/fast-b.md", ""));
    await lfFlush();
    body = lfEls.localFileModalBody.innerHTML;
    assert.ok(body.indexOf("B content marker") !== -1, "fast file B renders while A is pending");
    assert.strictEqual(lfEls.localFileModalName.textContent, "fast-b.md", "name is B while A pending");
    resolveSlowA(lfMakeResponse(200, {
      ok: true, path: "C:/code/slow-a.md", name: "slow-a.md", ext: ".md",
      is_markdown: true, content: "# A content marker\n", size_bytes: 32,
      line_count: 1, truncated: false,
    }));
    await lfFlush();
    body = lfEls.localFileModalBody.innerHTML;
    assert.ok(body.indexOf("B content marker") !== -1, "the stale A must not overwrite B");
    assert.strictEqual(body.indexOf("A content marker"), -1, "B stays on screen after the late A resolution");
    assert.strictEqual(lfEls.localFileModalName.textContent, "fast-b.md", "name stays B");
    assert.strictEqual(lfEls.localFileModalPath.textContent, "C:/code/fast-b.md", "path stays B");

    console.log("LOCAL_FILE_CONTROLLER_OK");
  } catch (err) {
    console.error(err && err.stack ? err.stack : String(err));
    process.exitCode = 1;
  }
})();
'''


class TestLocalFileJSUnits(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        for marker in (
            "const COPY_ICON_SVG =",
            "function esc(str) {",
            "const ANSI_ESCAPE_RE",
            "const _HL_KEYWORDS = new Set([",
            "window._onChatImgError = function",
            "function splitTableRow(",
            "// --- Browser wiring for Inline HTML Report Cards (wp-z20) ---",
            "// --- Local File Preview Modal helpers (wp-duh) ---",
            "// --- End Local File Preview Modal helpers (wp-duh) ---",
            "// --- Local File Preview Modal controller (wp-duh) ---",
            "// --- End Local File Preview Modal controller (wp-duh) ---",
        ):
            if marker not in cls.html:
                raise AssertionError("index.html no longer contains %r" % marker)
        # a. The copy icon constant (single line).
        copy_start = cls.html.index("const COPY_ICON_SVG =")
        copy_end = cls.html.index("\n", copy_start)
        cls.copy_icon_src = cls.html[copy_start:copy_end]
        # b. esc() + toText() up to (not including) the ANSI stripper.
        esc_start = cls.html.index("function esc(str) {")
        ansi_start = cls.html.index("const ANSI_ESCAPE_RE", esc_start)
        cls.helper_src = cls.html[esc_start:ansi_start]
        # c. The highlighter + local-file-link helpers block: _HL_KEYWORDS ..
        #    (stops before the window._onChatImgError DOM wiring). Includes
        #    parseLocalFileLines, resolveLocalFileHref and formatInline.
        hl_start = cls.html.index("const _HL_KEYWORDS = new Set([")
        hl_end = cls.html.index("window._onChatImgError = function", hl_start)
        cls.highlight_src = cls.html[hl_start:hl_end]
        # d. The report-card block: splitTableRow .. renderMarkdown (stops
        #    before the browser wiring, which needs the live DOM).
        card_start = cls.html.index("function splitTableRow(")
        card_end = cls.html.index(
            "// --- Browser wiring for Inline HTML Report Cards (wp-z20) ---", card_start
        )
        cls.report_src = cls.html[card_start:card_end]
        # e. The pure local-file modal body helpers.
        mh_start = cls.html.index("// --- Local File Preview Modal helpers (wp-duh) ---")
        mh_end = cls.html.index("// --- End Local File Preview Modal helpers (wp-duh) ---", mh_start)
        cls.modal_helper_src = cls.html[mh_start:mh_end]
        # f. The modal controller (its body is guarded by typeof
        #    window/document checks, so the Node harness must stub them).
        ctl_start = cls.html.index("// --- Local File Preview Modal controller (wp-duh) ---")
        ctl_end = cls.html.index("// --- End Local File Preview Modal controller (wp-duh) ---", ctl_start)
        cls.controller_src = cls.html[ctl_start:ctl_end]
        # Concatenation order matters: consts must initialise before use.
        cls.helper_block = "\n".join(
            (cls.copy_icon_src, cls.helper_src, cls.highlight_src, cls.report_src,
             cls.modal_helper_src)
        )

    def _run_js_blocks(self, blocks, ok_marker: str, runner_name: str) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        harness = "\n".join(blocks)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            runner = pathlib.Path(tmpdir) / runner_name
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=60,
            )
        self.assertEqual(
            proc.returncode, 0,
            "JS unit test failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )
        self.assertIn(ok_marker, proc.stdout)

    def _run_js_block(self, js_block: str, ok_marker: str, runner_name: str) -> None:
        self._run_js_blocks((self.helper_block, js_block), ok_marker, runner_name)

    def test_node_check_on_all_inline_scripts(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        joined = _extract_inline_js(self.html)
        self.assertTrue(joined.strip(), "no inline <script> blocks found in index.html")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            js_path = pathlib.Path(tmpdir) / "index_inline_wp_duh.js"
            js_path.write_text(joined, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=120,
            )
        self.assertEqual(proc.returncode, 0, "node --check failed:\n" + proc.stderr)

    def test_line_range_and_href_resolution_units(self) -> None:
        self._run_js_block(
            _JS_LINE_RANGE_HREF, "LOCAL_FILE_LINE_RANGE_OK",
            "run_wp_duh_line_range.js",
        )

    def test_render_markdown_link_interception_and_xss_safety(self) -> None:
        self._run_js_block(
            _JS_MARKDOWN_XSS, "LOCAL_FILE_MD_XSS_OK",
            "run_wp_duh_md_xss.js",
        )

    def test_modal_body_helpers_units(self) -> None:
        self._run_js_block(
            _JS_MODAL_HELPERS, "LOCAL_FILE_MODAL_HELPERS_OK",
            "run_wp_duh_modal_helpers.js",
        )

    def test_modal_controller_simulated_dom_units(self) -> None:
        self._run_js_blocks(
            (
                self.helper_block,
                _JS_CONTROLLER_STUBS,
                self.controller_src,
                _JS_CONTROLLER_SCENARIOS,
            ),
            "LOCAL_FILE_CONTROLLER_OK",
            "run_wp_duh_controller.js",
        )


# ---------------------------------------------------------------------------
# 7. File hygiene
# ---------------------------------------------------------------------------


class TestFileHygiene(unittest.TestCase):
    def test_test_file_hygiene(self) -> None:
        own = pathlib.Path(__file__).read_bytes()
        self.assertFalse(own.startswith(b"\xef\xbb\xbf"), "this test file must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", own, "this test file must use LF line endings")


if __name__ == "__main__":
    unittest.main()