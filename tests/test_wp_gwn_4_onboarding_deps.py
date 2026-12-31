"""Hermetic tests for Onboarding Dependency Readiness API & Skip Modal (wp-gwn.4)."""

from __future__ import annotations

import http.server
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

from tests import _isolation

_isolation.install_test_sandbox()

REPO_ROOT = _isolation.REPO_ROOT
WOLFEDEN_DIR = _isolation.WOLFEDEN_DIR
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import onboarding  # noqa: E402
import onboarding_deps  # noqa: E402

MODAL_JS = WOLFEDEN_DIR / "js" / "onboarding-deps-modal.js"
EXPECTED_DEP_IDS = ("git", "python", "bd", "claude", "agy", "codex", "local_gpu", "docker")


def _http_request(url: str, *, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    raw_body = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if raw_body is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=raw_body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), json.loads(err.read().decode("utf-8"))


class TestOnboardingDepsLogic(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wp-gwn-4-deps-")
        self.state_path = pathlib.Path(self.tmp.name) / ".wolfepack" / "onboarding-state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_catalog_completeness_and_consequence_format(self):
        ids = tuple(entry["id"] for entry in onboarding_deps.DEPENDENCY_CATALOG)
        self.assertEqual(ids, EXPECTED_DEP_IDS)
        for entry in onboarding_deps.DEPENDENCY_CATALOG:
            self.assertTrue(entry["name"].strip())
            self.assertIsInstance(entry["required"], bool)
            self.assertTrue(entry["description"].strip())
            self.assertTrue(entry["install_guidance"].strip())
            consequence = entry["skip_consequence"].strip()
            self.assertTrue(
                consequence.startswith(f"Skipping {entry['name']} means "),
                f"unexpected consequence prefix: {consequence}",
            )
            self.assertTrue(
                consequence.endswith("will not work until installed."),
                f"unexpected consequence suffix: {consequence}",
            )

    def test_probe_installed_missing_and_redacted_paths(self):
        fake_bins = {
            "git": r"C:\Program Files\Git\cmd\git.exe",
            "python3": "/usr/local/bin/python3",
            "claude": "/home/alice/.local/bin/claude",
        }
        result = onboarding_deps.probe_dependencies(
            which_fn=lambda name: fake_bins.get(name),
            env={},
            state_path=self.state_path,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["schema"], "wolfeden-onboarding-deps.v1")
        by_id = {d["id"]: d for d in result["dependencies"]}
        self.assertEqual(by_id["git"]["status"], "installed")
        self.assertEqual(by_id["git"]["detected_path"], "git.exe")
        self.assertEqual(by_id["python"]["status"], "installed")
        self.assertEqual(by_id["python"]["detected_path"], "python3")
        self.assertEqual(by_id["claude"]["status"], "installed")
        self.assertEqual(by_id["claude"]["detected_path"], "claude")
        self.assertEqual(by_id["docker"]["status"], "missing")
        self.assertIsNone(by_id["docker"]["detected_path"])
        self.assertEqual(by_id["local_gpu"]["status"], "missing")
        self.assertEqual(
            result["summary"],
            {"installed": 3, "missing": 5, "skipped": 0, "total": 8},
        )

    def test_probe_local_gpu_env_detection_redacted(self):
        result = onboarding_deps.probe_dependencies(
            which_fn=lambda _name: None,
            env={"OLLAMA_HOST": "http://user:secret@127.0.0.1:11434"},
            state_path=self.state_path,
        )
        by_id = {d["id"]: d for d in result["dependencies"]}
        self.assertEqual(by_id["local_gpu"]["status"], "installed")
        self.assertEqual(by_id["local_gpu"]["detected_path"], "env:OLLAMA_HOST")

    def test_record_skip_guardrails_persistence_and_clear(self):
        with self.assertRaises(onboarding_deps.UnknownDependencyError):
            onboarding_deps.record_dependency_skip(
                "not_a_real_dep",
                acknowledged_consequence=True,
                state_path=self.state_path,
            )

        for bad_ack in (False, None, 1, "true", "yes"):
            with self.assertRaises(onboarding_deps.ConsequenceAckRequiredError):
                onboarding_deps.record_dependency_skip(
                    "docker",
                    acknowledged_consequence=bad_ack,  # type: ignore[arg-type]
                    state_path=self.state_path,
                )
        self.assertFalse(self.state_path.exists())

        # Seed existing onboarding state fields to ensure skip persistence preserves them.
        base_state = onboarding.default_onboarding_state()
        base_state["state"] = "welcome"
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(base_state, indent=2) + "\n", encoding="utf-8", newline="\n")

        res = onboarding_deps.record_dependency_skip(
            "docker",
            acknowledged_consequence=True,
            state_path=self.state_path,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["dependency"]["id"], "docker")
        self.assertEqual(res["dependency"]["status"], "skipped")
        self.assertTrue(res["dependency"]["skipped_at"])

        # Reload raw JSON and verify atomic persistence + preserved fields.
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["state"], "welcome")
        self.assertIn("docker", saved["skipped_dependencies"])
        self.assertEqual(saved["skipped_dependencies"]["docker"]["skipped_at"], res["dependency"]["skipped_at"])

        # Re-probing missing docker now reports skipped; if installed later it reports installed.
        probed_missing = onboarding_deps.probe_dependencies(
            which_fn=lambda _name: None,
            env={},
            state_path=self.state_path,
        )
        by_id = {d["id"]: d for d in probed_missing["dependencies"]}
        self.assertEqual(by_id["docker"]["status"], "skipped")
        self.assertEqual(by_id["docker"]["skipped_at"], res["dependency"]["skipped_at"])
        self.assertEqual(probed_missing["summary"]["skipped"], 1)
        self.assertEqual(probed_missing["summary"]["missing"], 7)

        probed_installed = onboarding_deps.probe_dependencies(
            which_fn=lambda name: "/usr/bin/docker" if name == "docker" else None,
            env={},
            state_path=self.state_path,
        )
        by_id_inst = {d["id"]: d for d in probed_installed["dependencies"]}
        self.assertEqual(by_id_inst["docker"]["status"], "installed")
        self.assertIsNone(by_id_inst["docker"]["skipped_at"])

        # Clearing skip transitions docker back to missing and keeps other keys intact.
        cleared = onboarding_deps.clear_dependency_skip("docker", state_path=self.state_path)
        self.assertTrue(cleared["ok"])
        self.assertEqual(cleared["dependency"]["status"], "missing")
        self.assertNotIn("docker", cleared["skipped_dependencies"])
        saved_after = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_after["state"], "welcome")
        self.assertEqual(saved_after["skipped_dependencies"], {})

    def test_env_override_isolates_onboarding_state(self):
        env_path = pathlib.Path(self.tmp.name) / "env-override" / "onboarding-state.json"
        with mock.patch.dict(os.environ, {"WOLFEPACK_ONBOARDING_STATE_PATH": str(env_path)}):
            onboarding_deps.record_dependency_skip("bd", acknowledged_consequence=True)
            self.assertTrue(env_path.exists())
            self.assertFalse(self.state_path.exists())
            saved = json.loads(env_path.read_text(encoding="utf-8"))
            self.assertIn("bd", saved["skipped_dependencies"])


class TestOnboardingDepsHTTP(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wp-gwn-4-http-")
        self.state_path = pathlib.Path(self.tmp.name) / "onboarding-state.json"
        self.env_patch = mock.patch.dict(
            os.environ,
            {"WOLFEPACK_ONBOARDING_STATE_PATH": str(self.state_path)},
        )
        self.env_patch.start()
        self.srv_ctx = types.SimpleNamespace(DEMO_MODE=False)

        srv_ctx_ref = self.srv_ctx

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def _json(self, status, payload, extra_headers=None):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(str(k), str(v))
                self.end_headers()
                self.wfile.write(body)

            def _drain_unread_body(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length > 0:
                    self.rfile.read(length)

            def _read_json_body(self, max_bytes=16384):
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    raise ValueError("empty body")
                if length > max_bytes:
                    raise ValueError("body too large")
                return json.loads(self.rfile.read(length).decode("utf-8"))

            def _require_authenticated_caller(self, *, drain_body=False):
                token = self.headers.get("Authorization", "")
                if token == "Bearer valid-test-token":
                    return {"kind": "human", "authenticated": True}
                if drain_body:
                    self._drain_unread_body()
                self._json(401, {"ok": False, "error": "auth required", "code": "human_auth_required"})
                return None

            def do_GET(self):
                parts = [p for p in self.path.split("?")[0].split("/") if p]
                if onboarding_deps.handle_get_onboarding_deps(self, self.path, parts, {}, srv=srv_ctx_ref):
                    return
                self._json(404, {"ok": False, "error": "not found"})

            def do_POST(self):
                parts = [p for p in self.path.split("?")[0].split("/") if p]
                if onboarding_deps.handle_post_onboarding_deps(self, self.path, parts, srv=srv_ctx_ref):
                    return
                self._json(404, {"ok": False, "error": "not found"})

            def do_PATCH(self):
                self.do_POST()

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_unrelated_routes_return_false(self):
        status, _, _ = _http_request(f"{self.base_url}/api/other")
        self.assertEqual(status, 404)
        status, _, _ = _http_request(f"{self.base_url}/api/other", method="POST", body={})
        self.assertEqual(status, 404)

    def test_get_dependencies_returns_no_store_and_schema(self):
        status, headers, payload = _http_request(f"{self.base_url}/api/onboarding/dependencies")
        self.assertEqual(status, 200)
        cc_header = headers.get("Cache-Control") or headers.get("cache-control")
        self.assertEqual(cc_header, "no-store")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["schema"], "wolfeden-onboarding-deps.v1")
        self.assertEqual(len(payload["dependencies"]), 8)
        summary = payload["summary"]
        self.assertEqual(summary["total"], 8)
        self.assertEqual(summary["installed"] + summary["missing"] + summary["skipped"], 8)

    def test_post_skip_auth_validation_persist_and_clear(self):
        auth = {"Authorization": "Bearer valid-test-token"}

        # Unauthenticated -> 401
        status, _, data = _http_request(
            f"{self.base_url}/api/onboarding/dependencies/skip",
            method="POST",
            body={"dependency_id": "docker", "acknowledged_consequence": True},
        )
        self.assertEqual(status, 401)
        self.assertEqual(data["code"], "human_auth_required")

        # Missing ack -> 400 consequence_ack_required
        status, _, data = _http_request(
            f"{self.base_url}/api/onboarding/dependencies/skip",
            method="POST",
            body={"dependency_id": "docker", "acknowledged_consequence": False},
            headers=auth,
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "consequence_ack_required")

        # Unknown dependency -> 400 unknown_dependency
        status, _, data = _http_request(
            f"{self.base_url}/api/onboarding/dependencies/skip",
            method="POST",
            body={"dependency_id": "bogus", "acknowledged_consequence": True},
            headers=auth,
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["code"], "unknown_dependency")

        # Confirmed skip -> 200 and persisted
        status, headers, data = _http_request(
            f"{self.base_url}/api/onboarding/dependencies/skip",
            method="POST",
            body={"dependency_id": "docker", "acknowledged_consequence": True},
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control") or headers.get("cache-control"), "no-store")
        self.assertTrue(data["ok"])
        self.assertEqual(data["dependency"]["status"], "skipped")
        self.assertIn("docker", data["skipped_dependencies"])
        self.assertTrue(self.state_path.exists())

        # PATCH clear -> 200 and removed
        status, _, data = _http_request(
            f"{self.base_url}/api/onboarding/dependencies/skip",
            method="PATCH",
            body={"dependency_id": "docker", "clear": True},
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(data["dependency"]["status"], "missing")
        self.assertNotIn("docker", data["skipped_dependencies"])

        # Demo mode -> 403 demo_mode
        self.srv_ctx.DEMO_MODE = True
        status, _, data = _http_request(
            f"{self.base_url}/api/onboarding/dependencies/skip",
            method="POST",
            body={"dependency_id": "docker", "acknowledged_consequence": True},
            headers=auth,
        )
        self.assertEqual(status, 403)
        self.assertEqual(data["code"], "demo_mode")


class TestOnboardingDepsModalJS(unittest.TestCase):
    def test_static_hygiene_and_no_html_injection_sinks(self):
        raw = MODAL_JS.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM is forbidden")
        self.assertNotIn(b"\r\n", raw, "CRLF line endings are forbidden")
        text = raw.decode("utf-8")
        for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(forbidden, text, f"forbidden sink found: {forbidden}")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", text), "hardcoded hex color found")
        self.assertIsNone(re.search(r"\brgba?\s*\(", text), "hardcoded rgb/rgba color found")

    def test_node_syntax_and_dom_behavior(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")

        chk = subprocess.run(
            [node, "--check", str(MODAL_JS)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(chk.returncode, 0, f"node --check failed:\n{chk.stderr}")

        script = r"""
const assert = require("assert");
const mod = require(process.argv[2]);

function makeFakeElement(tag, doc) {
  const el = {
    tagName: String(tag).toUpperCase(),
    className: "",
    textContent: "",
    attributes: {},
    style: {},
    children: [],
    parentNode: null,
    listeners: {},
    disabled: false,
    checked: false,
    ownerDocument: doc,
    focused: false,
    setAttribute(k, v) {
      this.attributes[k] = String(v);
      if (k === "id") this.id = String(v);
    },
    getAttribute(k) { return this.attributes[k]; },
    appendChild(child) {
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx >= 0) this.children.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    get firstChild() { return this.children[0] || null; },
    addEventListener(type, fn) {
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    },
    removeEventListener(type, fn) {
      if (!this.listeners[type]) return;
      this.listeners[type] = this.listeners[type].filter((f) => f !== fn);
    },
    dispatch(type, evt) {
      const list = (this.listeners[type] || []).slice();
      for (const fn of list) fn(evt || { target: this, preventDefault() {}, stopPropagation() {} });
    },
    focus() {
      this.focused = true;
      doc.activeElement = this;
    }
  };
  return el;
}

function findAll(root, pred, out = []) {
  if (pred(root)) out.push(root);
  for (const ch of root.children || []) findAll(ch, pred, out);
  return out;
}

function makeFakeDocument() {
  const doc = {
    activeElement: null,
    listeners: {},
    createElement(tag) { return makeFakeElement(tag, doc); },
    getElementById(id) {
      const found = findAll(doc.documentElement, (n) => n.id === id);
      return found[0] || null;
    },
    addEventListener(type, fn) {
      if (!doc.listeners[type]) doc.listeners[type] = [];
      doc.listeners[type].push(fn);
    },
    removeEventListener(type, fn) {
      if (!doc.listeners[type]) return;
      doc.listeners[type] = doc.listeners[type].filter((f) => f !== fn);
    },
    dispatchKey(key) {
      const list = (doc.listeners.keydown || []).slice();
      for (const fn of list) fn({ key, preventDefault() {}, stopPropagation() {} });
    }
  };
  doc.documentElement = makeFakeElement("html", doc);
  doc.head = makeFakeElement("head", doc);
  doc.body = makeFakeElement("body", doc);
  doc.documentElement.appendChild(doc.head);
  doc.documentElement.appendChild(doc.body);
  return doc;
}

(async () => {
  const doc = makeFakeDocument();
  const container = doc.createElement("div");
  doc.body.appendChild(container);

  const deps = [
    {
      id: "git",
      name: "Git",
      required: true,
      description: "Version control",
      status: "installed",
      detected_path: "git",
      install_guidance: "brew install git",
      skip_consequence: "Skipping Git means version control will not work until installed."
    },
    {
      id: "docker",
      name: "Docker <img src=x onerror=alert(1)>",
      required: false,
      description: "Containers",
      status: "missing",
      detected_path: null,
      install_guidance: "Install Docker Desktop",
      skip_consequence: "Skipping Docker means isolated containers will not work until installed."
    },
    {
      id: "codex",
      name: "Codex CLI",
      required: false,
      description: "OpenAI provider",
      status: "skipped",
      detected_path: null,
      install_guidance: "npm install -g @openai/codex",
      skip_consequence: "Skipping Codex CLI means OpenAI runs will not work until installed.",
      skipped_at: "2026-12-30T12:00:00Z"
    }
  ];

  const fetchCalls = [];
  let failNext = false;
  const fakeFetch = async (url, init) => {
    fetchCalls.push({ url, method: init.method, body: JSON.parse(init.body) });
    if (failNext) {
      return { ok: false, status: 400, json: async () => ({ error: "server refused", code: "consequence_ack_required" }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true, dependency: { id: "docker", status: "skipped" } }) };
  };

  let confirmed = 0;
  let cancelled = 0;
  mod.renderDependencyStatusTable(container, deps, {
    document: doc,
    fetchFn: fakeFetch,
    onConfirm: () => { confirmed += 1; },
    onCancel: () => { cancelled += 1; }
  });

  // Verify table rendered 3 rows with expected badges and Skip button only on missing.
  const rows = findAll(container, (n) => n.tagName === "TR" && n.getAttribute("data-dep-id"));
  assert.strictEqual(rows.length, 3);
  const skipButtons = findAll(container, (n) => n.tagName === "BUTTON" && n.textContent === "Skip");
  assert.strictEqual(skipButtons.length, 1);
  const undoButtons = findAll(container, (n) => n.tagName === "BUTTON" && n.textContent === "Undo Skip");
  assert.strictEqual(undoButtons.length, 1);

  // Clicking Skip opens dialog with exact consequence text, XSS literal, confirm disabled.
  skipButtons[0].dispatch("click");
  let dialogs = findAll(doc.body, (n) => n.getAttribute("role") === "dialog");
  assert.strictEqual(dialogs.length, 1);
  assert.strictEqual(dialogs[0].getAttribute("aria-modal"), "true");
  const title = findAll(dialogs[0], (n) => n.tagName === "H2")[0];
  assert.ok(title.textContent.includes("<img src=x onerror=alert(1)>"));
  assert.strictEqual(findAll(dialogs[0], (n) => n.tagName === "IMG").length, 0);

  const consequence = findAll(dialogs[0], (n) => n.className === "wd-ob-deps-warning")[0];
  assert.strictEqual(consequence.textContent, deps[1].skip_consequence);
  const checkbox = findAll(dialogs[0], (n) => n.tagName === "INPUT")[0];
  const confirmBtn = findAll(dialogs[0], (n) => n.tagName === "BUTTON" && n.textContent === "Confirm Skip")[0];
  assert.strictEqual(confirmBtn.disabled, true);
  assert.strictEqual(confirmBtn.getAttribute("aria-disabled"), "true");

  // Unchecked click does nothing.
  confirmBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(fetchCalls.length, 0);
  assert.strictEqual(confirmed, 0);

  // Check checkbox -> confirm enabled -> failure keeps modal open and shows alert.
  checkbox.checked = true;
  checkbox.dispatch("change");
  assert.strictEqual(confirmBtn.disabled, false);
  failNext = true;
  confirmBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(fetchCalls.length, 1);
  assert.strictEqual(confirmed, 0);
  const alertEl = findAll(dialogs[0], (n) => n.getAttribute("role") === "alert")[0];
  assert.strictEqual(alertEl.textContent, "server refused");

  // Retry succeeds -> POST payload verified, modal closed, onConfirm invoked.
  failNext = false;
  confirmBtn.dispatch("click");
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(fetchCalls.length, 2);
  assert.strictEqual(fetchCalls[1].url, "/api/onboarding/dependencies/skip");
  assert.strictEqual(fetchCalls[1].method, "POST");
  assert.deepStrictEqual(fetchCalls[1].body, {
    dependency_id: "docker",
    acknowledged_consequence: true
  });
  assert.strictEqual(confirmed, 1);
  assert.strictEqual(findAll(doc.body, (n) => n.getAttribute("role") === "dialog").length, 0);

  // Escape dismissal calls onCancel and closes modal.
  mod.openSkipConsequenceModal(deps[1], () => {}, () => { cancelled += 1; }, { document: doc, fetchFn: fakeFetch });
  assert.strictEqual(findAll(doc.body, (n) => n.getAttribute("role") === "dialog").length, 1);
  doc.dispatchKey("Escape");
  assert.strictEqual(cancelled, 1);
  assert.strictEqual(findAll(doc.body, (n) => n.getAttribute("role") === "dialog").length, 0);

  console.log(JSON.stringify({ ok: true }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory(prefix="wp-gwn-4-dom-") as tmpdir:
            run_js = pathlib.Path(tmpdir) / "dom_test.js"
            run_js.write_text(script, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(run_js), str(MODAL_JS)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
                check=False,
            )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node DOM test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertTrue(json.loads(proc.stdout.strip())["ok"])


if __name__ == "__main__":
    unittest.main()
