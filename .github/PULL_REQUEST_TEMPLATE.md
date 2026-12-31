## The problem, in plain words

<!-- Describe the user-facing gap or bug in 1-3 short sentences. -->

## The change, in plain words

<!-- Describe what this PR changes and why this scope is minimal. -->

## Linked Issue

Fixes #<!-- issue number -->

## Verification Commands & Counts

```text
# Paste exact commands run locally and pass/fail counts (must exit 0).
```

## Local Reviewer Pup Verdict

- **Reviewer model / tier:** <!-- e.g., local GPU / free tier -->
- **Verdict:** <!-- APPROVE / APPROVE WITH NOTES -->
- **Must-fix items resolved:** <!-- none / list -->

## Export Scrubber Report (for plugin PRs)

<!-- Required whenever plugins/** is touched. Paste export-report.md summary from:
     python packages/wolfeden/plugin_export.py <id> --plugins-dir plugins --dry-run -->

- [ ] N/A (does not touch `plugins/**`)

## Visual Proof (for UI / theme PRs)

<!-- Attach Desktop + Mobile screenshots and an HTML Report Card token-propagation check. -->

- [ ] N/A (no UI or theme changes)

## Fork Hygiene Checklist

- [ ] Zero edits to `.beads/**` or `wolfepack.config.yaml` (unless maintainer added `allow-beads-edit`)
- [ ] Zero edits to banned paths in `.wolfepack/coop.yaml` (`hooks/**`, `permissions.py`, `pulse.py`, `update_tx.py`, `.github/workflows/**`)
- [ ] Zero secrets, API keys, LAN IPs, emails, or personal host paths (`<user-home>/*`)
- [ ] `python scripts/check-generic-copy.py --strict` PASS
- [ ] `python scripts/check-monolith-freeze.py --strict --base upstream/main` PASS
- [ ] Diff is scoped strictly to the linked issue's Allowed Paths
