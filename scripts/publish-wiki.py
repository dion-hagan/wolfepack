#!/usr/bin/env python3
"""Sync and publish canonical in-repo Wiki pages (docs/wiki/) to the GitHub Wiki repo.

Dry-run by default so publishing to a public GitHub Wiki always requires an explicit
`--push` flag. Mirrors all Markdown pages (`*.md`, `_Sidebar.md`, `_Footer.md`) and
the `assets/` directory (SVGs / images) into a temporary clone of `<repo>.wiki.git`,
runs link, SVG XML, and public-repo secret checks, and pushes only when `--push` is
passed.

Usage:
    python scripts/publish-wiki.py                  # validate + dry-run diff
    python scripts/publish-wiki.py --push           # validate + commit + push to origin wiki
    python scripts/publish-wiki.py --wiki-url <url> --push
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}")),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._-]{20,}")),
    ("ngrok_live_url", re.compile(r"[a-z0-9-]+\.ngrok(-free)?\.(app|io|dev)", re.I)),
    ("email_address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
]

LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)]+)\)")


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def derive_wiki_url(root: Path) -> str:
    run_kw: dict = {
        "capture_output": True,
        "text": True,
        "check": True,
    }
    if os.name == "nt":
        run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run(
        ["git", "-C", str(root), "remote", "get-url", "origin"],
        **run_kw,
    )
    url = proc.stdout.strip()
    if url.endswith(".git"):
        url = url[:-4]
    return f"{url}.wiki.git"


def validate_wiki_tree(wiki_src: Path) -> list[str]:
    errors: list[str] = []
    if not wiki_src.is_dir():
        return [f"Source wiki directory not found: {wiki_src}"]

    md_files = sorted(p for p in wiki_src.glob("*.md") if p.is_file())
    pages = {p.stem for p in md_files}
    assets_dir = wiki_src / "assets"
    assets = {p.name for p in assets_dir.iterdir() if p.is_file()} if assets_dir.is_dir() else set()

    for required in ("Home", "_Sidebar", "_Footer"):
        if required not in pages:
            errors.append(f"Missing required wiki page: {required}.md")

    # Reject Windows-illegal filename characters (e.g. ':' from GitHub Web UI renames)
    bad_chars = set('<>:"/\\|?*')
    for md in md_files:
        if any(ch in bad_chars for ch in md.name):
            errors.append(f"Filename contains cross-platform illegal character: {md.name}")

    # Validate SVG XML
    if assets_dir.is_dir():
        for svg in sorted(assets_dir.glob("*.svg")):
            try:
                ET.parse(svg)
            except ET.ParseError as exc:
                errors.append(f"Invalid SVG XML in assets/{svg.name}: {exc}")

    # Validate internal links + secrets + LF endings
    for md in md_files:
        raw = md.read_bytes()
        if b"\r\n" in raw:
            errors.append(f"CRLF line endings found in {md.name} (must be LF)")
        text = raw.decode("utf-8")

        for is_img, _label, target in LINK_RE.findall(text):
            if target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            clean = target.split("#", 1)[0]
            if is_img == "!":
                if not clean.startswith("assets/") or clean[len("assets/"):] not in assets:
                    errors.append(f"{md.name}: broken image link '{target}'")
            else:
                page = clean[:-3] if clean.endswith(".md") else clean
                if page not in pages:
                    errors.append(f"{md.name}: broken wiki link '{target}'")

        for lineno, line in enumerate(text.splitlines(), 1):
            for name, rx in SECRET_PATTERNS:
                if rx.search(line):
                    errors.append(f"{md.name}:{lineno}: potential secret/PII match ({name})")

    return errors


def derive_raw_wiki_base(wiki_url: str) -> str:
    """Turn https://github.com/<owner>/<repo>.wiki.git into raw wiki asset base URL."""
    m = re.match(r"https?://github\.com/([^/]+)/([^/]+?)(?:\.wiki)?(?:\.git)?/?$", wiki_url.strip())
    if not m:
        return ""
    return f"https://raw.githubusercontent.com/wiki/{m.group(1)}/{m.group(2)}"


def mirror_tree(src: Path, dst: Path, raw_wiki_base: str = "") -> None:
    # Remove tracked markdown & assets in dst (preserve .git)
    for item in list(dst.iterdir()):
        if item.name == ".git":
            continue
        if item.is_dir():
            shutil.rmtree(item)
        else:
            item.unlink()

    for item in sorted(src.iterdir()):
        target = dst / item.name
        if item.is_dir():
            shutil.copytree(item, target)
        elif item.suffix == ".md" and raw_wiki_base:
            # Rewrite relative assets/... image links to absolute raw wiki URLs so
            # images render on /wiki (no trailing slash) as well as /wiki/<Page>.
            text = item.read_text(encoding="utf-8")
            rewritten = re.sub(
                r"!\[([^\]]*)\]\(assets/([^)]+)\)",
                lambda m: f"![{m.group(1)}]({raw_wiki_base}/assets/{m.group(2)})",
                text,
            )
            target.write_bytes(rewritten.encode("utf-8"))
        else:
            shutil.copy2(item, target)


def run_git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    run_kw: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "check": check,
    }
    if os.name == "nt":
        run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        **run_kw,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate and publish docs/wiki/ to GitHub Wiki.")
    parser.add_argument("--wiki-url", default="", help="Override target .wiki.git URL")
    parser.add_argument("--message", default="Publish WolfePack Wiki & Engineering Blog", help="Wiki commit message")
    parser.add_argument("--push", action="store_true", help="Actually commit and push to the remote Wiki repo")
    args = parser.parse_args()

    root = repo_root()
    wiki_src = root / "docs" / "wiki"
    errors = validate_wiki_tree(wiki_src)
    if errors:
        print("Validation FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    md_count = len(list(wiki_src.glob("*.md")))
    asset_count = len(list((wiki_src / "assets").iterdir())) if (wiki_src / "assets").is_dir() else 0
    print(f"Validation PASSED: {md_count} wiki pages, {asset_count} assets, 0 broken links, 0 secret hits.")

    wiki_url = args.wiki_url or derive_wiki_url(root)
    print(f"Target Wiki remote: {wiki_url}")

    with tempfile.TemporaryDirectory(prefix="wolfepack-wiki-publish-") as tmp:
        clone_dir = Path(tmp) / "wiki"
        clone_kw: dict = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            clone_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(
            ["git", "clone", "--no-checkout", "--depth", "1", wiki_url, str(clone_dir)],
            **clone_kw,
        )
        if proc.returncode != 0:
            print(
                f"Failed to clone {wiki_url}. Ensure the Wiki is initialized with at least one page on GitHub.\n"
                f"{proc.stderr}",
                file=sys.stderr,
            )
            return 1

        mirror_tree(wiki_src, clone_dir, raw_wiki_base=derive_raw_wiki_base(wiki_url))
        run_git(clone_dir, "add", "-A")
        status = run_git(clone_dir, "status", "--short").stdout.strip()
        if not status:
            print("Wiki is already up to date (0 changes).")
            return 0

        print("Changes staged for Wiki:")
        print(status)

        if not args.push:
            print("\nDry-run complete. Re-run with --push after sign-off to publish to GitHub Wiki.")
            print("After pushing, verify light & dark mode rendering on GitHub Wiki.")
            return 0

        for key in ("user.name", "user.email"):
            val = run_git(root, "config", "--get", key, check=False).stdout.strip()
            if val:
                run_git(clone_dir, "config", key, val)

        commit = run_git(clone_dir, "commit", "-m", args.message, check=False)
        if commit.returncode != 0:
            print(f"Commit failed:\n{commit.stderr or commit.stdout}", file=sys.stderr)
            return 1
        push = run_git(clone_dir, "push", "origin", "HEAD", check=False)
        if push.returncode != 0:
            print(f"Push failed:\n{push.stderr}", file=sys.stderr)
            return 1

        head_sha = run_git(clone_dir, "rev-parse", "--short", "HEAD").stdout.strip()
        print(f"Published cleanly to {wiki_url} (commit {head_sha}).")
        print("Reminder: spot-check SVG & Mermaid rendering on GitHub Wiki in both light and dark modes.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
