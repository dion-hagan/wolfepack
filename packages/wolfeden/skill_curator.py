#!/usr/bin/env python3
"""Closed-loop skill distillation proposal queue and staleness curator.

Allows agents (Alphas, Betas, Pups) or users to propose new or refined skills
into a lightweight review queue (``~/.wolfepack/skill-proposals/``). Approving
a proposal validates it against WolfePack's strict skill rules, writes the
canonical ``skills/<name>/SKILL.md`` (UTF-8 without BOM, LF), and runs
``scripts/sync-skills.py`` to fan out across Claude Code, Antigravity, and Codex.

Also audits installed skills for validation errors, cross-provider drift, and
staleness (age + transcript mention counts from RecallIndex).

Stdlib-only. Never reads .env or credential files.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
KEBAB_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---(?:\n|\Z)", re.DOTALL)
_LOCK = threading.RLock()


def default_proposals_dir(home_dir: pathlib.Path | None = None) -> pathlib.Path:
    override = os.environ.get("WOLFEPACK_PROPOSALS_DIR", "").strip()
    if override and home_dir is None:
        return pathlib.Path(override).expanduser()
    base = pathlib.Path(home_dir) if home_dir is not None else pathlib.Path.home()
    return base / ".wolfepack" / "skill-proposals"


def _utc_now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _normalize_lf(text: str) -> str:
    norm = (text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if norm and not norm.endswith("\n"):
        norm += "\n"
    return norm


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(content.encode("utf-8"))
    os.replace(tmp, path)


def _parse_frontmatter(text: str) -> dict[str, str]:
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}
    fields: dict[str, str] = {}
    lines = m.group(1).splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        m_key = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not m_key:
            i += 1
            continue
        key = m_key.group(1).strip().lower()
        val = m_key.group(2).strip()
        if val in (">", ">-", "|", "|-"):
            collected: list[str] = []
            i += 1
            while i < len(lines) and (lines[i].startswith(" ") or lines[i].startswith("\t") or not lines[i].strip()):
                collected.append(lines[i].strip())
                i += 1
            fields[key] = " ".join(part for part in collected if part).strip()
            continue
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        fields[key] = val.strip()
        i += 1
    return fields


def slugify_skill_name(raw: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return s[:64].strip("-")


def ensure_frontmatter(name: str, description: str, content: str) -> str:
    """Wrap raw markdown body with valid YAML frontmatter if not already present."""
    norm = _normalize_lf(content)
    if FRONTMATTER_RE.match(norm):
        return norm
    desc = (description or f"Workflow guidance for {name}.").replace("\n", " ").strip()
    escaped_desc = desc.replace('"', "'")
    header = f'---\nname: {name}\ndescription: "{escaped_desc}"\n---\n\n'
    return header + norm.lstrip("\n")


def validate_skill_content(name: str, content: str) -> list[str]:
    """Validate skill name and SKILL.md content against WolfePack rules."""
    errors: list[str] = []
    if not KEBAB_RE.match(name or ""):
        errors.append("Skill name must be lowercase kebab-case (a-z, 0-9, hyphens).")
    if not isinstance(content, str) or not content.strip():
        errors.append("SKILL.md content cannot be empty.")
        return errors
    norm = _normalize_lf(content)
    fm = _parse_frontmatter(norm)
    if not fm:
        errors.append("SKILL.md must start with YAML frontmatter (--- ... ---).")
        return errors
    fm_name = fm.get("name", "")
    fm_desc = fm.get("description", "")
    if not fm_name:
        errors.append("Frontmatter is missing required 'name' field.")
    elif name and fm_name != name:
        errors.append(f"Frontmatter name '{fm_name}' does not match skill directory '{name}'.")
    if not fm_desc or len(fm_desc) < 10:
        errors.append("Frontmatter 'description' must be at least 10 characters.")
    body = FRONTMATTER_RE.sub("", norm, count=1).strip()
    if len(body) < 20:
        errors.append("SKILL.md body is too short (include concrete steps/rules).")
    return errors


def _safe_proposal_id(pid: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "", (pid or "").strip())
    if not clean or len(clean) > 80:
        raise ValueError("Invalid proposal id")
    return clean


def _load_proposal(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def list_proposals(
    *,
    status: str = "",
    proposals_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    pdir = pathlib.Path(proposals_dir) if proposals_dir is not None else default_proposals_dir(home_dir)
    if not pdir.is_dir():
        return []
    filt = (status or "").strip().lower()
    items: list[dict[str, Any]] = []
    with _LOCK:
        for f in pdir.glob("*.json"):
            data = _load_proposal(f)
            if not data:
                continue
            if filt and filt != "all" and str(data.get("status") or "").lower() != filt:
                continue
            items.append(data)
    items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return items


def create_proposal(
    *,
    name: str,
    description: str = "",
    content: str,
    reason: str = "",
    source_session_id: str = "",
    proposed_by: str = "agent",
    repo_dir: pathlib.Path | None = None,
    proposals_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Create and persist a pending skill proposal for human review."""
    slug = slugify_skill_name(name)
    if not slug:
        raise ValueError("A valid kebab-case skill name is required.")
    full_md = ensure_frontmatter(slug, description, content)
    fm = _parse_frontmatter(full_md)
    final_desc = (description or fm.get("description") or "").strip()
    errors = validate_skill_content(slug, full_md)
    if errors:
        raise ValueError("; ".join(errors))

    rdir = pathlib.Path(repo_dir) if repo_dir is not None else REPO_ROOT
    existing_skill = rdir / "skills" / slug / "SKILL.md"
    now = _utc_now_iso()
    pid = f"prop-{uuid.uuid4().hex[:10]}"

    record: dict[str, Any] = {
        "id": pid,
        "name": slug,
        "description": final_desc,
        "content": full_md,
        "reason": (reason or "").strip()[:600],
        "source_session_id": (source_session_id or "").strip()[:160],
        "proposed_by": (proposed_by or "agent").strip()[:80],
        "is_update": existing_skill.is_file(),
        "status": "pending",
        "created_at": now,
        "updated_at": now,
        "decided_at": None,
        "sync_summary": None,
    }

    pdir = pathlib.Path(proposals_dir) if proposals_dir is not None else default_proposals_dir(home_dir)
    with _LOCK:
        _atomic_write_text(pdir / f"{pid}.json", json.dumps(record, indent=2) + "\n")
    return record


def _run_sync_skills(repo_dir: pathlib.Path, *, check_only: bool = False) -> dict[str, Any]:
    script = repo_dir / "scripts" / "sync-skills.py"
    if not script.is_file():
        return {"ok": False, "error": f"sync-skills.py not found at {script}", "stdout": "", "stderr": ""}
    cmd = [sys.executable, str(script)]
    if check_only:
        cmd.append("--check")
    try:
        run_kw: dict[str, Any] = {
            "cwd": str(repo_dir),
            "capture_output": True,
            "text": True,
            "timeout": 30,
        }
        if os.name == "nt":
            # python is a console program: never let it flash a window.
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(cmd, **run_kw)
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": (proc.stdout or "").strip()[-2000:],
            "stderr": (proc.stderr or "").strip()[-1000:],
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc), "stdout": "", "stderr": ""}


def approve_proposal(
    proposal_id: str,
    *,
    edited_content: str | None = None,
    repo_dir: pathlib.Path | None = None,
    proposals_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
    run_sync: bool = True,
) -> dict[str, Any]:
    """Validate, write canonical skills/<name>/SKILL.md, and fan out via sync-skills.py."""
    pid = _safe_proposal_id(proposal_id)
    pdir = pathlib.Path(proposals_dir) if proposals_dir is not None else default_proposals_dir(home_dir)
    pfile = pdir / f"{pid}.json"
    rdir = pathlib.Path(repo_dir) if repo_dir is not None else REPO_ROOT

    with _LOCK:
        record = _load_proposal(pfile)
        if not record:
            raise LookupError(f"Proposal {pid} not found")
        name = slugify_skill_name(record.get("name") or "")
        final_md = _normalize_lf(edited_content if edited_content is not None else record.get("content") or "")
        errors = validate_skill_content(name, final_md)
        if errors:
            raise ValueError("; ".join(errors))

        skill_md_path = rdir / "skills" / name / "SKILL.md"
        _atomic_write_text(skill_md_path, final_md)

        sync_res = _run_sync_skills(rdir, check_only=False) if run_sync else {"ok": True, "skipped": True}
        now = _utc_now_iso()
        record["content"] = final_md
        fm = _parse_frontmatter(final_md)
        if fm.get("description"):
            record["description"] = fm["description"]
        record["status"] = "approved"
        record["updated_at"] = now
        record["decided_at"] = now
        record["skill_path"] = str(skill_md_path)
        record["sync_summary"] = sync_res
        _atomic_write_text(pfile, json.dumps(record, indent=2) + "\n")
        return record


def reject_proposal(
    proposal_id: str,
    *,
    reason: str = "",
    proposals_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    pid = _safe_proposal_id(proposal_id)
    pdir = pathlib.Path(proposals_dir) if proposals_dir is not None else default_proposals_dir(home_dir)
    pfile = pdir / f"{pid}.json"
    with _LOCK:
        record = _load_proposal(pfile)
        if not record:
            raise LookupError(f"Proposal {pid} not found")
        now = _utc_now_iso()
        record["status"] = "rejected"
        record["updated_at"] = now
        record["decided_at"] = now
        if reason:
            record["reject_reason"] = reason.strip()[:400]
        _atomic_write_text(pfile, json.dumps(record, indent=2) + "\n")
        return record


def audit_skills(
    *,
    repo_dir: pathlib.Path | None = None,
    recall_index: Any = None,
    stale_days: int = 45,
    proposals_dir: pathlib.Path | None = None,
    home_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Audit canonical skills for validation, provider drift, and staleness."""
    rdir = pathlib.Path(repo_dir) if repo_dir is not None else REPO_ROOT
    skills_root = rdir / "skills"
    skill_dirs = sorted(
        [d for d in skills_root.iterdir() if d.is_dir() and not d.name.startswith(".")],
        key=lambda p: p.name,
    ) if skills_root.is_dir() else []

    names = [d.name for d in skill_dirs]
    usage_map: dict[str, dict[str, Any]] = {}
    indexed_sessions = 0
    if recall_index is not None:
        try:
            st = recall_index.status()
            indexed_sessions = int(st.get("total_sessions") or 0)
            usage_map = recall_index.count_skill_mentions(names)
        except Exception:
            usage_map = {}

    sync_check = _run_sync_skills(rdir, check_only=True)
    sync_in_sync = bool(sync_check.get("ok"))
    drift_output = (sync_check.get("stdout") or "") + "\n" + (sync_check.get("stderr") or "")

    now_ts = time.time()
    skills_report: list[dict[str, Any]] = []
    stale_count = 0
    error_count = 0

    for d in skill_dirs:
        name = d.name
        skill_md = d / "SKILL.md"
        if not skill_md.is_file():
            errors = ["Missing SKILL.md"]
            text = ""
            age_days = 0
        else:
            raw_bytes = skill_md.read_bytes()
            errors = []
            if raw_bytes.startswith(b"\xef\xbb\xbf"):
                errors.append("Contains UTF-8 BOM")
            if b"\r\n" in raw_bytes:
                errors.append("Contains CRLF line endings")
            text = raw_bytes.decode("utf-8", errors="replace")
            errors.extend(validate_skill_content(name, text))
            age_days = max(0, int((now_ts - skill_md.stat().st_mtime) // 86400))

        fm = _parse_frontmatter(_normalize_lf(text)) if text else {}
        usage = usage_map.get(name) or {"mentions": 0, "sessions": 0, "last_used_at": None}
        # Flag stale only when we actually have indexed history and the skill is older than stale_days with 0 mentions.
        is_stale = bool(indexed_sessions >= 5 and age_days >= stale_days and usage.get("mentions", 0) == 0)
        is_drifted = (not sync_in_sync) and (name in drift_output)

        if errors:
            health = "error"
            error_count += 1
        elif is_drifted:
            health = "drifted"
        elif is_stale:
            health = "stale"
            stale_count += 1
        else:
            health = "healthy"

        skills_report.append(
            {
                "name": name,
                "description": fm.get("description") or "",
                "path": str(skill_md),
                "age_days": age_days,
                "mentions": int(usage.get("mentions") or 0),
                "sessions": int(usage.get("sessions") or 0),
                "last_used_at": usage.get("last_used_at"),
                "errors": errors,
                "health": health,
            }
        )

    pending = list_proposals(status="pending", proposals_dir=proposals_dir, home_dir=home_dir)
    return {
        "total_skills": len(skills_report),
        "healthy_count": sum(1 for s in skills_report if s["health"] == "healthy"),
        "stale_count": stale_count,
        "error_count": error_count,
        "in_sync": sync_in_sync,
        "pending_proposals": len(pending),
        "indexed_sessions": indexed_sessions,
        "skills": skills_report,
    }
