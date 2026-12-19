"""Leak-guard regression test: ensure no private app references appear in tracked repo files.

Forbidden terms are assembled from Unicode code points so this test file itself
never contains any private identifier verbatim.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import unittest


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

# Assembled from code points so the leak-guard itself contains zero literal matches.
_FORBIDDEN_CODES: tuple[tuple[int, ...], ...] = (
    (98, 101, 97, 116, 115, 116, 97, 115, 104),
    (98, 101, 97, 116, 45, 115, 116, 97, 115, 104),
    (98, 101, 97, 116, 95, 115, 116, 97, 115, 104),
    (98, 101, 97, 116, 32, 115, 116, 97, 115, 104),
    (100, 117, 97, 108, 45, 118, 105, 100, 101, 111, 45, 119, 97, 108, 108),
    (100, 117, 97, 108, 95, 118, 105, 100, 101, 111, 95, 119, 97, 108, 108),
)

_FORBIDDEN_RE = re.compile(
    "|".join(re.escape("".join(chr(c) for c in seq)) for seq in _FORBIDDEN_CODES),
    re.IGNORECASE,
)

# Binary extensions skipped during text scanning.
_BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf",
    ".woff", ".woff2", ".ttf", ".otf", ".zip", ".gz", ".exe", ".dll",
})


class TestNoPrivateAppLeaks(unittest.TestCase):
    def test_zero_private_app_references_in_tracked_files(self) -> None:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "ls-files"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        leaks: list[str] = []
        for rel in proc.stdout.splitlines():
            path = REPO_ROOT / rel
            if not path.is_file() or path.suffix.lower() in _BINARY_EXTS:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                if _FORBIDDEN_RE.search(line):
                    leaks.append(f"{rel}:{lineno}")
        self.assertEqual(
            leaks,
            [],
            f"Found forbidden private app reference(s) in tracked files: {leaks[:20]}",
        )


if __name__ == "__main__":
    unittest.main()
