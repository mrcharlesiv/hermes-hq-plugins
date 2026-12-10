"""Read-only bridge to the shared Tasks & Ideas database (`hermes-hq-push/tasks.db`, 0.6.0).

Strictly read-only (`mode=ro` + `PRAGMA query_only=ON`). Gracefully degrades to empty results
when the push add-on is not installed, `tasks.db` does not exist, or the file is locked.
"""
from __future__ import annotations

import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

try:
    from . import clock, policy
except ImportError:  # pragma: no cover - loaded via spec_from_file_location
    import importlib.util
    import sys

    def _load(mod_name: str, filename: str):
        existing = sys.modules.get(mod_name)
        if existing is not None:
            return existing
        spec = importlib.util.spec_from_file_location(mod_name, Path(__file__).with_name(filename))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod

    policy = _load("hermes_hq_proactive_policy", "policy.py")
    clock = _load("hermes_hq_proactive_clock", "clock.py")

OPEN_STATUSES = ("open", "working", "ready", "needs_you")
_NORM_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class TaskRow:
    id: str
    title: str
    status: str
    who: str
    bot: str
    due: str
    status_note: str
    priority: int
    updated_at: str
    done_at: str = ""


def _norm(text: str) -> str:
    return _NORM_RE.sub(" ", (text or "").lower()).strip()


def tasks_db_path(explicit: Optional[Path] = None) -> Optional[Path]:
    """Locate the shared `hermes-hq-push/tasks.db` file if present."""
    if explicit is not None:
        p = Path(explicit)
        return p if p.is_file() else None
    env_dir = os.environ.get("HERMES_HQ_PUSH_DATA_DIR")
    if env_dir:
        p = Path(env_dir) / "tasks.db"
        return p if p.is_file() else None
    # Check active HERMES_HOME first (works for isolated tests and single-home setups),
    # then fall back to default ~/.hermes root (shared across profiles).
    candidates: List[Path] = []
    try:
        from hermes_constants import get_default_hermes_root, get_hermes_home

        h = Path(get_hermes_home())
        r = Path(get_default_hermes_root())
        candidates.append(h / "plugin-data" / "hermes-hq-push" / "tasks.db")
        if r != h:
            candidates.append(r / "plugin-data" / "hermes-hq-push" / "tasks.db")
    except Exception:
        hermes_home = os.environ.get("HERMES_HOME")
        if hermes_home:
            candidates.append(Path(hermes_home) / "plugin-data" / "hermes-hq-push" / "tasks.db")
        candidates.append(Path.home() / ".hermes" / "plugin-data" / "hermes-hq-push" / "tasks.db")
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _connect_ro(path: Optional[Path]) -> Optional[sqlite3.Connection]:
    resolved = tasks_db_path(path)
    if resolved is None:
        return None
    try:
        conn = sqlite3.connect(f"file:{resolved.resolve()}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 2000")
        return conn
    except (sqlite3.Error, OSError):
        return None


def _table_cols(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _parse_due(due_str: str) -> Optional[datetime]:
    raw = (due_str or "").strip()
    if not raw:
        return None
    # Plain YYYY-MM-DD dates in tasks.db mean end of workday on the user's clock. [proactivity-080]
    # Checked first: Python 3.11 also parses a bare date as midnight, which hid this rule.
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        try:
            day = datetime.fromisoformat(raw).date()
            return clock.local_day_at(day, clock.WORK_DAY_END)
        except ValueError:
            return None
    return policy.parse_iso(raw)


def _rank_task(row: TaskRow, now_utc: datetime) -> tuple[int, float, int, str]:
    """Lower tuple sorts first: overdue -> due<=48h -> needs_you/ready -> working -> open."""
    due_dt = _parse_due(row.due)
    if due_dt is not None:
        hours = (due_dt - now_utc).total_seconds() / 3600.0
        if hours <= 0:
            return (0, hours, -row.priority, row.id)
        if hours <= 48:
            return (1, hours, -row.priority, row.id)
    if row.status == "needs_you":
        return (2, 0.0, -row.priority, row.id)
    if row.status == "ready":
        return (3, 0.0, -row.priority, row.id)
    if row.status == "working":
        return (4, 0.0, -row.priority, row.id)
    return (5, 0.0, -row.priority, row.id)


def open_tasks(
    profile: str = "default",
    *,
    path: Optional[Path] = None,
    include_all_bots: bool = False,
    limit: int = 40,
    now_utc: Optional[datetime] = None,
) -> List[TaskRow]:
    """Open/active tasks relevant to *profile* (`bot == profile` or `who == 'me'`), sorted by urgency."""
    conn = _connect_ro(path)
    if conn is None:
        return []
    now_utc = now_utc or policy.utc_now()
    prof = (profile or "default").strip() or "default"
    try:
        with closing(conn):
            cols = _table_cols(conn, "tasks")
            if not {"id", "title", "status"}.issubset(cols):
                return []
            sel = [
                "id",
                "title",
                "status",
                "who" if "who" in cols else "'' AS who",
                "COALESCE(bot, '') AS bot" if "bot" in cols else "'' AS bot",
                "COALESCE(due, '') AS due" if "due" in cols else "'' AS due",
                "COALESCE(status_note, '') AS status_note" if "status_note" in cols else "'' AS status_note",
                "COALESCE(priority, 0) AS priority" if "priority" in cols else "0 AS priority",
                "COALESCE(updated_at, '') AS updated_at" if "updated_at" in cols else "'' AS updated_at",
                "COALESCE(done_at, '') AS done_at" if "done_at" in cols else "'' AS done_at",
            ]
            placeholders = ", ".join("?" for _ in OPEN_STATUSES)
            params: List[Any] = list(OPEN_STATUSES)
            where = [f"status IN ({placeholders})"]
            if not include_all_bots and "bot" in cols and "who" in cols:
                where.append("(LOWER(COALESCE(bot, '')) = LOWER(?) OR LOWER(COALESCE(who, '')) = 'me' OR COALESCE(bot, '') = '')")
                params.append(prof)
            order_parts = [
                "CASE status WHEN 'needs_you' THEN 0 WHEN 'ready' THEN 1 WHEN 'working' THEN 2 ELSE 3 END",
            ]
            if "due" in cols:
                order_parts.append("CASE WHEN COALESCE(due, '') <> '' THEN 0 ELSE 1 END")
                order_parts.append("COALESCE(due, '9999') ASC")
            if "priority" in cols:
                order_parts.append("COALESCE(priority, 0) DESC")
            rows = conn.execute(
                f"SELECT {', '.join(sel)} FROM tasks WHERE {' AND '.join(where)} "
                f"ORDER BY {', '.join(order_parts)} LIMIT 250",
                params,
            ).fetchall()
            out = [
                TaskRow(
                    id=str(r["id"]),
                    title=str(r["title"] or "").strip(),
                    status=str(r["status"] or ""),
                    who=str(r["who"] or ""),
                    bot=str(r["bot"] or ""),
                    due=str(r["due"] or ""),
                    status_note=str(r["status_note"] or "").strip(),
                    priority=int(r["priority"] or 0),
                    updated_at=str(r["updated_at"] or ""),
                    done_at=str(r["done_at"] or ""),
                )
                for r in rows
                if str(r["title"] or "").strip()
            ]
            out.sort(key=lambda t: _rank_task(t, now_utc))
            return out[: max(1, int(limit))]
    except sqlite3.Error:
        return []


def recent_done(
    profile: str = "default",
    *,
    days: int = 7,
    path: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
    limit: int = 80,
) -> List[TaskRow]:
    """Tasks completed in the last *days* days."""
    conn = _connect_ro(path)
    if conn is None:
        return []
    now_utc = now_utc or policy.utc_now()
    cutoff = policy.iso_utc(now_utc - timedelta(days=max(1, int(days))))
    try:
        with closing(conn):
            cols = _table_cols(conn, "tasks")
            if not {"id", "title", "status"}.issubset(cols):
                return []
            ts_col = "COALESCE(done_at, updated_at, '')" if "done_at" in cols else "COALESCE(updated_at, '')"
            sel = [
                "id",
                "title",
                "status",
                "who" if "who" in cols else "'' AS who",
                "COALESCE(bot, '') AS bot" if "bot" in cols else "'' AS bot",
                "COALESCE(due, '') AS due" if "due" in cols else "'' AS due",
                "COALESCE(status_note, '') AS status_note" if "status_note" in cols else "'' AS status_note",
                "COALESCE(priority, 0) AS priority" if "priority" in cols else "0 AS priority",
                "COALESCE(updated_at, '') AS updated_at" if "updated_at" in cols else "'' AS updated_at",
                "COALESCE(done_at, '') AS done_at" if "done_at" in cols else "'' AS done_at",
            ]
            where = ["status = 'done'", f"{ts_col} >= ?"]
            params: List[Any] = [cutoff]
            prof = (profile or "default").strip() or "default"
            if "bot" in cols and "who" in cols:
                where.append("(LOWER(COALESCE(bot, '')) = LOWER(?) OR LOWER(COALESCE(who, '')) = 'me' OR COALESCE(bot, '') = '')")
                params.append(prof)
            params.append(max(1, int(limit)))
            rows = conn.execute(
                f"SELECT {', '.join(sel)} FROM tasks WHERE {' AND '.join(where)} ORDER BY {ts_col} DESC LIMIT ?",
                params,
            ).fetchall()
            return [
                TaskRow(
                    id=str(r["id"]),
                    title=str(r["title"] or "").strip(),
                    status="done",
                    who=str(r["who"] or ""),
                    bot=str(r["bot"] or ""),
                    due=str(r["due"] or ""),
                    status_note=str(r["status_note"] or "").strip(),
                    priority=int(r["priority"] or 0),
                    updated_at=str(r["updated_at"] or ""),
                    done_at=str(r["done_at"] or ""),
                )
                for r in rows
                if str(r["title"] or "").strip()
            ]
    except sqlite3.Error:
        return []


def new_ideas(*, path: Optional[Path] = None, limit: int = 40) -> List[str]:
    """Titles currently waiting in `Tasks > Ideas` (`state='new'`) to avoid cross-surface duplicates."""
    conn = _connect_ro(path)
    if conn is None:
        return []
    try:
        with closing(conn):
            cols = _table_cols(conn, "task_ideas")
            if not {"title", "state"}.issubset(cols):
                return []
            rows = conn.execute(
                "SELECT title FROM task_ideas WHERE state='new' ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [str(r["title"]).strip() for r in rows if str(r["title"] or "").strip()]
    except sqlite3.Error:
        return []


def match(title: str, rows: Sequence[TaskRow], *, threshold: float = 0.6) -> Optional[TaskRow]:
    """Return the first matching `TaskRow` by token Jaccard (>= *threshold*) or normalized containment."""
    cand_norm = _norm(title)
    if not cand_norm:
        return None
    for row in rows:
        other_norm = _norm(row.title)
        if not other_norm:
            continue
        if cand_norm == other_norm:
            return row
        if len(cand_norm) >= 12 and len(other_norm) >= 12 and (cand_norm in other_norm or other_norm in cand_norm):
            return row
        if policy.token_similarity(title, row.title) >= threshold:
            return row
    return None


def match_title_strings(title: str, titles: Iterable[str], *, threshold: float = 0.6) -> Optional[str]:
    cand_norm = _norm(title)
    if not cand_norm:
        return None
    for other in titles:
        other_norm = _norm(other)
        if not other_norm:
            continue
        if cand_norm == other_norm:
            return other
        if len(cand_norm) >= 12 and len(other_norm) >= 12 and (cand_norm in other_norm or other_norm in cand_norm):
            return other
        if policy.token_similarity(title, other) >= threshold:
            return other
    return None


def reconcile_loops(
    store: Any,
    profile: str = "default",
    *,
    path: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, int]:
    """Reconcile plugin open loops against `tasks.db` on EVERY delivery route.

    - Matching a recently completed task -> marks loop resolved (`resolved_by='tasks'`).
    - Matching an open task -> records `tasks_match_id` so sweeps skip double-pitching it.
    """
    out = {"resolved": 0, "linked": 0}
    opened = open_tasks(profile, path=path, include_all_bots=True, limit=150, now_utc=now_utc)
    done = recent_done(profile, days=14, path=path, now_utc=now_utc, limit=120)
    if not opened and not done:
        return out
    loops = store.list_loops(status="open", limit=120)
    for lp in loops:
        title = str(lp.get("title") or "")
        if not title:
            continue
        hit_done = match(title, done, threshold=0.6)
        if hit_done is not None:
            store.update_loop(lp["id"], status="resolved", resolved_by="tasks")
            store.log_audit(
                event_type="loop_closed_by_tasks",
                category=str(lp.get("kind") or ""),
                trigger="tasks_link",
                summary=f"Closed from your task list: {lp['title']}",
                outcome="resolved",
                details={"loop_id": lp["id"], "task_id": hit_done.id},
            )
            out["resolved"] += 1
            continue
        hit_open = match(title, opened, threshold=0.6)
        if hit_open is not None and lp.get("tasks_match_id") != hit_open.id:
            store.set_loop_task_match(lp["id"], hit_open.id)
            out["linked"] += 1
        elif hit_open is None and lp.get("tasks_match_id"):
            # Task disappeared or was renamed; clear stale link.
            store.set_loop_task_match(lp["id"], "")
    return out
