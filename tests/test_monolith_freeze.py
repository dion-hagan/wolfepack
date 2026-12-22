"""Hermetic tests for ``scripts/check-monolith-freeze.py`` (wp-8zf.2).

Retro #2 P1 (#3, brg_53564cb3d1): the Monolith Freeze guardrail must flag new
UI / inline CSS-JS growth in ``packages/wolfeden/index.html`` and new route
bodies / business logic in ``packages/wolfeden/server.py``, while never
penalising extraction work (new ``*_routes.py`` / ``js/`` / ``css/`` modules)
or monolith shrinkage.

Hermeticity: every fixture is a pre-generated unified diff written under
``tmp_path`` and fed to the script through ``--diff-file``. The script never
calls git in that mode, so these tests mutate no git state and read no live
repo files; ``cwd`` is the temp dir so an accidental git-mode run could never
see real worktree state either.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "check-monolith-freeze.py"

INDEX_HTML = "packages/wolfeden/index.html"
SERVER_PY = "packages/wolfeden/server.py"


# --- harness ----------------------------------------------------------------


def _run_raw(args, cwd):
    """Run the guardrail script; return the CompletedProcess."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        cwd=str(cwd),
        timeout=60,
    )


def _run_json(diff_path, cwd, *extra):
    """Run with --diff-file --json (+ extra flags); return (proc, report)."""
    proc = _run_raw(["--diff-file", str(diff_path), "--json", *extra], cwd)
    report = json.loads(proc.stdout.decode("utf-8"))
    return proc, report


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8"))
    return path


def _file_diff(path, ops, new_file=False, old_start=1, new_start=1):
    """Build one file's unified diff from (kind, text) ops (kind: ' ', '+', '-').

    Hunk counts are computed from the ops so the fixture is well-formed.
    """
    old_count = sum(1 for k, _ in ops if k in (" ", "-"))
    new_count = sum(1 for k, _ in ops if k in (" ", "+"))
    if new_file:
        header = (
            f"diff --git a/{path} b/{path}\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            f"+++ b/{path}\n"
            f"@@ -0,0 +{new_start},{new_count} @@\n"
        )
    else:
        header = (
            f"diff --git a/{path} b/{path}\n"
            f"--- a/{path}\n"
            f"+++ b/{path}\n"
            f"@@ -{old_start},{old_count} +{new_start},{new_count} @@\n"
        )
    body = "".join(f"{k}{t}\n" for k, t in ops)
    return header + body


# --- fixtures (the four Retro #2 P1 scenarios + rule-level cases) -----------


def _clean_extraction_diff():
    """New channels_routes.py module + 2-line delegation in server.py."""
    module = _file_diff(
        "packages/wolfeden/channels_routes.py",
        [
            ("+", '"""Extracted channels route handlers."""'),
            ("+", ""),
            ("+", "def handle_get_channels(handler, path, parts, query, srv=None):"),
            ("+", "    rows = handler._load_channels_blob()"),
            ("+", '    handler._json(200, {"channels": rows})'),
            ("+", "    return True"),
        ],
        new_file=True,
    )
    delegation = _file_diff(
        SERVER_PY,
        [
            (" ", '            if path == "/api/channels" and len(parts) == 2:'),
            ("-", "                rows = _load_channels_blob()"),
            ("-", '                self._json(200, {"channels": rows})'),
            ("+", "                if _channels_routes.handle_get_channels("
                  "self, path, parts, query, srv=sys.modules[__name__]):"),
            ("+", "                    return"),
            (" ", '            elif path == "/api/channels/status" and len(parts) == 3:'),
            (" ", "                self._json(200, _channels_status_blob())"),
        ],
        old_start=25300,
        new_start=25300,
    )
    return module + delegation


def _server_bloat_diff(added=190, deleted=10):
    """server.py grows by +180 net lines (over the +120 limit)."""
    ops = [(" ", "        self._log_request(method, path)")]
    ops += [("-", f"        stale_line_{i} = {i}") for i in range(deleted)]
    ops += [("+", f"        inline_route_blob_{i} = {i}") for i in range(added)]
    return _file_diff(SERVER_PY, ops, old_start=100, new_start=100)


def _index_bloat_diff(added=130, deleted=10):
    """index.html grows by +120 net lines (over the +80 limit) with a new
    inline ``function foo()``."""
    ops = [(" ", '      <div id="widget-root"></div>')]
    ops += [("-", f"      legacy_node_{i} = {i}") for i in range(deleted)]
    ops += [("+", "  function foo() {")]
    ops += [("+", f"      widget_blob_line_{i} = {i}") for i in range(1, added - 1)]
    ops += [("+", "  }")]
    return _file_diff(INDEX_HTML, ops, old_start=500, new_start=500)


def _index_shrink_diff():
    """index.html loses 200+ net lines (extraction/refactor): always passes."""
    ops = [(" ", "      <!-- legacy widgets removed -->")]
    ops += [("-", f"      removed_widget_line_{i} = {i}") for i in range(205)]
    ops += [("+", "      <!-- widget extracted to js/widgets.js -->")]
    return _file_diff(INDEX_HTML, ops, old_start=200, new_start=200)


def _new_route_branch_diff():
    """A new ``path ==`` route branch added straight to server.py (small net)."""
    ops = [
        (" ", "        self._begin_request()"),
        ("+", '            if path == "/api/widgets/new" and len(parts) == 3:'),
        ("+", '                self._json(200, {"widgets": []})'),
        ("+", "                return"),
    ]
    return _file_diff(SERVER_PY, ops, old_start=25400, new_start=25400)


def _route_tweak_diff():
    """Condition tweak on an existing route (same literal): not a new route."""
    ops = [
        (" ", "        self._begin_request()"),
        ("-", '            if path == "/api/widgets/new" and len(parts) == 2:'),
        ("+", '            if path == "/api/widgets/new" and len(parts) in (2, 3):'),
        (" ", "                self._json(200, payload)"),
    ]
    return _file_diff(SERVER_PY, ops, old_start=25400, new_start=25400)


def _inline_css_growth_diff():
    """35 CSS declaration lines added to index.html (under the net limit)."""
    ops = [(" ", "        .widget-card {")]
    ops += [("+", "          display: flex;")] * 35
    ops += [(" ", "        }")]
    return _file_diff(INDEX_HTML, ops, old_start=1000, new_start=1000)


def _new_style_block_diff():
    """A 46-line new inline <style> block (over the 40-line block limit)."""
    ops = [("+", "      <style>")]
    ops += [("+", f"      .cls-{i} {{ color: red; }}") for i in range(44)]
    ops += [("+", "      </style>")]
    return _file_diff(INDEX_HTML, ops, old_start=2000, new_start=2000)


def _marker_override_diff():
    """The server bloat diff plus a [monolith-exception] note line."""
    return _server_bloat_diff(added=189).replace(
        "+        inline_route_blob_188 = 188\n",
        "+        inline_route_blob_188 = 188\n"
        "+        # [monolith-exception] legacy wiring bugfix\n",
    )


# --- the four required Retro #2 P1 scenarios --------------------------------


def test_clean_extraction_diff_passes(tmp_path):
    """New *_routes.py module + thin server.py delegation: PASS, 0 violations."""
    diff = _write(tmp_path, "clean.diff", _clean_extraction_diff())
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 0
    assert report["ok"] is True
    assert report["exit_code"] == 0
    assert report["counts"]["violations"] == 0
    assert report["violations"] == []
    # The extracted module is not frozen; server.py stays at net 0.
    stats = {f["file"]: f for f in report["frozen_files"]}
    assert SERVER_PY in stats
    assert stats[SERVER_PY]["net_lines"] == 0
    assert "packages/wolfeden/channels_routes.py" not in stats


def test_bloated_server_py_flagged(tmp_path):
    """server.py +180 net: exit 1 under --strict; JSON has file/net/guidance."""
    diff = _write(tmp_path, "bloat-server.diff", _server_bloat_diff())
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 1
    assert report["ok"] is False
    assert report["exit_code"] == 1
    assert report["counts"]["violations"] == 1
    v = report["violations"][0]
    assert v["file"] == SERVER_PY
    assert v["rule"] == "net-growth"
    assert v["net_lines"] == 180
    assert v["threshold"] == 120
    assert "_routes.py" in v["guidance"]
    stats = report["frozen_files"][0]
    assert stats["added"] == 190
    assert stats["deleted"] == 10


def test_bloated_index_html_flagged(tmp_path):
    """index.html +120 net with a new inline function foo(): exit 1 strict."""
    diff = _write(tmp_path, "bloat-index.diff", _index_bloat_diff())
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 1
    assert report["ok"] is False
    rules = {(v["file"], v["rule"]) for v in report["violations"]}
    assert (INDEX_HTML, "net-growth") in rules
    assert (INDEX_HTML, "inline-js-function") in rules
    net_v = next(v for v in report["violations"] if v["rule"] == "net-growth")
    assert net_v["net_lines"] == 120
    assert net_v["threshold"] == 80
    func_v = next(v for v in report["violations"] if v["rule"] == "inline-js-function")
    assert "foo" in func_v["message"]
    assert func_v["line"] is not None
    assert "js/" in func_v["guidance"]


def test_shrinking_index_html_passes(tmp_path):
    """A -200-line refactor of index.html: shrinking is always encouraged."""
    diff = _write(tmp_path, "shrink.diff", _index_shrink_diff())
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 0
    assert report["ok"] is True
    assert report["counts"]["violations"] == 0
    assert report["frozen_files"][0]["net_lines"] == -204


# --- override / mode behaviour ----------------------------------------------


def test_exception_marker_downgrades_to_warning(tmp_path):
    """[monolith-exception] in the diff: violation becomes a warning, exit 0."""
    diff = _write(tmp_path, "marker.diff", _marker_override_diff())
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 0
    assert report["ok"] is True
    assert report["exception_marker_found"] is True
    assert report["counts"]["violations"] == 0
    assert report["counts"]["warnings"] == 1
    assert "[monolith-exception]" in report["override"]
    assert report["warnings"][0]["rule"] == "net-growth"


def test_allow_override_flag_downgrades(tmp_path):
    """--allow-override downgrades the same bloat to a warning, exit 0."""
    diff = _write(tmp_path, "bloat.diff", _server_bloat_diff())
    proc, report = _run_json(diff, tmp_path, "--strict", "--allow-override")
    assert proc.returncode == 0
    assert report["counts"]["violations"] == 0
    assert report["counts"]["warnings"] == 1
    assert report["override"] == "--allow-override flag"


def test_default_mode_warns_without_failing(tmp_path):
    """Without --strict, violations are reported (ok=false) but exit stays 0."""
    diff = _write(tmp_path, "bloat.diff", _server_bloat_diff())
    proc, report = _run_json(diff, tmp_path)
    assert proc.returncode == 0
    assert report["strict"] is False
    assert report["ok"] is False
    assert report["exit_code"] == 0
    assert report["counts"]["violations"] == 1
    # The human-readable render names the violation and the guidance.
    text_proc = _run_raw(["--diff-file", str(diff), "--strict"], tmp_path)
    text = text_proc.stdout.decode("utf-8")
    assert text_proc.returncode == 1
    assert "VIOLATION" in text
    assert "net-growth" in text
    assert "RESULT:" in text


def test_json_report_shape(tmp_path):
    """The clean diff produces the documented monolith-freeze/v1 JSON shape."""
    diff = _write(tmp_path, "clean.diff", _clean_extraction_diff())
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 0
    assert report["schema"] == "monolith-freeze/v1"
    assert report["diff_source"].startswith("diff-file:")
    assert report["thresholds"] == {INDEX_HTML: 80, SERVER_PY: 120}
    assert report["override"] is None
    assert set(report["counts"]) == {"violations", "warnings"}


# --- rule-level behaviour -----------------------------------------------------


def test_new_route_branch_flagged(tmp_path):
    """A new path == branch in server.py is flagged even under the net limit."""
    diff = _write(tmp_path, "route.diff", _new_route_branch_diff())
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 1
    assert report["counts"]["violations"] == 1
    v = report["violations"][0]
    assert v["rule"] == "new-route-branch"
    assert "/api/widgets/new" in v["message"]
    assert "_routes.py" in v["guidance"]
    assert v["line"] is not None


def test_route_condition_tweak_is_exempt(tmp_path):
    """Same literal added+deleted (condition tweak) is not a new route."""
    diff = _write(tmp_path, "tweak.diff", _route_tweak_diff())
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 0
    assert report["counts"]["violations"] == 0


def test_inline_css_growth_flagged(tmp_path):
    """35 CSS-looking added lines over the 30-line limit: inline-css fires."""
    diff = _write(tmp_path, "css.diff", _inline_css_growth_diff())
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 1
    assert report["counts"]["violations"] == 1
    v = report["violations"][0]
    assert v["rule"] == "inline-css"
    assert v["count"] == 35
    assert v["threshold"] == 30
    assert "css/" in v["guidance"]


def test_new_inline_style_block_flagged(tmp_path):
    """A 46-line new inline <style> block over the 40-line limit fires."""
    diff = _write(tmp_path, "styleblock.diff", _new_style_block_diff())
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 1
    assert report["counts"]["violations"] == 1
    v = report["violations"][0]
    assert v["rule"] == "inline-style-block"
    assert v["count"] == 46
    assert v["threshold"] == 40


# --- output contract / usage errors -------------------------------------------


def test_output_is_lf_and_deterministic(tmp_path):
    """Two runs of the same diff produce byte-identical LF output."""
    diff = _write(tmp_path, "bloat.diff", _server_bloat_diff())
    first = _run_raw(["--diff-file", str(diff), "--strict"], tmp_path)
    second = _run_raw(["--diff-file", str(diff), "--strict"], tmp_path)
    assert first.stdout == second.stdout
    assert b"\r" not in first.stdout
    json_first = _run_raw(["--diff-file", str(diff), "--strict", "--json"], tmp_path)
    json_second = _run_raw(["--diff-file", str(diff), "--strict", "--json"], tmp_path)
    assert json_first.stdout == json_second.stdout
    assert b"\r" not in json_first.stdout


def test_missing_diff_file_exits_2(tmp_path):
    proc = _run_raw(["--diff-file", str(tmp_path / "nope.diff")], tmp_path)
    assert proc.returncode == 2
    assert proc.stdout == b""
    assert proc.stderr.decode("utf-8").startswith("check-monolith-freeze:")


def test_conflicting_diff_sources_exit_2(tmp_path):
    diff = _write(tmp_path, "clean.diff", _clean_extraction_diff())
    proc = _run_raw(["--staged", "--diff-file", str(diff)], tmp_path)
    assert proc.returncode == 2


def test_negative_limit_exits_2(tmp_path):
    diff = _write(tmp_path, "clean.diff", _clean_extraction_diff())
    proc = _run_raw(
        ["--diff-file", str(diff), "--max-server-py-net", "-1"], tmp_path
    )
    assert proc.returncode == 2
    assert "must be >= 0" in proc.stderr.decode("utf-8")


def test_multi_hunk_line_numbers_and_route_styles(tmp_path):
    """Multi-hunk diffs re-seed new_lineno on each @@ header, and route rules catch
    both `path in (...)` and `method == ... and path == ...` styles."""
    raw_diff = (
        f"diff --git a/{SERVER_PY} b/{SERVER_PY}\n"
        f"--- a/{SERVER_PY}\n"
        f"+++ b/{SERVER_PY}\n"
        "@@ -10,2 +10,3 @@\n"
        " # hunk 1 context\n"
        "+# harmless comment\n"
        " # hunk 1 tail\n"
        "@@ -499,2 +500,5 @@\n"
        " # hunk 2 context at line 500\n"
        '+        if path in ("/api/alpha", "/api/beta"):\n'
        '+            return True\n'
        '+        if method == "GET" and path == "/api/gamma":\n'
        '+            return True\n'
    )
    diff = _write(tmp_path, "multihunk.diff", raw_diff)
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 1
    route_vs = [v for v in report["violations"] if v["rule"] == "new-route-branch"]
    assert len(route_vs) == 2
    assert route_vs[0]["line"] == 501
    assert route_vs[1]["line"] == 503



def test_multi_hunk_diff_reseeds_new_line_numbers(tmp_path):
    """M1 regression: second @@ hunk in the same file must re-seed new_lineno."""
    two_hunk = (
        f"diff --git a/{SERVER_PY} b/{SERVER_PY}\n"
        f"--- a/{SERVER_PY}\n"
        f"+++ b/{SERVER_PY}\n"
        "@@ -10,1 +10,2 @@\n"
        " # context\n"
        "+# harmless comment\n"
        "@@ -500,1 +501,5 @@\n"
        " # second hunk context\n"
        '+        if path == "/api/second-hunk":\n'
        "+            a = 1\n"
        "+            b = 2\n"
        "+            return True\n"
    )
    diff = _write(tmp_path, "two_hunk.diff", two_hunk)
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 1
    route_viols = [v for v in report["violations"] if v["rule"] == "new-route-branch"]
    assert len(route_viols) == 1
    assert route_viols[0]["line"] == 502


def test_route_branch_catches_in_tuple_and_method_prefixed_styles(tmp_path):
    """S1 regression: path in (...) and method == ... and path == ... are detected."""
    diff_text = _file_diff(
        SERVER_PY,
        [
            ("+", '        if path in ("/api/alpha", "/api/beta"):'),
            ("+", "            return _a()"),
            ("+", '        elif method == "POST" and path == "/api/gamma":'),
            ("+", "            return _b()"),
        ],
        old_start=100,
        new_start=100,
    )
    diff = _write(tmp_path, "route_styles.diff", diff_text)
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 1
    route_viols = [v for v in report["violations"] if v["rule"] == "new-route-branch"]
    assert len(route_viols) == 2



def test_multi_hunk_diff_reseeds_new_line_numbers(tmp_path):
    """M1 regression: hunk 2+ headers must re-seed new_lineno from +new_start."""
    text = (
        f"diff --git a/{SERVER_PY} b/{SERVER_PY}\n"
        f"--- a/{SERVER_PY}\n"
        f"+++ b/{SERVER_PY}\n"
        "@@ -10,2 +10,3 @@\n"
        " # top context\n"
        "+# harmless comment\n"
        " # end context\n"
        "@@ -500,2 +501,10 @@\n"
        " # route dispatcher\n"
        '+if path == "/api/new-hunk2-route":\n'
        "+    rows = []\n"
        "+    for i in range(3):\n"
        "+        rows.append(i)\n"
        "+    self._json(200, {'rows': rows})\n"
        "+    return\n"
        "+# pad\n"
        "+# pad2\n"
        " # footer\n"
    )
    diff = _write(tmp_path, "multihunk.diff", text)
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 1
    route_viols = [v for v in report["violations"] if v["rule"] == "new-route-branch"]
    assert len(route_viols) == 1
    # Line 501 is the context line; line 502 is `if path == "/api/new-hunk2-route":`.
    assert route_viols[0]["line"] == 502


def test_route_branch_catches_in_tuple_and_method_prefixed_styles(tmp_path):
    """S1 regression: detect `if path in (...)` and `if method == ... and path == ...`."""
    ops = [
        (" ", "# dispatcher"),
        ("+", 'if path in ("/api/alpha-in", "/api/beta-in"):'),
        ("+", "    a = 1"),
        ("+", "    b = 2"),
        ("+", "    c = 3"),
        ("+", "    d = 4"),
        ("+", "    self._json(200, {'ok': True})"),
        ("+", "    return"),
        ("+", 'if method == "GET" and path == "/api/method-style":'),
        ("+", "    x = 1"),
        ("+", "    y = 2"),
        ("+", "    z = 3"),
        ("+", "    w = 4"),
        ("+", "    self._json(200, {'ok': True})"),
        ("+", "    return"),
    ]
    diff = _write(tmp_path, "route_styles.diff", _file_diff(SERVER_PY, ops, old_start=100, new_start=100))
    proc, report = _run_json(diff, tmp_path, "--strict")
    assert proc.returncode == 1
    route_viols = [v for v in report["violations"] if v["rule"] == "new-route-branch"]
    assert len(route_viols) == 2
