#!/usr/bin/env python3
"""Maintainer release CLI for WolfePack SemVer versioning and tagging.

Reads ``VERSION``, bumps or sets a SemVer version (``MAJOR.MINOR.PATCH`` with
optional ``-beta.N`` prerelease), prepends a dated Keep-a-Changelog entry to
``CHANGELOG.md``, and optionally creates an annotated ``vX.Y.Z`` git tag and
pushes to ``origin``.

Release gate: tagged cuts require a passing pre-release benchmark scorecard
for the current ``HEAD`` (see ``docs/benchmarks/README.md``). Satisfy it with
``--run-bench`` / ``--bench-report``, or bypass a docs-only or emergency
hotfix cut deliberately with ``--skip-bench --skip-bench-reason "..."``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
VERSION_PATH = REPO_DIR / "VERSION"
CHANGELOG_PATH = REPO_DIR / "CHANGELOG.md"
RESULTS_DIR = REPO_DIR / "benchmarks" / "results"
BENCHMARK_SCRIPT = REPO_DIR / "scripts" / "benchmark.py"

SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?$")
BUMP_CHOICES = ("patch", "minor", "major", "beta")


@dataclass(frozen=True)
class SemVer:
    """Parsed semantic version with optional ``-beta.N`` prerelease."""

    major: int
    minor: int
    patch: int
    beta: int | None = None

    @property
    def is_prerelease(self) -> bool:
        return self.beta is not None

    @property
    def tag(self) -> str:
        return f"v{self}"

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-beta.{self.beta}" if self.beta is not None else base


def parse_semver(version_str: str) -> SemVer:
    """Parse ``X.Y.Z`` or ``X.Y.Z-beta.N`` (with optional leading ``v``)."""
    match = SEMVER_RE.match((version_str or "").strip())
    if not match:
        raise ValueError(
            f"Invalid SemVer '{version_str}'. Expected MAJOR.MINOR.PATCH or MAJOR.MINOR.PATCH-beta.N."
        )
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    beta = int(match.group(4)) if match.group(4) is not None else None
    return SemVer(major=major, minor=minor, patch=patch, beta=beta)


def bump_semver(current: SemVer, kind: str) -> SemVer:
    """Return the next SemVer for ``patch``, ``minor``, ``major``, or ``beta``."""
    if kind == "major":
        return SemVer(current.major + 1, 0, 0)
    if kind == "minor":
        return SemVer(current.major, current.minor + 1, 0)
    if kind == "patch":
        if current.beta is not None:
            return SemVer(current.major, current.minor, current.patch)
        return SemVer(current.major, current.minor, current.patch + 1)
    if kind == "beta":
        if current.beta is not None:
            return SemVer(current.major, current.minor, current.patch, current.beta + 1)
        return SemVer(current.major, current.minor, current.patch + 1, 1)
    raise ValueError(f"Unsupported bump kind '{kind}'.")


def read_version(path: Path = VERSION_PATH) -> SemVer:
    """Read and parse the current version from ``VERSION``."""
    if not path.is_file():
        raise FileNotFoundError(f"VERSION file not found at {path}")
    return parse_semver(path.read_text(encoding="utf-8"))


def write_version(version: SemVer, path: Path = VERSION_PATH) -> None:
    """Write ``version`` to ``VERSION`` with LF line ending."""
    path.write_text(f"{version}\n", encoding="utf-8", newline="\n")


def _format_notes_bullets(notes: str | None, version: SemVer) -> str:
    if not notes or not notes.strip():
        return f"- Release {version.tag}."
    lines: list[str] = []
    for raw in notes.strip().splitlines():
        item = raw.strip()
        if not item:
            continue
        if item.startswith("- "):
            item = item[2:].strip()
        elif item.startswith("* "):
            item = item[2:].strip()
        lines.append(f"- {item}")
    return "\n".join(lines) if lines else f"- Release {version.tag}."


def build_changelog_entry(
    version: SemVer,
    notes: str | None = None,
    release_date: str | None = None,
    benchmark_section: str = "",
) -> str:
    """Build a Keep-a-Changelog dated release section.

    ``benchmark_section`` (optional, default ``""`` so existing callers are
    unaffected) is appended as an extra block below the ``### Changed`` bullets.
    """
    date_str = release_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    bullets = _format_notes_bullets(notes, version)
    entry = f"## [{version}] - {date_str}\n\n### Changed\n\n{bullets}\n"
    if benchmark_section.strip():
        entry += f"\n{benchmark_section.strip()}\n"
    return entry


def prepend_changelog(
    version: SemVer,
    notes: str | None = None,
    path: Path = CHANGELOG_PATH,
    release_date: str | None = None,
    benchmark_section: str = "",
) -> str:
    """Prepend a dated release entry to ``CHANGELOG.md`` and return the full text."""
    entry = build_changelog_entry(
        version,
        notes=notes,
        release_date=release_date,
        benchmark_section=benchmark_section,
    )
    if not path.is_file():
        header = (
            "# Changelog\n\n"
            "All notable changes to WolfePack are documented in this file.\n\n"
        )
        return header + entry

    existing = path.read_text(encoding="utf-8")
    marker = re.search(r"^## \[", existing, flags=re.MULTILINE)
    if marker:
        idx = marker.start()
        prefix = existing[:idx].rstrip("\n")
        suffix = existing[idx:].lstrip("\n")
        return f"{prefix}\n\n{entry}\n{suffix}"
    prefix = existing.rstrip("\n")
    return f"{prefix}\n\n{entry}" if prefix else entry


# ---------------------------------------------------------------------------
# Pre-release benchmark gate (operator guide: docs/benchmarks/README.md)
# ---------------------------------------------------------------------------


def get_head_sha(repo_dir: Path = REPO_DIR) -> str:
    """Return the full HEAD commit SHA of ``repo_dir``."""
    run_kw: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        **run_kw,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip() or f"exit {proc.returncode}"
        raise RuntimeError(f"git rev-parse HEAD failed in {repo_dir}: {detail}")
    sha = (proc.stdout or "").strip()
    if not sha:
        raise RuntimeError(f"git rev-parse HEAD in {repo_dir} returned no SHA")
    return sha


def load_scorecard(path: Path) -> dict:
    """Read and parse a benchmark scorecard JSON file.

    Raises ``ValueError`` when the file is missing, is not valid JSON, or
    lacks the keys the gate depends on.
    """
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"benchmark scorecard not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"benchmark scorecard {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"benchmark scorecard {path} must be a JSON object")
    for key in ("git_sha", "summary", "baseline_diff"):
        if key not in data:
            raise ValueError(f"benchmark scorecard {path} is missing required key '{key}'")
    return data


def scorecard_matches_head(scorecard: dict, head_sha: str) -> bool:
    """True when the scorecard was produced at ``head_sha`` and is not a dry run."""
    if scorecard.get("dry_run"):
        return False
    recorded = str(scorecard.get("git_sha") or "").strip().lower()
    candidate = str(head_sha or "").strip().lower()
    if not recorded or not candidate:
        return False
    if recorded == candidate:
        return True
    return len(recorded) >= 7 and candidate.startswith(recorded)


def scorecard_gate_passed(scorecard: dict) -> bool:
    """True when the scorecard's regression gate passed."""
    diff = scorecard.get("baseline_diff")
    if not isinstance(diff, dict):
        return False
    return bool(diff.get("gate_passed", False))


def _gate_failure_lines(scorecard: dict) -> list[str]:
    """Gate failure strings from a scorecard's ``baseline_diff`` block."""
    diff = scorecard.get("baseline_diff")
    if not isinstance(diff, dict):
        return []
    failures = diff.get("gate_failures")
    if not isinstance(failures, list):
        return []
    return [str(item) for item in failures if str(item).strip()]


def find_passing_scorecard(
    head_sha: str,
    *,
    report_path: Path | None = None,
    results_dir: Path = RESULTS_DIR,
) -> tuple[Path, dict]:
    """Locate a passing, non-dry-run scorecard for ``head_sha``.

    ``report_path`` pins the search to one explicit file; otherwise
    ``results_dir`` is scanned newest-first (mtime, then filename). Raises
    ``RuntimeError`` with the specific reason when no usable scorecard exists.
    """
    if report_path is not None:
        path = Path(report_path)
        if not path.is_file():
            raise RuntimeError(f"benchmark report not found: {path}")
        try:
            scorecard = load_scorecard(path)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        if scorecard.get("dry_run"):
            raise RuntimeError(
                f"benchmark report {path} is a dry-run scorecard; dry runs never "
                "satisfy the release gate"
            )
        if not scorecard_matches_head(scorecard, head_sha):
            raise RuntimeError(
                f"benchmark report {path} was recorded at "
                f"git_sha={scorecard.get('git_sha') or '?'}, not HEAD {head_sha}"
            )
        if not scorecard_gate_passed(scorecard):
            failures = _gate_failure_lines(scorecard)
            suffix = f": {'; '.join(failures)}" if failures else ""
            raise RuntimeError(
                f"benchmark report {path} failed the regression gate{suffix}"
            )
        return path, scorecard

    if not results_dir.is_dir():
        raise RuntimeError(
            f"no benchmark results directory at {results_dir}; run "
            "`python scripts/benchmark.py --suite coder-eval` first"
        )

    candidates: list[tuple[float, str, Path]] = []
    for path in results_dir.glob("*.json"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates.append((mtime, path.name, path))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

    head_failed: tuple[Path, dict] | None = None
    for _mtime, _name, path in candidates:
        try:
            scorecard = load_scorecard(path)
        except ValueError:
            continue  # not a scorecard (or unreadable); keep scanning
        if not scorecard_matches_head(scorecard, head_sha):
            continue
        if scorecard_gate_passed(scorecard):
            return path, scorecard
        if head_failed is None:
            head_failed = (path, scorecard)

    if head_failed is not None:
        path, scorecard = head_failed
        failures = _gate_failure_lines(scorecard)
        suffix = f": {'; '.join(failures)}" if failures else ""
        raise RuntimeError(
            f"benchmark scorecard for HEAD {head_sha} ({path.name}) failed the "
            f"regression gate{suffix}"
        )

    raise RuntimeError(
        f"no passing benchmark scorecard found for HEAD {head_sha} in {results_dir}. "
        "Run `python scripts/benchmark.py --suite coder-eval` (or release with "
        "--run-bench coder-eval), point at an existing passing scorecard with "
        "--bench-report <path>, or bypass deliberately with "
        '--skip-bench --skip-bench-reason "<reason>".'
    )


def _to_float(value: object, default: float = 0.0) -> float:
    """Best-effort float coercion for scorecard fields."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def format_benchmark_changelog_section(
    scorecard: dict | None = None,
    *,
    skip_reason: str = "",
) -> str:
    """Render the ``### Benchmark Verification`` block for a changelog entry.

    With ``scorecard``: a compact summary of the run (suite, model, pass rate,
    weighted score, cost per pass, median duration, baseline deltas). With
    ``skip_reason``: the bypass note recorded for a deliberate ``--skip-bench``
    cut. Returns ``""`` when neither is given.
    """
    reason = (skip_reason or "").strip()
    if reason:
        return (
            "### Benchmark Verification\n\n"
            f"- **Bypassed** (`--skip-bench`): {reason}\n"
        )
    if scorecard is None:
        return ""

    summary = scorecard.get("summary")
    summary = summary if isinstance(summary, dict) else {}
    diff = scorecard.get("baseline_diff")
    diff = diff if isinstance(diff, dict) else {}

    lines = ["### Benchmark Verification", ""]
    lines.append(f"- Suite: {scorecard.get('suite') or 'unknown'}")

    alias = str(scorecard.get("model_alias") or "").strip()
    resolved = str(scorecard.get("resolved_model") or "").strip()
    model = alias or resolved or "unknown"
    if alias and resolved and resolved != alias:
        model = f"{alias} ({resolved})"
    lines.append(f"- Model: {model}")

    total = int(_to_float(summary.get("tasks_total")))
    passed = int(_to_float(summary.get("tasks_passed")))
    rate_pct = _to_float(summary.get("pass_rate")) * 100.0
    lines.append(f"- Tasks passed: {rate_pct:.1f}% ({passed}/{total})")
    lines.append(f"- Weighted score: {_to_float(summary.get('weighted_score')):.3f}")
    lines.append(f"- Cost per pass: ${_to_float(summary.get('cost_per_pass_usd')):.2f}")
    lines.append(
        f"- Median duration: {_to_float(summary.get('median_duration_s')):.1f}s"
    )

    baseline_version = diff.get("baseline_version")
    if baseline_version:
        delta = _to_float(diff.get("pass_rate_delta"))
        ratio = _to_float(diff.get("tokens_ratio"), 1.0)
        lines.append(
            f"- vs baseline v{baseline_version}: pass rate {delta:+.4f}, "
            f"tokens x{ratio:.3f}"
        )
    return "\n".join(lines) + "\n"


def _git(args: list[str]) -> tuple[int, str, str]:
    run_kw: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run(
        ["git", "-C", str(REPO_DIR), *args],
        **run_kw,
    )
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _commit_and_tag(version: SemVer, create_tag: bool, push: bool) -> None:
    tag_name = version.tag
    if create_tag:
        rc_exists, out_exists, _ = _git(["tag", "-l", tag_name])
        if rc_exists == 0 and out_exists == tag_name:
            raise RuntimeError(f"Git tag '{tag_name}' already exists.")

    rc_st, dirty, err_st = _git(["status", "--porcelain", "--", "VERSION", "CHANGELOG.md"])
    if rc_st != 0:
        raise RuntimeError(f"git status failed: {err_st}")
    if dirty and create_tag:
        rc_add, _, err_add = _git(["add", "VERSION", "CHANGELOG.md"])
        if rc_add != 0:
            raise RuntimeError(f"git add failed: {err_add}")
        rc_ci, _, err_ci = _git(["commit", "-m", f"Release {tag_name}"])
        if rc_ci != 0:
            raise RuntimeError(f"git commit failed: {err_ci}")

    if create_tag:
        rc_tag, _, err_tag = _git(["tag", "-a", tag_name, "-m", f"Release {tag_name}"])
        if rc_tag != 0:
            raise RuntimeError(f"git tag failed: {err_tag}")

    if push:
        rc_push, _, err_push = _git(["push", "origin", "HEAD"])
        if rc_push != 0:
            raise RuntimeError(f"git push origin HEAD failed: {err_push}")
        if create_tag:
            rc_ptag, _, err_ptag = _git(["push", "origin", tag_name])
            if rc_ptag != 0:
                raise RuntimeError(f"git push origin {tag_name} failed: {err_ptag}")


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser."""
    parser = argparse.ArgumentParser(description="Prepare and tag a WolfePack SemVer release.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--bump",
        choices=BUMP_CHOICES,
        help="Bump current VERSION by patch, minor, major, or beta.",
    )
    target.add_argument(
        "--set",
        dest="set_version",
        metavar="X.Y.Z",
        help="Explicitly set version (X.Y.Z or X.Y.Z-beta.N).",
    )
    parser.add_argument("--notes", default="", help="Release notes bullet text for CHANGELOG.md.")
    parser.add_argument("--tag", action="store_true", help="Commit VERSION/CHANGELOG.md and create annotated git tag vX.Y.Z.")
    parser.add_argument("--push", action="store_true", help="Push HEAD (and tag if --tag) to origin.")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing files or modifying git.")
    parser.add_argument(
        "--require-bench",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Require a passing benchmark scorecard for HEAD before writing the "
            "release (default: required with --tag unless --dry-run; off otherwise)."
        ),
    )
    parser.add_argument(
        "--run-bench",
        choices=("coder-eval", "frontier-harness", "all"),
        default=None,
        help=(
            "Run scripts/benchmark.py --suite <choice> first, then gate on the "
            "scorecard it writes (never under --dry-run)."
        ),
    )
    parser.add_argument(
        "--bench-report",
        type=Path,
        default=None,
        help="Use an existing passing benchmark scorecard JSON for the current HEAD.",
    )
    parser.add_argument(
        "--skip-bench",
        action="store_true",
        help=(
            "Escape hatch for docs-only or emergency hotfix cuts; requires "
            "--skip-bench-reason."
        ),
    )
    parser.add_argument(
        "--skip-bench-reason",
        default="",
        help="Reason recorded in the changelog Benchmark Verification block.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.skip_bench and not (args.skip_bench_reason or "").strip():
        print(
            "[release] Error: --skip-bench requires a non-empty --skip-bench-reason "
            '(e.g. --skip-bench --skip-bench-reason "docs-only change").',
            file=sys.stderr,
        )
        return 1

    try:
        current = read_version()
        next_ver = parse_semver(args.set_version) if args.set_version else bump_semver(current, args.bump)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[release] Error: {exc}", file=sys.stderr)
        return 1

    # Effective default: required for tagged cuts, optional elsewhere; an
    # explicit --require-bench / --no-require-bench always wins.
    require_bench = (
        args.require_bench
        if args.require_bench is not None
        else bool(args.tag and not args.dry_run)
    )

    benchmark_section = ""
    if args.skip_bench:
        # Deliberate escape hatch: recorded in the changelog, gate not enforced.
        benchmark_section = format_benchmark_changelog_section(
            skip_reason=args.skip_bench_reason.strip()
        )
    elif args.dry_run:
        # Dry run never executes the benchmark or enforces the gate; it only
        # previews a section the operator supplied explicitly.
        if args.bench_report is not None:
            try:
                scorecard = load_scorecard(Path(args.bench_report))
            except ValueError as exc:
                print(f"[release] Benchmark gate blocked: {exc}", file=sys.stderr)
                return 1
            benchmark_section = format_benchmark_changelog_section(scorecard)
    else:
        if args.run_bench:
            print(f"[release] Running benchmark suite '{args.run_bench}' ...")
            try:
                bench_kw: dict = {"cwd": str(REPO_DIR)}
                if os.name == "nt":
                    bench_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                bench_rc = subprocess.run(
                    [sys.executable, str(BENCHMARK_SCRIPT), "--suite", args.run_bench],
                    **bench_kw,
                ).returncode
            except OSError as exc:
                print(
                    f"[release] Error: could not run {BENCHMARK_SCRIPT}: {exc}",
                    file=sys.stderr,
                )
                return 1
            if bench_rc != 0:
                print(
                    f"[release] Error: benchmark suite '{args.run_bench}' failed "
                    f"(exit {bench_rc}); release blocked.",
                    file=sys.stderr,
                )
                return 1
        if require_bench or args.bench_report is not None or args.run_bench is not None:
            try:
                head_sha = get_head_sha()
                _scorecard_path, scorecard = find_passing_scorecard(
                    head_sha, report_path=args.bench_report
                )
            except RuntimeError as exc:
                print(f"[release] Benchmark gate blocked: {exc}", file=sys.stderr)
                return 1
            benchmark_section = format_benchmark_changelog_section(scorecard)

    entry = build_changelog_entry(
        next_ver, notes=args.notes, benchmark_section=benchmark_section
    )

    if args.dry_run:
        print(f"[release] Dry run: {current} -> {next_ver} (tag {next_ver.tag})")
        if args.run_bench:
            print(
                "[release] Would run: "
                f"{sys.executable} {BENCHMARK_SCRIPT} --suite {args.run_bench}"
            )
        if require_bench and not args.skip_bench:
            print(
                "[release] Benchmark gate is required for this cut; a passing "
                "scorecard for HEAD will be verified at run time."
            )
        print("[release] Changelog entry preview:")
        print(entry.rstrip())
        if args.tag:
            print(f"[release] Would commit VERSION & CHANGELOG.md and create annotated tag {next_ver.tag}")
        if args.push:
            print("[release] Would push HEAD" + (f" and tag {next_ver.tag}" if args.tag else "") + " to origin")
        return 0

    try:
        updated_changelog = prepend_changelog(
            next_ver, notes=args.notes, benchmark_section=benchmark_section
        )
        write_version(next_ver)
        CHANGELOG_PATH.write_text(updated_changelog, encoding="utf-8", newline="\n")
        print(f"[release] Updated VERSION: {current} -> {next_ver}")
        print(f"[release] Updated {CHANGELOG_PATH.name}")
        if args.tag or args.push:
            _commit_and_tag(next_ver, create_tag=args.tag, push=args.push)
            if args.tag:
                print(f"[release] Created annotated tag {next_ver.tag}")
            if args.push:
                print("[release] Pushed to origin")
    except (OSError, RuntimeError) as exc:
        print(f"[release] Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
