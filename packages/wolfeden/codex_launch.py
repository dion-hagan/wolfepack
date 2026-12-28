#!/usr/bin/env python3
"""Codex CLI launch assembly for ``_spawn_codex_run_thread`` (wp-36c.12).

Extracted from ``server.py`` so the spawn path stays a thin delegation (Monolith
Freeze) and the permission mapping is unit-testable without spawning anything
(see ``tests/test_wp_36c_12_codex_launch_parity.py``). Stdlib only.

Parity with ``_spawn_agy_run_thread`` (wp-36c.12):
- explicit ``-C <cwd>`` working directory, plus fail-closed cwd validation: an
  empty/missing/non-directory cwd raises ``OSError`` BEFORE any side effect.
  ``OSError`` is the spawn-failure currency in server.py -- every HTTP-facing
  call site catches only OSError and answers 503 ``codex_cli_unavailable``.
- effective additional directories (``permissions.get_effective_additional_dirs``)
  passed as repeated ``--add-dir <dir>`` on every launch, fresh and resume,
  exactly like AGY.
- permission tiers (the codex equivalent of AGY's
  ``--dangerously-skip-permissions`` for unattended tiers):
    plan / manual / default      -> ``--sandbox read-only``, no auto-approval
    acceptEdits / auto / dontAsk -> ``--approve-for-me`` ALONE (wp-36c.15:
      the installed CLI rejects ``--sandbox`` together with
      ``--approve-for-me`` -- exit_code 2, "the argument '--sandbox
      <SANDBOX_MODE>' cannot be used with '--approve-for-me'" -- so the
      writable tiers carry the preset alone; it is what grants the
      workspace-write sandbox plus auto-approval, the shape wp-4y0.32
      verified in the providers.py legacy path)
    unknown / invalid            -> ``--sandbox read-only`` (FAIL CLOSED: an
      ambiguous mode never silently escalates to write access or approval;
      ``danger-full-access`` is never emitted and ``--full-auto`` was REMOVED
      in codex-cli 0.179.0).
  Deliberate AGY divergence: ``default`` degrades to read-only here instead of
  escalating -- AGY's accept-edits is that CLI's interactive default, while an
  ambiguous mode must not gain write access on the codex stack.

Deliberately NOT assembled here (coordination, not guessing):
- no nested-native-subagent kill switch and no other ``-c`` config overrides:
  the only config key verified against codex-cli 0.179.0 in this repo is
  ``model_reasoning_effort=`` (wp-36c.9 verified the ``-p`` profile flag only).
  Sibling Bead wp-36c.10 owns "lean headless plugin profile / verify actual
  supported config keys"; those flags get added there once verified, never
  speculatively.
- Pup sandbox/home handling and the wp-4y0.32 CODEX_HOME auth rule stay in
  server.py untouched; this module only assembles argv.

wp-36c.9 (verified against ``codex exec --help`` on the installed codex-cli
0.179.0): the headless "wolfeden" profile selection IS assembled here --
``profile_args`` (default ``()``) carries ``["-p", "wolfeden"]`` right after
``exec`` when (and only when) the dedicated Config Profile V2 file
``<CODEX_HOME>/wolfeden.config.toml`` is synced and valid. Providers.py
``codex_profile_args`` decides, from the codex home the child actually reads
(``resolve_codex_profile_home``); server.py passes the result. ``-p
<CONFIG_PROFILE_V2>`` layers ``$CODEX_HOME/<name>.config.toml`` on top of the
base user config, and legacy ``[profiles.wolfeden]`` inside ``config.toml`` is
a hard error -- so launches stay on the legacy-free Profile V2 file and never
touch ``config.toml``. The default ``()`` keeps every existing caller's argv
byte-identical.

Verified codex-cli 0.179.0 flags (wp-4y0.32 notes in server.py): ``exec``,
``resume <thread_id>``, ``--skip-git-repo-check``, ``--json``,
``-s/--sandbox read-only|workspace-write``, ``--approve-for-me``, ``-m <model>``,
``-c key=value``, ``-`` (prompt on stdin), ``-p <CONFIG_PROFILE_V2>``
(wp-36c.9). ``-C <dir>`` / ``--add-dir <dir>`` are the cwd / extra-directory
flags (wp-36c.12). Ordering rule on a resume: exec-level flags must precede
``resume`` (``codex exec resume`` rejects them), while
``--skip-git-repo-check``/``--json`` follow the thread id there but lead a
fresh run. ``profile_args`` are exec-level and lead both forms.

wp-36c.15 (brg_3bf0cf5185): the installed CLI's parser treats ``--sandbox``
and ``--approve-for-me`` as MUTUALLY EXCLUSIVE -- combining them is an instant
exit_code 2, which crashed Codex seats on Pulse auto-resume. ``--approve-for-
me`` is a preset that already carries the workspace-write sandbox plus
auto-approval, so an explicit ``--sandbox`` conflicts with it; writable tiers
emit the preset alone and read-only tiers emit ``--sandbox read-only`` alone.
The two sets are disjoint by construction and ``build_codex_exec_args``
re-checks the assembled argv as a structural backstop. Re-verify the live
flag surface against ``codex exec --help`` whenever a human-approved session
can run it (unattended codex probes are Gate0-fenced).
"""
from __future__ import annotations

import pathlib

# Flags (verified against codex-cli 0.179.0; see the module docstring).
CWD_FLAG = "-C"
ADD_DIR_FLAG = "--add-dir"
STDIN_PROMPT_FLAG = "-"

SANDBOX_READ_ONLY = "read-only"
SANDBOX_WORKSPACE_WRITE = "workspace-write"

# Tiers that run unattended and may write the workspace: AGY gives them
# --dangerously-skip-permissions; codex's equivalent is the --approve-for-me
# preset ALONE (wp-36c.15: it conflicts with an explicit --sandbox and already
# carries workspace-write plus auto-approval). Everything else (plan, manual,
# default, unknown, invalid -- bypassPermissions included) gets a strictly
# read-only sandbox and no auto-approval -- fail closed.
WRITE_PERMISSION_MODES = frozenset({"acceptEdits", "auto", "dontAsk"})

# Mutually exclusive permission flags (wp-36c.15 / brg_3bf0cf5185): the
# installed Codex CLI rejects ``--sandbox`` (or its ``-s`` short form) together
# with ``--approve-for-me`` -- exit_code 2, "the argument '--sandbox
# <SANDBOX_MODE>' cannot be used with '--approve-for-me'". ``--full-auto`` was
# removed in codex-cli 0.179.0 and stays on the never-emit list regardless.
SANDBOX_FLAGS = ("--sandbox", "-s")
APPROVAL_PRESET_FLAGS = ("--approve-for-me", "--full-auto")


def resolve_permission_args(permission_mode):
    """Map a permission mode onto ``(sandbox_args, approval_args)`` for codex.

    The two returned lists are ALWAYS disjoint (wp-36c.15): the writable tiers
    carry ``--approve-for-me`` alone -- the installed CLI conflicts it with an
    explicit ``--sandbox``, and the preset is what grants workspace-write plus
    auto-approval -- while every other tier carries ``--sandbox read-only``
    alone. Fail closed (wp-36c.12): any mode outside ``WRITE_PERMISSION_MODES``
    -- including unknown, invalid or wrong-typed values -- yields read-only and
    no auto-approval. Never returns ``danger-full-access`` or the removed
    ``--full-auto``.
    """
    mode = permission_mode.strip() if isinstance(permission_mode, str) else ""
    if mode in WRITE_PERMISSION_MODES:
        return [], ["--approve-for-me"]
    return ["--sandbox", SANDBOX_READ_ONLY], []


def _assert_no_permission_conflict(argv):
    """Raise ValueError if an assembled argv carries conflicting flags.

    Structural backstop for wp-36c.15: ``resolve_permission_args`` keeps the
    sandbox and approval sets disjoint by construction, but a future tier edit
    must not be able to reintroduce the exit_code 2 crash by recombining
    ``--sandbox`` with ``--approve-for-me``. Fail closed at argv-build time
    with a clear error instead of handing codex a rejected argv. ValueError
    (not OSError): this signals a broken mapping in THIS module, not an
    unavailable environment -- the cwd OSError currency is for the latter.
    """
    has_sandbox = any(token in SANDBOX_FLAGS for token in argv)
    has_preset = any(token in APPROVAL_PRESET_FLAGS for token in argv)
    if has_sandbox and has_preset:
        raise ValueError(
            "codex permission flags conflict: --sandbox cannot be combined "
            "with --approve-for-me/--full-auto (wp-36c.15, exit_code 2); "
            "writable tiers must carry --approve-for-me alone")


def validate_launch_cwd(cwd):
    """Return ``cwd`` as a stripped existing-directory string, else raise OSError.

    Fail closed (wp-36c.12): an empty, whitespace-only, non-string or
    non-existent cwd aborts the spawn before any side effect. ``OSError`` (not
    ``ValueError``) is deliberate: every HTTP-facing call site of
    ``_spawn_codex_run_thread`` catches only OSError and answers 503
    ``codex_cli_unavailable``.
    """
    if not isinstance(cwd, str) or not cwd.strip():
        raise OSError("codex launch cwd is empty or missing")
    path = pathlib.Path(cwd.strip())
    if not path.is_dir():
        raise OSError("codex launch cwd is not an existing directory: %r" % (cwd,))
    return str(path)


def build_codex_exec_args(*, codex_bin, permission_mode, cwd,
                          additional_dirs=(), model="", effort="",
                          thread_id=None, profile_args=()):
    """Assemble the full ``codex exec`` argv (wp-36c.12; AGY parity, fail closed).

    ``thread_id`` must be pre-validated by the caller (server.py resolves it
    with ``providers.is_valid_uuid``); a non-empty thread id selects the resume
    form, ``None``/empty selects a fresh run. ``model``/``effort`` are the
    resolved values (``providers.resolve_codex_model`` /
    ``resolve_codex_effort``); empty strings omit their flags. The prompt is
    always delivered on stdin via ``-`` (never argv; Windows 32k arg limit).
    ``profile_args`` (wp-36c.9; default ``()``) are the exec-level profile
    selection flags -- ``["-p", "wolfeden"]`` when the dedicated Profile V2
    file is synced -- emitted right after ``exec`` (before ``resume`` on the
    resume form, before ``--skip-git-repo-check`` on a fresh run); the default
    keeps existing callers byte-identical. The assembled argv is re-checked
    for mutually exclusive permission flags before it is returned (wp-36c.15
    backstop).
    """
    sandbox_args, approval_args = resolve_permission_args(permission_mode)
    work_dir = validate_launch_cwd(cwd)
    model_args = []
    if model:
        model_args += ["-m", str(model)]
    if effort:
        model_args += ["-c", "model_reasoning_effort=%s" % effort]
    add_dir_args = []
    for extra_dir in additional_dirs or ():
        extra = str(extra_dir).strip()
        if extra:
            add_dir_args += [ADD_DIR_FLAG, extra]
    # wp-36c.9: profile selection is exec-level -- it leads both forms (right
    # after ``exec``, before ``resume`` / ``--skip-git-repo-check``).
    c = [str(codex_bin), "exec"] + list(profile_args or ())
    tid = str(thread_id).strip() if thread_id else ""
    if tid:
        # Resume: exec-level flags BEFORE `resume` (codex exec resume rejects
        # them); --skip-git-repo-check/--json follow the thread id there.
        c += sandbox_args + approval_args
        c += [CWD_FLAG, work_dir] + add_dir_args
        c += ["resume", tid, "--skip-git-repo-check", "--json"]
    else:
        c += ["--skip-git-repo-check", "--json"]
        c += sandbox_args + approval_args
        c += [CWD_FLAG, work_dir] + add_dir_args
    c += model_args
    c.append(STDIN_PROMPT_FLAG)
    _assert_no_permission_conflict(c)
    return c