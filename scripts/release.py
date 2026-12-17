#!/usr/bin/env python3
"""Maintainer release CLI for WolfePack SemVer versioning and tagging.

Reads ``VERSION``, bumps or sets a SemVer version (``MAJOR.MINOR.PATCH`` with
optional ``-beta.N`` prerelease), prepends a dated Keep-a-Changelog entry to
``CHANGELOG.md``, and optionally creates an annotated ``vX.Y.Z`` git tag and
pushes to ``origin``.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
VERSION_PATH = REPO_DIR / "VERSION"
CHANGELOG_PATH = REPO_DIR / "CHANGELOG.md"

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
) -> str:
    """Build a Keep-a-Changelog dated release section."""
    date_str = release_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    bullets = _format_notes_bullets(notes, version)
    return f"## [{version}] - {date_str}\n\n### Changed\n\n{bullets}\n"


def prepend_changelog(
    version: SemVer,
    notes: str | None = None,
    path: Path = CHANGELOG_PATH,
    release_date: str | None = None,
) -> str:
    """Prepend a dated release entry to ``CHANGELOG.md`` and return the full text."""
    entry = build_changelog_entry(version, notes=notes, release_date=release_date)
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


def _git(args: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", "-C", str(REPO_DIR), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        current = read_version()
        next_ver = parse_semver(args.set_version) if args.set_version else bump_semver(current, args.bump)
    except (FileNotFoundError, ValueError) as exc:
        print(f"[release] Error: {exc}", file=sys.stderr)
        return 1

    entry = build_changelog_entry(next_ver, notes=args.notes)

    if args.dry_run:
        print(f"[release] Dry run: {current} -> {next_ver} (tag {next_ver.tag})")
        print("[release] Changelog entry preview:")
        print(entry.rstrip())
        if args.tag:
            print(f"[release] Would commit VERSION & CHANGELOG.md and create annotated tag {next_ver.tag}")
        if args.push:
            print("[release] Would push HEAD" + (f" and tag {next_ver.tag}" if args.tag else "") + " to origin")
        return 0

    try:
        updated_changelog = prepend_changelog(next_ver, notes=args.notes)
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
