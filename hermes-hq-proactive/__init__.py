"""hermes-hq-proactive (Beta 0.6.0): Chief-of-Staff proactivity add-on for Hermes bots.

Off by default (``enabled: false``). While off:
- ``pre_llm_call`` returns None (nothing added to chats)
- ``post_llm_call`` / ``on_session_end`` return immediately (no database writes)
- all tools are hidden via ``check_fn``
- the hourly check returns immediately (no model call)

0.6.0 overhaul:
- Morning (and optional midday) check-ins use a ``no_agent=True`` script cron job delivering
  straight into Bot Chat in ONE fenced turn so ``proactive_task_deck`` renders natively and
  there is no unfenced second LLM turn.
- Deterministic local Chief-of-Staff context packet (<= 7,000 chars, secrets masked) is injected
  ephemerally on ``pre_llm_call`` (never stuffed into a 1,500-char ``[Cronjob ...]`` header).
- Strict fail-closed read-only fence (``fence.py``) allows read-only Composio/MCP actions and
  opt-in ``proactive_cli_read`` while blocking all mutating tools and enforcing call budgets.
- ``session_scan.py`` reads canonical ``Bot Chat`` (``hidden=1``), filters machinery
  ``display_kind`` rows, settles on human messages only, and reconciles against ``tasks.db``.
- Topic-level taste memory (``taste.py``) driven by Start / Hide replaces numeric confidence bars.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

if __package__:
    from . import (
        brief_job,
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
        radar,
        session_scan,
        sweep,
        tasks_link,
        taste,
        turns,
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
    _store_mod = _load_sibling("hermes_hq_proactive_store", "store.py")
    PLUGIN_ID = _store_mod.PLUGIN_ID
    ProactiveStore = _store_mod.ProactiveStore
    tasks_link = _load_sibling("hermes_hq_proactive_tasks_link", "tasks_link.py")
    taste = _load_sibling("hermes_hq_proactive_taste", "taste.py")
    radar = _load_sibling("hermes_hq_proactive_radar", "radar.py")
    session_scan = _load_sibling("hermes_hq_proactive_session_scan", "session_scan.py")
    inbox = _load_sibling("hermes_hq_proactive_inbox", "inbox.py")
    chat = _load_sibling("hermes_hq_proactive_chat", "chat.py")
    checkin = _load_sibling("hermes_hq_proactive_checkin", "checkin.py")
    brief_job = _load_sibling("hermes_hq_proactive_brief_job", "brief_job.py")
    packet = _load_sibling("hermes_hq_proactive_packet", "packet.py")
    sweep = _load_sibling("hermes_hq_proactive_sweep", "sweep.py")

logger = logging.getLogger(PLUGIN_ID)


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
            "Show a swipeable deck of 1 to 4 concrete, pre-researched tasks the user can Start or Hide with one tap "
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
                    "maxItems": 4,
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
    "proactive_radar_alert": {
        "name": "proactive_radar_alert",
        "description": (
            "Interrupt the user's private Bot Chat ONCE during a silent daytime live-radar check when a genuinely "
            "urgent, time-sensitive external update arrived (moved/canceled meeting today, urgent email/DM/approval "
            "blocking someone, outage, or near deadline). Only callable during silent live-radar runs; never call "
            "for routine FYIs, newsletters, hidden topics, or already-known tasks."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Crisp urgent headline (<=90 chars)."},
                "summary": {"type": "string", "description": "1-2 sentences explaining what changed and why it needs attention now (<=320 chars)."},
                "source": {"type": "string", "description": "Concrete source citation, e.g. 'Gmail · 10:42 AM' or 'Calendar · Today 12:15 PM'."},
                "topic": {"type": "string", "description": "2-5 word topic label for taste memory and dedup."},
                "action_prompt": {"type": "string", "description": "Optional self-contained plan to run if the user taps Start on the follow-up card."},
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
        return store.is_enabled()

    def _reconcile_checkins() -> Dict[str, str]:
        return checkin.reconcile(store, home=home)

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
            # Persist the active check-in row BEFORE packet/reconcile I/O so even a hook timeout leaves a durable fence!
            ck = store.open_checkin(
                slot=marker.slot or "morning",
                local_date=now_local.strftime("%Y-%m-%d"),
                trigger="manual" if marker.slot == "manual" else "cron",
                session_id=sid,
                turn_id=turn_id,
                packet_chars=0,
                packet_summary={},
                now=now_utc,
            )
            turn_fence.open(turn_id=turn_id, session_id=sid, kind="checkin", ref=ck["id"])
            try:
                tasks_link.reconcile_loops(store, profile, now_utc=now_utc)
            except Exception:
                pass
            pkt = packet.build(
                store,
                slot=marker.slot or "morning",
                now_utc=now_utc,
                home=home,
                profile=profile,
                settings=settings,
            )
            rendered_ctx = packet.render_checkin_context(
                pkt, settings=settings, deck_cards=store.deck_cards_enabled()
            )
            pkt_summary = pkt.to_summary_dict()
            pkt_summary["queued_offer_ids"] = [str(of["id"]) for of in pkt.queued_finds if of.get("id")]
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
                prior_id = ck["id"] if (marker.slot or "morning") == "morning" else None
                taste.expire_unanswered(store, before_checkin_id=prior_id, now=now_utc)
            except Exception:
                pass
            return {"context": rendered_ctx}

        # 2b. Silent daytime live radar (isolated `platform="cron"`, `deliver="local"`) -> FAIL-CLOSED!
        if marker is not None and marker.kind == "radar":
            # Only trusted cron execution may enter live-radar mode (never spoofable from any chat).
            if str(kwargs.get("platform") or "").strip().lower() != "cron":
                return None
            turn_fence.open(turn_id=turn_id, session_id=sid, kind="radar", ref="")
            settings = store.get_settings()
            now_utc = policy.utc_now()
            now_local = clock.to_local(now_utc)
            ck = store.open_checkin(
                slot="radar",
                local_date=now_local.strftime("%Y-%m-%d"),
                trigger="cron",
                session_id=sid,
                turn_id=turn_id,
                packet_chars=0,
                packet_summary={},
                now=now_utc,
            )
            skip_reason = ""
            if not settings.get("enabled"):
                skip_reason = "Proactivity is off"
            elif str(settings.get("autonomy_mode") or "prep").lower() == "observe":
                skip_reason = "Observe-only mode"
            elif not settings.get("scout_tools_enabled", True):
                skip_reason = "Connected app reading is off"
            elif policy.is_quiet_hours(now_local, settings["quiet_start"], settings["quiet_end"]):
                skip_reason = "Quiet hours are active"
            else:
                msg_limit = max(0, int(settings.get("daily_message_budget", 1)))
                if msg_limit <= 0 or store.count_chat_messages(hours=24, now=now_utc) >= msg_limit:
                    skip_reason = "Daily urgent-message limit reached"

            if skip_reason:
                turn_fence.open(turn_id=turn_id, session_id=sid, kind="radar", ref=ck["id"], deny_all=True)
                try:
                    store.update_checkin_packet(
                        ck["id"],
                        packet_chars=0,
                        packet_summary={"deny_all": True, "skip_reason": skip_reason},
                    )
                except Exception:
                    pass
                return {
                    "context": (
                        f"[Proactivity Silent Daytime Live Radar]\n"
                        f"Skipped ({skip_reason}). Call NO tools and reply with exactly: SILENT"
                    )
                }

            turn_fence.open(turn_id=turn_id, session_id=sid, kind="radar", ref=ck["id"])
            try:
                tasks_link.reconcile_loops(store, profile, now_utc=now_utc)
            except Exception:
                pass
            pkt = packet.build(
                store,
                slot="radar",
                now_utc=now_utc,
                home=home,
                profile=profile,
                settings=settings,
            )
            rendered_ctx = packet.render_radar_context(pkt, settings=settings, max_calls=6)
            try:
                store.update_checkin_packet(
                    ck["id"],
                    packet_chars=len(rendered_ctx),
                    packet_summary=pkt.to_summary_dict(),
                )
            except Exception:
                pass
            return {"context": rendered_ctx}

        # 3. Urgent nudge turn (short bracket-safe header; instructions stored in hand_offs.context).
        if marker is not None and marker.kind == "nudge":
            turn_fence.open(turn_id=turn_id, session_id=sid, kind="nudge", ref=marker.ref)
            if _session_is_shared(sid, kwargs):
                turn_fence.close(turn_id=turn_id, session_id=sid)
                return None
            ho = store.get_hand_off(marker.ref)
            if ho is not None:
                store.bind_hand_off_turn(marker.ref, turn_id=turn_id, session_id=sid)
                return {"context": ho["context"]} if ho.get("context") else None
            return {"context": f"[Proactivity Nudge]\n{chat._LOOK}"}

        # 4. Legacy 0.4/0.5 hand-off still in flight -> keep fenced.
        if marker is not None and marker.kind == "legacy_handoff":
            turn_fence.open(turn_id=turn_id, session_id=sid, kind="nudge", ref="legacy")
            return None

        # 5. Ordinary turn: clear any session-only fence and read snapshot in one SQLite open.
        turn_fence.clear_session(sid, turn_id=turn_id)
        snap = store.get_turn_snapshot()
        settings = snap["settings"]
        if not settings.get("enabled"):
            return None

        execution = _cron_execution()
        kind = _turn_kind(msg_text, sid, kwargs, execution)
        if kind == origin.BACKGROUND:
            if checkin.is_brief_run(store, session_id=sid, execution=execution):
                brief, _ = sweep.refresh_brief(store)
                return {
                    "context": brief_job.context_for_run(
                        brief,
                        scout_tools=bool(settings.get("scout_tools_enabled", True)),
                        deck_cards=store.deck_cards_enabled(),
                        focus_note=str(settings.get("focus_note") or ""),
                        skip_note=str(settings.get("skip_note") or ""),
                    )
                }
            return None
        if kind != origin.PRIVATE:
            return None

        # Keep ordinary user turns lightweight: skip generic filler when nothing relevant is open.
        open_loops = snap["open_loops"]
        said_offers = snap["said_offers"]
        if not open_loops and not said_offers and not settings.get("focus_note") and not settings.get("skip_note"):
            if not settings.get("in_turn_enabled", True):
                return None
        context = radar.build_pre_llm_context(
            settings=settings,
            user_message=msg_text,
            open_loops=open_loops,
            pending_offers=snap["pending_offers"],
            calibration_rows=[],
            said_offers=said_offers,
        )
        return {"context": context} if context else None

    def _on_post_llm_call(user_message="", session_id="", assistant_response="", **kwargs) -> None:
        sid = str(session_id or "")
        turn_id = str(kwargs.get("turn_id") or "")
        closed = turn_fence.close(turn_id=turn_id, session_id=sid)
        if closed is not None:
            reply_text = _extract_text(assistant_response).strip()
            outcome = "silent" if (not reply_text or reply_text == checkin.SILENT) else "said"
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
                    q_ids = (finished.get("packet") or {}).get("queued_offer_ids") or []
                    if q_ids:
                        try:
                            store.mark_checkin_offers_consumed(q_ids)
                        except Exception:
                            pass
            elif closed.kind == "radar" and closed.ref:
                ck_row = store.get_checkin(closed.ref) if hasattr(store, "get_checkin") else None
                alerted = closed.deck_calls > 0 or bool((ck_row or {}).get("card_ids"))
                store.finish_checkin(
                    closed.ref,
                    outcome="alerted" if alerted else "quiet",
                    tool_calls=closed.allowed_calls,
                    blocked_calls=closed.blocked_calls,
                )
            elif closed.kind == "nudge" and closed.ref and closed.ref != "legacy":
                store.finish_hand_off(closed.ref)
            return

        settings = store.get_settings()
        if not settings.get("enabled"):
            return
        msg_text = _extract_text(user_message)
        if not msg_text or turns.parse_marker(msg_text) is not None:
            return
        if _turn_kind(msg_text, sid, kwargs, _cron_execution()) != origin.PRIVATE:
            return

        if settings.get("loop_radar_enabled", True):
            for cand_lp in radar.extract_loops_from_text(msg_text):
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

        ft = turn_fence.lookup(turn_id=turn, session_id=sid)
        if ft is not None:
            settings = store.get_settings()
            is_radar = ft.kind == "radar"
            cfg = fence.FenceConfig(
                kind=ft.kind,
                cli_read=bool(settings.get("cli_read_enabled", False)) and not ft.deny_all,
                # A check-in is told packet.CHECKIN_READS; the fence leaves room for a slip or two.
                max_calls=6 if is_radar else packet.CHECKIN_READS + 4,
                max_blocked=3,
                allow_deck=False if is_radar else store.deck_cards_enabled(),
                allow_resolve=not is_radar,
                allow_radar_alert=is_radar and not ft.deny_all,
                max_radar_alerts=1,
                deny_all=ft.deny_all,
                mcp_read_only_lookup=_mcp_read_only_lookup,
            )
            verdict = fence.check(
                name,
                tool_args,
                cfg,
                calls=ft.allowed_calls,
                blocked=ft.blocked_calls,
                deck_calls=ft.deck_calls,
            )
            turn_fence.note_call(
                ft,
                allowed=verdict.allowed,
                is_deck=(name in (deck.TOOL_NAME, "proactive_radar_alert")),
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
                "radar": "a daytime look",
            }.get(str(ft.kind or "").strip().lower(), "a check-in")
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
            return {"action": "block", "message": reason}

        # Fallback fence for any pre-0.6 legacy agent-mode brief cron run still executing.
        if checkin.is_brief_run(store, session_id=sid, execution=_cron_execution()):
            settings = store.get_settings()
            cfg = fence.FenceConfig(
                kind="brief",
                cli_read=bool(settings.get("cli_read_enabled", False)),
                max_calls=0,
                max_blocked=0,
                allow_deck=store.deck_cards_enabled(),
                allow_resolve=True,
            )
            verdict = fence.check(name, tool_args, cfg)
            if verdict.allowed:
                return None
            store.log_audit(
                event_type="fence_blocked_tool",
                trigger="pre_tool_call",
                summary=f"Stopped '{name}' in the brief run, which only reads.",
                outcome="blocked",
                details={"reason": verdict.reason},
            )
            return {"action": "block", "message": verdict.reason}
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
        if active_ck_id is None and hasattr(store, "find_latest_running_checkin"):
            # Hermes omits `turn_id` from tool handler kwargs; recover check-in after session compaction.
            running_ck = store.find_latest_running_checkin(exclude_slots=("radar",), max_age_minutes=15)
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

        # Strictly require an active silent live-radar run (never callable from ordinary chats).
        ft = turn_fence.lookup(turn_id=turn_id, session_id=sid)
        active_radar_id: Optional[str] = None
        if ft is not None:
            if ft.kind != "radar" or ft.deny_all:
                return _json({"ok": False, "alerted": False, "error": "proactive_radar_alert is only available during silent daytime live-radar checks."})
            active_radar_id = ft.ref
        elif hasattr(store, "find_latest_running_checkin"):
            running_radar = store.find_latest_running_checkin(slot="radar", max_age_minutes=15)
            if running_radar is not None and not (running_radar.get("packet") or {}).get("deny_all"):
                active_radar_id = str(running_radar["id"])
        if not active_radar_id:
            return _json({"ok": False, "alerted": False, "error": "proactive_radar_alert requires an active daytime live-radar run."})

        ck_row = store.get_checkin(active_radar_id) if hasattr(store, "get_checkin") else None
        if ck_row is not None and ck_row.get("card_ids"):
            return _json({"ok": False, "alerted": False, "error": "An urgent alert was already sent for this radar run."})

        settings = store.get_settings()
        if str(settings.get("autonomy_mode") or "prep").lower() == "observe":
            return _json({"ok": False, "alerted": False, "error": "Proactivity is in observe-only mode."})
        if policy.is_quiet_hours(now_local, settings["quiet_start"], settings["quiet_end"]):
            return _json({"ok": False, "alerted": False, "error": "Quiet hours are active."})
        msg_limit = max(0, int(settings.get("daily_message_budget", 1)))
        if msg_limit <= 0 or store.count_chat_messages(hours=24, now=now_utc) >= msg_limit:
            return _json({"ok": False, "alerted": False, "error": "Daily urgent-message limit reached."})

        title = policy.mask_secrets(" ".join(str(args.get("title") or "").split()))[:90].strip()
        summary = policy.mask_secrets(" ".join(str(args.get("summary") or "").split()))[:320].strip()
        source = policy.mask_secrets(" ".join(str(args.get("source") or "").split()))[:80].strip()
        topic = policy.mask_secrets(" ".join(str(args.get("topic") or "").split()))[:80].strip()
        action_prompt = policy.mask_secrets(str(args.get("action_prompt") or "").strip())[:1600].strip()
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

        cand_blob = f"{title} {summary}"
        recent_cards = store.list_recent_deck_tasks(days=7, limit=60, now=now_utc, exclude_expired=True)
        if any(policy.token_similarity(cand_blob, f"{c.get('title', '')} {c.get('pitch', '')}") >= 0.6 for c in recent_cards):
            return _json({"ok": False, "alerted": False, "error": "Similar card was already shown recently."})
        open_t = tasks_link.open_tasks(profile, limit=120, now_utc=now_utc)
        if tasks_link.match(title, open_t, threshold=0.6) is not None:
            return _json({"ok": False, "alerted": False, "error": "Already on the user's open task list."})
        ideas = tasks_link.new_ideas(limit=60)
        if tasks_link.match_title_strings(title, ideas, threshold=0.6) is not None:
            return _json({"ok": False, "alerted": False, "error": "Already waiting in Tasks › Ideas."})

        created = store.create_offer(
            category=category,
            title=title,
            summary=summary,
            why=f"Detected by live radar ({source}).",
            suggested_action=action_prompt or summary,
            tier=2,
            confidence=0.85,
            source_session=sid,
            trigger="live_radar",
            now_utc=now_utc,
            now_local=now_local,
        )
        if not created.get("ok"):
            return _json({"ok": False, "alerted": False, "error": str(created.get("reason") or "Alert blocked by policy.")})

        offer = created["offer"]
        offer_id = str(offer["id"])
        deck_on = store.deck_cards_enabled()
        card_hint = (
            f" If there is a concrete next step you can do with one tap, call `proactive_task_deck` ONCE with 1 card "
            f"(source='{source}', icon='{icon}', category='{category}', topic='{topic or title[:40]}', "
            f"action_prompt={json.dumps(action_prompt or f'{title}. Context: {summary}')})."
            if deck_on
            else ""
        )
        ho_ctx = (
            "[Proactivity Live Radar Urgent Update]\n"
            f"Source: {source}\n"
            f"Headline: {title}\n"
            f"Detail: {summary}\n"
            "Write a crisp 2-3 sentence heads-up for the user in Bot Chat explaining what just changed and why it "
            "needs attention now. Do NOT repeat unnecessary read-only lookups and do NOT take external actions."
            f"{card_hint}"
        )
        ho = store.save_hand_off(kind="nudge", context=ho_ctx, now=now_utc)
        # Keep private external detail strictly in `hand_offs.context` (never in the raw delivery envelope).
        envelope = f"{turns.nudge_head(ho['id'])}\n\nProactivity live radar flagged an urgent update.\n"
        res = chat_door.say(
            envelope,
            key=f"radar:{offer_id}",
            state_db_path=store.resolve_state_db_path(),
        )
        if res.get("said"):
            delivery_id = str(res.get("delivery_id") or f"radar:{offer_id}")
            store.mark_offer_delivered(offer_id, delivered_to="chat")
            store.mark_offers_said([offer_id], delivery_id=delivery_id, now=now_utc)
            store.attach_checkin_cards(active_radar_id, [offer_id])
            store.log_audit(
                event_type="live_radar_alert",
                category=category,
                trigger="live_radar",
                summary=f"Alerted you in this bot's chat: {title}",
                outcome="said",
                details={"offer_id": offer_id, "source": source, "delivery_id": delivery_id},
            )
            return _json({"ok": True, "alerted": True, "offer_id": offer_id, "delivery_id": delivery_id})

        why = str(res.get("why") or "unavailable")
        if why in ("shared_chat", "ambiguous"):
            store.mark_offer_delivered(offer_id, delivered_to="page")
        else:
            store.mark_offer_delivered(offer_id, delivered_to="checkin")
        return _json({"ok": False, "alerted": False, "why": why, "offer_id": offer_id})

    def _cli_read_enabled() -> bool:
        return _enabled() and bool(store.get_settings().get("cli_read_enabled", False))

    def _radar_alert_enabled() -> bool:
        if not _enabled():
            return False
        try:
            return int(store.get_settings().get("live_radar_hours") or 0) in (2, 3, 4)
        except (TypeError, ValueError):
            return False

    tool_specs = (
        ("proactive_task_deck", _handle_task_deck, "🃏", lambda: _enabled() and store.deck_cards_enabled()),
        ("proactive_loop_resolve", _handle_loop_resolve, "✅", _enabled),
        ("proactive_cli_read", _handle_cli_read, "🔎", _cli_read_enabled),
        ("proactive_radar_alert", _handle_radar_alert, "📡", _radar_alert_enabled),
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

    def _run_sweep_with_ctx(*, force_brief: bool = False, trigger: str = "manual") -> Dict[str, Any]:
        return sweep.run_signal_sweep(
            store,
            llm=ctx.llm,
            redact_fn=lambda text: ctx.redact_text(text, force=True),
            emit_fn=ctx.emit,
            force_brief=force_brief,
            trigger=trigger,
            profile=profile,
            inbox=ideas_inbox,
            door=chat_door,
        )

    COMMANDS = "on | off | mode <observe|prep|full> | scout | packet | brief | loops | taste | check | reset"

    def _slash_proactive(raw_args: str = "") -> str:
        parts = (raw_args or "").strip().split()
        cmd = parts[0].lower() if parts else "status"

        if cmd in ("on", "enable"):
            store.update_settings({"enabled": True}, actor="slash_command")
            _reconcile_checkins()
            st = store.get_status(inbox=inbox.describe(store, ideas_inbox, chat_door))
            return (
                "Proactivity (Beta) is ON.\n"
                f"Morning check-in at {st['settings']['checkin_time']} ({st['timezone']}), "
                f"quiet hours {st['settings']['quiet_start']}–{st['settings']['quiet_end']}.\n"
                "It only reads and suggests ready-to-start tasks; nothing is sent, booked, or paid without you."
            )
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
        if cmd == "brief":
            if not _enabled():
                return "Proactivity (Beta) is OFF. `/proactivity on` turns it on."
            brief, _ = sweep.refresh_brief(store)
            lines = [f"Brief for {brief['brief_date']}", brief["summary"]]
            for h in brief.get("highlights", [])[:6]:
                lines.append(f"- {h['title']} ({h['note']})")
            return "\n".join(lines)
        if cmd == "packet":
            if not _enabled():
                return "Proactivity (Beta) is OFF. `/proactivity on` turns it on."
            slot = parts[1].lower() if len(parts) >= 2 and parts[1].lower() in ("morning", "midday", "manual") else "morning"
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
        if cmd == "loops":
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
            res = _run_sweep_with_ctx(force_brief=False, trigger="manual")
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
                why = str(res.get("why") or "unavailable")
                return chat.HELD.get(why, f"Could not start Chief-of-Staff check-in ({why}).")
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
            f"Extra nudges today: {st['budgets']['messages_used_24h']} of {st['budgets']['messages_limit_24h']}.\n"
            f"{st['inbox']['note']}\n"
            + (f"Last check: {last.get('summary')}\n" if last.get("summary") else "")
            + f"Commands: {COMMANDS}"
        )

    ctx.register_command(
        "proactivity",
        _slash_proactive,
        description="Proactivity (Beta): status, on/off, mode, scout/checkin, packet preview, taste, loops, check, reset.",
        args_hint="[status|on|off|mode|scout|checkin|packet|brief|loops|taste|check|reset]",
        argument_mode="mixed",
    )

    def _setup_cli(parser) -> None:
        parser.add_argument(
            "action",
            nargs="?",
            default="status",
            choices=[
                "status", "on", "off", "enable", "disable", "mode", "brief", "loops",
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
                help="Proactivity (Beta) for this bot: status, on, off, mode, scout, packet, taste, loops, check, reset",
                setup_fn=_setup_cli,
                handler_fn=_run_cli,
            )
        except Exception as exc:
            logger.debug("%s CLI command registration skipped: %s", cli_name, exc)

    # ── Hourly Idle Sweep ──────────────────────────────────────────────────────

    def _idle_sweep(run) -> Optional[str]:
        if not _enabled():
            return "disabled"
        res = _run_sweep_with_ctx(force_brief=False, trigger="idle_task")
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
        if _enabled() or store.get_meta(checkin.META_JOB_ID["morning"]) or store.get_meta(checkin.META_JOB_ID["midday"]):
            _reconcile_checkins()
    except Exception as exc:
        logger.debug("check-in job reconcile at start skipped: %s", exc)
