/* WolfeDen Emoji PFP Picker & True Sender Name Resolver (wp-06a.23)
 *
 * Dual-runtime UMD:
 *   - Browser: window.WolfeDenEmojiPfp
 *   - Node.js: module.exports
 *
 * Capabilities:
 *   1. Animal-first searchable emoji catalog + "Let agent pick" mode.
 *   2. Safe emoji PFP rendering (with single-letter initial fallback).
 *   3. True sender name resolution (NEVER substitutes model names like
 *      Neon, Claude, Gemini, antigravity-pro, local-basalt, codex-gpt).
 *   4. Editable emoji PFP persistence (localStorage + best-effort
 *      POST /api/alphas/<handle>/rename for non-builtin Alphas) with
 *      live refresh across chat messages, sidebar, thread header, and
 *      Pack Roster.
 *   5. + New Agent modal picker integration.
 */
(function (root, factory) {
  const api = factory(root);
  if (typeof module === "object" && module && typeof module.exports === "object") {
    module.exports = api;
  }
  if (root && typeof root === "object") {
    root.WolfeDenEmojiPfp = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : (typeof window !== "undefined" ? window : this), function (root) {
  "use strict";

  const STORAGE_KEY = "wolfeden_emoji_pfps_v1";
  const AUTO_PICK_VALUE = "auto";
  const POPOVER_ID = "epfpPopover";
  const NEW_AGENT_PICKER_ID = "epfpNewAgentField";
  // wp-3s5: the Agent Profile page's handle for the Human owner (matches
  // avatar_pipeline.HUMAN_AVATAR_HANDLE and WolfeDenAgentProfile.HUMAN_HANDLE).
  const HUMAN_PROFILE_HANDLE = "human";

  const CATEGORIES = Object.freeze([
    { id: "animals", label: "Animals", icon: "🐺" },
    { id: "nature", label: "Nature", icon: "🌿" },
    { id: "objects", label: "Objects", icon: "🚀" },
    { id: "symbols", label: "Symbols", icon: "✨" },
    { id: "faces", label: "Faces", icon: "😎" },
    { id: "tech", label: "Tech & Craft", icon: "💻" },
  ]);

  // Animals ALWAYS listed first.
  const CATALOG = Object.freeze([
    // --- Animals ---
    { emoji: "🐺", name: "Wolf", category: "animals", keywords: ["wolf", "canine", "pack", "alpha", "howl", "dog", "lupine"] },
    { emoji: "🦊", name: "Fox", category: "animals", keywords: ["fox", "clever", "kitsune", "canine", "orange", "swift"] },
    { emoji: "🐶", name: "Dog", category: "animals", keywords: ["dog", "pup", "puppy", "hound", "pet", "loyal", "canine"] },
    { emoji: "🐩", name: "Poodle", category: "animals", keywords: ["poodle", "dog", "curly", "fluffy", "pup", "fancy", "pet"] },
    { emoji: "🐕", name: "Service Dog", category: "animals", keywords: ["dog", "shiba", "pup", "canine", "guide"] },
    { emoji: "🐱", name: "Cat", category: "animals", keywords: ["cat", "kitty", "feline", "kitten", "pet"] },
    { emoji: "🐈‍⬛", name: "Black Cat", category: "animals", keywords: ["black cat", "cat", "feline", "night", "stealth"] },
    { emoji: "🦁", name: "Lion", category: "animals", keywords: ["lion", "king", "brave", "feline", "mane"] },
    { emoji: "🐯", name: "Tiger", category: "animals", keywords: ["tiger", "stripes", "feline", "fierce", "cat"] },
    { emoji: "🐆", name: "Leopard", category: "animals", keywords: ["leopard", "cheetah", "spotted", "fast", "feline"] },
    { emoji: "🐻", name: "Bear", category: "animals", keywords: ["bear", "grizzly", "strong", "forest", "cub"] },
    { emoji: "🐻‍❄️", name: "Polar Bear", category: "animals", keywords: ["polar bear", "bear", "arctic", "ice", "white"] },
    { emoji: "🐼", name: "Panda", category: "animals", keywords: ["panda", "bamboo", "bear", "calm", "cute"] },
    { emoji: "🐨", name: "Koala", category: "animals", keywords: ["koala", "eucalyptus", "chill", "marsupial"] },
    { emoji: "🐰", name: "Rabbit", category: "animals", keywords: ["rabbit", "bunny", "hare", "fast", "hop"] },
    { emoji: "🦉", name: "Owl", category: "animals", keywords: ["owl", "wise", "night", "bird", "watch", "scout"] },
    { emoji: "🦅", name: "Eagle", category: "animals", keywords: ["eagle", "bird", "raptor", "sky", "sharp", "vision"] },
    { emoji: "🦅", name: "Hawk", category: "animals", keywords: ["hawk", "falcon", "bird", "hunter", "fast"] },
    { emoji: "🐦", name: "Bird", category: "animals", keywords: ["bird", "raven", "sparrow", "fly", "song"] },
    { emoji: "🐧", name: "Penguin", category: "animals", keywords: ["penguin", "linux", "ice", "waddle", "bird"] },
    { emoji: "🦆", name: "Duck", category: "animals", keywords: ["duck", "rubber duck", "debug", "bird", "pond"] },
    { emoji: "🦢", name: "Swan", category: "animals", keywords: ["swan", "grace", "white", "lake", "bird"] },
    { emoji: "🦜", name: "Parrot", category: "animals", keywords: ["parrot", "bird", "tropical", "talk", "colorful"] },
    { emoji: "🦩", name: "Flamingo", category: "animals", keywords: ["flamingo", "pink", "bird", "balance"] },
    { emoji: "🦇", name: "Bat", category: "animals", keywords: ["bat", "night", "sonar", "stealth", "cave"] },
    { emoji: "🦝", name: "Raccoon", category: "animals", keywords: ["raccoon", "trash panda", "clever", "night", "bandit"] },
    { emoji: "🦡", name: "Badger", category: "animals", keywords: ["badger", "honey badger", "grit", "determined", "dig"] },
    { emoji: "🦦", name: "Otter", category: "animals", keywords: ["otter", "river", "playful", "swim", "cute"] },
    { emoji: "🦫", name: "Beaver", category: "animals", keywords: ["beaver", "builder", "engineer", "dam", "craft"] },
    { emoji: "🦔", name: "Hedgehog", category: "animals", keywords: ["hedgehog", "spiky", "tiny", "fast", "sonic"] },
    { emoji: "🐿️", name: "Chipmunk", category: "animals", keywords: ["chipmunk", "squirrel", "quick", "forest", "nut"] },
    { emoji: "🦌", name: "Deer", category: "animals", keywords: ["deer", "stag", "buck", "forest", "antler"] },
    { emoji: "🐴", name: "Horse", category: "animals", keywords: ["horse", "pony", "stallion", "fast", "ride"] },
    { emoji: "🦄", name: "Unicorn", category: "animals", keywords: ["unicorn", "magic", "myth", "horn", "rare"] },
    { emoji: "🐉", name: "Dragon", category: "animals", keywords: ["dragon", "fire", "myth", "legend", "wing"] },
    { emoji: "🐸", name: "Frog", category: "animals", keywords: ["frog", "toad", "hop", "pond", "green"] },
    { emoji: "🐢", name: "Turtle", category: "animals", keywords: ["turtle", "tortoise", "shell", "steady", "slow"] },
    { emoji: "🐍", name: "Snake", category: "animals", keywords: ["snake", "python", "serpent", "viper", "slither"] },
    { emoji: "🦎", name: "Lizard", category: "animals", keywords: ["lizard", "gecko", "reptile", "agile"] },
    { emoji: "🐬", name: "Dolphin", category: "animals", keywords: ["dolphin", "ocean", "smart", "swim", "wave"] },
    { emoji: "🐳", name: "Whale", category: "animals", keywords: ["whale", "ocean", "deep", "big", "docker"] },
    { emoji: "🦈", name: "Shark", category: "animals", keywords: ["shark", "ocean", "fin", "fast", "hunter"] },
    { emoji: "🐙", name: "Octopus", category: "animals", keywords: ["octopus", "multi", "parallel", "tentacle", "ocean"] },
    { emoji: "🦀", name: "Crab", category: "animals", keywords: ["crab", "rust", "shell", "beach", "claw"] },
    { emoji: "🦞", name: "Lobster", category: "animals", keywords: ["lobster", "red", "ocean", "claw"] },
    { emoji: "🦋", name: "Butterfly", category: "animals", keywords: ["butterfly", "transform", "wing", "grace", "bug"] },
    { emoji: "🐝", name: "Bee", category: "animals", keywords: ["bee", "worker", "hive", "buzz", "busy", "honey"] },
    { emoji: "🐞", name: "Ladybug", category: "animals", keywords: ["ladybug", "bug", "beetle", "qa", "luck"] },
    { emoji: "🦥", name: "Sloth", category: "animals", keywords: ["sloth", "calm", "chill", "hang"] },
    { emoji: "🦙", name: "Llama", category: "animals", keywords: ["llama", "alpaca", "wool", "local", "llm"] },
    { emoji: "🦘", name: "Kangaroo", category: "animals", keywords: ["kangaroo", "hop", "jump", "pouch"] },
    { emoji: "🦬", name: "Bison", category: "animals", keywords: ["bison", "buffalo", "strong", "herd"] },
    { emoji: "🦨", name: "Skunk", category: "animals", keywords: ["skunk", "stripe", "forest"] },
    { emoji: "🦭", name: "Seal", category: "animals", keywords: ["seal", "ocean", "bark", "approval"] },
    { emoji: "🦚", name: "Peacock", category: "animals", keywords: ["peacock", "feathers", "style", "bird"] },
    { emoji: "🐾", name: "Paw Prints", category: "animals", keywords: ["paw", "wolf", "dog", "cat", "track", "pack"] },

    // --- Nature ---
    { emoji: "🔥", name: "Fire", category: "nature", keywords: ["fire", "flame", "hot", "fast", "spark"] },
    { emoji: "⚡", name: "Lightning", category: "nature", keywords: ["lightning", "bolt", "fast", "electric", "flash", "zap"] },
    { emoji: "🌙", name: "Moon", category: "nature", keywords: ["moon", "crescent", "night", "lunar", "dark"] },
    { emoji: "⭐", name: "Star", category: "nature", keywords: ["star", "gold", "favorite", "shine"] },
    { emoji: "☀️", name: "Sun", category: "nature", keywords: ["sun", "day", "bright", "warm", "solar"] },
    { emoji: "❄️", name: "Snowflake", category: "nature", keywords: ["snow", "snowflake", "cold", "ice", "winter"] },
    { emoji: "🌊", name: "Wave", category: "nature", keywords: ["wave", "ocean", "water", "surf", "flow"] },
    { emoji: "🌲", name: "Evergreen", category: "nature", keywords: ["pine", "tree", "forest", "wood", "green"] },
    { emoji: "🌿", name: "Herb", category: "nature", keywords: ["herb", "leaf", "plant", "nature", "green"] },
    { emoji: "🍀", name: "Clover", category: "nature", keywords: ["clover", "luck", "green", "four leaf"] },
    { emoji: "🌸", name: "Blossom", category: "nature", keywords: ["cherry", "blossom", "flower", "sakura", "pink"] },
    { emoji: "🌻", name: "Sunflower", category: "nature", keywords: ["sunflower", "flower", "yellow", "bright"] },
    { emoji: "🍄", name: "Mushroom", category: "nature", keywords: ["mushroom", "fungi", "forest", "red"] },
    { emoji: "🌵", name: "Cactus", category: "nature", keywords: ["cactus", "desert", "plant", "resilient"] },
    { emoji: "⛰️", name: "Mountain", category: "nature", keywords: ["mountain", "peak", "summit", "climb"] },
    { emoji: "🌋", name: "Volcano", category: "nature", keywords: ["volcano", "lava", "eruption", "power"] },
    { emoji: "🌈", name: "Rainbow", category: "nature", keywords: ["rainbow", "color", "bridge", "sky"] },
    { emoji: "💎", name: "Gem", category: "nature", keywords: ["gem", "diamond", "crystal", "ruby", "polish"] },

    // --- Objects ---
    { emoji: "🚀", name: "Rocket", category: "objects", keywords: ["rocket", "launch", "ship", "fast", "space", "boost"] },
    { emoji: "👑", name: "Crown", category: "objects", keywords: ["crown", "lead", "king", "queen", "den", "alpha"] },
    { emoji: "🛡️", name: "Shield", category: "objects", keywords: ["shield", "guard", "security", "protect", "defend"] },
    { emoji: "⚔️", name: "Crossed Swords", category: "objects", keywords: ["sword", "battle", "dual", "review", "defense"] },
    { emoji: "🧭", name: "Compass", category: "objects", keywords: ["compass", "navigate", "guide", "north", "plan"] },
    { emoji: "🔭", name: "Telescope", category: "objects", keywords: ["telescope", "explore", "vision", "space", "scout"] },
    { emoji: "🔬", name: "Microscope", category: "objects", keywords: ["microscope", "research", "lab", "science", "inspect"] },
    { emoji: "🔧", name: "Wrench", category: "objects", keywords: ["wrench", "fix", "tool", "repair", "build"] },
    { emoji: "🔨", name: "Hammer", category: "objects", keywords: ["hammer", "build", "forge", "tool", "craft"] },
    { emoji: "⚙️", name: "Gear", category: "objects", keywords: ["gear", "cog", "settings", "engine", "system"] },
    { emoji: "💡", name: "Lightbulb", category: "objects", keywords: ["idea", "lightbulb", "bulb", "think", "spark"] },
    { emoji: "📚", name: "Books", category: "objects", keywords: ["book", "docs", "library", "read", "study"] },
    { emoji: "📜", name: "Scroll", category: "objects", keywords: ["scroll", "spec", "doc", "history", "rules"] },
    { emoji: "🔑", name: "Key", category: "objects", keywords: ["key", "access", "auth", "unlock", "secret"] },
    { emoji: "🔒", name: "Lock", category: "objects", keywords: ["lock", "secure", "private", "fence", "safe"] },
    { emoji: "🎯", name: "Target", category: "objects", keywords: ["target", "bullseye", "goal", "focus", "aim"] },
    { emoji: "🏆", name: "Trophy", category: "objects", keywords: ["trophy", "win", "award", "ship", "done"] },
    { emoji: "🎨", name: "Palette", category: "objects", keywords: ["palette", "design", "art", "ui", "ux", "paint"] },
    { emoji: "🎧", name: "Headphones", category: "objects", keywords: ["headphones", "audio", "music", "listen", "sound"] },
    { emoji: "☕", name: "Coffee", category: "objects", keywords: ["coffee", "espresso", "mug", "warm", "brew"] },
    { emoji: "🍵", name: "Tea", category: "objects", keywords: ["tea", "matcha", "calm", "warm", "cup"] },
    { emoji: "🔔", name: "Bell", category: "objects", keywords: ["bell", "alert", "notify", "ping", "watch"] },

    // --- Symbols ---
    { emoji: "✨", name: "Sparkles", category: "symbols", keywords: ["sparkles", "magic", "shine", "polish", "new"] },
    { emoji: "💫", name: "Dizzy Star", category: "symbols", keywords: ["star", "orbit", "swirl", "magic", "spark"] },
    { emoji: "🌟", name: "Glowing Star", category: "symbols", keywords: ["glow", "star", "bright", "hero"] },
    { emoji: "💜", name: "Purple Heart", category: "symbols", keywords: ["heart", "purple", "love", "care"] },
    { emoji: "🧡", name: "Orange Heart", category: "symbols", keywords: ["heart", "orange", "warm", "wolfeden"] },
    { emoji: "💚", name: "Green Heart", category: "symbols", keywords: ["heart", "green", "ok", "healthy"] },
    { emoji: "💙", name: "Blue Heart", category: "symbols", keywords: ["heart", "blue", "cool", "calm"] },
    { emoji: "♾️", name: "Infinity", category: "symbols", keywords: ["infinity", "loop", "forever", "cycle"] },
    { emoji: "⚛️", name: "Atom", category: "symbols", keywords: ["atom", "science", "react", "core", "physics"] },
    { emoji: "⚜️", name: "Fleur-de-lis", category: "symbols", keywords: ["fleur", "crest", "badge", "classic"] },
    { emoji: "☯️", name: "Yin Yang", category: "symbols", keywords: ["balance", "yin", "yang", "harmony"] },
    { emoji: "⚓", name: "Anchor", category: "symbols", keywords: ["anchor", "stable", "base", "ship", "port"] },
    { emoji: "🎵", name: "Music Note", category: "symbols", keywords: ["music", "note", "beat", "song", "audio"] },
    { emoji: "✅", name: "Check Mark", category: "symbols", keywords: ["check", "done", "ok", "verified", "green"] },

    // --- Faces ---
    { emoji: "😎", name: "Cool", category: "faces", keywords: ["cool", "sunglasses", "chill", "confident", "boss"] },
    { emoji: "😄", name: "Grin", category: "faces", keywords: ["smile", "happy", "grin", "joy", "cheerful"] },
    { emoji: "😉", name: "Wink", category: "faces", keywords: ["wink", "playful", "flirty", "sly"] },
    { emoji: "🤔", name: "Thinking", category: "faces", keywords: ["think", "thinking", "hmm", "analyze", "wonder"] },
    { emoji: "🧐", name: "Monocle", category: "faces", keywords: ["monocle", "inspect", "review", "audit", "detail"] },
    { emoji: "🤓", name: "Nerd", category: "faces", keywords: ["nerd", "glasses", "smart", "dev", "coder"] },
    { emoji: "😴", name: "Sleepy", category: "faces", keywords: ["sleep", "idle", "rest", "nap", "zzz"] },
    { emoji: "🤠", name: "Cowboy", category: "faces", keywords: ["cowboy", "hat", "yeehaw", "rancher"] },
    { emoji: "🤖", name: "Robot", category: "faces", keywords: ["robot", "bot", "ai", "agent", "auto"] },
    { emoji: "👾", name: "Alien Monster", category: "faces", keywords: ["arcade", "game", "pixel", "alien", "retro"] },
    { emoji: "👽", name: "Alien", category: "faces", keywords: ["alien", "space", "ufo", "cosmic"] },
    { emoji: "👻", name: "Ghost", category: "faces", keywords: ["ghost", "spooky", "stealth", "spirit"] },
    { emoji: "🧑‍🚀", name: "Astronaut", category: "faces", keywords: ["astronaut", "space", "explore", "pilot"] },
    { emoji: "🥷", name: "Ninja", category: "faces", keywords: ["ninja", "stealth", "fast", "shadow", "silent"] },
    { emoji: "🧙", name: "Wizard", category: "faces", keywords: ["wizard", "mage", "magic", "cast", "sage"] },
    { emoji: "🕵️", name: "Detective", category: "faces", keywords: ["detective", "debug", "investigate", "clue", "sleuth"] },

    // --- Tech & Craft ---
    { emoji: "💻", name: "Laptop", category: "tech", keywords: ["laptop", "code", "dev", "computer", "work"] },
    { emoji: "🖥️", name: "Desktop", category: "tech", keywords: ["desktop", "monitor", "screen", "pc", "workstation"] },
    { emoji: "⌨️", name: "Keyboard", category: "tech", keywords: ["keyboard", "type", "cli", "terminal", "code"] },
    { emoji: "🧠", name: "Brain", category: "tech", keywords: ["brain", "think", "memory", "smart", "plan"] },
    { emoji: "📡", name: "Satellite Dish", category: "tech", keywords: ["satellite", "signal", "bridge", "comms", "relay"] },
    { emoji: "🛰️", name: "Satellite", category: "tech", keywords: ["orbit", "satellite", "telemetry", "watch", "space"] },
    { emoji: "🔌", name: "Plug", category: "tech", keywords: ["plug", "api", "connect", "power", "mcp"] },
    { emoji: "🔋", name: "Battery", category: "tech", keywords: ["battery", "charge", "quota", "energy", "power"] },
    { emoji: "🧰", name: "Toolbox", category: "tech", keywords: ["toolbox", "tools", "kit", "fix", "skills"] },
    { emoji: "🏗️", name: "Construction", category: "tech", keywords: ["build", "crane", "infra", "architect", "scaffold"] },
    { emoji: "🧪", name: "Test Tube", category: "tech", keywords: ["test", "experiment", "qa", "lab", "science"] },
    { emoji: "📊", name: "Bar Chart", category: "tech", keywords: ["chart", "metrics", "stats", "analytics", "telemetry"] },
    { emoji: "🔍", name: "Magnifying Glass", category: "tech", keywords: ["search", "find", "recall", "inspect", "lens"] },
    { emoji: "🖌️", name: "Paintbrush", category: "tech", keywords: ["brush", "paint", "style", "css", "theme"] },
    { emoji: "✏️", name: "Pencil", category: "tech", keywords: ["pencil", "write", "edit", "docs", "draft"] },
    { emoji: "📐", name: "Triangular Ruler", category: "tech", keywords: ["ruler", "layout", "grid", "precision", "geometry"] },
  ]);

  // Deduplicate catalog entries while preserving exact order (animals first).
  const DEDUPED_CATALOG = (function () {
    const seen = new Set();
    const out = [];
    for (let i = 0; i < CATALOG.length; i += 1) {
      const entry = CATALOG[i];
      if (!entry || !entry.emoji || seen.has(entry.emoji)) continue;
      seen.add(entry.emoji);
      out.push(Object.freeze({
        emoji: entry.emoji,
        name: entry.name,
        category: entry.category,
        keywords: Object.freeze(entry.keywords.slice()),
      }));
    }
    return Object.freeze(out);
  })();

  const ANIMAL_EMOJIS = Object.freeze(
    DEDUPED_CATALOG.filter(function (e) { return e.category === "animals"; }).map(function (e) { return e.emoji; })
  );

  // Known model vendor / alias / display tokens that MUST NEVER appear as sender names.
  const MODEL_EXACT_TOKENS = new Set([
    "neon", "claude", "gemini", "codex", "gpt", "opus", "sonnet", "haiku",
    "fable", "astra", "sol", "luna", "argon", "hydrogen", "carbon", "helium",
    "deepseek", "glm", "qwen", "vllm", "basalt", "antigravity", "openrouter",
    "local-basalt", "local-vllm", "antigravity-pro", "antigravity-carbon",
    "antigravity-helium", "antigravity-flash", "antigravity-flash-lite",
    "codex-gpt", "codex-mini", "codex-astra", "claude-opus", "claude-sonnet",
    "claude-fable", "claude-haiku", "glm-pro", "glm-flash", "assistant",
    "model", "llm", "ai", "bot",
  ]);

  const MODEL_PREFIX_RE = /^(?:claude|gemini|gpt|codex|antigravity|local|deepseek|glm|qwen|anthropic|openai|google|meta-llama|openrouter|basalt|vllm)[-_/:]/i;
  const MODEL_EMBEDDED_RE = /\b(?:claude[-\s]?(?:opus|sonnet|haiku|fable|\d)|gemini[-\s]?\d|gpt[-\s]?\d|deepseek[-\s]?v\d|qwen[-\s]?\d|glm[-\s]?\d|local[-\s]?(?:basalt|vllm)|antigravity[-\s]?(?:pro|flash|carbon|helium|lite)|codex[-\s]?(?:gpt|mini|astra)|op\s*\d+\.\d+)\b/i;

  const GENERIC_TITLE_WORDS = new Set([
    "session", "thread", "new", "task", "fix", "feat", "feature", "bug",
    "chore", "docs", "test", "tests", "refactor", "pr", "wip", "draft",
    "audit", "review", "plan", "build", "run", "pup", "beta", "alpha",
    "agent", "worker", "manager", "user", "you", "system", "unknown",
  ]);

  // Built-in regex matching a leading emoji cluster (non-ASCII pictograph/symbol + optional VS16/ZWJ).
  const LEADING_EMOJI_RE = /^(\p{Extended_Pictographic}(?:\uFE0F|\u200D\p{Extended_Pictographic})*)/u;

  let _cfg = { doc: null, win: null, getState: null, fetchImpl: null, storage: null };
  let _cacheMap = null;
  let _popoverEl = null;
  let _popoverAnchor = null;
  let _popoverCleanup = null;
  let _newAgentEmoji = AUTO_PICK_VALUE;
  let _observer = null;
  let _refreshQueued = false;
  let _listenersBound = false;
  let _booted = false;
  const _subscribers = new Set();

  function esc(raw) {
    return String(raw === null || raw === undefined ? "" : raw)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function docOf() {
    if (_cfg.doc) return _cfg.doc;
    if (root && root.document) return root.document;
    if (typeof document !== "undefined") return document;
    return null;
  }

  function winOf() {
    if (_cfg.win) return _cfg.win;
    if (root && typeof root === "object") return root;
    if (typeof window !== "undefined") return window;
    return null;
  }

  function storageOf() {
    if (_cfg.storage && typeof _cfg.storage.getItem === "function") return _cfg.storage;
    const w = winOf();
    try {
      if (w && w.localStorage && typeof w.localStorage.getItem === "function") return w.localStorage;
    } catch (_) {}
    try {
      if (typeof localStorage !== "undefined" && localStorage) return localStorage;
    } catch (_) {}
    return null;
  }

  function fetchOf() {
    if (typeof _cfg.fetchImpl === "function") return _cfg.fetchImpl;
    const w = winOf();
    if (w && typeof w.fetch === "function") return w.fetch.bind(w);
    if (typeof fetch === "function") return fetch;
    return null;
  }

  function stateOf() {
    if (typeof _cfg.getState === "function") {
      try { return _cfg.getState() || null; } catch (_) { return null; }
    }
    try {
      /* global state */
      return (typeof state !== "undefined" && state && typeof state === "object") ? state : null;
    } catch (_) {
      return null;
    }
  }

  function alphasOf(explicit) {
    if (Array.isArray(explicit)) return explicit;
    const st = stateOf();
    return (st && Array.isArray(st.alphas)) ? st.alphas : [];
  }

  function getCategories() {
    return CATEGORIES.slice();
  }

  function getCatalog() {
    return DEDUPED_CATALOG.slice();
  }

  function isAutoPick(value) {
    return String(value === null || value === undefined ? "" : value).trim().toLowerCase() === AUTO_PICK_VALUE;
  }

  function isRawModelSlug(raw) {
    const text = String(raw === null || raw === undefined ? "" : raw).trim();
    if (!text) return false;
    const lower = text.toLowerCase();
    const norm = lower.replace(/[\s_]+/g, "-").replace(/^-+|-+$/g, "");
    if (MODEL_PREFIX_RE.test(lower)) return true;
    if (MODEL_EMBEDDED_RE.test(lower)) return true;
    if (norm.indexOf("-") !== -1 && MODEL_EXACT_TOKENS.has(norm)) return true;
    const stripped = lower.split(/[·(]/)[0].trim();
    if (stripped && stripped !== lower) {
      const strippedNorm = stripped.replace(/[\s_]+/g, "-").replace(/^-+|-+$/g, "");
      if (MODEL_PREFIX_RE.test(stripped) || MODEL_EMBEDDED_RE.test(stripped)) return true;
      if (strippedNorm.indexOf("-") !== -1 && MODEL_EXACT_TOKENS.has(strippedNorm)) return true;
    }
    return false;
  }

  function isModelName(raw) {
    const text = String(raw === null || raw === undefined ? "" : raw).trim();
    if (!text) return false;
    const lower = text.toLowerCase();
    if (MODEL_EXACT_TOKENS.has(lower)) return true;
    const norm = lower.replace(/[\s_]+/g, "-").replace(/^-+|-+$/g, "");
    if (MODEL_EXACT_TOKENS.has(norm)) return true;
    if (MODEL_PREFIX_RE.test(lower)) return true;
    if (MODEL_EMBEDDED_RE.test(lower)) return true;
    // Strip parenthetical qualifiers like "Gemini 4 Neon · Orchestrator" or "Claude (Opus)"
    const stripped = lower.split(/[·(]/)[0].trim();
    if (stripped && stripped !== lower) {
      if (MODEL_EXACT_TOKENS.has(stripped)) return true;
      if (MODEL_PREFIX_RE.test(stripped)) return true;
      if (MODEL_EMBEDDED_RE.test(stripped)) return true;
    }
    return false;
  }

  function sanitizeEmoji(raw) {
    const text = String(raw === null || raw === undefined ? "" : raw).trim();
    if (!text) return "";
    if (isAutoPick(text)) return "";
    if (text.length > 16) return "";
    if (/[<>"'&]/.test(text)) return "";
    if (/^[a-z0-9_./:-]+$/i.test(text)) return "";
    if (isModelName(text)) return "";
    return text;
  }

  function extractLeadingEmoji(raw) {
    const text = String(raw === null || raw === undefined ? "" : raw).trim();
    if (!text) return "";
    try {
      const m = LEADING_EMOJI_RE.exec(text);
      if (m && m[1]) return sanitizeEmoji(m[1]);
    } catch (_) {
      // Fallback for older runtimes without Unicode property escapes.
      const first = Array.from(text)[0] || "";
      if (first && first.codePointAt(0) > 0x2000) return sanitizeEmoji(first);
    }
    return "";
  }

  function searchEmojis(query, categoryId) {
    const q = String(query === null || query === undefined ? "" : query).trim().toLowerCase();
    const cat = String(categoryId || "animals").trim().toLowerCase();
    if (!q) {
      if (!cat || cat === "all") return DEDUPED_CATALOG.slice();
      return DEDUPED_CATALOG.filter(function (entry) { return entry.category === cat; });
    }
    const tokens = q.split(/\s+/).filter(Boolean);
    const matches = [];
    for (let i = 0; i < DEDUPED_CATALOG.length; i += 1) {
      const entry = DEDUPED_CATALOG[i];
      const haystack = [
        entry.emoji,
        entry.name.toLowerCase(),
        entry.category.toLowerCase(),
        entry.keywords.join(" ").toLowerCase(),
      ].join(" ");
      let ok = true;
      for (let t = 0; t < tokens.length; t += 1) {
        if (haystack.indexOf(tokens[t]) === -1) {
          ok = false;
          break;
        }
      }
      if (ok) matches.push(entry);
    }
    // Keep Animals matches ranked first on search.
    matches.sort(function (a, b) {
      const aAnimal = a.category === "animals" ? 0 : 1;
      const bAnimal = b.category === "animals" ? 0 : 1;
      if (aAnimal !== bAnimal) return aAnimal - bAnimal;
      const aExact = a.name.toLowerCase() === q ? 0 : (a.name.toLowerCase().indexOf(q) === 0 ? 1 : 2);
      const bExact = b.name.toLowerCase() === q ? 0 : (b.name.toLowerCase().indexOf(q) === 0 ? 1 : 2);
      if (aExact !== bExact) return aExact - bExact;
      return 0;
    });
    return matches;
  }

  function pickRandomAnimalEmoji(seed) {
    if (!ANIMAL_EMOJIS.length) return "🐺";
    if (seed !== undefined && seed !== null && String(seed).length > 0) {
      const str = String(seed);
      let h = 2166136261;
      for (let i = 0; i < str.length; i += 1) {
        h ^= str.charCodeAt(i);
        h = Math.imul(h, 16777619);
      }
      return ANIMAL_EMOJIS[Math.abs(h) % ANIMAL_EMOJIS.length];
    }
    return ANIMAL_EMOJIS[Math.floor(Math.random() * ANIMAL_EMOJIS.length)];
  }

  function normalizeHandle(raw) {
    return String(raw === null || raw === undefined ? "" : raw).trim().replace(/^@+/, "").toLowerCase();
  }

  function titleCaseHandle(raw) {
    const h = normalizeHandle(raw);
    if (!h) return "";
    return h.split(/[-_\s]+/).filter(Boolean).map(function (part) {
      return part.charAt(0).toUpperCase() + part.slice(1);
    }).join(" ");
  }

  function loadEmojiMap(storage) {
    const st = storage || storageOf();
    if (!st) return _cacheMap ? Object.assign({}, _cacheMap) : {};
    try {
      const raw = st.getItem(STORAGE_KEY);
      if (!raw) {
        _cacheMap = {};
        return {};
      }
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        _cacheMap = {};
        return {};
      }
      const clean = {};
      const keys = Object.keys(parsed);
      for (let i = 0; i < keys.length; i += 1) {
        const k = keys[i];
        const em = sanitizeEmoji(parsed[k]);
        if (em) clean[k] = em;
      }
      _cacheMap = clean;
      return Object.assign({}, clean);
    } catch (_) {
      _cacheMap = {};
      return {};
    }
  }

  function saveEmojiMap(map, storage) {
    const clean = {};
    const src = (map && typeof map === "object") ? map : {};
    const keys = Object.keys(src);
    for (let i = 0; i < keys.length; i += 1) {
      const em = sanitizeEmoji(src[keys[i]]);
      if (em) clean[keys[i]] = em;
    }
    _cacheMap = clean;
    const st = storage || storageOf();
    if (st && typeof st.setItem === "function") {
      try { st.setItem(STORAGE_KEY, JSON.stringify(clean)); } catch (_) {}
    }
    return Object.assign({}, clean);
  }

  function makeTargetKey(target) {
    if (!target || typeof target !== "object") return "";
    const type = String(target.type || "").trim().toLowerCase();
    if (type === "user") return "user";
    if (type === "handle" && target.handle) return "handle:" + normalizeHandle(target.handle);
    if (type === "thread" && target.threadId) return "thread:" + String(target.threadId).trim();
    if (target.key) return String(target.key).trim();
    if (target.handle) return "handle:" + normalizeHandle(target.handle);
    if (target.threadId) return "thread:" + String(target.threadId).trim();
    return "";
  }

  function _seatListHandle(seats, idSet) {
    if (!Array.isArray(seats)) return "";
    for (let j = 0; j < seats.length; j += 1) {
      const seat = seats[j];
      if (!seat || typeof seat !== "object") continue;
      const sTid = seat.thread_id ? String(seat.thread_id).trim() : "";
      if (sTid && idSet.has(sTid)) {
        const sh = normalizeHandle(seat.handle || seat.alpha_handle || "");
        if (sh) return sh;
      }
    }
    return "";
  }

  function resolveHandleFromState(threadId, aliasIds, stateObj) {
    const st = (stateObj && typeof stateObj === "object") ? stateObj : stateOf();
    if (!st) return "";
    const idSet = new Set();
    const visited = new Set();
    const queue = [];

    function enqueueId(raw) {
      const s = String(raw || "").trim();
      if (!s) return;
      idSet.add(s);
      if (!visited.has(s)) queue.push(s);
      if (s.indexOf("harness:") === 0) {
        const bare = s.slice("harness:".length).trim();
        if (bare) {
          idSet.add(bare);
          if (!visited.has(bare)) queue.push(bare);
        }
      } else if (s.indexOf(":") === -1) {
        const prefixed = "harness:" + s;
        idSet.add(prefixed);
        if (!visited.has(prefixed)) queue.push(prefixed);
      }
    }

    enqueueId(threadId);
    if (Array.isArray(aliasIds)) {
      for (let i = 0; i < aliasIds.length; i += 1) {
        if (aliasIds[i]) enqueueId(aliasIds[i]);
      }
    }
    if (!idSet.size) return "";

    if (Array.isArray(st.sessions) && st.sessions.length) {
      const byId = new Map();
      for (let i = 0; i < st.sessions.length; i += 1) {
        const s = st.sessions[i];
        if (!s || typeof s !== "object") continue;
        const sid = s.id ? String(s.id).trim() : "";
        if (sid && !byId.has(sid)) byId.set(sid, s);
        const rid = s.run_id ? String(s.run_id).trim() : "";
        if (rid) {
          if (!byId.has(rid)) byId.set(rid, s);
          const pref = "harness:" + rid;
          if (!byId.has(pref)) byId.set(pref, s);
        }
        if (Array.isArray(s.alias_ids)) {
          for (let j = 0; j < s.alias_ids.length; j += 1) {
            const aid = s.alias_ids[j] ? String(s.alias_ids[j]).trim() : "";
            if (aid && !byId.has(aid)) byId.set(aid, s);
          }
        }
      }

      let hops = 0;
      const MAX_HOPS = 64;
      while (queue.length && hops < MAX_HOPS) {
        const cur = queue.shift();
        if (!cur || visited.has(cur)) continue;
        visited.add(cur);
        hops += 1;
        const s = byId.get(cur);
        if (!s) continue;
        if (s.id) enqueueId(s.id);
        if (Array.isArray(s.alias_ids)) {
          for (let j = 0; j < s.alias_ids.length; j += 1) {
            if (s.alias_ids[j]) enqueueId(s.alias_ids[j]);
          }
        }
        const sh = normalizeHandle(s.alpha_handle || s.lead_alpha_handle || "");
        if (sh) return sh;
        if (s.rotated_from) enqueueId(s.rotated_from);
      }
    }

    const dl = st.denLead;
    if (dl && typeof dl === "object") {
      const dlTid = dl.thread_id ? String(dl.thread_id).trim() : "";
      if (dlTid && idSet.has(dlTid)) {
        const dh = normalizeHandle(dl.alpha_handle || (dl.alpha && dl.alpha.handle) || "");
        if (dh) return dh;
      }
    }

    if (Array.isArray(st.projects)) {
      for (let i = 0; i < st.projects.length; i += 1) {
        const proj = st.projects[i];
        if (!proj || typeof proj !== "object") continue;
        const pTid = proj.lead_thread_id ? String(proj.lead_thread_id).trim() : "";
        if (pTid && idSet.has(pTid)) {
          const ph = normalizeHandle(proj.lead_alpha_handle || "");
          if (ph) return ph;
        }
        const pSeatHit = _seatListHandle(proj.alpha_seats, idSet) || _seatListHandle(proj.domain_alphas, idSet);
        if (pSeatHit) return pSeatHit;
        if (Array.isArray(proj.packs)) {
          for (let j = 0; j < proj.packs.length; j += 1) {
            const pk = proj.packs[j];
            if (!pk || typeof pk !== "object") continue;
            const pkTid = pk.lead_thread_id ? String(pk.lead_thread_id).trim() : "";
            if (pkTid && idSet.has(pkTid)) {
              const pkh = normalizeHandle(pk.lead_alpha_handle || "");
              if (pkh) return pkh;
            }
            const pkSeatHit = _seatListHandle(pk.domain_alphas, idSet) || _seatListHandle(pk.alpha_seats, idSet);
            if (pkSeatHit) return pkSeatHit;
          }
        }
      }
    }

    const alphaList = alphasOf(st.alphas);
    if (alphaList.length) {
      for (let i = 0; i < alphaList.length; i += 1) {
        const alpha = alphaList[i];
        if (!alpha || typeof alpha !== "object") continue;
        const ah = normalizeHandle(alpha.handle || "");
        if (!ah) continue;
        const tids = [alpha.thread_id, alpha.active_thread_id, alpha.session_id];
        for (let k = 0; k < tids.length; k += 1) {
          const atid = tids[k] ? String(tids[k]).trim() : "";
          if (atid && idSet.has(atid)) return ah;
        }
      }
    }
    return "";
  }

  function findAlpha(alphas, opts) {
    const list = alphasOf(alphas);
    if (!list.length) return null;
    const nameLower = String((opts && opts.name) || "").trim().toLowerCase();
    const tid = String((opts && opts.threadId) || "").trim();
    const aliasArr = (opts && Array.isArray(opts.aliasIds)) ? opts.aliasIds : [];
    const aliasSet = new Set();
    for (let a = 0; a < aliasArr.length; a += 1) {
      if (aliasArr[a]) aliasSet.add(String(aliasArr[a]).trim());
    }
    let handle = normalizeHandle(opts && opts.handle);
    if (!handle && (tid || aliasSet.size)) {
      handle = resolveHandleFromState(tid, aliasArr, stateOf());
    }
    for (let i = 0; i < list.length; i += 1) {
      const alpha = list[i];
      if (!alpha || typeof alpha !== "object") continue;
      const ah = normalizeHandle(alpha.handle);
      const aAliases = Array.isArray(alpha.aliases) ? alpha.aliases.map(normalizeHandle) : [];
      if (handle && (ah === handle || aAliases.indexOf(handle) !== -1)) return alpha;
      if (tid && alpha.thread_id && String(alpha.thread_id).trim() === tid) return alpha;
      if (aliasSet.size && alpha.thread_id && aliasSet.has(String(alpha.thread_id).trim())) return alpha;
    }
    if (nameLower && !isModelName(nameLower)) {
      for (let i = 0; i < list.length; i += 1) {
        const alpha = list[i];
        if (!alpha || typeof alpha !== "object") continue;
        if (String(alpha.name || "").trim().toLowerCase() === nameLower) return alpha;
      }
    }
    return null;
  }

  function parsePrefixName(rawTitle) {
    let text = String(rawTitle === null || rawTitle === undefined ? "" : rawTitle).trim();
    if (!text) return "";
    // Strip leading emojis and spaces.
    let guard = 0;
    while (guard < 4) {
      const em = extractLeadingEmoji(text);
      if (!em) break;
      text = text.slice(em.length).trim();
      guard += 1;
    }
    text = text.replace(/^[\[\(]\s*[^\]\)]{1,20}\s*[\]\)]\s*/g, "").trim();
    if (!text) return "";
    // Split on common WolfeDen prefix separators: "Juniper · wp-06a.23", "Sara — Den Lead", "Torin: fix..."
    const parts = text.split(/\s*(?:·|—|–|\||:|\s-\s)\s*/);
    let head = String(parts[0] || "").trim().replace(/^@+/, "");
    // Handle single-word prefix like "Juniper/task" or "Torin (Alpha)"
    head = head.split(/\s+\(/)[0].trim();
    if (!head) return "";
    // Accept 1-2 capitalized/name-like words when there was a separator, or a single short name word.
    const words = head.split(/\s+/).filter(Boolean);
    if (words.length > 2) return "";
    if (words.length === 2 && parts.length < 2) return "";
    if (!/^[A-Za-z][A-Za-z0-9'’-]{1,22}(?:\s+[A-Za-z][A-Za-z0-9'’-]{1,20})?$/.test(head)) return "";
    const firstLower = words[0].toLowerCase();
    if (GENERIC_TITLE_WORDS.has(firstLower)) return "";
    if (isModelName(head) || isModelName(firstLower)) return "";
    // Reject ticket/bead IDs like "wp-06a" or "pr-123".
    if (/^(?:wp|pr|brg|cmt|run|msg|feat|fix|bug)[-_]/i.test(head)) return "";
    return head;
  }

  function resolveTrueSenderName(opts) {
    const o = (opts && typeof opts === "object") ? opts : {};
    const item = (o.item && typeof o.item === "object") ? o.item : {};
    const meta = (o.meta && typeof o.meta === "object") ? o.meta : {};
    const sm = (item.sender_meta && typeof item.sender_meta === "object") ? item.sender_meta : {};
    const alphas = alphasOf(o.alphas);

    const tid = meta.id || item.thread_id || "";
    const handleHint = normalizeHandle(
      o.handle || sm.handle || item.alpha_handle || item.agent_handle ||
      meta.alpha_handle || meta.lead_alpha_handle ||
      resolveHandleFromState(tid, meta.alias_ids, stateOf()) || ""
    );
    const alpha = findAlpha(alphas, {
      handle: handleHint,
      name: sm.name || item.sender_name || meta.alpha_name || "",
      threadId: tid,
      aliasIds: meta.alias_ids,
    });

    const candidates = [
      { value: sm.name, fromRoster: false },
      { value: item.sender_name, fromRoster: false },
      { value: item.author_name, fromRoster: false },
      { value: (item.sender && String(item.sender).toLowerCase() !== "user" && String(item.sender).toLowerCase() !== "you") ? item.sender : "", fromRoster: false },
      { value: alpha && alpha.name, fromRoster: true },
      { value: meta.alpha_name, fromRoster: false },
      { value: meta.persona_name, fromRoster: false },
      { value: meta.sender_name, fromRoster: false },
      { value: meta.lead_name, fromRoster: false },
      { value: meta.lead_alpha && meta.lead_alpha.name, fromRoster: true },
      { value: parsePrefixName(meta.display_title), fromRoster: false },
      { value: parsePrefixName(meta.title), fromRoster: false },
      { value: parsePrefixName(meta.label), fromRoster: false },
      { value: handleHint ? titleCaseHandle(handleHint) : "", fromRoster: Boolean(alpha) },
      { value: o.fallback, fromRoster: false },
    ];

    for (let i = 0; i < candidates.length; i += 1) {
      const entry = candidates[i];
      const cand = String(entry.value === null || entry.value === undefined ? "" : entry.value).trim();
      if (!cand) continue;
      const lower = cand.toLowerCase();
      if (lower === "user" || lower === "you") continue;
      if (entry.fromRoster ? isRawModelSlug(cand) : isModelName(cand)) continue;
      return cand;
    }

    const role = String(meta.role || meta.tier || "").trim().toLowerCase();
    if (role === "den_lead" || role === "meta_alpha") return "Den Lead";
    if (role === "alpha") return "Alpha";
    if (role === "beta") return "Beta";
    if (role === "pup") return "Pup";
    if (role === "reviewer") return "Reviewer";
    return "Agent";
  }

  function resolveEmojiPfp(opts) {
    const o = (opts && typeof opts === "object") ? opts : {};
    const map = (o.emojiMap && typeof o.emojiMap === "object") ? o.emojiMap : loadEmojiMap(o.storage);
    const kind = String(o.kind || "").trim().toLowerCase();
    if (kind === "user" || kind === "human") {
      return sanitizeEmoji(map.user || "");
    }
    const meta = (o.meta && typeof o.meta === "object") ? o.meta : {};
    const session = (o.session && typeof o.session === "object") ? o.session : {};
    const sm = (o.senderMeta && typeof o.senderMeta === "object") ? o.senderMeta : {};
    const tid = String(o.threadId || meta.id || session.id || sm.thread_id || "").trim();
    const aliasIds = Array.isArray(meta.alias_ids) ? meta.alias_ids : (Array.isArray(session.alias_ids) ? session.alias_ids : []);
    const handle = normalizeHandle(
      o.handle || sm.handle || meta.alpha_handle || meta.lead_alpha_handle ||
      session.alpha_handle || session.lead_alpha_handle ||
      resolveHandleFromState(tid, aliasIds, stateOf()) || ""
    );
    const nameHint = String(o.name || sm.name || meta.alpha_name || "").trim();

    // 1. User's explicit local override for this thread.
    if (tid && map["thread:" + tid]) return sanitizeEmoji(map["thread:" + tid]);
    for (let i = 0; i < aliasIds.length; i += 1) {
      if (aliasIds[i] && map["thread:" + String(aliasIds[i])]) return sanitizeEmoji(map["thread:" + String(aliasIds[i])]);
    }
    // 2. User's explicit local override for this handle.
    if (handle && map["handle:" + handle]) return sanitizeEmoji(map["handle:" + handle]);

    // 3. Matching Alpha record from /api/alphas.
    const alpha = findAlpha(o.alphas, { handle: handle, name: nameHint, threadId: tid, aliasIds: aliasIds });
    if (alpha) {
      const aHandle = normalizeHandle(alpha.handle);
      if (aHandle && map["handle:" + aHandle]) return sanitizeEmoji(map["handle:" + aHandle]);
      const aEmoji = sanitizeEmoji(alpha.emoji || alpha.avatar_emoji || alpha.avatar || "");
      if (aEmoji) return aEmoji;
    }

    // 4. Explicit metadata fields on sender_meta / meta / session.
    const metaCandidates = [
      sm.emoji, sm.avatar_emoji,
      meta.emoji, meta.avatar_emoji,
      session.emoji, session.avatar_emoji,
    ];
    for (let i = 0; i < metaCandidates.length; i += 1) {
      const em = sanitizeEmoji(metaCandidates[i]);
      if (em) return em;
    }

    // 5. Leading emoji in title/display_title/label.
    const titleCandidates = [o.title, meta.display_title, meta.title, meta.label, session.display_title, session.title, session.label];
    for (let i = 0; i < titleCandidates.length; i += 1) {
      const em = extractLeadingEmoji(titleCandidates[i]);
      if (em) return em;
    }
    return "";
  }

  function initialLetter(name, fallback) {
    const src = String(name || fallback || "A").trim();
    if (!src) return "A";
    const cleaned = src.replace(/^[^A-Za-z0-9]+/, "");
    const ch = (cleaned || src).charAt(0).toUpperCase();
    return ch || "A";
  }

  function renderAvatarHtml(opts) {
    const o = (opts && typeof opts === "object") ? opts : {};
    const em = sanitizeEmoji(o.emoji);
    const labelName = String(o.name || "Agent").trim() || "Agent";
    const content = em || initialLetter(labelName, o.fallbackLetter);
    const classes = ["epfp-avatar", em ? "is-emoji" : "is-initial"];
    if (o.className) classes.push(String(o.className).trim());
    if (o.editable) classes.push("is-editable");
    // wp-3s5: an editable PFP opens the Agent Profile page on click, so its
    // default title says "View profile". The one exception is a thread-scoped
    // PFP with no roster handle, which keeps the legacy inline emoji popover.
    const opensProfile = o.editable && !(o.targetType === "thread" && !o.targetHandle);
    const defaultTitle = opensProfile
      ? ("View profile for " + labelName)
      : ("Change emoji avatar for " + labelName);
    const titleText = String(o.title || (o.editable ? defaultTitle : labelName));
    const ariaLabel = String(o.ariaLabel || titleText);

    const attrs = [
      'class="' + esc(classes.join(" ")) + '"',
      'title="' + esc(titleText) + '"',
    ];
    if (o.targetType) attrs.push('data-epfp-type="' + esc(o.targetType) + '"');
    if (o.targetKey) attrs.push('data-epfp-key="' + esc(o.targetKey) + '"');
    if (o.targetHandle) attrs.push('data-epfp-handle="' + esc(normalizeHandle(o.targetHandle)) + '"');
    if (o.targetThreadId) attrs.push('data-epfp-thread="' + esc(String(o.targetThreadId)) + '"');
    if (labelName) attrs.push('data-epfp-name="' + esc(labelName) + '"');

    if (o.editable) {
      attrs.push('type="button"');
      attrs.push('data-epfp-edit="1"');
      attrs.push('aria-label="' + esc(ariaLabel) + '"');
      return "<button " + attrs.join(" ") + ">" + esc(content) + "</button>";
    }
    attrs.push('aria-hidden="true"');
    return "<span " + attrs.join(" ") + ">" + esc(content) + "</span>";
  }

  function isNonAlphaWorkerRole(rawRole) {
    const role = String(rawRole || "").trim().toLowerCase();
    return role === "pup" || role === "beta" || role === "reviewer" || role === "worker";
  }

  function resolveTargetForMeta(meta, alphas, senderMeta, senderName) {
    const m = (meta && typeof meta === "object") ? meta : {};
    const sm = (senderMeta && typeof senderMeta === "object") ? senderMeta : {};
    const tid = String(sm.thread_id || m.id || "").trim();
    const handle = normalizeHandle(
      sm.handle || m.alpha_handle || m.lead_alpha_handle ||
      resolveHandleFromState(tid, m.alias_ids, stateOf()) || ""
    );
    const allowNameFallback = !handle && !isNonAlphaWorkerRole(sm.role || m.role || m.tier || "");
    const candidateName = allowNameFallback
      ? String(
          senderName ||
          sm.name ||
          m.alpha_name ||
          m.persona_name ||
          m.sender_name ||
          m.lead_name ||
          (m.lead_alpha && m.lead_alpha.name) ||
          parsePrefixName(m.display_title) ||
          parsePrefixName(m.title) ||
          parsePrefixName(m.label) ||
          ""
        ).trim()
      : "";
    const alpha = findAlpha(alphas, {
      handle: handle,
      name: candidateName,
      threadId: tid,
      aliasIds: m.alias_ids,
    });
    if (alpha && alpha.handle) {
      return {
        type: "handle",
        key: "handle:" + normalizeHandle(alpha.handle),
        handle: normalizeHandle(alpha.handle),
        threadId: tid,
        builtin: Boolean(alpha.builtin),
      };
    }
    if (handle) {
      return { type: "handle", key: "handle:" + handle, handle: handle, threadId: tid, builtin: false };
    }
    return { type: "thread", key: tid ? ("thread:" + tid) : "", handle: "", threadId: tid, builtin: false };
  }

  function renderAssistantRoleHtml(item, meta, alphas, modelDisplay, modelTip, tsText, fam, famLetter) {
    const it = (item && typeof item === "object") ? item : {};
    const m = (meta && typeof meta === "object") ? meta : {};
    const alphaList = alphasOf(alphas);
    const senderName = resolveTrueSenderName({ item: it, meta: m, alphas: alphaList });
    const target = resolveTargetForMeta(m, alphaList, it.sender_meta, senderName);
    const emoji = resolveEmojiPfp({
      meta: m,
      senderMeta: it.sender_meta,
      alphas: alphaList,
      handle: target.handle,
      threadId: target.threadId,
      name: senderName,
    });
    const safeFam = String(fam || "unknown").replace(/[^a-z0-9_-]/gi, "") || "unknown";
    const avatarHtml = renderAvatarHtml({
      emoji: emoji,
      name: senderName,
      fallbackLetter: famLetter || "A",
      className: "msg-avatar" + (emoji ? "" : (" fam-" + safeFam)),
      editable: Boolean(target.key),
      targetType: target.type,
      targetKey: target.key,
      targetHandle: target.handle,
      targetThreadId: target.threadId,
      title: target.key ? undefined : senderName,
    });
    const cleanModel = String(modelDisplay || "").trim();
    const modelChip = cleanModel
      ? '<span class="epfp-sender-model" title="' + esc(modelTip || cleanModel) + '">' + esc(cleanModel) + "</span>"
      : "";
    return (
      '<div class="msg-role">' +
        '<span class="msg-role-left">' +
          avatarHtml +
          '<span class="msg-sender-name">' + esc(senderName) + "</span>" +
          modelChip +
        "</span>" +
        '<span class="msg-role-right"><span class="ts">' + esc(tsText || "") + "</span></span>" +
      "</div>"
    );
  }

  function renderAgentAvatarHtml(senderMeta, authorName, authorHandle, effKind, alphas) {
    const sm = (senderMeta && typeof senderMeta === "object") ? senderMeta : {};
    const alphaList = alphasOf(alphas);
    const safeName = resolveTrueSenderName({
      item: { sender_meta: sm, sender: authorName },
      alphas: alphaList,
      handle: authorHandle,
      fallback: "Agent",
    });
    const target = resolveTargetForMeta({}, alphaList, sm);
    if (!target.handle && authorHandle) {
      target.handle = normalizeHandle(authorHandle);
      target.type = "handle";
      target.key = "handle:" + target.handle;
    }
    const emoji = resolveEmojiPfp({
      senderMeta: sm,
      alphas: alphaList,
      handle: target.handle,
      threadId: target.threadId,
      name: safeName,
    });
    const safeKind = String(effKind || "agent").replace(/[^a-z0-9_-]/gi, "") || "agent";
    return {
      name: safeName,
      emoji: emoji,
      html: renderAvatarHtml({
        emoji: emoji,
        name: safeName,
        fallbackLetter: "A",
        className: "msg-avatar msg-agent-avatar kind-" + safeKind,
        editable: Boolean(target.key),
        targetType: target.type,
        targetKey: target.key,
        targetHandle: target.handle,
        targetThreadId: target.threadId,
      }),
    };
  }

  function renderUserAvatarHtml() {
    const emoji = resolveEmojiPfp({ kind: "user" });
    return renderAvatarHtml({
      emoji: emoji,
      name: "You",
      fallbackLetter: "Y",
      className: "msg-avatar epfp-user-avatar",
      editable: true,
      targetType: "user",
      targetKey: "user",
      // wp-3s5: the user's own PFP opens the Human profile (#agent=human),
      // which hosts Upload / Regenerate portrait and the emoji picker.
      title: "View your profile",
    });
  }

  function renderSidebarAvatarHtml(session, alphas) {
    const s = (session && typeof session === "object") ? session : {};
    const alphaList = alphasOf(alphas);
    const target = resolveTargetForMeta(s, alphaList);
    const displayName = resolveTrueSenderName({ meta: s, alphas: alphaList, fallback: String(s.display_title || s.label || "Agent") });
    const emoji = resolveEmojiPfp({ session: s, meta: s, alphas: alphaList, handle: target.handle, threadId: target.threadId, name: displayName });
    return renderAvatarHtml({
      emoji: emoji,
      name: displayName,
      fallbackLetter: initialLetter(s.display_title || s.label || displayName, "A"),
      className: "epfp-sidebar-avatar",
      editable: false,
      targetType: target.type,
      targetKey: target.key,
      targetHandle: target.handle,
      targetThreadId: target.threadId,
      title: displayName,
    });
  }

  function setEmojiPfp(target, rawEmoji, opts) {
    const o = (opts && typeof opts === "object") ? opts : {};
    const t = (target && typeof target === "object") ? target : {};
    const key = makeTargetKey(t);
    if (!key) return Promise.resolve({ ok: false, error: "missing target key" });

    const nextEmoji = sanitizeEmoji(rawEmoji);
    const map = loadEmojiMap(o.storage);
    if (nextEmoji) map[key] = nextEmoji;
    else delete map[key];
    saveEmojiMap(map, o.storage);

    const handle = normalizeHandle(t.handle);
    const st = stateOf();
    const alpha = findAlpha(st && st.alphas, { handle: handle, threadId: t.threadId });
    if (alpha && nextEmoji) {
      alpha.emoji = nextEmoji;
    } else if (alpha && !nextEmoji) {
      delete alpha.emoji;
    }

    refreshAll(!nextEmoji ? { allowClear: true } : undefined);
    notifySubscribers({ key: key, emoji: nextEmoji, target: t });

    const persistRemote = o.persistRemote !== false;
    const fetchFn = fetchOf();
    if (persistRemote && fetchFn && nextEmoji && handle && !(alpha && alpha.builtin)) {
      return Promise.resolve(fetchFn("/api/alphas/" + encodeURIComponent(handle) + "/rename", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ emoji: nextEmoji }),
      })).then(function (res) {
        return { ok: Boolean(res && res.ok), emoji: nextEmoji, key: key, remote: true };
      }).catch(function () {
        return { ok: true, emoji: nextEmoji, key: key, remote: false };
      });
    }
    return Promise.resolve({ ok: true, emoji: nextEmoji, key: key, remote: false });
  }

  // wp-9sh: generated-portrait overlay bookkeeping.
  //
  // alpha-self-pfp.js (wp-l4a) injects `<img class="aspfp-img">` into an avatar
  // host and marks it `has-aspfp-img`. Two writers own every avatar button in
  // this module — `syncHeaderAvatar()` for `.epfp-header-avatar` and the
  // `refreshAll()` sweep for everything the picker renders — and both re-run on
  // every header re-sync / session poll. A blanket `className` / `textContent`
  // assignment destroys the injected <img> and strips the marker class that
  // hides the glyph behind it, leaving an empty (or broken) slot.
  const OVERLAY_IMG_SELECTOR = ".aspfp-img, .aspfp-user-img";

  /** True when *node* currently renders a live generated portrait. */
  function isNodeShowingPortrait(node) {
    if (!node || !node.classList || !node.classList.contains("has-aspfp-img")) return false;
    return Boolean(node.querySelector && node.querySelector(OVERLAY_IMG_SELECTOR));
  }

  /**
   * True when *node* already renders the portrait belonging to *target*. Any
   * identity change (key / handle / thread) means the overlay is stale and must
   * be rebuilt rather than preserved.
   */
  function nodeKeepsOverlay(node, target) {
    if (!isNodeShowingPortrait(node)) return false;
    if (!target || !target.key) return true;
    if (node.getAttribute("data-epfp-key") !== target.key) return false;
    if (node.getAttribute("data-epfp-handle") !== (target.handle || "")) return false;
    if (node.getAttribute("data-epfp-thread") !== (target.threadId || "")) return false;
    return true;
  }

  /**
   * Drop a stale generated-portrait overlay (marker class first, so the emoji /
   * initial text written next is visible immediately), then let
   * alpha-self-pfp.js rebuild it for the new target.
   */
  function clearNodeOverlay(node, doc) {
    if (!node) return;
    if (node.classList) {
      node.classList.remove("has-aspfp-img");
      node.classList.remove("has-aspfp-user-img");
    }
    const imgs = (node.querySelectorAll && doc && typeof doc.createElement === "function")
      ? node.querySelectorAll(OVERLAY_IMG_SELECTOR)
      : null;
    if (imgs) {
      for (let i = 0; i < imgs.length; i += 1) {
        const img = imgs[i];
        if (img && img.parentNode) img.parentNode.removeChild(img);
      }
    }
    if (typeof node.removeAttribute === "function") node.removeAttribute("data-aspfp-fallback");
  }

  /**
   * Hand the freshly-written avatar host to alpha-self-pfp.js so the new Alpha's
   * WebP lands in the same frame instead of waiting for an unrelated re-sync.
   *
   * `applyLiveAvatars()` is preferred over `refresh()`: the latter re-renders
   * the settings card first (and is aborted if that throws), while the former is
   * exactly the avatar sweep this needs. Both are exported (wp-l4a.4).
   */
  function notifyLiveAvatars() {
    const w = winOf();
    const api = w && w.WolfeDenAlphaSelfPfp;
    if (!api) return;
    const run = (typeof api.applyLiveAvatars === "function") ? api.applyLiveAvatars : api.refresh;
    if (typeof run !== "function") return;
    try {
      run();
    } catch (_) {}
  }

  function syncHeaderAvatar(threadHeaderEl, meta, alphas, opts) {
    const doc = docOf();
    if (!threadHeaderEl || !doc || typeof threadHeaderEl.querySelector !== "function") return;
    const left = threadHeaderEl.querySelector(".header-left");
    const titleEl = threadHeaderEl.querySelector("#hdrTitle");
    if (!left || !titleEl) return;
    const existing = left.querySelector(".epfp-header-avatar");
    if (!meta || !meta.id) {
      if (existing && existing.parentNode) existing.parentNode.removeChild(existing);
      return;
    }
    const allowClear = Boolean(opts && opts.allowClear);
    const alphaList = alphasOf(alphas);
    const target = resolveTargetForMeta(meta, alphaList);
    const senderName = resolveTrueSenderName({ meta: meta, alphas: alphaList, fallback: String(meta.display_title || meta.label || "Agent") });
    const emoji = resolveEmojiPfp({ meta: meta, alphas: alphaList, handle: target.handle, threadId: target.threadId, name: senderName });
    if (
      !emoji && !allowClear && !alphaList.length && existing &&
      existing.getAttribute && existing.getAttribute("data-epfp-thread") === String(meta.id) &&
      existing.classList && existing.classList.contains("is-emoji") && sanitizeEmoji(existing.textContent)
    ) {
      return;
    }
    const keepOverlay = nodeKeepsOverlay(existing, target);
    const btn = existing || doc.createElement("button");
    btn.type = "button";
    if (!keepOverlay) {
      // Same target identity is not preserved, so any overlay on the button is
      // stale: drop it before the class/text rewrite below cannibalises it.
      clearNodeOverlay(btn, doc);
    }
    btn.className = "epfp-avatar epfp-header-avatar is-editable "
      + (emoji ? "is-emoji" : "is-initial")
      + (keepOverlay ? " has-aspfp-img" : "");
    btn.setAttribute("data-epfp-edit", "1");
    btn.setAttribute("data-epfp-type", target.type);
    btn.setAttribute("data-epfp-key", target.key);
    btn.setAttribute("data-epfp-handle", target.handle);
    btn.setAttribute("data-epfp-thread", target.threadId);
    btn.setAttribute("data-epfp-name", senderName);
    btn.setAttribute("title", "View profile for " + senderName);
    btn.setAttribute("aria-label", "View profile for " + senderName);
    if (!keepOverlay) {
      // Safe only when no live <img class="aspfp-img"> occupies the slot: this
      // assignment destroys every child node, portrait included.
      btn.textContent = emoji || initialLetter(senderName, "A");
    }
    if (!existing && typeof left.insertBefore === "function") {
      left.insertBefore(btn, titleEl);
    }
    if (!keepOverlay) {
      // New button or a different Alpha: render its portrait now rather than at
      // the next header re-sync, so the header never shows a blank slot.
      notifyLiveAvatars();
    }
  }

  function enhanceTeamDenAvatars(doc, opts) {
    const d = doc || docOf();
    if (!d || typeof d.querySelectorAll !== "function") return;
    const allowClear = Boolean(opts && opts.allowClear);
    const st = stateOf();
    const sessions = (st && Array.isArray(st.sessions)) ? st.sessions : [];
    const alphas = alphasOf(st && st.alphas);
    const byId = new Map();
    for (let i = 0; i < sessions.length; i += 1) {
      if (sessions[i] && sessions[i].id) byId.set(String(sessions[i].id), sessions[i]);
    }

    // 1. Pack Roster rows (.td-roster-row)
    const rosterRows = d.querySelectorAll(".td-roster-row[data-roster-session]");
    for (let i = 0; i < rosterRows.length; i += 1) {
      const row = rosterRows[i];
      const sid = row.getAttribute("data-roster-session") || "";
      const sess = byId.get(sid) || { id: sid };
      const mono = row.querySelector(".td-avatar-monogram");
      if (!mono) continue;
      const target = resolveTargetForMeta(sess, alphas);
      if (target.handle && typeof mono.setAttribute === "function") {
        mono.setAttribute("data-epfp-handle", target.handle);
      }
      const emoji = resolveEmojiPfp({ session: sess, meta: sess, alphas: alphas, handle: target.handle, threadId: sid });
      if (emoji) {
        if (!mono.getAttribute("data-epfp-orig")) mono.setAttribute("data-epfp-orig", mono.textContent || "");
        if (mono.textContent !== emoji) mono.textContent = emoji;
        mono.classList.add("is-epfp-emoji");
      } else if (!allowClear && !alphas.length && mono.classList && mono.classList.contains("is-epfp-emoji") && sanitizeEmoji(mono.textContent)) {
        // Preserve already-rendered emoji until state.alphas loads.
      } else {
        const orig = mono.getAttribute("data-epfp-orig");
        if (orig !== null && orig !== undefined && orig !== "") {
          if (mono.textContent !== orig) mono.textContent = orig;
          mono.removeAttribute("data-epfp-orig");
        }
        mono.classList.remove("is-epfp-emoji");
      }
    }

    // 2. Team Den sidebar avatars (.session-item[data-id] .td-avatar-wrap .td-avatar-monogram)
    const sideItems = d.querySelectorAll(".session-item[data-id]");
    for (let i = 0; i < sideItems.length; i += 1) {
      const item = sideItems[i];
      const sid = item.getAttribute("data-id") || "";
      const sess = byId.get(sid) || { id: sid };
      const target = resolveTargetForMeta(sess, alphas);
      const emoji = resolveEmojiPfp({ session: sess, meta: sess, alphas: alphas, handle: target.handle, threadId: sid });
      const mono = item.querySelector(".td-avatar-wrap .td-avatar-monogram");
      if (mono) {
        if (target.handle && typeof mono.setAttribute === "function") {
          mono.setAttribute("data-epfp-handle", target.handle);
        }
        if (emoji) {
          if (mono.textContent !== emoji) mono.textContent = emoji;
          mono.classList.add("is-epfp-emoji");
        } else if (!allowClear && !alphas.length && mono.classList && mono.classList.contains("is-epfp-emoji") && sanitizeEmoji(mono.textContent)) {
          // Preserve already-rendered emoji until state.alphas loads.
        } else {
          mono.classList.remove("is-epfp-emoji");
        }
      }
      const classicAvatar = item.querySelector(".epfp-sidebar-avatar");
      if (classicAvatar) {
        if (target.handle && typeof classicAvatar.setAttribute === "function") {
          classicAvatar.setAttribute("data-epfp-handle", target.handle);
        }
        if (!emoji && !allowClear && !alphas.length && classicAvatar.classList && classicAvatar.classList.contains("is-emoji") && sanitizeEmoji(classicAvatar.textContent)) {
          continue;
        }
        const displayName = classicAvatar.getAttribute("data-epfp-name") || sess.display_title || sess.label || "Agent";
        const content = emoji || initialLetter(displayName, "A");
        if (classicAvatar.textContent !== content) classicAvatar.textContent = content;
        classicAvatar.classList.toggle("is-emoji", Boolean(emoji));
        classicAvatar.classList.toggle("is-initial", !emoji);
      }
    }
  }

  function refreshAll(opts) {
    const doc = docOf();
    if (!doc) return;
    const allowClear = Boolean(opts && opts.allowClear);
    const st = stateOf();
    const alphas = alphasOf(st && st.alphas);
    const map = loadEmojiMap();

    if (typeof doc.querySelectorAll === "function") {
      const nodes = doc.querySelectorAll(".epfp-avatar[data-epfp-key], .epfp-avatar[data-epfp-type]");
      for (let i = 0; i < nodes.length; i += 1) {
        const node = nodes[i];
        const type = node.getAttribute("data-epfp-type") || "";
        const handle = node.getAttribute("data-epfp-handle") || "";
        const tid = node.getAttribute("data-epfp-thread") || "";
        const name = node.getAttribute("data-epfp-name") || "Agent";
        const emoji = resolveEmojiPfp({
          kind: type === "user" ? "user" : "",
          handle: handle,
          threadId: tid,
          name: name,
          alphas: alphas,
          emojiMap: map,
        });
        if (!emoji && !allowClear && type !== "user" && !alphas.length && node.classList && node.classList.contains("is-emoji") && sanitizeEmoji(node.textContent)) {
          continue;
        }
        // A generated portrait owns this slot: rewriting the text would destroy
        // the overlay <img> and strip the marker class that hides the glyph
        // (wp-9sh). alpha-self-pfp.js refreshes it when the target changes.
        if (isNodeShowingPortrait(node)) continue;
        const content = emoji || initialLetter(name, type === "user" ? "Y" : "A");
        if (node.textContent !== content) node.textContent = content;
        node.classList.toggle("is-emoji", Boolean(emoji));
        node.classList.toggle("is-initial", !emoji);
      }
    }

    const headerEl = doc.getElementById && doc.getElementById("threadHeader");
    if (headerEl && st && st.activeMeta) {
      syncHeaderAvatar(headerEl, st.activeMeta, alphas, opts);
    }
    enhanceTeamDenAvatars(doc, opts);
  }

  function closePicker(restoreFocus) {
    const anchor = _popoverAnchor;
    if (_popoverCleanup) {
      try { _popoverCleanup(); } catch (_) {}
      _popoverCleanup = null;
    }
    if (_popoverEl && _popoverEl.parentNode) {
      _popoverEl.parentNode.removeChild(_popoverEl);
    }
    _popoverEl = null;
    _popoverAnchor = null;
    if (restoreFocus && anchor && typeof anchor.focus === "function") {
      try { anchor.focus(); } catch (_) {}
    }
  }

  function positionPopover(pop, anchor) {
    const w = winOf();
    if (!pop || !anchor || !w || typeof anchor.getBoundingClientRect !== "function") return;
    const rect = anchor.getBoundingClientRect();
    const vw = w.innerWidth || 1024;
    const vh = w.innerHeight || 768;
    const popW = 312;
    const popH = 380;
    let left = Math.max(10, Math.min(rect.left, vw - popW - 10));
    let top = rect.bottom + 6;
    if (top + popH > vh - 12 && rect.top - popH - 6 > 10) {
      top = rect.top - popH - 6;
    } else if (top + popH > vh - 12) {
      top = Math.max(10, vh - popH - 12);
    }
    pop.style.left = Math.round(left) + "px";
    pop.style.top = Math.round(top) + "px";
  }

  function openPicker(anchorEl, opts) {
    const doc = docOf();
    const o = (opts && typeof opts === "object") ? opts : {};
    if (!doc || !doc.body) return null;
    closePicker(false);

    let activeCat = "animals";
    const currentEmoji = isAutoPick(o.current) ? AUTO_PICK_VALUE : sanitizeEmoji(o.current);
    const allowAuto = o.allowAuto !== false;
    const allowClear = o.allowClear !== false;

    const pop = doc.createElement("div");
    pop.id = POPOVER_ID;
    pop.className = "epfp-popover";
    pop.setAttribute("role", "dialog");
    pop.setAttribute("aria-modal", "false");
    pop.setAttribute("aria-label", o.title || "Choose emoji avatar");

    const head = doc.createElement("div");
    head.className = "epfp-popover-head";
    const title = doc.createElement("span");
    title.className = "epfp-popover-title";
    title.textContent = o.title || "Choose Emoji PFP";
    const closeBtn = doc.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "epfp-close-btn";
    closeBtn.setAttribute("aria-label", "Close emoji picker");
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", function () { closePicker(true); });
    head.appendChild(title);
    head.appendChild(closeBtn);
    pop.appendChild(head);

    const search = doc.createElement("input");
    search.type = "search";
    search.className = "epfp-search";
    search.placeholder = "Search animals, fox, rocket, poodle...";
    search.setAttribute("aria-label", "Search emojis");
    pop.appendChild(search);

    if (allowAuto || allowClear) {
      const actions = doc.createElement("div");
      actions.className = "epfp-actions-row";
      if (allowAuto) {
        const autoBtn = doc.createElement("button");
        autoBtn.type = "button";
        autoBtn.className = "epfp-auto-btn" + (currentEmoji === AUTO_PICK_VALUE ? " is-active" : "");
        autoBtn.setAttribute("data-epfp-auto", "1");
        autoBtn.textContent = "🎲 Let agent pick";
        autoBtn.addEventListener("click", function () {
          closePicker(true);
          if (typeof o.onSelect === "function") o.onSelect(AUTO_PICK_VALUE);
        });
        actions.appendChild(autoBtn);
      }
      if (allowClear) {
        const clearBtn = doc.createElement("button");
        clearBtn.type = "button";
        clearBtn.className = "epfp-clear-btn";
        clearBtn.setAttribute("data-epfp-clear", "1");
        clearBtn.textContent = "Reset";
        clearBtn.addEventListener("click", function () {
          closePicker(true);
          if (typeof o.onSelect === "function") o.onSelect("");
        });
        actions.appendChild(clearBtn);
      }
      pop.appendChild(actions);
    }

    const cats = doc.createElement("div");
    cats.className = "epfp-cats";
    cats.setAttribute("role", "tablist");
    cats.setAttribute("aria-label", "Emoji categories");

    const grid = doc.createElement("div");
    grid.className = "epfp-grid";
    grid.setAttribute("role", "listbox");
    grid.setAttribute("aria-label", "Emojis");

    const status = doc.createElement("div");
    status.className = "epfp-status";

    function renderGrid() {
      const query = search.value || "";
      const items = searchEmojis(query, activeCat);
      grid.innerHTML = "";
      if (!items.length) {
        const empty = doc.createElement("div");
        empty.className = "epfp-empty";
        empty.textContent = 'No emojis match "' + query.trim() + '"';
        grid.appendChild(empty);
        status.textContent = "0 results";
        return;
      }
      for (let i = 0; i < items.length; i += 1) {
        const entry = items[i];
        const btn = doc.createElement("button");
        btn.type = "button";
        btn.className = "epfp-btn" + (currentEmoji === entry.emoji ? " is-selected" : "");
        btn.setAttribute("role", "option");
        btn.setAttribute("aria-selected", currentEmoji === entry.emoji ? "true" : "false");
        btn.setAttribute("aria-label", entry.name);
        btn.setAttribute("title", entry.name);
        btn.setAttribute("data-emoji", entry.emoji);
        btn.textContent = entry.emoji;
        btn.addEventListener("click", function () {
          closePicker(true);
          if (typeof o.onSelect === "function") o.onSelect(entry.emoji);
        });
        grid.appendChild(btn);
      }
      status.textContent = query.trim()
        ? (items.length + " match" + (items.length === 1 ? "" : "es") + " (animals first)")
        : (items.length + " in " + activeCat);
    }

    const catButtons = [];
    for (let i = 0; i < CATEGORIES.length; i += 1) {
      const c = CATEGORIES[i];
      const cb = doc.createElement("button");
      cb.type = "button";
      cb.className = "epfp-cat-btn" + (c.id === activeCat ? " is-active" : "");
      cb.setAttribute("role", "tab");
      cb.setAttribute("aria-selected", c.id === activeCat ? "true" : "false");
      cb.setAttribute("data-cat", c.id);
      cb.textContent = c.icon + " " + c.label;
      cb.addEventListener("click", function () {
        activeCat = c.id;
        search.value = "";
        for (let j = 0; j < catButtons.length; j += 1) {
          const isAct = catButtons[j].getAttribute("data-cat") === activeCat;
          catButtons[j].classList.toggle("is-active", isAct);
          catButtons[j].setAttribute("aria-selected", isAct ? "true" : "false");
        }
        renderGrid();
      });
      catButtons.push(cb);
      cats.appendChild(cb);
    }

    search.addEventListener("input", renderGrid);
    pop.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") {
        ev.preventDefault();
        ev.stopPropagation();
        closePicker(true);
        return;
      }
      const gridBtns = grid.querySelectorAll ? Array.from(grid.querySelectorAll(".epfp-btn")) : [];
      if (!gridBtns.length) return;
      const idx = gridBtns.indexOf(doc.activeElement);
      if (ev.key === "ArrowRight" && idx >= 0) {
        ev.preventDefault();
        gridBtns[(idx + 1) % gridBtns.length].focus();
      } else if (ev.key === "ArrowLeft" && idx >= 0) {
        ev.preventDefault();
        gridBtns[(idx - 1 + gridBtns.length) % gridBtns.length].focus();
      } else if (ev.key === "ArrowDown") {
        if (doc.activeElement === search) {
          ev.preventDefault();
          gridBtns[0].focus();
        } else if (idx >= 0) {
          ev.preventDefault();
          gridBtns[Math.min(gridBtns.length - 1, idx + 7)].focus();
        }
      } else if (ev.key === "ArrowUp" && idx >= 0) {
        ev.preventDefault();
        if (idx < 7) search.focus();
        else gridBtns[idx - 7].focus();
      }
    });

    pop.appendChild(cats);
    pop.appendChild(grid);
    pop.appendChild(status);
    doc.body.appendChild(pop);
    positionPopover(pop, anchorEl);
    renderGrid();

    _popoverEl = pop;
    _popoverAnchor = anchorEl || null;

    function onDocPointerDown(ev) {
      if (!_popoverEl) return;
      if (_popoverEl.contains(ev.target)) return;
      if (anchorEl && typeof anchorEl.contains === "function" && anchorEl.contains(ev.target)) return;
      closePicker(false);
    }
    doc.addEventListener("mousedown", onDocPointerDown, true);
    _popoverCleanup = function () {
      doc.removeEventListener("mousedown", onDocPointerDown, true);
    };

    if (typeof search.focus === "function") {
      try { search.focus(); } catch (_) {}
    }
    return pop;
  }

  function syncNewAgentPreview(doc) {
    const d = doc || docOf();
    if (!d || !d.getElementById) return;
    const prev = d.getElementById("epfpNewAgentPreview");
    const lbl = d.getElementById("epfpNewAgentLabel");
    const autoBtn = d.getElementById("epfpNewAgentAuto");
    const hidden = d.getElementById("newAgentEmoji");
    const auto = isAutoPick(_newAgentEmoji) || !_newAgentEmoji;
    if (prev) prev.textContent = auto ? "🎲" : _newAgentEmoji;
    if (lbl) lbl.textContent = auto ? "Let agent pick" : "Change emoji";
    if (autoBtn) autoBtn.classList.toggle("is-active", auto);
    if (hidden) hidden.value = auto ? AUTO_PICK_VALUE : _newAgentEmoji;
  }

  function mountNewAgentPicker(doc) {
    const d = doc || docOf();
    if (!d || !d.getElementById) return null;
    const existing = d.getElementById(NEW_AGENT_PICKER_ID);
    if (existing) {
      syncNewAgentPreview(d);
      return existing;
    }
    const modal = d.getElementById("newModal");
    if (!modal || !modal.querySelector) return null;
    const labelField = d.getElementById("newLabelField");
    const host = (labelField && labelField.parentNode) || modal.querySelector(".modal");
    if (!host) return null;

    const wrap = d.createElement("div");
    wrap.id = NEW_AGENT_PICKER_ID;
    wrap.className = "field epfp-field";

    const lbl = d.createElement("label");
    lbl.textContent = "Emoji PFP (optional)";
    wrap.appendChild(lbl);

    const row = d.createElement("div");
    row.className = "epfp-field-row";

    const hidden = d.createElement("input");
    hidden.type = "hidden";
    hidden.id = "newAgentEmoji";
    hidden.value = AUTO_PICK_VALUE;
    row.appendChild(hidden);

    const trigger = d.createElement("button");
    trigger.type = "button";
    trigger.className = "epfp-picker-trigger";
    trigger.id = "epfpNewAgentTrigger";
    const preview = d.createElement("span");
    preview.className = "epfp-picker-preview";
    preview.id = "epfpNewAgentPreview";
    preview.textContent = "🎲";
    const text = d.createElement("span");
    text.id = "epfpNewAgentLabel";
    text.textContent = "Let agent pick";
    trigger.appendChild(preview);
    trigger.appendChild(text);
    trigger.addEventListener("click", function () {
      openPicker(trigger, {
        title: "Pick Agent Emoji PFP",
        current: _newAgentEmoji,
        allowAuto: true,
        allowClear: true,
        onSelect: function (val) {
          _newAgentEmoji = val ? (isAutoPick(val) ? AUTO_PICK_VALUE : sanitizeEmoji(val)) : AUTO_PICK_VALUE;
          syncNewAgentPreview(d);
        },
      });
    });
    row.appendChild(trigger);

    const autoBtn = d.createElement("button");
    autoBtn.type = "button";
    autoBtn.id = "epfpNewAgentAuto";
    autoBtn.className = "epfp-auto-chip is-active";
    autoBtn.textContent = "Let agent pick";
    autoBtn.addEventListener("click", function () {
      _newAgentEmoji = AUTO_PICK_VALUE;
      syncNewAgentPreview(d);
    });
    row.appendChild(autoBtn);

    wrap.appendChild(row);
    if (labelField && labelField.parentNode === host) {
      host.insertBefore(wrap, labelField.nextSibling || null);
    } else {
      const actions = host.querySelector(".modal-actions");
      host.insertBefore(wrap, actions || null);
    }
    syncNewAgentPreview(d);
    return wrap;
  }

  function getNewAgentEmoji() {
    if (isAutoPick(_newAgentEmoji)) return AUTO_PICK_VALUE;
    return sanitizeEmoji(_newAgentEmoji) || AUTO_PICK_VALUE;
  }

  function resetNewAgentEmoji() {
    _newAgentEmoji = AUTO_PICK_VALUE;
    syncNewAgentPreview();
  }

  function recordLaunchedAgentEmoji(data, payload) {
    const val = (payload && payload.emoji) || (payload && payload.alpha_profile && payload.alpha_profile.emoji) || getNewAgentEmoji();
    const emoji = isAutoPick(val) ? "" : sanitizeEmoji(val);
    const tid = data && data.id ? String(data.id).trim() : "";
    const handle = normalizeHandle(
      (data && data.alpha && data.alpha.handle) ||
      (payload && payload.alpha_profile && payload.alpha_profile.handle) || ""
    );
    if (emoji) {
      if (handle) {
        setEmojiPfp({ type: "handle", handle: handle, threadId: tid }, emoji, { persistRemote: true });
      }
      if (tid) {
        setEmojiPfp({ type: "thread", threadId: tid, handle: handle }, emoji, { persistRemote: !handle });
      }
    }
    resetNewAgentEmoji();
  }

  function scheduleRefresh() {
    if (_refreshQueued) return;
    _refreshQueued = true;
    const w = winOf();
    const run = function () {
      _refreshQueued = false;
      enhanceTeamDenAvatars(docOf());
    };
    if (w && typeof w.requestAnimationFrame === "function") w.requestAnimationFrame(run);
    else setTimeout(run, 16);
  }

  function profileApi() {
    const w = winOf();
    if (!w) return null;
    return w.WolfeDenAgentProfile || null;
  }

  function handleDelegatedClick(ev) {
    const btn = ev && ev.target && typeof ev.target.closest === "function"
      ? ev.target.closest('[data-epfp-edit="1"]')
      : null;
    if (!btn) return;
    // Inside the Agent Profile page (wp-3s5) the profile module owns every
    // emoji control: its "Change Emoji Avatar" button calls openPicker()
    // directly, so delegation must not double-handle those clicks.
    if (typeof btn.closest === "function" && btn.closest("#wpapRoot")) return;
    ev.stopPropagation();
    ev.preventDefault();
    const type = btn.getAttribute("data-epfp-type") || "thread";
    const key = btn.getAttribute("data-epfp-key") || "";
    const handle = btn.getAttribute("data-epfp-handle") || "";
    const threadId = btn.getAttribute("data-epfp-thread") || "";
    const name = btn.getAttribute("data-epfp-name") || (type === "user" ? "You" : "Agent");
    // wp-3s5: clicking any agent PFP opens the Agent Profile page (#agent=...).
    // The user's own PFP opens the "human" profile, keeping one mental model:
    // PFP -> profile. The profile's "Change Emoji Avatar" button still opens
    // this picker, so emoji editing is one click deeper, never lost. A
    // thread-scoped PFP with no roster handle keeps the legacy inline popover:
    // there is no persistent agent identity for the profile page to resolve.
    const api = profileApi();
    const target = type === "user" ? HUMAN_PROFILE_HANDLE : handle;
    if (api && typeof api.open === "function" && target) {
      api.open(target, { name: name, threadId: threadId, type: type });
      return;
    }
    const current = resolveEmojiPfp({
      kind: type === "user" ? "user" : "",
      handle: handle,
      threadId: threadId,
      name: name,
    });
    openPicker(btn, {
      title: "Emoji PFP · " + name,
      current: current,
      allowAuto: type !== "user",
      allowClear: true,
      onSelect: function (val) {
        const resolved = isAutoPick(val) ? pickRandomAnimalEmoji(handle || threadId || name) : val;
        setEmojiPfp({ type: type, key: key, handle: handle, threadId: threadId }, resolved);
      },
    });
  }

  function subscribe(fn) {
    if (typeof fn !== "function") return function () {};
    _subscribers.add(fn);
    return function () { _subscribers.delete(fn); };
  }

  function notifySubscribers(payload) {
    _subscribers.forEach(function (fn) {
      try { fn(payload); } catch (_) {}
    });
  }

  function init(opts) {
    if (opts && typeof opts === "object") {
      if (opts.doc) _cfg.doc = opts.doc;
      if (opts.win) _cfg.win = opts.win;
      if (typeof opts.getState === "function") _cfg.getState = opts.getState;
      if (typeof opts.fetchImpl === "function") _cfg.fetchImpl = opts.fetchImpl;
      if (opts.storage) _cfg.storage = opts.storage;
    }
    const doc = docOf();
    if (!doc) return false;
    mountNewAgentPicker(doc);
    if (!_listenersBound && typeof doc.addEventListener === "function") {
      doc.addEventListener("click", handleDelegatedClick, true);
      _listenersBound = true;
    }
    const w = winOf();
    if (!_observer && w && typeof w.MutationObserver === "function" && doc.body) {
      _observer = new w.MutationObserver(function (mutations) {
        for (let i = 0; i < mutations.length; i += 1) {
          const added = mutations[i].addedNodes;
          if (!added || !added.length) continue;
          for (let j = 0; j < added.length; j += 1) {
            const n = added[j];
            if (!n || n.nodeType !== 1) continue;
            if (
              (n.classList && (n.classList.contains("td-roster-row") || n.classList.contains("session-item") || n.classList.contains("td-roster-panel"))) ||
              (typeof n.querySelector === "function" && n.querySelector(".td-roster-row, .td-avatar-monogram"))
            ) {
              scheduleRefresh();
              return;
            }
          }
        }
      });
      try {
        _observer.observe(doc.body, { childList: true, subtree: true });
      } catch (_) {}
    }
    refreshAll();
    _booted = true;
    return true;
  }

  function reset() {
    closePicker(false);
    const doc = docOf();
    if (_listenersBound && doc && typeof doc.removeEventListener === "function") {
      doc.removeEventListener("click", handleDelegatedClick, true);
    }
    _listenersBound = false;
    if (_observer && typeof _observer.disconnect === "function") {
      try { _observer.disconnect(); } catch (_) {}
    }
    _observer = null;
    _cacheMap = null;
    _newAgentEmoji = AUTO_PICK_VALUE;
    _cfg = { doc: null, win: null, getState: null, fetchImpl: null, storage: null };
    _subscribers.clear();
    _booted = false;
  }

  // Auto-boot in browser environments.
  if (typeof document !== "undefined" && document) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", function () {
        if (!_booted) init();
      }, { once: true });
    } else {
      setTimeout(function () {
        if (!_booted) init();
      }, 0);
    }
  }

  return {
    STORAGE_KEY: STORAGE_KEY,
    AUTO_PICK_VALUE: AUTO_PICK_VALUE,
    getCategories: getCategories,
    getCatalog: getCatalog,
    searchEmojis: searchEmojis,
    isAutoPick: isAutoPick,
    isModelName: isModelName,
    sanitizeEmoji: sanitizeEmoji,
    extractLeadingEmoji: extractLeadingEmoji,
    pickRandomAnimalEmoji: pickRandomAnimalEmoji,
    esc: esc,
    resolveHandleFromState: resolveHandleFromState,
    resolveTargetForMeta: resolveTargetForMeta,
    resolveTrueSenderName: resolveTrueSenderName,
    resolveEmojiPfp: resolveEmojiPfp,
    setEmojiPfp: setEmojiPfp,
    loadEmojiMap: loadEmojiMap,
    saveEmojiMap: saveEmojiMap,
    renderAvatarHtml: renderAvatarHtml,
    renderAssistantRoleHtml: renderAssistantRoleHtml,
    renderAgentAvatarHtml: renderAgentAvatarHtml,
    renderUserAvatarHtml: renderUserAvatarHtml,
    renderSidebarAvatarHtml: renderSidebarAvatarHtml,
    syncHeaderAvatar: syncHeaderAvatar,
    enhanceTeamDenAvatars: enhanceTeamDenAvatars,
    openPicker: openPicker,
    closePicker: closePicker,
    mountNewAgentPicker: mountNewAgentPicker,
    getNewAgentEmoji: getNewAgentEmoji,
    resetNewAgentEmoji: resetNewAgentEmoji,
    recordLaunchedAgentEmoji: recordLaunchedAgentEmoji,
    refreshAll: refreshAll,
    subscribe: subscribe,
    init: init,
    reset: reset,
  };
});
