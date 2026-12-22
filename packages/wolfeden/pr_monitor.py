#!/usr/bin/env python3
"""Persistent PR binding store and background CI monitor for WolfeDen.

Binds a harness thread to a GitHub pull request, polls ``gh pr view`` /
``gh pr checks`` in a daemon thread and wakes the owning session exactly once
per head SHA when CI fails (``auto_fix``) or when every check turns green
(``notify_on_green``). Merges, terminal CI verdict changes and review verdict
transitions are additionally mirrored as 0-token ``#deploys`` feed events
(wp-m2a.5) -- never waking any agent.

Stdlib-only imports. Never reads .env or credential files. ``gh`` is invoked
read-only (``pr view`` / ``pr checks``); the monitor never pushes, merges or
comments. The optional ``#deploys`` sink lazily imports ``channels_routes``
best-effort and never raises into the polling loop.
"""
from __future__ import annotations

import copy
import datetime
import json
import os
import pathlib
import re
import subprocess
import threading
import time
from typing import Any, Callable

DEFAULT_PR_BINDINGS_PATH = pathlib.Path.home() / ".claude" / "wolfeden-pr-bindings.json"
DEFAULT_POLL_INTERVAL_SEC = 60
MIN_POLL_INTERVAL_SEC = 10
MAX_POLL_INTERVAL_SEC = 3600
DEFAULT_TICK_SEC = 5.0
MAX_CHECKS_STORED = 50
MAX_THREAD_ID_LEN = 240
#: Per-binding cap on remembered ``#deploys`` dedup keys (wp-m2a.5).
MAX_DEPLOY_EVENT_KEYS = 64

VALID_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")

# Dedup sentinel for polls where the PR head has no SHA (rare gh failures).
_NO_SHA_MARKER = "__no_sha__"

_FAIL_BUCKETS = frozenset(("fail", "cancel"))
_PASS_BUCKETS = frozenset(("pass", "skipping"))
_FAIL_STATES = frozenset(
    ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "FAILED", "FAIL")
)
_PENDING_STATES = frozenset(
    ("PENDING", "IN_PROGRESS", "QUEUED", "WAITING", "REQUESTED", "EXPECTED", "")
)
_PASS_STATES = frozenset(("SUCCESS", "NEUTRAL", "SKIPPED", "PASS", "PASSED"))

GhRunner = Callable[[list[str], float], tuple[int, str, str]]
WakeFn = Callable[[str, str, dict[str, Any]], Any]
OnEventFn = Callable[[str, dict[str, Any]], None]
#: wp-m2a.5: optional ``#deploys`` feed sink, called with one deploy-event payload.
OnDeployEventFn = Callable[[dict[str, Any]], None]


def default_pr_bindings_path() -> pathlib.Path:
    override = os.environ.get("WOLFEPACK_PR_BINDINGS_FILE", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return DEFAULT_PR_BINDINGS_PATH


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _atomic_write_json(path: pathlib.Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes((json.dumps(data, indent=2) + "\n").encode("utf-8"))
    os.replace(tmp, path)


# --- validation helpers -------------------------------------------------------


def validate_repo(repo: Any) -> str:
    """Validate an ``owner/repo`` slug and return it stripped. Raises ValueError."""
    if not isinstance(repo, str):
        raise ValueError("repo must be a string")
    repo = repo.strip()
    if not repo or not VALID_REPO_RE.match(repo):
        raise ValueError(f"repo must look like owner/repo, got {repo!r}")
    owner, name = repo.split("/", 1)
    if owner.startswith("-") or name.startswith("-"):
        raise ValueError(f"repo segments must not start with '-': {repo!r}")
    if ".." in owner or ".." in name:
        raise ValueError(f"repo segments must not contain '..': {repo!r}")
    return repo


def validate_pr_number(pr_number: Any) -> int:
    """Validate a positive PR number. Raises ValueError."""
    if isinstance(pr_number, bool) or not isinstance(pr_number, int):
        raise ValueError("pr_number must be a positive integer")
    if pr_number <= 0:
        raise ValueError("pr_number must be a positive integer")
    return pr_number


def validate_thread_id(thread_id: Any) -> str:
    """Validate a session/thread id. Raises ValueError."""
    if not isinstance(thread_id, str):
        raise ValueError("thread_id must be a string")
    thread_id = thread_id.strip()
    if not thread_id:
        raise ValueError("thread_id must not be empty")
    if len(thread_id) > MAX_THREAD_ID_LEN:
        raise ValueError(f"thread_id must be at most {MAX_THREAD_ID_LEN} characters")
    if re.search(r"[\s\x00-\x1f\x7f]", thread_id):
        raise ValueError("thread_id must not contain whitespace or control characters")
    return thread_id


def validate_poll_interval(val: Any = None) -> int:
    """Validate an optional poll interval, clamping is NOT applied: value must
    sit within [MIN_POLL_INTERVAL_SEC, MAX_POLL_INTERVAL_SEC]."""
    if val is None:
        return DEFAULT_POLL_INTERVAL_SEC
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError("poll_interval_sec must be an integer")
    if val < MIN_POLL_INTERVAL_SEC or val > MAX_POLL_INTERVAL_SEC:
        raise ValueError(
            f"poll_interval_sec must be between {MIN_POLL_INTERVAL_SEC} and {MAX_POLL_INTERVAL_SEC} seconds"
        )
    return val


def _validate_bool(val: Any, field_name: str, *, default: bool = False) -> bool:
    if val is None:
        return default
    if not isinstance(val, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return val


# --- gh command runner and check-state parsing --------------------------------


def _default_gh_runner(args: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
    """Run a read-only ``gh`` subcommand. Never raises: failures come back as (-1, ...)."""
    try:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "timeout": max(1.0, float(timeout)),
        }
        if os.name == "nt":
            # gh is a console program: never let it flash a window on Windows.
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(["gh", *args], **kwargs)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return -1, "", str(exc)


def _parse_gh_json(stdout: str) -> Any | None:
    raw = (stdout or "").strip()
    if not raw or (not raw.startswith("[") and not raw.startswith("{")):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _classify_check(check: dict[str, Any]) -> str:
    """Classify one normalized check as ``fail`` / ``pass`` / ``pending``.

    Failure wins over everything, then an explicit pass bucket/state, then
    anything unrecognized (including a missing state) is treated as pending so
    the monitor never claims green early.
    """
    bucket = str(check.get("bucket") or "").strip().lower()
    state = str(check.get("state") or "").strip().upper()
    if bucket in _FAIL_BUCKETS or state in _FAIL_STATES:
        return "fail"
    if bucket in _PASS_BUCKETS or state in _PASS_STATES:
        return "pass"
    return "pending"


def _normalize_checks(raw_checks: Any) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    if not isinstance(raw_checks, list):
        return normalized
    for item in raw_checks:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        entry = {
            "name": name,
            "state": str(item.get("state") or item.get("conclusion") or "").strip(),
            "bucket": str(item.get("bucket") or "").strip().lower(),
            "link": str(item.get("link") or "").strip(),
        }
        entry["classification"] = _classify_check(entry)
        normalized.append(entry)
        if len(normalized) >= MAX_CHECKS_STORED:
            break
    return normalized


def fetch_pr_status(
    repo: str,
    pr_number: int,
    *,
    gh_runner: GhRunner | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Read-only snapshot of one PR's state and CI checks via ``gh``.

    ``gh pr checks`` exits non-zero while checks are pending (8) or failing (1)
    even when stdout carries valid JSON, so stdout is parsed whenever it looks
    like JSON regardless of the exit code.
    """
    runner = gh_runner or _default_gh_runner
    try:
        repo = validate_repo(repo)
        pr_number = validate_pr_number(pr_number)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    view_code, view_out, view_err = runner(
        [
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "number,url,state,headRefOid,headRefName,title,isDraft,reviewDecision",
        ],
        timeout,
    )
    view = _parse_gh_json(view_out)
    if view_code != 0 or not isinstance(view, dict):
        error = (view_err or "").strip() or (view_out or "").strip()[:300]
        if not error:
            error = f"gh pr view exited with code {view_code}"
        return {"ok": False, "error": error}

    checks_code, checks_out, checks_err = runner(
        ["pr", "checks", str(pr_number), "--repo", repo, "--json", "name,state,bucket,link,workflow"],
        timeout,
    )
    checks_error = None
    raw_checks: Any | None = _parse_gh_json(checks_out)
    if raw_checks is None:
        if (checks_out or "").strip():
            # Non-empty, non-JSON stdout: only fatal when gh also failed.
            if checks_code != 0:
                checks_error = (checks_err or "").strip() or f"gh pr checks exited with code {checks_code}"
        # Empty stdout ("no checks reported") is a legitimate empty list.
    elif isinstance(raw_checks, dict) and isinstance(raw_checks.get("checks"), list):
        raw_checks = raw_checks["checks"]
    if not isinstance(raw_checks, list):
        raw_checks = []

    checks = _normalize_checks(raw_checks)
    classifications = [c["classification"] for c in checks]

    failing_checks: list[str] = []
    for check in checks:
        if check["classification"] == "fail" and check["name"] not in failing_checks:
            failing_checks.append(check["name"])

    if checks_error:
        ci_state = "unknown"
    elif "fail" in classifications:
        ci_state = "fail"
    elif "pending" in classifications:
        ci_state = "pending"
    elif checks:
        ci_state = "pass"
    else:
        # Empty checks list: never claim green before checks exist.
        ci_state = "unknown"

    head_sha = str(view.get("headRefOid") or "").strip()
    url = str(view.get("url") or "").strip() or f"https://github.com/{repo}/pull/{pr_number}"
    return {
        "ok": True,
        "ci_state": ci_state,
        "failing_checks": failing_checks,
        "checks": checks,
        "checks_error": checks_error,
        "head_sha": head_sha,
        "url": url,
        "pr_state": str(view.get("state") or "").strip(),
        "pr_title": str(view.get("title") or "").strip(),
        "head_ref": str(view.get("headRefName") or "").strip(),
        "is_draft": bool(view.get("isDraft")),
        # wp-m2a.5: review verdict (APPROVED / CHANGES_REQUESTED / REVIEW_REQUIRED /
        # ""), upper-cased; drives the #deploys review-verdict feed events.
        "review_decision": str(view.get("reviewDecision") or "").strip().upper(),
    }


# --- PR summary formatting ----------------------------------------------------


def format_pr_summary(binding: dict[str, Any] | None) -> str:
    """Compact one-line summary of a binding, for headers and session-start context.

    Returns ``""`` for anything that does not look like a binding, so callers can
    treat a falsy result as "no PR bound".
    """
    if not isinstance(binding, dict) or not binding.get("repo") or binding.get("pr_number") is None:
        return ""
    sha = str(binding.get("head_sha") or "")
    parts = [
        "%s#%s" % (binding["repo"], binding["pr_number"]),
        "[CI: %s]" % str(binding.get("ci_state") or "unknown"),
    ]
    failing = [str(name) for name in (binding.get("failing_checks") or []) if str(name).strip()]
    if failing:
        parts.append("failing: %s" % ", ".join(failing))
    parts.extend(
        [
            "head: %s" % (sha[:8] if sha else "unknown"),
            "auto_fix: %s" % ("on" if binding.get("auto_fix") else "off"),
        ]
    )
    return " ".join(parts)


# --- 0-token #deploys feed hook (wp-m2a.5, spec §3.1.2) -------------------------


def deploy_event_dedup_key(repo: Any, pr_number: Any, head_sha: str, event_kind: str) -> str:
    """Idempotency key for one deploy event: ``(repo, pr_number, head_sha, kind)``.

    Used both for the per-binding emitted-key list (primary, persistent) and
    the channels ``dedup_key`` tail-window dedup (secondary).
    """
    sha = str(head_sha or "").strip() or _NO_SHA_MARKER
    return f"{repo}#{pr_number}:{sha}:{event_kind}"


def _pr_feed_label(repo: Any, pr_number: Any, url: str, title: str) -> str:
    """One-line PR label for feed bodies: ``owner/repo#N — title`` (or the URL)."""
    text = str(title or "").strip()[:160]
    if text:
        return f"{repo}#{pr_number} — {text}"
    return f"{repo}#{pr_number} ({url})"


def _default_deploy_event_sink(event: dict[str, Any]) -> None:
    """Best-effort default ``#deploys`` sink (wp-m2a.5). Never raises.

    Lazily imports ``channels_routes`` so pr_monitor's import surface stays
    stdlib-only, and swallows every failure: a missing or broken channels
    layer must never disturb PR polling.
    """
    try:
        import channels_routes as _channels_routes

        _channels_routes.emit_deploy_channel_event(event)
    except Exception:
        pass


# --- monitor ------------------------------------------------------------------


class PRMonitor:
    """Thread-safe persistent store of thread -> PR bindings with a poll loop."""

    def __init__(
        self,
        store_path: pathlib.Path | str | None = None,
        *,
        gh_runner: GhRunner | None = None,
        wake_fn: WakeFn | None = None,
        on_event: OnEventFn | None = None,
        on_deploy_event: OnDeployEventFn | None = None,
        tick_sec: float = DEFAULT_TICK_SEC,
    ):
        self.store_path = pathlib.Path(store_path) if store_path else default_pr_bindings_path()
        self._gh_runner = gh_runner or _default_gh_runner
        self._wake_fn = wake_fn
        self._on_event = on_event
        # wp-m2a.5: ``#deploys`` feed sink. When None the built-in best-effort
        # channels emitter is used, so server.py needs no wiring change.
        self._on_deploy_event = on_deploy_event
        self._tick_sec = max(0.05, float(tick_sec))
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._bindings: dict[str, dict[str, Any]] | None = None

    # --- persistence ----------------------------------------------------------

    def _load_store(self) -> dict[str, dict[str, Any]]:
        if not self.store_path.is_file():
            return {}
        try:
            raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if isinstance(raw, dict) and isinstance(raw.get("bindings"), dict):
            return {k: v for k, v in raw["bindings"].items() if isinstance(v, dict)}
        if isinstance(raw, dict):
            return {k: v for k, v in raw.items() if isinstance(v, dict)}
        return {}

    def _get_bindings(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            if self._bindings is None:
                self._bindings = self._load_store()
            return self._bindings

    def _save_store(self) -> None:
        with self._lock:
            _atomic_write_json(self.store_path, {"version": 1, "bindings": self._bindings or {}})

    # --- public store API -----------------------------------------------------

    def bind(self, thread_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Bind (or re-bind) ``thread_id`` to the PR described by ``payload``."""
        thread_id = validate_thread_id(thread_id)
        if not isinstance(payload, dict):
            raise ValueError("payload must be a dict")
        repo = validate_repo(payload.get("repo"))
        pr_number = validate_pr_number(payload.get("pr_number"))
        auto_fix = _validate_bool(payload.get("auto_fix"), "auto_fix", default=False)
        notify_on_green = _validate_bool(payload.get("notify_on_green"), "notify_on_green", default=False)
        poll_interval_sec = validate_poll_interval(payload.get("poll_interval_sec"))
        url = str(payload.get("url") or "").strip() or f"https://github.com/{repo}/pull/{pr_number}"
        now_iso = _utc_now_iso()

        with self._lock:
            bindings = self._get_bindings()
            existing = bindings.get(thread_id)
            same_pr = (
                isinstance(existing, dict)
                and existing.get("repo") == repo
                and existing.get("pr_number") == pr_number
            )
            if same_pr:
                # Same PR: keep cached CI state and dedup markers, refresh config.
                binding = dict(existing)
                binding.update(
                    {
                        "auto_fix": auto_fix,
                        "notify_on_green": notify_on_green,
                        "poll_interval_sec": poll_interval_sec,
                        "active": True,
                        "updated_at": now_iso,
                    }
                )
                # wp-m2a.5: backfill the #deploys feed keys for bindings stored
                # before the hook existed.
                binding.setdefault("review_decision", "")
                binding.setdefault("deploy_event_keys", [])
            else:
                # Different (or first) PR: fresh cache, no dedup markers.
                binding = {
                    "thread_id": thread_id,
                    "repo": repo,
                    "pr_number": pr_number,
                    "url": url,
                    "auto_fix": auto_fix,
                    "notify_on_green": notify_on_green,
                    "poll_interval_sec": poll_interval_sec,
                    "active": True,
                    "ci_state": "unknown",
                    "failing_checks": [],
                    "checks": [],
                    "head_sha": "",
                    "pr_state": "",
                    "pr_title": "",
                    "head_ref": "",
                    "is_draft": False,
                    "review_decision": "",
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "last_polled_at": None,
                    "last_error": None,
                    "last_wake_error": None,
                    "last_auto_fix_sha": None,
                    "last_green_notified_sha": None,
                    "deploy_event_keys": [],
                }
            bindings[thread_id] = binding
            self._save_store()
            return copy.deepcopy(binding)

    def get_binding(self, thread_id: str) -> dict[str, Any] | None:
        thread_id = validate_thread_id(thread_id)
        with self._lock:
            binding = self._get_bindings().get(thread_id)
            return copy.deepcopy(binding) if binding else None

    def list_bindings(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            values = list(self._get_bindings().values())
        if active_only:
            values = [v for v in values if v.get("active")]
        return [copy.deepcopy(v) for v in values]

    def unbind(self, thread_id: str) -> dict[str, Any]:
        thread_id = validate_thread_id(thread_id)
        with self._lock:
            bindings = self._get_bindings()
            binding = bindings.pop(thread_id, None)
            if binding is None:
                raise LookupError("no PR bound to session")
            self._save_store()
            return copy.deepcopy(binding)

    def transfer_binding(self, old_thread_id: str, new_thread_id: str) -> dict[str, Any] | None:
        """Move a binding to a successor thread id (fresh-shift rotation)."""
        old_thread_id = validate_thread_id(old_thread_id)
        new_thread_id = validate_thread_id(new_thread_id)
        now_iso = _utc_now_iso()
        with self._lock:
            bindings = self._get_bindings()
            binding = bindings.pop(old_thread_id, None)
            if binding is None:
                return None
            binding["thread_id"] = new_thread_id
            binding["updated_at"] = now_iso
            bindings[new_thread_id] = binding
            self._save_store()
            return copy.deepcopy(binding)

    # --- polling --------------------------------------------------------------

    def poll_binding(self, thread_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        """Poll one bound PR once and update its cached state (and wake logic)."""
        thread_id = validate_thread_id(thread_id)
        now_epoch = time.time() if now is None else float(now)

        with self._lock:
            snapshot = self._get_bindings().get(thread_id)
            if not snapshot:
                return None
            repo = snapshot.get("repo")
            pr_number = snapshot.get("pr_number")

        # Subprocess I/O strictly outside the lock.
        status = fetch_pr_status(repo, pr_number, gh_runner=self._gh_runner)

        wake_event = None
        deploy_events: list[dict[str, Any]] | None = None
        with self._lock:
            bindings = self._get_bindings()
            binding = bindings.get(thread_id)
            if not binding:
                return None
            if binding.get("repo") != repo or binding.get("pr_number") != pr_number:
                # Re-bound to a different PR while we were polling: drop result.
                return copy.deepcopy(binding)

            prev_ci_state = str(binding.get("ci_state") or "unknown")
            # wp-m2a.5: previous pr/review verdicts, captured before the overwrite
            # so #deploys feed events fire on real transitions only.
            prev_pr_state = str(binding.get("pr_state") or "").upper()
            prev_review_decision = str(binding.get("review_decision") or "").upper()
            if not status.get("ok"):
                binding["last_error"] = str(status.get("error") or "unknown error")
                binding["last_polled_at"] = now_epoch
                binding["updated_at"] = _utc_now_iso()
                self._save_store()
                return copy.deepcopy(binding)

            binding["last_error"] = None
            binding["last_polled_at"] = now_epoch
            binding["ci_state"] = status["ci_state"]
            binding["failing_checks"] = copy.deepcopy(status["failing_checks"])
            binding["checks"] = copy.deepcopy(status["checks"])
            binding["head_sha"] = status["head_sha"]
            binding["url"] = status["url"]
            binding["pr_state"] = status["pr_state"]
            binding["pr_title"] = status["pr_title"]
            binding["head_ref"] = status["head_ref"]
            binding["is_draft"] = status["is_draft"]
            binding["review_decision"] = status.get("review_decision") or ""
            binding["updated_at"] = _utc_now_iso()

            pr_state = str(status["pr_state"]).upper()
            if pr_state in ("MERGED", "CLOSED"):
                binding["active"] = False
            active = bool(binding.get("active"))
            head_sha = status["head_sha"]

            # wp-m2a.5: #deploys feed events are collected (and their dedup keys
            # set) under the lock, but delivered outside it -- the merge event
            # fires even though the binding just went inactive.
            deploy_events = self._collect_deploy_events(
                binding,
                prev_ci_state=prev_ci_state,
                prev_pr_state=prev_pr_state,
                prev_review_decision=prev_review_decision,
                pr_state=pr_state,
                head_sha=head_sha,
            )

            if active:
                wake_event = self._maybe_queue_wake(binding, prev_ci_state, head_sha)

            self._save_store()

        if wake_event:
            self._deliver_wake(thread_id, wake_event)
        if deploy_events:
            self._deliver_deploy_events(deploy_events)

        with self._lock:
            return copy.deepcopy(self._get_bindings().get(thread_id))

    def _maybe_queue_wake(
        self, binding: dict[str, Any], prev_ci_state: str, head_sha: str
    ) -> dict[str, Any] | None:
        """Decide whether this poll fires an auto_fix or all-green wake.

        Called under self._lock. Dedup markers are set here, before the wake is
        delivered, so a crash-looping wake_fn cannot wake more than once.
        """
        if not binding.get("active"):
            return None
        repo = binding.get("repo")
        pr_number = binding.get("pr_number")
        ci_state = str(binding.get("ci_state") or "unknown")
        url = str(binding.get("url") or f"https://github.com/{repo}/pull/{pr_number}")
        failing = list(binding.get("failing_checks") or [])

        if binding.get("auto_fix") and ci_state == "fail":
            if head_sha:
                if head_sha == binding.get("last_auto_fix_sha"):
                    return None
                binding["last_auto_fix_sha"] = head_sha
            else:
                if prev_ci_state == "fail" or binding.get("last_auto_fix_sha") == _NO_SHA_MARKER:
                    return None
                binding["last_auto_fix_sha"] = _NO_SHA_MARKER
            return {
                "event": "pr_ci_failed",
                "message": (
                    "[PR CI Failed - auto_fix]\n"
                    f"PR: {repo}#{pr_number} ({url})\n"
                    f"Head SHA: {head_sha or 'unknown'}\n"
                    f"Failing checks: {', '.join(failing) or 'unknown'}\n"
                    "\n"
                    "CI checks failed on this PR. Inspect the failing checks, push a fix "
                    "to the PR branch, and verify CI turns green."
                ),
                "repo": repo,
                "pr_number": pr_number,
                "url": url,
                "ci_state": ci_state,
                "head_sha": head_sha,
                "failing_checks": failing,
            }

        if binding.get("notify_on_green") and ci_state == "pass" and prev_ci_state != "pass":
            if head_sha:
                if head_sha == binding.get("last_green_notified_sha"):
                    return None
                binding["last_green_notified_sha"] = head_sha
            else:
                if binding.get("last_green_notified_sha") == _NO_SHA_MARKER:
                    return None
                binding["last_green_notified_sha"] = _NO_SHA_MARKER
            return {
                "event": "pr_ci_passed",
                "message": (
                    "[PR CI Passed]\n"
                    f"PR: {repo}#{pr_number} ({url})\n"
                    f"Head SHA: {head_sha or 'unknown'}\n"
                    "All CI checks are green."
                ),
                "repo": repo,
                "pr_number": pr_number,
                "url": url,
                "ci_state": ci_state,
                "head_sha": head_sha,
                "failing_checks": [],
            }

        return None

    def _collect_deploy_events(
        self,
        binding: dict[str, Any],
        *,
        prev_ci_state: str,
        prev_pr_state: str,
        prev_review_decision: str,
        pr_state: str,
        head_sha: str,
    ) -> list[dict[str, Any]]:
        """Build the 0-token ``#deploys`` feed events for this poll (wp-m2a.5).

        Called under self._lock. At most one event per transition kind:

        * ``pr_merged`` -- the PR turned MERGED (terminal: suppresses CI/review
          lines on the same poll, so a merge fires exactly one event);
        * ``ci_pass`` / ``ci_fail`` -- the CI verdict changed to a terminal
          pass/fail state;
        * ``review_approved`` / ``review_changes_requested`` -- the review
          verdict transitioned to APPROVED / CHANGES_REQUESTED.

        Idempotent per ``(repo, pr_number, head_sha, event_kind)``: emitted
        keys are recorded on the binding (primary, persistent) and the payload
        also carries a channels ``dedup_key`` (secondary tail-window dedup).
        Dedup markers are set here, before delivery, exactly like the wake
        markers, so a crashing sink cannot re-fire the same event.
        """
        repo = binding.get("repo")
        pr_number = binding.get("pr_number")
        url = str(binding.get("url") or f"https://github.com/{repo}/pull/{pr_number}")
        title = str(binding.get("pr_title") or "").strip()
        ci_state = str(binding.get("ci_state") or "unknown")
        review = str(binding.get("review_decision") or "").strip().upper()
        failing = list(binding.get("failing_checks") or [])
        label = _pr_feed_label(repo, pr_number, url, title)

        emitted = binding.get("deploy_event_keys")
        if not isinstance(emitted, list):
            emitted = []
            binding["deploy_event_keys"] = emitted

        candidates: list[tuple[str, str]] = []
        if pr_state == "MERGED" and prev_pr_state != "MERGED":
            candidates.append(("pr_merged", f"🚀 Merged — {label}"))
        else:
            if ci_state in ("pass", "fail") and prev_ci_state != ci_state:
                if ci_state == "pass":
                    candidates.append(("ci_pass", f"✅ CI green — {label}"))
                else:
                    line = f"❌ CI red — {label}"
                    if failing:
                        line += f" (failing: {', '.join(failing[:5])})"
                    candidates.append(("ci_fail", line))
            if review in ("APPROVED", "CHANGES_REQUESTED") and review != prev_review_decision:
                if review == "APPROVED":
                    candidates.append(("review_approved", f"👍 Review approved — {label}"))
                else:
                    candidates.append(("review_changes_requested", f"🔴 Review changes requested — {label}"))

        events: list[dict[str, Any]] = []
        for event_kind, body in candidates:
            key = deploy_event_dedup_key(repo, pr_number, head_sha, event_kind)
            if key in emitted:
                continue
            emitted.append(key)
            events.append(
                {
                    "event_kind": event_kind,
                    "repo": repo,
                    "pr_number": pr_number,
                    "url": url,
                    "pr_title": title,
                    "pr_state": pr_state,
                    "ci_state": ci_state,
                    "review_decision": review,
                    "head_sha": head_sha,
                    "failing_checks": failing,
                    "body": body,
                    "dedup_key": key,
                }
            )
        if len(emitted) > MAX_DEPLOY_EVENT_KEYS:
            del emitted[:-MAX_DEPLOY_EVENT_KEYS]
        return events

    def _deliver_deploy_events(self, events: list[dict[str, Any]]) -> None:
        """Deliver queued ``#deploys`` events outside the lock; never raises.

        The sink is the configured ``on_deploy_event`` callback, or the built-in
        best-effort channels emitter when none is configured (wp-m2a.5).
        """
        for event in events:
            try:
                if self._on_deploy_event is not None:
                    self._on_deploy_event(event)
                else:
                    _default_deploy_event_sink(event)
            except Exception:
                pass

    def _deliver_wake(self, thread_id: str, wake_event: dict[str, Any]) -> None:
        """Deliver a queued wake outside the lock; never raises.

        The optional ``_wake_fn`` is best-effort: when it raises (or when none is
        configured) the failure is recorded and ``_on_event`` still fires, so an
        event subscriber keeps its view of the binding current.
        """
        meta = {
            "event": wake_event["event"],
            "repo": wake_event["repo"],
            "pr_number": wake_event["pr_number"],
            "url": wake_event.get("url"),
            "ci_state": wake_event["ci_state"],
            "head_sha": wake_event["head_sha"],
            "failing_checks": wake_event["failing_checks"],
        }
        if self._wake_fn is not None:
            try:
                self._wake_fn(thread_id, wake_event["message"], meta)
            except Exception as exc:
                try:
                    with self._lock:
                        bindings = self._get_bindings()
                        binding = bindings.get(thread_id)
                        if binding:
                            binding["last_wake_error"] = str(exc)[:300]
                            self._save_store()
                except Exception:
                    pass
        if self._on_event:
            try:
                self._on_event(
                    wake_event["event"],
                    {
                        "thread_id": thread_id,
                        "repo": wake_event["repo"],
                        "pr_number": wake_event["pr_number"],
                        "ci_state": wake_event["ci_state"],
                        "head_sha": wake_event["head_sha"],
                    },
                )
            except Exception:
                pass

    def poll_due(self, *, now: float | None = None, force: bool = False) -> list[dict[str, Any]]:
        """Poll every active binding whose interval elapsed (or all when forced)."""
        now_epoch = time.time() if now is None else float(now)
        with self._lock:
            due_ids: list[str] = []
            for tid, binding in self._get_bindings().items():
                if not isinstance(binding, dict) or not binding.get("active"):
                    continue
                if force:
                    due_ids.append(tid)
                    continue
                last = binding.get("last_polled_at")
                if last is None:
                    due_ids.append(tid)
                    continue
                try:
                    elapsed = now_epoch - float(last)
                except (TypeError, ValueError):
                    due_ids.append(tid)
                    continue
                interval = binding.get("poll_interval_sec")
                try:
                    interval = float(interval)
                except (TypeError, ValueError):
                    interval = float(DEFAULT_POLL_INTERVAL_SEC)
                if elapsed >= interval:
                    due_ids.append(tid)

        results: list[dict[str, Any]] = []
        for tid in due_ids:
            try:
                updated = self.poll_binding(tid, now=now_epoch)
            except Exception:
                continue
            if updated is not None:
                results.append(updated)
        return results

    # --- background thread ------------------------------------------------------

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(target=self._loop, name="wolfeden-pr-monitor", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=max(0.0, float(timeout)))

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_due()
            except Exception:
                pass
            self._stop_event.wait(self._tick_sec)

    # --- summaries ----------------------------------------------------------------

    def format_pr_summary(self, binding: dict[str, Any] | None) -> str:
        """Compact one-line summary for headers and session-start context."""
        return format_pr_summary(binding)


__all__ = [
    "DEFAULT_PR_BINDINGS_PATH",
    "DEFAULT_POLL_INTERVAL_SEC",
    "MIN_POLL_INTERVAL_SEC",
    "MAX_POLL_INTERVAL_SEC",
    "DEFAULT_TICK_SEC",
    "MAX_CHECKS_STORED",
    "VALID_REPO_RE",
    "PRMonitor",
    "default_pr_bindings_path",
    "fetch_pr_status",
    "format_pr_summary",
    "validate_repo",
    "validate_pr_number",
    "validate_thread_id",
    "validate_poll_interval",
]
