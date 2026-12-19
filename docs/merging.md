# Merging

Every finished piece of work ends in a PR, and its session merges it once it is safe, without
waiting to be asked. Nothing on GitHub enforces the list below unless you turn on branch
protection, so each session checks it itself right before merging.

## Create the labels

Once per repository. `gh label create` fails if a label exists; that is harmless.

```
gh label create "work in progress"        --repo <GITHUB_REPO> --color FBCA04 --description "Branch is being updated right now"
gh label create "needs review"            --repo <GITHUB_REPO> --color D93F0B --description "Reviews have not run, or findings are not fixed"
gh label create "needs update"            --repo <GITHUB_REPO> --color E99695 --description "Conflicts with its base; nobody is updating it yet"
gh label create "stacked"                 --repo <GITHUB_REPO> --color C5DEF5 --description "Built on another open PR"
gh label create "blocked: waiting on <MANAGER_NAME>" --repo <GITHUB_REPO> --color B60205 --description "Waits on <MANAGER_NAME>'s account, key or decision"
gh label create "blocked: external"       --repo <GITHUB_REPO> --color 5319E7 --description "Waits on a third party or a date"
gh label create "needs testing"           --repo <GITHUB_REPO> --color 1D76DB --description "Still to try by hand on a device"
gh label create "ready to merge"          --repo <GITHUB_REPO> --color 0E8A16 --description "Reviewed, up to date, nothing waiting"
```

## The labels

One per PR, always current, relabelled whenever the state changes.

| Label | Meaning |
| --- | --- |
| `work in progress` | The branch is being updated right now (a conflict or a base change). Add it BEFORE starting the merge or rebase. Remove it once pushed and green, and say so. |
| `needs review` | The reviews have not run, or their findings are not fixed. |
| `needs update` | Conflicts with its base, or the PR it was stacked on has merged, and nobody is updating it yet. When someone starts, swap it for `work in progress`. |
| `stacked` | Built on another open PR. GitHub retargets the base only if the parent's branch is deleted, and a squash merge leaves the child conflicting, so swap this for `needs update` when the parent merges. |
| `blocked: waiting on <MANAGER_NAME>` | Waits on their account, key or decision. |
| `blocked: external` | Waits on a third party or a date. |
| `needs testing` | Still to try by hand on a device. |
| `ready to merge` | Reviewed, up to date, nothing waiting. |

A blocked PR that also conflicts carries both labels. Do not change the labels of another session's
PR that is mid-update; tell <MANAGER_NAME> or the session in chat. Label a PR when you open it.

## Safe to merge

All of these, checked right before the merge, on the exact head:

1. **Base.** Its base is the main branch. Rebase a stacked PR onto it first.
2. **Current.** After `git fetch`, `git rev-list --count HEAD..origin/<MAIN_BRANCH>` prints `0`. If
   main moved, update the branch and let CI run again.
3. **Green.** `gh pr checks <n> --repo <GITHUB_REPO>` shows every check passed on that head. Pending,
   or no checks, is not green.
4. **Reviewed.** The reviews the PR's risk calls for ran (`teams-and-models.md`, "Reviews by risk")
   and their must-fixes are fixed.
5. **Labelled.** `ready to merge`, or `needs testing` when all that is left is a device test.
6. **Nothing needs <MANAGER_NAME>.** None of these is in the PR:
   - an open question;
   - a secret, an env var, a console or DNS step;
   - a production data step;
   - a config change that switches something on for live users, or touches admin, plan or billing
     settings;
   - a change to CI, the container build or dependencies, or to these rules beyond what they asked;
   - a migration or job that deletes or rewrites users' data or files, or locks a big table for long;
   - a money, sign-in or security change.
7. **The migration number is free** (if there is a migration): above the main branch's highest and
   above every open PR's. Two PRs that both add migration N merge cleanly in git and each one's CI
   was green; the clash shows only on a run made after the first merged. So update the branch from
   main and let CI run again right before merging, and the PR that merges second renumbers.

A device test does not hold a merge: merge, then tell <MANAGER_NAME> what to try after the deploy.

## How to merge

```
git fetch origin
gh pr view <n> --repo <GITHUB_REPO> --json headRefOid,state,labels
gh pr checks <n> --repo <GITHUB_REPO>
gh pr merge <n> --repo <GITHUB_REPO> --squash --match-head-commit <sha>
```

`<sha>` is the `headRefOid` CI passed on. If the head moved, `--match-head-commit` refuses; check
again instead of forcing. **Never `--admin`** (it skips checks) and **never `--auto`**.

To wait for CI: the desktop app's PR status, or `gh pr checks <n> --watch --fail-fast` once. Do not
poll in a loop.

Then say in chat that it merged and what to try on a device. <MANAGER_NAME> watches the deploys.

## Etiquette

- Merge only your own PRs. Wolfe also merges PRs of agents he started, and a safe PR from an idle or
  gone session when <MANAGER_NAME> has told him to drive merges. Never anyone else's.
- **Warn the PRs you will hit**, on their Trello cards, before the merge (`trello-board.md`, "Fewer
  rebuilds and CI runs").
- A merged PR takes no more pushes: `gh pr view <n> --json state` before every push; if MERGED,
  cut a new branch from the remote main branch for the follow-up.
- A change that needs <MANAGER_NAME>: leave the PR open with `blocked: waiting on <MANAGER_NAME>` and one line saying
  why, tell them, and file any manual step on their ops board.
- Order: merge the PR that others are waiting behind first, then the ones that touch shared files,
  then the rest. Update each remaining branch from main once. A shared index doc that nearly every
  PR edits (a module map, a changelog) turns each merge into an update plus a fresh CI and staging
  run for every PR behind it: merge those PRs back to back, and prefer a per-module file over one
  shared list.
- If CI is red for a reason unrelated to the PR, say so in the PR. Do not re-run until it passes.
- When the permission system refuses `gh pr merge` (auto mode's classifier can), do not retry or
  route around it. Finish the prep, then offer <MANAGER_NAME> three ways: switch the session to a mode that
  asks them, add an allow rule for `gh pr merge` to their settings (only if they ask), or merge by hand
  in the order you give them (`desktop-app-settings.md`).

## Deploy holds are a file, not a message

A hold announced only in messages gets missed: three merges landed inside holds on one busy day.
So a hold is a file outside the repo (for example `~/project-deploy-hold`) with one line,
`<who> until <time UTC>: <why>`.

- To call a hold, write the file. To lift it, delete it. Only its owner lifts it.
- Every merge, by hand or by any script, first runs `test -s <hold file>` and refuses if it exists.
- Announce a hold only to managers with a PR labelled ready to merge, not to everyone: each message
  wakes a session. Keep holds short (30 minutes or less).

## Release windows

When every merge to main deploys, every merge also restarts the workers, killing long jobs
(renders, imports) mid-run. Merge in windows instead, for example at 09:00, 15:00 and 21:00 UTC,
±30 minutes. A ready PR waits outside a window. Urgent fixes (outage, incident, security, a legal
deadline) are excepted: say so in the merge message and tell the Director. A merge train
(batch, then staging smoke test, then main) replaces the manual windows once it exists.

## Watch each deploy, and judge only what's new

After every merge, watch the deploy: wait until the site reports the new commit, smoke-check the
main pages, wait about 10 minutes, then read the alerts. Note the time the deploy went live. An
alert that was already open, or started before that time, is not this deploy's: count only alerts
that started after it. Otherwise one old open alert makes every deploy look bad and the watch stops
meaning anything. Run the watch as one background script that writes the deploy-watch marker and
clears it when the watch ends quiet, so the next merge waits for it.

## Staging for one PR, and a final PR for a launch

- When a merge train isn't worth it (one code PR in the window), run the staging check on that PR
  alone. Docs-only and CI-only PRs skip staging.
- A launch built in steps (several PRs on one feature branch, kept off for users) ends in one final
  PR from that branch to main. It goes on staging, labelled `needs testing`, and waits for
  <MANAGER_NAME> to try it by hand. When a launch's point is how it feels, their test is the
  acceptance test, so this is the exception to "a device test does not hold a merge".

## The regression label

A PR that fixes something an earlier merged PR broke gets the label `regression` and the line
`Regression of #N` in its body. That turns "how many merges needed a follow-up fix" from a guess
into a count, the quality half of the velocity indicator.

## Fast-forward, don't force

To move a deploy branch (e.g. `staging`) to main, check it's an ancestor
(`git merge-base --is-ancestor origin/staging origin/main`) and push without `--force`. Permission
systems rightly refuse force pushes; a fast-forward needs none.

## Optional: branch protection, direct-landing repos & pre-release benchmarks

- To make "green before merge" a setting and not just a habit, require the CI check in the main
  branch's protection rules (GitHub, Settings, Branches). Agents still check the list above.
- **Direct-landing repos (`LANDING_MODE: direct`, `CI_MODE: manual`):** Internal tooling repos such
  as `wolfepack` itself may configure direct landing in `wolfepack.config.yaml` with local full
  test suites + independent Reviewer Pup approval replacing GitHub PR CI.
- **Pre-release benchmark gate:** Before cutting a SemVer tag on WolfePack, `scripts/release.py`
  enforces a passing dual-tier benchmark scorecard (`scripts/benchmark.py` — **CoderEval** +
  **FrontierHarness** + Standing Rule #7 live-state purity check; see `docs/benchmarks/README.md`).

## Repo Overrides (`LANDING_MODE: direct`) & Pre-Release Benchmark Gate

- Repositories can configure `LANDING_MODE: direct` and `CI_MODE: manual` in `wolfepack.config.yaml`
  (as `dion-hagan/wolfepack` itself does during local harness iteration), where work lands via clean
  local checks + independent Reviewer Pup `APPROVE` rather than GitHub Actions PR triggers.
- Before cutting any tagged SemVer release (`scripts/release.py --tag`), run the **Pre-Release
  Benchmark Suite** (`python scripts/benchmark.py --suite coder-eval` for every release;
  `--suite all` including FrontierHarness Eval via Harbor/Docker for minor/major cuts — see
  [`docs/benchmarks/README.md`](benchmarks/README.md)). `release.py` verifies a passing, non-dry-run
  scorecard for `HEAD` and records a `### Benchmark Verification` block in `CHANGELOG.md`.
