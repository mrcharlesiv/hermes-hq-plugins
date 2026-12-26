"""Read-only chat reader for hermes-hq-proactive (0.6.0).

Reads the person's own one-to-one chats from the active Hermes profile's ``state.db`` strictly in
SQLite read-only mode (``mode=ro`` + ``PRAGMA query_only=ON``).

0.6.0 fixes:
* Always includes the bot's canonical ``Bot Chat`` (``title = 'Bot Chat'``, plus its non-subagent
  resume lineage) even when ``hidden = 1`` (Hermes Bot Mode always hides canonical Bot Chats).
  Hidden task threads (``Task: ...``) remain excluded.
* Filters human messages strictly via ``display_kind`` (``NULL``, ``''``, or ``'steer'``) and
  excludes relayed notices, background process completions, and proactive card-tap triggers.
* Pairs assistant turns ONLY after kept human turns (dropping automated cron replies, hidden/failed
  turns, and bare ``[SILENT]`` responses).
* Computes ``settle_minutes`` from the newest **human** message timestamp, so periodic cron
  notifications in ``Bot Chat`` never starve settling.
* Supports integer row-ID watermarking alongside timestamps and reads both active and recently
  compacted non-summary rows so equal-timestamp and compressed turns are never skipped.
* Exposes pure ``read_human_lines(...)`` (never mutates bookmarks) for the Chief-of-Staff packet.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

try:
    from . import clock
except ImportError:
    import importlib.util as _ilu
    import sys

    clock = sys.modules.get("hermes_hq_proactive_clock")   # type: ignore[assignment]
    if clock is None:
        _spec = _ilu.spec_from_file_location("hermes_hq_proactive_clock", Path(__file__).with_name("clock.py"))
        clock = _ilu.module_from_spec(_spec)
        sys.modules["hermes_hq_proactive_clock"] = clock
        _spec.loader.exec_module(clock)

EXCLUDED_SOURCES = frozenset({
    "cron",
    "subagent",
    "oneshot",
    "tool",
    "kanban",
    "system",
    "internal",
    "heartbeat",
    "delegate",
    "background",
    "worker",
    "batch",
    "webhook",
})
SHARED_CHAT_TYPES = ("group", "supergroup", "channel", "room", "forum", "thread", "guild")
LOCAL_SOURCES = frozenset({"", "cli", "tui", "desktop", "acp", "local", "app", "web", "api", "codex-cli"})
PRIVATE_CHAT_TYPES = frozenset({"dm", "private", "direct"})

HUMAN_DISPLAY_KINDS = frozenset({"", "steer"})
SKIP_ASSISTANT_DISPLAY_KINDS = frozenset({"hidden", "failed_turn"})

_INTERNAL_TITLE_PREFIXES = (
    "cron:",
    "[cron]",
    "[system]",
    "[heartbeat]",
    "heartbeat:",
)

_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```", re.M)
_WS_RE = re.compile(r"\s+")
_CARD_MARK_RE = re.compile(r"^\s*\[Hermes HQ proactive\b", re.I)
_PROMISE_RE = re.compile(
    r"\b(?:i['’]?ll|i\s+will|i['’]?m\s+going\s+to|let\s+me)\s+"
    r"(?:check\s+back|follow\s+up|circle\s+back|keep\s+an\s+eye|monitor|watch\s+for|"
    r"let\s+you\s+know|remind\s+you|get\s+back\s+to\s+you|report\s+back|update\s+you)\b",
    re.I,
)

USER_DIGEST_CHARS = 420
ASSISTANT_DIGEST_CHARS = 260
LAST_ANSWER_CHARS = 700   # the newest answer is how things stand now


@dataclass(frozen=True)
class ScannedTurn:
    session_id: str
    session_title: str
    source: str
    role: str
    content: str
    timestamp: float
    message_id: int = 0


@dataclass(frozen=True)
class HumanLine:
    session_id: str
    session_title: str
    role: str
    text: str
    timestamp: float
    is_bot_chat: bool = False


@dataclass(frozen=True)
class ChatScanBundle:
    sessions_scanned: int
    messages_scanned: int
    turns: Tuple[ScannedTurn, ...]
    digest_text: str
    # chat id -> timestamp of the last message read from it; caller saves these when done.
    marks: Mapping[str, float] = field(default_factory=dict)
    # chat id -> integer message id read up to (when messages.id exists).
    id_marks: Mapping[str, int] = field(default_factory=dict)
    more: bool = False
    waiting: int = 0

    @property
    def user_turns(self) -> Tuple[ScannedTurn, ...]:
        return tuple(t for t in self.turns if t.role == "user")

    @property
    def assistant_turns(self) -> Tuple[ScannedTurn, ...]:
        return tuple(t for t in self.turns if t.role == "assistant")

    @property
    def newest_ts(self) -> Optional[float]:
        return max(self.marks.values()) if self.marks else None


EMPTY = ChatScanBundle(sessions_scanned=0, messages_scanned=0, turns=(), digest_text="")


def default_state_db_path() -> Optional[Path]:
    """Return the active profile's ``state.db`` path if present."""
    try:
        from hermes_constants import get_hermes_home

        candidate = Path(get_hermes_home()) / "state.db"
        return candidate if candidate.is_file() else None
    except Exception:
        pass
    hermes_home = os.environ.get("HERMES_HOME")
    base = Path(hermes_home) if hermes_home else (Path.home() / ".hermes")
    candidate = base / "state.db"
    return candidate if candidate.is_file() else None


def _extract_message_text(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    parts = []
                    for item in parsed:
                        if isinstance(item, str):
                            parts.append(item)
                        elif isinstance(item, dict) and item.get("type") == "text":
                            parts.append(str(item.get("text") or ""))
                    return "\n".join(parts).strip()
            except ValueError:
                pass
        return s
    return str(raw).strip()


def _compact_for_digest(text: str, max_chars: int) -> str:
    cleaned = _CODE_FENCE_RE.sub(" [code] ", text)
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1].rstrip() + "…"


def stamp(ts: float) -> str:
    """"Tue Dec 22 19:52": without it "tomorrow" in an old line reads as tomorrow from now."""
    return clock.to_local(datetime.fromtimestamp(ts, tz=timezone.utc)).strftime("%a %b %d %H:%M")


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r[1]) for r in rows}
    except sqlite3.Error:
        return set()


def _is_excluded_session(source: str, title: str) -> bool:
    src = (source or "").strip().lower()
    if src in EXCLUDED_SOURCES:
        return True
    if any(src.startswith(prefix) for prefix in ("cron", "subagent", "worker", "internal")):
        return True
    t_low = (title or "").strip().lower()
    if any(t_low.startswith(p) for p in _INTERNAL_TITLE_PREFIXES):
        return True
    return False


def _is_relayed_notice(text: str) -> bool:
    """A job's output, bot-to-bot message, or system notice handed to the chat; nobody typed it."""
    t = (text or "").lstrip()
    if not t:
        return False
    head = t[:400].lower()
    if head.startswith("message from 🤖") or head.startswith("message from @"):
        return True
    if not t.startswith("["):
        return False
    return (
        "not the user" in head
        or head.startswith("[important: background process ")
        or head.startswith("[important: you are running as a scheduled cron")
        or head.startswith("[cron delivery:")
        or head.startswith("[cronjob ")
        or head.startswith("[context compaction")
        or head.startswith("[your active task list")
        or head.startswith("[system:")
        or head.startswith("[async delegation")
        or head.startswith("[still in progress")
        or head.startswith("[background ")
    )


def _is_human_user_row(role: str, content: str, display_kind: str) -> bool:
    if role != "user":
        return False
    dk = (display_kind or "").strip().lower()
    if dk not in HUMAN_DISPLAY_KINDS:
        return False
    text = (content or "").strip()
    if not text or text.startswith("/"):
        return False
    if _is_relayed_notice(text) or _CARD_MARK_RE.match(text):
        return False
    return True


def _is_private_session_row(source: str, chat_type: str, session_key: str) -> bool:
    src = (source or "").strip().lower()
    ct = (chat_type or "").strip().lower()
    sk = (session_key or "").strip().lower()
    if ct in SHARED_CHAT_TYPES or any(f":{k}:" in sk for k in SHARED_CHAT_TYPES):
        return False
    if ct in PRIVATE_CHAT_TYPES or ":dm:" in sk:
        return True
    return src in LOCAL_SOURCES


def _bot_chat_ids(conn: sqlite3.Connection, s_cols: set[str]) -> set[str]:
    """Session IDs belonging to the canonical unarchived `Bot Chat` (including resume lineage)."""
    if "title" not in s_cols:
        return set()
    archived_cond = "AND COALESCE(archived, 0) = 0" if "archived" in s_cols else ""
    try:
        if "parent_session_id" in s_cols:
            rows = conn.execute(
                f"""
                WITH RECURSIVE bc(id) AS (
                    SELECT id FROM sessions WHERE title = 'Bot Chat' {archived_cond}
                    UNION
                    SELECT s.id FROM sessions s JOIN bc ON s.parent_session_id = bc.id
                    WHERE LOWER(COALESCE(s.source, '')) NOT IN ('subagent', 'cron', 'oneshot', 'kanban', 'worker')
                    {archived_cond}
                )
                SELECT id FROM bc
                """
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT id FROM sessions WHERE title = 'Bot Chat' {archived_cond}"
            ).fetchall()
        return {str(r[0]) for r in rows if r[0]}
    except sqlite3.Error:
        return set()


def _eligible_sessions(
    conn: sqlite3.Connection,
    s_cols: set[str],
    *,
    cutoff_ts: float,
    mode: str = "all",  # "all" | "botchat" | "private"
) -> Tuple[List[Dict[str, Any]], set[str]]:
    """Return `(eligible_rows, botchat_ids)` ordered oldest-active first (for scanning) or newest-first."""
    bc_ids = _bot_chat_ids(conn, s_cols)
    activity_cols = [c for c in ("last_activity_at", "ended_at", "started_at") if c in s_cols]
    activity_expr = (
        f"MAX({', '.join(f'COALESCE({c}, 0)' for c in activity_cols)})"
        if len(activity_cols) > 1
        else activity_cols[0]
    )
    title_col = "COALESCE(title, '') AS title" if "title" in s_cols else "'' AS title"
    ct_col = "COALESCE(chat_type, '') AS chat_type" if "chat_type" in s_cols else "'' AS chat_type"
    sk_col = "COALESCE(session_key, '') AS session_key" if "session_key" in s_cols else "'' AS session_key"
    hidden_col = "COALESCE(hidden, 0) AS hidden" if "hidden" in s_cols else "0 AS hidden"

    excluded_list = sorted(EXCLUDED_SOURCES)
    s_where = [
        f"{activity_expr} >= ?",
        f"LOWER(COALESCE(source, '')) NOT IN ({', '.join('?' for _ in excluded_list)})",
    ]
    params: List[Any] = [cutoff_ts, *excluded_list]
    if "archived" in s_cols:
        s_where.append("COALESCE(archived, 0) = 0")
    if "chat_type" in s_cols:
        s_where.append(f"LOWER(COALESCE(chat_type, '')) NOT IN ({', '.join('?' for _ in SHARED_CHAT_TYPES)})")
        params.extend(SHARED_CHAT_TYPES)
    if "session_key" in s_cols:
        for kind in SHARED_CHAT_TYPES:
            s_where.append("COALESCE(session_key, '') NOT LIKE ?")
            params.append(f"%:{kind}:%")

    # Allow hidden=0 OR canonical Bot Chat IDs (never hidden Task: ... chats).
    if mode == "botchat":
        if not bc_ids:
            return [], bc_ids
        s_where.append(f"id IN ({', '.join('?' for _ in bc_ids)})")
        params.extend(sorted(bc_ids))
    elif mode == "private":
        if "hidden" in s_cols:
            s_where.append("COALESCE(hidden, 0) = 0")
        if bc_ids:
            s_where.append(f"id NOT IN ({', '.join('?' for _ in bc_ids)})")
            params.extend(sorted(bc_ids))
    else:
        if "hidden" in s_cols:
            if bc_ids:
                s_where.append(f"(COALESCE(hidden, 0) = 0 OR id IN ({', '.join('?' for _ in bc_ids)}))")
                params.extend(sorted(bc_ids))
            else:
                s_where.append("COALESCE(hidden, 0) = 0")

    rows = conn.execute(
        f"SELECT id, source, {title_col}, {ct_col}, {sk_col}, {hidden_col}, {activity_expr} AS activity_ts "
        f"FROM sessions WHERE {' AND '.join(s_where)} ORDER BY activity_ts ASC LIMIT 600",
        params,
    ).fetchall()

    out: List[Dict[str, Any]] = []
    for r in rows:
        sid = str(r["id"] or "")
        src = str(r["source"] or "")
        title = str(r["title"] or "").strip()
        if not sid or _is_excluded_session(src, title):
            continue
        if not _is_private_session_row(src, str(r["chat_type"] or ""), str(r["session_key"] or "")):
            continue
        out.append({
            "id": sid,
            "source": src,
            "title": title,
            "activity_ts": float(r["activity_ts"] or 0.0),
            "is_bot_chat": sid in bc_ids,
        })
    return out, bc_ids


def _message_visibility_clauses(m_cols: set[str]) -> List[str]:
    clauses: List[str] = []
    if "active" in m_cols and "compacted" in m_cols:
        clauses.append("(COALESCE(active, 1) = 1 OR COALESCE(compacted, 0) = 1)")
    elif "active" in m_cols:
        clauses.append("COALESCE(active, 1) = 1")
    if "_compressed_summary" in m_cols:
        clauses.append("COALESCE(_compressed_summary, 0) = 0")
    return clauses


def read_recent_chats(
    state_db_path: Optional[Path],
    *,
    lookback_hours: int = 72,
    marks: Optional[Mapping[str, float]] = None,
    id_marks: Optional[Mapping[str, int]] = None,
    now_utc: Optional[datetime] = None,
    settle_minutes: float = 20.0,
    max_sessions: int = 12,
    max_turns_per_session: int = 80,
    max_total_messages: int = 220,
    max_digest_chars: int = 13_000,
    bot_label: str = "",
) -> ChatScanBundle:
    """Read what is new in the person's recent chats (including `Bot Chat`), oldest first."""
    if state_db_path is None:
        return EMPTY
    path = Path(state_db_path)
    if not path.is_file():
        return EMPTY

    known_ts = dict(marks or {})
    known_id = dict(id_marks or {})
    now_dt = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    hours = max(1, min(336, int(lookback_hours)))
    cutoff_ts = (now_dt - timedelta(hours=hours)).timestamp()
    settle_ts = now_dt.timestamp() - max(0.0, float(settle_minutes)) * 60.0

    try:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=3.0)
    except (sqlite3.Error, OSError):
        return EMPTY

    try:
        with closing(conn):
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 2000")

            s_cols = _table_columns(conn, "sessions")
            m_cols = _table_columns(conn, "messages")
            if not {"id", "source", "started_at"}.issubset(s_cols):
                return EMPTY
            if not {"session_id", "role", "content", "timestamp"}.issubset(m_cols):
                return EMPTY

            has_id = "id" in m_cols
            has_dk = "display_kind" in m_cols
            vis = _message_visibility_clauses(m_cols)

            sessions, _ = _eligible_sessions(conn, s_cols, cutoff_ts=cutoff_ts, mode="all")

            id_sel = "id" if has_id else "0 AS id"
            dk_sel = "COALESCE(display_kind, '') AS display_kind" if has_dk else "'' AS display_kind"

            base_where = [
                "session_id = ?",
                "role IN ('user', 'assistant')",
                "content IS NOT NULL",
                "TRIM(content) <> ''",
                *vis,
            ]
            order_col = "id ASC" if has_id else "timestamp ASC"

            sessions_scanned = 0
            total_messages = 0
            waiting = 0
            more = False
            new_marks: Dict[str, float] = {}
            new_id_marks: Dict[str, int] = {}
            turns: List[ScannedTurn] = []
            digest_sections: List[str] = []
            digest_len = 0

            for srow in sessions:
                sid = srow["id"]
                source = srow["source"]
                title = srow["title"]
                activity_ts = srow["activity_ts"]

                since_ts = max(cutoff_ts, float(known_ts.get(sid, 0.0)))
                since_id = int(known_id.get(sid, 0)) if has_id else 0

                if has_id and since_id > 0:
                    cursor_clause = "(id > ? AND timestamp >= ?)"
                    cursor_params: Tuple[Any, ...] = (sid, since_id, cutoff_ts)
                else:
                    cursor_clause = "timestamp > ?"
                    cursor_params = (sid, since_ts)

                # Fetch unread rows (capped slightly above max_turns_per_session to classify human vs machinery).
                room = max_total_messages - total_messages
                if sessions_scanned >= max_sessions or room <= 0 or digest_len >= max_digest_chars - 200:
                    # Peek if this session actually has unread rows before setting `more`.
                    peek = conn.execute(
                        f"SELECT 1 FROM messages WHERE {' AND '.join(base_where)} AND {cursor_clause} LIMIT 1",
                        cursor_params,
                    ).fetchone()
                    if peek is not None:
                        more = True
                        break
                    continue

                fetch_cap = max(max_turns_per_session * 3, 180)
                raw_msgs = conn.execute(
                    f"SELECT {id_sel}, role, content, timestamp, {dk_sel} FROM messages "
                    f"WHERE {' AND '.join(base_where)} AND {cursor_clause} "
                    f"ORDER BY {order_col} LIMIT ?",
                    (*cursor_params, fetch_cap + 1),
                ).fetchall()
                if not raw_msgs:
                    continue

                has_extra_rows = len(raw_msgs) > fetch_cap
                if has_extra_rows:
                    raw_msgs = raw_msgs[:fetch_cap]

                # Separate human turns + their directly paired assistant replies from machinery noise.
                human_timestamps: List[float] = []
                parsed_rows: List[Tuple[int, str, str, float, str, bool]] = []
                for mrow in raw_msgs:
                    mid = int(mrow["id"] or 0)
                    role = str(mrow["role"] or "").strip().lower()
                    ts = float(mrow["timestamp"] or 0.0)
                    dk = str(mrow["display_kind"] or "").strip().lower()
                    text = _extract_message_text(mrow["content"])
                    is_human = _is_human_user_row(role, text, dk)
                    if is_human:
                        human_timestamps.append(ts)
                    parsed_rows.append((mid, role, text, ts, dk, is_human))

                if not human_timestamps:
                    # Only machinery/cron/card-tap rows since bookmark: advance bookmark cleanly and skip!
                    max_ts_seen = max(r[3] for r in parsed_rows)
                    max_id_seen = max(r[0] for r in parsed_rows)
                    if max_ts_seen > since_ts:
                        new_marks[sid] = max_ts_seen
                    if has_id and max_id_seen > since_id:
                        new_id_marks[sid] = max_id_seen
                    if has_extra_rows:
                        more = True
                    continue

                # Settle check on HUMAN timestamps only, so frequent cron notices in Bot Chat never starve it.
                # If ALL unread human turns are fresh, wait for the conversation to settle; otherwise
                # (e.g. a long-running Bot Chat with older unread history + a fresh message), scan all
                # settled turns BEFORE the first fresh human turn now and leave only the fresh tail waiting!
                newest_human = max(human_timestamps)
                if settle_minutes > 0.0 and newest_human > settle_ts:
                    if min(human_timestamps) > settle_ts:
                        waiting += 1
                        continue
                    first_fresh_idx = next(
                        (i for i, r in enumerate(parsed_rows) if r[5] and r[3] > settle_ts),
                        len(parsed_rows),
                    )
                    parsed_rows = parsed_rows[:first_fresh_idx]
                    has_extra_rows = False
                    waiting += 1
                    settled_human_ts = [r[3] for r in parsed_rows if r[5]]
                    if not settled_human_ts:
                        continue
                    newest_human = max(settled_human_ts)

                chat_prefix = f"Teammate @{bot_label} chat" if bot_label else "Chat"
                header = f"--- {chat_prefix} ({source}, {stamp(newest_human)})" + (f": {title[:80]}" if title else "") + " ---"
                kept_lines: List[str] = []
                session_turns: List[ScannedTurn] = []
                section_len = len(header) + 1
                last_ts = since_ts
                last_id = since_id
                cut_short = False
                in_human_turn = False
                limit = min(max_turns_per_session, room)

                for idx_row, (mid, role, text, ts, dk, is_human) in enumerate(parsed_rows):
                    if role == "user":
                        if not is_human:
                            in_human_turn = False
                            last_ts = max(last_ts, ts)
                            last_id = max(last_id, mid)
                            continue
                        in_human_turn = True
                        line = f"USER [{stamp(ts)}]: {_compact_for_digest(text, USER_DIGEST_CHARS)}"
                    else:
                        # Assistant row: only pair with an actual human turn, skip hidden/failed/[SILENT].
                        if not in_human_turn or dk in SKIP_ASSISTANT_DISPLAY_KINDS or text.strip() == "[SILENT]":
                            last_ts = max(last_ts, ts)
                            last_id = max(last_id, mid)
                            continue
                        line = f"ASSISTANT [{stamp(ts)}]: {_compact_for_digest(text, ASSISTANT_DIGEST_CHARS)}"

                    if len(session_turns) >= limit or (
                        digest_len + section_len + len(line) + 1 > max_digest_chars and (kept_lines or digest_sections)
                    ):
                        # Never split a page between a user message and its paired assistant reply:
                        # pop the trailing user row if we stopped right on its assistant reply and have prior rows.
                        if role == "assistant" and len(session_turns) > 1 and session_turns[-1].role == "user":
                            session_turns.pop()
                            kept_lines.pop()
                            last_ts = max(since_ts, max(t.timestamp for t in session_turns))
                            last_id = max(since_id, max(t.message_id for t in session_turns))
                        cut_short = True
                        break

                    kept_lines.append(line)
                    section_len += len(line) + 1
                    session_turns.append(
                        ScannedTurn(
                            session_id=sid,
                            session_title=title,
                            source=source,
                            role=role,
                            content=text[:1500],
                            timestamp=ts,
                            message_id=mid,
                        )
                    )
                    last_ts = max(last_ts, ts)
                    last_id = max(last_id, mid)

                if cut_short or has_extra_rows:
                    more = True
                if last_ts > since_ts:
                    new_marks[sid] = last_ts
                if has_id and last_id > since_id:
                    new_id_marks[sid] = last_id
                if not kept_lines:
                    if cut_short:
                        break
                    continue

                last = session_turns[-1]
                if last.role == "assistant":
                    whole = f"ASSISTANT [{stamp(last.timestamp)}]: {_compact_for_digest(last.content, LAST_ANSWER_CHARS)}"
                    if digest_len + section_len + len(whole) - len(kept_lines[-1]) <= max_digest_chars:
                        section_len += len(whole) - len(kept_lines[-1])
                        kept_lines[-1] = whole

                sessions_scanned += 1
                total_messages += len(session_turns)
                turns.extend(session_turns)
                if any(t.role == "user" for t in session_turns):
                    digest_sections.append(header + "\n" + "\n".join(kept_lines))
                    digest_len += section_len + 2
                if cut_short:
                    break

            return ChatScanBundle(
                sessions_scanned=sessions_scanned,
                messages_scanned=total_messages,
                turns=tuple(turns),
                digest_text="\n\n".join(digest_sections),
                marks=new_marks,
                id_marks=new_id_marks,
                more=more,
                waiting=waiting,
            )
    except (sqlite3.Error, OSError):
        return EMPTY


def read_human_lines(
    state_db_path: Optional[Path],
    *,
    sessions: str = "all",  # "botchat" | "private" | "all"
    since_ts: float = 0.0,
    limit: int = 12,
    max_chars: int = 220,
    include_promises: bool = False,
) -> Tuple[List[HumanLine], List[HumanLine], Optional[float]]:
    """Pure read-only reader for Chief-of-Staff packets (never mutates bookmarks).

    Returns ``(human_lines, bot_promise_lines, newest_human_ts)``.
    """
    if state_db_path is None:
        return [], [], None
    path = Path(state_db_path)
    if not path.is_file():
        return [], [], None

    try:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=2.0)
    except (sqlite3.Error, OSError):
        return [], [], None

    try:
        with closing(conn):
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 2000")

            s_cols = _table_columns(conn, "sessions")
            m_cols = _table_columns(conn, "messages")
            if not {"id", "source", "started_at"}.issubset(s_cols):
                return [], [], None
            if not {"session_id", "role", "content", "timestamp"}.issubset(m_cols):
                return [], [], None

            elig, _ = _eligible_sessions(conn, s_cols, cutoff_ts=max(0.0, float(since_ts)), mode=sessions)
            if not elig:
                return [], [], None

            # Newest sessions first for packet freshness.
            elig.sort(key=lambda r: r["activity_ts"], reverse=True)
            has_dk = "display_kind" in m_cols
            has_id = "id" in m_cols
            dk_sel = "COALESCE(display_kind, '') AS display_kind" if has_dk else "'' AS display_kind"
            vis = _message_visibility_clauses(m_cols)
            order_desc = "id DESC" if has_id else "timestamp DESC"

            human_out: List[HumanLine] = []
            promise_out: List[HumanLine] = []
            newest_human_ts: Optional[float] = None

            for srow in elig[:12]:
                sid = srow["id"]
                title = srow["title"]
                is_bc = bool(srow["is_bot_chat"])
                where = [
                    "session_id = ?",
                    "role IN ('user', 'assistant')",
                    "timestamp >= ?",
                    "content IS NOT NULL",
                    "TRIM(content) <> ''",
                    *vis,
                ]
                if has_dk:
                    # Filter automated notification rows in SQL so busy Bot Chats never hide recent human lines.
                    where.append(
                        "((role = 'user' AND COALESCE(display_kind, '') IN ('', 'steer')) "
                        "OR (role = 'assistant' AND COALESCE(display_kind, '') NOT IN ('hidden', 'failed_turn')))"
                    )
                rows = list(
                    conn.execute(
                        f"SELECT role, content, timestamp, {dk_sel} FROM messages "
                        f"WHERE {' AND '.join(where)} ORDER BY {order_desc} LIMIT 240",
                        (sid, float(since_ts)),
                    ).fetchall()
                )
                rows.reverse()
                in_human = False
                for mrow in rows:
                    role = str(mrow["role"] or "").strip().lower()
                    ts = float(mrow["timestamp"] or 0.0)
                    dk = str(mrow["display_kind"] or "").strip().lower()
                    text = _extract_message_text(mrow["content"])
                    if role == "user":
                        if _is_human_user_row(role, text, dk):
                            in_human = True
                            if newest_human_ts is None or ts > newest_human_ts:
                                newest_human_ts = ts
                            human_out.append(
                                HumanLine(
                                    session_id=sid,
                                    session_title=title,
                                    role="user",
                                    text=_compact_for_digest(text, max_chars),
                                    timestamp=ts,
                                    is_bot_chat=is_bc,
                                )
                            )
                        else:
                            in_human = False
                    elif include_promises and in_human and dk not in SKIP_ASSISTANT_DISPLAY_KINDS and text.strip() != "[SILENT]":
                        if _PROMISE_RE.search(text):
                            promise_out.append(
                                HumanLine(
                                    session_id=sid,
                                    session_title=title,
                                    role="assistant",
                                    text=_compact_for_digest(text, min(max_chars, 160)),
                                    timestamp=ts,
                                    is_bot_chat=is_bc,
                                )
                            )

            human_out.sort(key=lambda x: x.timestamp)
            promise_out.sort(key=lambda x: x.timestamp)
            return human_out[-max(1, int(limit)):], promise_out[-4:], newest_human_ts
    except (sqlite3.Error, OSError):
        return [], [], None


@dataclass(frozen=True)
class BotReport:
    """What a bot said after one of its own scheduled jobs ran, that its owner has not answered."""

    session_title: str
    text: str
    timestamp: float
    job: str = ""


_JOB_OUTPUT_RE = re.compile(r'^\s*\[Cronjob\s+"([^"\n]{1,120})"\s+output\b', re.I)
# Rows the gateway adds in the middle of a turn. They neither start a turn nor show anyone was there.
_MID_TURN_KINDS = frozenset({"process_complete", "model_switch", "async_delegation_complete"})
_MID_TURN_PREFIXES = (
    "[context compaction",
    "[your active task list",
    "[still in progress",
    "[system:",
    "[important: background process ",
    "[async delegation",
)


def _is_mid_turn_row(text: str, display_kind: str) -> bool:
    if (display_kind or "").strip().lower() in _MID_TURN_KINDS:
        return True
    return (text or "").lstrip()[:60].lower().startswith(_MID_TURN_PREFIXES)


def read_unanswered_reports(
    state_db_path: Optional[Path],
    *,
    since_ts: float = 0.0,
    limit: int = 2,
    max_chars: int = 240,
    min_chars: int = 30,
) -> List[BotReport]:
    """What a bot reported after its own scheduled jobs since *since_ts*, with no human reply after it.

    Only a job's output handed to the chat (``[Cronjob "…" output``) starts a report. A reply to
    something its owner typed is left out (they were there and read it), and so is a reply to
    another bot's message (that bot already has the answer). A report stops counting once the owner
    types in that chat again. Read-only; never moves a bookmark.
    """
    if state_db_path is None:
        return []
    path = Path(state_db_path)
    if not path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=2.0)
    except (sqlite3.Error, OSError):
        return []

    try:
        with closing(conn):
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 2000")

            s_cols = _table_columns(conn, "sessions")
            m_cols = _table_columns(conn, "messages")
            if not {"id", "source", "started_at"}.issubset(s_cols):
                return []
            if not {"session_id", "role", "content", "timestamp"}.issubset(m_cols):
                return []

            elig, _ = _eligible_sessions(conn, s_cols, cutoff_ts=max(0.0, float(since_ts)), mode="all")
            if not elig:
                return []
            elig.sort(key=lambda r: r["activity_ts"], reverse=True)

            has_dk = "display_kind" in m_cols
            dk_sel = "COALESCE(display_kind, '') AS display_kind" if has_dk else "'' AS display_kind"
            vis = _message_visibility_clauses(m_cols)
            order_desc = "id DESC" if "id" in m_cols else "timestamp DESC"

            out: List[BotReport] = []
            for srow in elig[:8]:
                where = [
                    "session_id = ?",
                    "role IN ('user', 'assistant')",
                    "timestamp >= ?",
                    "content IS NOT NULL",
                    "TRIM(content) <> ''",
                    *vis,
                ]
                rows = list(
                    conn.execute(
                        f"SELECT role, content, timestamp, {dk_sel} FROM messages "
                        f"WHERE {' AND '.join(where)} ORDER BY {order_desc} LIMIT 240",
                        (srow["id"], float(since_ts)),
                    ).fetchall()
                )
                rows.reverse()
                # Whose turn it is: "" until a job's output arrives, then that job's name.
                # Anything else that opens a turn (the owner, another bot) clears it.
                job: Optional[str] = None
                pending: Optional[BotReport] = None
                for mrow in rows:
                    role = str(mrow["role"] or "").strip().lower()
                    dk = str(mrow["display_kind"] or "").strip().lower()
                    text = _extract_message_text(mrow["content"])
                    if role == "user":
                        stripped = text.strip()
                        started = _JOB_OUTPUT_RE.match(stripped)
                        if started:
                            job = started.group(1).strip()
                        elif _is_mid_turn_row(stripped, dk) or stripped.startswith("/"):
                            pass
                        elif _is_human_user_row(role, text, dk) or _CARD_MARK_RE.match(stripped):
                            job = None
                            pending = None
                        else:
                            job = None
                        continue
                    if job is None or dk in SKIP_ASSISTANT_DISPLAY_KINDS:
                        continue
                    body = text.strip()
                    if body == "[SILENT]" or len(body) < min_chars:
                        continue
                    pending = BotReport(
                        session_title=str(srow["title"] or ""),
                        text=_compact_for_digest(body, max_chars),
                        timestamp=float(mrow["timestamp"] or 0.0),
                        job=job,
                    )
                if pending is not None:
                    out.append(pending)

            out.sort(key=lambda r: r.timestamp)
            return out[-max(1, int(limit)):]
    except (sqlite3.Error, OSError):
        return []


def read_recent_assistant_lines(
    state_db_path: Optional[Path],
    *,
    hours: float = 6.0,
    limit: int = 6,
    max_chars_each: int = 150,
    now_utc: Optional[datetime] = None,
) -> List[str]:
    """Recent non-silent assistant messages in canonical Bot Chat, for anti-duplication.

    Prevents check-ins, evening lookaheads, and radar runs from repeating alerts or
    briefings that this bot (or another scheduled job) already posted in Bot Chat recently.
    Strictly read-only; never mutates bookmarks.
    """
    if state_db_path is None:
        return []
    path = Path(state_db_path)
    if not path.is_file():
        return []
    now_dt = now_utc or datetime.now(timezone.utc)
    cutoff_ts = (now_dt - timedelta(hours=max(0.5, float(hours)))).timestamp()
    try:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=2.0)
    except (sqlite3.Error, OSError):
        return []
    try:
        with closing(conn):
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 2000")
            s_cols = _table_columns(conn, "sessions")
            m_cols = _table_columns(conn, "messages")
            if not {"id", "source", "started_at"}.issubset(s_cols):
                return []
            if not {"session_id", "role", "content", "timestamp"}.issubset(m_cols):
                return []
            elig, _ = _eligible_sessions(conn, s_cols, cutoff_ts=cutoff_ts, mode="botchat")
            if not elig:
                return []
            sids = [str(r["id"]) for r in elig[:6]]
            has_dk = "display_kind" in m_cols
            dk_sel = "COALESCE(display_kind, '') AS display_kind" if has_dk else "'' AS display_kind"
            vis = _message_visibility_clauses(m_cols)
            order_desc = "id DESC" if "id" in m_cols else "timestamp DESC"
            where = [
                f"session_id IN ({', '.join('?' for _ in sids)})",
                "role = 'assistant'",
                "timestamp >= ?",
                "content IS NOT NULL",
                "TRIM(content) <> ''",
                *vis,
            ]
            rows = conn.execute(
                f"SELECT content, timestamp, {dk_sel} FROM messages "
                f"WHERE {' AND '.join(where)} ORDER BY {order_desc} LIMIT 40",
                (*sids, cutoff_ts),
            ).fetchall()
            out: List[str] = []
            seen: set[str] = set()
            for r in rows:
                dk = str(r["display_kind"] or "").strip().lower()
                if dk in SKIP_ASSISTANT_DISPLAY_KINDS:
                    continue
                body = _extract_message_text(r["content"]).strip()
                if not body or body.upper() in ("[SILENT]", "SILENT", "ALERTED") or len(body) < 16:
                    continue
                compact = _compact_for_digest(body, max_chars_each)
                norm = compact.lower()[:80]
                if norm in seen:
                    continue
                seen.add(norm)
                out.append(compact)
                if len(out) >= max(1, int(limit)):
                    break
            out.reverse()
            return out
    except (sqlite3.Error, OSError):
        return []
