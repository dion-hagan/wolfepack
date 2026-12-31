"""Async job handlers for Alpha portrait (PFP) generation and backfill (wp-4y0.76).

Moves the long-running portrait work off the HTTP request thread onto the Core
SQLite WAL job runner (``job_runner.py``, wp-4y0.75). Stdlib only, and it never
imports ``server`` — it registers handlers on a :class:`job_runner.JobRunner`
(defaulting to the process singleton) and exposes thin enqueue helpers for
``avatar_routes.py``.

Kinds and lanes:

* ``pfp.generate`` — one portrait render (a single Alpha, or the Human owner).
* ``pfp.backfill`` — a sweep of roster handles that skips fresh avatars unless
  ``force`` is set, so re-running after a crash re-generates only what is
  missing (idempotent).

Both kinds run on the ``media`` lane (serial, ``max=1``), so at most one
provider render is ever in flight — the guarantee the synchronous routes gave
via ``avatar_pipeline``'s rate pacing, now enforced by the runner's lane caps.

Registration is idempotent: :func:`register_pfp_job_handlers` skips kinds that
already have a handler, so the server (or a test that pre-registered with an
injected ``generator_fn`` for a hermetic run) never trips
``JobConflict("handler_exists")``. First registration wins; later calls with a
different ``generator_fn`` are no-ops.

Failure semantics: a pipeline result that is not ``ok`` (bad provider answer,
forbidden provider, invalid config) becomes a :class:`job_runner.PermanentJobError`
— these are deterministic, so retrying would only burn quota. Unexpected
exceptions inside one backfill handle are collected into the job's ``failed``
list and the sweep continues; ``AvatarProviderForbiddenError`` aborts the whole
job permanently (it is a machine-level config block, not a per-handle fault).
"""

from __future__ import annotations

from typing import Any, Callable

import avatar_pipeline as _ap
import job_runner as _jr

__all__ = [
    "PFP_BACKFILL_KIND",
    "PFP_GENERATE_KIND",
    "PFP_JOB_LANE",
    "enqueue_pfp_backfill",
    "enqueue_pfp_generate",
    "register_pfp_job_handlers",
]

#: Job kinds handled by this module.
PFP_GENERATE_KIND = "pfp.generate"
PFP_BACKFILL_KIND = "pfp.backfill"

#: Both kinds share the serial ``media`` lane: one render in flight at a time.
PFP_JOB_LANE = "media"

#: Fixed idempotency key for non-forced backfill sweeps, so a second Regenerate
#: All while one is queued/running re-attaches to the same job instead of
#: stacking duplicates. ``force=True`` sweeps always start a fresh job.
_BACKFILL_IDEMPOTENCY_KEY = "pfp:backfill"

#: A single render is quick, but a busy machine (or a slow provider) gets a
#: generous ceiling; the runner's default 300 s would kill legitimate renders.
_GENERATE_TIMEOUT_S = 900.0

#: A full-roster sweep is many paced renders (``min_interval_sec`` spacing), so
#: it gets hours, not minutes. Re-running after a timeout skips the handles
#: that already have a fresh avatar, so retries converge.
_BACKFILL_TIMEOUT_S = 7200.0


# ---------------------------------------------------------------------------
# Runner resolution & registration
# ---------------------------------------------------------------------------


def _resolve_runner(runner: _jr.JobRunner | None) -> _jr.JobRunner:
    """The given runner, or the process-singleton default (auto-started)."""
    if runner is not None:
        return runner
    return _jr.get_default_job_runner()


def _make_generate_handler(generator_fn: Callable[..., dict] | None) -> Callable[[_jr.JobContext], Any]:
    def handle_generate(ctx: _jr.JobContext) -> Any:
        return _run_generate(ctx, generator_fn)

    handle_generate.__name__ = "pfp_generate_handler"
    return handle_generate


def _make_backfill_handler(generator_fn: Callable[..., dict] | None) -> Callable[[_jr.JobContext], Any]:
    def handle_backfill(ctx: _jr.JobContext) -> Any:
        return _run_backfill(ctx, generator_fn)

    handle_backfill.__name__ = "pfp_backfill_handler"
    return handle_backfill


def register_pfp_job_handlers(
    runner: _jr.JobRunner | None = None,
    *,
    generator_fn: Callable[..., dict] | None = None,
) -> _jr.JobRunner:
    """Register the ``pfp.generate`` / ``pfp.backfill`` handlers on *runner*.

    Idempotent: a kind that already has an exact or prefix handler is left
    untouched (first registration wins), and a losing race with another
    registering thread is swallowed — the handlers are equivalent.

    ``generator_fn`` is the portrait renderer handed to
    ``avatar_pipeline.generate_alpha_avatar`` / ``generate_human_avatar``.
    ``None`` means "the pipeline default" (resolved lazily at render time, so
    tests can patch ``avatar_pipeline.default_generator``); hermetic tests
    inject a stub that writes a tiny WebP instead.
    """
    jr = _resolve_runner(runner)
    for kind, factory in (
        (PFP_GENERATE_KIND, _make_generate_handler),
        (PFP_BACKFILL_KIND, _make_backfill_handler),
    ):
        if jr.has_handler(kind):
            continue
        try:
            jr.register_handler(kind, factory(generator_fn), default_lane=PFP_JOB_LANE)
        except _jr.JobConflict:
            # Another thread registered this kind first; its handler is
            # equivalent, so the race is benign.
            pass
    return jr


# ---------------------------------------------------------------------------
# Enqueue helpers (the HTTP layer's only entry points)
# ---------------------------------------------------------------------------


def enqueue_pfp_generate(
    handle: str,
    *,
    payload: dict[str, Any] | None = None,
    runner: _jr.JobRunner | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Queue one portrait render for *handle* and return the runner's job row.

    The default idempotency key is ``pfp:gen:<handle>``: while a render for the
    same handle is queued or running, a second call re-attaches to the *same*
    job instead of stacking a duplicate render. Pass an explicit
    *idempotency_key* to override that; ``None`` (the default) keeps the
    per-handle key — it never disables dedupe.

    Raises ``avatar_pipeline.AvatarPipelineError`` when *handle* is not a valid
    slug — callers (the routes) validate first and map that to a 400.
    """
    jr = _resolve_runner(runner)
    register_pfp_job_handlers(jr)
    raw = str(handle or "").strip().lstrip("@")
    norm = _ap.normalize_handle(raw.lower())  # raises AvatarPipelineError on garbage
    body: dict[str, Any] = dict(payload) if isinstance(payload, dict) else {}
    body["handle"] = norm
    if idempotency_key is None:
        idempotency_key = "pfp:gen:%s" % norm
    return jr.enqueue(
        PFP_GENERATE_KIND,
        body,
        lane=PFP_JOB_LANE,
        idempotency_key=idempotency_key,
        timeout_s=_GENERATE_TIMEOUT_S,
    )


def enqueue_pfp_backfill(
    handles: Any,
    *,
    force: bool = False,
    runner: _jr.JobRunner | None = None,
    alphas: list[dict[str, Any]] | None = None,
    style_words: list[str] | None = None,
    only_stale_style: bool = False,
    skip_handles: Any = None,
) -> dict[str, Any]:
    """Queue a roster-wide portrait sweep and return the runner's job row.

    *handles* is the allowlist (bare handle strings); an empty list sweeps
    nothing, mirroring the synchronous route's ``handles`` filter. *alphas*,
    when given, carries full roster records so prompt derivation keeps persona
    details; the handler resolves records itself (council lookup, else minimal
    stand-ins) when only handles are known.

    Non-forced sweeps use the fixed ``pfp:backfill`` idempotency key (a second
    call while one is active re-attaches); ``force=True`` always starts a new
    job. Returns the job row dict (``{"id", "kind", "status", ...}``).
    """
    jr = _resolve_runner(runner)
    register_pfp_job_handlers(jr)
    clean_handles: list[str] = []
    for raw in handles if isinstance(handles, (list, tuple)) else []:
        text = str(raw or "").strip().lstrip("@").lower()
        if text:
            clean_handles.append(text)
    body: dict[str, Any] = {"handles": clean_handles, "force": bool(force)}
    if isinstance(alphas, list) and alphas:
        body["alphas"] = alphas
    if style_words is not None:
        if isinstance(style_words, str):
            # A bare string is one style override, never a character list:
            # ``list("neon")`` would enqueue ``['n', 'e', 'o', 'n']``
            # (wp-4y0.76 review).
            body["style_words"] = [style_words]
        else:
            body["style_words"] = list(style_words)
    if only_stale_style:
        body["only_stale_style"] = True
    if isinstance(skip_handles, (list, tuple)):
        clean_skip = [
            str(h).strip().lstrip("@").lower()
            for h in skip_handles
            if str(h or "").strip()
        ]
        if clean_skip:
            body["skip_handles"] = clean_skip
    return jr.enqueue(
        PFP_BACKFILL_KIND,
        body,
        lane=PFP_JOB_LANE,
        idempotency_key=None if force else _BACKFILL_IDEMPOTENCY_KEY,
        timeout_s=_BACKFILL_TIMEOUT_S,
    )


# ---------------------------------------------------------------------------
# Handler internals — pfp.generate
# ---------------------------------------------------------------------------


def _style_words_payload(payload: dict[str, Any]) -> list[str] | None:
    """The payload's sanitized style override, or ``None`` for "use config"."""
    raw = payload.get("style_words")
    if raw is None:
        return None
    return _ap.sanitize_style_words(raw)


def _run_generate(ctx: _jr.JobContext, gen_fn: Callable[..., dict] | None) -> dict[str, Any]:
    """Render one portrait: 10% queued -> 50% rendering -> 100% saved."""
    payload = ctx.payload if isinstance(ctx.payload, dict) else {}
    raw_handle = str(payload.get("handle") or "").strip().lstrip("@").lower()
    human = bool(payload.get("human")) or raw_handle == _ap.HUMAN_AVATAR_HANDLE
    ctx.report_progress(10, "avatar generation queued")
    ctx.check_cancelled()
    who = "Human owner" if human else ("@%s" % raw_handle if raw_handle else "Alpha")
    ctx.report_progress(50, "rendering the %s portrait" % who)
    style_words = _style_words_payload(payload)
    try:
        if human:
            prompt = str(payload.get("prompt") or "")
            outcome = _ap.generate_human_avatar(prompt, style_words=style_words, generator_fn=gen_fn)
        else:
            try:
                handle = _ap.normalize_handle(raw_handle)
            except _ap.AvatarPipelineError as exc:
                raise _jr.PermanentJobError(str(exc), code="invalid_handle") from None
            alpha_rec = payload.get("alpha_rec")
            if not isinstance(alpha_rec, dict) or not str(alpha_rec.get("handle") or "").strip():
                alpha_rec = {"handle": handle, "name": handle.capitalize()}
            custom_prompt = payload.get("custom_prompt")
            if not isinstance(custom_prompt, str) or not custom_prompt.strip():
                custom_prompt = None
            outcome = _ap.generate_alpha_avatar(
                alpha_rec,
                force=True,
                generator_fn=gen_fn,
                style_words=style_words,
                custom_prompt=custom_prompt,
            )
    except _ap.AvatarProviderForbiddenError as exc:
        raise _jr.PermanentJobError(str(exc), code="openrouter_image_gen_forbidden") from None
    except _ap.AvatarPipelineError as exc:
        raise _jr.PermanentJobError(str(exc), code="avatar_pipeline_error") from None
    # A cancellation that lands mid-render still counts: the file may exist, but
    # the job reports cancelled and the user can regenerate (idempotently).
    ctx.check_cancelled()
    if not isinstance(outcome, dict) or not outcome.get("ok"):
        rec = outcome if isinstance(outcome, dict) else {}
        code = str(rec.get("code") or "avatar_generation_failed")
        error = str(rec.get("error") or "avatar generation failed")
        raise _jr.PermanentJobError("%s: %s" % (code, error), code=code)
    ctx.report_progress(100, "avatar saved")
    return {
        "ok": True,
        "handle": str(outcome.get("handle") or raw_handle),
        "path": str(outcome.get("path") or ""),
        "meta_path": str(outcome.get("meta_path") or ""),
        "meta": outcome.get("meta"),
        "cached": bool(outcome.get("cached")),
    }


# ---------------------------------------------------------------------------
# Handler internals — pfp.backfill
# ---------------------------------------------------------------------------


def _resolve_council() -> Any:
    """The council module, or ``None`` when it cannot be imported (the handler
    degrades to minimal records / a permanent error instead of crashing)."""
    try:
        import council as council_mod  # noqa: PLC0415 - lazy, mirrors avatar_routes
        return council_mod
    except ImportError:
        return None


def _resolve_backfill_candidates(
    payload: dict[str, Any],
    handles_list: list[Any] | None,
) -> list[dict[str, Any]]:
    """Candidate roster records for the sweep, in priority order.

    1. ``payload["alphas"]`` — full records the HTTP route resolved from the
       live roster (prompt derivation keeps persona details).
    2. ``payload["handles"]`` — bare handles; each is looked up in the council
       roster when reachable, else a minimal ``{"handle", "name"}`` stand-in.
    3. Neither key present — the full council roster via ``list_alphas``.
    """
    raw_alphas = payload.get("alphas")
    if isinstance(raw_alphas, list):
        recs = [rec for rec in raw_alphas if isinstance(rec, dict)]
        if recs:
            return recs
    if handles_list is not None:
        council = _resolve_council()
        recs: list[dict[str, Any]] = []
        for raw_h in handles_list:
            text = str(raw_h or "").strip().lstrip("@").lower()
            if not text:
                continue
            rec: dict[str, Any] | None = None
            if council is not None:
                try:
                    found = council.find_alpha(text)
                except Exception:
                    found = None
                if isinstance(found, dict) and found:
                    rec = found
            if rec is None:
                rec = {"handle": text, "name": text.capitalize()}
            recs.append(rec)
        return recs
    council = _resolve_council()
    if council is None:
        raise _jr.PermanentJobError(
            "the Alpha roster could not be loaded", code="roster_unavailable"
        )
    try:
        roster = council.list_alphas()
    except Exception as exc:
        raise _jr.PermanentJobError(
            "the Alpha roster could not be loaded: %s" % exc, code="roster_unavailable"
        ) from None
    return [rec for rec in (roster or []) if isinstance(rec, dict)]


def _backfill_skip_reason(
    handle: str,
    *,
    force: bool,
    only_stale: bool,
    skip_set: set[str],
    target_styles: list[str],
) -> str | None:
    """Why *handle* must not be rendered now, or ``None`` when it should be.

    Mirrors :func:`avatar_pipeline.run_rate_limited_backfill`'s filters in the
    same order: upload protection first, then the explicit skip list, then the
    style-freshness / cached rules.
    """
    exists = _ap.avatar_exists(handle)
    if exists:
        meta = _ap.get_avatar_meta(handle)
        if isinstance(meta, dict) and str(meta.get("source") or "").strip().lower() == "upload":
            return "upload_protected"
    if handle in skip_set:
        return "already_processed"
    if only_stale:
        if not _ap.is_avatar_style_stale(handle, target_styles):
            return "style_current"
        return None
    if not force and exists:
        return "cached"
    return None


def _run_backfill(ctx: _jr.JobContext, gen_fn: Callable[..., dict] | None) -> dict[str, Any]:
    """Sweep roster handles: skip fresh avatars unless forced, cancel between
    handles, and report per-handle progress.

    Result shape (the bead contract): ``{"ok", "generated", "skipped",
    "failed", "total"}`` where ``total`` is every deduplicated, allowlisted
    candidate record (records whose handle is not a valid slug are reported in
    ``failed``) and ``generated + skipped + failed == total``. Unlike the
    synchronous 1..2-batch route, one job walks the whole list — the batch cap
    exists to pace *HTTP requests*, and a background job needs no such pacing
    (``avatar_pipeline``'s own ``min_interval_sec`` still spaces the renders).
    """
    payload = ctx.payload if isinstance(ctx.payload, dict) else {}
    force = bool(payload.get("force"))
    raw_handles = payload.get("handles")
    handles_list = raw_handles if isinstance(raw_handles, list) else None
    only_stale = bool(payload.get("only_stale_style"))

    config = _ap.load_config()
    # Toggle gate, mirroring run_rate_limited_backfill: an explicit force (the
    # Human "Regenerate all" / style-sweep button) bypasses it.
    if not force and not config.get("alpha_auto_pfp_enabled"):
        raise _jr.PermanentJobError(
            "Alpha auto-PFP generation is disabled; re-run with force=True",
            code="auto_pfp_disabled",
        )
    raw_styles = payload.get("style_words")
    target_styles = _ap.sanitize_style_words(
        raw_styles if raw_styles is not None else config["style_words"]
    )

    allow_list: set[str] | None = None
    if handles_list is not None:
        allow_list = set()
        for raw_h in handles_list:
            try:
                allow_list.add(_ap.normalize_handle(raw_h))
            except _ap.AvatarPipelineError:
                continue

    skip_set: set[str] = set()
    raw_skip = payload.get("skip_handles")
    if isinstance(raw_skip, list):
        for raw_h in raw_skip:
            try:
                skip_set.add(_ap.normalize_handle(raw_h))
            except _ap.AvatarPipelineError:
                continue

    candidates = _resolve_backfill_candidates(payload, handles_list)
    targets: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    invalid: list[dict[str, Any]] = []
    for rec in candidates:
        raw_handle = rec.get("handle")
        try:
            handle = _ap.normalize_handle(raw_handle)
        except _ap.AvatarPipelineError as exc:
            invalid.append(
                {"handle": str(raw_handle or ""), "code": "invalid_handle", "error": str(exc)}
            )
            continue
        if handle in seen:
            continue
        seen.add(handle)
        if allow_list is not None and handle not in allow_list:
            continue
        rec = dict(rec)
        rec["handle"] = handle
        targets.append((handle, rec))

    total = len(targets) + len(invalid)
    generated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = list(invalid)
    ctx.report_progress(
        5, "backfilling %d portrait%s" % (total, "" if total == 1 else "s")
    )

    for idx, (handle, rec) in enumerate(targets, start=1):
        # Cancellation lands between handles: a sweep never starts a render the
        # user has already cancelled. check_cancelled raises JobCancelledError,
        # which the runner turns into a ``cancelled`` job with NO result payload
        # — the partial generated/skipped/failed lists are dropped, never
        # returned. The portrait files written so far stay on disk and remain
        # valid for later sweeps (which skip them unless forced).
        ctx.check_cancelled()
        reason = _backfill_skip_reason(
            handle, force=force, only_stale=only_stale, skip_set=skip_set, target_styles=target_styles
        )
        if reason is not None:
            skipped.append({"handle": handle, "reason": reason})
        else:
            try:
                outcome = _ap.generate_alpha_avatar(
                    rec, force=True, generator_fn=gen_fn, style_words=target_styles
                )
            except _ap.AvatarProviderForbiddenError as exc:
                # Machine-level block (a non-Nano-Banana vector): permanent for
                # the whole job, retrying cannot help.
                raise _jr.PermanentJobError(str(exc), code="openrouter_image_gen_forbidden") from None
            except _ap.AvatarPipelineError as exc:
                outcome = {"ok": False, "code": "avatar_pipeline_error", "error": str(exc)}
            except Exception as exc:  # one bad handle must not stall the sweep
                outcome = {
                    "ok": False,
                    "code": "generation_failed",
                    "error": "%s: %s" % (type(exc).__name__, exc),
                }
            if isinstance(outcome, dict) and outcome.get("ok"):
                generated.append(
                    {
                        "handle": outcome.get("handle") or handle,
                        "path": outcome.get("path"),
                        "meta": outcome.get("meta"),
                        "cached": bool(outcome.get("cached")),
                    }
                )
            else:
                rec_out = outcome if isinstance(outcome, dict) else {}
                failed.append(
                    {
                        "handle": str(rec_out.get("handle") or handle),
                        "code": str(rec_out.get("code") or "generation_failed"),
                        "error": str(rec_out.get("error") or "avatar generation failed"),
                    }
                )
        ctx.report_progress(
            int((idx / total) * 100) if total else 100,
            "backfill %d/%d: @%s" % (idx, total, handle),
        )

    return {
        "ok": True,
        "generated": generated,
        "skipped": skipped,
        "failed": failed,
        "total": total,
    }