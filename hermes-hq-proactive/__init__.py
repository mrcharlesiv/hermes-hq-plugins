"""hermes-hq-proactive (Beta 0.8.0): Chief-of-Staff proactivity add-on for Hermes bots.

Off by default (``enabled: false``). While off:
- ``pre_llm_call`` returns None (nothing added to chats)
- ``post_llm_call`` / ``on_session_end`` return immediately (no database writes)
- all tools are hidden via ``check_fn``
- the hourly check returns immediately (no model call)

0.6.0 overhaul:
- Morning (and optional midday) check-ins use a ``no_agent=True`` script cron job delivering
  straight into Bot Chat in ONE fenced turn so ``proactive_task_deck`` renders natively and
  there is no unfenced second LLM turn.
- Deterministic local Chief-of-Staff context packet (bounded, secrets masked) is injected
  ephemerally on ``pre_llm_call`` (never stuffed into a 1,500-char ``[Cronjob ...]`` header).
- Strict fail-closed read-only fence (``fence.py``) allows read-only Composio/MCP actions and
  opt-in ``proactive_cli_read`` while blocking all mutating tools and enforcing call budgets.
- ``session_scan.py`` reads canonical ``Bot Chat`` (``hidden=1``), filters machinery
  ``display_kind`` rows, settles on human messages only, and reconciles against ``tasks.db``.
- Topic-level taste memory (``taste.py``) driven by Start / Hide replaces numeric confidence bars.

0.8.0 (see CHANGELOG.md): one quiet-run helper (``_open_look``) for daytime and night-before
heads-ups, the 0.3–0.5 brief job retired by a one-time migration (``checkin._retire_legacy_jobs``),
and kinds of suggestion are no longer learned (topic taste is the one learning system).
"""
from __future__ import annotations

import importlib.util
import json
import logging
import sqlite3
import sys
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

if __package__:
    from . import (
        chat,
        checkin,
        cli_read,
        clock,
        deck,
        fence,
        inbox,
        origin,
        packet,
        policy,
        prefetch,
        radar,
        session_scan,
        sweep,
        tasks_link,
        taste,
        turns,
        watches,
    )
    from .store import PLUGIN_ID, ProactiveStore
else:  # pragma: no cover - loaded via spec_from_file_location / hyphenated dir
    def _load_sibling(mod_name: str, filename: str):
        existing = sys.modules.get(mod_name)
        if existing is not None:
            return existing
        spec = importlib.util.spec_from_file_location(mod_name, Path(__file__).with_name(filename))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod

    fence = _load_sibling("hermes_hq_proactive_fence", "fence.py")
    policy = _load_sibling("hermes_hq_proactive_policy", "policy.py")
    clock = _load_sibling("hermes_hq_proactive_clock", "clock.py")
    origin = _load_sibling("hermes_hq_proactive_origin", "origin.py")
    turns = _load_sibling("hermes_hq_proactive_turns", "turns.py")
    deck = _load_sibling("hermes_hq_proactive_deck", "deck.py")
    cli_read = _load_sibling("hermes_hq_proactive_cli_read", "cli_read.py")
    prefetch = _load_sibling("hermes_hq_proactive_prefetch", "prefetch.py")
    _store_mod = _load_sibling("hermes_hq_proactive_store", "store.py")
    PLUGIN_ID = _store_mod.PLUGIN_ID
    ProactiveStore = _store_mod.ProactiveStore
    tasks_link = _load_sibling("hermes_hq_proactive_tasks_link", "tasks_link.py")
    taste = _load_sibling("hermes_hq_proactive_taste", "taste.py")
    radar = _load_sibling("hermes_hq_proactive_radar", "radar.py")
    watches = _load_sibling("hermes_hq_proactive_watches", "watches.py")
    session_scan = _load_sibling("hermes_hq_proactive_session_scan", "session_scan.py")
    inbox = _load_sibling("hermes_hq_proactive_inbox", "inbox.py")
    chat = _load_sibling("hermes_hq_proactive_chat", "chat.py")
    checkin = _load_sibling("hermes_hq_proactive_checkin", "checkin.py")
    packet = _load_sibling("hermes_hq_proactive_packet", "packet.py")
    sweep = _load_sibling("hermes_hq_proactive_sweep", "sweep.py")

logger = logging.getLogger(PLUGIN_ID)
EVENING_DELIVERY_PREFIX = str(getattr(sys.modules.get(ProactiveStore.__module__), "EVENING_DELIVERY_PREFIX", "evening:"))
HEADS_UP_HEAD = "[Proactivity Heads-Up]"
NUDGE_GOOD_FOR_MINUTES = 60   # a nudge Hermes delivers later than this is not worth saying any more
# [proactivity-080] Night-before heads-ups per evening (their own allowance, apart from extra nudges).
_EVENING_ALLOWANCE = int(getattr(sys.modules.get(ProactiveStore.__module__), "EVENING_ALLOWANCE", 1) or 1)


def _json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _disabled_reply() -> str:
    return _json({
        "ok": False,
        "error": "Proactivity (Beta) is turned off. Turn it on from its page or with `/proactivity on`.",
    })


def _extract_text(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "\n".join(parts)
    return ""


def _paused_until(settings: Dict[str, Any], now_utc: Any) -> Any:
    """[proactivity-080] When the "Pause Until…" ends (UTC), or None when it is not paused."""
    until = policy.parse_iso(str(settings.get("paused_until") or ""))
    return until if (until is not None and until > now_utc) else None


def _number(value: Any, default: float, kind=float):
    if value is None or isinstance(value, bool):
        return default
    try:
        return kind(value)
    except (TypeError, ValueError):
        return default


# ── Model-facing Tool Schemas (2 core + 1 opt-in) ──────────────────────────────

_TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "proactive_loop_resolve": {
        "name": "proactive_loop_resolve",
        "description": (
            "Close, snooze, drop or reopen a tracked open item. Mark something of the user's "
            "resolved only when they said it is done or you can see from their tools/chats that it is."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "loop_id": {"type": "string", "description": "The item ID (e.g. lp_...)."},
                "status": {"type": "string", "enum": list(policy.LOOP_STATUSES)},
                "snooze_hours": {"type": "number", "description": "Hours to snooze when status is snoozed."},
                "prep_artifact": {"type": "string", "description": "Optional prepared read-only notes."},
            },
            "required": ["loop_id"],
        },
    },
    "proactive_task_deck": {
        "name": "proactive_task_deck",
        "description": (
            "Show a swipeable deck of 1 to 3 concrete, pre-researched tasks the user can Start or Hide with one tap "
            "right in this chat (rendered as native cards in Hermes HQ). Call this ONCE after reviewing the pre-fetched "
            "context and connected read-only tools. Every card must cite a real `source` (e.g. 'Calendar · Thu 10:00', "
            "'Bot Chat · yesterday'), keep `title` crisp (<=70 chars), `pitch` 2-3 sentences (<=260 chars), and put "
            "full self-contained execution instructions in `action_prompt`. Never propose auto-sending, paying, "
            "booking, or deleting without approval."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "intro": {
                    "type": "string",
                    "description": "Short label above the card stack (default: 'Tasks I could help with:').",
                },
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": deck.MAX_TASKS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string", "description": "Short imperative headline, e.g. 'Draft your Q3 summary'."},
                            "pitch": {"type": "string", "description": "2-3 sentences citing real dates/docs/facts explaining why now and what you will produce."},
                            "action_prompt": {"type": "string", "description": "Self-contained instructions to execute immediately when the user taps Start."},
                            "source": {"type": "string", "description": "Short citation of where this came from, e.g. 'Calendar · Thu 10:00' or 'Bot Chat · yesterday'."},
                            "topic": {"type": "string", "description": "2-5 word topic label for taste memory (e.g. 'weekly leadership prep')."},
                            "icon": {"type": "string", "enum": list(deck.ICONS), "default": "lightbulb"},
                            "category": {"type": "string", "enum": list(policy.OFFER_CATEGORIES), "default": "prepared_draft"},
                            "loop_id": {"type": "string", "description": "Optional related open item ID."},
                        },
                        "required": ["title", "pitch", "action_prompt", "source"],
                    },
                },
            },
            "required": ["tasks"],
        },
    },
    "proactive_cli_read": cli_read.tool_schema(),
    # [proactivity-080] "Not this" said in chat: the bot works out which raised item the person means.
    "proactive_not_this": {
        "name": "proactive_not_this",
        "description": (
            "The user said they do not want to hear about something Proactivity raised (a check-in item, a "
            "card or a heads-up), e.g. 'not this', 'stop telling me about the gym'. Work out which item they "
            "mean, call this once with its short topic, then confirm in your own words what you will stop "
            "bringing up and for how long. It comes back after 7 days the first time and 30 days after that; "
            "set forever=true only when they said never or for good. Never call it for a plain 'done' or 'no need'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "2-5 word topic of the item, e.g. 'gym membership renewal'."},
                "forever": {"type": "boolean", "default": False, "description": "True only if the user said never / for good."},
            },
            "required": ["topic"],
        },
    },
    "proactive_radar_alert": {
        "name": "proactive_radar_alert",
        "description": (
            "Interrupt the user's private Bot Chat ONCE during a silent daytime heads-up or night-before heads-up "
            "run when a genuinely time-sensitive update or travel/weather/schedule impact needs their "
            "attention now. Use mode='situational' for a finished zero-card heads-up (e.g. weather/flight "
            "advisory) or mode='action_card' when a concrete write/send/book action awaits one-tap Start."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Crisp urgent headline (<=90 chars)."},
                "summary": {"type": "string", "description": "1-3 sentences explaining what changed, the real facts, and the concrete takeaway (<=380 chars)."},
                "source": {"type": "string", "description": "Concrete source citation, e.g. 'Calendar + Weather · Tomorrow 7:00 AM' or 'Gmail · 10:42 AM'."},
                "mode": {
                    "type": "string",
                    "enum": ["situational", "action_card"],
                    "description": "'situational' = finished heads-up with no card; 'action_card' = heads-up plus one ready-to-start card.",
                },
                "when": {"type": "string", "description": "By when the user must act, or when what is affected starts, as an ISO time (e.g. '2026-03-04T15:00'). Leave out if there is none; never the time something went wrong."},
                "topic": {"type": "string", "description": "2-5 word topic label for taste memory and dedup."},
                "action_prompt": {"type": "string", "description": "Optional self-contained plan to run if the user taps Start (used when mode='action_card')."},
                "icon": {"type": "string", "enum": list(deck.ICONS), "default": "lightbulb"},
                "category": {"type": "string", "enum": list(policy.OFFER_CATEGORIES), "default": "pre_event"},
            },
            "required": ["title", "summary", "source"],
        },
    },
}


def register(ctx) -> None:
    """Register hooks, tools, `/proactivity` + `hermes proactivity` commands, and the hourly check."""
    store = ProactiveStore(data_dir=ctx.state.data_dir)
    try:
        profile = str(ctx.profile_name or "default")
    except Exception:
        profile = "default"
    ideas_inbox = inbox.Inbox(profile)
    home = checkin.bot_home()
    chat_door = chat.Door(home)
    turn_fence = turns.Fence(store)

    try:
        ctx.register_auxiliary_task(
            "proactive_sweep",
            display_name="Proactivity check (Beta)",
            description="Optional small model for hermes-hq-proactive's hourly chat scan.",
        )
    except Exception as exc:
        logger.debug("proactive_sweep aux task registration skipped: %s", exc)

    def _enabled() -> bool:
        try:
            return store.is_enabled()
        except (sqlite3.Error, OSError):
            return False

    def _remember_last_proactive_topic(
        *,
        topic_key: str,
        label: str,
        category: str,
        now_utc: Any,
    ) -> None:
        try:
            store.set_meta(
                "last_proactive_topic",
                json.dumps({
                    "topic_key": str(topic_key or "")[:120],
                    "label": str(label or "")[:100],
                    "category": str(category or "pre_event")[:40],
                    "at": policy.iso_utc(now_utc),
                }),
            )
        except Exception:
            pass

    def _has_early_tomorrow_local_items(
        settings: Dict[str, Any], now_utc: Any, now_local: Any, *, horizon: bool = False
    ) -> bool:
        """Something local is due early on the day after *now_local* (00:00 to 2.5 h past the morning
        check-in). With *horizon*, an active travel/event/delivery watch on that day counts too
        (the night-before gate asks ahead of time, so it cannot run the horizon milestones)."""
        ch, cm = policy.parse_hhmm(str(settings.get("checkin_time") or "08:00"), (8, 0))
        tomorrow = (now_local + timedelta(days=1)).date()
        cutoff_utc = clock.local_day_at(tomorrow, dt_time(ch, cm), now_local.tzinfo) + timedelta(hours=2.5)
        start_utc = clock.local_day_at(tomorrow, dt_time(0, 0), now_local.tzinfo)
        for lp in store.list_loops(status="open", limit=40):
            dt = policy.parse_iso(lp.get("due_at"))
            if dt is not None and start_utc <= dt <= cutoff_utc:
                return True
        for t in tasks_link.open_tasks(profile, limit=30, now_utc=now_utc):
            dt = tasks_link._parse_due(t.due)
            if dt is not None and start_utc <= dt <= cutoff_utc:
                return True
        if horizon:
            day_end = clock.local_day_at(tomorrow, dt_time(23, 59), now_local.tzinfo)
            for w in store.list_watches(active_only=True):
                if str(w.get("kind") or "") not in policy.HORIZON_WATCH_KINDS:
                    continue
                ev = policy.parse_iso(str((w.get("condition") or {}).get("event_at") or ""))
                if ev is not None and now_utc <= ev <= day_end:
                    return True
        return False

    def _early_tomorrow_for_gate(run_local: Any) -> bool:
        """[proactivity-080] For the night-before gate: is anything early the day after *run_local*?"""
        return _has_early_tomorrow_local_items(
            store.get_settings(), policy.utc_now(), run_local, horizon=True
        )

    def _refresh_gates() -> None:
        try:
            checkin.refresh_gates(store, early_tomorrow=_early_tomorrow_for_gate)
        except Exception as exc:
            logger.debug("proactive gates not refreshed: %s", exc)

    def _reconcile_checkins() -> Dict[str, str]:
        return checkin.reconcile(store, home=home, early_tomorrow=_early_tomorrow_for_gate)

    def _remember_raised(*, slot: str, items: List[Dict[str, str]], excerpt: str = "", now_utc: Any = None) -> None:
        """[proactivity-080] What a check-in or heads-up just raised, given to the bot on the next turn
        so "not this" can be matched to one item (``proactive_not_this``)."""
        clean = [i for i in items if str(i.get("label") or "").strip()][:6]
        if not clean and not excerpt.strip():
            return
        try:
            store.set_meta(
                "last_raised",
                json.dumps({
                    "at": policy.iso_utc(now_utc),
                    "slot": slot,
                    "items": clean,
                    "excerpt": policy.mask_secrets(" ".join(excerpt.split()))[:500],
                    "pending": True,
                }),
            )
        except Exception:
            pass

    def _raised_context(now_utc: Any) -> str:
        """The once-only reminder of what was last raised (empty when there is none or it is stale)."""
        try:
            raw = json.loads(store.get_meta("last_raised") or "null")
        except (ValueError, sqlite3.Error, OSError):
            return ""
        if not isinstance(raw, dict) or not raw.get("pending"):
            return ""
        at_dt = policy.parse_iso(str(raw.get("at") or ""))
        if at_dt is None or (now_utc - at_dt) > timedelta(hours=24):
            return ""
        raw["pending"] = False
        try:
            store.set_meta("last_raised", json.dumps(raw))
        except Exception:
            pass
        when = clock.to_local(at_dt).strftime("%I:%M %p").lstrip("0")
        lines = [f"[Proactivity: what it raised at {when}]"]
        for item in raw.get("items") or []:
            label = str(item.get("label") or "").strip()
            topic = str(item.get("topic") or "").strip()
            if label:
                lines.append(f"- {label}" + (f" (topic: {topic})" if topic and topic.lower() != label.lower() else ""))
        if raw.get("excerpt") and len(lines) == 1:
            lines.append(f"- In the message: {raw['excerpt']}")
        lines.append(
            "If the user says they do not want one of these (or anything like it) any more, work out which one, "
            "call proactive_not_this with its topic (forever=true only if they said never), and confirm in your "
            "own words. A plain 'done' or 'no need' means it is settled, not unwanted. Otherwise ignore this note."
        )
        return "\n".join(lines)

    def _cron_execution() -> Any:
        try:
            return ctx.current_cron_execution()
        except Exception:
            return None

    def _turn_kind(msg_text: str, session_id: str, kwargs: Dict[str, Any], execution: Any) -> str:
        return origin.classify_turn(
            platform=str(kwargs.get("platform") or ""),
            session_id=str(session_id or ""),
            user_message=msg_text,
            in_cron_run=execution is not None,
            state_db_path=store.resolve_state_db_path(),
            extra=kwargs,
        )

    def _session_is_shared(session_id: str, kwargs: Dict[str, Any]) -> bool:
        return (
            origin.classify_turn(
                platform=str(kwargs.get("platform") or ""),
                session_id=str(session_id or ""),
                user_message="",
                in_cron_run=False,
                state_db_path=store.resolve_state_db_path(),
                extra=kwargs,
                fresh=True,
            )
            == origin.SHARED
        )

    def _mcp_read_only_lookup(server: str, tool: str) -> Optional[bool]:
        """Query Hermes's discovered MCP `readOnlyHint` metadata when available."""
        try:
            from tools import mcp_tool_handlers as _mth
            from tools.mcp_tool_scope import _resolve_server_key

            hints = getattr(getattr(_mth, "_core", None), "_tool_read_only_hints", None)
            if not isinstance(hints, dict):
                return None
            server_hints = hints.get(_resolve_server_key(server))
            if not isinstance(server_hints, dict) or tool not in server_hints:
                return None
            return bool(server_hints[tool])
        except Exception:
            return None

    def _deliver(res: Dict[str, Any], *, queue_for_checkin: bool = False) -> Dict[str, Any]:
        if res.get("ok"):
            res["shown_in"] = inbox.deliver(
                store, res["offer"], ideas_inbox, chat_door, queue_for_checkin=queue_for_checkin
            )
            try:
                ctx.emit("offer_created", {
                    "offer_id": res["offer"]["id"],
                    "category": res["offer"]["category"],
                    "tier": res["offer"]["tier"],
                    "title": res["offer"]["title"],
                    "shown_in": res["shown_in"],
                })
            except Exception:
                pass
        return res

    # ── Runs (check-ins and heads-ups) ───────────────────────────────────────────

    def _gather_reads(
        slot: str, settings: Dict[str, Any], now_utc: Any, now_local: Any, *, include_tomorrow: bool
    ) -> Any:
        """[proactivity-080] The reads every run shares, before the model starts: the pre-fetch (only
        with "Read Mail and Calendar Directly" on) and the watches it implies, plus the horizon
        milestones due now. ``(prefetch, horizon_triggers, early_tomorrow_events)``."""
        pf = prefetch.EMPTY
        early_tom: List[prefetch.CalendarEvent] = []
        checkin_time = str(settings.get("checkin_time") or "08:00")
        try:
            if settings.get("cli_read_enabled", False):
                pf = prefetch.collect(settings, now_utc=now_utc, now_local=now_local, include_tomorrow=include_tomorrow)
                if pf.available:
                    cands = watches.extract_from_prefetch(
                        pf, now_utc=now_utc, tz=now_local.tzinfo, checkin_time=checkin_time
                    )
                    watches.sync_auto_watches(store, cands, now_utc=now_utc)
                    if slot == "evening":
                        early_tom = prefetch.early_tomorrow_events(pf, checkin_time=checkin_time)
        except Exception as exc:
            logger.debug("proactive prefetch in %s skipped: %s", slot, exc)
        h_triggers: List[watches.HorizonTrigger] = []
        try:
            h_triggers = watches.evaluate_horizon(
                store, slot=slot, now_utc=now_utc, now_local=now_local, checkin_time=checkin_time
            )
        except Exception as exc:
            logger.debug("proactive horizon evaluation in %s skipped: %s", slot, exc)
        return pf, h_triggers, early_tom

    def _radar_gate(settings: Dict[str, Any], now_utc: Any, now_local: Any, ck_id: str) -> str:
        """Why a daytime heads-up does not look at all (before any read), or ''."""
        skip_reason = ""
        held_line = ""
        if not settings.get("scout_tools_enabled", True):
            skip_reason = "Connected app reading is off"
        elif not clock.is_active_day(now_local.date(), str(settings.get("checkin_days") or "daily")):
            skip_reason = "Today is not an active day"
        elif policy.is_quiet_hours(now_local, settings["quiet_start"], settings["quiet_end"]):
            skip_reason = "Quiet hours are active"
        elif _paused_until(settings, now_utc) is not None:
            skip_reason = "Proactivity is paused"
            held_line = "Held back a daytime heads-up: Proactivity is paused."
        else:
            # [proactivity-080] The extra-nudge allowance resets at local midnight. While it is used
            # up the daytime heads-ups are held, and each held look says so in History.
            nb = store.nudge_budget(now=now_utc, settings=settings)
            if nb["used_up"]:
                skip_reason = "Today's extra nudges are used"
                held_line = (
                    "Held back: today's extra nudges are used."
                    if nb["limit"] > 0
                    else "Held back: extra nudges are set to 0 a day."
                )
        if held_line:
            try:
                store.log_audit(
                    event_type="look_held",
                    trigger="live_radar",
                    summary=held_line,
                    outcome="held",
                    details={"slot": "radar", "checkin_id": ck_id},
                )
            except Exception:
                pass
        return skip_reason

    def _evening_gate(settings: Dict[str, Any], now_utc: Any, now_local: Any, ck_id: str) -> str:
        """Why the night-before heads-up does not look at all (before any read), or ''.
        [proactivity-080] It has its own allowance (one an evening) and is no longer stopped by the
        extra-nudge allowance. It runs on evenings before an active day."""
        if not settings.get("evening_lookahead", True):
            return "Night-before heads-up is off"
        if not clock.is_active_day((now_local + timedelta(days=1)).date(), str(settings.get("checkin_days") or "daily")):
            return "Tomorrow is not an active day"
        if policy.is_quiet_hours(now_local, settings["quiet_start"], settings["quiet_end"]):
            return "Quiet hours are active"
        if _paused_until(settings, now_utc) is not None:
            return "Proactivity is paused"
        if store.count_evening_alerts(now_local.strftime("%Y-%m-%d")) >= _EVENING_ALLOWANCE:
            return "Tonight's heads-up was already sent"
        return ""

    # slot -> (gate before reads, read tomorrow too?, renderer, skip header)
    _LOOKS: Dict[str, Any] = {
        "radar": (
            _radar_gate,
            lambda now_local: now_local.hour >= 17,
            packet.render_radar_context,
            "[Proactivity Silent Daytime Live Radar]",
        ),
        "evening": (
            _evening_gate,
            lambda now_local: True,
            packet.render_evening_context,
            "[Proactivity Night-Before Horizon Lookahead]",
        ),
    }

    looking_at: Dict[str, Any] = {}   # look -> the mail and calendar it has open

    def _open_look(slot: str, *, sid: str, turn_id: str) -> Dict[str, str]:
        """[proactivity-080] One quiet heads-up run (daytime ``radar`` or night-before ``evening``),
        fenced from the first line: gate, shared reads, the "nothing to say" skip, then the packet."""
        gate, include_tomorrow, render, header = _LOOKS[slot]
        turn_fence.open(turn_id=turn_id, session_id=sid, kind=slot, ref="")
        settings = store.get_settings()
        now_utc = policy.utc_now()
        now_local = clock.to_local(now_utc)
        ck = store.open_checkin(
            slot=slot,
            local_date=now_local.strftime("%Y-%m-%d"),
            trigger="cron",
            session_id=sid,
            turn_id=turn_id,
            packet_chars=0,
            packet_summary={},
            now=now_utc,
        )
        if not settings.get("enabled"):
            skip_reason = "Proactivity is off"
        elif str(settings.get("autonomy_mode") or "prep").lower() == "observe":
            skip_reason = "Observe-only mode"
        elif str(settings.get("finds_go_to") or "chat") == "page":
            skip_reason = "Everything stays on the Proactivity page"
        else:
            skip_reason = gate(settings, now_utc, now_local, ck["id"])

        pf = prefetch.EMPTY
        h_triggers: List[watches.HorizonTrigger] = []
        if not skip_reason:
            pf, h_triggers, early_tom = _gather_reads(
                slot, settings, now_utc, now_local, include_tomorrow=include_tomorrow(now_local)
            )
            if slot == "radar":
                if pf.available and prefetch.is_unchanged(store, pf, scope="radar") and not h_triggers:
                    skip_reason = "Nothing changed since the last look"
            elif not h_triggers and not early_tom and not _has_early_tomorrow_local_items(settings, now_utc, now_local):
                # Quiet-night skip when the pre-fetch confirmed tomorrow morning is clear, and
                # [proactivity-080] also when there is no pre-fetch and nothing local is early tomorrow
                # (the evening gate script usually skips that case before any model starts).
                skip_reason = "Nothing early tomorrow needs night-before attention"

        if skip_reason:
            turn_fence.open(turn_id=turn_id, session_id=sid, kind=slot, ref=ck["id"], deny_all=True)
            try:
                store.update_checkin_packet(
                    ck["id"],
                    packet_chars=0,
                    packet_summary={"deny_all": True, "skip_reason": skip_reason},
                )
            except Exception:
                pass
            return {"context": f"{header}\nSkipped ({skip_reason}). Call NO tools and reply with exactly: SILENT"}

        looking_at[ck["id"]] = pf
        turn_fence.open(
            turn_id=turn_id,
            session_id=sid,
            kind=slot,
            ref=ck["id"],
            horizon_triggers=tuple((t.watch_id, t.milestone) for t in h_triggers),
        )
        try:
            tasks_link.reconcile_loops(store, profile, now_utc=now_utc)
        except Exception:
            pass
        pkt = packet.build(
            store,
            slot=slot,
            now_utc=now_utc,
            home=home,
            profile=profile,
            settings=settings,
            prefetch_snapshot=pf if pf.available else None,
            horizon_triggers=h_triggers,
        )
        rendered_ctx = render(pkt, settings=settings, max_calls=8)
        try:
            store.update_checkin_packet(
                ck["id"],
                packet_chars=len(rendered_ctx),
                packet_summary=pkt.to_summary_dict(),
            )
        except Exception:
            pass
        return {"context": rendered_ctx}

    # ── Hooks ──────────────────────────────────────────────────────────────────

    def _on_pre_llm_call(user_message="", session_id="", **kwargs) -> Optional[Dict[str, str]]:
        msg_text = _extract_text(user_message)
        sid = str(session_id or "")
        turn_id = str(kwargs.get("turn_id") or "")
        marker = turns.parse_marker(msg_text)

        # 1. Card action ([Hermes HQ proactive <cid>: start|hide]) — ALWAYS verify privacy fresh!
        if marker is not None and marker.kind == "card":
            if not _enabled():
                return None
            if not origin.is_private_session(
                platform=str(kwargs.get("platform") or ""),
                session_id=sid,
                state_db_path=store.resolve_state_db_path(),
                extra=kwargs,
                fresh=True,
            ):
                return None
            turn_fence.clear_session(sid, turn_id=turn_id)
            cid = marker.ref
            if marker.action == "start":
                try:
                    task_row, claimed = store.claim_deck_task_start(cid, actor="chat")
                except Exception:
                    return None
                if task_row is None or not claimed:
                    return None
                return {"context": deck.start_context(task_row, fallback_text=msg_text)}
            if marker.action == "hide":
                try:
                    store.respond_deck_task(cid, "hide", actor="chat")
                except Exception:
                    pass
                return None

        # 2. Check-in turn (no_agent cron or manual Check-in envelope) -> FAIL-CLOSED fence FIRST!
        if marker is not None and marker.kind == "checkin":
            # Open an in-memory fence IMMEDIATELY on marker recognition so any error or timeout below fails closed.
            turn_fence.open(turn_id=turn_id, session_id=sid, kind="checkin", ref="")
            if _session_is_shared(sid, kwargs):
                turn_fence.close(turn_id=turn_id, session_id=sid)
                return None
            settings = store.get_settings()
            if not settings.get("enabled"):
                return {"context": "Proactivity is turned off. Reply with exactly [SILENT] and call no tools."}
            now_utc = policy.utc_now()
            now_local = clock.to_local(now_utc)
            slot = marker.slot or "morning"
            # [proactivity-080] A scheduled check-in posts nothing while paused or set to "Only on the
            # Proactivity page", and the morning one runs at most once a local day (the script gates
            # catch these first; this is the in-chat backstop). "Check In Now" was asked for, so it runs.
            hold = ""
            if slot != "manual":
                if str(settings.get("finds_go_to") or "chat") == "page":
                    hold = "Proactivity keeps everything on its page"
                elif str(settings.get("autonomy_mode") or "prep").lower() == "observe":
                    hold = "Proactivity is only keeping track"
                elif _paused_until(settings, now_utc) is not None:
                    hold = "Proactivity is paused"
                elif slot == "morning" and checkin.morning_ran_today(store, local_date=now_local.strftime("%Y-%m-%d")):
                    hold = "The morning check-in already ran today"
            if hold:
                turn_fence.open(turn_id=turn_id, session_id=sid, kind="checkin", ref="", deny_all=True)
                try:
                    store.log_audit(
                        event_type="checkin_held",
                        trigger="proactivity",
                        summary=f"Held back the {slot} check-in: {hold[0].lower() + hold[1:]}.",
                        outcome="held",
                        details={"slot": slot},
                    )
                except Exception:
                    pass
                return {"context": f"{hold}. Reply with exactly [SILENT] and call no tools."}
            # Persist the active check-in row BEFORE packet/reconcile I/O so even a hook timeout leaves a durable fence!
            ck = store.open_checkin(
                slot=slot,
                local_date=now_local.strftime("%Y-%m-%d"),
                trigger="manual" if slot == "manual" else "cron",
                session_id=sid,
                turn_id=turn_id,
                packet_chars=0,
                packet_summary={},
                now=now_utc,
            )
            turn_fence.open(turn_id=turn_id, session_id=sid, kind="checkin", ref=ck["id"])
            if slot == "morning":
                checkin.mark_morning_done(store, now_utc=now_utc)
            try:
                tasks_link.reconcile_loops(store, profile, now_utc=now_utc)
            except Exception:
                pass
            pf, h_triggers, _ = _gather_reads(slot, settings, now_utc, now_local, include_tomorrow=True)
            if h_triggers:
                turn_fence.open(
                    turn_id=turn_id,
                    session_id=sid,
                    kind="checkin",
                    ref=ck["id"],
                    horizon_triggers=tuple((t.watch_id, t.milestone) for t in h_triggers),
                )
            pkt = packet.build(
                store,
                slot=slot,
                now_utc=now_utc,
                home=home,
                profile=profile,
                settings=settings,
                prefetch_snapshot=pf if pf.available else None,
                horizon_triggers=h_triggers,
            )
            rendered_ctx = packet.render_checkin_context(
                pkt, settings=settings, deck_cards=store.deck_cards_enabled()
            )
            pkt_summary = pkt.to_summary_dict()
            pkt_summary["queued_offer_ids"] = [   # only what the bot was really shown: the rest waits for the next one
                str(of["id"]) for of in pkt.queued_finds
                if of.get("id") and f"- {policy.mask_secrets(str(of.get('title') or '')[:120])}:" in rendered_ctx
            ]
            try:
                store.update_checkin_packet(
                    ck["id"],
                    packet_chars=len(rendered_ctx),
                    packet_summary=pkt_summary,
                )
            except Exception:
                pass
            try:
                # Only expire prior-checkin cards on morning check-ins (and only if >= 18h old);
                # midday/manual only expire >72h stale cards so morning cards stay active all day.
                prior_id = ck["id"] if slot == "morning" else None
                taste.expire_unanswered(store, before_checkin_id=prior_id, now=now_utc)
            except Exception:
                pass
            return {"context": rendered_ctx}

        # 2b/2c. Quiet daytime and night-before heads-ups (isolated `platform="cron"`, `deliver="local"`).
        # Only trusted cron execution may enter them (never spoofable from any chat). FAIL-CLOSED.
        if marker is not None and marker.kind in ("radar", "evening"):
            if str(kwargs.get("platform") or "").strip().lower() != "cron":
                return None
            return _open_look(marker.kind, sid=sid, turn_id=turn_id)

        # [proactivity-080] A 0.3–0.5 brief job that the one-time migration has not converted yet
        # (Hermes could not be reached when it ran): answer silently with no tools at all. This
        # replaces the old per-tool-call brief fence.
        if str(kwargs.get("platform") or "").strip().lower() == "cron" and checkin.is_legacy_brief_prompt(msg_text):
            turn_fence.open(turn_id=turn_id, session_id=sid, kind="checkin", ref="", deny_all=True)
            return {"context": "This old Proactivity brief job is retired. Reply with exactly [SILENT] and call no tools."}

        # 3. Urgent nudge turn (short bracket-safe header; instructions stored in hand_offs.context).
        if marker is not None and marker.kind == "nudge":
            turn_fence.open(turn_id=turn_id, session_id=sid, kind="nudge", ref=marker.ref)
            if _session_is_shared(sid, kwargs):
                turn_fence.close(turn_id=turn_id, session_id=sid)
                return None
            ho = store.get_hand_off(marker.ref)
            if ho is not None:
                made = policy.parse_iso(ho.get("created_at"))
                late = made is not None and policy.utc_now() - made > timedelta(minutes=NUDGE_GOOD_FOR_MINUTES)
                if ho.get("finished_at") or late:
                    # Hermes delivered it long after it was sent, or it was already given up on.
                    turn_fence.open(turn_id=turn_id, session_id=sid, kind="nudge", ref=marker.ref, deny_all=True)
                    return {"context": "This Proactivity nudge is out of date. Reply with exactly [SILENT] and call no tools."}
                is_situational = str(ho.get("kind") or "") == "situational"
                if is_situational:
                    turn_fence.open(turn_id=turn_id, session_id=sid, kind="nudge", ref=marker.ref, allow_deck=False)
                store.bind_hand_off_turn(marker.ref, turn_id=turn_id, session_id=sid)
                # A long or shortened chat no longer shows this morning's message.
                told = packet.told_lines(store.recently_raised())
                return {"context": "\n".join([str(ho["context"]), *([packet.TOLD_HEAD, *told] if told else [])])} if ho.get("context") else None
            return {"context": f"[Proactivity Nudge]\n{chat._LOOK}"}

        # 5. Ordinary turn: clear any session-only fence and read snapshot in one SQLite open.
        turn_fence.clear_session(sid, turn_id=turn_id)
        snap = store.get_turn_snapshot()
        settings = snap["settings"]
        if not settings.get("enabled"):
            return None

        execution = _cron_execution()
        kind = _turn_kind(msg_text, sid, kwargs, execution)
        if kind != origin.PRIVATE:
            return None

        # [proactivity-080] The turn after a check-in or heads-up hears what it raised, once, so a
        # "not this" can be matched to one item with proactive_not_this.
        raised_ctx = _raised_context(policy.utc_now())

        # Keep ordinary user turns lightweight: skip generic filler when nothing relevant is open.
        open_loops = snap["open_loops"]
        said_offers = snap["said_offers"]
        if not open_loops and not said_offers and not settings.get("focus_note") and not settings.get("skip_note"):
            if not settings.get("in_turn_enabled", True):
                return {"context": raised_ctx} if raised_ctx else None
        context = radar.build_pre_llm_context(
            settings=settings,
            user_message=msg_text,
            open_loops=open_loops,
            pending_offers=snap["pending_offers"],
            said_offers=said_offers,
        )
        joined = "\n\n".join(part for part in (raised_ctx, context) if part)
        return {"context": joined} if joined else None

    def _on_post_llm_call(user_message="", session_id="", assistant_response="", **kwargs) -> None:
        sid = str(session_id or "")
        turn_id = str(kwargs.get("turn_id") or "")
        closed = turn_fence.close(turn_id=turn_id, session_id=sid)
        if closed is not None:
            reply_text = _extract_text(assistant_response).strip()
            outcome = "silent" if checkin.said_nothing(reply_text) else "said"
            if outcome == "said" and closed.deck_calls == 0 and deck.is_all_clear(reply_text):
                # The one-line "Nothing needs you today": it spoke, but raised nothing, so queued finds stay queued.
                outcome = "all_clear"
            if closed.kind == "checkin" and closed.ref:
                finished = store.finish_checkin(
                    closed.ref,
                    outcome=outcome,
                    tool_calls=closed.allowed_calls,
                    blocked_calls=closed.blocked_calls,
                )
                if outcome == "said" and finished is not None:
                    store.note_raised(reply_text.splitlines())
                    try:
                        raised: List[Dict[str, str]] = []
                        for cid in finished.get("card_ids") or []:
                            card = store.get_deck_task(str(cid))
                            if card is not None and str(card.get("title") or "").strip():
                                raised.append({"label": str(card["title"])[:100], "topic": str(card.get("topic_key") or "").replace("|", " ")[:80]})
                        _remember_raised(slot=str(finished.get("slot") or "checkin"), items=raised, excerpt=reply_text)
                    except Exception:
                        pass
                    q_ids = (finished.get("packet") or {}).get("queued_offer_ids") or []
                    if q_ids:
                        try:
                            store.mark_checkin_offers_consumed(q_ids)
                        except Exception:
                            pass
                    for wid, ms in closed.horizon_triggers:
                        try:
                            watches.mark_milestone_fired(store, wid, ms)
                        except Exception:
                            pass
            elif closed.kind in ("radar", "evening") and closed.ref:
                seen = looking_at.pop(closed.ref, None)
                if seen is not None and closed.kind == "radar":   # a look that crashed has seen nothing
                    prefetch.save_fingerprint(store, seen, scope="radar")
                ck_row = store.get_checkin(closed.ref) if hasattr(store, "get_checkin") else None
                alerted = closed.deck_calls > 0 or bool((ck_row or {}).get("card_ids"))
                store.finish_checkin(
                    closed.ref,
                    outcome="alerted" if alerted else "quiet",
                    tool_calls=closed.allowed_calls,
                    blocked_calls=closed.blocked_calls,
                )
                if not closed.deny_all:
                    for wid, ms in closed.horizon_triggers:
                        try:
                            watches.mark_milestone_fired(store, wid, ms)
                        except Exception:
                            pass
            elif closed.kind == "nudge" and closed.ref:
                ho = store.get_hand_off(closed.ref) or {}
                delivery = store.nudge_delivery(ho)
                store.finish_hand_off(closed.ref)
                if outcome == "silent" and ho.get("finished_at"):
                    pass   # it was given up on before, and may have been sent again since: that one still counts
                elif outcome == "silent":
                    # It looked and there was nothing to say: the user saw nothing, so nothing was used up.
                    store.take_back_nudge(delivery, answered=not closed.deny_all)
                    if str(ho.get("context") or "").startswith(HEADS_UP_HEAD):
                        store.set_meta("last_raised", "")
                        store.set_meta("last_proactive_topic", "")
                else:
                    titles = [str(o["title"]) for o in store.list_offers_said() if delivery and o.get("chat_delivery_id") == delivery]
                    store.note_raised(titles + reply_text.splitlines())
                    if titles and not str(ho.get("context") or "").startswith(HEADS_UP_HEAD):
                        _remember_raised(slot="nudge", items=[{"label": t, "topic": ""} for t in titles], excerpt=reply_text)
            return

        settings = store.get_settings()
        if not settings.get("enabled"):
            return
        msg_text = _extract_text(user_message)
        if not msg_text or turns.parse_marker(msg_text) is not None:
            return
        if _turn_kind(msg_text, sid, kwargs, _cron_execution()) != origin.PRIVATE:
            return

        # Implicit chat-reply taste learning: learn when the user dismisses or appreciates a recent alert/card.
        feedback = taste.detect_chat_feedback(msg_text)
        if feedback is not None:
            raw_last = store.get_meta("last_proactive_topic")
            if raw_last:
                try:
                    last_info = json.loads(raw_last)
                    at_dt = policy.parse_iso(str(last_info.get("at") or ""))
                    now_dt = policy.utc_now()
                    if at_dt is not None and (now_dt - at_dt) <= timedelta(hours=2):
                        tkey = str(last_info.get("topic_key") or "").strip()
                        lbl = str(last_info.get("label") or tkey).strip()
                        cat = str(last_info.get("category") or "pre_event").strip()
                        if tkey:
                            taste.record(store, tkey, lbl, feedback, category=cat, now=now_dt)
                            store.set_meta("last_proactive_topic", "")
                            store.log_audit(
                                event_type="taste_chat_feedback",
                                category=cat,
                                trigger="chat_reply",
                                summary=(
                                    f"Learned to skip '{lbl}' from your reply."
                                    if feedback == "hidden"
                                    else f"Noted '{lbl}' was helpful from your reply."
                                ),
                                outcome=feedback,
                                details={"topic_key": tkey},
                            )
                except Exception:
                    pass

        if settings.get("loop_radar_enabled", True):
            captured_any = False
            for cand_lp in radar.extract_loops_from_text(msg_text):
                captured_any = True
                store.add_loop(
                    kind=cand_lp.kind,
                    title=cand_lp.title,
                    detail=cand_lp.detail,
                    owner=cand_lp.owner,
                    counterparty=cand_lp.counterparty,
                    due_at=cand_lp.due_at,
                    priority=cand_lp.priority,
                    source_session=sid,
                )
            try:
                w_cands = watches.extract_from_text(
                    msg_text,
                    source="chat_turn",
                    checkin_time=str(settings.get("checkin_time") or "08:00"),
                )
                if w_cands:
                    captured_any = True
                    watches.sync_auto_watches(store, w_cands)
            except Exception:
                pass
            if captured_any:
                # [proactivity-080] Something new may be early tomorrow: let the night-before gate know.
                _refresh_gates()
            reply_text = _extract_text(assistant_response)
            if reply_text:
                for prom in radar.extract_bot_promises(reply_text):
                    store.add_loop(
                        kind=prom.kind,
                        title=prom.title,
                        detail=prom.detail,
                        owner="bot",
                        due_at=prom.due_at,
                        priority=prom.priority,
                        source_session=sid,
                    )

        if not settings.get("pattern_detection_enabled", False):
            return

        cand = radar.extract_pattern_candidate(msg_text)
        if cand is not None:
            fp, label = cand
            pat = store.record_pattern(
                fingerprint=fp,
                intent_label=label,
                sample_prompt=msg_text,
                session_id=sid,
            )
            try:
                sessions = json.loads(pat.get("sessions_json") or "[]")
            except ValueError:
                sessions = []
            should_suggest = (
                not pat.get("suggested_offer_id")
                and not pat.get("dismissed")
                and (int(pat["count"]) >= 3 and (len(sessions) >= 2 or int(pat["count"]) >= 4))
            )
            if should_suggest:
                res = _deliver(
                    store.create_offer(
                        category="pattern_automation",
                        title=f"Make this a routine: {label}",
                        summary=(
                            f"You have asked for much the same thing {pat['count']} times. "
                            "It could be a reusable skill or a scheduled job."
                        ),
                        why="The same kind of request keeps coming up.",
                        draft_content=f"One of the requests:\n{pat['sample_prompt']}",
                        suggested_action="Set up a skill or a scheduled job for it.",
                        tier=1,
                        confidence=0.80,
                        source_session=sid,
                        trigger="pattern_detector",
                    ),
                    queue_for_checkin=True,
                )
                if res.get("ok"):
                    store.mark_pattern_suggested(pat["id"], res["offer"]["id"])

    def _on_pre_tool_call(tool_name="", args=None, session_id="", **kwargs) -> Optional[Dict[str, str]]:
        sid = str(session_id or "")
        turn = str(kwargs.get("turn_id") or "")
        tool_args = args if isinstance(args, dict) else None
        name = str(tool_name or "")

        # Fast in-memory check FIRST: stays strictly fail-closed on active fenced turns while
        # avoiding SQLite errors from ever blocking ordinary turns on disabled profiles.
        ft = turn_fence.lookup_memory(turn_id=turn, session_id=sid)
        if ft is None:
            try:
                ft = turn_fence.lookup(turn_id=turn, session_id=sid)
            except (sqlite3.Error, OSError) as exc:
                logger.warning("proactive pre_tool_call: store lookup failed (%s); skipping non-fenced turn", exc)
                return None

        if ft is not None:
            try:
                settings = store.get_settings()
            except (sqlite3.Error, OSError):
                settings = dict(store.DEFAULT_SETTINGS) if hasattr(store, "DEFAULT_SETTINGS") else {}
            is_silent_look = ft.kind in ("radar", "evening")
            allow_deck_flag = False if is_silent_look else (ft.allow_deck and store.deck_cards_enabled())
            cfg = fence.FenceConfig(
                kind=ft.kind,
                gbrain_enabled=bool(settings.get("gbrain_enabled", False)),
                cli_read=bool(settings.get("cli_read_enabled", False)) and not ft.deny_all,
                # A check-in is told packet.CHECKIN_READS; the fence leaves room for a slip or two.
                max_calls=8 if is_silent_look else packet.CHECKIN_READS + 4,
                max_meta_calls=fence.MAX_META_CALLS_DEFAULT,
                max_blocked=3,
                allow_deck=allow_deck_flag,
                allow_resolve=not is_silent_look,
                allow_radar_alert=is_silent_look and not ft.deny_all,
                max_radar_alerts=1,
                deny_all=ft.deny_all,
                mcp_read_only_lookup=_mcp_read_only_lookup,
            )
            verdict = fence.check(
                name,
                tool_args,
                cfg,
                calls=ft.allowed_calls,
                meta_calls=ft.meta_calls,
                blocked=ft.blocked_calls,
                deck_calls=ft.deck_calls,
            )
            turn_fence.note_call(
                ft,
                allowed=verdict.allowed,
                is_deck=(name in (deck.TOOL_NAME, "proactive_radar_alert")),
                is_meta=verdict.is_meta,
                is_budget=verdict.budget_exceeded,
            )
            if verdict.allowed:
                return None
            reason = verdict.reason + (
                " If the user asked for this themselves while the check-in was running, say you were "
                "in a read-only Proactivity check-in and ask them to send it again."
            )
            kind_words = {
                "morning": "the morning check-in",
                "midday": "the midday check-in",
                "manual": "a check-in",
                "evening": "a night-before look",
                "radar": "a daytime look",
            }.get(str(ft.kind or "").strip().lower(), "a check-in")
            try:
                if verdict.budget_exceeded:
                    store.log_audit(
                        event_type="fence_budget_reached",
                        trigger="pre_tool_call",
                        summary=f"Reached the read limit during {kind_words}.",
                        outcome="budget_reached",
                        details={"tool": name, "reason": verdict.reason, "turn_id": turn, "kind": ft.kind},
                    )
                else:
                    action_words = {
                        "send_message": "sending a message",
                        "terminal": "running a terminal command",
                        "write_file": "changing a file",
                        "patch": "changing a file",
                    }.get(str(name or "").strip().lower(), "taking an outside action")
                    store.log_audit(
                        event_type="fence_blocked_tool",
                        trigger="pre_tool_call",
                        summary=f"Kept it from {action_words} during {kind_words}. It only reads.",
                        outcome="blocked",
                        details={"tool": name, "reason": verdict.reason, "turn_id": turn, "kind": ft.kind},
                    )
            except (sqlite3.Error, OSError):
                pass
            return {"action": "block", "message": reason}

        return None

    def _on_session_end(**kwargs) -> None:
        if not _enabled():
            return
        store.wake_due_snoozed_loops()
        store.expire_and_wake_offers()
        taste.expire_unanswered(store)

    ctx.register_hook("pre_llm_call", _on_pre_llm_call)
    ctx.register_hook("post_llm_call", _on_post_llm_call)
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("on_session_end", _on_session_end)

    # ── Tools (2 core + 1 opt-in) ──────────────────────────────────────────────

    def _handle_loop_resolve(args: Dict[str, Any], **kwargs) -> str:
        if not _enabled():
            return _disabled_reply()
        loop_id = str(args.get("loop_id") or "").strip()
        if not loop_id:
            return _json({"ok": False, "error": "loop_id is required."})
        snooze = args.get("snooze_hours")
        try:
            updated = store.update_loop(
                loop_id,
                status=args.get("status"),
                snooze_hours=_number(snooze, 0.0) if snooze is not None else None,
                prep_artifact=args.get("prep_artifact") if isinstance(args.get("prep_artifact"), str) else None,
                resolved_by="bot",
                touch=bool(args.get("status") or snooze is not None),
            )
        except ValueError as exc:
            return _json({"ok": False, "error": str(exc)})
        if updated is None:
            return _json({"ok": False, "error": f"Unknown loop_id: {loop_id}"})
        if updated.get("status") in ("resolved", "dropped"):
            inbox.settle_closed(store, ideas_inbox)
        return _json({"ok": True, "loop": updated})

    def _handle_task_deck(args: Dict[str, Any], session_id: str = "", **kwargs) -> str:
        if not _enabled():
            return _disabled_reply()
        now_utc = policy.utc_now()
        turn_id = str(kwargs.get("turn_id") or "")
        ft = turn_fence.lookup(turn_id=turn_id, session_id=str(session_id or ""))
        active_ck_id = ft.ref if (ft is not None and ft.kind == "checkin" and ft.ref) else None
        active_offer_id: Optional[str] = None
        if active_ck_id is None and ft is not None and ft.kind == "nudge" and ft.ref:
            # Attribute cards spawned from radar/evening nudge hand-offs cleanly (no orphaned checkin_id=NULL).
            ho = store.get_hand_off(ft.ref)
            if ho is not None:
                did = str(ho.get("delivery_id") or "")
                if did.startswith("ck:"):
                    parts = did.split(":")
                    if len(parts) >= 2 and parts[1]:
                        active_ck_id = parts[1]
                    if len(parts) >= 3 and parts[2]:
                        active_offer_id = parts[2]
        if active_ck_id is None and hasattr(store, "find_latest_running_checkin"):
            # Hermes omits `turn_id` from tool handler kwargs; recover check-in after session compaction.
            running_ck = store.find_latest_running_checkin(exclude_slots=("radar", "evening"), max_age_minutes=15)
            if running_ck is not None:
                active_ck_id = str(running_ck["id"])

        valid, rejected = deck.validate_tasks(
            args.get("tasks"),
            validate_safety=policy.validate_offer_safety,
            valid_categories=policy.OFFER_CATEGORIES,
            require_source=(active_ck_id is not None),
        )
        recent_cards = store.list_recent_deck_tasks(days=7, limit=60, now=now_utc, exclude_expired=True)
        open_t = tasks_link.open_tasks(profile, limit=120, now_utc=now_utc)
        ideas = tasks_link.new_ideas(limit=60)

        admitted: List[Dict[str, Any]] = []
        skipped: List[str] = list(rejected)
        for item in valid:
            tkey = taste.topic_key(item["title"], topic=item.get("topic") or "", category=item["category"])
            sup_reason = taste.suppressed(store, tkey, item["title"], topic=item.get("topic") or "", now=now_utc)
            if sup_reason:
                skipped.append(f"Skipped '{item['title']}': {sup_reason}.")
                continue

            # Near-duplicate of a card shown in the last 7 days?
            cand_blob = f"{item['title']} {item['pitch']}"
            dup_recent = next(
                (
                    c for c in recent_cards
                    if c.get("card_id") == item["card_id"]
                    or policy.token_similarity(cand_blob, f"{c.get('title', '')} {c.get('pitch', '')}") >= 0.6
                ),
                None,
            )
            if dup_recent is not None:
                skipped.append(f"Skipped '{item['title']}': similar card was already shown recently.")
                continue

            # Already on open task list as a bare duplicate?
            if tasks_link.match(item["title"], open_t, threshold=0.72) is not None:
                skipped.append(f"Skipped '{item['title']}': already on your task list.")
                continue

            # Already waiting in Tasks > Ideas?
            if tasks_link.match_title_strings(item["title"], ideas, threshold=0.6) is not None:
                skipped.append(f"Skipped '{item['title']}': already in Tasks › Ideas.")
                continue

            saved = store.save_deck_task(
                card_id=item["card_id"],
                title=item["title"],
                pitch=item["pitch"],
                action_prompt=item["action_prompt"],
                icon=item["icon"],
                category=item["category"],
                offer_id=active_offer_id,
                loop_id=item["loop_id"],
                topic_key=tkey,
                source=item.get("source") or "",
                checkin_id=active_ck_id,
                now=now_utc,
            )
            taste.record(
                store,
                tkey,
                item.get("topic") or item["title"],
                "shown",
                category=item["category"],
                now=now_utc,
            )
            # Return FULL server-admitted task fields so clients render only admitted cards with server IDs.
            admitted.append({
                "card_id": saved["card_id"],
                "title": saved["title"],
                "pitch": saved["pitch"],
                "action_prompt": saved["action_prompt"],
                "icon": saved["icon"],
                "category": saved["category"],
                "topic": item.get("topic") or "",
                "source": saved.get("source") or "",
                "loop_id": saved.get("loop_id"),
            })

        if not admitted:
            return _json({"ok": False, "error": "No valid tasks to show.", "skipped": skipped})

        card_ids = [a["card_id"] for a in admitted]
        if active_ck_id:
            store.attach_checkin_cards(active_ck_id, card_ids)
        first = admitted[0]
        _remember_last_proactive_topic(
            topic_key=taste.topic_key(first["title"], topic=first.get("topic") or "", category=first["category"]),
            label=first.get("topic") or first["title"],
            category=first["category"],
            now_utc=now_utc,
        )
        store.log_audit(
            event_type="deck_offered",
            trigger="task_deck",
            summary=f"Showed {len(admitted)} ready-to-start task card(s) in chat.",
            outcome="shown",
            details={"card_ids": card_ids, "checkin_id": active_ck_id},
        )
        raw_intro = str(args.get("intro") or "").strip()[:80]
        if not raw_intro or (len(admitted) == 1 and raw_intro.lower() == deck.DEFAULT_INTRO.lower()):
            intro_out = "A task I could help with:" if len(admitted) == 1 else deck.DEFAULT_INTRO
        else:
            intro_out = raw_intro
        return _json({
            "ok": True,
            "intro": intro_out,
            "shown": len(admitted),
            "tasks": admitted,
            "skipped": skipped,
            "note": "Cards are now visible in the user's chat with Start and Hide buttons. Do not repeat their full text.",
        })

    def _handle_cli_read(args: Dict[str, Any], **kwargs) -> str:
        if not _enabled():
            return _disabled_reply()
        settings = store.get_settings()
        if not settings.get("cli_read_enabled", False):
            return _json({"ok": False, "error": "Read-only CLI lookups are turned off in settings."})
        res = cli_read.run(
            str(args.get("program") or ""),
            args.get("args"),
            allowed_programs=settings.get("cli_read_programs"),
            redact_fn=lambda text: ctx.redact_text(text, force=True),
        )
        return _json(res)

    def _handle_radar_alert(args: Dict[str, Any], session_id: str = "", **kwargs) -> str:
        if not _enabled():
            return _disabled_reply()
        now_utc = policy.utc_now()
        now_local = clock.to_local(now_utc)
        turn_id = str(kwargs.get("turn_id") or "")
        sid = str(session_id or "")

        # Strictly require an active silent daytime radar or night-before look (never callable from ordinary chats).
        ft = turn_fence.lookup(turn_id=turn_id, session_id=sid)
        active_radar_id: Optional[str] = None
        active_slot = "radar"
        if ft is not None:
            if ft.kind not in ("radar", "evening") or ft.deny_all:
                return _json({"ok": False, "alerted": False, "error": "proactive_radar_alert is only available during silent daytime or night-before looks."})
            active_radar_id = ft.ref
            active_slot = ft.kind
        elif hasattr(store, "find_latest_running_checkin") and sid:
            # [proactivity-080] Recover the look's row only for the look's own session, so an ordinary
            # chat that happens to run while a look is open can never send an alert.
            for cand_slot in ("radar", "evening"):
                running_look = store.find_latest_running_checkin(slot=cand_slot, max_age_minutes=15)
                if (
                    running_look is not None
                    and not (running_look.get("packet") or {}).get("deny_all")
                    and str(running_look.get("session_id") or "") == sid
                ):
                    active_radar_id = str(running_look["id"])
                    active_slot = cand_slot
                    break
        if not active_radar_id:
            return _json({"ok": False, "alerted": False, "error": "proactive_radar_alert requires an active daytime or night-before look."})

        ck_row = store.get_checkin(active_radar_id) if hasattr(store, "get_checkin") else None
        if ck_row is not None and ck_row.get("card_ids"):
            return _json({"ok": False, "alerted": False, "error": "An urgent alert was already sent for this run."})

        settings = store.get_settings()
        if str(settings.get("autonomy_mode") or "prep").lower() == "observe":
            return _json({"ok": False, "alerted": False, "error": "Proactivity is in observe-only mode."})
        if str(settings.get("finds_go_to") or "chat") == "page":
            return _json({"ok": False, "alerted": False, "error": "Everything stays on the Proactivity page; nothing is posted."})
        if policy.is_quiet_hours(now_local, settings["quiet_start"], settings["quiet_end"]):
            return _json({"ok": False, "alerted": False, "error": "Quiet hours are active."})
        if _paused_until(settings, now_utc) is not None:
            return _json({"ok": False, "alerted": False, "error": "Proactivity is paused."})
        if active_slot == "evening":
            # [proactivity-080] Its own allowance: one heads-up an evening, apart from the extra nudges.
            if store.count_evening_alerts(now_local.strftime("%Y-%m-%d")) >= _EVENING_ALLOWANCE:
                return _json({"ok": False, "alerted": False, "error": "Tonight's heads-up was already sent."})
        elif store.nudge_budget(now=now_utc, settings=settings)["used_up"]:
            return _json({"ok": False, "alerted": False, "error": "Today's extra nudges are used."})

        title = policy.mask_secrets(" ".join(str(args.get("title") or "").split()))[:90].strip()
        summary = policy.mask_secrets(" ".join(str(args.get("summary") or "").split()))[:380].strip()
        source = policy.mask_secrets(" ".join(str(args.get("source") or "").split()))[:80].strip()
        topic = policy.mask_secrets(" ".join(str(args.get("topic") or "").split()))[:80].strip()
        action_prompt = policy.mask_secrets(str(args.get("action_prompt") or "").strip())[:1600].strip()
        raw_mode = str(args.get("mode") or "").strip().lower()
        if raw_mode in ("situational", "action_card"):
            alert_mode = raw_mode
        else:
            alert_mode = "action_card" if action_prompt else "situational"
        icon = str(args.get("icon") or "lightbulb").strip().lower()
        if icon not in deck.ICONS:
            icon = "lightbulb"
        category = str(args.get("category") or "pre_event").strip().lower()
        if category not in policy.OFFER_CATEGORIES:
            category = "pre_event"

        if len(title) < 4 or len(summary) < 8:
            return _json({"ok": False, "alerted": False, "error": "title (>=4 chars) and summary (>=8 chars) are required."})
        if len(source) < 3:
            return _json({"ok": False, "alerted": False, "error": "A concrete source citation is required."})

        ok_safe, why_unsafe = policy.validate_offer_safety(title, summary, action_prompt)
        if not ok_safe:
            return _json({"ok": False, "alerted": False, "error": why_unsafe})

        tkey = taste.topic_key(title, topic=topic, category=category)
        sup_reason = taste.suppressed(store, tkey, title, topic=topic, now=now_utc)
        if sup_reason:
            return _json({"ok": False, "alerted": False, "error": f"Topic suppressed: {sup_reason}."})

        when = policy.parse_iso(str(args.get("when") or ""))
        wait = store.why_not_now(title, when=when, now=now_utc, paced=active_slot != "evening")
        if wait in ("too_late", "already_raised"):
            if wait != "too_late":
                why = "The user was already told. If something else needs them, alert about that alone."
            elif when > now_utc:
                why = "There is no time left to act on it."
            else:
                why = "`when` has passed. If it is when this began and the user can still act, call again without `when`."
            return _json({"ok": False, "alerted": False, "error": why})

        cand_blob = f"{title} {summary}"
        recent_cards = store.list_recent_deck_tasks(days=7, limit=60, now=now_utc, exclude_expired=True)
        if any(policy.token_similarity(cand_blob, f"{c.get('title', '')} {c.get('pitch', '')}") >= 0.6 for c in recent_cards):
            return _json({"ok": False, "alerted": False, "error": "Similar card was already shown recently."})
        open_t = tasks_link.open_tasks(profile, limit=120, now_utc=now_utc)
        same = tasks_link.match(title, open_t, threshold=0.6)
        if same is not None and not policy.says_change(title, same.title):
            return _json({"ok": False, "alerted": False, "error": "Already on the user's open task list."})
        ideas = tasks_link.new_ideas(limit=60)
        idea = tasks_link.match_title_strings(title, ideas, threshold=0.6)
        if idea is not None and not policy.says_change(title, idea):
            return _json({"ok": False, "alerted": False, "error": "Already waiting in Tasks › Ideas."})

        act_by = f" Act by {clock.to_local(when).strftime('%a %H:%M')}." if when else ""
        trigger_name = "evening_lookahead" if active_slot == "evening" else "live_radar"
        created = store.create_offer(
            category=category,
            title=title,
            summary=summary,
            why=f"Detected by {'night-before look' if active_slot == 'evening' else 'live radar'} ({source}).{act_by}",
            suggested_action=action_prompt or summary,
            tier=2,
            confidence=0.85,
            source_session=sid,
            urgent=True,
            until=when - timedelta(minutes=policy.LEAD_MINUTES) if when else None,
            trigger=trigger_name,
            now_utc=now_utc,
            now_local=now_local,
        )
        if not created.get("ok"):
            return _json({"ok": False, "alerted": False, "error": str(created.get("reason") or "Alert blocked by policy.")})

        offer = created["offer"]
        offer_id = str(offer["id"])
        if wait:
            # It spoke within the hour, or a check-in is about to start: the hourly check says it if it still matters.
            store.mark_offer_delivered(offer_id, delivered_to="checkin" if wait == "checkin_soon" else "chat")
            store.attach_checkin_cards(active_radar_id, [offer_id])
            return _json({"ok": True, "alerted": False, "why": wait, "offer_id": offer_id})
        deck_on = store.deck_cards_enabled()
        card_hint = ""
        if alert_mode == "action_card" and deck_on:
            card = {
                "title": title, "pitch": summary[:260], "source": source, "icon": icon, "category": category,
                "topic": topic or title[:40], "action_prompt": action_prompt or f"{title}. Context: {summary}",
            }
            card_hint = (
                " If there is a concrete next step you can do with one tap, call `proactive_task_deck` ONCE with "
                f"arguments `{json.dumps({'tasks': [card]})}`."
            )
        ho_ctx = (
            f"{HEADS_UP_HEAD}\nSource: {source}\nHeadline: {title}\nDetail: {summary}{act_by}\n"
            "Leave out what this chat already covers (raised, answered, started or settled, in any wording) and what there "
            "is no longer time to act on. If nothing is left, reply with exactly [SILENT] and nothing else. Otherwise write a finished heads-up of 2 to "
            "4 short lines in plain words: what changed, why it matters now, where it was seen, and what the user needs "
            "to do or decide. Do NOT repeat lookups, take external actions, or ask 'want me to check'."
            + (card_hint or " Do NOT call any task card tool.")
        )
        ho = store.save_hand_off(
            kind="situational" if alert_mode == "situational" else "nudge",
            context=ho_ctx,
            delivery_id=f"ck:{active_radar_id}:{offer_id}",
            now=now_utc,
        )
        # Keep private external detail strictly in `hand_offs.context` (never in the raw delivery envelope).
        label_word = "night-before look" if active_slot == "evening" else "live radar"
        envelope = f"{turns.nudge_head(ho['id'])}\n\nProactivity {label_word} flagged a heads-up.\n"
        res = chat_door.say(
            envelope,
            key=f"{active_slot}:{offer_id}",
            state_db_path=store.resolve_state_db_path(),
        )
        if res.get("said"):
            delivery_id = str(res.get("delivery_id") or f"{active_slot}:{offer_id}")
            store.mark_offer_delivered(offer_id, delivered_to="chat")
            # The night-before heads-up is marked so it never counts against the extra nudges.
            said_id = f"{EVENING_DELIVERY_PREFIX}{delivery_id}" if active_slot == "evening" else delivery_id
            store.mark_offers_said([offer_id], delivery_id=said_id, now=now_utc)
            store.attach_checkin_cards(active_radar_id, [offer_id])
            _remember_last_proactive_topic(
                topic_key=tkey, label=topic or title, category=category, now_utc=now_utc
            )
            _remember_raised(slot=active_slot, items=[{"label": title, "topic": topic or ""}], now_utc=now_utc)
            store.log_audit(
                event_type="live_radar_alert",
                category=category,
                trigger=trigger_name,
                summary=f"Alerted you in this bot's chat: {title}",
                outcome="said",
                details={"offer_id": offer_id, "source": source, "mode": alert_mode, "slot": active_slot, "delivery_id": delivery_id},
            )
            return _json({"ok": True, "alerted": True, "mode": alert_mode, "offer_id": offer_id, "delivery_id": delivery_id})

        why = str(res.get("why") or "unavailable")
        if why in ("shared_chat", "ambiguous"):
            store.mark_offer_delivered(offer_id, delivered_to="page")
        else:
            # The user is typing: the next hourly check says it, or quiet hours leave it for the check-in.
            store.mark_offer_delivered(offer_id, delivered_to="chat" if why == "busy" else "checkin", evening=active_slot == "evening")
        return _json({"ok": False, "alerted": False, "why": why, "offer_id": offer_id})

    def _cli_read_enabled() -> bool:
        try:
            return _enabled() and bool(store.get_settings().get("cli_read_enabled", False))
        except (sqlite3.Error, OSError):
            return False

    def _radar_alert_enabled() -> bool:
        """[proactivity-080] Offered only inside a daytime or night-before heads-up run, never in an
        ordinary chat: our own look job is running here, or a look's fence is open."""
        try:
            if not _enabled():
                return False
            if turn_fence.has_active(("radar", "evening")):
                return True
            execution = _cron_execution()
            if execution is not None:
                job_ids = {
                    store.get_meta(checkin.META_JOB_ID["radar"]) or "",
                    store.get_meta(checkin.META_JOB_ID["evening"]) or "",
                } - {""}
                if str(getattr(execution, "job_id", "") or "") in job_ids:
                    return True
                if str(getattr(execution, "job_name", "") or "") in (turns.RADAR_JOB_NAME, turns.EVENING_JOB_NAME):
                    return True
            if hasattr(store, "find_latest_running_checkin"):
                for look_slot in ("radar", "evening"):
                    row = store.find_latest_running_checkin(slot=look_slot, max_age_minutes=15)
                    if row is not None and not (row.get("packet") or {}).get("deny_all"):
                        return True
            return False
        except (TypeError, ValueError, sqlite3.Error, OSError):
            return False

    try:  # The answer changes from turn to turn, so Hermes must not cache it.
        from tools.registry import no_cache_check_fn

        no_cache_check_fn(_radar_alert_enabled)
    except Exception:
        pass

    def _handle_not_this(args: Dict[str, Any], session_id: str = "", **kwargs) -> str:
        """[proactivity-080] "Not this" said in chat, matched to one raised item by the bot."""
        if not _enabled():
            return _disabled_reply()
        topic = policy.mask_secrets(" ".join(str(args.get("topic") or "").split()))[:80].strip()
        if len(topic) < 3:
            return _json({"ok": False, "error": "Give the item's topic in a few words."})
        forever = bool(args.get("forever", False))
        now_utc = policy.utc_now()
        try:
            row = taste.not_this(store, topic, forever=forever, now=now_utc)
        except (ValueError, sqlite3.Error, OSError) as exc:
            return _json({"ok": False, "error": str(exc)[:200]})
        until = str(row.get("suppressed_until") or "")
        if until.startswith("9999-"):
            for_how_long = "for good (until the user allows it again on the Proactivity page)"
            until_out = "never"
        else:
            until_dt = policy.parse_iso(until)
            day = clock.to_local(until_dt).strftime("%b %d").replace(" 0", " ") if until_dt else ""
            for_how_long = f"until {day}" if day else "for a while"
            until_out = until
        try:
            store.log_audit(
                event_type="taste_not_this",
                category=str(row.get("category") or ""),
                trigger="chat_reply",
                summary=f"Stopped bringing up '{row.get('label') or topic}' {for_how_long}, as you asked in chat.",
                outcome="hidden",
                details={"topic_key": row.get("topic_key"), "forever": forever},
            )
            raw = json.loads(store.get_meta("last_raised") or "null")
            if isinstance(raw, dict) and raw.get("pending"):
                raw["pending"] = False
                store.set_meta("last_raised", json.dumps(raw))
        except (ValueError, sqlite3.Error, OSError):
            pass
        return _json({
            "ok": True,
            "topic": row.get("label") or topic,
            "hidden_until": until_out,
            "note": f"Confirm to the user in your own words that you will stop bringing this up {for_how_long}.",
        })

    def _deck_enabled() -> bool:
        try:
            return _enabled() and store.deck_cards_enabled()
        except (sqlite3.Error, OSError):
            return False

    tool_specs = (
        ("proactive_task_deck", _handle_task_deck, "🃏", _deck_enabled),
        ("proactive_loop_resolve", _handle_loop_resolve, "✅", _enabled),
        ("proactive_cli_read", _handle_cli_read, "🔎", _cli_read_enabled),
        ("proactive_radar_alert", _handle_radar_alert, "📡", _radar_alert_enabled),
        ("proactive_not_this", _handle_not_this, "🙅", _enabled),
    )
    for name, fn, emoji, check in tool_specs:
        schema = _TOOL_SCHEMAS[name]
        ctx.register_tool(
            name=name,
            toolset="proactive",
            schema=schema,
            handler=fn,
            check_fn=check,
            description=schema["description"],
            emoji=emoji,
        )

    # ── Commands (/proactivity and `hermes proactivity`) ───────────────────────

    def _run_sweep_with_ctx(*, trigger: str = "manual", send: bool = True) -> Dict[str, Any]:
        return sweep.run_signal_sweep(
            store,
            llm=ctx.llm,
            redact_fn=lambda text: ctx.redact_text(text, force=True),
            emit_fn=ctx.emit,
            trigger=trigger,
            home=home,
            profile=profile,
            inbox=ideas_inbox,
            door=chat_door,
            send=send,
        )

    COMMANDS = "on | off | pause | resume | mode <observe|prep|full> | scout | packet | loops | taste | check | reset"

    def _start_first_scan() -> bool:
        """[proactivity-080] Turning it on starts one chat scan at once, so something is there to see
        before the first check-in. It runs in the background and never posts."""
        def _run() -> None:
            try:
                _run_sweep_with_ctx(trigger="manual", send=False)
                _refresh_gates()
            except Exception as exc:
                logger.debug("proactive first scan failed: %s", exc)

        try:
            import threading

            threading.Thread(target=_run, name="hq-proactive-first-scan", daemon=True).start()
            return True
        except Exception:
            return False

    def _slash_proactive(raw_args: str = "") -> str:
        parts = (raw_args or "").strip().split()
        cmd = parts[0].lower() if parts else "status"

        if cmd in ("on", "enable"):
            was_on = _enabled()
            store.update_settings({"enabled": True}, actor="slash_command")
            _reconcile_checkins()
            scanning = (not was_on) and _start_first_scan()
            st = store.get_status(inbox=inbox.describe(store, ideas_inbox, chat_door))
            return (
                "Proactivity (Beta) is ON.\n"
                f"Morning check-in at {st['settings']['checkin_time']} ({st['timezone']}), "
                f"quiet hours {st['settings']['quiet_start']}–{st['settings']['quiet_end']}.\n"
                + ("It is reading your recent chats now (nothing is sent).\n" if scanning else "")
                + "It only reads and suggests ready-to-start tasks; nothing is sent, booked, or paid without you."
            )
        if cmd == "pause":
            store.update_settings({"paused_until": "tomorrow"}, actor="slash_command")
            _refresh_gates()
            return "Paused until tomorrow. It keeps track quietly and posts nothing until then. `/proactivity resume` resumes."
        if cmd == "resume":
            store.update_settings({"paused_until": ""}, actor="slash_command")
            _refresh_gates()
            return "Resumed. Check-ins and heads-ups are back on their schedule."
        if cmd in ("off", "disable"):
            store.update_settings({"enabled": False}, actor="slash_command")
            _reconcile_checkins()
            return "Proactivity (Beta) is OFF. Nothing is added to chats, and check-ins stop."
        if cmd == "mode":
            target = parts[1].lower() if len(parts) >= 2 else ""
            if target not in policy.AUTONOMY_MODES:
                return f"Choose a mode: {', '.join(policy.AUTONOMY_MODES)}. (Now: {store.get_settings()['autonomy_mode']}.)"
            store.update_settings({"autonomy_mode": target}, actor="slash_command")
            _reconcile_checkins()
            return f"Proactivity mode is now '{target}'."
        if cmd == "packet":
            if not _enabled():
                return "Proactivity (Beta) is OFF. `/proactivity on` turns it on."
            slot = parts[1].lower() if len(parts) >= 2 and parts[1].lower() in ("morning", "midday", "evening", "radar", "manual") else "morning"
            pkt = packet.build(store, slot=slot, home=home, profile=profile)
            return pkt.render()
        if cmd == "taste":
            rows = store.list_taste(limit=20)
            if not rows:
                return "No learned topics yet. Starting or hiding cards teaches your preferences."
            now_dt = policy.utc_now()
            lines = []
            for r in rows:
                sup = policy.parse_iso(r.get("suppressed_until"))
                state = "suppressed" if (sup is not None and sup > now_dt) else "active"
                lines.append(f"- {r['label']} (started {r['started']}, hidden {r['hidden']}, {state}) [{r['topic_key']}]")
            return "\n".join(lines)
        if cmd in ("loops", "brief"):
            loops = store.list_loops(status="open", limit=15)
            if not loops:
                return "Nothing is open."
            return "\n".join(
                f"- {lp['title']}" + (f" (due {sweep._local_day(lp['due_at'])})" if lp.get("due_at") else "") + f"  [{lp['id']}]"
                for lp in loops
            )
        if cmd in ("check", "sweep"):
            if not _enabled():
                return "Proactivity (Beta) is OFF. `/proactivity on` turns it on."
            res = _run_sweep_with_ctx(trigger="manual")
            if not res.get("ran"):
                return str(res.get("reason") or "The check did not run.")
            return f"{res.get('summary', 'Checked.')} ({res.get('tokens_used', 0)} tokens)"
        if cmd in ("scout", "checkin"):
            if not _enabled():
                return "Proactivity (Beta) is OFF. `/proactivity on` turns it on."
            envelope = turns.checkin_envelope("manual")
            res = chat_door.say(
                envelope,
                key=f"checkin:manual:{policy.iso_utc()}",
                state_db_path=store.resolve_state_db_path(),
                even_if_busy=True,
            )
            if not res.get("said"):
                return chat.manual_failure(str(res.get("why") or "unavailable"))
            store.log_audit(
                event_type="scout_started",
                trigger="slash_command",
                summary="Started a check-in in this bot's chat.",
                outcome="said",
                details={"delivery_id": res.get("delivery_id")},
            )
            return "Chief-of-Staff check-in started in this bot's chat (read-only)."
        if cmd in ("reset", "reset-calibration"):
            store.reset_calibration()
            return "Learned suppressions cleared. Topics can be suggested again."

        st = store.get_status(inbox=inbox.describe(store, ideas_inbox, chat_door))
        last = st.get("last_check") or {}
        return (
            f"Proactivity ({st['beta_label']} {st['version']}): {'ON' if st['enabled'] else 'OFF'}\n"
            f"Mode: {st['autonomy_mode']}. Check-in: {st['settings']['checkin_time']} ({st['settings']['checkin_days']}). "
            f"Quiet hours {st['settings']['quiet_start']}–{st['settings']['quiet_end']} "
            f"({st['timezone']}), {'on now' if st['quiet_hours_active'] else 'not now'}.\n"
            f"{st['counts']['open_loops']} open, {st['counts']['pending_offers']} queued, "
            f"{st['counts']['active_watches']} watched. "
            f"Extra nudges today: {st['budgets']['messages_used_today']} of {st['budgets']['messages_limit_today']}.\n"
            + (f"Paused until {st['paused_until']}.\n" if st.get("paused_until") else "")
            + f"{st['inbox']['note']}\n"
            + (f"Last check: {last.get('summary')}\n" if last.get("summary") else "")
            + f"Commands: {COMMANDS}"
        )

    ctx.register_command(
        "proactivity",
        _slash_proactive,
        description="Proactivity (Beta): status, on/off, pause/resume, mode, scout/checkin, packet preview, taste, loops, check, reset.",
        args_hint="[status|on|off|pause|resume|mode|scout|checkin|packet|loops|taste|check|reset]",
        argument_mode="mixed",
    )

    def _setup_cli(parser) -> None:
        parser.add_argument(
            "action",
            nargs="?",
            default="status",
            choices=[
                "status", "on", "off", "enable", "disable", "pause", "resume", "mode", "brief", "loops",
                "check", "sweep", "scout", "checkin", "packet", "taste", "reset", "reset-calibration",
            ],
        )
        parser.add_argument("value", nargs="?", default="", help="for `mode`: observe, prep or full")

    def _run_cli(args) -> None:
        action = getattr(args, "action", "status")
        value = getattr(args, "value", "") or ""
        print(_slash_proactive(f"{action} {value}".strip()))

    for cli_name in ("proactivity", "proactive"):
        try:
            ctx.register_cli_command(
                cli_name,
                help="Proactivity (Beta) for this bot: status, on, off, pause, resume, mode, scout, packet, taste, loops, check, reset",
                setup_fn=_setup_cli,
                handler_fn=_run_cli,
            )
        except Exception as exc:
            logger.debug("%s CLI command registration skipped: %s", cli_name, exc)

    # ── Hourly Idle Sweep ──────────────────────────────────────────────────────

    def _idle_sweep(run) -> Optional[str]:
        if not _enabled():
            return "disabled"
        res = _run_sweep_with_ctx(trigger="idle_task")
        # [proactivity-080] Keep the night-before gate fresh (its "nothing early tomorrow" answer is
        # trusted for two hours only).
        _refresh_gates()
        if not res.get("ran"):
            return str(res.get("reason") or "skipped")
        return f"{res.get('summary', 'checked')} tokens={res.get('tokens_used', 0)}"

    try:
        ctx.register_idle_task(
            "proactive_sweep",
            _idle_sweep,
            interval_hours=1.0,
            min_idle_hours=0.25,
            first_run="defer",
        )
    except Exception as exc:
        logger.debug("proactive_sweep idle task registration skipped: %s", exc)

    try:
        if (
            _enabled()
            or store.get_meta(checkin.META_JOB_ID["morning"])
            or store.get_meta(checkin.META_JOB_ID["midday"])
            or store.get_meta(checkin.META_JOB_ID["evening"])
            or store.get_meta(checkin.META_JOB_ID["radar"])
            # [proactivity-080] Once, so an old 0.3–0.5 brief job is converted or removed even here.
            or (store.db_path.exists() and not store.get_meta(checkin.META_LEGACY_DONE))
        ):
            _reconcile_checkins()
    except Exception as exc:
        logger.debug("check-in job reconcile at start skipped: %s", exc)
