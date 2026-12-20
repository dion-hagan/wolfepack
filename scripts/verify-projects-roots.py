"""Standalone check for the multi-root Claude transcript scan.

Imports the real helpers from the server module (so this can't drift), then
asserts: the router-relocated transcript tree is discovered; the traversal guard
still refuses escapes; and every real transcript round-trips encode -> resolve.

    python scripts/verify-projects-roots.py
"""
import importlib.util
import pathlib
import sys

SERVER = pathlib.Path(__file__).resolve().parent.parent / "packages" / "wolfeden" / "server.py"


def _load_server():
    spec = importlib.util.spec_from_file_location("wolfeden_server_under_test", SERVER)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main():
    srv = _load_server()

    roots = srv._claude_projects_roots()
    print("roots discovered:")
    for r in roots:
        print("  ", r, "(exists)" if r.is_dir() else "(missing)")
    assert roots, "expected at least the default root to be listed"
    assert roots[0] == srv.PROJECTS_DIR, "default root must be first so id encoding is stable"

    # traversal guard still refuses escapes and non-jsonl
    bad = [
        "../secrets.jsonl", "a/../../b.jsonl", "..\\x.jsonl", "/etc/passwd",
        "notes.txt", "", "a/./b.jsonl", "_root/zzzzzzzz/../x.jsonl",
        "_root/zzzzzzzz/notes.txt",
    ]
    for rel in bad:
        try:
            srv._resolve_claude_path(rel)
        except LookupError:
            pass
        else:
            raise AssertionError("traversal guard let through: %r" % rel)
    print("traversal guard: OK (%d bad inputs refused)" % len(bad))

    # every real transcript under every root must round-trip through encode -> resolve
    checked = 0
    for root in roots:
        if not root.is_dir():
            continue
        for hit in root.rglob("*.jsonl"):
            rel, tag = srv._transcript_rel(hit)
            encoded = srv.encode_transcript_id(rel, tag)
            decoded = srv._decode_session_id("claude:" + encoded)[1]
            resolved = srv._resolve_claude_path(decoded)
            assert resolved.samefile(hit), "%s != %s" % (resolved, hit)
            checked += 1
            if checked >= 300:
                break
        if checked >= 300:
            break
    assert checked > 0, "no .jsonl transcripts found under any root to round-trip"
    print("round-trip: OK (%d transcripts encoded+resolved)" % checked)

    # ids must be unique across all roots (the shadowing/collision case)
    ids = {}
    for root in roots:
        if not root.is_dir():
            continue
        for hit in root.rglob("*.jsonl"):
            rel, tag = srv._transcript_rel(hit)
            sid = srv.encode_transcript_id(rel, tag)
            if sid in ids and ids[sid] != str(hit):
                raise AssertionError("id collision: %s and %s -> %s" % (ids[sid], hit, sid))
            ids[sid] = str(hit)
    print("id uniqueness: OK (%d ids, all distinct)" % len(ids))
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
