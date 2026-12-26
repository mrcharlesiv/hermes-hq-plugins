"""Profile-scoped SQLite store for hermes-hq-proactive (Beta).

All state lives under the active profile's Hermes plugin-data directory so multi-profile
gateways stay strictly isolated. Zero writes occur while the plugin is turned off unless
explicitly triggered by a settings change.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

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


def _gbrain_available() -> bool:
    """True when the local ``gbrain`` CLI is installed on this host (never raises)."""
    try:
        from . import cli_read as _cr
    except ImportError:
        import importlib.util
        import sys

        _cr = sys.modules.get("hermes_hq_proactive_cli_read")
        if _cr is None:
            path = Path(__file__).with_name("cli_read.py")
            if not path.is_file():
                return False
            spec = importlib.util.spec_from_file_location("hermes_hq_proactive_cli_read", path)
            if spec is None or spec.loader is None:
                return False
            _cr = importlib.util.module_from_spec(spec)
            sys.modules["hermes_hq_proactive_cli_read"] = _cr
            spec.loader.exec_module(_cr)
    try:
        return bool(_cr._resolve_binary("gbrain"))
    except Exception:
        return False


def _taste_module():
    """Lazily load `taste.py` whether imported as a package or via spec_from_file_location."""
    try:
        from . import taste as mod
        return mod
    except ImportError:
        import importlib.util
        import sys

        mod_name = "hermes_hq_proactive_taste"
        existing = sys.modules.get(mod_name)
        if existing is not None:
            return existing
        path = Path(__file__).with_name("taste.py")
        if not path.is_file():
            return None
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod


PLUGIN_ID = "hermes-hq-proactive"
REAP_STALE_MINUTES = 15
EVENING_DELIVERY_PREFIX = "evening:"   # [proactivity-080] marks a night-before heads-up in offers.chat_delivery_id
EVENING_ALLOWANCE = 1                  # night-before heads-ups per evening, apart from the extra nudges
UNHIDE_WINDOW_MINUTES = 10
_SCHEDULE_WORDS = {"morning": "morning", "midday": "midday", "evening": "night-before", "radar": "daytime heads-up"}
_SETTINGS_CACHE_TTL_SECONDS = 2.0
_logger = logging.getLogger("hermes-hq-proactive")

DEFAULT_SETTINGS: Dict[str, Any] = {
    "enabled": False,
    "autonomy_mode": "prep",
    "in_turn_enabled": True,
    "loop_radar_enabled": True,
    "idle_sweep_enabled": True,
    "morning_checkin": True,
    "checkin_time": "08:00",
    "checkin_days": "daily",
    "midday_checkin": False,
    "midday_time": "13:00",
    "evening_lookahead": True,
    "evening_time": "20:30",
    "live_radar_hours": 0,
    "scout_tools_enabled": True,
    "gbrain_enabled": False,
    "cli_read_enabled": False,
    "cli_read_programs": ["gh", "gws", "spark"],
    "watch_bots": [],
    "watch_all_bots": True,
    "morning_all_clear": True,
    "pattern_detection_enabled": False,
    "allow_llm_in_sweep": True,
    "scan_recent_chats": True,
    "scan_lookback_hours": 72,
    "finds_go_to": "chat",
    "chat_lookup": True,
    "daily_message_budget": 1,
    "ideas_inbox": True,
    "daily_offer_budget": 6,
    "daily_interrupt_budget": 2,
    "quiet_start": "22:00",
    "quiet_end": "08:00",
    "stale_waiting_days": 3,
    "max_context_loops": 3,
    "focus_note": "",
    "skip_note": "",
    "disabled_categories": [],
    # [proactivity-080] "" or an ISO time with offset: until then nothing is posted (it keeps track).
    "paused_until": "",
}

# [proactivity-080] watch_bots and paused_until are mirrored now, so they follow the one rule every
# other setting does (an edit in config.yaml, or on Hermes's own settings screen, sticks after the
# app touched it). paused_until is saved there as a time, never as the word "tomorrow".
_CONFIG_MIRROR_KEYS = frozenset(
    k for k in DEFAULT_SETTINGS
    if k not in (
        "disabled_categories",
        "cli_read_programs",
        "chat_lookup",
        "ideas_inbox",
        "loop_radar_enabled",
        "daily_offer_budget",
        "daily_interrupt_budget",
    )
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS loops (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT 'user',
    counterparty TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    priority INTEGER NOT NULL DEFAULT 2,
    due_at TEXT,
    check_after TEXT,
    snoozed_until TEXT,
    source_session TEXT NOT NULL DEFAULT '',
    topic_key TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL,
    prep_artifact TEXT NOT NULL DEFAULT '',
    prep_updated_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_loops_status ON loops(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_loops_fingerprint ON loops(fingerprint);

CREATE TABLE IF NOT EXISTS offers (
    id TEXT PRIMARY KEY,
    loop_id TEXT,
    category TEXT NOT NULL,
    tier INTEGER NOT NULL DEFAULT 1,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    draft_content TEXT NOT NULL DEFAULT '',
    suggested_action TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.7,
    status TEXT NOT NULL DEFAULT 'pending',
    fingerprint TEXT NOT NULL,
    source_session TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    answered_at TEXT,
    snoozed_until TEXT,
    expires_at TEXT,
    cooldown_until TEXT
);
CREATE INDEX IF NOT EXISTS idx_offers_status ON offers(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_offers_fingerprint ON offers(fingerprint);

CREATE TABLE IF NOT EXISTS watches (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    condition_json TEXT NOT NULL DEFAULT '{}',
    last_state TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    cooldown_hours REAL NOT NULL DEFAULT 12.0,
    last_triggered_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS patterns (
    id TEXT PRIMARY KEY,
    fingerprint TEXT UNIQUE NOT NULL,
    intent_label TEXT NOT NULL,
    sample_prompt TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    sessions_json TEXT NOT NULL DEFAULT '[]',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    suggested_offer_id TEXT,
    dismissed INTEGER NOT NULL DEFAULT 0
);

-- [proactivity-080] No longer written: per-kind counts come from the offers themselves. Kept so an
-- older database opens as it is; Start Over still clears it.
CREATE TABLE IF NOT EXISTS calibration (
    category TEXT PRIMARY KEY,
    accepted INTEGER NOT NULL DEFAULT 0,
    edited INTEGER NOT NULL DEFAULT 0,
    snoozed INTEGER NOT NULL DEFAULT 0,
    dismissed INTEGER NOT NULL DEFAULT 0,
    ignored INTEGER NOT NULL DEFAULT 0,
    consecutive_dismissals INTEGER NOT NULL DEFAULT 0,
    threshold REAL NOT NULL DEFAULT 0.55,
    cooldown_multiplier REAL NOT NULL DEFAULT 1.0,
    auto_paused_until TEXT,
    last_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_marks (
    session_id TEXT PRIMARY KEY,
    last_ts REAL NOT NULL,
    last_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deck_tasks (
    card_id TEXT PRIMARY KEY,
    offer_id TEXT,
    loop_id TEXT,
    category TEXT NOT NULL DEFAULT 'prepared_draft',
    icon TEXT NOT NULL DEFAULT 'lightbulb',
    title TEXT NOT NULL,
    pitch TEXT NOT NULL,
    action_prompt TEXT NOT NULL DEFAULT '',
    topic_key TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    checkin_id TEXT,
    expires_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    answered_at TEXT,
    executed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_deck_tasks_status ON deck_tasks(status, created_at DESC);

CREATE TABLE IF NOT EXISTS checkins (
    id TEXT PRIMARY KEY,
    slot TEXT NOT NULL,
    local_date TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT 'cron',
    session_id TEXT NOT NULL DEFAULT '',
    turn_id TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    outcome TEXT NOT NULL DEFAULT '',
    tool_calls INTEGER NOT NULL DEFAULT 0,
    blocked_calls INTEGER NOT NULL DEFAULT 0,
    card_ids_json TEXT NOT NULL DEFAULT '[]',
    packet_chars INTEGER NOT NULL DEFAULT 0,
    packet_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_checkins_turn ON checkins(turn_id);
CREATE INDEX IF NOT EXISTS idx_checkins_date ON checkins(local_date, slot);

CREATE TABLE IF NOT EXISTS taste (
    topic_key TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    shown INTEGER NOT NULL DEFAULT 0,
    started INTEGER NOT NULL DEFAULT 0,
    hidden INTEGER NOT NULL DEFAULT 0,
    ignored INTEGER NOT NULL DEFAULT 0,
    consecutive_hides INTEGER NOT NULL DEFAULT 0,
    last_shown_at TEXT,
    last_started_at TEXT,
    last_hidden_at TEXT,
    suppressed_until TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hand_offs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    context TEXT NOT NULL,
    delivery_id TEXT NOT NULL DEFAULT '',
    turn_id TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    used_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_hand_offs_turn ON hand_offs(turn_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id TEXT PRIMARY KEY,
    at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    tier INTEGER NOT NULL DEFAULT 0,
    trigger TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT '',
    tokens_used INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at DESC);
"""

# Columns added after 0.2.0, as (table, column, definition). Added to an older database in place.
_ADDED_COLUMNS = (
    ("offers", "idea_id", "TEXT"),
    ("offers", "delivered_to", "TEXT NOT NULL DEFAULT ''"),
    ("offers", "said_at", "TEXT"),
    ("offers", "chat_delivery_id", "TEXT"),
    ("offers", "act_by", "TEXT"),
    ("loops", "resolved_by", "TEXT NOT NULL DEFAULT ''"),
    ("loops", "moved_up_at", "TEXT"),
    ("loops", "tasks_match_id", "TEXT"),
    ("settings", "mirrored", "INTEGER NOT NULL DEFAULT 1"),
    ("scan_marks", "last_id", "INTEGER NOT NULL DEFAULT 0"),
    ("deck_tasks", "topic_key", "TEXT NOT NULL DEFAULT ''"),
    ("deck_tasks", "source", "TEXT NOT NULL DEFAULT ''"),
    ("deck_tasks", "checkin_id", "TEXT"),
    ("deck_tasks", "expires_at", "TEXT"),
    ("deck_tasks", "executed_at", "TEXT"),
    ("hand_offs", "tool_calls", "INTEGER NOT NULL DEFAULT 0"),
    ("hand_offs", "blocked_calls", "INTEGER NOT NULL DEFAULT 0"),
    ("hand_offs", "deck_calls", "INTEGER NOT NULL DEFAULT 0"),
)


def _day(iso: str) -> Any:
    return clock.to_local(policy.parse_iso(iso)).date()


def _moved_up(conn: sqlite3.Connection, loop: Mapping[str, Any], new: Optional[str]) -> bool:
    """The date is now an earlier day than it was: news, so what was said about it no longer holds it back."""
    if not (policy.parse_iso(loop["due_at"]) and policy.parse_iso(new)) or _day(new) >= _day(loop["due_at"]):
        return False
    conn.execute("UPDATE offers SET status='expired', cooldown_until=NULL WHERE loop_id=? "
                 "AND status IN ('pending', 'expired') AND delivered_to != 'ideas'", (loop["id"],))
    return True


_DB_LOCKS: Dict[str, threading.RLock] = {}
_DB_LOCKS_GUARD = threading.Lock()
_SCHEMA_READY: set[str] = set()   # database files whose tables this process has already checked


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve(strict=False))
    with _DB_LOCKS_GUARD:
        return _DB_LOCKS.setdefault(key, threading.RLock())


def resolve_data_dir(explicit: Optional[Path] = None) -> Path:
    """Resolve the active profile's plugin-data directory for hermes-hq-proactive."""
    if explicit is not None:
        return Path(explicit)
    try:
        from hermes_cli.plugins_state import PluginState

        return PluginState(PLUGIN_ID).data_dir
    except Exception:
        pass
    hermes_home = os.environ.get("HERMES_HOME")
    base = Path(hermes_home) if hermes_home else (Path.home() / ".hermes")
    return base / "plugin-data" / PLUGIN_ID


def _read_hermes_plugin_config() -> Dict[str, Any]:
    """``plugins.entries.hermes-hq-proactive.settings`` from config.yaml, or ``{}``."""
    try:
        from hermes_cli.config import load_config_readonly

        node: Any = load_config_readonly() or {}
        for part in ("plugins", "entries", PLUGIN_ID):
            node = node.get(part) if isinstance(node, Mapping) else None
        if not isinstance(node, Mapping):
            return {}
        raw = node.get("settings")
        if not isinstance(raw, Mapping):
            raw = node.get("config")
        return dict(raw) if isinstance(raw, Mapping) else {}
    except Exception:
        return {}


def _write_hermes_plugin_setting(key: str, value: Any) -> bool:
    """Best-effort copy of one setting to Hermes config.yaml. True when it was written."""
    if key not in _CONFIG_MIRROR_KEYS or not key.isidentifier():
        return False
    try:
        from hermes_cli.plugins_state import save_plugin_setting

        save_plugin_setting(PLUGIN_ID, (key,), value)
        return True
    except Exception:
        return False


# [proactivity-080] 0.5's names for the morning check-in. They are no longer settings: a PATCH (or a
# config.yaml) that still uses them is read as the 0.6 name, unless that name is given too.
LEGACY_ALIASES = {"daily_brief_enabled": "morning_checkin", "brief_hour": "checkin_time"}


def _fold_aliases(patch: Mapping[str, Any], *, strict: bool = True) -> Dict[str, Any]:
    """Map ``daily_brief_enabled``/``brief_hour`` onto ``morning_checkin``/``checkin_time``.

    ``strict=False`` is for reading config.yaml: an old key it can't read is left out (so one bad
    leftover value never stops every settings read), instead of refusing the whole patch."""
    out = {k: v for k, v in patch.items() if k not in LEGACY_ALIASES}
    for old, new in LEGACY_ALIASES.items():
        if old not in patch or new in out:
            continue
        val = patch[old]
        if old == "brief_hour":
            try:
                val = f"{max(0, min(23, int(val))):02d}:00"
            except (TypeError, ValueError):
                if not strict:
                    _logger.debug("proactive store: ignoring unreadable legacy brief_hour %r", val)
                    continue
                raise ValueError("brief_hour must be a whole hour from 0 to 23") from None
        out[new] = val
    return out


def _migrate_alias_rows(conn: sqlite3.Connection) -> None:
    """Rewrite saved 0.5 alias rows as their 0.6 names (a saved 0.6 name wins), then drop them."""
    rows = {
        str(r["key"]): r
        for r in conn.execute(
            "SELECT key, value_json, updated_at, mirrored FROM settings WHERE key IN (?, ?, ?, ?)",
            (*LEGACY_ALIASES, *LEGACY_ALIASES.values()),
        ).fetchall()
    }
    for old, new in LEGACY_ALIASES.items():
        row = rows.get(old)
        if row is None or new in rows:
            continue
        try:
            folded = _fold_aliases({old: json.loads(row["value_json"])})
        except (ValueError, TypeError):
            continue
        value = folded[new] if new != "morning_checkin" else bool(folded[new])
        conn.execute(
            "INSERT INTO settings(key, value_json, updated_at, mirrored) VALUES (?, ?, ?, ?)",
            (new, json.dumps(value), row["updated_at"], int(row["mirrored"] or 0)),
        )
    conn.execute("DELETE FROM settings WHERE key IN (?, ?)", tuple(LEGACY_ALIASES))


# [proactivity-080] Shown once in History when an old 0.3 setting would have stopped check-ins.
IDEAS_INBOX_MIGRATED_LINE = (
    "Kept your check-ins on: Where It Tells You is now the chat. In 0.8 \u201cOnly on the Proactivity "
    "page\u201d also stops check-ins, and an old setting had picked it for you. Pick it again if you "
    "want nothing posted in chat."
)


def _migrate_ideas_inbox_row(conn: sqlite3.Connection) -> None:
    """0.3's ``ideas_inbox: false`` (finds stay off Tasks \u203a Ideas) was read as "Only on the
    Proactivity page" until a place was picked. From 0.8 that place stops check-ins as well, which
    nobody with the old switch asked for. Save the chat as their place once, and say so in History."""
    rows = {
        str(r["key"]): r
        for r in conn.execute(
            "SELECT key, value_json, mirrored FROM settings WHERE key IN ('ideas_inbox', 'finds_go_to')"
        ).fetchall()
    }
    old = rows.get("ideas_inbox")
    if old is None or "finds_go_to" in rows:
        return
    try:
        if json.loads(old["value_json"]) is not False:
            return
    except ValueError:
        return
    now_iso = policy.iso_utc()
    conn.execute(
        "INSERT INTO settings(key, value_json, updated_at, mirrored) VALUES ('finds_go_to', ?, ?, 0)",
        (json.dumps("chat"), now_iso),
    )
    conn.execute(
        "INSERT INTO audit_log(id, at, event_type, category, tier, trigger, summary, outcome, tokens_used, "
        "cost_usd, details_json) VALUES (?, ?, 'settings_migrated', '', 0, 'upgrade', ?, 'chat', 0, NULL, ?)",
        (f"au_{uuid.uuid4().hex[:12]}", now_iso, IDEAS_INBOX_MIGRATED_LINE,
         json.dumps({"finds_go_to": "chat", "from": "ideas_inbox"})),
    )


def _sanitize_settings_patch(patch: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate and coerce incoming settings fields cleanly."""
    clean: Dict[str, Any] = {}
    for key, val in _fold_aliases(patch).items():
        if key not in DEFAULT_SETTINGS:
            continue
        if key in (
            "enabled",
            "in_turn_enabled",
            "loop_radar_enabled",
            "idle_sweep_enabled",
            "morning_checkin",
            "midday_checkin",
            "evening_lookahead",
            "scout_tools_enabled",
            "gbrain_enabled",
            "cli_read_enabled",
            "watch_all_bots",
            "morning_all_clear",
            "pattern_detection_enabled",
            "allow_llm_in_sweep",
            "scan_recent_chats",
            "ideas_inbox",
            "chat_lookup",
        ):
            clean[key] = bool(val)
        elif key == "checkin_days":
            days = str(val or "daily").strip().lower()
            if days not in policy.CHECKIN_DAYS:
                raise ValueError(f"checkin_days must be one of {', '.join(policy.CHECKIN_DAYS)}")
            clean[key] = days
        elif key in ("checkin_time", "midday_time", "evening_time"):
            hh, mm = policy.parse_hhmm(str(val), (-1, -1))
            if hh < 0:
                raise ValueError(f"{key} must be HH:MM (24-hour)")
            clean[key] = f"{hh:02d}:{mm:02d}"
        elif key == "watch_bots":
            if not isinstance(val, list):
                raise ValueError("watch_bots must be a list")
            clean[key] = [str(b).strip()[:60] for b in val if str(b).strip()][:12]
        elif key == "cli_read_programs":
            if not isinstance(val, list):
                raise ValueError("cli_read_programs must be a list")
            clean[key] = sorted({str(p).strip().lower() for p in val if str(p).strip().lower() in ("gh", "gws", "spark")})
        elif key == "finds_go_to":
            place = str(val or "").strip().lower()
            if place not in policy.FIND_PLACES:
                raise ValueError(f"finds_go_to must be one of {', '.join(policy.FIND_PLACES)}")
            clean[key] = place
        elif key == "daily_message_budget":
            clean[key] = max(0, min(10, int(val)))
        elif key == "scan_lookback_hours":
            clean[key] = max(1, min(336, int(val)))
        elif key == "autonomy_mode":
            mode = str(val or "").strip().lower()
            if mode not in policy.AUTONOMY_MODES:
                raise ValueError(f"autonomy_mode must be one of {', '.join(policy.AUTONOMY_MODES)}")
            clean[key] = mode
        elif key == "daily_offer_budget":
            clean[key] = max(0, min(30, int(val)))
        elif key == "daily_interrupt_budget":
            clean[key] = max(0, min(10, int(val)))
        elif key == "live_radar_hours":
            hrs = int(val)
            if hrs not in (0, 2, 3, 4):
                raise ValueError("live_radar_hours must be 0, 2, 3, or 4")
            clean[key] = hrs
        elif key == "stale_waiting_days":
            clean[key] = max(1, min(30, int(val)))
        elif key == "max_context_loops":
            clean[key] = max(0, min(8, int(val)))
        elif key in ("quiet_start", "quiet_end"):
            hh, mm = policy.parse_hhmm(str(val), (-1, -1))
            if hh < 0:
                raise ValueError(f"{key} must be HH:MM (24-hour)")
            clean[key] = f"{hh:02d}:{mm:02d}"
        elif key in ("focus_note", "skip_note"):
            clean[key] = str(val or "").strip()[:600]
        elif key == "disabled_categories":
            if not isinstance(val, list):
                raise ValueError("disabled_categories must be a list")
            clean[key] = sorted({str(c).strip() for c in val if str(c).strip() in policy.OFFER_CATEGORIES})
        elif key == "paused_until":
            clean[key] = _pause_value(val)
    return clean


def _pause_value(val: Any) -> str:
    """[proactivity-080] ``"tomorrow"`` is the next local midnight on the Hermes clock; an ISO time is
    kept with its offset (no offset reads as the Hermes clock); ``""`` resumes."""
    raw = str(val or "").strip()
    if not raw:
        return ""
    if raw.lower() == "tomorrow":
        return clock.next_midnight(clock.to_local(policy.utc_now())).isoformat(timespec="seconds")
    when = policy.parse_iso(raw)
    if when is None:
        raise ValueError("paused_until must be 'tomorrow', an ISO date and time, or empty")
    if when <= policy.utc_now():
        return ""
    return clock.to_local(when).isoformat(timespec="seconds")


def _expire_pause(settings: Dict[str, Any]) -> Dict[str, Any]:
    """[proactivity-080] A pause that has ended reads as "" (never as a date in the past)."""
    if settings.get("paused_until") and pause_active(settings) is None:
        settings["paused_until"] = ""
    return settings


def _inbox_with_where(inbox: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """[proactivity-080] ``inbox.where`` names where a find really goes (``goes_to``), for the app."""
    if inbox is None:
        return None
    out = dict(inbox)
    out.setdefault("where", out.get("goes_to"))
    return out


def pause_active(settings: Mapping[str, Any], now: Optional[datetime] = None) -> Optional[datetime]:
    """[proactivity-080] When the pause ends (UTC), or None when it is not paused."""
    until = policy.parse_iso(str(settings.get("paused_until") or ""))
    if until is None or until <= (now or policy.utc_now()):
        return None
    return until


# A setting, as the Activity list names it.
_SETTING_WORDS = {
    "enabled": "Proactivity",
    "autonomy_mode": "how much it does",
    "in_turn_enabled": "going one step further in chats",
    "loop_radar_enabled": "keeping track of what is left open",
    "idle_sweep_enabled": "the hourly check",
    "morning_checkin": "the morning check-in",
    "checkin_time": "morning check-in time",
    "checkin_days": "active days",
    "midday_checkin": "the midday check-in",
    "midday_time": "midday check-in time",
    "evening_lookahead": "the night-before heads-up",
    "evening_time": "night-before heads-up time",
    "live_radar_hours": "daytime heads-ups",
    "scout_tools_enabled": "reading connected apps during check-ins",
    "gbrain_enabled": "reading your GBrain knowledge base during check-ins",
    "cli_read_enabled": "reading mail and calendar directly",
    "cli_read_programs": "allowed read-only CLI tools",
    "watch_bots": "watched teammate bots",
    "watch_all_bots": "reading your other bots",
    "morning_all_clear": "the morning all-clear line",
    "pattern_detection_enabled": "noticing repeated requests",
    "allow_llm_in_sweep": "letting the check use a model",
    "scan_recent_chats": "reading your recent chats",
    "scan_lookback_hours": "hours of chats read the first time",
    "ideas_inbox": "sending suggestions to Tasks › Ideas",
    "finds_go_to": "what it does with a find",
    "chat_lookup": "looking things up before it messages you",
    "daily_message_budget": "extra nudges a day",
    "daily_offer_budget": "most finds a day",
    "daily_interrupt_budget": "most Time-sensitive ones a day",
    "quiet_start": "quiet hours start",
    "quiet_end": "quiet hours end",
    "stale_waiting_days": "days before a nudge",
    "max_context_loops": "open items mentioned per message",
    "focus_note": "what to watch for",
    "skip_note": "what to leave alone",
    "paused_until": "paused until",
}
_MODE_WORDS = {"observe": "only keep track", "prep": "keep track and speak up", "full": "speak up, overdue ones first"}
_PLACE_WORDS = {"chat": "message you in the bot's chat", "ideas": "send it to Tasks › Ideas", "page": "only on the Proactivity page"}


def _setting_words(key: str, value: Any) -> str:
    """One changed setting in plain words: "Proactivity on", "most suggestions a day 4"."""
    name = _SETTING_WORDS.get(key, key.replace("_", " "))
    if isinstance(value, bool):
        return f"{name} {'on' if value else 'off'}"
    if key == "autonomy_mode":
        return f"{name}: {_MODE_WORDS.get(str(value), str(value))}"
    if key == "finds_go_to":
        return f"{name}: {_PLACE_WORDS.get(str(value), str(value))}"
    if key == "live_radar_hours":
        return f"{name} off" if int(value or 0) == 0 else f"{name} every {int(value)} hours"
    if key in ("focus_note", "skip_note"):
        return f"{name} {'set' if str(value).strip() else 'cleared'}"
    if key == "paused_until":
        until = policy.parse_iso(str(value or ""))
        if until is None:
            return "resumed"
        local = clock.to_local(until)
        if local.hour == 0 and local.minute == 0 and local.date() == (clock.to_local(policy.utc_now()) + timedelta(days=1)).date():
            return "paused until tomorrow"
        return f"paused until {local.strftime('%a %b %d, %I:%M %p').replace(' 0', ' ')}"
    return f"{name} {value}"


class ProactiveStore:
    """Thread-safe SQLite store for one Hermes profile."""

    def __init__(
        self,
        data_dir: Optional[Path] = None,
        *,
        sync_hermes_config: bool = True,
        state_db_path: Optional[Path] = None,
    ) -> None:
        self._explicit_dir = Path(data_dir) if data_dir is not None else None
        self._sync_hermes_config = sync_hermes_config
        self._state_db_path = Path(state_db_path) if state_db_path is not None else None
        self._settings_cache_lock = threading.Lock()
        self._settings_cache: Optional[Tuple[Tuple[bool, int, int], float, Dict[str, Any]]] = None

    def clear_settings_cache(self) -> None:
        with self._settings_cache_lock:
            self._settings_cache = None

    def _db_stat_key(self) -> Tuple[bool, int, int]:
        try:
            st = self.db_path.stat()
            return (True, int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return (False, 0, 0)

    def resolve_state_db_path(self) -> Optional[Path]:
        """Return the active profile's ``state.db`` path for read-only scanning, or None."""
        if self._state_db_path is not None:
            return self._state_db_path if self._state_db_path.is_file() else None
        if not self._sync_hermes_config:
            # Isolated/test stores (sync_hermes_config=False) never implicitly read host ~/.hermes/state.db.
            return None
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

    def get_meta(self, key: str) -> Optional[str]:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
                return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)),
                )
                conn.commit()

    @property
    def data_dir(self) -> Path:
        return resolve_data_dir(self._explicit_dir)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "proactive.db"

    def _connect(self, *, create: bool = True) -> Optional[sqlite3.Connection]:
        path = self.db_path
        if not create and not path.exists():
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        key = str(path.resolve(strict=False))
        fresh = not path.exists()
        conn = sqlite3.connect(str(path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        if fresh or key not in _SCHEMA_READY:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA_SQL)
            # Acquire SQLite RESERVED write lock BEFORE inspecting columns or migration flag
            # so concurrent processes never race on ALTER TABLE or double-count taste backfill.
            conn.execute("BEGIN IMMEDIATE")
            try:
                for table, column, definition in _ADDED_COLUMNS:
                    have = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                    if column not in have:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                # One-time 0.6 migration: backfill taste from deck_tasks and retire zombie offers/cards.
                mig = conn.execute("SELECT value FROM meta WHERE key='migrated_0_6'").fetchone()
                if mig is None:
                    now_iso = policy.iso_utc()
                    conn.execute(
                        "UPDATE offers SET status='expired', answered_at=? "
                        "WHERE status='pending' AND delivered_to IN ('', 'deck')",
                        (now_iso,),
                    )
                    cutoff_72 = policy.iso_utc(policy.utc_now() - timedelta(hours=72))
                    conn.execute(
                        "UPDATE deck_tasks SET status='expired', answered_at=? "
                        "WHERE status='pending' AND created_at < ?",
                        (now_iso, cutoff_72),
                    )
                    taste_mod = _taste_module()
                    prior_cards = conn.execute(
                        "SELECT title, category, status, answered_at, created_at FROM deck_tasks "
                        "WHERE status IN ('started', 'hidden') AND TRIM(title) <> ''"
                    ).fetchall()
                    for card in prior_cards:
                        if taste_mod is not None:
                            tkey = taste_mod.topic_key(str(card["title"] or ""), category=str(card["category"] or ""))
                        else:
                            toks = sorted(policy.significant_tokens(str(card["title"] or "")))
                            tkey = "|".join(toks[:4]) if toks else f"cat:{card['category'] or 'general'}:legacy"
                        st_val = str(card["status"])
                        ts_val = str(card["answered_at"] or card["created_at"] or now_iso)
                        if st_val == "started":
                            conn.execute(
                                "INSERT INTO taste(topic_key, label, category, shown, started, hidden, ignored, "
                                "consecutive_hides, last_started_at, updated_at) VALUES (?, ?, ?, 1, 1, 0, 0, 0, ?, ?) "
                                "ON CONFLICT(topic_key) DO UPDATE SET started=taste.started+1, consecutive_hides=0, "
                                "last_started_at=excluded.last_started_at, suppressed_until=NULL, updated_at=excluded.updated_at",
                                (tkey[:120], str(card["title"])[:100], str(card["category"] or "")[:40], ts_val, now_iso),
                            )
                        else:
                            sup_until = policy.iso_utc(policy.utc_now() + timedelta(days=7))
                            conn.execute(
                                "INSERT INTO taste(topic_key, label, category, shown, started, hidden, ignored, "
                                "consecutive_hides, last_hidden_at, suppressed_until, updated_at) VALUES (?, ?, ?, 1, 0, 1, 0, 1, ?, ?, ?) "
                                "ON CONFLICT(topic_key) DO UPDATE SET hidden=taste.hidden+1, consecutive_hides=taste.consecutive_hides+1, "
                                "last_hidden_at=excluded.last_hidden_at, suppressed_until=excluded.suppressed_until, updated_at=excluded.updated_at",
                                (tkey[:120], str(card["title"])[:100], str(card["category"] or "")[:40], ts_val, sup_until, now_iso),
                            )
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES ('migrated_0_6', '1') "
                        "ON CONFLICT(key) DO UPDATE SET value='1'"
                    )
                # [proactivity-080] One-time: 0.5's daily_brief_enabled/brief_hour become the
                # morning_checkin/checkin_time they were kept in step with, then they are gone.
                if conn.execute("SELECT value FROM meta WHERE key='migrated_0_8'").fetchone() is None:
                    _migrate_alias_rows(conn)
                    _migrate_ideas_inbox_row(conn)
                    # [proactivity-080] Before 0.8 a third Hide made a topic hidden for good by itself;
                    # nobody asked for "never". Those topics now rest 30 days from the upgrade instead,
                    # so only a "never" said from 0.8 on is permanent.
                    conn.execute(
                        "UPDATE taste SET suppressed_until=?, updated_at=? WHERE suppressed_until LIKE '9999%'",
                        (policy.iso_utc(policy.utc_now() + timedelta(days=30)), policy.iso_utc()),
                    )
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES ('migrated_0_8', '1') "
                        "ON CONFLICT(key) DO UPDATE SET value='1'"
                    )
                if conn.execute("SELECT value FROM meta WHERE key='migrated_0_9'").fetchone() is None:
                    # Up to 0.8 every calendar event was saved with priority 1. That now means "cannot wait".
                    conn.execute("UPDATE loops SET priority=2 WHERE priority=1 AND kind='pre_event' AND source_session != 'dashboard'")
                    conn.execute("INSERT INTO meta(key, value) VALUES ('migrated_0_9', '1') ON CONFLICT(key) DO UPDATE SET value='1'")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            _SCHEMA_READY.add(key)
        return conn

    # ── Settings ───────────────────────────────────────────────────────────────

    def get_settings(self) -> Dict[str, Any]:
        """The settings in force. One rule, per setting: a value saved here that also reached
        config.yaml follows config.yaml (so an edit there or with the Hermes CLI sticks); a value
        that never reached it is kept from here; anything else is the default."""
        stat_key = self._db_stat_key()
        now_mono = time.monotonic()
        with self._settings_cache_lock:
            cached = self._settings_cache
            if (
                cached is not None
                and cached[0] == stat_key
                and (not self._sync_hermes_config or (now_mono - cached[1]) < _SETTINGS_CACHE_TTL_SECONDS)
            ):
                return _expire_pause(dict(cached[2]))

        merged = dict(DEFAULT_SETTINGS)
        db_vals: Dict[str, Any] = {}
        unmirrored: set[str] = set()
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is not None:
                with closing(conn):
                    for row in conn.execute("SELECT key, value_json, mirrored FROM settings").fetchall():
                        try:
                            db_vals[row["key"]] = json.loads(row["value_json"])
                        except ValueError:
                            continue
                        if not int(row["mirrored"] or 0):
                            unmirrored.add(row["key"])

        chosen = set()
        for k, v in db_vals.items():
            if k in DEFAULT_SETTINGS:
                merged[k] = v
                chosen.add(k)
        if self._sync_hermes_config:
            # [proactivity-080] Lenient: a bad leftover brief_hour in config.yaml is skipped, like any bad value.
            for k, v in _fold_aliases(_read_hermes_plugin_config(), strict=False).items():
                if k not in DEFAULT_SETTINGS or k in unmirrored:
                    continue
                if k == "paused_until" and str(v or "").strip().lower() == "tomorrow":
                    # A word, not a time: read every time, it would never end. The app and
                    # /proactivity pause turn it into a time when they save it.
                    continue
                try:
                    merged.update(_sanitize_settings_patch({k: v}))
                    chosen.add(k)
                except (ValueError, TypeError):
                    pass
        # Someone who turned 0.3.0's "send to Ideas" off asked for finds to stay on the page.
        # That still holds until they pick a place themselves.
        if "finds_go_to" not in chosen and merged.get("ideas_inbox") is False:
            merged["finds_go_to"] = "page"
        with self._settings_cache_lock:
            self._settings_cache = (self._db_stat_key(), time.monotonic(), dict(merged))
        return _expire_pause(merged)

    def is_enabled(self) -> bool:
        try:
            return bool(self.get_settings().get("enabled", False))
        except (sqlite3.Error, OSError) as exc:
            _logger.warning("proactive store: could not read enabled setting (%s); treating as disabled", exc)
            return False

    def update_settings(self, patch: Mapping[str, Any], *, actor: str = "user") -> Dict[str, Any]:
        clean = _sanitize_settings_patch(patch)
        if not clean:
            return self.get_settings()
        # Diff against current persisted settings so saving one field doesn't rewrite/log all 25.
        current = self.get_settings()
        has_db = self.db_path.exists()
        changed = {k: v for k, v in clean.items() if (not has_db) or current.get(k) != v}
        if not changed:
            return current
        now = policy.iso_utc()
        mirrored = {
            key: bool(self._sync_hermes_config and _write_hermes_plugin_setting(key, val)) for key, val in changed.items()
        }
        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                for key, val in changed.items():
                    conn.execute(
                        "INSERT INTO settings(key, value_json, updated_at, mirrored) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, "
                        "updated_at=excluded.updated_at, mirrored=excluded.mirrored",
                        (key, json.dumps(val), now, 1 if mirrored[key] else 0),
                    )
                conn.commit()
        self.clear_settings_cache()
        self.log_audit(
            event_type="settings_updated",
            trigger=actor,
            summary="Changed: " + "; ".join(_setting_words(k, changed[k]) for k in sorted(changed)) + ".",
            outcome="saved",
            details=changed,
        )
        return self.get_settings()

    # ── Open Loops ─────────────────────────────────────────────────────────────

    def add_loop(
        self,
        *,
        kind: str,
        title: str,
        detail: str = "",
        owner: str = "user",
        counterparty: str = "",
        priority: int = 2,
        due_at: Optional[str] = None,
        check_after: Optional[str] = None,
        source_session: str = "",
        topic_key: str = "",
        prep_artifact: str = "",
        said_at: Optional[datetime] = None,
    ) -> tuple[Dict[str, Any], bool]:
        """Insert or deduplicate an open loop. Returns ``(loop_dict, created)``.

        The same thing in other words is the same loop (``policy.same_thing``). *said_at* is when the words
        were said, for something read afterwards: a loop that was closed since then is left closed instead
        of coming back, unless it now has a later date (next week's timesheet, a rebooked appointment) or
        was only let go for lack of room or news."""
        kind_clean = (kind or "commitment").strip().lower()
        if kind_clean not in policy.LOOP_KINDS:
            kind_clean = "commitment"
        owner_clean = (owner or "user").strip().lower()
        if owner_clean not in policy.LOOP_OWNERS:
            owner_clean = "user"
        title_clean = (title or "").strip()[:180]
        if not title_clean:
            raise ValueError("Loop title cannot be empty.")
        detail_clean = (detail or "").strip()[:1200]
        prio = max(1, min(3, int(priority)))
        fp = policy.normalize_fingerprint(kind_clean, title_clean)
        now = policy.iso_utc()

        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                if said_at is not None:
                    closed_rows = conn.execute(
                        "SELECT * FROM loops WHERE status IN ('resolved', 'dropped') AND resolved_at >= ? "
                        "ORDER BY resolved_at DESC, rowid DESC LIMIT 400",
                        (policy.iso_utc(said_at),),
                    ).fetchall()
                    for row in closed_rows:
                        if row["fingerprint"] == fp or policy.already_told(title_clean, row["title"]):
                            later = due_at and row["due_at"] and _day(due_at) > _day(max(row["due_at"], row["resolved_at"]))
                            if later or row["resolved_by"] in ("over_limit", "aged_out", "same_thing"):
                                break
                            return dict(row), False
                open_rows = conn.execute(
                    "SELECT * FROM loops WHERE status IN ('open', 'snoozed') ORDER BY updated_at DESC LIMIT 120"
                ).fetchall()
                for row in open_rows:
                    if row["fingerprint"] == fp or policy.same_thing(title_clean, row["title"]):
                        # Refresh detail / due_at / prep_artifact if newly provided.
                        new_detail = detail_clean or row["detail"]   # the newest facts, not the longest
                        new_due = due_at or row["due_at"]
                        new_check = check_after or row["check_after"]
                        new_prep = prep_artifact or row["prep_artifact"]
                        new_prep_at = now if prep_artifact else row["prep_updated_at"]
                        conn.execute(
                            "UPDATE loops SET detail=?, due_at=?, check_after=?, prep_artifact=?, "
                            "prep_updated_at=?, updated_at=?, priority=MIN(priority, ?), moved_up_at=?, source_session=? WHERE id=?",
                            (new_detail, new_due, new_check, new_prep, new_prep_at, now, prio,
                             now if _moved_up(conn, row, new_due) else row["moved_up_at"],
                             source_session if source_session == "dashboard" else row["source_session"], row["id"]),
                        )
                        conn.commit()
                        updated = conn.execute("SELECT * FROM loops WHERE id=?", (row["id"],)).fetchone()
                        return dict(updated), False

                loop_id = f"lp_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO loops(
                        id, kind, title, detail, owner, counterparty, status, priority,
                        due_at, check_after, snoozed_until, source_session, topic_key,
                        fingerprint, prep_artifact, prep_updated_at, created_at, updated_at, resolved_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        loop_id,
                        kind_clean,
                        title_clean,
                        detail_clean,
                        owner_clean,
                        (counterparty or "").strip()[:100],
                        prio,
                        due_at,
                        check_after,
                        (source_session or "").strip()[:120],
                        (topic_key or "").strip()[:80],
                        fp,
                        (prep_artifact or "").strip()[:2400],
                        now if prep_artifact else None,
                        now,
                        now,
                    ),
                )
                conn.commit()
                created = conn.execute("SELECT * FROM loops WHERE id=?", (loop_id,)).fetchone()
                return dict(created), True

    def list_loops(
        self,
        *,
        status: Optional[str] = None,
        kind: Optional[str] = None,
        limit: int = 80,
    ) -> List[Dict[str, Any]]:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                clauses: List[str] = []
                params: List[Any] = []
                if status and status != "all":
                    clauses.append("status = ?")
                    params.append(status)
                if kind and kind != "all":
                    clauses.append("kind = ?")
                    params.append(kind)
                where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                sql = f"SELECT * FROM loops {where} ORDER BY priority ASC, COALESCE(due_at, '9999') ASC, updated_at DESC LIMIT ?"
                params.append(max(1, min(5000, int(limit))))
                return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def get_loop(self, loop_id: str) -> Optional[Dict[str, Any]]:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                row = conn.execute("SELECT * FROM loops WHERE id=?", (loop_id,)).fetchone()
                return dict(row) if row else None

    def update_loop(
        self,
        loop_id: str,
        *,
        status: Optional[str] = None,
        snooze_hours: Optional[float] = None,
        prep_artifact: Optional[str] = None,
        detail: Optional[str] = None,
        due_at: Optional[str] = None,
        check_after: Optional[str] = None,
        priority: Optional[int] = None,
        title: Optional[str] = None,
        kind: Optional[str] = None,
        counterparty: Optional[str] = None,
        resolved_by: Optional[str] = None,
        touch: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Change one loop. ``touch=False`` leaves ``updated_at`` alone: attaching a prepared draft
        is the plugin's own work, and must not make a loop nobody touched look fresh again.
        ``due_at=""`` clears the date. *resolved_by* says who closed it (``user``, ``bot``,
        ``scan``, ``task``, ``idea_dismissed``)."""
        now_dt = policy.utc_now()
        now = policy.iso_utc(now_dt)
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                existing = conn.execute("SELECT * FROM loops WHERE id=?", (loop_id,)).fetchone()
                if existing is None:
                    return None
                updates: Dict[str, Any] = {"updated_at": now} if touch else {}
                if status is not None:
                    if status not in policy.LOOP_STATUSES:
                        raise ValueError(f"Invalid loop status: {status}")
                    updates["status"] = status
                    if status in ("resolved", "dropped"):
                        updates["resolved_at"] = now
                        updates["snoozed_until"] = None
                        updates["resolved_by"] = (resolved_by or "user").strip()[:40]
                    elif status == "open":
                        updates["resolved_at"] = None
                        updates["snoozed_until"] = None
                        updates["resolved_by"] = ""
                        updates["source_session"] = "dashboard"   # reopened by hand: theirs to close
                if title is not None and title.strip():
                    updates["title"] = title.strip()[:180]
                    updates["fingerprint"] = policy.normalize_fingerprint(kind or existing["kind"], updates["title"])
                if kind is not None:
                    if kind not in policy.LOOP_KINDS:
                        raise ValueError(f"Invalid loop kind: {kind}")
                    updates["kind"] = kind
                if counterparty is not None:
                    updates["counterparty"] = counterparty.strip()[:100]
                if snooze_hours is not None and snooze_hours > 0:
                    updates["status"] = "snoozed"
                    updates["snoozed_until"] = policy.iso_utc(now_dt + timedelta(hours=float(snooze_hours)))
                if prep_artifact is not None:
                    updates["prep_artifact"] = prep_artifact.strip()[:2400]
                    updates["prep_updated_at"] = now
                if detail is not None:
                    updates["detail"] = detail.strip()[:1200]
                if due_at is not None:
                    updates["due_at"] = due_at or None
                    if _moved_up(conn, existing, due_at):
                        updates["moved_up_at"] = now
                if check_after is not None:
                    updates["check_after"] = check_after or None
                if priority is not None:
                    updates["priority"] = max(1, min(3, int(priority)))

                if updates:
                    cols = ", ".join(f"{k}=?" for k in updates)
                    conn.execute(f"UPDATE loops SET {cols} WHERE id=?", (*updates.values(), loop_id))
                    conn.commit()
                row = conn.execute("SELECT * FROM loops WHERE id=?", (loop_id,)).fetchone()
                return dict(row) if row else None

    def set_loop_task_match(self, loop_id: str, task_id: str) -> None:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                conn.execute(
                    "UPDATE loops SET tasks_match_id=? WHERE id=?",
                    ((task_id or "").strip()[:120] or None, loop_id),
                )
                conn.commit()

    def drop_loops(self, why: Mapping[str, str], *, now: Optional[datetime] = None) -> int:
        """Let go of open loops the list no longer needs: ``{loop_id: resolved_by}``."""
        now_iso = policy.iso_utc(now)
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None or not why:
                return 0
            with closing(conn):
                conn.executemany(
                    "UPDATE loops SET status='dropped', resolved_at=?, resolved_by=? WHERE id=? AND status='open'",
                    [(now_iso, by, loop_id) for loop_id, by in why.items()],
                )
                conn.commit()
                return len(why)

    def wake_due_snoozed_loops(self, *, now: Optional[datetime] = None) -> int:
        now_iso = policy.iso_utc(now)
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return 0
            with closing(conn):
                cur = conn.execute(
                    "UPDATE loops SET status='open', snoozed_until=NULL, updated_at=? "
                    "WHERE status='snoozed' AND snoozed_until IS NOT NULL AND snoozed_until <= ?",
                    (now_iso, now_iso),
                )
                conn.commit()
                return cur.rowcount

    # ── Offers & Calibration ───────────────────────────────────────────────────

    # [proactivity-080] Kinds of suggestion are no longer learned (topic taste is the one learning
    # system). What the page shows per kind is counted from the answers themselves, since the last
    # "Start Over", so nothing is written for it and no kind is ever paused or held to a bar.
    _ANSWER_COUNTS = {
        "accepted": "accepted",
        "edited_accepted": "edited",
        "snoozed": "snoozed",
        "dismissed": "dismissed",
        "expired": "ignored",
    }
    _META_KINDS_SINCE = "kinds_counted_since"

    @staticmethod
    def _fresh_calibration(category: str) -> Dict[str, Any]:
        return {
            "category": category,
            "accepted": 0,
            "edited": 0,
            "snoozed": 0,
            "dismissed": 0,
            "ignored": 0,
            "consecutive_dismissals": 0,
            "threshold": policy.DEFAULT_THRESHOLD,
            "cooldown_multiplier": 1.0,
            "auto_paused_until": None,
            "last_reason": "",
            "updated_at": policy.iso_utc(),
        }

    def _kinds_since(self, conn: sqlite3.Connection) -> Dict[str, str]:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (self._META_KINDS_SINCE,)).fetchone()
        try:
            found = json.loads(row["value"]) if row is not None else {}
        except ValueError:
            found = {}
        return found if isinstance(found, dict) else {}

    def list_calibration(self) -> List[Dict[str, Any]]:
        """Every kind of suggestion with how its suggestions were answered (``calibration`` rows, the
        page's 0.2 name). Counts only: no bar, no pause."""
        rows = {cat: self._fresh_calibration(cat) for cat in policy.OFFER_CATEGORIES}
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is not None:
                with closing(conn):
                    since = self._kinds_since(conn)
                    for r in conn.execute(
                        "SELECT category, status, answered_at FROM offers WHERE answered_at IS NOT NULL "
                        "AND status IN ('accepted', 'edited_accepted', 'snoozed', 'dismissed', 'expired')"
                    ).fetchall():
                        row = rows.get(str(r["category"]))
                        if row is None:
                            continue
                        start = max(str(since.get("*") or ""), str(since.get(row["category"]) or ""))
                        if start and str(r["answered_at"] or "") <= start:
                            continue   # answered before (or in the same second as) the last Start Over
                        row[self._ANSWER_COUNTS[str(r["status"])]] += 1
        out = []
        for row in rows.values():
            row["acceptance_rate"] = policy.acceptance_rate(row)
            out.append(row)
        return out

    def get_calibration(self, category: str) -> Dict[str, Any]:
        for row in self.list_calibration():
            if row["category"] == category:
                return row
        return self._fresh_calibration(category)

    def reset_calibration(self, category: Optional[str] = None) -> List[Dict[str, Any]]:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is not None:
                with closing(conn):
                    since = self._kinds_since(conn)
                    since[category or "*"] = policy.iso_utc()
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (self._META_KINDS_SINCE, json.dumps(since)),
                    )
                    if category:
                        conn.execute("DELETE FROM calibration WHERE category=?", (category,))
                        conn.execute(
                            "UPDATE taste SET suppressed_until=NULL, consecutive_hides=0 WHERE category=?",
                            (category,),
                        )
                    else:
                        conn.execute("DELETE FROM calibration")
                        conn.execute("UPDATE taste SET suppressed_until=NULL, consecutive_hides=0")
                    conn.commit()
        self.clear_settings_cache()
        self.log_audit(
            event_type="calibration_reset",
            category=category or "all",
            trigger="user",
            summary="Forgot what it had learned" + (f" about {self._category_label(category)}" if category else "") + ".",
            outcome="reset",
        )
        return self.list_calibration()

    @staticmethod
    def _category_label(category: str) -> str:
        return {
            "next_step": "next steps",
            "follow_up": "follow-ups",
            "pre_event": "getting ready for something",
            "prepared_draft": "things coming due",
            "pattern_automation": "requests you repeat",
            "stale_check": "things gone quiet",
        }.get(str(category or "").strip(), str(category or "").replace("_", " "))

    def count_recent_offers(
        self, *, hours: int = 24, min_tier: int = 1, now: Optional[datetime] = None, since: Optional[datetime] = None
    ) -> int:
        """Suggestions made since *since*, or in the last *hours* when it is not given."""
        cutoff = policy.iso_utc(since if since is not None else (now or policy.utc_now()) - timedelta(hours=hours))
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return 0
            with closing(conn):
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM offers WHERE created_at >= ? AND tier >= ?",
                    (cutoff, min_tier),
                ).fetchone()
                return int(row["n"]) if row else 0

    def _admission(
        self,
        *,
        cat: str,
        title: str,
        tier: int,
        loop_id: Optional[str],
        now_dt: datetime,
        now_local: Optional[datetime],
        urgent: bool = False,
    ) -> Dict[str, Any]:
        """Would this suggestion be let through right now? Reads only. ``ok`` plus, when it is
        not, ``status`` (``suppressed`` or ``duplicate``) and ``reason``."""
        now_iso = policy.iso_utc(now_dt)
        gate = policy.evaluate_offer_gate(
            settings=self.get_settings(),
            category=cat,
            requested_tier=tier,
            # [proactivity-080] Like extra nudges, the suggestion and time-sensitive allowances reset at local midnight.
            # Urgent ones are held by the extra-nudge allowance alone; this one keeps the page and Ideas short.
            offers_last_24h=0 if urgent else self.count_recent_offers(min_tier=1, since=self._today_start(now_dt)),
            interrupts_last_24h=self.count_recent_offers(min_tier=2, since=self._today_start(now_dt)),
            now_utc=now_dt,
            now_local=now_local or clock.to_local(now_dt),
        )
        if not gate.allowed:
            return {"ok": False, "status": "suppressed", "reason": gate.reason}
        fp = policy.normalize_fingerprint(cat, title)
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is not None:
                with closing(conn):
                    # One live suggestion per loop, whatever it is called this hour.
                    if loop_id:
                        row = conn.execute(
                            "SELECT id FROM offers WHERE loop_id=? AND (status IN ('pending', 'snoozed') "
                            "OR (cooldown_until IS NOT NULL AND cooldown_until > ?)) LIMIT 1",
                            (loop_id, now_iso),
                        ).fetchone()
                        if row is not None:
                            return {
                                "ok": False,
                                "status": "duplicate",
                                "reason": "This already has a suggestion waiting or cooling down.",
                                "existing_id": row["id"],
                            }
                    recent = conn.execute(
                        "SELECT id, title, fingerprint FROM offers "
                        "WHERE status IN ('pending', 'snoozed') OR (cooldown_until IS NOT NULL AND cooldown_until > ?) "
                        "ORDER BY created_at DESC LIMIT 120",
                        (now_iso,),
                    ).fetchall()
                    for row in recent:
                        if row["fingerprint"] == fp or policy.already_told(title, row["title"]):
                            return {
                                "ok": False,
                                "status": "duplicate",
                                "reason": "The same suggestion is already waiting or cooling down.",
                                "existing_id": row["id"],
                            }
        return {"ok": True, "gate": gate, "fingerprint": fp}

    def precheck_offer(
        self,
        *,
        category: str,
        title: str,
        tier: int = 1,
        confidence: float = 0.72,
        loop_id: Optional[str] = None,
        now_utc: Optional[datetime] = None,
        now_local: Optional[datetime] = None,
        urgent: bool = False,
    ) -> Dict[str, Any]:
        """Ask whether ``create_offer`` would accept this, without writing anything (not even a log line)."""
        cat = (category or "next_step").strip().lower()
        if cat not in policy.OFFER_CATEGORIES:
            cat = "next_step"
        res = self._admission(
            cat=cat,
            title=(title or "").strip()[:160],
            tier=tier,
            loop_id=loop_id,
            now_dt=now_utc or policy.utc_now(),
            now_local=now_local,
            urgent=urgent,
        )
        out = {k: v for k, v in res.items() if k in ("ok", "status", "reason", "existing_id")}
        if res.get("ok"):
            out["tier"] = int(res["gate"].effective_tier)   # 0 = it would only be kept quietly
        return out

    def create_offer(
        self,
        *,
        category: str,
        title: str,
        summary: str,
        why: str = "",
        draft_content: str = "",
        suggested_action: str = "",
        tier: int = 1,
        confidence: float = 0.72,
        loop_id: Optional[str] = None,
        source_session: str = "",
        trigger: str = "agent",
        ttl_hours: int = 72,
        now_utc: Optional[datetime] = None,
        now_local: Optional[datetime] = None,
        urgent: bool = False,
        until: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Run the wording check, dedupe, the category's bar, quiet hours and the daily limit,
        then save the suggestion. It lives *until* there is no time left to act on it."""
        cat = (category or "next_step").strip().lower()
        if cat not in policy.OFFER_CATEGORIES:
            cat = "next_step"
        title_clean = (title or "").strip()[:160]
        summary_clean = (summary or "").strip()[:600]
        if not title_clean or not summary_clean:
            return {"ok": False, "status": "rejected", "reason": "A suggestion needs a title and a summary."}
        try:
            tier = max(0, min(2, int(tier)))
            confidence = max(0.0, min(1.0, float(confidence)))
        except (TypeError, ValueError):
            return {"ok": False, "status": "rejected", "reason": "tier and confidence must be numbers."}

        safe, safe_reason = policy.validate_offer_safety(title_clean, summary_clean, suggested_action)
        if not safe:
            self.log_audit(
                event_type="offer_blocked_safety",
                category=cat,
                tier=tier,
                trigger=trigger,
                summary=f"Refused a suggestion for its wording: {title_clean}",
                outcome="blocked",
                details={"reason": safe_reason},
            )
            return {"ok": False, "status": "blocked", "reason": safe_reason}

        now_dt = now_utc or policy.utc_now()
        now_iso = policy.iso_utc(now_dt)
        loop_id = (str(loop_id).strip() or None) if loop_id else None
        admit = self._admission(
            cat=cat,
            title=title_clean,
            tier=tier,
            loop_id=loop_id,
            now_dt=now_dt,
            now_local=now_local,
            urgent=urgent,
        )
        if not admit["ok"]:
            if admit["status"] == "suppressed":
                self.log_audit(
                    event_type="offer_suppressed",
                    category=cat,
                    tier=tier,
                    trigger=trigger,
                    summary=f"Held back '{title_clean}': {admit['reason']}",
                    outcome="suppressed",
                )
            return {k: v for k, v in admit.items() if k in ("ok", "status", "reason", "existing_id")}

        gate = admit["gate"]
        fp = admit["fingerprint"]
        cooldown_hours = 24.0

        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                offer_id = f"of_{uuid.uuid4().hex[:12]}"
                expires = policy.iso_utc(until or now_dt + timedelta(hours=max(6, int(ttl_hours))))
                cooldown = policy.iso_utc(now_dt + timedelta(hours=cooldown_hours))
                conn.execute(
                    """
                    INSERT INTO offers(
                        id, loop_id, category, tier, title, summary, why, draft_content,
                        suggested_action, confidence, status, fingerprint, source_session,
                        created_at, answered_at, snoozed_until, expires_at, act_by, cooldown_until
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, NULL, NULL, ?, ?, ?)
                    """,
                    (
                        offer_id,
                        loop_id,
                        cat,
                        gate.effective_tier,
                        title_clean,
                        summary_clean,
                        (why or "").strip()[:300],
                        (draft_content or "").strip()[:3000],
                        (suggested_action or "").strip()[:300],
                        confidence,
                        fp,
                        (source_session or "").strip()[:120],
                        now_iso,
                        expires,
                        policy.iso_utc(until) if until else None,
                        cooldown,
                    ),
                )
                conn.commit()
                offer = dict(conn.execute("SELECT * FROM offers WHERE id=?", (offer_id,)).fetchone())

        self.log_audit(
            event_type="offer_created",
            category=cat,
            tier=gate.effective_tier,
            trigger=trigger,
            summary=f"New suggestion: {title_clean}",
            outcome="pending",
            details={"offer_id": offer["id"], "confidence": offer["confidence"], "gate_note": gate.reason},
        )
        return {"ok": True, "status": "pending", "offer": offer, "note": gate.reason}

    def get_offer(self, offer_id: str) -> Optional[Dict[str, Any]]:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                row = conn.execute("SELECT * FROM offers WHERE id=?", (offer_id,)).fetchone()
                return dict(row) if row else None

    def mark_offer_delivered(
        self, offer_id: str, *, delivered_to: str, idea_id: Optional[str] = None, keep_days: int = 0, evening: bool = False
    ) -> None:
        """Note where a suggestion was shown (``ideas`` or ``page``). One sent to Ideas lives as
        long as the idea does, so its own clock is pushed out by *keep_days*. An *evening* one has the
        allowance of the night-before look."""
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                conn.execute(
                    "UPDATE offers SET delivered_to=?, idea_id=? WHERE id=?",
                    ((delivered_to or "").strip()[:20], idea_id, offer_id),
                )
                if evening:
                    conn.execute("UPDATE offers SET chat_delivery_id=? WHERE id=?", (EVENING_DELIVERY_PREFIX, offer_id))
                if keep_days > 0:
                    until = policy.utc_now() + timedelta(days=keep_days)
                    conn.execute("UPDATE offers SET expires_at=? WHERE id=?", (policy.iso_utc(until), offer_id))
                conn.commit()

    def close_offer_quietly(self, offer_id: str, *, status: str = "expired", note: str = "") -> None:
        """End a suggestion without it counting for or against its category: it was already on
        the task list, or the idea aged out unseen."""
        if status not in ("expired", "accepted", "dismissed"):
            raise ValueError("status must be expired, accepted or dismissed")
        now_iso = policy.iso_utc()
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                cur = conn.execute(
                    "UPDATE offers SET status=?, answered_at=? WHERE id=? AND status IN ('pending', 'snoozed')",
                    (status, now_iso, offer_id),
                )
                conn.commit()
                changed = cur.rowcount > 0
        if changed and note:
            self.log_audit(event_type="offer_closed", trigger="proactivity", summary=note, outcome=status,
                           details={"offer_id": offer_id})

    def list_offers(self, *, status: Optional[str] = "pending", limit: int = 60) -> List[Dict[str, Any]]:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                if status and status != "all":
                    rows = conn.execute(
                        "SELECT * FROM offers WHERE status=? ORDER BY tier DESC, created_at DESC LIMIT ?",
                        (status, max(1, min(200, int(limit)))),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM offers ORDER BY created_at DESC LIMIT ?",
                        (max(1, min(200, int(limit))),),
                    ).fetchall()
                return [dict(r) for r in rows]

    def respond_to_offer(
        self,
        offer_id: str,
        action: str,
        *,
        snooze_hours: float = 24.0,
        now: Optional[datetime] = None,
        actor: str = "user",
        loop_outcome: Optional[str] = None,
        keep_loop: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Record the person's answer. Accepting closes the loop the
        suggestion was about (*loop_outcome* names why: ``task`` when it became a task);
        ``loop_outcome="idea_dismissed"`` on a dismiss drops it, so it stops coming back.
        *keep_loop* leaves the loop as it is: a chat message that was welcome says nothing about
        whether the thing itself is done."""
        action_map = {
            "accept": "accepted",
            "accepted": "accepted",
            "edited_accept": "edited_accepted",
            "edited_accepted": "edited_accepted",
            "snooze": "snoozed",
            "snoozed": "snoozed",
            "dismiss": "dismissed",
            "dismissed": "dismissed",
        }
        status = action_map.get((action or "").strip().lower())
        if not status:
            raise ValueError("action must be accept, edited_accept, snooze, or dismiss")

        now_dt = now or policy.utc_now()
        now_iso = policy.iso_utc(now_dt)

        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                row = conn.execute("SELECT * FROM offers WHERE id=?", (offer_id,)).fetchone()
                if row is None:
                    return None
                offer = dict(row)
                cat = offer["category"]

                snoozed_until = (
                    policy.iso_utc(now_dt + timedelta(hours=max(1.0, float(snooze_hours))))
                    if status == "snoozed"
                    else None
                )
                cooldown_until = offer["cooldown_until"]
                if status == "dismissed":
                    cooldown_until = policy.iso_utc(now_dt + timedelta(hours=48.0))

                conn.execute(
                    "UPDATE offers SET status=?, answered_at=?, snoozed_until=?, cooldown_until=? WHERE id=?",
                    (status, now_iso, snoozed_until, cooldown_until, offer_id),
                )
                # If linked loop was snoozed together with offer snooze, honor it gently.
                if status == "snoozed" and offer.get("loop_id") and snoozed_until:
                    conn.execute(
                        "UPDATE loops SET status='snoozed', snoozed_until=?, updated_at=? WHERE id=? AND status='open'",
                        (snoozed_until, now_iso, offer["loop_id"]),
                    )
                if keep_loop:
                    pass
                elif offer.get("loop_id") and status in ("accepted", "edited_accepted"):
                    conn.execute(
                        "UPDATE loops SET status='resolved', resolved_at=?, resolved_by=?, snoozed_until=NULL, "
                        "updated_at=? WHERE id=? AND status IN ('open', 'snoozed')",
                        (now_iso, (loop_outcome or "offer")[:40], now_iso, offer["loop_id"]),
                    )
                elif offer.get("loop_id") and status == "dismissed" and loop_outcome:
                    conn.execute(
                        "UPDATE loops SET status='dropped', resolved_at=?, resolved_by=?, snoozed_until=NULL, "
                        "updated_at=? WHERE id=? AND status IN ('open', 'snoozed')",
                        (now_iso, loop_outcome[:40], now_iso, offer["loop_id"]),
                    )
                conn.commit()
                updated_offer = dict(conn.execute("SELECT * FROM offers WHERE id=?", (offer_id,)).fetchone())

        self.log_audit(
            event_type="offer_answered",
            category=cat,
            tier=updated_offer["tier"],
            trigger=actor[:60],
            summary=f"'{updated_offer['title']}' was {status.replace('_', ' ')}.",
            outcome=status,
        )
        return {"offer": updated_offer, "calibration": self.get_calibration(cat)}

    def expire_and_wake_offers(self, *, now: Optional[datetime] = None) -> Dict[str, int]:
        """Wake snoozed suggestions whose time came, and retire ones nobody touched. An untouched
        one is only counted: it says nothing about whether it was wanted, so the category's bar
        and its last-answer time stay as they are."""
        now_dt = now or policy.utc_now()
        now_iso = policy.iso_utc(now_dt)
        woken = 0
        expired = 0
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return {"woken": 0, "expired": 0}
            with closing(conn):
                cur_w = conn.execute(
                    "UPDATE offers SET status='pending', snoozed_until=NULL "
                    "WHERE status='snoozed' AND snoozed_until IS NOT NULL AND snoozed_until <= ?",
                    (now_iso,),
                )
                woken = cur_w.rowcount
                stale_rows = conn.execute(
                    "SELECT id, category FROM offers WHERE status='pending' AND expires_at IS NOT NULL AND expires_at <= ?",
                    (now_iso,),
                ).fetchall()
                for row in stale_rows:
                    conn.execute(
                        "UPDATE offers SET status='expired', answered_at=? WHERE id=?",
                        (now_iso, row["id"]),
                    )
                    expired += 1
                conn.commit()
        return {"woken": woken, "expired": expired}

    def list_offers_in_ideas(self) -> List[Dict[str, Any]]:
        """Suggestions that were handed to Tasks > Ideas and are still waiting on an answer there."""
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                rows = conn.execute(
                    "SELECT * FROM offers WHERE status IN ('pending', 'snoozed') AND delivered_to='ideas' "
                    "AND idea_id IS NOT NULL ORDER BY created_at DESC LIMIT 200"
                ).fetchall()
                return [dict(r) for r in rows]

    def list_offers_for_closed_loops(self) -> List[Dict[str, Any]]:
        """Suggestions still waiting whose item has since been done or dropped."""
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                rows = conn.execute(
                    "SELECT o.* FROM offers o JOIN loops l ON l.id = o.loop_id "
                    "WHERE o.status IN ('pending', 'snoozed') AND l.status IN ('resolved', 'dropped') LIMIT 200"
                ).fetchall()
                return [dict(r) for r in rows]

    # ── Finds said in the bot's chat ───────────────────────────────────────────

    def list_offers_waiting_for_chat(self) -> List[Dict[str, Any]]:
        """Finds meant for the bot's chat that have not been said yet: the pressing ones first,
        then the oldest."""
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                rows = conn.execute(
                    "SELECT * FROM offers WHERE status='pending' AND delivered_to='chat' AND said_at IS NULL "
                    "AND tier >= 1 ORDER BY tier DESC, created_at ASC LIMIT 60"
                ).fetchall()
                return [dict(r) for r in rows]

    def mark_offers_said(
        self, offer_ids: Iterable[str], *, delivery_id: str, keep_hours: float = 72.0, now: Optional[datetime] = None
    ) -> None:
        """These went to the bot's chat in one message. Each waits *keep_hours* for an answer, and
        the thing it was about is left alone for at least that long."""
        now_dt = now or policy.utc_now()
        now_iso = policy.iso_utc(now_dt)
        until = policy.iso_utc(now_dt + timedelta(hours=max(1.0, float(keep_hours))))
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                for offer_id in offer_ids:
                    conn.execute(
                        "UPDATE offers SET said_at=?, chat_delivery_id=?, expires_at=?, "
                        "cooldown_until=CASE WHEN cooldown_until IS NULL OR cooldown_until < ? THEN ? ELSE cooldown_until END "
                        "WHERE id=?",
                        (now_iso, (delivery_id or "")[:80], until, until, until, str(offer_id)),
                    )
                conn.commit()

    def nudge_delivery(self, hand_off: Mapping[str, Any]) -> str:
        """The delivery id its finds were said under. A heads-up keeps ``ck:<look>:<offer>`` instead, which
        ties its card back to the look."""
        ref = str(hand_off.get("delivery_id") or "")
        if not ref.startswith("ck:"):
            return ref
        return str((self.get_offer(ref.rsplit(":", 1)[-1]) or {}).get("chat_delivery_id") or "")

    def take_back_nudge(self, delivery_id: str, *, answered: bool, now: Optional[datetime] = None) -> int:
        """A nudge the user never saw: the bot looked and had nothing to say (*answered*), or its turn
        failed. It leaves today's allowance. One that was looked at stays quiet for three days; one that
        failed goes back in line."""
        if not delivery_id:
            return 0
        now_dt = now or policy.utc_now()
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return 0
            with closing(conn):
                if answered:   # one looked at long before its date gets a second look when that is near
                    near = conn.execute(
                        "SELECT MIN(due_at) FROM loops WHERE id IN (SELECT loop_id FROM offers WHERE chat_delivery_id=?)",
                        (delivery_id,)).fetchone()[0]
                    look_again = (policy.parse_iso(near) or now_dt) - timedelta(hours=policy.URGENT_DUE_HOURS)
                    until = look_again if look_again > now_dt else now_dt + timedelta(hours=72)
                cur = conn.execute(
                    "UPDATE offers SET status=?, said_at=NULL, answered_at=?, cooldown_until=?, "
                    "expires_at=COALESCE(act_by, expires_at), "
                    f"chat_delivery_id=CASE WHEN chat_delivery_id LIKE '{EVENING_DELIVERY_PREFIX}%' "
                    f"THEN '{EVENING_DELIVERY_PREFIX}' ELSE '' END "
                    "WHERE chat_delivery_id=? AND said_at IS NOT NULL",
                    ("expired", policy.iso_utc(now_dt), policy.iso_utc(until), delivery_id)
                    if answered else ("pending", None, None, delivery_id),
                )
                conn.commit()
                return cur.rowcount

    def take_back_failed_nudges(self, *, now: Optional[datetime] = None, after_minutes: float = 20.0) -> int:
        """Nudges Hermes took whose turn never finished (the model or provider failed)."""
        now_dt = now or policy.utc_now()
        window = (policy.iso_utc(now_dt - timedelta(hours=48)), policy.iso_utc(now_dt - timedelta(minutes=after_minutes)))
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return 0
            with closing(conn):
                rows = conn.execute(
                    "SELECT id, delivery_id FROM hand_offs WHERE finished_at IS NULL AND delivery_id != '' "
                    "AND COALESCE(used_at, created_at) BETWEEN ? AND ?", window,
                ).fetchall()
        for row in rows:
            self.finish_hand_off(str(row["id"]), now=now_dt)
            self.take_back_nudge(self.nudge_delivery(dict(row)), answered=False, now=now_dt)
        return len(rows)

    # ── What the user has been told ────────────────────────────────────────────

    def note_raised(self, lines: Iterable[str], *, now: Optional[datetime] = None) -> None:
        """Remember what Proactivity just told the user, line by line, for three days."""
        now_dt = now or policy.utc_now()
        fresh = [" ".join(str(ln).split()).strip("-*•# ")[:200] for ln in lines]
        entry = {"at": policy.iso_utc(now_dt), "lines": [policy.mask_secrets(ln) for ln in fresh if len(ln) >= 12][:12]}
        self.set_meta("raised_log", json.dumps(([entry] + self.recently_raised(now=now_dt))[:12]))

    def recently_raised(self, *, hours: float = 72.0, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """``[{"at", "lines"}]``, newest first."""
        cutoff = policy.iso_utc((now or policy.utc_now()) - timedelta(hours=hours))
        try:
            kept = json.loads(self.get_meta("raised_log") or "[]")
            return [e for e in kept if str(e.get("at") or "") >= cutoff and isinstance(e.get("lines"), list)]
        except (ValueError, TypeError, AttributeError):
            return []

    def why_not_now(self, text: str, *, when: Optional[datetime] = None, now: Optional[datetime] = None,
                    paced: bool = True, since: str = "") -> str:
        """``policy.why_not_now`` with what this bot has said and what is scheduled. ``paced=False`` skips
        the two "wait a little" answers (the user asked for this check, or it is the one evening look).
        What was said before *since* no longer counts as told: the date has moved up."""
        now_dt = now or policy.utc_now()
        log = self.recently_raised(now=now_dt)
        nxt = self.next_checkin(self.get_settings(), clock.to_local(now_dt)) if paced else None
        return policy.why_not_now(
            text, now=now_dt, when=when,
            raised=[ln for e in log if str(e["at"]) >= since for ln in e["lines"]],
            last_said=policy.parse_iso(log[0]["at"]) if (paced and log) else None,
            next_checkin=policy.parse_iso(nxt["at"]) if nxt else None,
        )

    def count_chat_messages(
        self, *, hours: int = 24, now: Optional[datetime] = None, since: Optional[datetime] = None
    ) -> int:
        """Extra nudges the plugin had the bot write in its chat since *since* (else the last *hours*);
        one can carry several finds. [proactivity-080] The night-before heads-up has its own allowance
        and is not counted here."""
        start = since if since is not None else (now or policy.utc_now()) - timedelta(hours=hours)
        cutoff = policy.iso_utc(start)
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return 0
            with closing(conn):
                row = conn.execute(
                    "SELECT COUNT(DISTINCT chat_delivery_id) AS n FROM offers WHERE said_at IS NOT NULL AND said_at >= ? "
                    "AND COALESCE(chat_delivery_id, '') NOT LIKE ?",
                    (cutoff, f"{EVENING_DELIVERY_PREFIX}%"),
                ).fetchone()
                return int(row["n"]) if row else 0

    @staticmethod
    def _today_start(now: Optional[datetime] = None) -> datetime:
        """[proactivity-080] Local midnight today on the Hermes clock, in UTC."""
        return clock.last_midnight(clock.to_local(now or policy.utc_now())).astimezone(timezone.utc)

    def nudge_budget(self, *, now: Optional[datetime] = None, settings: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """[proactivity-080] Today's extra-nudge allowance, reset at local midnight on the Hermes clock:
        ``{"used", "limit", "reset_at", "used_up", "paused_until"}`` (times are ISO with offset)."""
        now_dt = now or policy.utc_now()
        cfg = settings if settings is not None else self.get_settings()
        local_now = clock.to_local(now_dt)
        try:
            limit = max(0, int(cfg.get("daily_message_budget", 1)))
        except (TypeError, ValueError):
            limit = 1
        used = self.count_chat_messages(since=clock.last_midnight(local_now).astimezone(timezone.utc))
        reset_at = clock.next_midnight(local_now).isoformat(timespec="seconds")
        used_up = used >= limit
        return {
            "used": used,
            "limit": limit,
            "reset_at": reset_at,
            "used_up": used_up,
            # Only an allowance that was really spent pauses the day; 0 a day is "off", not "paused".
            "paused_until": reset_at if (used_up and limit > 0) else None,
        }

    def count_evening_alerts(self, local_date: str) -> int:
        """[proactivity-080] Night-before heads-ups sent on the evening of *local_date* (its own allowance)."""
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return 0
            with closing(conn):
                rows = conn.execute(
                    "SELECT card_ids_json FROM checkins WHERE slot='evening' AND local_date=?", (str(local_date)[:16],)
                ).fetchall()
        n = 0
        for r in rows:
            try:
                if json.loads(r["card_ids_json"] or "[]"):
                    n += 1
            except ValueError:
                continue
        return n

    def list_offers_said(self, *, hours: int = 48, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Finds said in the chat in the last *hours* that nobody has answered yet."""
        cutoff = policy.iso_utc((now or policy.utc_now()) - timedelta(hours=hours))
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                rows = conn.execute(
                    "SELECT * FROM offers WHERE status='pending' AND said_at IS NOT NULL AND said_at >= ? "
                    "ORDER BY said_at DESC LIMIT 12",
                    (cutoff,),
                ).fetchall()
                return [dict(r) for r in rows]

    def list_offers_for_checkin(self, *, limit: int = 10) -> List[Dict[str, Any]]:
        """Non-urgent sweep findings queued to ride along in the next Chief-of-Staff check-in."""
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                rows = conn.execute(
                    "SELECT * FROM offers WHERE status='pending' AND delivered_to='checkin' AND said_at IS NULL "
                    "ORDER BY tier DESC, created_at DESC LIMIT ?",
                    (max(1, min(50, int(limit))),),
                ).fetchall()
                return [dict(r) for r in rows]

    def mark_checkin_offers_consumed(self, offer_ids: Sequence[str], *, now: Optional[datetime] = None) -> int:
        """Mark queued check-in findings as surfaced so they do not repeat across later check-ins."""
        ids = [str(i) for i in offer_ids if str(i).strip()]
        if not ids:
            return 0
        now_iso = policy.iso_utc(now)
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return 0
            with closing(conn):
                placeholders = ", ".join("?" for _ in ids)
                cur = conn.execute(
                    f"UPDATE offers SET status='surfaced', said_at=?, answered_at=? "
                    f"WHERE id IN ({placeholders}) AND status='pending' AND delivered_to='checkin'",
                    [now_iso, now_iso, *ids],
                )
                conn.commit()
                return cur.rowcount

    def expire_zombie_offers(self, *, now: Optional[datetime] = None, max_age_hours: float = 24.0) -> int:
        """Close pending legacy offers with empty or 'deck' delivery that would otherwise sit as zombies."""
        now_dt = now or policy.utc_now()
        now_iso = policy.iso_utc(now_dt)
        cutoff = policy.iso_utc(now_dt - timedelta(hours=max(1.0, float(max_age_hours))))
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return 0
            with closing(conn):
                cur = conn.execute(
                    "UPDATE offers SET status='expired', answered_at=? "
                    "WHERE status='pending' AND (delivered_to='deck' OR (delivered_to='' AND created_at <= ?))",
                    (now_iso, cutoff),
                )
                conn.commit()
                return cur.rowcount

    # ── Chat bookmarks ─────────────────────────────────────────────────────────

    def get_scan_marks(self) -> Dict[str, float]:
        """Chat id -> the timestamp its messages have been read up to."""
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return {}
            with closing(conn):
                return {str(r["session_id"]): float(r["last_ts"]) for r in conn.execute("SELECT session_id, last_ts FROM scan_marks")}

    def get_scan_id_marks(self) -> Dict[str, int]:
        """Chat id -> the integer messages.id read up to (0 if only timestamp is known)."""
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return {}
            with closing(conn):
                return {
                    str(r["session_id"]): int(r["last_id"] or 0)
                    for r in conn.execute("SELECT session_id, last_id FROM scan_marks")
                    if int(r["last_id"] or 0) > 0
                }

    def save_scan_marks(
        self,
        marks: Mapping[str, float],
        *,
        id_marks: Optional[Mapping[str, int]] = None,
        now: Optional[datetime] = None,
    ) -> None:
        """Move bookmarks forward (never back), and forget chats untouched for 30 days."""
        if not marks and not id_marks:
            return
        now_dt = now or policy.utc_now()
        now_iso = policy.iso_utc(now_dt)
        ids = dict(id_marks or {})
        all_sids = set(marks.keys()) | set(ids.keys())
        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                for sid in all_sids:
                    ts_val = float(marks.get(sid, 0.0))
                    id_val = int(ids.get(sid, 0))
                    conn.execute(
                        "INSERT INTO scan_marks(session_id, last_ts, last_id, updated_at) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(session_id) DO UPDATE SET "
                        "last_ts=MAX(last_ts, excluded.last_ts), "
                        "last_id=MAX(last_id, excluded.last_id), "
                        "updated_at=excluded.updated_at",
                        (str(sid), ts_val, id_val, now_iso),
                    )
                conn.execute(
                    "DELETE FROM scan_marks WHERE updated_at < ?", (policy.iso_utc(now_dt - timedelta(days=30)),)
                )
                conn.commit()

    # ── Watches ────────────────────────────────────────────────────────────────

    def add_watch(
        self,
        *,
        kind: str,
        label: str,
        target: str = "",
        condition: Optional[Mapping[str, Any]] = None,
        cooldown_hours: float = 12.0,
    ) -> Dict[str, Any]:
        kind_clean = (kind or "deadline").strip().lower()
        if kind_clean not in policy.WATCH_KINDS:
            raise ValueError(f"watch kind must be one of {', '.join(policy.WATCH_KINDS)}")
        label_clean = (label or "").strip()[:140]
        if not label_clean:
            raise ValueError("watch label is required")
        watch_id = f"wt_{uuid.uuid4().hex[:10]}"
        now = policy.iso_utc()
        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                conn.execute(
                    "INSERT INTO watches(id, kind, label, target, condition_json, last_state, status, cooldown_hours, last_triggered_at, created_at) "
                    "VALUES (?, ?, ?, ?, ?, '', 'active', ?, NULL, ?)",
                    (
                        watch_id,
                        kind_clean,
                        label_clean,
                        (target or "").strip()[:400],
                        json.dumps(dict(condition or {})),
                        max(0.5, min(168.0, float(cooldown_hours))),
                        now,
                    ),
                )
                conn.commit()
                return dict(conn.execute("SELECT * FROM watches WHERE id=?", (watch_id,)).fetchone())

    def list_watches(self, *, active_only: bool = True) -> List[Dict[str, Any]]:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                sql = "SELECT * FROM watches WHERE status='active' ORDER BY created_at DESC" if active_only else "SELECT * FROM watches ORDER BY created_at DESC"
                out = []
                for row in conn.execute(sql).fetchall():
                    d = dict(row)
                    try:
                        d["condition"] = json.loads(d.pop("condition_json", "{}") or "{}")
                    except ValueError:
                        d["condition"] = {}
                    out.append(d)
                return out

    def update_watch_state(
        self,
        watch_id: str,
        *,
        last_state: Optional[str] = None,
        triggered: bool = False,
        condition: Optional[Mapping[str, Any]] = None,
        status: Optional[str] = None,
    ) -> None:
        now = policy.iso_utc()
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                updates: Dict[str, Any] = {}
                if last_state is not None:
                    updates["last_state"] = last_state
                if triggered:
                    updates["last_triggered_at"] = now
                if condition is not None:
                    updates["condition_json"] = json.dumps(dict(condition))
                if status is not None:
                    updates["status"] = str(status).strip()[:24]
                if updates:
                    cols = ", ".join(f"{k}=?" for k in updates)
                    conn.execute(f"UPDATE watches SET {cols} WHERE id=?", (*updates.values(), watch_id))
                    conn.commit()

    def expire_watch(self, watch_id: str) -> None:
        self.update_watch_state(watch_id, status="expired")

    def delete_watch(self, watch_id: str) -> bool:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return False
            with closing(conn):
                cur = conn.execute("DELETE FROM watches WHERE id=?", (watch_id,))
                conn.commit()
                return cur.rowcount > 0

    # ── Patterns (Repetition Spotter) ──────────────────────────────────────────

    def record_pattern(self, *, fingerprint: str, intent_label: str, sample_prompt: str, session_id: str = "") -> Dict[str, Any]:
        now = policy.iso_utc()
        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                row = conn.execute("SELECT * FROM patterns WHERE fingerprint=?", (fingerprint,)).fetchone()
                if row is not None:
                    sessions = json.loads(row["sessions_json"] or "[]")
                    sid = (session_id or "").strip()
                    if sid and sid not in sessions:
                        sessions = (sessions + [sid])[-20:]
                    new_count = int(row["count"]) + 1
                    conn.execute(
                        "UPDATE patterns SET count=?, sessions_json=?, last_seen_at=?, sample_prompt=? WHERE id=?",
                        (new_count, json.dumps(sessions), now, sample_prompt[:240], row["id"]),
                    )
                    conn.commit()
                    return dict(conn.execute("SELECT * FROM patterns WHERE id=?", (row["id"],)).fetchone())

                pat_id = f"pt_{uuid.uuid4().hex[:10]}"
                sessions = [session_id.strip()] if (session_id or "").strip() else []
                conn.execute(
                    "INSERT INTO patterns(id, fingerprint, intent_label, sample_prompt, count, sessions_json, first_seen_at, last_seen_at, suggested_offer_id, dismissed) "
                    "VALUES (?, ?, ?, ?, 1, ?, ?, ?, NULL, 0)",
                    (pat_id, fingerprint, intent_label[:120], sample_prompt[:240], json.dumps(sessions), now, now),
                )
                conn.commit()
                return dict(conn.execute("SELECT * FROM patterns WHERE id=?", (pat_id,)).fetchone())

    def mark_pattern_suggested(self, pattern_id: str, offer_id: str) -> None:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                conn.execute("UPDATE patterns SET suggested_offer_id=? WHERE id=?", (offer_id, pattern_id))
                conn.commit()

    # ── Audit Log ──────────────────────────────────────────────────────────────

    def log_audit(
        self,
        *,
        event_type: str,
        summary: str,
        category: str = "",
        tier: int = 0,
        trigger: str = "",
        outcome: str = "",
        tokens_used: int = 0,
        cost_usd: Optional[float] = None,
        details: Optional[Mapping[str, Any]] = None,
    ) -> None:
        now = policy.iso_utc()
        entry_id = f"au_{uuid.uuid4().hex[:12]}"
        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                conn.execute(
                    "INSERT INTO audit_log(id, at, event_type, category, tier, trigger, summary, outcome, tokens_used, cost_usd, details_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        entry_id,
                        now,
                        event_type[:60],
                        category[:40],
                        int(tier),
                        trigger[:60],
                        summary[:400],
                        outcome[:60],
                        max(0, int(tokens_used)),
                        cost_usd,
                        json.dumps(dict(details or {})),
                    ),
                )
                # Keep the audit table compact (latest 300 entries).
                conn.execute(
                    "DELETE FROM audit_log WHERE id NOT IN (SELECT id FROM audit_log ORDER BY at DESC, rowid DESC LIMIT 300)"
                )
                conn.commit()

    def list_audit(self, *, limit: int = 40) -> List[Dict[str, Any]]:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                rows = conn.execute(
                    "SELECT * FROM audit_log ORDER BY at DESC, rowid DESC LIMIT ?",
                    (max(1, min(200, int(limit))),),
                ).fetchall()
                out = []
                for r in rows:
                    d = dict(r)
                    try:
                        d["details"] = json.loads(d.pop("details_json", "{}") or "{}")
                    except ValueError:
                        d["details"] = {}
                    out.append(d)
                return out

    # ── Status & Overview ──────────────────────────────────────────────────────

    def note_check(self, *, trigger: str, summary: str, tokens_used: int = 0, quiet: bool = False,
                   now: Optional[datetime] = None) -> None:
        """Remember the latest check in one small record. A quiet hourly check is noted here and
        nowhere else, so it no longer pushes real events out of the short activity list."""
        record = {
            "at": policy.iso_utc(now),
            "trigger": trigger,
            "summary": summary[:300],
            "tokens_used": max(0, int(tokens_used)),
            "quiet": bool(quiet),
        }
        self.set_meta("last_check", json.dumps(record))
        if trigger == "idle_task":
            self.set_meta("last_auto_check_at", record["at"])

    def get_last_check(self) -> Optional[Dict[str, Any]]:
        raw = self.get_meta("last_check")
        if not raw:
            return None
        try:
            found = json.loads(raw)
        except ValueError:
            return None
        return found if isinstance(found, dict) else None

    def get_status(self, *, now_local: Optional[datetime] = None, inbox: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        settings = self.get_settings()
        now_local = now_local or clock.to_local()
        quiet = policy.is_quiet_hours(now_local, settings["quiet_start"], settings["quiet_end"])
        # [proactivity-080] Today's counts (since local midnight); the *_24h keys carry them for an older app.
        offers_24h = self.count_recent_offers(min_tier=1, since=self._today_start())
        interrupts_24h = self.count_recent_offers(min_tier=2, since=self._today_start())
        pending_offer_rows = self.list_offers(status="pending", limit=200)
        pending_offers = len(pending_offer_rows)
        waiting_offers = sum(
            1
            for offer in pending_offer_rows
            if offer.get("delivered_to") not in ("ideas", "checkin")
            and not (offer.get("delivered_to") == "chat" and not offer.get("said_at"))
        )
        open_loops = len(self.list_loops(status="open", limit=300))
        snoozed_loops = len(self.list_loops(status="snoozed", limit=300))
        active_watches = len(self.list_watches(active_only=True))
        pending_tasks = sum(
            1 for task in self.list_recent_deck_tasks(days=7, limit=25) if task.get("status") == "pending"
        )
        last_check = self.get_last_check()
        now_utc = now_local.astimezone(timezone.utc)
        nudges = self.nudge_budget(now=now_utc, settings=settings)
        paused = pause_active(settings, now_utc)
        return {
            "plugin": PLUGIN_ID,
            "version": policy.BETA_VERSION,
            "beta": True,
            "beta_label": policy.BETA_LABEL,
            "enabled": bool(settings["enabled"]),
            "autonomy_mode": settings["autonomy_mode"],
            "quiet_hours_active": quiet,
            "timezone": clock.zone_name(),
            "local_time": now_local.strftime("%H:%M"),
            "budgets": {
                "offers_used_24h": offers_24h,
                "offers_limit_24h": int(settings["daily_offer_budget"]),
                "interrupts_used_24h": interrupts_24h,
                "interrupts_limit_24h": int(settings["daily_interrupt_budget"]),
                "offers_used_today": offers_24h,
                "offers_limit_today": int(settings["daily_offer_budget"]),
                # [proactivity-080] The allowance resets at local midnight; the 24h keys stay for older
                # apps and carry the same (today) numbers.
                "messages_used_24h": nudges["used"],
                "messages_limit_24h": nudges["limit"],
                "messages_used_today": nudges["used"],
                "messages_limit_today": nudges["limit"],
                "messages_reset_at": nudges["reset_at"],
            },
            "nudges_paused_until": nudges["paused_until"],
            "paused_until": (settings.get("paused_until") or None) if paused is not None else None,
            "missed_checkin": self.missed_checkin(),
            "schedule_trouble": self.schedule_trouble(),
            "quiet_clash": self.quiet_clash(settings),
            "counts": {
                "pending_offers": pending_offers,
                "waiting_offers": waiting_offers,
                "open_loops": open_loops,
                "snoozed_loops": snoozed_loops,
                "active_watches": active_watches,
                "pending_tasks": pending_tasks,
            },
            "next_checkin": self.next_checkin(settings, now_local),
            "last_checkin": self.last_checkin(),
            "last_check": last_check,
            "last_sweep": last_check,   # 0.2.0 name, kept for an older page still open in a browser
            "last_auto_check_at": self.get_meta("last_auto_check_at"),
            "inbox": _inbox_with_where(inbox),
            "brief_job": self.get_meta("brief_job_state") or "",
            "midday_job": self.get_meta("midday_job_state") or "",
            "evening_job": self.get_meta("evening_job_state") or "",
            "radar_job": self.get_meta("radar_job_state") or "",
            "deckCards": True,
            "deckCardsShown": self.deck_cards_enabled(),
            "gbrain_available": _gbrain_available(),
            "settings": settings,
        }

    def missed_checkin(self) -> Optional[Dict[str, Any]]:
        """[proactivity-080] ``{"slot", "date", "reason"}`` for a scheduled morning check-in that did not
        run (set by the hourly scan, cleared when the next one runs), else None."""
        try:
            found = json.loads(self.get_meta("missed_checkin") or "null")
        except ValueError:
            return None
        if not isinstance(found, dict) or not found.get("date"):
            return None
        return {"slot": str(found.get("slot") or "morning"), "date": str(found["date"]), "reason": str(found.get("reason") or "")}

    def schedule_trouble(self) -> Optional[Dict[str, str]]:
        """[proactivity-080] The first scheduled job Hermes would not set up, in plain words, or None.
        ``kind`` is ``refused`` (try again may work) or ``unsupported`` (this Hermes has no scheduler)."""
        for job, meta_key in (
            ("morning", "brief_job_state"),
            ("midday", "midday_job_state"),
            ("evening", "evening_job_state"),
            ("radar", "radar_job_state"),
        ):
            state = str(self.get_meta(meta_key) or "")
            if state == "degraded":
                return {"job": job, "kind": "refused", "message": f"Hermes refused the {_SCHEDULE_WORDS[job]} timer."}
            if state == "unavailable":
                return {"job": job, "kind": "unsupported", "message": "This Hermes can't run scheduled jobs."}
        return None

    @staticmethod
    def quiet_clash(settings: Mapping[str, Any]) -> List[Dict[str, str]]:
        """[proactivity-080] Check-ins and heads-ups set inside quiet hours: ``[{"slot", "at", "quiet_end"}]``.
        The night-before heads-up is included (it is skipped inside quiet hours)."""
        out: List[Dict[str, str]] = []
        if not settings.get("enabled"):
            return out
        qs, qe = str(settings.get("quiet_start") or "22:00"), str(settings.get("quiet_end") or "08:00")
        slots = (
            ("morning", "checkin_time", "08:00", bool(settings.get("morning_checkin", True))),
            ("midday", "midday_time", "13:00", bool(settings.get("midday_checkin", False))),
            ("evening", "evening_time", "20:30", bool(settings.get("evening_lookahead", True))),
        )
        for slot, key, fallback, wanted in slots:
            if not wanted:
                continue
            hh, mm = policy.parse_hhmm(str(settings.get(key) or fallback), policy.parse_hhmm(fallback, (8, 0)))
            if policy.is_quiet_hours(datetime(2000, 1, 3, hh, mm), qs, qe):
                out.append({"slot": slot, "at": f"{hh:02d}:{mm:02d}", "quiet_end": qe})
        return out

    @staticmethod
    def next_checkin(settings: Mapping[str, Any], now_local: datetime) -> Optional[Dict[str, Any]]:
        """The next scheduled check-in on the Hermes clock, from the settings alone:
        ``{"at": ISO with offset, "slot": "morning"|"midday", "weekdays_only": bool}``, or None
        when none is due in the coming week. It says what is asked for; whether the job could be
        scheduled is ``brief_job`` / ``midday_job``."""
        if not settings.get("enabled"):
            return None
        if str(settings.get("autonomy_mode") or "prep").lower() == "observe":
            return None
        # [proactivity-080] "Only on the Proactivity page" posts no check-ins at all.
        if str(settings.get("finds_go_to") or "chat") == "page":
            return None
        weekdays_rule = str(settings.get("checkin_days") or "daily").strip().lower() == "weekdays"
        pause_end = pause_active(settings, now_local.astimezone(timezone.utc))
        slots: List[Tuple[str, int, int, bool]] = []
        if bool(settings.get("morning_checkin", True)):
            hh, mm = policy.parse_hhmm(str(settings.get("checkin_time") or "08:00"), (8, 0))
            slots.append(("morning", hh, mm, weekdays_rule))
        if settings.get("midday_checkin"):
            # [proactivity-080] Midday follows the one "Active days" rule too (it was weekdays only).
            hh, mm = policy.parse_hhmm(str(settings.get("midday_time") or "13:00"), (13, 0))
            slots.append(("midday", hh, mm, weekdays_rule))
        if not slots:
            return None
        tz = now_local.tzinfo
        # Prefer a real named ZoneInfo when available so daylight-saving transitions keep the wall clock right.
        if tz is not None and type(tz).__name__ == "timezone":
            try:
                from zoneinfo import ZoneInfo

                named = clock.zone_name()
                if "/" in named:
                    zi = ZoneInfo(named)
                    if now_local.utcoffset() == now_local.astimezone(zi).utcoffset():
                        tz = zi
                        now_local = now_local.astimezone(zi)
            except Exception:
                pass
        for offset in range(8):
            day = (now_local + timedelta(days=offset)).date()
            best: Optional[Tuple[datetime, str, bool]] = None
            for slot, hh, mm, weekdays in slots:
                if weekdays and day.weekday() >= 5:
                    continue
                at = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz)
                if at <= now_local:
                    continue
                if pause_end is not None and at < pause_end:
                    continue
                if best is None or at < best[0]:
                    best = (at, slot, weekdays)
            if best is not None:
                return {"at": best[0].isoformat(timespec="seconds"), "slot": best[1], "weekdays_only": best[2]}
        return None

    def last_checkin(self) -> Optional[Dict[str, Any]]:
        """The newest check-in, as the page's top line needs it, or None before the first one."""
        rows = self.list_checkins(limit=1)
        if not rows:
            return None
        row = rows[0]
        return {
            "id": row.get("id"),
            "slot": row.get("slot"),
            "started_at": row.get("started_at"),
            "outcome": row.get("outcome") or "",
            "card_ids": list(row.get("card_ids") or []),
            "tool_calls": int(row.get("tool_calls") or 0),
            "blocked_calls": int(row.get("blocked_calls") or 0),
        }

    def get_turn_snapshot(self, *, hours: int = 48, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Single-connection lightweight read for `pre_llm_call` on ordinary user turns."""
        settings = self.get_settings()
        if not settings.get("enabled"):
            return {"settings": settings, "open_loops": [], "pending_offers": [], "said_offers": []}
        cutoff = policy.iso_utc((now or policy.utc_now()) - timedelta(hours=hours))
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return {"settings": settings, "open_loops": [], "pending_offers": [], "said_offers": []}
            with closing(conn):
                open_loops = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM loops WHERE status='open' ORDER BY priority ASC, COALESCE(due_at, '9999') ASC, updated_at DESC LIMIT 30"
                    ).fetchall()
                ]
                pending_offers = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM offers WHERE status='pending' ORDER BY tier DESC, created_at DESC LIMIT 12"
                    ).fetchall()
                ]
                said_offers = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM offers WHERE status='pending' AND said_at IS NOT NULL AND said_at >= ? ORDER BY said_at DESC LIMIT 6",
                        (cutoff,),
                    ).fetchall()
                ]
        return {
            "settings": settings,
            "open_loops": open_loops,
            "pending_offers": pending_offers,
            "said_offers": said_offers,
        }

    # ── Check-ins & Hand-offs (0.6.0) ──────────────────────────────────────────

    @staticmethod
    def _reap_stale_checkins_conn(conn: sqlite3.Connection, *, now: Optional[datetime] = None) -> int:
        """Auto-reap abandoned 'running' check-ins whose post_llm_call never fired.

        Sets `finished_at = started_at` (never advancing the watermark into the future) and
        marks `outcome = 'timed_out'` so crashed turns never clip the next check-in's delta window.
        """
        stale_cutoff = policy.iso_utc((now or policy.utc_now()) - timedelta(minutes=REAP_STALE_MINUTES))
        cur = conn.execute(
            "UPDATE checkins SET finished_at=started_at, outcome='timed_out' "
            "WHERE finished_at IS NULL AND outcome='running' AND started_at < ?",
            (stale_cutoff,),
        )
        return cur.rowcount

    def open_checkin(
        self,
        *,
        slot: str,
        local_date: str,
        trigger: str = "cron",
        session_id: str = "",
        turn_id: str = "",
        packet_chars: int = 0,
        packet_summary: Optional[Mapping[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        ck_id = f"ck_{uuid.uuid4().hex[:12]}"
        now_dt = now or policy.utc_now()
        now_iso = policy.iso_utc(now_dt)
        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                self._reap_stale_checkins_conn(conn, now=now_dt)
                conn.execute(
                    """
                    INSERT INTO checkins(
                        id, slot, local_date, trigger, session_id, turn_id, started_at,
                        finished_at, outcome, tool_calls, blocked_calls, card_ids_json,
                        packet_chars, packet_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'running', 0, 0, '[]', ?, ?)
                    """,
                    (
                        ck_id,
                        (slot or "morning")[:24],
                        (local_date or "")[:16],
                        (trigger or "cron")[:32],
                        (session_id or "")[:120],
                        (turn_id or "")[:120],
                        now_iso,
                        max(0, int(packet_chars)),
                        json.dumps(dict(packet_summary or {}))[:4000],
                    ),
                )
                conn.commit()
                return self._decode_checkin(dict(conn.execute("SELECT * FROM checkins WHERE id=?", (ck_id,)).fetchone()))

    def increment_checkin_calls(self, checkin_id: str, *, allowed: bool) -> None:
        if not checkin_id:
            return
        col = "tool_calls" if allowed else "blocked_calls"
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                conn.execute(f"UPDATE checkins SET {col} = {col} + 1 WHERE id=?", (checkin_id,))
                conn.commit()

    def attach_checkin_cards(self, checkin_id: str, card_ids: Sequence[str]) -> None:
        if not checkin_id or not card_ids:
            return
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                row = conn.execute("SELECT card_ids_json FROM checkins WHERE id=?", (checkin_id,)).fetchone()
                if row is None:
                    return
                try:
                    existing = json.loads(row["card_ids_json"] or "[]")
                except ValueError:
                    existing = []
                merged = list(existing)
                for cid in card_ids:
                    if cid not in merged:
                        merged.append(cid)
                conn.execute("UPDATE checkins SET card_ids_json=? WHERE id=?", (json.dumps(merged), checkin_id))
                conn.commit()

    def finish_checkin(
        self,
        checkin_id: str,
        *,
        outcome: str,
        tool_calls: Optional[int] = None,
        blocked_calls: Optional[int] = None,
        card_ids: Optional[Sequence[str]] = None,
        now: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        if not checkin_id:
            return None
        now_iso = policy.iso_utc(now)
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                row = conn.execute("SELECT * FROM checkins WHERE id=?", (checkin_id,)).fetchone()
                if row is None:
                    return None
                tc = int(row["tool_calls"] or 0) if tool_calls is None else max(int(row["tool_calls"] or 0), int(tool_calls))
                bc = int(row["blocked_calls"] or 0) if blocked_calls is None else max(int(row["blocked_calls"] or 0), int(blocked_calls))
                cjson = row["card_ids_json"]
                if card_ids is not None:
                    cjson = json.dumps(list(card_ids))
                conn.execute(
                    "UPDATE checkins SET finished_at=?, outcome=?, tool_calls=?, blocked_calls=?, card_ids_json=? WHERE id=?",
                    (now_iso, (outcome or "said")[:32], tc, bc, cjson, checkin_id),
                )
                conn.commit()
                return self._decode_checkin(dict(conn.execute("SELECT * FROM checkins WHERE id=?", (checkin_id,)).fetchone()))

    def get_checkin(self, checkin_id: str) -> Optional[Dict[str, Any]]:
        if not checkin_id:
            return None
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                row = conn.execute("SELECT * FROM checkins WHERE id=?", (checkin_id,)).fetchone()
                return self._decode_checkin(dict(row)) if row else None

    def get_last_finished_checkin(self, *, slots: Optional[Sequence[str]] = None) -> Optional[Dict[str, Any]]:
        """Most recent successfully completed check-in (excludes timed_out / failed / running)."""
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                if self._reap_stale_checkins_conn(conn) > 0:
                    conn.commit()
                clean_slots = [str(s).strip() for s in (slots or ()) if str(s).strip()]
                if clean_slots:
                    ph = ",".join("?" for _ in clean_slots)
                    row = conn.execute(
                        f"SELECT * FROM checkins WHERE finished_at IS NOT NULL "
                        f"AND outcome NOT IN ('timed_out', 'failed', 'running') AND slot IN ({ph}) "
                        "ORDER BY finished_at DESC, rowid DESC LIMIT 1",
                        tuple(clean_slots),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT * FROM checkins WHERE finished_at IS NOT NULL "
                        "AND outcome NOT IN ('timed_out', 'failed', 'running') "
                        "ORDER BY finished_at DESC, rowid DESC LIMIT 1"
                    ).fetchone()
                return self._decode_checkin(dict(row)) if row else None

    def list_checkins(self, *, limit: int = 20) -> List[Dict[str, Any]]:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                if self._reap_stale_checkins_conn(conn) > 0:
                    conn.commit()
                rows = conn.execute(
                    "SELECT * FROM checkins ORDER BY started_at DESC, rowid DESC LIMIT ?",
                    (max(1, min(100, int(limit))),),
                ).fetchall()
                return [self._decode_checkin(dict(r)) for r in rows]

    @staticmethod
    def _decode_checkin(row: Dict[str, Any]) -> Dict[str, Any]:
        try:
            row["card_ids"] = json.loads(row.pop("card_ids_json", "[]") or "[]")
        except ValueError:
            row["card_ids"] = []
        try:
            row["packet"] = json.loads(row.pop("packet_json", "{}") or "{}")
        except ValueError:
            row["packet"] = {}
        return row

    def save_hand_off(
        self,
        *,
        kind: str,
        context: str,
        delivery_id: str = "",
        hand_off_id: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        hid = (hand_off_id or f"n_{uuid.uuid4().hex[:10]}")[:36]
        now_iso = policy.iso_utc(now)
        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                conn.execute(
                    "INSERT INTO hand_offs(id, kind, context, delivery_id, turn_id, session_id, created_at, used_at, finished_at) "
                    "VALUES (?, ?, ?, ?, '', '', ?, NULL, NULL) "
                    "ON CONFLICT(id) DO UPDATE SET context=excluded.context, delivery_id=excluded.delivery_id, "
                    "created_at=excluded.created_at",
                    (hid, (kind or "nudge")[:24], str(context or "")[:9000], (delivery_id or "")[:80], now_iso),
                )
                conn.commit()
                return dict(conn.execute("SELECT * FROM hand_offs WHERE id=?", (hid,)).fetchone())

    def get_hand_off(self, hand_off_id: str) -> Optional[Dict[str, Any]]:
        if not hand_off_id:
            return None
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                row = conn.execute("SELECT * FROM hand_offs WHERE id=?", (hand_off_id,)).fetchone()
                return dict(row) if row else None

    def bind_hand_off_turn(self, hand_off_id: str, *, turn_id: str, session_id: str = "", now: Optional[datetime] = None) -> None:
        if not hand_off_id:
            return
        now_iso = policy.iso_utc(now)
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                conn.execute(
                    "UPDATE hand_offs SET turn_id=?, session_id=?, used_at=? WHERE id=?",
                    ((turn_id or "")[:120], (session_id or "")[:120], now_iso, hand_off_id),
                )
                conn.commit()

    def update_checkin_packet(
        self,
        checkin_id: str,
        *,
        packet_chars: int = 0,
        packet_summary: Optional[Mapping[str, Any]] = None,
    ) -> None:
        if not checkin_id:
            return
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                conn.execute(
                    "UPDATE checkins SET packet_chars=?, packet_json=? WHERE id=?",
                    (max(0, int(packet_chars)), json.dumps(dict(packet_summary or {}))[:4000], checkin_id),
                )
                conn.commit()

    def increment_hand_off_calls(self, hand_off_id: str, *, allowed: bool, is_deck: bool = False) -> None:
        if not hand_off_id:
            return
        col = "tool_calls" if allowed else "blocked_calls"
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                if allowed and is_deck:
                    conn.execute(
                        f"UPDATE hand_offs SET {col} = {col} + 1, deck_calls = deck_calls + 1 WHERE id=?",
                        (hand_off_id,),
                    )
                else:
                    conn.execute(f"UPDATE hand_offs SET {col} = {col} + 1 WHERE id=?", (hand_off_id,))
                conn.commit()

    def set_hand_off_delivery(self, hand_off_id: str, delivery_id: str) -> None:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                conn.execute("UPDATE hand_offs SET delivery_id=? WHERE id=?", ((delivery_id or "")[:80], hand_off_id))
                conn.commit()

    def finish_hand_off(self, hand_off_id: str, *, now: Optional[datetime] = None) -> None:
        if not hand_off_id:
            return
        now_iso = policy.iso_utc(now)
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return
            with closing(conn):
                conn.execute("UPDATE hand_offs SET finished_at=? WHERE id=?", (now_iso, hand_off_id))
                conn.commit()

    def find_active_fence_by_turn(self, turn_id: str) -> Optional[Dict[str, Any]]:
        """Persisted lookup for an in-flight fenced turn (survives process splits/restarts)."""
        tid = (turn_id or "").strip()
        if not tid:
            return None
        cutoff = policy.iso_utc(policy.utc_now() - timedelta(minutes=120))
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                ck = conn.execute(
                    "SELECT id, slot, session_id, tool_calls, blocked_calls, card_ids_json, packet_json FROM checkins "
                    "WHERE turn_id=? AND finished_at IS NULL AND started_at >= ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                    (tid, cutoff),
                ).fetchone()
                if ck is not None:
                    try:
                        cids = json.loads(ck["card_ids_json"] or "[]")
                    except ValueError:
                        cids = []
                    try:
                        pkt_meta = json.loads(ck["packet_json"] or "{}")
                    except ValueError:
                        pkt_meta = {}
                    slot_str = str(ck["slot"] or "")
                    return {
                        "kind": slot_str if slot_str in ("radar", "evening") else "checkin",
                        "ref": str(ck["id"]),
                        "turn_id": tid,
                        "session_id": str(ck["session_id"] or ""),
                        "tool_calls": int(ck["tool_calls"] or 0),
                        "blocked_calls": int(ck["blocked_calls"] or 0),
                        "deck_calls": 1 if cids else 0,
                        "deny_all": bool(pkt_meta.get("deny_all")) if isinstance(pkt_meta, dict) else False,
                    }
                ho = conn.execute(
                    "SELECT id, session_id, tool_calls, blocked_calls, deck_calls FROM hand_offs "
                    "WHERE turn_id=? AND finished_at IS NULL AND COALESCE(used_at, created_at) >= ? "
                    "ORDER BY COALESCE(used_at, created_at) DESC, rowid DESC LIMIT 1",
                    (tid, cutoff),
                ).fetchone()
                if ho is not None:
                    return {
                        "kind": "nudge",
                        "ref": str(ho["id"]),
                        "turn_id": tid,
                        "session_id": str(ho["session_id"] or ""),
                        "tool_calls": int(ho["tool_calls"] or 0),
                        "blocked_calls": int(ho["blocked_calls"] or 0),
                        "deck_calls": int(ho["deck_calls"] or 0),
                    }
                return None

    def find_active_fence_by_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Fallback lookup for hosts/handlers that omit `turn_id`."""
        sid = (session_id or "").strip()
        if not sid:
            return None
        cutoff = policy.iso_utc(policy.utc_now() - timedelta(minutes=60))
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                ck = conn.execute(
                    "SELECT id, slot, turn_id, session_id, tool_calls, blocked_calls, card_ids_json, packet_json FROM checkins "
                    "WHERE session_id=? AND finished_at IS NULL AND started_at >= ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                    (sid, cutoff),
                ).fetchone()
                if ck is not None:
                    try:
                        cids = json.loads(ck["card_ids_json"] or "[]")
                    except ValueError:
                        cids = []
                    try:
                        pkt_meta = json.loads(ck["packet_json"] or "{}")
                    except ValueError:
                        pkt_meta = {}
                    slot_str = str(ck["slot"] or "")
                    return {
                        "kind": slot_str if slot_str in ("radar", "evening") else "checkin",
                        "ref": str(ck["id"]),
                        "turn_id": str(ck["turn_id"] or ""),
                        "session_id": sid,
                        "tool_calls": int(ck["tool_calls"] or 0),
                        "blocked_calls": int(ck["blocked_calls"] or 0),
                        "deck_calls": 1 if cids else 0,
                        "deny_all": bool(pkt_meta.get("deny_all")) if isinstance(pkt_meta, dict) else False,
                    }
                ho = conn.execute(
                    "SELECT id, turn_id, session_id, tool_calls, blocked_calls, deck_calls FROM hand_offs "
                    "WHERE session_id=? AND finished_at IS NULL AND COALESCE(used_at, created_at) >= ? "
                    "ORDER BY COALESCE(used_at, created_at) DESC, rowid DESC LIMIT 1",
                    (sid, cutoff),
                ).fetchone()
                if ho is not None:
                    return {
                        "kind": "nudge",
                        "ref": str(ho["id"]),
                        "turn_id": str(ho["turn_id"] or ""),
                        "session_id": sid,
                        "tool_calls": int(ho["tool_calls"] or 0),
                        "blocked_calls": int(ho["blocked_calls"] or 0),
                        "deck_calls": int(ho["deck_calls"] or 0),
                    }
                return None

    def find_latest_running_checkin(
        self,
        *,
        slot: Optional[str] = None,
        exclude_slots: Optional[Sequence[str]] = None,
        max_age_minutes: int = 15,
    ) -> Optional[Dict[str, Any]]:
        """Most recent unfinished check-in (keeps deck/radar attribution intact after session-ID rotation)."""
        cutoff = policy.iso_utc(policy.utc_now() - timedelta(minutes=max(1, int(max_age_minutes))))
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                clauses = ["finished_at IS NULL", "started_at >= ?"]
                params: List[Any] = [cutoff]
                if slot:
                    clauses.append("slot = ?")
                    params.append(str(slot))
                clean_ex = [str(s).strip() for s in (exclude_slots or ()) if str(s).strip()]
                if clean_ex:
                    ph = ",".join("?" for _ in clean_ex)
                    clauses.append(f"slot NOT IN ({ph})")
                    params.extend(clean_ex)
                row = conn.execute(
                    f"SELECT * FROM checkins WHERE {' AND '.join(clauses)} "
                    "ORDER BY started_at DESC, rowid DESC LIMIT 1",
                    tuple(params),
                ).fetchone()
                return self._decode_checkin(dict(row)) if row else None

    # ── Taste Memory (0.6.0) ───────────────────────────────────────────────────

    def get_taste(self, topic_key: str) -> Optional[Dict[str, Any]]:
        if not topic_key:
            return None
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                row = conn.execute("SELECT * FROM taste WHERE topic_key=?", (topic_key,)).fetchone()
                return dict(row) if row else None

    def upsert_taste(
        self,
        *,
        topic_key: str,
        label: str,
        category: str,
        shown: int,
        started: int,
        hidden: int,
        ignored: int,
        consecutive_hides: int,
        last_shown_at: Optional[str],
        last_started_at: Optional[str],
        last_hidden_at: Optional[str],
        suppressed_until: Optional[str],
        updated_at: str,
    ) -> Dict[str, Any]:
        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                conn.execute(
                    """
                    INSERT INTO taste(
                        topic_key, label, category, shown, started, hidden, ignored,
                        consecutive_hides, last_shown_at, last_started_at, last_hidden_at,
                        suppressed_until, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(topic_key) DO UPDATE SET
                        label=excluded.label,
                        category=CASE WHEN excluded.category != '' THEN excluded.category ELSE taste.category END,
                        shown=excluded.shown,
                        started=excluded.started,
                        hidden=excluded.hidden,
                        ignored=excluded.ignored,
                        consecutive_hides=excluded.consecutive_hides,
                        last_shown_at=excluded.last_shown_at,
                        last_started_at=excluded.last_started_at,
                        last_hidden_at=excluded.last_hidden_at,
                        suppressed_until=excluded.suppressed_until,
                        updated_at=excluded.updated_at
                    """,
                    (
                        topic_key[:120], label[:100], category[:40],
                        int(shown), int(started), int(hidden), int(ignored), int(consecutive_hides),
                        last_shown_at, last_started_at, last_hidden_at, suppressed_until, updated_at,
                    ),
                )
                conn.commit()
                return dict(conn.execute("SELECT * FROM taste WHERE topic_key=?", (topic_key[:120],)).fetchone())

    def list_taste(self, *, limit: int = 100) -> List[Dict[str, Any]]:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                rows = conn.execute(
                    "SELECT * FROM taste ORDER BY updated_at DESC LIMIT ?",
                    (max(1, min(300, int(limit))),),
                ).fetchall()
                return [dict(r) for r in rows]

    def delete_taste(self, topic_key: str) -> bool:
        """Delete a topic from taste AND clear matching suppressed siblings + hidden cards so Allow Again works immediately."""
        taste_mod = _taste_module()
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return False
            with closing(conn):
                target_row = conn.execute("SELECT * FROM taste WHERE topic_key=?", (topic_key,)).fetchone()
                target_dict = dict(target_row) if target_row is not None else {}
                cur = conn.execute("DELETE FROM taste WHERE topic_key=?", (topic_key,))
                removed = cur.rowcount > 0
                if removed and taste_mod is not None:
                    base_toks = (
                        set(topic_key.split("|"))
                        if "|" in topic_key and not topic_key.startswith("cat:")
                        else taste_mod.topic_tokens(str(target_dict.get("label") or topic_key))
                    )
                    if base_toks:
                        # Clear suppression on any near-duplicate taste rows.
                        for sibling in conn.execute("SELECT topic_key, label FROM taste WHERE suppressed_until IS NOT NULL").fetchall():
                            skey = str(sibling["topic_key"] or "")
                            stoks = set(skey.split("|")) if "|" in skey and not skey.startswith("cat:") else taste_mod.topic_tokens(str(sibling["label"] or ""))
                            inter = base_toks & stoks
                            if base_toks == stoks or (len(inter) >= 2 and taste_mod._jaccard(base_toks, stoks) >= taste_mod.SUPPRESSION_JACCARD):
                                conn.execute("UPDATE taste SET suppressed_until=NULL, consecutive_hides=0 WHERE topic_key=?", (skey,))
                        # Expire matching recent hidden cards so 7-day recent-card dedupe doesn't keep blocking the topic.
                        for card in conn.execute("SELECT card_id, topic_key, title FROM deck_tasks WHERE status='hidden'").fetchall():
                            ctoks = taste_mod.topic_tokens(str(card["title"] or ""))
                            if str(card["topic_key"] or "") == topic_key or (
                                ctoks and (base_toks == ctoks or (len(base_toks & ctoks) >= 2 and taste_mod._jaccard(base_toks, ctoks) >= taste_mod.SUPPRESSION_JACCARD))
                            ):
                                conn.execute("UPDATE deck_tasks SET status='expired' WHERE card_id=?", (card["card_id"],))
                conn.commit()
                return removed

    def clear_taste_suppression(self) -> int:
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return 0
            with closing(conn):
                cur = conn.execute("UPDATE taste SET suppressed_until=NULL, consecutive_hides=0")
                conn.commit()
                return cur.rowcount

    # ── Task Deck Cards (0.5.0 / 0.6.0) ────────────────────────────────────────

    def deck_cards_enabled(self) -> bool:
        """True once a native Hermes HQ client has announced support for ``proactive_task_deck``."""
        try:
            return self.get_meta("deck_cards_shown") == "1"
        except (sqlite3.Error, OSError):
            return False

    def set_deck_cards_enabled(self, shown: bool = True) -> None:
        self.set_meta("deck_cards_shown", "1" if shown else "0")

    def save_deck_task(
        self,
        *,
        card_id: str,
        title: str,
        pitch: str,
        action_prompt: str,
        icon: str = "lightbulb",
        category: str = "prepared_draft",
        offer_id: Optional[str] = None,
        loop_id: Optional[str] = None,
        topic_key: str = "",
        source: str = "",
        checkin_id: Optional[str] = None,
        ttl_hours: float = 72.0,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        now_dt = now or policy.utc_now()
        now_iso = policy.iso_utc(now_dt)
        expires = policy.iso_utc(now_dt + timedelta(hours=max(6.0, float(ttl_hours))))
        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                conn.execute(
                    """
                    INSERT INTO deck_tasks(
                        card_id, offer_id, loop_id, category, icon, title, pitch,
                        action_prompt, topic_key, source, checkin_id, expires_at,
                        status, created_at, answered_at, executed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL, NULL)
                    ON CONFLICT(card_id) DO UPDATE SET
                        offer_id=COALESCE(excluded.offer_id, deck_tasks.offer_id),
                        loop_id=COALESCE(excluded.loop_id, deck_tasks.loop_id),
                        category=excluded.category,
                        icon=excluded.icon,
                        title=excluded.title,
                        pitch=excluded.pitch,
                        action_prompt=CASE WHEN excluded.action_prompt != '' THEN excluded.action_prompt ELSE deck_tasks.action_prompt END,
                        topic_key=CASE WHEN excluded.topic_key != '' THEN excluded.topic_key ELSE deck_tasks.topic_key END,
                        source=CASE WHEN excluded.source != '' THEN excluded.source ELSE deck_tasks.source END,
                        checkin_id=COALESCE(excluded.checkin_id, deck_tasks.checkin_id),
                        expires_at=excluded.expires_at,
                        status='pending',
                        created_at=excluded.created_at,
                        answered_at=NULL,
                        executed_at=NULL
                    """,
                    (
                        card_id[:32],
                        offer_id,
                        loop_id,
                        category[:40],
                        icon[:30],
                        title[:120],
                        pitch[:360],
                        action_prompt[:2000],
                        topic_key[:120],
                        source[:100],
                        checkin_id,
                        expires,
                        now_iso,
                    ),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM deck_tasks WHERE card_id=?", (card_id[:32],)).fetchone()
                return dict(row)

    def get_deck_task(self, card_id: str) -> Optional[Dict[str, Any]]:
        if not card_id:
            return None
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None
            with closing(conn):
                row = conn.execute("SELECT * FROM deck_tasks WHERE card_id=?", (card_id[:32],)).fetchone()
                return dict(row) if row else None

    def list_recent_deck_tasks(
        self,
        *,
        days: int = 7,
        limit: int = 40,
        now: Optional[datetime] = None,
        exclude_expired: bool = False,
    ) -> List[Dict[str, Any]]:
        cutoff = policy.iso_utc((now or policy.utc_now()) - timedelta(days=max(1, int(days))))
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                if exclude_expired:
                    rows = conn.execute(
                        "SELECT * FROM deck_tasks WHERE created_at >= ? AND status <> 'expired' "
                        "ORDER BY created_at DESC LIMIT ?",
                        (cutoff, max(1, min(200, int(limit)))),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM deck_tasks WHERE created_at >= ? ORDER BY created_at DESC LIMIT ?",
                        (cutoff, max(1, min(200, int(limit)))),
                    ).fetchall()
                return [dict(r) for r in rows]

    def expire_stale_deck_tasks(
        self,
        *,
        before_checkin_id: Optional[str] = None,
        max_age_hours: float = 72.0,
        min_age_hours_for_prior: float = 18.0,
        now: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Mark stale pending deck cards as `expired` and return the expired rows.

        Cards from an earlier check-in are only expired once they are at least
        *min_age_hours_for_prior* old (default 18h), so a midday check-in never
        expires morning's fresh cards 5 hours after they were shown.
        """
        now_dt = now or policy.utc_now()
        now_iso = policy.iso_utc(now_dt)
        cutoff = policy.iso_utc(now_dt - timedelta(hours=max(1.0, float(max_age_hours))))
        prior_cutoff = policy.iso_utc(now_dt - timedelta(hours=max(0.0, float(min_age_hours_for_prior))))
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return []
            with closing(conn):
                if before_checkin_id:
                    rows = conn.execute(
                        "SELECT * FROM deck_tasks WHERE status='pending' AND ("
                        "(checkin_id IS NOT NULL AND checkin_id <> ? AND created_at <= ?) "
                        "OR created_at <= ? OR (expires_at IS NOT NULL AND expires_at <= ?))",
                        (before_checkin_id, prior_cutoff, cutoff, now_iso),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM deck_tasks WHERE status='pending' AND ("
                        "created_at <= ? OR (expires_at IS NOT NULL AND expires_at <= ?))",
                        (cutoff, now_iso),
                    ).fetchall()
                expired = [dict(r) for r in rows]
                for r in expired:
                    conn.execute(
                        "UPDATE deck_tasks SET status='expired', answered_at=? WHERE card_id=? AND status='pending'",
                        (now_iso, r["card_id"]),
                    )
                conn.commit()
                return expired

    def get_deck_task_states(self, *, limit: int = 500, now: Optional[datetime] = None) -> Dict[str, str]:
        """Return ``{card_id: 'started' | 'hidden' | 'expired'}`` for cross-device deck sync.

        [proactivity-080] ``expired`` (the server retired it unanswered) is sent too, so an old deck
        in the chat stops offering Start. A pending card past its ``expires_at`` reads as expired
        before the next sweep marks it."""
        now_iso = policy.iso_utc(now or policy.utc_now())
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return {}
            with closing(conn):
                rows = conn.execute(
                    "SELECT card_id, CASE WHEN status='pending' THEN 'expired' ELSE status END AS status "
                    "FROM deck_tasks WHERE status IN ('started', 'hidden', 'expired') "
                    "OR (status='pending' AND expires_at IS NOT NULL AND expires_at <= ?) "
                    "ORDER BY COALESCE(answered_at, created_at) DESC LIMIT ?",
                    (now_iso, max(1, min(1000, int(limit)))),
                ).fetchall()
                return {str(r["card_id"]): str(r["status"]) for r in rows}

    def _apply_deck_task_response(
        self,
        card_id: str,
        action: str,
        *,
        actor: str = "chat",
        now: Optional[datetime] = None,
        require_existing: bool = False,
        claim_execution: bool = False,
    ) -> tuple[Optional[Dict[str, Any]], bool]:
        """Atomically transition a deck task and update taste in ONE SQLite `BEGIN IMMEDIATE` txn.

        When ``claim_execution=True`` (used by ``pre_llm_call`` before injecting a card's execution
        plan), the claim tracks one-shot execution via ``executed_at``. This lets a native client's
        ``POST /tasks/{id}/start`` sync call mark ``status='started'`` before the chat trigger turn
        arrives without blocking legitimate execution OR double-counting taste, while still rejecting
        unknown/forged/stub cards and duplicate replays.
        """
        act = (action or "").strip().lower()
        if act in ("start", "started", "accept"):
            new_status = "started"
            cal_action = "accept"
        elif act in ("hide", "hidden", "dismiss"):
            new_status = "hidden"
            cal_action = "dismiss"
        else:
            raise ValueError("action must be start or hide")

        now_dt = now or policy.utc_now()
        now_iso = policy.iso_utc(now_dt)
        cid = (card_id or "").strip()[:32]
        if not cid:
            raise ValueError("card_id is required")

        status_changed = False
        claimed = False
        taste_mod = _taste_module()
        with _lock_for(self.db_path):
            with closing(self._connect(create=True)) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    existing_row = conn.execute("SELECT * FROM deck_tasks WHERE card_id=?", (cid,)).fetchone()
                    existing = dict(existing_row) if existing_row is not None else None
                    cur_status = str(existing.get("status") or "") if existing else ""

                    if claim_execution:
                        # Reject unknown/forged IDs and empty REST stub rows with no stored card title.
                        if existing is None or not str(existing.get("title") or "").strip():
                            conn.rollback()
                            return None, False
                        if existing.get("executed_at"):
                            conn.rollback()
                            return existing, False
                        # An expired card still starts (the person tapped it), but the plan may be stale: say so.
                        expires = str(existing.get("expires_at") or "")
                        lapsed_on = (str(existing.get("answered_at") or expires or now_iso) if cur_status == "expired"
                                     else expires if expires and expires <= now_iso else "")
                        cur = conn.execute(
                            "UPDATE deck_tasks SET status='started', answered_at=COALESCE(answered_at, ?), "
                            "executed_at=? WHERE card_id=? AND executed_at IS NULL",
                            (now_iso, now_iso, cid),
                        )
                        updated = dict(conn.execute("SELECT * FROM deck_tasks WHERE card_id=?", (cid,)).fetchone())
                        if lapsed_on:
                            moment = policy.parse_iso(lapsed_on)
                            local = clock.to_local(moment) if moment else None
                            updated["expired_on"] = f"{local:%a %b} {local.day}" if local else lapsed_on[:10]
                        claimed = cur.rowcount == 1
                        status_changed = claimed and (cur_status != "started")
                    elif existing is None:
                        if require_existing:
                            conn.rollback()
                            return None, False
                        conn.execute(
                            "INSERT INTO deck_tasks(card_id, title, pitch, status, created_at, answered_at) "
                            "VALUES (?, '', '', ?, ?, ?)",
                            (cid, new_status, now_iso, now_iso),
                        )
                        updated = dict(conn.execute("SELECT * FROM deck_tasks WHERE card_id=?", (cid,)).fetchone())
                        status_changed = True
                        claimed = True
                    elif cur_status == new_status or (cur_status == "started" and new_status == "hidden"):
                        updated = existing
                    else:
                        # Conditional SQL guard prevents stale cross-process `hide` from overwriting `started`.
                        cur = conn.execute(
                            "UPDATE deck_tasks SET status=?, answered_at=? WHERE card_id=? AND status <> 'started'",
                            (new_status, now_iso, cid),
                        )
                        updated = dict(conn.execute("SELECT * FROM deck_tasks WHERE card_id=?", (cid,)).fetchone())
                        status_changed = cur.rowcount == 1
                        claimed = status_changed

                    if status_changed and taste_mod is not None and (updated.get("topic_key") or updated.get("title")):
                        tkey = str(updated.get("topic_key") or "") or taste_mod.topic_key(
                            str(updated.get("title") or ""),
                            category=str(updated.get("category") or ""),
                        )
                        lbl = taste_mod.topic_label(str(updated.get("title") or tkey))
                        cat = str(updated.get("category") or "")[:40]
                        trow = conn.execute("SELECT * FROM taste WHERE topic_key=?", (tkey[:120],)).fetchone()
                        cur_t = dict(trow) if trow is not None else {}
                        shown = int(cur_t.get("shown") or 0)
                        started = int(cur_t.get("started") or 0)
                        hidden = int(cur_t.get("hidden") or 0)
                        ignored = int(cur_t.get("ignored") or 0)
                        consec = int(cur_t.get("consecutive_hides") or 0)
                        last_shown = cur_t.get("last_shown_at")
                        last_started = cur_t.get("last_started_at")
                        last_hidden = cur_t.get("last_hidden_at")
                        sup_until = cur_t.get("suppressed_until")
                        if new_status == "started":
                            started += 1
                            consec = 0
                            last_started = now_iso
                            sup_until = None
                        else:
                            hidden += 1
                            consec += 1
                            last_hidden = now_iso
                            sup_until = taste_mod.hide_until(consec, now_dt, current=sup_until)
                            # [proactivity-080] Keep what this hide changes, so Undo (10 minutes) can take
                            # back just this hide.
                            self._save_hide_undo_conn(
                                conn,
                                cid,
                                now_iso=now_iso,
                                now_dt=now_dt,
                                card=existing,
                                taste_row=(dict(trow) if trow is not None else None),
                                set_until=sup_until,
                            )
                        conn.execute(
                            """
                            INSERT INTO taste(
                                topic_key, label, category, shown, started, hidden, ignored,
                                consecutive_hides, last_shown_at, last_started_at, last_hidden_at,
                                suppressed_until, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(topic_key) DO UPDATE SET
                                label=excluded.label, category=excluded.category, shown=excluded.shown,
                                started=excluded.started, hidden=excluded.hidden, ignored=excluded.ignored,
                                consecutive_hides=excluded.consecutive_hides, last_shown_at=excluded.last_shown_at,
                                last_started_at=excluded.last_started_at, last_hidden_at=excluded.last_hidden_at,
                                suppressed_until=excluded.suppressed_until, updated_at=excluded.updated_at
                            """,
                            (
                                tkey[:120], lbl, cat, shown, started, hidden, ignored,
                                consec, last_shown, last_started, last_hidden, sup_until, now_iso,
                            ),
                        )
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

        if status_changed and updated is not None:
            offer_id = updated.get("offer_id")
            if offer_id:
                try:
                    self.respond_to_offer(
                        str(offer_id),
                        cal_action,
                        actor=actor,
                        keep_loop=(new_status == "started"),
                        loop_outcome="not_wanted" if new_status == "hidden" else None,
                    )
                except Exception:
                    pass

            title = updated.get("title") or cid
            self.log_audit(
                event_type="deck_task_started" if new_status == "started" else "deck_task_hidden",
                category=str(updated.get("category") or ""),
                trigger=actor,
                summary=("Started task card: " if new_status == "started" else "Hid task card: ") + str(title),
                outcome=new_status,
                details={"card_id": cid, "offer_id": offer_id},
            )
        return updated, claimed

    @staticmethod
    def _save_hide_undo_conn(
        conn: sqlite3.Connection,
        card_id: str,
        *,
        now_iso: str,
        card: Optional[Mapping[str, Any]],
        taste_row: Optional[Mapping[str, Any]],
        set_until: Optional[str] = None,
        now_dt: Optional[datetime] = None,
    ) -> None:
        """[proactivity-080] Snapshot, inside the hide's own transaction, everything a Hide changes:
        the card's status before it, the topic row before it and the rest this hide set. Snapshots too
        old to undo are dropped here, so they never pile up."""
        offer_snap = None
        loop_snap = None
        offer_id = (card or {}).get("offer_id")
        if offer_id:
            orow = conn.execute(
                "SELECT id, status, answered_at, snoozed_until, cooldown_until, loop_id FROM offers WHERE id=?", (offer_id,)
            ).fetchone()
            if orow is not None:
                offer_snap = dict(orow)
                if orow["loop_id"]:
                    lrow = conn.execute(
                        "SELECT id, status, resolved_at, resolved_by, snoozed_until, updated_at FROM loops WHERE id=?",
                        (orow["loop_id"],),
                    ).fetchone()
                    loop_snap = dict(lrow) if lrow is not None else None
        snap = {
            "at": now_iso,
            "card_status": str((card or {}).get("status") or "pending"),
            "card_answered_at": (card or {}).get("answered_at"),
            "taste": dict(taste_row) if taste_row is not None else None,
            "set_until": set_until,
            "offer": offer_snap,
            "loop": loop_snap,
        }
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"hide_undo:{card_id}", json.dumps(snap)),
        )
        stale_before = (now_dt or policy.utc_now()) - timedelta(minutes=UNHIDE_WINDOW_MINUTES)
        for old in conn.execute("SELECT key, value FROM meta WHERE key LIKE 'hide_undo:%'").fetchall():
            try:
                old_at = policy.parse_iso(str((json.loads(old["value"]) or {}).get("at") or ""))
            except (ValueError, AttributeError):
                old_at = None
            if old_at is None or old_at < stale_before:
                conn.execute("DELETE FROM meta WHERE key=?", (old["key"],))

    @staticmethod
    def _deck_card_gone_stale_conn(conn: sqlite3.Connection, card: Mapping[str, Any], now_dt: datetime) -> bool:
        """[proactivity-080] Would ``expire_stale_deck_tasks`` have retired this card had it stayed
        pending? Its time passed, it is older than the card limit, or a newer morning check-in has
        replaced its deck (and it is at least 18 hours old)."""
        expires = policy.parse_iso(card.get("expires_at"))
        if expires is not None and expires <= now_dt:
            return True
        created = policy.parse_iso(card.get("created_at"))
        if created is None:
            return False
        taste_mod = _taste_module()
        max_hours = float(getattr(taste_mod, "CARD_EXPIRE_HOURS", 72.0)) if taste_mod is not None else 72.0
        if now_dt - created >= timedelta(hours=max_hours):
            return True
        own = str(card.get("checkin_id") or "")
        if own and now_dt - created >= timedelta(hours=18):
            latest = conn.execute(
                "SELECT id FROM checkins WHERE slot='morning' ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            if latest is not None and str(latest["id"]) != own:
                return True
        return False

    @staticmethod
    def _take_back_hide_conn(
        conn: sqlite3.Connection,
        cur: Mapping[str, Any],
        prior: Optional[Mapping[str, Any]],
        snap: Mapping[str, Any],
        *,
        now_iso: str,
    ) -> None:
        """[proactivity-080] Take back only what one Hide added to its topic: one hide off the counts,
        and the rest it set. A later hide, Start or "never" stays as it is."""
        hide_at = str(snap.get("at") or "")
        hidden = max(0, int(cur.get("hidden") or 0) - 1)
        consec = max(0, int(cur.get("consecutive_hides") or 0) - 1)
        last_hidden = cur.get("last_hidden_at")
        if str(last_hidden or "") == hide_at:
            last_hidden = (prior or {}).get("last_hidden_at")
        sup = cur.get("suppressed_until")
        if str(sup or "").startswith("9999-"):
            pass  # someone said "never" since: keep it
        elif snap.get("set_until") is not None and sup == snap.get("set_until"):
            sup = (prior or {}).get("suppressed_until")  # nothing changed it since this hide
        elif consec >= 1 and sup and last_hidden:
            # A later hide set the rest: count it again as if this hide never happened.
            taste_mod = _taste_module()
            later = policy.parse_iso(str(last_hidden))
            if taste_mod is not None and later is not None:
                sup = taste_mod.hide_until(consec, later)
        if prior is None and hidden == 0 and not int(cur.get("started") or 0) and not int(cur.get("ignored") or 0):
            conn.execute("DELETE FROM taste WHERE topic_key=?", (cur["topic_key"],))
            return
        conn.execute(
            "UPDATE taste SET hidden=?, consecutive_hides=?, last_hidden_at=?, suppressed_until=?, updated_at=? "
            "WHERE topic_key=?",
            (hidden, consec, last_hidden, sup, now_iso, cur["topic_key"]),
        )

    def unhide_deck_task(
        self,
        card_id: str,
        *,
        actor: str = "chat_card",
        now: Optional[datetime] = None,
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """[proactivity-080] Undo a Hide made in the last 10 minutes: the card goes back to the status it
        had (expired instead of pending when it has gone stale meanwhile, as the next check-in would
        have done), and only what that Hide added to its topic is taken back. A later hide, Start or
        change on the page is kept: the offer and open item are put back only while they still show
        this Hide's dismissal.

        Returns ``(None, False)`` for an unknown card, ``(row, False)`` when there is nothing to undo
        (not hidden, or hidden too long ago) and ``(row, True)`` when it was undone."""
        cid = (card_id or "").strip()[:32]
        if not cid:
            return None, False
        now_dt = now or policy.utc_now()
        now_iso = policy.iso_utc(now_dt)
        with _lock_for(self.db_path):
            conn = self._connect(create=False)
            if conn is None:
                return None, False
            with closing(conn):
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute("SELECT * FROM deck_tasks WHERE card_id=?", (cid,)).fetchone()
                    if row is None:
                        conn.rollback()
                        return None, False
                    card = dict(row)
                    meta_row = conn.execute("SELECT value FROM meta WHERE key=?", (f"hide_undo:{cid}",)).fetchone()
                    try:
                        snap = json.loads(meta_row["value"]) if meta_row is not None else None
                    except ValueError:
                        snap = None
                    at = policy.parse_iso(str((snap or {}).get("at") or ""))
                    if (
                        card.get("status") != "hidden"
                        or not isinstance(snap, dict)
                        or at is None
                        or now_dt - at > timedelta(minutes=UNHIDE_WINDOW_MINUTES)
                    ):
                        conn.rollback()
                        return card, False
                    back_to = str(snap.get("card_status") or "pending")
                    answered = snap.get("card_answered_at")
                    if back_to not in ("pending", "expired"):
                        back_to = "pending"
                    if back_to == "pending" and self._deck_card_gone_stale_conn(conn, card, now_dt):
                        back_to, answered = "expired", now_iso
                    if back_to == "pending":
                        answered = None
                    conn.execute(
                        "UPDATE deck_tasks SET status=?, answered_at=? WHERE card_id=?", (back_to, answered, cid)
                    )
                    tkey = str(card.get("topic_key") or "")
                    prior = snap.get("taste") if isinstance(snap.get("taste"), dict) else None
                    tkey = str((prior or {}).get("topic_key") or tkey)[:120]
                    cur_row = conn.execute("SELECT * FROM taste WHERE topic_key=?", (tkey,)).fetchone() if tkey else None
                    if cur_row is not None:
                        self._take_back_hide_conn(conn, dict(cur_row), prior, snap, now_iso=now_iso)
                    offer = snap.get("offer")
                    if isinstance(offer, dict) and offer.get("id"):
                        # Only while it still shows this Hide's dismissal.
                        conn.execute(
                            "UPDATE offers SET status=?, answered_at=?, snoozed_until=?, cooldown_until=? "
                            "WHERE id=? AND status='dismissed'",
                            (offer.get("status"), offer.get("answered_at"), offer.get("snoozed_until"),
                             offer.get("cooldown_until"), offer["id"]),
                        )
                    loop = snap.get("loop")
                    if isinstance(loop, dict) and loop.get("id"):
                        # Only while it is still the one this Hide dropped, not one closed on the page since.
                        conn.execute(
                            "UPDATE loops SET status=?, resolved_at=?, resolved_by=?, snoozed_until=?, updated_at=? "
                            "WHERE id=? AND status='dropped' AND resolved_by='not_wanted'",
                            (loop.get("status"), loop.get("resolved_at"), loop.get("resolved_by") or "",
                             loop.get("snoozed_until"), loop.get("updated_at") or now_iso, loop["id"]),
                        )
                    conn.execute("DELETE FROM meta WHERE key=?", (f"hide_undo:{cid}",))
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                updated = dict(conn.execute("SELECT * FROM deck_tasks WHERE card_id=?", (cid,)).fetchone())
        self.log_audit(
            event_type="deck_task_unhidden",
            category=str(updated.get("category") or ""),
            trigger=actor,
            summary="Undid hiding task card: " + str(updated.get("title") or cid),
            outcome=str(updated.get("status") or "pending"),
            details={"card_id": cid},
        )
        return updated, True

    def claim_deck_task_start(
        self,
        card_id: str,
        *,
        actor: str = "chat",
        now: Optional[datetime] = None,
    ) -> tuple[Optional[Dict[str, Any]], bool]:
        """Atomically claim a stored deck task for one-shot Start execution.

        Returns ``(None, False)`` for unknown/forged/stub card IDs and ``(row, False)`` if already executed. A card
        that expired still starts; its row then carries ``expired_on`` ("Mon Dec 7") for the start context's warning.
        """
        return self._apply_deck_task_response(
            card_id, "start", actor=actor, now=now, require_existing=True, claim_execution=True
        )

    def respond_deck_task(
        self,
        card_id: str,
        action: str,
        *,
        actor: str = "chat",
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Atomically mark a deck task ``started`` or ``hidden`` and update taste memory.

        Terminal precedence: once a card is ``started``, a concurrent or stale ``hide`` cannot
        overwrite it (prevents multi-device race divergence).
        """
        updated, _ = self._apply_deck_task_response(card_id, action, actor=actor, now=now, require_existing=False)
        assert updated is not None
        return updated

    def get_overview(self, *, inbox: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        status = self.get_status(inbox=inbox)
        return {
            "status": status,
            "brief": None,   # retired in 0.9; the key stays for an older page
            "checkins": self.list_checkins(limit=15),
            "deck_tasks": self.list_recent_deck_tasks(days=7, limit=25),
            "taste": self.list_taste(limit=40),
            "pending_offers": self.list_offers(status="pending", limit=40),
            "recent_offers": self.list_offers(status="all", limit=25),
            "loops": self.list_loops(status="all", limit=100),
            "watches": self.list_watches(active_only=True),
            "calibration": self.list_calibration(),
            "audit": self.list_audit(limit=40),
        }
