# Spec: Remove Private App References & Replace with Generic Live App Name

- **Requested by:** Dion (CEO — privacy priority), coordinated via Den Lead Sara (`#den`) -> Torin (`#wolfepack-neon` / `proj_ad9bad73`)
- **Worktree:** `C:\code\wolfepack-wt\scrub-private-app-refs` (branch `sara/scrub-private-app-refs`, cut from `ab0ad2b`)
- **Priority:** High / Privacy — ensure zero references to the private video-wall app name, its domain, or its local repo folder appear anywhere in the public `dion-hagan/wolfepack` repo or its GitHub Wiki.

---

## Scope & Generic Replacement Convention

Replace every occurrence across all 31+ files in `wolfepack` (code, presets, UI placeholders, skills, docs, wiki pages, SVGs, tests, and specs) with clean generic placeholders for a live web app:

- **App display name:** `AcmeApp`
- **Project slug / handle:** `acme-app` / `#acme-app`
- **Example domain:** `acmeapp.example` (and `www.acmeapp.example`, `staging.acmeapp.example` where test fixtures need subdomains)
- **Example local path:** `C:\code\acme-app`
- **Opt-in ops preset name in `packages/wolfeden/permissions.py` & `packages/wolfeden/projects.py`:**
  - Rename the opt-in ops preset to **`app-ops`** (`label`: `"App / Ops Automation"`, helper `_preset_match_app_ops`, `OPT_IN_PROJECT_PRESETS = frozenset({"app-ops"})`).
  - **Do NOT hardcode any real/private domain** in `packages/wolfeden/permissions.py` for version-check curl hosts! Instead, read allowed health/version-check hosts dynamically from project config (`project.get("ops_health_hosts")`, list of hostnames) or env var `WOLFEPACK_OPS_HEALTH_HOSTS` (comma-separated), with an empty default when unconfigured.

---

## Files to Scrub (Verify 0 Remaining Matches via Full Repo Scan)

1. **WolfeDen Core & UI:**
   - `packages/wolfeden/permissions.py` (rename preset to `app-ops`, dynamic `ops_health_hosts`, scrub comments/labels/strings)
   - `packages/wolfeden/projects.py` (update allowed preset list to `app-ops`)
   - `packages/wolfeden/server.py` (scrub example comment around L386 -> `Sara@AcmeApp`)
   - `packages/wolfeden/index.html` (scrub CWD placeholder around L7565 -> `C:\code\acme-app`)
   - `packages/wolfeden/guide.html` (scrub example around L1154 -> `AcmeApp`)
2. **Public Wiki & SVG Assets (MUST republish to GitHub Wiki!):**
   - `docs/wiki/Blog-03-Project-Packs-Bridge-and-Den-Lead.md`
   - `docs/wiki/Projects-as-Business-Units.md`
   - `docs/wiki/assets/blog-03-diagram.svg` (update pavilion label & `aria-label` to `#acme-app · @vela` / `AcmeApp`)
   - Run the wiki publish script (`scripts/publish-wiki.py`) after merging so live `dion-hagan/wolfepack.wiki` is updated immediately!
3. **Skills (MUST sync across all providers via `sync-skills.py` per Standing Rule #3!):**
   - `skills/project-bridge/SKILL.md`
   - `skills/recall/SKILL.md`
   - `skills/retro/SKILL.md`
   - Run `python scripts/sync-skills.py` and `python scripts/sync-skills.py --check`.
4. **Tests:**
   - `tests/test_alpha_bridge.py`
   - `tests/test_council_live_threads.py`
   - `tests/test_den_lead.py`
   - `tests/test_fences_and_permissions.py`
   - `tests/test_hermes_upgrades.py`
   - `tests/test_parent_nesting.py`
   - `tests/test_permissions_phase1.py`
   - `tests/test_pr_monitor_perms.py`
   - `tests/test_project_settings_seat_slug.py`
   - `tests/test_projects_ui.py`
   - `tests/test_projects_v2.py`
   - Add **`tests/test_no_private_app_leaks.py`**: scans all tracked files in the repo using character-code / assembled patterns (so the test file itself never contains the private name literally) and fails if any match ever reappears!
5. **Specs (`docs/specs/`):**
   - Scrub all untracked/tracked specs in `docs/specs/` (including `track1-project-packs-spec.md`, `retro-01-qwen4-baseline.md`, `retro-harness-telemetry-spec.md`, `github-wiki-and-docs-spec.md`, `master-queue.md`, `track-b-terminal-restart-spec.md`, and the new specs in `docs/specs/`).

---

## Verification & Landing

1. Run a full case-insensitive scan across the entire checkout confirming **0 matches** for the private app name, domain, and repo folder name.
2. Run `CI_COMMAND`, full `pytest` across all modified tests + `tests/test_no_private_app_leaks.py`, and `python scripts/sync-skills.py --check`.
3. Merge straight to `main`, push to GitHub, and republish the GitHub Wiki immediately.
4. Reply to `#den` with commit SHA, test summary, 0-match scan proof, and Wiki publish confirmation.
5. **Do NOT rewrite git history or force-push** — only Dion approves history rewrites (`git filter-repo`).
