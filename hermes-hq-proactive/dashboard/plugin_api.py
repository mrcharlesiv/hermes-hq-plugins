"""FastAPI routes for hermes-hq-proactive (Beta 0.6.0).

Mounted by the Hermes web server at ``/api/plugins/hermes-hq-proactive/``.
Resolves the active profile's data directory per request (supporting multi-profile
``?profile=`` scoping automatically through ``HERMES_HOME``).
"""
import contextvars
import importlib.util
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

router = APIRouter()
_LOAD_LOCK = threading.Lock()
_PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _sibling(mod_name: str, filename: str):
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    with _LOAD_LOCK:
        existing = sys.modules.get(mod_name)
        if existing is not None:
            return existing
        path = _PLUGIN_ROOT / filename
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is None or spec.loader is None:  # pragma: no cover
            raise ImportError(f"Cannot load {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(mod_name, None)
            raise
        return mod


def _fence():
    return _sibling("hermes_hq_proactive_fence", "fence.py")


def _policy():
    _fence()
    return _sibling("hermes_hq_proactive_policy", "policy.py")


def _clock():
    return _sibling("hermes_hq_proactive_clock", "clock.py")


def _turns():
    return _sibling("hermes_hq_proactive_turns", "turns.py")


def _deck():
    return _sibling("hermes_hq_proactive_deck", "deck.py")


def _cli_read():
    return _sibling("hermes_hq_proactive_cli_read", "cli_read.py")


def _prefetch():
    _policy()
    _clock()
    _cli_read()
    return _sibling("hermes_hq_proactive_prefetch", "prefetch.py")


def _watches():
    _policy()
    _clock()
    _radar()
    _prefetch()
    return _sibling("hermes_hq_proactive_watches", "watches.py")


def _store_mod():
    _policy()
    _clock()
    return _sibling("hermes_hq_proactive_store", "store.py")


def _tasks_link():
    _policy()
    _clock()
    return _sibling("hermes_hq_proactive_tasks_link", "tasks_link.py")


def _taste():
    _policy()
    return _sibling("hermes_hq_proactive_taste", "taste.py")


def _radar():
    _policy()
    _clock()
    return _sibling("hermes_hq_proactive_radar", "radar.py")


def _inbox_mod():
    _store_mod()
    return _sibling("hermes_hq_proactive_inbox", "inbox.py")


def _chat_mod():
    _turns()
    return _sibling("hermes_hq_proactive_chat", "chat.py")


def _checkin():
    _policy()
    _turns()
    return _sibling("hermes_hq_proactive_checkin", "checkin.py")


def _packet():
    _policy()
    _clock()
    _deck()
    _cli_read()
    _prefetch()
    _watches()
    _sibling("hermes_hq_proactive_session_scan", "session_scan.py")
    _tasks_link()
    _taste()
    return _sibling("hermes_hq_proactive_packet", "packet.py")


def _sweep():
    _store_mod()
    _radar()
    _turns()
    _watches()
    _sibling("hermes_hq_proactive_origin", "origin.py")
    _sibling("hermes_hq_proactive_session_scan", "session_scan.py")
    _tasks_link()
    _taste()
    _inbox_mod()
    _chat_mod()
    return _sibling("hermes_hq_proactive_sweep", "sweep.py")


def _store():
    _taste()  # ensure taste module is loaded so atomic respond_deck_task records taste
    return _store_mod().ProactiveStore()


def _bot() -> str:
    try:
        from hermes_cli.profiles import current_profile_name

        return str(current_profile_name("default") or "default")
    except Exception:
        try:
            from hermes_cli.profiles import get_active_profile_name

            return str(get_active_profile_name() or "default")
        except Exception:
            return "default"


def _inbox():
    return _inbox_mod().Inbox(_bot())


def _door():
    _store_mod()
    return _chat_mod().Door(_checkin().bot_home())


def _where(store) -> Dict[str, Any]:
    return _inbox_mod().describe(store, _inbox(), _door())


def _due(raw: Optional[str]) -> Optional[str]:
    if not raw or not raw.strip():
        return None
    pol = _policy()
    parsed = pol.parse_iso(raw)
    return pol.iso_utc(parsed) if parsed else _radar().resolve_relative_due(raw)


def _optional_llm():
    try:
        from agent.plugin_llm import PluginLlm

        return PluginLlm(plugin_id="hermes-hq-proactive")
    except Exception:
        return None


def _optional_redact(text: str) -> str:
    try:
        from agent.redact import redact_sensitive_text

        return redact_sensitive_text(text, force=True, file_read=True, secret_file=True, redact_url_credentials=True)
    except Exception:
        return text


def _reopen_evening_gate() -> None:
    """[proactivity-080] A new date may be early tomorrow: let the night-before heads-up run (the
    hourly scan decides again). A pause still holds."""
    try:
        _checkin().refresh_gates(_store())
    except Exception:
        pass


# ── Request Models ─────────────────────────────────────────────────────────────

class SettingsPatch(BaseModel):
    enabled: Optional[bool] = None
    autonomy_mode: Optional[str] = None
    in_turn_enabled: Optional[bool] = None
    loop_radar_enabled: Optional[bool] = None
    idle_sweep_enabled: Optional[bool] = None
    # [proactivity-080] 0.5 names, still accepted so an older app or page keeps working: they are
    # saved as morning_checkin / checkin_time (store.LEGACY_ALIASES) and are not settings any more.
    daily_brief_enabled: Optional[bool] = None
    brief_hour: Optional[int] = None
    morning_checkin: Optional[bool] = None
    checkin_time: Optional[str] = None
    checkin_days: Optional[str] = None
    midday_checkin: Optional[bool] = None
    midday_time: Optional[str] = None
    evening_lookahead: Optional[bool] = None
    evening_time: Optional[str] = None
    live_radar_hours: Optional[int] = None
    scout_tools_enabled: Optional[bool] = None
    gbrain_enabled: Optional[bool] = None
    cli_read_enabled: Optional[bool] = None
    cli_read_programs: Optional[List[str]] = None
    watch_bots: Optional[List[str]] = None
    watch_all_bots: Optional[bool] = None
    morning_all_clear: Optional[bool] = None
    pattern_detection_enabled: Optional[bool] = None
    allow_llm_in_sweep: Optional[bool] = None
    scan_recent_chats: Optional[bool] = None
    scan_lookback_hours: Optional[int] = None
    daily_offer_budget: Optional[int] = None
    daily_interrupt_budget: Optional[int] = None
    quiet_start: Optional[str] = None
    quiet_end: Optional[str] = None
    stale_waiting_days: Optional[int] = None
    max_context_loops: Optional[int] = None
    focus_note: Optional[str] = None
    skip_note: Optional[str] = None
    disabled_categories: Optional[List[str]] = None
    ideas_inbox: Optional[bool] = None
    finds_go_to: Optional[str] = None
    chat_lookup: Optional[bool] = None
    daily_message_budget: Optional[int] = None
    # [proactivity-080] "tomorrow" (next local midnight on the Hermes clock), an ISO time, or "" to resume.
    paused_until: Optional[str] = None


class OfferRespondBody(BaseModel):
    action: str = Field(..., description="accept | edited_accept | snooze | dismiss")
    snooze_hours: float = 24.0


class LoopCreateBody(BaseModel):
    kind: str = "commitment"
    title: str
    detail: str = ""
    owner: str = "user"
    counterparty: str = ""
    priority: int = 2
    due_at: Optional[str] = None


class LoopPatchBody(BaseModel):
    status: Optional[str] = None
    snooze_hours: Optional[float] = None
    prep_artifact: Optional[str] = None
    detail: Optional[str] = None
    due_at: Optional[str] = None
    priority: Optional[int] = None
    title: Optional[str] = None
    kind: Optional[str] = None
    counterparty: Optional[str] = None


class WatchCreateBody(BaseModel):
    kind: str = "deadline"
    label: str
    target: str = ""
    warn_hours: Optional[float] = None
    every_hours: Optional[float] = None
    cooldown_hours: float = 12.0


class SweepRunBody(BaseModel):
    force_brief: bool = False


class CalibrationResetBody(BaseModel):
    category: Optional[str] = None


class CheckinRunBody(BaseModel):
    slot: str = "manual"


# ── Routes ─────────────────────────────────────────────────────────────────────

@router.get("/status")
def get_status() -> Dict[str, Any]:
    st = _store()
    return st.get_status(inbox=_where(st))


@router.get("/overview")
def get_overview() -> Dict[str, Any]:
    st = _store()
    out = st.get_overview(inbox=_where(st))
    out["check"] = _check_state(st)
    # The teammate bots a check-in reads right now, so the page can name them.
    try:
        settings = (out.get("status") or {}).get("settings") or {}
        out["teammates"] = _packet().watched_bots(settings, _bot(), _checkin().bot_home())
    except Exception:
        out["teammates"] = []
    out["is_main_bot"] = _bot().strip().lower() == "default"
    return out


@router.patch("/settings")
def patch_settings(body: SettingsPatch) -> Dict[str, Any]:
    patch = body.model_dump(exclude_none=True)
    st = _store()
    was_on = st.is_enabled()
    try:
        settings = st.update_settings(patch, actor="dashboard")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    schedule_keys = {
        "enabled", "autonomy_mode", "daily_brief_enabled", "morning_checkin",
        "checkin_time", "checkin_days", "brief_hour", "midday_checkin", "midday_time",
        "evening_lookahead", "evening_time",
        "live_radar_hours", "scout_tools_enabled", "quiet_start", "quiet_end",
        # [proactivity-080] "Only on the Proactivity page" removes the jobs; a pause rewrites the gates.
        "finds_go_to", "paused_until", "cli_read_enabled",
    }
    if schedule_keys & set(patch):
        chk = _checkin()
        chk.reconcile(st, home=chk.bot_home())
    out: Dict[str, Any] = {"ok": True, "settings": settings}
    # [proactivity-080] Turning it on starts one chat scan at once (it never posts), so every way of
    # turning it on shows something before the first check-in.
    if not was_on and bool(settings.get("enabled")):
        started, _ = _start_check(st)
        out["first_scan_started"] = started
    out["status"] = st.get_status(inbox=_where(st))
    return out


@router.post("/offers/{offer_id}/respond")
def respond_offer(offer_id: str, body: OfferRespondBody) -> Dict[str, Any]:
    st = _store()
    said = bool((st.get_offer(offer_id) or {}).get("said_at"))
    unwanted = said and body.action.strip().lower() in ("dismiss", "dismissed")
    try:
        result = st.respond_to_offer(
            offer_id, body.action, snooze_hours=body.snooze_hours,
            keep_loop=said and not unwanted, loop_outcome="not_wanted" if unwanted else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="Suggestion not found.")
    if result["offer"].get("status") == "dismissed":
        try:
            _inbox_mod().withdraw(st, result["offer"], _inbox())
        except Exception:
            pass
    return {"ok": True, **result}


@router.post("/loops")
def create_loop(body: LoopCreateBody) -> Dict[str, Any]:
    try:
        loop, created = _store().add_loop(
            kind=body.kind,
            title=body.title,
            detail=body.detail,
            owner=body.owner,
            counterparty=body.counterparty,
            priority=body.priority,
            due_at=_due(body.due_at),
            source_session="dashboard",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _reopen_evening_gate()
    return {"ok": True, "created": created, "loop": loop}


@router.patch("/loops/{loop_id}")
def patch_loop(loop_id: str, body: LoopPatchBody) -> Dict[str, Any]:
    due_at = body.due_at
    if due_at is not None and due_at.strip():
        due_at = _due(due_at)
        if due_at is None:
            raise HTTPException(status_code=400, detail="That date was not understood. Try 2026-03-01, 'tomorrow' or 'by Friday'.")
    elif due_at is not None:
        due_at = ""
    try:
        updated = _store().update_loop(
            loop_id,
            status=body.status,
            snooze_hours=body.snooze_hours,
            prep_artifact=body.prep_artifact,
            detail=body.detail,
            due_at=due_at,
            priority=body.priority,
            title=body.title,
            kind=body.kind,
            counterparty=body.counterparty,
            resolved_by="user",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=404, detail="Item not found.")
    if updated.get("status") in ("resolved", "dropped"):
        _inbox_mod().settle_closed(_store(), _inbox())
    if due_at:
        _reopen_evening_gate()
    return {"ok": True, "loop": updated}


@router.post("/watches")
def create_watch(body: WatchCreateBody) -> Dict[str, Any]:
    cond: Dict[str, Any] = {}
    if body.warn_hours is not None:
        cond["warn_hours"] = body.warn_hours
    if body.every_hours is not None:
        cond["every_hours"] = body.every_hours
    if body.kind == "deadline":
        cond["at"] = _due(body.target)
        if cond["at"] is None:
            raise HTTPException(status_code=400, detail="Give the date to watch: 2026-03-01, 'tomorrow' or 'by Friday'.")
    try:
        watch = _store().add_watch(
            kind=body.kind,
            label=body.label,
            target=body.target,
            condition=cond,
            cooldown_hours=body.cooldown_hours,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _reopen_evening_gate()
    return {"ok": True, "watch": watch}


@router.delete("/watches/{watch_id}")
def remove_watch(watch_id: str) -> Dict[str, Any]:
    if not _store().delete_watch(watch_id):
        raise HTTPException(status_code=404, detail="Watch not found.")
    return {"ok": True}


_CHECKS: Dict[str, Dict[str, Any]] = {}
_CHECKS_LOCK = threading.Lock()
_CHECK_STALE_SECONDS = 15 * 60


def _check_state(store) -> Dict[str, Any]:
    with _CHECKS_LOCK:
        state = dict(_CHECKS.get(str(store.db_path)) or {})
    running = bool(state.get("running"))
    if running and time.time() - float(state.get("started") or 0) > _CHECK_STALE_SECONDS:
        running = False
    return {
        "running": running,
        "started_at": state.get("started_at"),
        "finished_at": state.get("finished_at"),
        "result": state.get("result"),
        "error": state.get("error"),
    }


def _check_state_unlocked(state: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "running": bool(state.get("running")),
        "started_at": state.get("started_at"),
        "finished_at": state.get("finished_at"),
        "result": state.get("result"),
        "error": state.get("error"),
    }


def _run_check(store, force_brief: bool, key: str, profile: str) -> None:
    pol = _policy()
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    try:
        result = _sweep().run_signal_sweep(
            store,
            llm=_optional_llm(),
            redact_fn=_optional_redact,
            force_brief=force_brief,
            trigger="manual",
            home=_checkin().bot_home(),
            profile=profile,
            inbox=_inbox(),
            door=_door(),
            send=False,   # [proactivity-080] "Update Open Items": nothing is sent
        )
        result.pop("brief", None)
    except Exception as exc:
        error = f"The check stopped: {type(exc).__name__}: {exc}"[:300]
    with _CHECKS_LOCK:
        _CHECKS[key] = {
            **(_CHECKS.get(key) or {}),
            "running": False,
            "finished_at": pol.iso_utc(),
            "result": result,
            "error": error,
        }


def _start_check(st, force_brief: bool = False) -> tuple:
    """Start one background chat scan unless one is already running: ``(started, check_state)``."""
    key = str(st.db_path)
    with _CHECKS_LOCK:
        current = _CHECKS.get(key) or {}
        if current.get("running") and time.time() - float(current.get("started") or 0) <= _CHECK_STALE_SECONDS:
            return False, _check_state_unlocked(current)
        _CHECKS[key] = {
            "running": True, "started": time.time(), "started_at": _policy().iso_utc(),
            "finished_at": None, "result": None, "error": None,
        }
    bound = _store_mod().ProactiveStore(data_dir=st.data_dir, state_db_path=st.resolve_state_db_path())
    prof = _bot()
    run_ctx = contextvars.copy_context()
    threading.Thread(
        target=run_ctx.run, args=(_run_check, bound, force_brief, key, prof),
        name="hq-proactive-check", daemon=True,
    ).start()
    return True, _check_state(st)


@router.post("/sweep")
def trigger_sweep(body: Optional[SweepRunBody] = None) -> Dict[str, Any]:
    st = _store()
    if not st.is_enabled():
        raise HTTPException(status_code=400, detail="Turn Proactivity (Beta) on before running a check.")
    force_brief = bool(body.force_brief) if body is not None else False
    started, check = _start_check(st, force_brief)
    return {"ok": True, "started": started, "check": check}


@router.get("/sweep")
def sweep_state() -> Dict[str, Any]:
    st = _store()
    return {"ok": True, "check": _check_state(st)}


@router.post("/calibration/reset")
def reset_calibration(body: Optional[CalibrationResetBody] = None) -> Dict[str, Any]:
    cat = body.category if body is not None else None
    st = _store()
    rows = st.reset_calibration(cat)
    return {"ok": True, "calibration": rows, "taste": st.list_taste(limit=40)}


# ── Check-Ins, Packet Preview, Taste & Task Deck (0.6.0) ──────────────────────

@router.put("/cards")
def announce_deck_cards() -> Dict[str, Any]:
    st = _store()
    st.set_deck_cards_enabled(True)
    return {"ok": True, "deckCards": True, "deckCardsShown": True}


@router.get("/tasks/states")
def get_task_states(limit: int = 500) -> Dict[str, Any]:
    st = _store()
    return {
        "ok": True,
        "deckCards": True,
        "deckCardsShown": st.deck_cards_enabled(),
        "states": st.get_deck_task_states(limit=limit),
    }


_CARD_ID_RE = None


def _validate_card_id(card_id: str) -> str:
    global _CARD_ID_RE
    if _CARD_ID_RE is None:
        import re as _re
        _CARD_ID_RE = _re.compile(r"^pt-[0-9a-f]{10}$")
    cid = (card_id or "").strip().lower()
    if not _CARD_ID_RE.match(cid):
        raise HTTPException(status_code=400, detail="Invalid card_id format (expected pt-<10 hex chars>).")
    return cid


@router.post("/tasks/{card_id}/start")
def start_deck_task(card_id: str) -> Dict[str, Any]:
    cid = _validate_card_id(card_id)
    try:
        task = _store().respond_deck_task(cid, "start", actor="chat_card")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "task": task}


@router.post("/tasks/{card_id}/hide")
def hide_deck_task(card_id: str) -> Dict[str, Any]:
    cid = _validate_card_id(card_id)
    try:
        task = _store().respond_deck_task(cid, "hide", actor="chat_card")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "task": task}


@router.post("/tasks/{card_id}/unhide")
def unhide_deck_task(card_id: str) -> Dict[str, Any]:
    """[proactivity-080] Undo a Hide made in the last 10 minutes (the card is back, and so is its topic)."""
    cid = _validate_card_id(card_id)
    task, undone = _store().unhide_deck_task(cid, actor="chat_card")
    if task is None:
        raise HTTPException(status_code=404, detail="Card not found.")
    if not undone:
        raise HTTPException(status_code=409, detail="That card can no longer be brought back here.")
    return {"ok": True, "task": task}


def _trigger_checkin_now(slot: str = "manual") -> Dict[str, Any]:
    st = _store()
    if not st.is_enabled():
        raise HTTPException(status_code=400, detail="Turn Proactivity (Beta) on before running a check-in.")
    pol = _policy()
    now = pol.utc_now()
    clean_slot = slot if slot in ("morning", "midday", "manual") else "manual"
    envelope = _turns().checkin_envelope(clean_slot)
    door = _door()
    chat_m = _chat_mod()
    res = door.say(
        envelope,
        key=f"checkin:{clean_slot}:{pol.iso_utc(now)}",
        state_db_path=st.resolve_state_db_path(),
        even_if_busy=True,
    )
    if not res.get("said"):
        # [proactivity-080] A manual check-in is never tried again by itself: no retry promise, no raw code.
        why = str(res.get("why") or "unavailable")
        raise HTTPException(status_code=409, detail=chat_m.manual_failure(why))
    st.log_audit(
        event_type="scout_started",
        trigger="dashboard",
        summary="Started a check-in in this bot's chat.",
        outcome="said",
        details={"delivery_id": res.get("delivery_id"), "slot": clean_slot},
    )
    return {"ok": True, "delivery_id": res.get("delivery_id"), "deck_cards": st.deck_cards_enabled(), "slot": clean_slot}


@router.post("/scout")
def trigger_scout() -> Dict[str, Any]:
    """Start an on-demand read-only check-in directly in this bot's chat."""
    return _trigger_checkin_now("manual")


@router.post("/checkin")
def trigger_checkin(body: Optional[CheckinRunBody] = None) -> Dict[str, Any]:
    """Start a check-in directly in this bot's chat."""
    slot = body.slot if body is not None else "manual"
    return _trigger_checkin_now(slot)


@router.get("/checkins")
def list_checkins(limit: int = 20) -> Dict[str, Any]:
    st = _store()
    return {"ok": True, "checkins": st.list_checkins(limit=limit)}


@router.get("/packet/preview")
def preview_packet(slot: str = "morning") -> Dict[str, Any]:
    """Preview the pre-fetched local context packet without triggering a check-in or calling a model."""
    st = _store()
    clean_slot = slot if slot in ("morning", "midday", "evening", "radar", "manual") else "morning"
    pkt = _packet().build(st, slot=clean_slot, home=_checkin().bot_home(), profile=_bot())
    text = pkt.render()
    return {
        "ok": True,
        "slot": clean_slot,
        "chars": len(text),
        "quiet": pkt.is_quiet(),
        "summary": pkt.to_summary_dict(),
        "text": text,
        "rendered": text,
    }


@router.get("/taste")
def list_taste() -> Dict[str, Any]:
    st = _store()
    return {"ok": True, "taste": st.list_taste(limit=100)}


@router.delete("/taste/{topic_key:path}")
def delete_taste(topic_key: str) -> Dict[str, Any]:
    st = _store()
    if not st.delete_taste(topic_key):
        raise HTTPException(status_code=404, detail="Topic not found.")
    return {"ok": True}
