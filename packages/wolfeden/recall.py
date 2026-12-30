#!/usr/bin/env python3
"""Cross-session transcript search (SQLite FTS5) for WolfeDen & WolfePack.

Indexes conversations across all WolfeDen providers (Claude, Antigravity/Neon,
Codex, OpenRouter/packrun, local GPU) into a local SQLite FTS5 database so
humans and Alphas can search past decisions, fixes, and discussions in
milliseconds without loading old transcripts into context.

Stdlib-only. Never reads .env or credential files.
"""
from __future__ import annotations

import datetime
import os
import pathlib
import re
import sqlite3
import threading
import time
from typing import Any, Callable

DEFAULT_RECALL_DB = pathlib.Path.home() / ".claude" / "wolfeden-recall.sqlite"
MAX_BODY_CHARS = 16_000
MAX_MESSAGES_PER_SESSION = 600
_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+")


def default_db_path() -> pathlib.Path:
    override = os.environ.get("WOLFEPACK_RECALL_DB", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return DEFAULT_RECALL_DB


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _sanitize_fts_query(raw_query: str, *, operator: str = "AND") -> str:
    """Turn arbitrary user text into a safe FTS5 MATCH expression.

    Preserves quoted phrases where balanced, otherwise quotes each token so
    punctuation like `-`, `:`, `.`, `/` never triggers an FTS5 syntax error.
    """
    q = (raw_query or "").strip()
    if not q:
        return ""
    # Extract quoted phrases and standalone words safely.
    parts: list[str] = []
    for m in re.finditer(r'"([^"]+)"|(\S+)', q):
        phrase = m.group(1)
        word = m.group(2)
        if phrase is not None:
            cleaned = phrase.replace('"', " ").strip()
            if cleaned:
                parts.append(f'"{cleaned}"')
        elif word is not None:
            low = word.upper()
            if low in ("AND", "OR", "NOT") and parts:
                continue
            cleaned = word.replace('"', "").strip()
            if not cleaned:
                continue
            # Support trailing prefix wildcard like `auth*` safely.
            if cleaned.endswith("*") and len(cleaned) > 1:
                stem = re.sub(r"[^A-Za-z0-9_]", "", cleaned[:-1])
                if stem:
                    parts.append(f"{stem}*")
                    continue
            parts.append(f'"{cleaned}"')
    joiner = " OR " if operator == "OR" else " "
    return joiner.join(parts)


def _extract_item_text(item: dict[str, Any]) -> tuple[str, str]:
    """Return (role, searchable_text) for a normalized WolfeDen session item."""
    if not isinstance(item, dict):
        return "", ""
    kind = str(item.get("kind") or item.get("role") or "").strip().lower()
    if kind in ("user", "assistant"):
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            text = item.get("content") if isinstance(item.get("content"), str) else ""
        text = text.strip()
        if not text:
            return "", ""
        if len(text) > MAX_BODY_CHARS:
            text = text[:MAX_BODY_CHARS]
        return kind, text
    if kind == "tool_use":
        name = str(item.get("name") or "").strip()
        summary = str(item.get("summary") or item.get("command") or item.get("path") or "").strip()
        if not name and not summary:
            return "", ""
        combined = f"[tool:{name}] {summary}".strip()
        return "tool", combined[:1000]
    return "", ""


def _session_fingerprint(meta: dict[str, Any]) -> str:
    """Compute a fast change-detection fingerprint for a session summary."""
    return "|".join(
        str(meta.get(k) or "")
        for k in ("updated_at", "turns", "total_tokens", "status", "display_title", "cwd")
    )


def _infer_provider_id(meta: dict[str, Any], source: str) -> str:
    """Provider label for a session record (wp-4y0.70).

    Explicit provider labels (``provider_id`` / ``provider`` / ``source``) pass
    through verbatim — they are already provider identities such as
    ``openrouter-fast`` — and a ``model`` string maps onto a known platform;
    a session with no provider evidence is labelled ``"unknown"`` instead of a
    blind ``"claude"``.
    """
    try:
        import provider_defaults as _provider_defaults  # local import: sibling module, optional in isolation
        return _provider_defaults.infer_provider_from_meta(meta)
    except Exception:
        return str(meta.get("provider_id") or source or "").strip() or "unknown"


class RecallIndex:
    """Thread-safe SQLite FTS5 cross-session transcript search index."""

    def __init__(self, db_path: pathlib.Path | str | None = None):
        self.db_path = pathlib.Path(db_path) if db_path else default_db_path()
        self._lock = threading.RLock()
        self._fts_available = True
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.db_path), timeout=10.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        return con

    def _ensure_schema(self) -> None:
        with self._lock:
            con = self._connect()
            try:
                con.execute(
                    """
                    CREATE TABLE IF NOT EXISTS sessions_meta (
                        session_id TEXT PRIMARY KEY,
                        source TEXT NOT NULL DEFAULT '',
                        provider_id TEXT NOT NULL DEFAULT '',
                        title TEXT NOT NULL DEFAULT '',
                        cwd TEXT NOT NULL DEFAULT '',
                        project TEXT NOT NULL DEFAULT '',
                        model TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL DEFAULT '',
                        fingerprint TEXT NOT NULL DEFAULT '',
                        msg_count INTEGER NOT NULL DEFAULT 0,
                        indexed_at TEXT NOT NULL DEFAULT ''
                    )
                    """
                )
                try:
                    con.execute(
                        """
                        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                            session_id UNINDEXED,
                            msg_index UNINDEXED,
                            role UNINDEXED,
                            ts UNINDEXED,
                            provider_id UNINDEXED,
                            title,
                            body,
                            tokenize='unicode61'
                        )
                        """
                    )
                    self._fts_available = True
                except sqlite3.OperationalError:
                    self._fts_available = False
                    con.execute(
                        """
                        CREATE TABLE IF NOT EXISTS messages_plain (
                            session_id TEXT NOT NULL,
                            msg_index INTEGER NOT NULL,
                            role TEXT NOT NULL DEFAULT '',
                            ts TEXT NOT NULL DEFAULT '',
                            provider_id TEXT NOT NULL DEFAULT '',
                            title TEXT NOT NULL DEFAULT '',
                            body TEXT NOT NULL DEFAULT ''
                        )
                        """
                    )
                    con.execute(
                        "CREATE INDEX IF NOT EXISTS idx_messages_plain_sid ON messages_plain(session_id)"
                    )
                con.commit()
            finally:
                con.close()

    def index_session(self, meta: dict[str, Any], items: list[dict[str, Any]], *, force: bool = False) -> bool:
        """Index or incrementally update a single session. Returns True if updated."""
        sid = str(meta.get("id") or "").strip()
        if not sid:
            return False
        fp = _session_fingerprint(meta)
        title = str(meta.get("display_title") or meta.get("label") or sid).strip()
        source = str(meta.get("source") or "").strip()
        provider_id = _infer_provider_id(meta, source)
        cwd = str(meta.get("cwd") or "").strip()
        project = str(meta.get("project_name") or meta.get("project") or (pathlib.Path(cwd).name if cwd else "")).strip()
        model = str(meta.get("model") or "").strip()
        updated_at = str(meta.get("updated_at") or "").strip()

        rows: list[tuple[str, int, str, str, str, str, str]] = []
        # Keep the newest MAX_MESSAGES_PER_SESSION messages if a transcript is huge.
        tail = items[-MAX_MESSAGES_PER_SESSION:] if len(items) > MAX_MESSAGES_PER_SESSION else items
        base_idx = len(items) - len(tail)
        for offset, it in enumerate(tail):
            role, text = _extract_item_text(it)
            if not text:
                continue
            ts = str(it.get("ts") or it.get("timestamp") or updated_at).strip()
            rows.append((sid, base_idx + offset, role, ts, provider_id, title, text))

        with self._lock:
            con = self._connect()
            try:
                if not force:
                    cur = con.execute(
                        "SELECT fingerprint, msg_count FROM sessions_meta WHERE session_id = ?",
                        (sid,),
                    ).fetchone()
                    if cur is not None and cur["fingerprint"] == fp and cur["msg_count"] == len(rows):
                        return False

                table = "messages_fts" if self._fts_available else "messages_plain"
                con.execute(f"DELETE FROM {table} WHERE session_id = ?", (sid,))
                if rows:
                    con.executemany(
                        f"INSERT INTO {table} (session_id, msg_index, role, ts, provider_id, title, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                con.execute(
                    """
                    INSERT INTO sessions_meta (
                        session_id, source, provider_id, title, cwd, project, model,
                        updated_at, fingerprint, msg_count, indexed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        source=excluded.source,
                        provider_id=excluded.provider_id,
                        title=excluded.title,
                        cwd=excluded.cwd,
                        project=excluded.project,
                        model=excluded.model,
                        updated_at=excluded.updated_at,
                        fingerprint=excluded.fingerprint,
                        msg_count=excluded.msg_count,
                        indexed_at=excluded.indexed_at
                    """,
                    (sid, source, provider_id, title, cwd, project, model, updated_at, fp, len(rows), _utc_now_iso()),
                )
                con.commit()
                return True
            finally:
                con.close()

    def reindex_all(
        self,
        list_sessions_fn: Callable[[], list[dict[str, Any]]],
        load_items_fn: Callable[[dict[str, Any]], tuple[dict[str, Any], list[dict[str, Any]]]],
        *,
        force: bool = False,
        max_sessions: int = 400,
        stop_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Incrementally index sessions discovered by WolfeDen."""
        started = time.monotonic()

        def _stopped() -> bool:
            return stop_event is not None and stop_event.is_set()

        if _stopped():
            return {
                "ok": True,
                "aborted": True,
                "indexed": 0,
                "skipped": 0,
                "errors": 0,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "total_sessions": 0,
                "total_messages": 0,
            }

        sessions = list_sessions_fn() or []
        if _stopped():
            return {
                "ok": True,
                "aborted": True,
                "indexed": 0,
                "skipped": 0,
                "errors": 0,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "total_sessions": 0,
                "total_messages": 0,
            }
        if max_sessions > 0:
            sessions = sessions[:max_sessions]

        existing_fps: dict[str, str] = {}
        if not force:
            with self._lock:
                con = self._connect()
                try:
                    for row in con.execute("SELECT session_id, fingerprint FROM sessions_meta"):
                        existing_fps[row["session_id"]] = row["fingerprint"]
                finally:
                    con.close()

        indexed = 0
        skipped = 0
        errors = 0
        aborted = False
        seen_ids: set[str] = set()
        for sess in sessions:
            if _stopped():
                aborted = True
                break
            sid = str(sess.get("id") or "").strip()
            if not sid:
                continue
            seen_ids.add(sid)
            fp = _session_fingerprint(sess)
            if not force and existing_fps.get(sid) == fp:
                skipped += 1
                continue
            try:
                meta, items = load_items_fn(sess)
                if _stopped():
                    aborted = True
                    break
                merged_meta = dict(sess)
                if isinstance(meta, dict):
                    merged_meta.update({k: v for k, v in meta.items() if v is not None})
                if self.index_session(merged_meta, items or [], force=force):
                    indexed += 1
                else:
                    skipped += 1
            except Exception:
                errors += 1

        elapsed_ms = int((time.monotonic() - started) * 1000)
        if aborted:
            return {
                "ok": True,
                "aborted": True,
                "indexed": indexed,
                "skipped": skipped,
                "errors": errors,
                "elapsed_ms": elapsed_ms,
                "total_sessions": 0,
                "total_messages": 0,
            }
        st = self.status()
        return {
            "ok": True,
            "aborted": False,
            "indexed": indexed,
            "skipped": skipped,
            "errors": errors,
            "elapsed_ms": elapsed_ms,
            "total_sessions": st["total_sessions"],
            "total_messages": st["total_messages"],
        }

    def search(
        self,
        query: str,
        *,
        provider: str = "",
        project: str = "",
        role: str = "",
        limit: int = 25,
    ) -> dict[str, Any]:
        """Full-text search across indexed sessions. Returns ranked hits with snippets."""
        raw_q = (query or "").strip()
        lim = max(1, min(int(limit or 25), 100))
        prov = (provider or "").strip().lower()
        proj = (project or "").strip().lower()
        role_f = (role or "").strip().lower()

        if not raw_q:
            return {"query": raw_q, "results": [], "total": 0, "fts": self._fts_available}

        with self._lock:
            con = self._connect()
            try:
                results: list[dict[str, Any]] = []
                match_mode = "exact"
                if self._fts_available:
                    fts_q = _sanitize_fts_query(raw_q, operator="AND")
                    if not fts_q:
                        return {"query": raw_q, "results": [], "total": 0, "fts": True}

                    def _run_fts(expr: str):
                        sql = """
                            SELECT
                                f.session_id,
                                f.msg_index,
                                f.role,
                                f.ts,
                                f.provider_id,
                                snippet(messages_fts, 6, '[[', ']]', '...', 24) AS snippet,
                                bm25(messages_fts, 0.0, 0.0, 0.0, 0.0, 0.0, 2.0, 1.0) AS rank,
                                m.title,
                                m.cwd,
                                m.project,
                                m.model,
                                m.updated_at,
                                m.source
                            FROM messages_fts f
                            LEFT JOIN sessions_meta m ON m.session_id = f.session_id
                            WHERE messages_fts MATCH ?
                        """
                        params: list[Any] = [expr]
                        if prov and prov != "all":
                            sql += " AND LOWER(f.provider_id) = ?"
                            params.append(prov)
                        if proj:
                            sql += " AND LOWER(COALESCE(m.project, '')) LIKE ?"
                            params.append(f"%{proj}%")
                        if role_f and role_f != "all":
                            sql += " AND LOWER(f.role) = ?"
                            params.append(role_f)
                        sql += " ORDER BY rank ASC, f.ts DESC LIMIT ?"
                        params.append(lim * 3)
                        try:
                            return con.execute(sql, params).fetchall()
                        except sqlite3.OperationalError:
                            return []

                    rows = _run_fts(fts_q)
                    if not rows and " " in fts_q:
                        or_q = _sanitize_fts_query(raw_q, operator="OR")
                        if or_q and or_q != fts_q:
                            rows = _run_fts(or_q)
                            if rows:
                                match_mode = "broad"
                else:
                    like = f"%{raw_q}%"
                    sql = """
                        SELECT
                            p.session_id,
                            p.msg_index,
                            p.role,
                            p.ts,
                            p.provider_id,
                            SUBSTR(p.body, 1, 240) AS snippet,
                            0.0 AS rank,
                            m.title,
                            m.cwd,
                            m.project,
                            m.model,
                            m.updated_at,
                            m.source
                        FROM messages_plain p
                        LEFT JOIN sessions_meta m ON m.session_id = p.session_id
                        WHERE (p.body LIKE ? OR p.title LIKE ?)
                    """
                    params = [like, like]
                    if prov and prov != "all":
                        sql += " AND LOWER(p.provider_id) = ?"
                        params.append(prov)
                    if proj:
                        sql += " AND LOWER(COALESCE(m.project, '')) LIKE ?"
                        params.append(f"%{proj}%")
                    if role_f and role_f != "all":
                        sql += " AND LOWER(p.role) = ?"
                        params.append(role_f)
                    sql += " ORDER BY p.ts DESC LIMIT ?"
                    params.append(lim * 3)
                    rows = con.execute(sql, params).fetchall()

                per_session_count: dict[str, int] = {}
                for r in rows:
                    sid = r["session_id"]
                    # Cap at 2 hits per session so one long thread doesn't crowd out other sessions.
                    if per_session_count.get(sid, 0) >= 2:
                        continue
                    per_session_count[sid] = per_session_count.get(sid, 0) + 1
                    results.append(
                        {
                            "session_id": sid,
                            "msg_index": int(r["msg_index"] or 0),
                            "role": r["role"] or "",
                            "ts": r["ts"] or r["updated_at"] or "",
                            "provider_id": r["provider_id"] or "",
                            "source": r["source"] or "",
                            "title": r["title"] or sid,
                            "cwd": r["cwd"] or "",
                            "project": r["project"] or "",
                            "model": r["model"] or "",
                            "snippet": (r["snippet"] or "").replace("\r\n", "\n").strip(),
                            "score": round(-float(r["rank"] or 0.0), 3),
                        }
                    )
                    if len(results) >= lim:
                        break
                return {
                    "query": raw_q,
                    "results": results,
                    "total": len(results),
                    "fts": self._fts_available,
                    "match_mode": match_mode,
                }
            finally:
                con.close()

    def count_skill_mentions(self, skill_names: list[str]) -> dict[str, dict[str, Any]]:
        """Return mention counts & last-seen timestamps across indexed sessions for each skill."""
        stats: dict[str, dict[str, Any]] = {}
        for name in skill_names:
            stats[name] = {"mentions": 0, "sessions": 0, "last_used_at": None}
        if not skill_names:
            return stats

        with self._lock:
            con = self._connect()
            try:
                for name in skill_names:
                    clean = name.strip()
                    if not clean:
                        continue
                    if self._fts_available:
                        q = f'"{clean}"'
                        try:
                            row = con.execute(
                                """
                                SELECT COUNT(*) AS cnt,
                                       COUNT(DISTINCT session_id) AS s_cnt,
                                       MAX(ts) AS last_ts
                                FROM messages_fts
                                WHERE messages_fts MATCH ?
                                """,
                                (q,),
                            ).fetchone()
                        except sqlite3.OperationalError:
                            row = None
                    else:
                        row = con.execute(
                            """
                            SELECT COUNT(*) AS cnt,
                                   COUNT(DISTINCT session_id) AS s_cnt,
                                   MAX(ts) AS last_ts
                            FROM messages_plain
                            WHERE body LIKE ?
                            """,
                            (f"%{clean}%",),
                        ).fetchone()
                    if row:
                        stats[name] = {
                            "mentions": int(row["cnt"] or 0),
                            "sessions": int(row["s_cnt"] or 0),
                            "last_used_at": row["last_ts"] or None,
                        }
            finally:
                con.close()
        return stats

    def status(self) -> dict[str, Any]:
        with self._lock:
            con = self._connect()
            try:
                s_row = con.execute(
                    "SELECT COUNT(*) AS c, MAX(indexed_at) AS last_idx FROM sessions_meta"
                ).fetchone()
                table = "messages_fts" if self._fts_available else "messages_plain"
                m_row = con.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
                size_bytes = self.db_path.stat().st_size if self.db_path.is_file() else 0
                return {
                    "db_path": str(self.db_path),
                    "fts": self._fts_available,
                    "total_sessions": int(s_row["c"] or 0) if s_row else 0,
                    "total_messages": int(m_row["c"] or 0) if m_row else 0,
                    "last_indexed_at": s_row["last_idx"] if s_row else None,
                    "size_bytes": size_bytes,
                }
            finally:
                con.close()
