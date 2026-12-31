"""Unit + Node/DOM tests for Wolfe Welcome Forge (wp-gwn.3)."""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
WIZARD_JS = WOLFEDEN_DIR / "js" / "onboarding-wizard.js"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import onboarding_forge as forge  # noqa: E402

EXPECTED_GREETING = (
    "Hi, welcome to WolfeDen! My name is Wolfe, the founding agent in WolfePack! "
    "I will help you get set up with your Den Lead agent!"
)


def _strip_js_comments(js: str) -> str:
    js = re.sub(r"/\*[\s\S]*?\*/", "", js)
    js = re.sub(r"//[^\n]*", "", js)
    return js


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is not installed")
    with tempfile.TemporaryDirectory(prefix="wp-gwn3-forge-") as tmpdir:
        run_js = pathlib.Path(tmpdir) / "run.js"
        run_js.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(run_js)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
    if proc.returncode != 0:
        raise AssertionError(
            f"node failed (rc={proc.returncode})\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout.strip())


class TestOnboardingForgeBackend(unittest.TestCase):
    def test_exact_wolfe_greeting_and_payload(self) -> None:
        self.assertEqual(forge.WOLFE_GREETING, EXPECTED_GREETING)
        payload = forge.build_welcome_forge_payload()
        self.assertEqual(payload["greeting"], EXPECTED_GREETING)
        self.assertEqual(payload["default_name"], "Wolfe")
        self.assertEqual(payload["default_emoji"], "🐺")
        self.assertEqual(payload["redirect_to"], "den_lead_shift_1")
        self.assertEqual(len(payload["starter_personas"]), 8)
        self.assertEqual(
            payload["pronoun_emoji_map"],
            {
                "he/him": "🐺",
                "she/her": "🦊",
                "they/them": "🦝",
                "any": "🦝",
            },
        )
        # Ensure payload returns mutable copies independent of module constants
        payload["starter_personas"][0]["traits"].append("mutated")
        self.assertNotIn("mutated", forge.STARTER_PERSONAS[0]["traits"])
        # Ensure JSON serializability
        roundtrip = json.loads(json.dumps(forge.build_welcome_forge_payload()))
        self.assertEqual(roundtrip["greeting"], EXPECTED_GREETING)

    def test_pronoun_to_emoji_mapping(self) -> None:
        self.assertEqual(forge.pronoun_to_emoji("he/him"), "🐺")
        self.assertEqual(forge.pronoun_to_emoji("HE/HIM"), "🐺")
        self.assertEqual(forge.pronoun_to_emoji("  He / Him ".replace(" / ", "/")), "🐺")
        self.assertEqual(forge.pronoun_to_emoji("she/her"), "🦊")
        self.assertEqual(forge.pronoun_to_emoji("She/Her"), "🦊")
        self.assertEqual(forge.pronoun_to_emoji("they/them"), "🦝")
        self.assertEqual(forge.pronoun_to_emoji("THEY/THEM"), "🦝")
        self.assertEqual(forge.pronoun_to_emoji("any"), "🦝")
        self.assertEqual(forge.pronoun_to_emoji("  ANY  "), "🦝")
        self.assertEqual(forge.pronoun_to_emoji("unknown"), "🐺")
        self.assertEqual(forge.pronoun_to_emoji(""), "🐺")
        self.assertEqual(forge.pronoun_to_emoji(None), "🐺")

    def test_validate_traits_accepts_3_to_5_and_hyphenated(self) -> None:
        self.assertEqual(
            forge.validate_traits(["calm-under-fire", "detail-oriented", "high-agency"]),
            ["calm-under-fire", "detail-oriented", "high-agency"],
        )
        self.assertEqual(
            forge.validate_traits(["  sharp   mind  ", "curious", "pragmatic", "kind"]),
            ["sharp mind", "curious", "pragmatic", "kind"],
        )
        self.assertEqual(
            forge.validate_traits(["a1", "b2", "c3", "d4", "e5"]),
            ["a1", "b2", "c3", "d4", "e5"],
        )
        # Comma-separated string accepted too
        self.assertEqual(
            forge.validate_traits("calm-under-fire, direct, thorough,"),
            ["calm-under-fire", "direct", "thorough"],
        )

    def test_validate_traits_rejects_invalid_counts_and_unsafe_text(self) -> None:
        bad_inputs = [
            [],
            ["one"],
            ["one", "two"],
            ["one", "two", "three", "four", "five", "six"],
            ["calm", "   ", "sharp"],
            ["calm", "CALM", "sharp"],
            ["<b>bold</b>", "sharp", "warm"],
            ["calm<script>", "sharp", "warm"],
            ["calm\nline", "sharp", "warm"],
            ["calm\x00null", "sharp", "warm"],
            ["calm\ttab", "sharp", "warm"],
            ["x" * 41, "sharp", "warm"],
            None,
            123,
            [1, "two", "three"],
        ]
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    forge.validate_traits(bad)

    def test_eight_distinct_personas_and_cycler_full_rotation(self) -> None:
        personas = forge.STARTER_PERSONAS
        self.assertIsInstance(personas, tuple)
        self.assertEqual(len(personas), 8)

        ids = [p["id"] for p in personas]
        names = [p["name"] for p in personas]
        self.assertEqual(len(set(ids)), 8)
        self.assertEqual(len(set(names)), 8)

        for p in personas:
            self.assertEqual(p["emoji"], forge.pronoun_to_emoji(str(p["pronouns"])))
            validated = forge.validate_traits(p["traits"])
            self.assertEqual(len(validated), 4)
            self.assertTrue(str(p["blurb"]).strip())

        # Unseeded cycle steps through all 8 without repeats before wraparound
        visited: list[str] = []
        current: str | None = None
        for _ in range(8):
            nxt = forge.cycle_starter_persona(current)
            visited.append(str(nxt["id"]))
            current = str(nxt["id"])
        self.assertEqual(len(set(visited)), 8)
        wrapped = forge.cycle_starter_persona(current)
        self.assertEqual(wrapped["id"], visited[0])

        # Seeded cycle is deterministic and also visits all 8 without repeats
        run_a: list[str] = []
        run_b: list[str] = []
        cur_a: str | None = None
        cur_b: str | None = None
        for _ in range(8):
            pa = forge.cycle_starter_persona(cur_a, seed=42)
            pb = forge.cycle_starter_persona(cur_b, seed=42)
            run_a.append(str(pa["id"]))
            run_b.append(str(pb["id"]))
            cur_a = str(pa["id"])
            cur_b = str(pb["id"])
        self.assertEqual(run_a, run_b)
        self.assertEqual(len(set(run_a)), 8)
        self.assertEqual(forge.cycle_starter_persona(cur_a, seed=42)["id"], run_a[0])

    def test_validate_and_normalize_forge_submission(self) -> None:
        normalized = forge.validate_and_normalize_forge_submission(
            {
                "name": "  Vega   Prime  ",
                "pronouns": "SHE/HER",
                "traits": ["calm-under-fire", "detail-oriented", "high-agency"],
                "persona_id": "VEGA",
            }
        )
        self.assertEqual(
            normalized,
            {
                "name": "Vega Prime",
                "pronouns": "she/her",
                "emoji": "🦊",
                "traits": ["calm-under-fire", "detail-oriented", "high-agency"],
                "persona_id": "vega",
                "redirect_to": "den_lead_shift_1",
            },
        )

        # They/them & any default to raccoon emoji
        they_norm = forge.validate_and_normalize_forge_submission(
            {
                "name": "Rook",
                "pronouns": "they/them",
                "traits": ["strategic", "pragmatic", "zero-drama"],
            }
        )
        self.assertEqual(they_norm["emoji"], "🦝")
        self.assertEqual(they_norm["persona_id"], "")
        self.assertEqual(they_norm["redirect_to"], "den_lead_shift_1")

        # Invalid submissions rejected
        bad_payloads = [
            "not-a-dict",
            {"name": "", "pronouns": "he/him", "traits": ["a", "b", "c"]},
            {"name": "x" * 49, "pronouns": "he/him", "traits": ["a", "b", "c"]},
            {"name": "<b>Bad</b>", "pronouns": "he/him", "traits": ["a", "b", "c"]},
            {"name": "Bad\nName", "pronouns": "he/him", "traits": ["a", "b", "c"]},
            {"name": "Wolfe", "pronouns": "", "traits": ["a", "b", "c"]},
            {"name": "Wolfe", "pronouns": "ze/zir", "traits": ["a", "b", "c"]},
            {"name": "Wolfe", "pronouns": "he/him", "traits": ["only-one"]},
            {"name": "Wolfe", "pronouns": "he/him", "traits": ["a", "b", "c"], "emoji": "<img src=x>"},
        ]
        for bad in bad_payloads:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    forge.validate_and_normalize_forge_submission(bad)  # type: ignore[arg-type]


class TestOnboardingForgeFrontend(unittest.TestCase):
    def test_js_syntax_xss_and_line_endings(self) -> None:
        raw = WIZARD_JS.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM found in onboarding-wizard.js")
        self.assertNotIn(b"\r\n", raw, "CRLF found in onboarding-wizard.js")

        stripped = _strip_js_comments(raw.decode("utf-8"))
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write"):
            self.assertNotIn(sink, stripped, f"Forbidden DOM sink {sink}")

        node = shutil.which("node")
        if node is None:
            raise unittest.SkipTest("node is not installed")
        proc = subprocess.run(
            [node, "--check", str(WIZARD_JS)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed:\n{proc.stderr}")

    def test_js_helpers_match_backend_contract(self) -> None:
        out = _run_node(
            "const mod = require(" + json.dumps(str(WIZARD_JS)) + ");\n"
            + """
const h = mod._internal;
const visited = [];
let cur = null;
for (let i = 0; i < 8; i += 1) {
  const nxt = h.cycleStarterPersona(cur);
  visited.push(nxt.id);
  cur = nxt.id;
}
const wrapped = h.cycleStarterPersona(cur).id;

const seededA = [];
const seededB = [];
let ca = null;
let cb = null;
for (let i = 0; i < 8; i += 1) {
  const pa = h.cycleStarterPersona(ca, { seed: 42 });
  const pb = h.cycleStarterPersona(cb, { seed: 42 });
  seededA.push(pa.id);
  seededB.push(pb.id);
  ca = pa.id;
  cb = pb.id;
}

const subOk = h.validateForgeSubmission({
  name: "  Vega  ",
  pronouns: "she/her",
  traits: ["calm-under-fire", "detail-oriented", "high-agency"],
  persona_id: "vega"
});
const subBadTraits = h.validateForgeSubmission({
  name: "Wolfe",
  pronouns: "he/him",
  traits: ["one", "two"]
});
const subBadHtml = h.validateForgeSubmission({
  name: "<script>alert(1)</script>",
  pronouns: "he/him",
  traits: ["one", "two", "three"]
});

console.log(JSON.stringify({
  greeting: h.WOLFE_GREETING,
  defaultName: h.DEFAULT_DEN_LEAD_NAME,
  redirectTo: h.SHIFT_1_REDIRECT,
  pronounEmojiMap: h.PRONOUN_EMOJI_MAP,
  emojiHe: h.pronounToEmoji("HE/HIM"),
  emojiShe: h.pronounToEmoji("she/her"),
  emojiThey: h.pronounToEmoji("they/them"),
  emojiAny: h.pronounToEmoji("ANY"),
  emojiFallback: h.pronounToEmoji("unknown"),
  traitsOk: h.validateTraits(["calm-under-fire", "detail-oriented", "high-agency"]),
  traitsLow: h.validateTraits(["a", "b"]),
  traitsHigh: h.validateTraits(["a", "b", "c", "d", "e", "f"]),
  traitsHtml: h.validateTraits(["<b>x</b>", "b", "c"]),
  personas: h.STARTER_PERSONAS,
  visited,
  wrapped,
  seededMatch: JSON.stringify(seededA) === JSON.stringify(seededB),
  seededUnique: new Set(seededA).size === 8,
  subOk,
  subBadTraitsOk: subBadTraits.ok,
  subBadHtmlOk: subBadHtml.ok,
}));
"""
        )
        self.assertEqual(out["greeting"], EXPECTED_GREETING)
        self.assertEqual(out["defaultName"], "Wolfe")
        self.assertEqual(out["redirectTo"], "den_lead_shift_1")
        self.assertEqual(out["pronounEmojiMap"], forge.PRONOUN_EMOJI_MAP)
        self.assertEqual(out["emojiHe"], "🐺")
        self.assertEqual(out["emojiShe"], "🦊")
        self.assertEqual(out["emojiThey"], "🦝")
        self.assertEqual(out["emojiAny"], "🦝")
        self.assertEqual(out["emojiFallback"], "🐺")
        self.assertTrue(out["traitsOk"]["ok"])
        self.assertFalse(out["traitsLow"]["ok"])
        self.assertFalse(out["traitsHigh"]["ok"])
        self.assertFalse(out["traitsHtml"]["ok"])
        self.assertEqual(len(out["personas"]), 8)
        self.assertEqual(
            [p["id"] for p in out["personas"]],
            [p["id"] for p in forge.STARTER_PERSONAS],
        )
        self.assertEqual(len(set(out["visited"])), 8)
        self.assertEqual(out["wrapped"], out["visited"][0])
        self.assertTrue(out["seededMatch"])
        self.assertTrue(out["seededUnique"])
        self.assertTrue(out["subOk"]["ok"])
        self.assertEqual(out["subOk"]["profile"]["emoji"], "🦊")
        self.assertEqual(out["subOk"]["profile"]["redirect_to"], "den_lead_shift_1")
        self.assertFalse(out["subBadTraitsOk"])
        self.assertFalse(out["subBadHtmlOk"])

    def test_js_dom_welcome_forge_interactions_and_redirect(self) -> None:
        out = _run_node(
            "const wizardPath = " + json.dumps(str(WIZARD_JS)) + ";\n"
            + """
class FakeClassList {
  constructor() { this._set = new Set(); }
  add(...cs) { cs.forEach(c => c && this._set.add(c)); }
  remove(...cs) { cs.forEach(c => this._set.delete(c)); }
  toggle(c, force) {
    const has = this._set.has(c);
    const shouldAdd = force === undefined ? !has : Boolean(force);
    if (shouldAdd) this._set.add(c);
    else this._set.delete(c);
    return shouldAdd;
  }
  contains(c) { return this._set.has(c); }
}

class FakeNode {
  constructor(tag, text) {
    this.tagName = String(tag || "").toUpperCase();
    this.nodeType = this.tagName === "#TEXT" ? 3 : 1;
    this._text = text === undefined ? "" : String(text);
    this.attrs = {};
    this.children = [];
    this.parentNode = null;
    this.classList = new FakeClassList();
    this.listeners = {};
    this.value = "";
    this.disabled = false;
    this.checked = false;
  }
  get firstChild() { return this.children[0] || null; }
  get className() { return Array.from(this.classList._set).join(" "); }
  set className(val) {
    this.classList._set = new Set(String(val || "").split(/\\s+/).filter(Boolean));
  }
  get textContent() {
    if (this.nodeType === 3) return this._text;
    return this.children.map(c => c.textContent).join("");
  }
  set textContent(val) {
    if (this.nodeType === 3) { this._text = String(val); return; }
    this.children = [new FakeNode("#TEXT", String(val))];
    this.children[0].parentNode = this;
  }
  get id() { return this.attrs.id || ""; }
  set id(v) { this.attrs.id = String(v); }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === "value") this.value = String(v);
    if (k === "class") this.className = String(v);
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  appendChild(child) {
    if (!child) return child;
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const idx = this.children.indexOf(child);
    if (idx >= 0) this.children.splice(idx, 1);
    return child;
  }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  dispatch(type, ev) {
    const list = this.listeners[type] || [];
    const evt = Object.assign({ target: this, preventDefault() {}, stopPropagation() {} }, ev || {});
    for (const fn of list) fn(evt);
  }
  contains(node) {
    if (node === this) return true;
    return this.children.some(c => c.contains && c.contains(node));
  }
  focus() { global.document.activeElement = this; }
  querySelector(sel) {
    if (typeof sel === "string" && sel.startsWith(".")) {
      const cls = sel.slice(1);
      return this.querySelectorAll(n => n.classList.contains(cls))[0] || null;
    }
    return this.querySelectorAll(n => n.tagName.toLowerCase() === String(sel || "").toLowerCase())[0] || null;
  }
  querySelectorAll(pred) {
    const hits = [];
    for (const c of this.children) {
      if (c.nodeType === 1) {
        if (pred(c)) hits.push(c);
        hits.push(...c.querySelectorAll(pred));
      }
    }
    return hits;
  }
}

const body = new FakeNode("body");
const storage = {};
const calls = [];
const dispatchedEvents = [];
let redirected = null;

function findById(id) {
  return body.querySelectorAll(n => n.attrs.id === id)[0] || null;
}
function findByAction(action) {
  return body.querySelectorAll(n => n.attrs["data-ob-action"] === action)[0] || null;
}

const onboardingState = {
  version: 1,
  state: "not_started",
  mode: "wizard",
  install_profile: "fresh",
  dismissed: false,
  steps: {
    welcome: { status: "pending" },
    den_lead_setup: { status: "pending" },
    first_project_pack: { status: "pending" },
    first_task_launch: { status: "pending" },
    celebration_complete: { status: "pending" }
  }
};

global.document = {
  readyState: "complete",
  activeElement: null,
  body,
  createElement: tag => new FakeNode(tag),
  createTextNode: txt => new FakeNode("#TEXT", txt),
  getElementById: findById,
  addEventListener() {}
};

global.window = {
  location: { href: "http://127.0.0.1:9999/?onboarding=1", search: "?onboarding=1", hash: "", pathname: "/" },
  history: {
    state: null,
    replaceState(_st, _t, next) {
      const u = new URL("http://127.0.0.1:9999" + next);
      global.window.location.href = u.href;
      global.window.location.search = u.search;
      global.window.location.hash = u.hash;
    }
  },
  localStorage: {
    setItem(k, v) { storage[k] = String(v); },
    getItem(k) { return storage[k] || null; }
  },
  CustomEvent: class CustomEvent { constructor(type, opts) { this.type = type; this.detail = opts && opts.detail; } },
  dispatchEvent(ev) { dispatchedEvents.push({ type: ev.type, detail: ev.detail }); },
  addEventListener() {},
  fetch(url, opts) {
    const method = (opts && opts.method) || "GET";
    const reqBody = opts && opts.body ? JSON.parse(opts.body) : null;
    calls.push({ method, url, body: reqBody });
    if (url === "/api/onboarding" && method === "GET") {
      return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify(onboardingState)) });
    }
    if (url === "/api/onboarding" && method === "PATCH") {
      if (reqBody.state) onboardingState.state = reqBody.state;
      if (reqBody.dismissed !== undefined) onboardingState.dismissed = reqBody.dismissed;
      if (reqBody.step && onboardingState.steps[reqBody.step]) {
        Object.assign(onboardingState.steps[reqBody.step], reqBody);
      }
      return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify(onboardingState)) });
    }
    if (url === "/api/providers") {
      return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify({ providers: {} })) });
    }
    if (url === "/api/den-lead" && method === "GET") {
      return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify({ den_lead: {} })) });
    }
    if (url === "/api/den-lead" && method === "PATCH") {
      return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify({ ok: true, den_lead: reqBody })) });
    }
    if (url === "/api/alphas" && method === "GET") {
      return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify({ alphas: [] })) });
    }
    if (url === "/api/alphas" && method === "POST") {
      return Promise.resolve({ ok: true, status: 201, text: () => Promise.resolve(JSON.stringify({ ok: true, alpha: reqBody })) });
    }
    if (url === "/api/projects") {
      return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(JSON.stringify({ projects: [] })) });
    }
    return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("{}") });
  }
};

// Also ensure document is exposed inside factory
const mod = require(wizardPath);

async function run() {
  await mod.open({
    step: 0,
    onDenLeadRedirect(detail) { redirected = detail; }
  });
  await new Promise(r => setTimeout(r, 30));

  const greetingText = findById("obWolfeGreeting").textContent;
  const nameInput = findById("obDenLeadName");
  const placeholder = nameInput.getAttribute("placeholder");
  const initialEmoji = findById("obDenLeadEmojiPreview").textContent;

  // Pronoun change updates emoji preview dynamically
  const pronounSelect = findById("obDenLeadPronouns");
  pronounSelect.value = "she/her";
  pronounSelect.dispatch("change", { target: pronounSelect });
  const sheEmoji = findById("obDenLeadEmojiPreview").textContent;

  pronounSelect.value = "they/them";
  pronounSelect.dispatch("change", { target: pronounSelect });
  const theyEmoji = findById("obDenLeadEmojiPreview").textContent;

  pronounSelect.value = "any";
  pronounSelect.dispatch("change", { target: pronounSelect });
  const anyEmoji = findById("obDenLeadEmojiPreview").textContent;

  // Cycle through all 8 personas via button
  const cycledNames = [];
  for (let i = 0; i < 8; i += 1) {
    findByAction("cycle-persona").dispatch("click");
    cycledNames.push(findById("obDenLeadName").getAttribute("value"));
  }

  // Add a 5th hyphenated trait
  const traitInput = findById("obTraitInput");
  traitInput.value = "test-obsessed";
  traitInput.dispatch("input", { target: traitInput });
  findByAction("add-trait").dispatch("click");
  const countAfterAdd = findById("obTraitCountStatus").textContent;

  // Reject a 6th trait
  const traitInput2 = findById("obTraitInput");
  traitInput2.value = "extra-one";
  traitInput2.dispatch("input", { target: traitInput2 });
  findByAction("add-trait").dispatch("click");
  const alertText = body.querySelectorAll(n => n.classList.contains("ob-alert") && !n.classList.contains("is-ok"))[0]?.textContent || "";

  // Submit Step 1 -> Step 2
  findByAction("next").dispatch("click");
  await new Promise(r => setTimeout(r, 40));

  // Complete remaining steps (skip project, complete first task, enter WolfeDen)
  findByAction("skip-project").dispatch("click");
  await new Promise(r => setTimeout(r, 30));
  findByAction("complete").dispatch("click");
  await new Promise(r => setTimeout(r, 30));
  findByAction("enter").dispatch("click");

  const storedProfile = JSON.parse(storage.wolfeden_onboarding_forge_profile || "null");
  console.log(JSON.stringify({
    greetingText,
    placeholder,
    initialEmoji,
    sheEmoji,
    theyEmoji,
    anyEmoji,
    cycledNames,
    countAfterAdd,
    alertText,
    storedProfile,
    redirected,
    finalHash: global.window.location.hash,
    finalSearch: global.window.location.search,
    dispatchedEvents,
    postedAlpha: calls.find(c => c.url === "/api/alphas" && c.method === "POST") || null,
    patchedDenLead: calls.find(c => c.url === "/api/den-lead" && c.method === "PATCH") || null,
  }));
}

run().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        )
        self.assertEqual(out["greetingText"], EXPECTED_GREETING)
        self.assertEqual(out["placeholder"], "Wolfe")
        self.assertEqual(out["initialEmoji"], "🐺")
        self.assertEqual(out["sheEmoji"], "🦊")
        self.assertEqual(out["theyEmoji"], "🦝")
        self.assertEqual(out["anyEmoji"], "🦝")
        self.assertEqual(len(set(out["cycledNames"])), 8)
        self.assertIn("5 / 5 traits", out["countAfterAdd"])
        self.assertIn("up to 5 traits", out["alertText"])
        self.assertIsNotNone(out["storedProfile"])
        self.assertEqual(out["storedProfile"]["redirect_to"], "den_lead_shift_1")
        self.assertIn("test-obsessed", out["storedProfile"]["traits"])
        self.assertIsNotNone(out["redirected"])
        self.assertEqual(out["redirected"]["redirect_to"], "den_lead_shift_1")
        self.assertEqual(out["finalHash"], "#den-lead-shift-1")
        self.assertNotIn("onboarding=1", out["finalSearch"])
        self.assertTrue(
            any(ev["type"] == "wolfeden:den-lead-shift-1" for ev in out["dispatchedEvents"])
        )
        self.assertIsNotNone(out["postedAlpha"])
        self.assertIsNotNone(out["patchedDenLead"])


if __name__ == "__main__":
    unittest.main()
