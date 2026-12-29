"""HTTP route layer for the Agent Profile page (wp-3s5).

Serves the read-only identity + telemetry endpoint behind the ``#agent=<handle>``
hash route::

    GET /api/agents/<handle>/profile     (primary shape)
    GET /api/alphas/<handle>/profile     (alias — identical handler)

Optional query parameters disambiguate thread-scoped identifiers:

* ``?thread_id=<session id>`` — resolve through the session list (id or alias).
* ``?name=<display name>``    — resolve through roster names / session titles.

Both shapes are pure reads: like ``GET /api/alphas`` they need no credentials
and are served in demo mode too (demo simply has no runs on disk, so the
telemetry answers its graceful zero/null state).

Telemetry comes from real run history only — a bounded newest-first scan of
``*.meta.json`` files across every runs directory (never ``.events.jsonl``),
attributed to the agent by session/parent thread ids, ``sender`` and a
conservative word-boundary match on the run ``label``. The scan is capped at
``_MAX_META_SCAN`` files so a huge runs tree stays a cheap request.

Secret safety: the response is built exclusively from whitelisted identity
fields (handle, name, role, tier, pronouns, persona/bio, traits, pack,
project, model, avatar flags, emoji) and whitelisted telemetry numbers. No API
key, token, bearer credential, avatar image prompt or filesystem path is ever
read into or copied out of the payload.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import statistics
import urllib.parse

import avatar_pipeline as _ap
import scaling_telemetry as _st

__all__ = ["handle_get_agent_profile"]

#: Safe charset for a handle path segment (lowercased, ``@`` stripped first).
_SAFE_HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_HUMAN_HANDLE = _ap.HUMAN_AVATAR_HANDLE  # "human"

#: Bounded-scan caps for the runs telemetry.
_MAX_META_SCAN = 400  # newest-first *.meta.json files parsed per request
_MAX_RECENT_RUNS = 10
_BIO_MAX_CHARS = 8000

#: Best-effort Bead id inside a run label ("wp-3s5", "wp-06a.23", "brg_6f28...").
_BEAD_ID_RE = re.compile(r"\b([a-z][a-z0-9]{1,7}[-_][0-9a-z]+(?:\.[0-9]+)?)\b", re.IGNORECASE)

#: Extra local-inference markers on top of ``scaling_telemetry.is_basalt_record``.
_LOCAL_MODEL_MARKERS = (
    "vllm",
    "ollama",
    "localhost",
    "127.0.0.1",
    "lm studio",
    "lmstudio",
    "local-basalt",
    "basalt/",
    "basalt:",
)

_REVIEW_ROLES = ("reviewer", "review")


# ---------------------------------------------------------------------------
# Shape checks and shared helpers (same conventions as avatar_routes.py)
# ---------------------------------------------------------------------------


def _q1(query, key: str, default: str = "") -> str:
    """First value of *key* in a ``parse_qs`` dict, else *default*."""
    values = (query or {}).get(key) or []
    return str(values[0]) if values else default


def _seg(parts, index: int) -> str:
    """Percent-decoded segment *index* of the raw path parts (never raises)."""
    try:
        return urllib.parse.unquote(str(parts[index]))
    except IndexError:
        return ""


def _is_profile_shape(parts) -> bool:
    """True for ``api/<agents|alphas>/<handle>/profile`` (len 4, tail segment)."""
    return (
        len(parts) == 4
        and str(parts[0]) == "api"
        and str(parts[1]) in ("agents", "alphas")
        and str(parts[3]) == "profile"
    )


def _bare_thread_id(tid) -> str:
    """``harness:run123`` -> ``run123``; anything else is returned trimmed."""
    tid = str(tid or "").strip()
    if ":" in tid:
        tid = tid.split(":", 1)[1].strip()
    return tid


def _num(mapping, *keys):
    """First present float value among *keys* of *mapping*, else ``None``."""
    for key in keys:
        val = _st._opt_float(mapping.get(key))
        if val is not None:
            return val
    return None


def _pct(numerator: float, denominator: float):
    """Percentage rounded to one decimal, ``None`` when nothing to divide by."""
    if denominator is None or denominator <= 0:
        return None
    return round((numerator / denominator) * 100.0, 1)


def _round_opt(val, digits: int):
    return None if val is None else round(float(val), digits)


# ---------------------------------------------------------------------------
# Identity resolution: roster Alpha -> sessions -> thread/name query -> human
# ---------------------------------------------------------------------------


def _resolve_alphas(srv) -> list:
    """The live Alpha roster, or ``[]`` when it cannot be read (honours a
    test-monkeypatched ``srv._council``)."""
    council = getattr(srv, "_council", None)
    if council is None:
        try:
            import council as council  # noqa: PLC0415 - standalone fallback
        except ImportError:
            return []
    try:
        return [rec for rec in council.list_alphas() if isinstance(rec, dict)]
    except Exception:
        return []


def _sessions_list(srv) -> list:
    """Read-only session snapshots, or ``[]`` when unavailable."""
    fn = getattr(srv, "_list_sessions_readonly", None)
    if callable(fn):
        try:
            recs = fn()
            if isinstance(recs, list):
                return [rec for rec in recs if isinstance(rec, dict)]
        except Exception:
            pass
    return []


def _roster_find(alphas: list, needle: str):
    """Roster record whose handle (then display name) equals *needle*."""
    if not needle:
        return None
    needle = needle.strip().lower().lstrip("@")
    if not needle:
        return None
    for alpha in alphas:
        if str(alpha.get("handle") or "").strip().lower() == needle:
            return alpha
    for alpha in alphas:
        if str(alpha.get("name") or "").strip().lower() == needle:
            return alpha
    return None


def _token_in_text(text: str, token: str) -> bool:
    """Word-boundary, case-insensitive match of *token* inside *text*."""
    if not text or not token or len(token) < 2:
        return False
    try:
        return re.search(r"\b" + re.escape(token) + r"\b", text, re.IGNORECASE) is not None
    except re.error:
        return False


def _leading_title_tokens(display_title: str) -> set:
    """Conservative name tokens from a display title's leading segment.

    Titles look like ``Spruce · wp-3s5 agent profile page`` or ``Sara (Beta)``;
    only words before the first separator that are at least three characters
    long become match tokens, so task words never attribute an unrelated run.
    """
    head = re.split(r"[·—(|:]", str(display_title or ""), maxsplit=1)[0]
    tokens = set()
    for word in re.split(r"[^A-Za-z0-9]+", head):
        word = word.strip().lower()
        if len(word) >= 3:
            tokens.add(word)
    return tokens


def _find_session_by_thread(sessions: list, thread_id: str):
    """Session whose ``id`` or ``alias_ids`` contains *thread_id*."""
    if not thread_id:
        return None
    want = str(thread_id).strip()
    want_bare = _bare_thread_id(want)
    for sess in sessions:
        sid = str(sess.get("id") or "").strip()
        if sid and (sid == want or sid == want_bare or _bare_thread_id(sid) == want_bare):
            return sess
        for alias in sess.get("alias_ids") or ():
            alias = str(alias or "").strip()
            if alias and (alias == want or _bare_thread_id(alias) == want_bare):
                return sess
    return None


def _find_session_for_agent(sessions: list, handle: str, name: str, alphas: list):
    """Best session belonging to *handle*/*name*: alpha_handle first, then a
    leading-title-token match on display_title/label."""
    if not handle and not name:
        return None
    alpha = _roster_find(alphas, handle or name)
    name_tokens = set()
    if alpha:
        name_tokens |= _leading_title_tokens(str(alpha.get("name") or ""))
    if name:
        name_tokens |= _leading_title_tokens(name)
    fallback = None
    for sess in sessions:
        if handle and str(sess.get("alpha_handle") or "").strip().lower() == handle:
            return sess
        title = "%s %s" % (sess.get("display_title") or "", sess.get("label") or "")
        if handle and _token_in_text(title, handle):
            return sess
        if fallback is None and name_tokens:
            title_tokens = _leading_title_tokens(str(sess.get("display_title") or ""))
            if name_tokens & title_tokens:
                fallback = sess
    return fallback


def _resolve_identity(srv, *, handle: str, thread_id: str, name: str):
    """Resolve the profile subject. Returns an identity dict, or ``None`` when
    nothing (roster, session, thread or name) matches — the caller 404s."""
    alphas = _resolve_alphas(srv)
    sessions = _sessions_list(srv)

    sess = _find_session_by_thread(sessions, thread_id)
    alpha = _roster_find(alphas, handle)
    if sess is None:
        sess = _find_session_for_agent(sessions, handle, name, alphas)
    if sess is None and alpha is None and not handle and not name and not thread_id:
        return None
    if alpha is None and sess is None:
        if handle == _HUMAN_HANDLE:
            # The Human owner always has a profile (avatar + emoji + runs they
            # launched), even when the roster has no "human" record.
            alpha = {"handle": _HUMAN_HANDLE, "name": "You"}
        else:
            return None

    # When the path handle lost to a thread/name resolution, adopt the resolved
    # identity's handle so telemetry keys off the canonical subject.
    if not handle:
        handle = str((alpha or {}).get("handle") or sess.get("alpha_handle") or "").strip().lower()
    display_title = str((sess or {}).get("display_title") or "")
    label = str((sess or {}).get("label") or "")
    alpha_name = str((alpha or {}).get("name") or "").strip()
    resolved_name = alpha_name or display_title or label or (handle.capitalize() if handle else "")
    if handle == _HUMAN_HANDLE and not alpha_name:
        resolved_name = "You"

    thread_ids = set()
    if sess is not None:
        sid = str(sess.get("id") or "").strip()
        if sid:
            thread_ids.add(sid)
        for alias in sess.get("alias_ids") or ():
            alias = str(alias or "").strip()
            if alias:
                thread_ids.add(alias)
    run_id = str((sess or {}).get("run_id") or "").strip()
    if run_id:
        thread_ids.add("harness:" + run_id)

    name_tokens = set()
    if alpha_name:
        name_tokens |= _leading_title_tokens(alpha_name)
    if display_title:
        name_tokens |= _leading_title_tokens(display_title)
    if name:
        name_tokens |= _leading_title_tokens(name)

    role = str((sess or {}).get("role") or "").strip().lower()
    if not role:
        role = "human" if handle == _HUMAN_HANDLE else ("alpha" if alpha else "")
    tier = str((sess or {}).get("tier") or "").strip()

    identity = {
        "handle": handle,
        "name": resolved_name,
        "role": role,
        "tier": tier,
        "session": sess,
        "alpha": alpha,
        "thread_ids": sorted(thread_ids),
        "name_tokens": sorted(name_tokens),
    }
    return identity


# ---------------------------------------------------------------------------
# Identity payload assembly (whitelisted fields only — never secrets)
# ---------------------------------------------------------------------------


def _projects_state(srv) -> dict:
    mod = getattr(srv, "_projects", None)
    loader = getattr(mod, "load_projects_state", None)
    if callable(loader):
        try:
            state = loader()
            if isinstance(state, dict):
                return state
        except Exception:
            pass
    return {}


def _find_project(srv, identity: dict):
    """Project the agent leads or belongs to: by id, lead handle or lead thread."""
    state = _projects_state(srv)
    projects = [p for p in (state.get("projects") or []) if isinstance(p, dict)]
    if not projects:
        return None
    sess = identity.get("session") or {}
    project_id = str(sess.get("project_id") or "").strip()
    handle = identity.get("handle") or ""
    thread_ids = set(identity.get("thread_ids") or ())
    for proj in projects:
        if project_id and str(proj.get("id") or "").strip() == project_id:
            return proj
    for proj in projects:
        if handle and str(proj.get("lead_alpha_handle") or "").strip().lower() == handle:
            return proj
        lead_tid = str(proj.get("lead_thread_id") or "").strip()
        if lead_tid and (lead_tid in thread_ids or _bare_thread_id(lead_tid) in {_bare_thread_id(t) for t in thread_ids}):
            return proj
    return None


def _pack_name(proj, pack_id: str) -> str:
    """Display name of *pack_id* inside *proj* ("" when unknown)."""
    if not proj or not pack_id:
        return ""
    for pack in proj.get("packs") or []:
        if not isinstance(pack, dict):
            continue
        if str(pack.get("id") or "").strip() == pack_id:
            return str(pack.get("name") or pack.get("label") or pack_id).strip()
    return ""


def _build_identity_payload(srv, identity: dict) -> dict:
    """Whitelisted identity dict for the response. Never reads credentials."""
    alpha = identity.get("alpha") or {}
    sess = identity.get("session") or {}
    handle = identity.get("handle") or ""

    persona_prompt = str(alpha.get("persona_prompt") or "").strip()[:_BIO_MAX_CHARS]
    traits_raw = alpha.get("traits")
    if isinstance(traits_raw, list):
        traits = [str(t).strip() for t in traits_raw if str(t).strip()][:12]
    elif isinstance(traits_raw, str) and traits_raw.strip():
        traits = [part.strip() for part in traits_raw.split(",") if part.strip()][:12]
    else:
        traits = []

    model = str(
        alpha.get("model")
        or sess.get("resolved_model")
        or sess.get("actual_model")
        or sess.get("model")
        or ""
    ).strip()

    proj = _find_project(srv, identity)
    project_id = str(sess.get("project_id") or "").strip()
    if not project_id and proj is not None:
        project_id = str(proj.get("id") or "").strip()
    project_name = str((proj or {}).get("name") or "").strip()
    pack_id = str(sess.get("pack_id") or alpha.get("pack_id") or "").strip()
    pack = _pack_name(proj, pack_id)

    has_avatar = False
    if handle:
        try:
            has_avatar = bool(_ap.avatar_exists(handle))
        except Exception:
            has_avatar = False

    return {
        "handle": handle,
        "name": identity.get("name") or handle.capitalize(),
        "role": identity.get("role") or "",
        "tier": identity.get("tier") or "",
        "pronouns": str(alpha.get("pronouns") or alpha.get("gender") or "").strip(),
        "bio": persona_prompt,
        "persona_prompt": persona_prompt,
        "traits": traits,
        "pack": pack,
        "project_id": project_id,
        "project_name": project_name,
        "model": model,
        "thread_id": str(sess.get("id") or "").strip(),
        "avatar_url": ("/api/alphas/%s/avatar" % urllib.parse.quote(handle)) if handle else "",
        "has_avatar": has_avatar,
        "emoji": str(alpha.get("emoji") or "").strip(),
    }


# ---------------------------------------------------------------------------
# Bounded runs scan and per-run fact extraction
# ---------------------------------------------------------------------------


def _runs_dirs(srv) -> list:
    """Every runs directory the server knows about (worktree dirs included)."""
    fn = getattr(srv, "_all_runs_dirs", None)
    if callable(fn):
        try:
            dirs = list(fn())
            if dirs:
                return [pathlib.Path(d) for d in dirs if d]
        except Exception:
            pass
    run_dir = getattr(srv, "RUNS_DIR", None)
    return [pathlib.Path(run_dir)] if run_dir else []


def _bounded_meta_scan(runs_dirs: list) -> list:
    """Newest-first ``*.meta.json`` parse results, capped at ``_MAX_META_SCAN``.

    Never touches ``.events.jsonl``; malformed or unreadable files are skipped.
    """
    entries = []
    for raw_dir in runs_dirs:
        rdir = pathlib.Path(raw_dir)
        if not rdir.is_dir():
            continue
        try:
            with os.scandir(rdir) as it:
                for entry in it:
                    if not entry.name.endswith(".meta.json"):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    entries.append((st.st_mtime, entry.path, entry.name[: -len(".meta.json")]))
        except OSError:
            continue
    entries.sort(key=lambda item: item[0], reverse=True)
    scanned = []
    for mtime, path, stem in entries[:_MAX_META_SCAN]:
        try:
            raw_text = pathlib.Path(path).read_text(encoding="utf-8", errors="replace")
            meta = json.loads(raw_text)
        except (OSError, ValueError):
            continue
        if isinstance(meta, dict):
            scanned.append({"mtime": mtime, "stem": stem, "meta": meta})
    return scanned


def _run_belongs(meta: dict, identity: dict) -> bool:
    """True when *meta* is this agent's run: thread attribution first, then
    sender, then a conservative word-boundary label match."""
    thread_ids = set(identity.get("thread_ids") or ())
    if thread_ids:
        wanted = set()
        for tid in thread_ids:
            bare = _bare_thread_id(tid)
            if bare:
                wanted.add(bare)
            wanted.add(tid)
        run_id = str(meta.get("run_id") or "").strip()
        session_id = str(meta.get("session_id") or "").strip()
        parent_id = str(meta.get("parent_session_id") or "").strip()
        if run_id in wanted:
            return True
        if session_id and session_id in wanted:
            return True
        if parent_id and parent_id in wanted:
            return True
    handle = identity.get("handle") or ""
    sender = str(meta.get("sender") or "").strip().lower().lstrip("@")
    if sender:
        if handle == _HUMAN_HANDLE and sender in ("user", "human"):
            return True
        if handle and sender == handle:
            return True
        if len(sender) >= 3 and sender in set(identity.get("name_tokens") or ()):
            return True
    label = str(meta.get("label") or "").strip()
    if label and handle != _HUMAN_HANDLE:
        if handle and _token_in_text(label, handle):
            return True
        for token in identity.get("name_tokens") or ():
            if len(token) >= 3 and _token_in_text(label, token):
                return True
    return False


def _run_facts(meta: dict, mtime: float) -> dict:
    """Normalised telemetry facts for one attributed run (all optional-safe)."""
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    # Some writers nest the Claude result usage one level deeper
    # (``usage.usage``); ``scaling_telemetry._classify_run_outcome`` mirrors it.
    nested_usage = usage.get("usage") if isinstance(usage.get("usage"), dict) else {}
    cost = _num(usage, "total_cost_usd")
    if cost is None:
        cost = _num(nested_usage, "total_cost_usd")
    if cost is None:
        cost = _num(meta, "total_cost_usd")

    def _int(keys):
        for key in keys:
            val = _st._opt_int(usage.get(key))
            if val is None:
                val = _st._opt_int(nested_usage.get(key))
            if val is None:
                val = _st._opt_int(meta.get(key))
            if val is not None:
                return val
        return None

    input_tokens = _int(("input_tokens",))
    cache_create = _int(("cache_creation_input_tokens",))
    cache_read = _int(("cache_read_input_tokens",))
    output_tokens = _int(("output_tokens",))
    token_values = [v for v in (input_tokens, cache_create, cache_read, output_tokens) if v is not None]
    tokens = sum(token_values) if token_values else None

    started_raw = str(meta.get("started_at") or meta.get("created_at") or "").strip()
    start_dt = _st.parse_iso_utc(started_raw)
    duration = _st._opt_float(meta.get("duration_s"))
    if start_dt is None:
        try:
            start_dt = datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc)
        except (OSError, OverflowError, ValueError):
            start_dt = None
    if duration is None and start_dt is not None:
        end_dt = _st.parse_iso_utc(str(meta.get("finished_at") or meta.get("updated_at") or "").strip())
        if end_dt is not None:
            duration = max(0.0, (end_dt - start_dt).total_seconds())

    status = str(meta.get("status") or "").strip().lower()
    role = str(meta.get("role") or "").strip().lower()
    model = str(
        meta.get("resolved_model") or meta.get("actual_model") or meta.get("model") or ""
    ).strip()
    label = str(meta.get("label") or "").strip()
    local = bool(_st.is_basalt_record(meta))
    if not local:
        blob = " ".join(
            str(meta.get(key) or "")
            for key in ("model", "resolved_model", "actual_model", "model_alias", "model_label")
        ).lower()
        local = any(marker in blob for marker in _LOCAL_MODEL_MARKERS)

    hit_max_turns = bool(
        meta.get("hit_max_turns")
        or str(usage.get("subtype") or "").strip().lower() == "error_max_turns"
    )
    bead_match = _BEAD_ID_RE.search(label)
    return {
        "run_id": str(meta.get("run_id") or "").strip(),
        "label": label,
        "status": status,
        "model": model,
        "started_at": started_raw,
        "start_ts": start_dt.timestamp() if start_dt is not None else float(mtime),
        "duration_s": duration,
        "cost_usd": cost,
        "tokens": tokens,
        "cache_read": cache_read or 0,
        "cache_create": cache_create or 0,
        "input_tokens": input_tokens or 0,
        "local": local,
        "done": (status in _st._DONE_STATUSES) and not hit_max_turns,
        "blocked": status in _st._BLOCKED_STATUSES,
        "review": role in _REVIEW_ROLES,
        "bead_id": bead_match.group(1) if bead_match else "",
    }


def _scan_agent_runs(srv, identity: dict) -> list:
    """Attributed runs as normalised facts, newest first."""
    facts = []
    for entry in _bounded_meta_scan(_runs_dirs(srv)):
        meta = entry["meta"]
        if not _run_belongs(meta, identity):
            continue
        try:
            facts.append(_run_facts(meta, entry["mtime"]))
        except Exception:
            continue
    facts.sort(key=lambda fact: fact["start_ts"], reverse=True)
    return facts


# ---------------------------------------------------------------------------
# Telemetry aggregation
# ---------------------------------------------------------------------------


def _build_telemetry(runs: list) -> dict:
    """Efficacy / efficiency / speed blocks over the attributed runs.

    Every rate is ``None`` when its denominator is zero (graceful null state),
    never ``0.0`` for "no data". Cache hit rate is the share of prompt tokens
    served from cache: ``cache_read / (cache_read + cache_create + input)``.
    A run counts as local when ``is_basalt_record`` or a local-model marker
    matches; every other run counts as cloud.
    """
    total = len(runs)
    completed = sum(1 for run in runs if run["done"])
    reviewers = [run for run in runs if run["review"]]
    approvals = sum(1 for run in reviewers if run["done"])
    blocked = sum(1 for run in runs if run["blocked"])

    costs = [run["cost_usd"] for run in runs if run["cost_usd"] is not None]
    local_runs = sum(1 for run in runs if run["local"])
    cloud_runs = total - local_runs
    token_runs = [run for run in runs if run["tokens"]]
    prompt_tokens = sum(
        run["cache_read"] + run["cache_create"] + run["input_tokens"] for run in runs if run["tokens"]
    )
    cache_read_tokens = sum(run["cache_read"] for run in runs if run["tokens"])

    durations = [run["duration_s"] for run in runs if run["duration_s"] is not None and run["duration_s"] >= 0]
    tok_per_s = [
        run["tokens"] / run["duration_s"]
        for run in runs
        if run["tokens"] and run["duration_s"] and run["duration_s"] > 0
    ]

    return {
        "efficacy": {
            "total_runs": total,
            "completed_runs": completed,
            "completion_rate_pct": _pct(completed, total),
            "review_approvals": approvals,
            "review_total": len(reviewers),
            "review_approval_rate_pct": _pct(approvals, len(reviewers)),
            "blocked_runs": blocked,
            "blocked_rate_pct": _pct(blocked, total),
        },
        "efficiency": {
            "avg_cost_usd": _round_opt(sum(costs) / len(costs) if costs else None, 4),
            "total_cost_usd": _round_opt(sum(costs) if costs else None, 4),
            "local_runs": local_runs,
            "cloud_runs": cloud_runs,
            "local_ratio_pct": _pct(local_runs, total),
            "avg_tokens_per_run": _round_opt(sum(run["tokens"] for run in token_runs) / len(token_runs) if token_runs else None, 1),
            "cache_hit_rate_pct": _pct(cache_read_tokens, prompt_tokens),
        },
        "speed": {
            "median_duration_s": _round_opt(statistics.median(durations) if durations else None, 1),
            "avg_duration_s": _round_opt(sum(durations) / len(durations) if durations else None, 1),
            "avg_tok_s": _round_opt(sum(tok_per_s) / len(tok_per_s) if tok_per_s else None, 2),
        },
    }


def _build_recent_runs(runs: list) -> list:
    """Up to ``_MAX_RECENT_RUNS`` newest attributed runs (whitelisted fields)."""
    recent = []
    for run in runs[:_MAX_RECENT_RUNS]:
        recent.append({
            "run_id": run["run_id"],
            "label": run["label"][:300],
            "status": run["status"],
            "model": run["model"],
            "duration_s": _round_opt(run["duration_s"], 1),
            "cost_usd": _round_opt(run["cost_usd"], 4),
            "started_at": run["started_at"],
            "bead_id": run["bead_id"],
        })
    return recent


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------


def handle_get_agent_profile(handler, path: str, parts: list, query, *, srv=None) -> bool:
    """Serve ``GET /api/agents/<handle>/profile`` (and the ``/api/alphas`` alias).

    Read-only: no credentials, served in demo mode, graceful zero/null
    telemetry when the agent has no run history yet. ``False`` so ``server.py``
    can fall through when the path shape did not match.
    """
    if not _is_profile_shape(parts):
        return False

    raw_handle = _seg(parts, 2).strip().lower().lstrip("@")
    thread_id = _q1(query, "thread_id").strip()
    name_query = _q1(query, "name").strip()
    if raw_handle and not _SAFE_HANDLE_RE.match(raw_handle):
        handler._json(400, {"ok": False, "error": "invalid agent handle", "code": "invalid_handle"})
        return True
    if not raw_handle and not thread_id and not name_query:
        handler._json(400, {"ok": False, "error": "agent handle required", "code": "invalid_handle"})
        return True

    identity = _resolve_identity(srv, handle=raw_handle, thread_id=thread_id, name=name_query)
    if identity is None:
        handler._json(404, {
            "ok": False,
            "error": "no agent found for @%s" % (raw_handle or name_query or thread_id),
            "code": "agent_not_found",
        })
        return True

    runs = _scan_agent_runs(srv, identity)
    handler._json(200, {
        "ok": True,
        "handle": identity.get("handle") or raw_handle,
        "identity": _build_identity_payload(srv, identity),
        "telemetry": _build_telemetry(runs),
        "recent_runs": _build_recent_runs(runs),
    })
    return True