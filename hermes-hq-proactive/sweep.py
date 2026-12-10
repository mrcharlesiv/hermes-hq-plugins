"""Hourly background check for hermes-hq-proactive (0.6.0).

One pass, in this order:
1. Sync answers from Tasks > Ideas (legacy route) and expire stale unanswered deck cards & zombies.
2. Read what is new in the person's private chats — including canonical `Bot Chat` (`hidden=1`) —
   with human-only settling and row-ID watermarks (`session_scan`).
3. Reconcile open loops against `tasks.db` on EVERY delivery route (`tasks_link.reconcile_loops`).
4. Evaluate open loops (excluding ones already on `tasks.db`) and watches for anything due,
   overdue, or gone quiet.
5. Route findings: non-urgent findings queue into `delivered_to='checkin'` (riding cleanly in the
   next Chief-of-Staff check-in packet); only time-critical items (overdue or due within 3 hours)
   become an immediate nudge within `daily_message_budget`.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

try:
    from . import (
        chat as chat_mod,
        clock,
        inbox as inbox_mod,
        packet as packet_mod,
        policy,
        prefetch as prefetch_mod,
        radar,
        session_scan,
        tasks_link,
        taste,
        turns,
        watches as watches_mod,
    )
    from .store import ProactiveStore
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
    radar = _load("hermes_hq_proactive_radar", "radar.py")
    session_scan = _load("hermes_hq_proactive_session_scan", "session_scan.py")
    ProactiveStore = _load("hermes_hq_proactive_store", "store.py").ProactiveStore
    inbox_mod = _load("hermes_hq_proactive_inbox", "inbox.py")
    chat_mod = _load("hermes_hq_proactive_chat", "chat.py")
    tasks_link = _load("hermes_hq_proactive_tasks_link", "tasks_link.py")
    taste = _load("hermes_hq_proactive_taste", "taste.py")
    turns = _load("hermes_hq_proactive_turns", "turns.py")
    watches_mod = _load("hermes_hq_proactive_watches", "watches.py")
    prefetch_mod = _load("hermes_hq_proactive_prefetch", "prefetch.py")
    packet_mod = _load("hermes_hq_proactive_packet", "packet.py")

logger = logging.getLogger("hermes-hq-proactive")

_SWEEP_LOCKS: Dict[str, threading.Lock] = {}
_SWEEP_LOCKS_GUARD = threading.Lock()

SETTLE_MINUTES = 20.0
SCAN_PASSES_IDLE = 4
SCAN_PASSES_MANUAL = 6
MAX_SIGNALS_PER_CHECK = 4
MAX_CLOSED_PER_PASS = 10
MAX_LOOPS_PER_LLM_PASS = 15
MAX_WATCHES_PER_LLM_PASS = 8
URGENT_DUE_HOURS = 3.0
PRE_EVENT_ELAPSED_HOURS = 4.0
MORNING_RETRY_WINDOW_HOURS = 3.0

_PASSIVE_WAITLIST_RE = re.compile(
    r"\b(?:wait\s*list(?:ed)?|waiting\s+list|if\s+a\s+spot\s+opens|if\s+anything\s+opens|"
    r"if\s+space\s+opens|on\s+hold\s+indefinitely|no\s+rush|someday|whenever\s+available)\b",
    re.I,
)
_FUTURE_YEAR_RE = re.compile(r"\b(20\d{2})\b")


def _is_passive_waitlist(title: str, detail: str, *, now_utc: datetime) -> bool:
    """True for indefinite/far-future waitlists that should not trigger 3-day stale nagging."""
    combined = f"{title or ''} {detail or ''}"
    if _PASSIVE_WAITLIST_RE.search(combined):
        return True
    for m in _FUTURE_YEAR_RE.finditer(combined):
        try:
            yr = int(m.group(1))
        except ValueError:
            continue
        if yr >= now_utc.year + 1 and re.search(r"\b(?:for|in|fall|spring|summer|winter)\s+" + m.group(1), combined, re.I):
            return True
    return False


def ensure_strict_schema(schema: Any) -> Any:
    """Recursively enforce ``additionalProperties: False`` on every JSON-schema object node.

    Required by Anthropic native structured outputs (`output_config.format.schema`) and
    strict OpenAI JSON schemas.
    """
    if isinstance(schema, list):
        return [ensure_strict_schema(item) for item in schema]
    if not isinstance(schema, Mapping):
        return schema
    out: Dict[str, Any] = {}
    for k, v in schema.items():
        if k == "properties" and isinstance(v, Mapping):
            out[k] = {pk: ensure_strict_schema(pv) for pk, pv in v.items()}
        elif k in ("items", "additionalProperties") and isinstance(v, (Mapping, list)):
            out[k] = ensure_strict_schema(v)
        elif k in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
            out[k] = [ensure_strict_schema(item) for item in v]
        else:
            out[k] = v
    if out.get("type") == "object" and "additionalProperties" not in out:
        out["additionalProperties"] = False
    return out


def _is_schema_rejection_error(exc: Exception) -> bool:
    msg = str(exc or "").lower()
    return any(
        tok in msg
        for tok in (
            "additionalproperties",
            "output_config",
            "json_schema",
            "response_format",
            "schema",
            "status 400",
            "invalid_request_error",
        )
    )


def _complete_structured_resilient(
    llm: Any,
    *,
    instructions: str,
    input_blocks: List[Dict[str, Any]],
    json_schema: Dict[str, Any],
    max_tokens: int,
    timeout: float,
    purpose: str,
    task: str = "proactive_sweep",
) -> Any:
    strict_schema = ensure_strict_schema(json_schema)
    try:
        return llm.complete_structured(
            instructions=instructions,
            input=input_blocks,
            json_schema=strict_schema,
            json_mode=True,
            max_tokens=max_tokens,
            timeout=timeout,
            purpose=purpose,
            task=task,
        )
    except Exception as exc:
        if not _is_schema_rejection_error(exc):
            raise
        logger.warning("proactive %s: strict schema rejected (%s); retrying with json_mode fallback", purpose, exc)
        return llm.complete_structured(
            instructions=instructions,
            input=input_blocks,
            json_schema=None,
            json_mode=True,
            max_tokens=max_tokens,
            timeout=timeout,
            purpose=purpose,
            task=task,
        )


def _lock_for(store: ProactiveStore) -> threading.Lock:
    key = str(store.db_path.resolve(strict=False))
    with _SWEEP_LOCKS_GUARD:
        return _SWEEP_LOCKS.setdefault(key, threading.Lock())


@dataclass(frozen=True)
class DetectedSignal:
    kind: str  # overdue_loop | due_soon_loop | stale_waiting | watch_tripped
    category: str
    tier: int
    confidence: float
    title: str
    summary: str
    why: str
    suggested_action: str
    loop_id: Optional[str] = None
    watch_id: Optional[str] = None
    draft_seed: str = ""
    urgent: bool = False


def _local_day(iso: Optional[str]) -> str:
    moment = policy.parse_iso(iso)
    if moment is None:
        return ""
    local = clock.to_local(moment)
    return f"{local.strftime('%b')} {local.day}"


def _local_when(iso: Optional[str]) -> str:
    parsed = policy.parse_iso(iso)
    if parsed is None:
        return ""
    local = clock.to_local(parsed)
    hour = local.hour % 12 or 12
    return f"{local.strftime('%a %b')} {local.day}, {hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def _evaluate_watch(watch: Mapping[str, Any], store: ProactiveStore, now_utc: datetime) -> Optional[tuple[DetectedSignal, str]]:
    last_trig = policy.parse_iso(watch.get("last_triggered_at"))
    cooldown_h = float(watch.get("cooldown_hours") or 12.0)
    if last_trig is not None and (now_utc - last_trig) < timedelta(hours=cooldown_h):
        return None

    kind = str(watch.get("kind") or "")
    label = str(watch.get("label") or "Watch")
    target = str(watch.get("target") or "").strip()
    cond = watch.get("condition") or {}

    if kind == "deadline":
        due = policy.parse_iso(str(cond.get("at") or target))
        if due is None:
            return None
        warn_h = float(cond.get("warn_hours") or 24.0)
        hours_left = (due - now_utc).total_seconds() / 3600.0
        if hours_left <= warn_h:
            urgency = "past its date" if hours_left <= 0 else f"due in {max(1, int(round(hours_left)))} h"
            return (
                DetectedSignal(
                    kind="watch_tripped",
                    category="pre_event",
                    tier=2 if hours_left <= 4 else 1,
                    confidence=0.86,
                    title=f"Coming up: {label}",
                    summary=f"'{label}' is {urgency}.",
                    why="A date you asked to be watched is close.",
                    suggested_action="Check where it stands and decide the next step.",
                    watch_id=str(watch["id"]),
                    urgent=(hours_left <= URGENT_DUE_HOURS),
                ),
                f"tripped:{urgency}",
            )
    elif kind == "file_change" and target:
        try:
            p = Path(target).expanduser()
            if p.exists():
                st = p.stat()
                sig = f"{int(st.st_mtime)}:{st.st_size}"
            else:
                sig = "missing"
        except OSError:
            return None
        prev = str(watch.get("last_state") or "")
        if not prev:
            store.update_watch_state(str(watch["id"]), last_state=sig, triggered=False)
            return None
        if sig != prev:
            return (
                DetectedSignal(
                    kind="watch_tripped",
                    category="next_step",
                    tier=1,
                    confidence=0.80,
                    title=f"File changed: {label}",
                    summary=f"'{p.name}' changed on disk.",
                    why="A file you asked to be watched was changed.",
                    suggested_action="Look at the file and sum up what changed.",
                    watch_id=str(watch["id"]),
                    urgent=False,
                ),
                sig,
            )
    elif kind == "custom_timer":
        every_h = max(1.0, float(cond.get("every_hours") or cooldown_h))
        ref = last_trig or policy.parse_iso(watch.get("created_at"))
        if ref is not None and (now_utc - ref) >= timedelta(hours=every_h):
            return (
                DetectedSignal(
                    kind="watch_tripped",
                    category="next_step",
                    tier=1,
                    confidence=0.72,
                    title=f"Check in: {label}",
                    summary=f"It is time to look at '{label}' again.",
                    why=f"You asked for a look every {int(every_h)} h.",
                    suggested_action=str(cond.get("prompt") or "Take a quick look and report."),
                    watch_id=str(watch["id"]),
                    urgent=False,
                ),
                policy.iso_utc(now_utc),
            )
    return None


def evaluate_signals(
    store: ProactiveStore,
    *,
    now_utc: Optional[datetime] = None,
    now_local: Optional[datetime] = None,
    force_brief: bool = False,
) -> Dict[str, Any]:
    """Find what is due, overdue or gone quiet among loops (excluding task-matched ones) and watches."""
    now_utc = now_utc or policy.utc_now()
    now_local = now_local or clock.to_local(now_utc)
    settings = store.get_settings()

    woke_loops = store.wake_due_snoozed_loops(now=now_utc)
    offer_maint = store.expire_and_wake_offers(now=now_utc)

    signals: List[DetectedSignal] = []
    watch_updates: List[tuple[str, str]] = []
    stale_days = max(1, int(settings.get("stale_waiting_days", 3)))
    open_loops = store.list_loops(status="open", limit=120)

    for lp in open_loops:
        # Skip loops already tracked on the shared Tasks list.
        if lp.get("tasks_match_id"):
            continue
        due = policy.parse_iso(lp.get("due_at"))
        check_after = policy.parse_iso(lp.get("check_after"))
        updated = policy.parse_iso(lp.get("updated_at")) or policy.parse_iso(lp.get("created_at"))
        bots = lp.get("owner") == "bot"
        seed = lp.get("detail") or lp["title"]
        if due is not None:
            hours_left = (due - now_utc).total_seconds() / 3600.0
            if lp["kind"] == "pre_event" and hours_left <= 0:
                # A pre-event item whose event already passed should not nag as "overdue".
                # Auto-close once safely elapsed; stay quiet while the event is still underway.
                if hours_left <= -PRE_EVENT_ELAPSED_HOURS:
                    store.update_loop(lp["id"], status="resolved", resolved_by="elapsed")
                    store.log_audit(
                        event_type="loop_closed_by_scan",
                        category="pre_event",
                        trigger="proactivity",
                        summary=f"Closed past event prep: {lp['title']}",
                        outcome="resolved",
                        details={"loop_id": lp["id"], "resolved_by": "elapsed"},
                    )
                continue
            if hours_left <= 0:
                signals.append(
                    DetectedSignal(
                        kind="overdue_loop",
                        category="pre_event" if lp["kind"] == "pre_event" else "follow_up",
                        tier=2 if int(lp.get("priority", 2)) == 1 else 1,
                        confidence=0.88,
                        title=f"Past its date: {lp['title']}",
                        summary=(
                            f"The bot said it would do this by {_local_day(lp['due_at'])} and has not come back to it."
                            if bots
                            else f"This was meant for {_local_day(lp['due_at'])} and is still open."
                        ),
                        why="An open item passed its date.",
                        suggested_action="Have the bot do it now." if bots else "Do it, move the date, or mark it done.",
                        loop_id=lp["id"],
                        draft_seed=seed,
                        urgent=True,
                    )
                )
                continue
            if hours_left <= 24:
                signals.append(
                    DetectedSignal(
                        kind="due_soon_loop",
                        category="pre_event" if lp["kind"] == "pre_event" else "prepared_draft",
                        tier=1,
                        confidence=0.82,
                        title=f"Due soon: {lp['title']}",
                        summary=f"Due {_local_when(lp['due_at'])}.",
                        why="An open item is due within a day.",
                        suggested_action="Have the bot get it ready." if bots else "Get it ready before then.",
                        loop_id=lp["id"],
                        draft_seed=seed,
                        urgent=(hours_left <= URGENT_DUE_HOURS),
                    )
                )
                continue

        if lp["kind"] in ("waiting_on", "follow_up") and updated is not None:
            if check_after is not None and check_after > now_utc:
                continue
            age_days = (now_utc - updated).total_seconds() / 86400.0
            required_days = 30.0 if _is_passive_waitlist(lp.get("title", ""), lp.get("detail", ""), now_utc=now_utc) else float(stale_days)
            if age_days >= required_days:
                who = f" with {lp['counterparty']}" if lp.get("counterparty") else ""
                signals.append(
                    DetectedSignal(
                        kind="stale_waiting",
                        category="follow_up",
                        tier=1,
                        confidence=0.78,
                        title=f"Gone quiet{who}: {lp['title']}",
                        summary=(
                            f"The bot said it would do this {int(age_days)} day(s) ago and has not come back to it."
                            if bots
                            else f"Nothing has moved on this for {int(age_days)} day(s)."
                        ),
                        why=f"Open for more than {int(required_days)} days with no news.",
                        suggested_action="Have the bot do it now." if bots else "Send a short nudge, or drop it.",
                        loop_id=lp["id"],
                        draft_seed=f"Quick follow-up regarding: {lp['title']}. {lp.get('detail') or ''}".strip(),
                        urgent=False,
                    )
                )

    for watch in store.list_watches(active_only=True):
        res = _evaluate_watch(watch, store, now_utc)
        if res is not None:
            sig, new_state = res
            signals.append(sig)
            watch_updates.append((str(watch["id"]), new_state))

    return {
        "signals": signals,
        "watch_updates": watch_updates,
        "brief_date": now_local.strftime("%Y-%m-%d"),
        "woke_loops": woke_loops,
        "woke_offers": offer_maint["woken"],
        "expired_offers": offer_maint["expired"],
    }


def _usage(res: Any) -> tuple[int, Optional[float]]:
    usage = getattr(res, "usage", None)
    return int(getattr(usage, "total_tokens", 0) or 0), getattr(usage, "cost_usd", None)


_DRAFT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "draft": {"type": "string"},
        "checklist": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["draft"],
}


def _draft_with_llm(
    llm: Any,
    signal: DetectedSignal,
    *,
    focus_note: str = "",
    redact_fn: Optional[Callable[[str], str]] = None,
) -> tuple[str, int, Optional[float]]:
    seed = signal.draft_seed or signal.summary
    if redact_fn is not None:
        seed = redact_fn(seed)
    instructions = (
        "You are preparing a short draft for the user to review. Return strict JSON with keys `draft` "
        "(string, max 120 words, ready to copy and edit) and `checklist` (array of up to 3 short strings). "
        "Never say anything was already sent or done."
    )
    if focus_note:
        instructions += f" What the user wants a heads-up about: {focus_note[:180]}"

    res = _complete_structured_resilient(
        llm,
        instructions=instructions,
        input_blocks=[{"type": "text", "text": f"Item: {signal.title}\nContext: {seed}"}],
        json_schema=_DRAFT_SCHEMA,
        max_tokens=320,
        timeout=25.0,
        purpose="proactive_sweep_draft",
        task="proactive_sweep",
    )
    tokens, cost = _usage(res)
    parsed = getattr(res, "parsed", None)
    if isinstance(parsed, dict) and parsed.get("draft"):
        draft = str(parsed["draft"]).strip()
        bullets = parsed.get("checklist") if isinstance(parsed.get("checklist"), list) else []
        if bullets:
            bullet_lines = "\n".join(f"- {str(b).strip()}" for b in bullets[:3] if str(b).strip())
            if bullet_lines:
                draft = f"{draft}\n\nChecklist:\n{bullet_lines}"
        return draft[:2000], tokens, cost
    return str(getattr(res, "text", "") or "").strip()[:2000], tokens, cost


def _build_deterministic_draft(signal: DetectedSignal) -> str:
    if signal.kind == "stale_waiting":
        return (
            f"Draft follow-up:\n"
            f"Hi, just checking in on \"{signal.title.split(':', 1)[-1].strip()}\". "
            f"Let me know if you need anything from my side to keep this moving."
        )
    return ""


# ── The brief ──────────────────────────────────────────────────────────────────

_KIND_WORDS = {
    "commitment": "you said you would",
    "waiting_on": "waiting on someone",
    "follow_up": "to follow up",
    "pre_event": "to get ready for",
}


def refresh_brief(store: ProactiveStore, *, now_local: Optional[datetime] = None) -> tuple[Dict[str, Any], bool]:
    now_local = now_local or clock.to_local()
    brief_date = now_local.strftime("%Y-%m-%d")
    pending = [
        of for of in store.list_offers(status="pending", limit=15)
        if of.get("delivered_to") not in ("", "deck")
    ]
    covered = store.loop_ids_with_live_offer()
    open_loops = [
        lp for lp in store.list_loops(status="open", limit=40)
        if lp["id"] not in covered and not lp.get("tasks_match_id")
    ]

    highlights: List[Dict[str, Any]] = []
    for of in pending[:5]:
        highlights.append({
            "kind": "offer",
            "id": of["id"],
            "title": of["title"],
            "note": of["summary"][:160],
            "tier": of["tier"],
            "where": of.get("delivered_to") or "page",
        })
    for lp in open_loops[:5]:
        note = "the bot said it would" if lp.get("owner") == "bot" else _KIND_WORDS.get(lp["kind"], "open")
        if lp.get("due_at"):
            note += f", due {_local_day(lp['due_at'])}"
        highlights.append({"kind": "loop", "id": lp["id"], "title": lp["title"], "note": note, "tier": 0, "where": "page"})

    if not highlights:
        summary = "Nothing is waiting on you today."
    else:
        bits = []
        if pending:
            bits.append(f"{len(pending)} suggestion{'s' if len(pending) != 1 else ''} waiting")
        if open_loops:
            bits.append(f"{len(open_loops)} open item{'s' if len(open_loops) != 1 else ''}")
        summary = f"{' and '.join(bits)}. First is “{highlights[0]['title']}”."
        summary = summary[0].upper() + summary[1:]

    existing = store.get_brief_for_date(brief_date)
    if existing is not None and existing.get("summary") == summary and existing.get("highlights") == highlights:
        return existing, False
    brief = store.save_brief(
        brief_date=brief_date,
        summary=summary,
        highlights=highlights,
        loop_ids=[lp["id"] for lp in open_loops[:10]],
        offer_ids=[of["id"] for of in pending[:10]],
        generated_by="deterministic",
    )
    return brief, True


# ── Reading the chats ──────────────────────────────────────────────────────────

_SCAN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "open_loops": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {"type": "string", "enum": ["waiting_on", "follow_up", "pre_event", "commitment"]},
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                    "counterparty": {"type": "string"},
                    "due_at": {"type": "string"},
                    "owner": {"type": "string", "enum": ["user", "bot", "external"]},
                },
                "required": ["kind", "title"],
            },
        },
        "resolved_loop_ids": {"type": "array", "items": {"type": "string"}},
        "offers": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["follow_up", "pre_event", "prepared_draft", "next_step", "stale_check"],
                    },
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "why": {"type": "string"},
                    "suggested_action": {"type": "string"},
                    "urgent": {"type": "boolean"},
                    "about_loop": {"type": "string"},
                },
                "required": ["category", "title", "summary"],
            },
        },
        "watches": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "kind": {"type": "string", "enum": ["flight", "event_logistics", "shipment", "reply_watch"]},
                    "label": {"type": "string"},
                    "event_at": {"type": "string"},
                    "origin": {"type": "string"},
                    "destination": {"type": "string"},
                    "location": {"type": "string"},
                    "carrier": {"type": "string"},
                },
                "required": ["kind", "label"],
            },
        },
    },
    "required": ["open_loops", "resolved_loop_ids", "offers"],
}


def _extract_from_chats_with_llm(
    llm: Any,
    digest_text: str,
    *,
    open_loops: List[Mapping[str, Any]],
    focus_note: str = "",
    skip_note: str = "",
    hidden_topics: Sequence[str] = (),
    redact_fn: Optional[Callable[[str], str]] = None,
    source_kind: str = "chats",
    now_local: Optional[datetime] = None,
) -> tuple[Dict[str, Any], int, Optional[float]]:
    listed = "\n".join(f"- {lp['id']}: ({lp['kind']}) {lp['title']}" for lp in open_loops[:60]) or "(none)"
    section_hdr = {
        "inbox_and_calendar": "INBOX & CALENDAR SNAPSHOT",
        "teammate_bots": "NEW TEAMMATE BOT CHATS & REPORTS",
    }.get(source_kind, "NEW CHAT TEXT")
    payload = f"ALREADY OPEN:\n{listed}\n\n{section_hdr}:\n{digest_text}"
    if redact_fn is not None:
        payload = redact_fn(payload)

    source_intro = {
        "inbox_and_calendar": (
            "You review upcoming calendar events plus unreplied and recent inbox email headers, alongside the list "
            "of items already tracked as open. Extract ALL real actionable open items — especially: "
            "(1) replies or decisions the user owes someone (`follow_up` or `commitment`, set `counterparty`), "
            "(2) invoices, bills, renewals, forms, approvals, or deadlines (`commitment`, set ISO `due_at` if dated), "
            "(3) things the user is waiting on from someone else (`waiting_on`, set `counterparty`), "
            "(4) upcoming flights, appointments, meetings, or travel needing prep (`pre_event`, set ISO `due_at`). "
            "Ignore newsletters, marketing promos, bulk notifications, and routine automated receipts with no action required. "
        ),
        "teammate_bots": (
            "You review new chats and unacknowledged scheduled reports from the user's teammate bots (such as inbox, "
            "finance, home, or project bots), alongside the list of items already tracked as open. Extract ALL genuine "
            "unresolved open items surfaced by those chats or reports — replies owed, invoices/renewals, waiting-on "
            "threads, decisions, pre-event prep, and unfinished promises (include the @bot name in `detail`). "
        ),
    }.get(
        source_kind,
        (
            "You review new 1:1 chat text between a user and their assistant, plus the list of things already tracked "
            "as open. Extract ALL genuine unresolved items — don't be overly timid: capture replies/decisions the user "
            "owes someone, things the user is waiting on (`waiting_on`, set `counterparty`), bills/invoices/renewals/"
            "approvals/deadlines (`commitment`, set ISO `due_at` if dated), upcoming meetings/travel/appointments "
            "needing prep (`pre_event`), and promises the assistant made (`owner: 'bot'`). "
        ),
    )

    # [proactivity-080] Tell the model the person's clock, so "tomorrow 5 pm" lands on the right day
    # and hour; times come back with that offset (a time without one is read as this clock too).
    local_now = now_local or clock.to_local(policy.utc_now())
    now_line = (
        f"Now: {local_now.isoformat(timespec='minutes')} ({clock.zone_name()}). Give every `due_at` and "
        f"`event_at` as ISO 8601 with that offset ({local_now.strftime('%z')[:3]}:{local_now.strftime('%z')[3:]}). "
    )
    instructions = (
        f"{now_line}"
        f"{source_intro}"
        "Return four lists: `open_loops`, `resolved_loop_ids`, `offers`, and `watches`. "
        "`open_loops`: every genuine unresolved item NOT on ALREADY OPEN (leave out completed work or casual chat). "
        "`resolved_loop_ids`: ids from ALREADY OPEN that this text clearly shows are done or no longer wanted. "
        "`watches`: upcoming flights (`flight`), early/offsite/weather-sensitive events (`event_logistics`), "
        "expected package deliveries (`shipment`), or time-bounded replies (`reply_watch`) with ISO `event_at`. "
        "`offers`: normally EMPTY; open items go in `open_loops` and scheduled check-ins surface them. "
        "Add an offer (at most 2, with `urgent: true`) ONLY for something that cannot wait for the next check-in "
        "because it matters within a few hours today. "
        "Set `about_loop` to the id from ALREADY OPEN or exact title of one of your `open_loops`. "
        "Never propose sending, paying, booking, posting or deleting without the user's OK."
    )
    if hidden_topics:
        instructions += " Skip topics the user recently hid: " + "; ".join(hidden_topics[:6]) + "."
    if focus_note:
        instructions += f" HIGH PRIORITY — the user specifically wants to catch: {focus_note[:240]}"
    if skip_note:
        instructions += f" The user does NOT want anything about: {skip_note[:200]}"

    res = _complete_structured_resilient(
        llm,
        instructions=instructions,
        input_blocks=[{"type": "text", "text": payload}],
        json_schema=_SCAN_SCHEMA,
        max_tokens=1600,
        timeout=35.0,
        purpose="proactive_chat_scan" if source_kind == "chats" else f"proactive_{source_kind}_scan",
        task="proactive_sweep",
    )
    tokens, cost = _usage(res)
    parsed = getattr(res, "parsed", None)
    if not isinstance(parsed, dict):
        raw_text = str(getattr(res, "text", "") or "").strip()
        if raw_text:
            try:
                maybe = json.loads(raw_text)
                if isinstance(maybe, dict):
                    parsed = maybe
            except ValueError:
                pass
    if not isinstance(parsed, dict):
        raise ValueError("the model's answer was not the JSON asked for")

    def rows(key: str, cap: int) -> list:
        value = parsed.get(key)
        return value[:cap] if isinstance(value, list) else []

    return {
        "open_loops": rows("open_loops", MAX_LOOPS_PER_LLM_PASS),
        "resolved_loop_ids": rows("resolved_loop_ids", MAX_CLOSED_PER_PASS),
        "offers": rows("offers", 2),
        "watches": rows("watches", MAX_WATCHES_PER_LLM_PASS),
    }, tokens, cost


def _new_scan_result() -> Dict[str, Any]:
    return {
        "sessions_scanned": 0,
        "messages_scanned": 0,
        "bots_scanned": 0,
        "inbox_calendar_scanned": False,
        "loops_captured": 0,
        "loops_closed": 0,
        "offers_created": [],
        "suppressed": 0,
        "echoes_skipped": 0,
        "tokens_used": 0,
        "cost_usd": None,
        "waiting": 0,
        "more": False,
        "held": "",
        "error": "",
    }


def _capture(store: ProactiveStore, item: Any, turn: Any) -> bool:
    said_at = datetime.fromtimestamp(turn.timestamp, tz=timezone.utc) if turn.timestamp > 0 else None
    _, created = store.add_loop(
        kind=item.kind,
        title=item.title,
        detail=item.detail,
        owner=item.owner,
        counterparty=item.counterparty,
        priority=item.priority,
        due_at=item.due_at,
        source_session=turn.session_id,
        said_at=said_at,
    )
    return created


def _scan_recent_chats(
    store: ProactiveStore,
    *,
    settings: Mapping[str, Any],
    state_db_path: Optional[Path],
    llm_wanted: bool,
    use_llm: bool,
    llm: Any,
    redact_fn: Optional[Callable[[str], str]],
    trigger: str,
    now_utc: datetime,
    now_local: datetime,
    inbox: Any,
    door: Any = None,
) -> Dict[str, Any]:
    out = _new_scan_result()
    if not settings.get("scan_recent_chats", True):
        return out
    db_path = state_db_path if state_db_path is not None else store.resolve_state_db_path()
    if db_path is None:
        return out
    if llm_wanted and not use_llm:
        out["held"] = "quiet_hours"
        return out

    manual = trigger == "manual"
    radar_on = bool(settings.get("loop_radar_enabled", True))
    hidden_topics = taste.digest(store, now=now_utc).hidden

    for _ in range(SCAN_PASSES_MANUAL if manual else SCAN_PASSES_IDLE):
        bundle = session_scan.read_recent_chats(
            db_path,
            lookback_hours=int(settings.get("scan_lookback_hours", 72)),
            marks=store.get_scan_marks(),
            id_marks=store.get_scan_id_marks(),
            now_utc=now_utc,
            settle_minutes=0.0 if manual else SETTLE_MINUTES,
        )
        out["waiting"] = bundle.waiting
        out["more"] = bundle.more
        if not bundle.marks and not bundle.id_marks:
            break
        out["sessions_scanned"] += bundle.sessions_scanned
        out["messages_scanned"] += bundle.messages_scanned

        if use_llm and bundle.digest_text:
            open_loops = store.list_loops(status="open", limit=60)
            try:
                extracted, tok, cost = _extract_from_chats_with_llm(
                    llm,
                    bundle.digest_text,
                    open_loops=open_loops,
                    focus_note=str(settings.get("focus_note") or ""),
                    skip_note=str(settings.get("skip_note") or ""),
                    hidden_topics=hidden_topics,
                    redact_fn=redact_fn,
                    source_kind="chats",
                    now_local=now_local,
                )
            except Exception as exc:
                err_msg = policy.mask_secrets(f"{type(exc).__name__}: {exc}")[:240]
                logger.warning("proactive chat scan: model call failed, will read again: %s", err_msg)
                out["held"] = "model_failed"
                out["error"] = err_msg
                out["more"] = True
                break
            out["tokens_used"] += tok
            if cost is not None:
                out["cost_usd"] = float(out["cost_usd"] or 0.0) + float(cost)
            _apply_scan_answer(
                store, extracted, open_loops, out, radar_on=radar_on, trigger=trigger,
                now_utc=now_utc, now_local=now_local, inbox=inbox, door=door,
                source_session="chat_scan",
            )
        elif radar_on and not use_llm:
            # Zero-cost deterministic fallback only when model scanning is turned off.
            det_watches = []
            for turn in bundle.turns:
                turn_dt = datetime.fromtimestamp(turn.timestamp, tz=timezone.utc) if turn.timestamp > 0 else now_utc
                found = (
                    radar.extract_loops_from_text(turn.content, now=turn_dt, max_items=2)
                    if turn.role == "user"
                    else radar.extract_bot_promises(turn.content, now=turn_dt, max_items=1)
                )
                for item in found:
                    if _capture(store, item, turn):
                        out["loops_captured"] += 1
                if turn.role == "user":
                    det_watches.extend(
                        watches_mod.extract_from_text(
                            turn.content,
                            now_utc=turn_dt,
                            source="chat_scan",
                            checkin_time=str(settings.get("checkin_time") or "08:00"),
                        )
                    )
            if det_watches:
                watches_mod.sync_auto_watches(store, det_watches, now_utc=now_utc)

        store.save_scan_marks(bundle.marks, id_marks=bundle.id_marks, now=now_utc)
        store.set_meta("last_chat_scan_at", policy.iso_utc(now_utc))
        if not bundle.more:
            break
    return out


def _scan_teammate_bots(
    store: ProactiveStore,
    out: Dict[str, Any],
    *,
    settings: Mapping[str, Any],
    home: Optional[Path],
    profile: str,
    llm_wanted: bool,
    use_llm: bool,
    llm: Any,
    redact_fn: Optional[Callable[[str], str]],
    trigger: str,
    now_utc: datetime,
    now_local: datetime,
    inbox: Any,
    door: Any = None,
) -> None:
    """Scan watched teammate bots' 1:1 chats and unacknowledged scheduled reports for Open Items."""
    if home is None or not settings.get("scan_recent_chats", True):
        return
    if llm_wanted and not use_llm:
        return
    bots = packet_mod.watched_bots(settings, profile, home)
    if not bots:
        return

    manual = trigger == "manual"
    radar_on = bool(settings.get("loop_radar_enabled", True))
    lookback_h = int(settings.get("scan_lookback_hours", 72))
    hidden_topics = taste.digest(store, now=now_utc).hidden
    all_ts_marks = store.get_scan_marks()
    all_id_marks = store.get_scan_id_marks()

    # Collect unread chat digests + unacknowledged scheduled reports across watched teammate bots,
    # batching them into bounded chunks (<= 13,000 chars) so scanning 6 bots costs 1-2 LLM calls total.
    chunks: List[Dict[str, Any]] = []
    cur_sections: List[str] = []
    cur_len = 0
    cur_ts_marks: Dict[str, float] = {}
    cur_id_marks: Dict[str, int] = {}
    cur_report_marks: Dict[str, float] = {}
    cur_turns: List[Any] = []
    cur_bots: set[str] = set()
    cur_sessions = 0
    cur_messages = 0

    def _flush_chunk() -> None:
        nonlocal cur_sections, cur_len, cur_ts_marks, cur_id_marks, cur_report_marks, cur_turns, cur_bots, cur_sessions, cur_messages
        if not (cur_sections or cur_ts_marks or cur_id_marks or cur_report_marks):
            return
        chunks.append({
            "digest": "\n\n".join(cur_sections),
            "ts_marks": dict(cur_ts_marks),
            "id_marks": dict(cur_id_marks),
            "report_marks": dict(cur_report_marks),
            "turns": list(cur_turns),
            "bots": set(cur_bots),
            "sessions": cur_sessions,
            "messages": cur_messages,
        })
        cur_sections = []
        cur_len = 0
        cur_ts_marks = {}
        cur_id_marks = {}
        cur_report_marks = {}
        cur_turns = []
        cur_bots = set()
        cur_sessions = 0
        cur_messages = 0

    for bot in bots[:6]:
        bot_db = Path(home) / "profiles" / bot / "state.db"
        if not bot_db.is_file():
            continue
        prefix = f"bot:{bot}:"
        bot_ts = {k[len(prefix):]: v for k, v in all_ts_marks.items() if k.startswith(prefix)}
        bot_id = {k[len(prefix):]: v for k, v in all_id_marks.items() if k.startswith(prefix)}
        bundle = session_scan.read_recent_chats(
            bot_db,
            lookback_hours=lookback_h,
            marks=bot_ts,
            id_marks=bot_id,
            now_utc=now_utc,
            settle_minutes=0.0 if manual else SETTLE_MINUTES,
            max_sessions=6,
            max_turns_per_session=40,
            max_total_messages=80,
            max_digest_chars=5500,
            bot_label=bot,
        )
        out["waiting"] += bundle.waiting
        if bundle.more:
            out["more"] = True

        # Also read unacknowledged scheduled job reports from this teammate bot (e.g. @inbox, @finance, @home).
        rep_key = f"bot_report_ts:{bot}"
        try:
            last_rep_ts = float(store.get_meta(rep_key) or 0.0)
        except ValueError:
            last_rep_ts = 0.0
        min_rep_ts = max(last_rep_ts, (now_utc - timedelta(hours=min(lookback_h, 72))).timestamp())
        reports = [
            r for r in session_scan.read_unanswered_reports(
                bot_db, since_ts=min_rep_ts, limit=4, max_chars=360
            )
            if r.timestamp > last_rep_ts
        ]

        bot_parts: List[str] = []
        if bundle.digest_text:
            bot_parts.append(bundle.digest_text)
        if reports:
            rep_lines = [f"--- Teammate @{bot} scheduled job reports (unacknowledged) ---"]
            for rep in reports:
                job_lbl = f"[{rep.job}] " if rep.job else ""
                rep_lines.append(f"- {job_lbl}{rep.text}")
            bot_parts.append("\n".join(rep_lines))

        block = "\n\n".join(bot_parts)
        if block and cur_sections and (cur_len + len(block) > 13_000):
            _flush_chunk()
        if block:
            cur_sections.append(block)
            cur_len += len(block) + 2
            cur_bots.add(bot)
        for sid, ts_val in bundle.marks.items():
            cur_ts_marks[f"{prefix}{sid}"] = ts_val
        for sid, id_val in bundle.id_marks.items():
            cur_id_marks[f"{prefix}{sid}"] = id_val
        if reports:
            cur_report_marks[rep_key] = max(r.timestamp for r in reports)
        cur_turns.extend(bundle.turns)
        cur_sessions += bundle.sessions_scanned
        cur_messages += bundle.messages_scanned

    _flush_chunk()

    bots_seen: set[str] = set()
    for chunk in chunks[:2]:
        if use_llm and chunk["digest"]:
            open_loops = store.list_loops(status="open", limit=60)
            try:
                extracted, tok, cost = _extract_from_chats_with_llm(
                    llm,
                    chunk["digest"],
                    open_loops=open_loops,
                    focus_note=str(settings.get("focus_note") or ""),
                    skip_note=str(settings.get("skip_note") or ""),
                    hidden_topics=hidden_topics,
                    redact_fn=redact_fn,
                    source_kind="teammate_bots",
                    now_local=now_local,
                )
            except Exception as exc:
                err_msg = policy.mask_secrets(f"{type(exc).__name__}: {exc}")[:240]
                logger.warning("proactive teammate scan: model call failed, will retry: %s", err_msg)
                out["more"] = True
                if not out["error"]:
                    out["error"] = err_msg
                break
            out["tokens_used"] += tok
            if cost is not None:
                out["cost_usd"] = float(out["cost_usd"] or 0.0) + float(cost)
            _apply_scan_answer(
                store, extracted, open_loops, out, radar_on=radar_on, trigger=trigger,
                now_utc=now_utc, now_local=now_local, inbox=inbox, door=door,
                source_session="teammate_scan",
            )
        elif radar_on and not use_llm:
            det_watches = []
            for turn in chunk["turns"]:
                turn_dt = datetime.fromtimestamp(turn.timestamp, tz=timezone.utc) if turn.timestamp > 0 else now_utc
                found = (
                    radar.extract_loops_from_text(turn.content, now=turn_dt, max_items=2)
                    if turn.role == "user"
                    else radar.extract_bot_promises(turn.content, now=turn_dt, max_items=1)
                )
                for item in found:
                    if _capture(store, item, turn):
                        out["loops_captured"] += 1
                if turn.role == "user":
                    det_watches.extend(
                        watches_mod.extract_from_text(
                            turn.content,
                            now_utc=turn_dt,
                            source="teammate_scan",
                            checkin_time=str(settings.get("checkin_time") or "08:00"),
                        )
                    )
            if det_watches:
                watches_mod.sync_auto_watches(store, det_watches, now_utc=now_utc)

        if chunk["ts_marks"] or chunk["id_marks"]:
            store.save_scan_marks(chunk["ts_marks"], id_marks=chunk["id_marks"], now=now_utc)
        for rep_k, rep_ts in chunk["report_marks"].items():
            store.set_meta(rep_k, str(rep_ts))
        out["sessions_scanned"] += chunk["sessions"]
        out["messages_scanned"] += chunk["messages"]
        bots_seen.update(chunk["bots"])

    out["bots_scanned"] = len(bots_seen)


def _scan_inbox_and_calendar(
    store: ProactiveStore,
    out: Dict[str, Any],
    *,
    settings: Mapping[str, Any],
    use_llm: bool,
    llm: Any,
    redact_fn: Optional[Callable[[str], str]],
    trigger: str,
    now_utc: datetime,
    now_local: datetime,
    quiet: bool,
    manual: bool,
    inbox: Any,
    door: Any = None,
) -> None:
    """Scan unreplied/recent emails and this week's calendar for Open Items & horizon watches.

    Content-hash gated via `prefetch.is_unchanged(..., scope='sweep_open_items')` so unchanged
    inbox/calendar snapshots cost 0 LLM calls.
    """
    if not settings.get("cli_read_enabled", False):
        return
    if quiet and not manual:
        return
    radar_on = bool(settings.get("loop_radar_enabled", True))
    if not radar_on:
        return

    try:
        pf = prefetch_mod.collect(
            settings,
            now_utc=now_utc,
            now_local=now_local,
            include_tomorrow=True,
            include_week=True,
            include_unreplied=True,
        )
    except Exception as exc:
        logger.debug("proactive inbox/calendar sweep prefetch skipped: %s", exc)
        return
    if not pf.available:
        return

    # Deterministic horizon watches (flights, early/offsite events, deliveries) always sync at 0 tokens.
    try:
        cands = watches_mod.extract_from_prefetch(
            pf,
            now_utc=now_utc,
            tz=now_local.tzinfo,
            checkin_time=str(settings.get("checkin_time") or "08:00"),
        )
        if cands:
            watches_mod.sync_auto_watches(store, cands, now_utc=now_utc)
    except Exception as exc:
        logger.debug("proactive inbox/calendar watch sync skipped: %s", exc)

    if not use_llm:
        return
    if not manual and prefetch_mod.is_unchanged(store, pf, scope="sweep_open_items"):
        return

    digest = prefetch_mod.render_for_sweep(pf, max_chars=5500)
    if not digest:
        prefetch_mod.save_fingerprint(store, pf, scope="sweep_open_items")
        return

    open_loops = store.list_loops(status="open", limit=60)
    hidden_topics = taste.digest(store, now=now_utc).hidden
    try:
        extracted, tok, cost = _extract_from_chats_with_llm(
            llm,
            digest,
            open_loops=open_loops,
            focus_note=str(settings.get("focus_note") or ""),
            skip_note=str(settings.get("skip_note") or ""),
            hidden_topics=hidden_topics,
            redact_fn=redact_fn,
            source_kind="inbox_and_calendar",
            now_local=now_local,
        )
    except Exception as exc:
        err_msg = policy.mask_secrets(f"{type(exc).__name__}: {exc}")[:240]
        logger.warning("proactive inbox/calendar scan: model call failed, will retry: %s", err_msg)
        if not out["error"]:
            out["error"] = err_msg
        return

    out["tokens_used"] += tok
    if cost is not None:
        out["cost_usd"] = float(out["cost_usd"] or 0.0) + float(cost)
    _apply_scan_answer(
        store, extracted, open_loops, out, radar_on=radar_on, trigger=trigger,
        now_utc=now_utc, now_local=now_local, inbox=inbox, door=door,
        source_session="inbox_calendar_scan",
    )
    prefetch_mod.save_fingerprint(store, pf, scope="sweep_open_items")
    out["inbox_calendar_scanned"] = True


def _apply_scan_answer(
    store: ProactiveStore,
    extracted: Mapping[str, Any],
    shown_loops: List[Mapping[str, Any]],
    out: Dict[str, Any],
    *,
    radar_on: bool,
    trigger: str,
    now_utc: datetime,
    now_local: datetime,
    inbox: Any,
    door: Any = None,
    source_session: str = "chat_scan",
) -> None:
    by_title: Dict[str, str] = {}
    shown_ids = {str(lp["id"]) for lp in shown_loops}

    if radar_on:
        for raw_lp in extracted.get("open_loops", []):
            if not isinstance(raw_lp, Mapping):
                continue
            title = str(raw_lp.get("title") or "").strip()
            if len(title) < 6:
                continue
            kind = str(raw_lp.get("kind") or "commitment").strip().lower()
            if kind not in policy.LOOP_KINDS:
                kind = "commitment"
            owner = str(raw_lp.get("owner") or "").strip().lower()
            if owner not in policy.LOOP_OWNERS:
                owner = "external" if kind == "waiting_on" else "user"
            due_raw = str(raw_lp.get("due_at") or "").strip()
            due_iso = None
            if due_raw:
                parsed_dt = policy.parse_iso(due_raw)
                due_iso = policy.iso_utc(parsed_dt) if parsed_dt else radar.resolve_relative_due(due_raw, now=now_utc)
            loop, created = store.add_loop(
                kind=kind,
                title=title,
                detail=str(raw_lp.get("detail") or "").strip(),
                owner=owner,
                counterparty=str(raw_lp.get("counterparty") or "").strip(),
                priority=1 if kind == "pre_event" else 2,
                due_at=due_iso,
                source_session=source_session,
            )
            by_title[title.lower()] = str(loop["id"])
            if created:
                out["loops_captured"] += 1

        for raw_id in extracted.get("resolved_loop_ids", []):
            loop_id = str(raw_id or "").strip()
            if loop_id not in shown_ids:
                continue
            loop = store.update_loop(loop_id, status="resolved", resolved_by="scan")
            if loop is not None:
                out["loops_closed"] += 1
                store.log_audit(
                    event_type="loop_closed_by_scan",
                    category=str(loop.get("kind") or ""),
                    trigger=f"{trigger}:chat_scan",
                    summary=f"Marked done from your chats: {loop['title']}",
                    outcome="resolved",
                    details={"loop_id": loop_id},
                )

    if radar_on and extracted.get("watches"):
        cands = watches_mod.candidates_from_llm_watches(extracted.get("watches") or [], now_utc=now_utc)
        if cands:
            watches_mod.sync_auto_watches(store, cands, now_utc=now_utc)

    for raw_of in extracted.get("offers", []):
        if not isinstance(raw_of, Mapping):
            continue
        title = str(raw_of.get("title") or "").strip()
        summary = str(raw_of.get("summary") or "").strip()
        if len(title) < 5 or len(summary) < 8:
            continue
        tkey = taste.topic_key(title)
        if taste.suppressed(store, tkey, title, now=now_utc):
            out["suppressed"] += 1
            continue
        cat = str(raw_of.get("category") or "next_step").strip().lower()
        if cat not in policy.OFFER_CATEGORIES:
            cat = "next_step"
        about = str(raw_of.get("about_loop") or "").strip()
        loop_id = about if about in shown_ids else by_title.get(about.lower())
        urgent = bool(raw_of.get("urgent", False))
        if not urgent:
            # A non-urgent find from a chat the user just had only repeats it back to them (0.6.0-beta.6).
            out["echoes_skipped"] = int(out.get("echoes_skipped", 0)) + 1
            continue
        res = store.create_offer(
            category=cat,
            title=title,
            summary=summary,
            why=str(raw_of.get("why") or "Seen in a recent chat.").strip(),
            draft_content="",
            suggested_action=str(raw_of.get("suggested_action") or "").strip(),
            tier=1,
            confidence=0.80,
            loop_id=loop_id,
            source_session="chat_scan",
            trigger=f"{trigger}:chat_scan",
            now_utc=now_utc,
            now_local=now_local,
        )
        if res.get("ok"):
            # Non-urgent chat-scan findings queue into the next Chief-of-Staff check-in instead of nagging.
            res["offer"]["shown_in"] = inbox_mod.deliver(
                store, res["offer"], inbox, door, queue_for_checkin=(not urgent)
            )
            out["offers_created"].append(res["offer"])
        elif res.get("status") == "suppressed":
            out["suppressed"] += 1


# ── The check itself ───────────────────────────────────────────────────────────

_HELD_WORDS = {
    "quiet_hours": "kept {n} for after quiet hours",
    "limit": "kept {n} for tomorrow (today's limit of extra nudges)",
    "busy": "kept {n} until you are done talking to the bot",
    "not_running": "could not reach the bot's chat, so {n} will wait",
    "no_chat": "could not reach the bot's chat, so {n} will wait",
    "refused": "could not reach the bot's chat, so {n} will wait",
    "ambiguous": "waiting to confirm delivery of {n}",
    "failed": "the bot could not answer, so {n} will be tried again",
    "unavailable": "could not reach the bot's chat, so {n} will wait",
    "shared_chat": "the bot's chat was handed to a group, so {n} stay on the page",   # [proactivity-080]
    "paused": "kept {n} until Proactivity is resumed",
}


def _maybe_retry_timed_out_morning(
    store: ProactiveStore,
    *,
    settings: Mapping[str, Any],
    door: Any,
    now_utc: datetime,
    now_local: datetime,
    quiet: bool,
) -> bool:
    """Retry today's morning check-in AT MOST ONCE if it timed out with zero tool calls."""
    if door is None or quiet:
        return False
    if str(settings.get("autonomy_mode") or "prep").lower() == "observe":
        return False
    if not bool(settings.get("morning_checkin", True)):
        return False
    # [proactivity-080] The retry posts a "Check-in" line in chat, so it waits on a pause and on
    # "Only on the Proactivity page" like every other post.
    if str(settings.get("finds_go_to") or "chat") == "page":
        return False
    paused = policy.parse_iso(str(settings.get("paused_until") or ""))
    if paused is not None and paused > now_utc:
        return False
    today = now_local.strftime("%Y-%m-%d")
    if store.get_meta("morning_retry_date") == today:
        return False
    recent = store.list_checkins(limit=8)
    today_morning = [c for c in recent if c.get("slot") == "morning" and c.get("local_date") == today]
    if not today_morning:
        return False
    # If any morning check-in succeeded or is still running today, do not retry.
    if any(c.get("outcome") in ("said", "all_clear", "silent", "running") for c in today_morning):
        return False
    latest = today_morning[0]
    if latest.get("outcome") != "timed_out" or int(latest.get("tool_calls") or 0) > 0:
        return False
    started = policy.parse_iso(latest.get("started_at"))
    if started is None or (now_utc - started) > timedelta(hours=MORNING_RETRY_WINDOW_HOURS):
        return False
    res = door.say(
        turns.checkin_envelope("morning"),
        key=f"morning-retry:{today}",
        state_db_path=store.resolve_state_db_path(),
    )
    if res.get("said"):
        store.set_meta("morning_retry_date", today)
        store.log_audit(
            event_type="checkin_retry",
            trigger="proactivity",
            summary="Retried the morning check-in after the first try did not finish.",
            outcome="retried",
            details={"failed_checkin_id": latest.get("id"), "delivery_id": res.get("delivery_id", "")},
        )
        return True
    return False


MISSED_AFTER_MINUTES = 185   # Hermes still delivers a late check-in for 180 minutes (grace_minutes)


def _note_missed_morning(
    store: ProactiveStore,
    *,
    settings: Mapping[str, Any],
    now_utc: datetime,
    now_local: datetime,
) -> Optional[Dict[str, str]]:
    """[proactivity-080] Record (once) a scheduled morning check-in that never ran, for example while
    the host was asleep past Hermes's 3-hour catch-up. The status shows it as ``missed_checkin``
    until the next morning check-in runs. Returns the record when one was written now."""
    if not settings.get("enabled") or str(settings.get("autonomy_mode") or "prep").lower() == "observe":
        return None
    if str(settings.get("finds_go_to") or "chat") == "page":
        return None
    if not bool(settings.get("morning_checkin", True)):
        return None
    today = now_local.date()
    if not clock.is_active_day(today, str(settings.get("checkin_days") or "daily")):
        return None
    hh, mm = policy.parse_hhmm(str(settings.get("checkin_time") or "08:00"), (8, 0))
    planned_local = datetime.combine(today, dt_time(hh, mm), tzinfo=now_local.tzinfo)
    planned = planned_local.astimezone(timezone.utc)
    if now_utc < planned + timedelta(minutes=MISSED_AFTER_MINUTES):
        return None
    paused = policy.parse_iso(str(settings.get("paused_until") or ""))
    if paused is not None and paused > planned:
        return None
    date_s = today.isoformat()
    try:
        prior = json.loads(store.get_meta("missed_checkin") or "null")
    except ValueError:
        prior = None
    if isinstance(prior, dict) and prior.get("date") == date_s:
        return None
    if any(c.get("slot") == "morning" and c.get("local_date") == date_s for c in store.list_checkins(limit=60)):
        return None
    since_raw = store.get_meta("morning_schedule_since")
    since = policy.parse_iso(since_raw or "")
    if since is None:
        # An install from before 0.8 does not know since when its time is set: start counting now.
        store.set_meta("morning_schedule_since", policy.iso_utc(now_utc))
        return None
    if since > planned:
        return None
    job_state = str(store.get_meta("brief_job_state") or "")
    reason = "schedule_refused" if job_state in ("degraded", "unavailable") else "host_offline"
    record = {"slot": "morning", "date": date_s, "reason": reason}
    store.set_meta("missed_checkin", json.dumps(record))
    at_words = planned_local.strftime("%I:%M %p").lstrip("0")
    store.log_audit(
        event_type="checkin_missed",
        trigger="proactivity",
        summary=(
            f"Missed the {at_words} morning check-in: Hermes refused its timer."
            if reason == "schedule_refused"
            else f"Missed the {at_words} morning check-in: Hermes was not running then."
        ),
        outcome="missed",
        details=record,
    )
    return record


def run_signal_sweep(
    store: ProactiveStore,
    *,
    llm: Any = None,
    redact_fn: Optional[Callable[[str], str]] = None,
    emit_fn: Optional[Callable[[str, dict], Any]] = None,
    force_brief: bool = False,
    trigger: str = "idle_task",
    now_utc: Optional[datetime] = None,
    now_local: Optional[datetime] = None,
    state_db_path: Optional[Path] = None,
    tasks_db_path: Optional[Path] = None,
    home: Optional[Path] = None,
    profile: str = "default",
    inbox: Any = None,
    door: Any = None,
    send: bool = True,
) -> Dict[str, Any]:
    """Run one check. No model is called when Proactivity is off, or when nothing needs one.

    [proactivity-080] ``send=False`` ("Update Open Items", and the first scan when it is turned on)
    reads and updates the open items but posts nothing: waiting nudges stay for the hourly check."""
    settings = store.get_settings()
    if not settings.get("enabled", False):
        return {"ran": False, "reason": "Proactivity (Beta) is turned off.", "created_offers": 0}
    if trigger == "idle_task" and not settings.get("idle_sweep_enabled", True):
        return {"ran": False, "reason": "Hourly checks are turned off in settings.", "created_offers": 0}

    lock = _lock_for(store)
    if not lock.acquire(blocking=False):
        return {"ran": False, "reason": "A check is already running.", "created_offers": 0}

    def emit(event: str, payload: dict) -> None:
        if emit_fn is not None:
            try:
                emit_fn(event, payload)
            except Exception:
                pass

    try:
        now_utc = now_utc or policy.utc_now()
        now_local = now_local or clock.to_local(now_utc)
        quiet = policy.is_quiet_hours(now_local, settings["quiet_start"], settings["quiet_end"])
        manual = trigger == "manual"

        llm_wanted = (
            bool(settings.get("allow_llm_in_sweep", True))
            and llm is not None
            and str(settings.get("autonomy_mode") or "prep") != "observe"
        )
        use_llm = llm_wanted and (not quiet or manual)
        on_page = inbox_mod.describe(store, inbox, door)["goes_to"] == "page"

        # 1. Sync legacy Ideas answers, expire stale unanswered deck cards / zombies, and expire elapsed watches.
        synced = inbox_mod.sync(store, inbox)
        expired_maint = taste.expire_unanswered(store, now=now_utc)
        watches_mod.expire_elapsed(store, now_utc=now_utc)

        # 2. Scan new human messages in private chats (including canonical Bot Chat),
        #    watched teammate bots (chats + unacknowledged scheduled reports), and inbox/calendar.
        scan_res = _scan_recent_chats(
            store,
            settings=settings,
            state_db_path=state_db_path,
            llm_wanted=llm_wanted,
            use_llm=use_llm,
            llm=llm,
            redact_fn=redact_fn,
            trigger=trigger,
            now_utc=now_utc,
            now_local=now_local,
            inbox=inbox,
            door=door,
        )
        _scan_teammate_bots(
            store,
            scan_res,
            settings=settings,
            home=home,
            profile=profile,
            llm_wanted=llm_wanted,
            use_llm=use_llm,
            llm=llm,
            redact_fn=redact_fn,
            trigger=trigger,
            now_utc=now_utc,
            now_local=now_local,
            inbox=inbox,
            door=door,
        )
        _scan_inbox_and_calendar(
            store,
            scan_res,
            settings=settings,
            use_llm=use_llm,
            llm=llm,
            redact_fn=redact_fn,
            trigger=trigger,
            now_utc=now_utc,
            now_local=now_local,
            quiet=quiet,
            manual=manual,
            inbox=inbox,
            door=door,
        )

        # 2b. Reconcile loops against shared tasks.db on EVERY delivery route (not only Ideas).
        reconciled = tasks_link.reconcile_loops(store, profile, path=tasks_db_path, now_utc=now_utc)
        inbox_mod.settle_closed(store, inbox)

        # 3. Evaluate remaining open loops and watches.
        eval_out = evaluate_signals(store, now_utc=now_utc, now_local=now_local)
        signals: List[DetectedSignal] = eval_out["signals"]

        created_offers: List[Dict[str, Any]] = list(scan_res["offers_created"])
        suppressed_count = int(scan_res["suppressed"])
        total_tokens = int(scan_res["tokens_used"])
        total_cost = float(scan_res["cost_usd"]) if scan_res["cost_usd"] is not None else 0.0
        cost_seen = scan_res["cost_usd"] is not None
        already_waiting = 0

        # 4. Turn due/overdue/stale signals into finds (skip suppressed topics).
        for sig in signals[:MAX_SIGNALS_PER_CHECK]:
            tkey = taste.topic_key(sig.title, category=sig.category)
            if taste.suppressed(store, tkey, sig.title, now=now_utc):
                suppressed_count += 1
                continue
            ask = store.precheck_offer(
                category=sig.category,
                title=sig.title,
                tier=sig.tier,
                confidence=sig.confidence,
                loop_id=sig.loop_id,
                now_utc=now_utc,
                now_local=now_local,
            )
            if not ask["ok"]:
                if ask.get("status") == "duplicate":
                    already_waiting += 1
                else:
                    suppressed_count += 1
                continue

            draft_text = _build_deterministic_draft(sig) if on_page else ""
            worth_a_draft = int(ask.get("tier", sig.tier)) >= 1 and on_page
            if use_llm and worth_a_draft and sig.category in ("follow_up", "pre_event", "prepared_draft"):
                try:
                    llm_draft, tok, cost = _draft_with_llm(
                        llm, sig, focus_note=settings.get("focus_note", ""), redact_fn=redact_fn
                    )
                    if llm_draft:
                        draft_text = llm_draft
                    total_tokens += tok
                    if cost is not None:
                        total_cost += float(cost)
                        cost_seen = True
                except Exception as exc:
                    logger.debug("proactive check: draft model call failed, using the plain draft: %s", exc)

            res = store.create_offer(
                category=sig.category,
                title=sig.title,
                summary=sig.summary,
                why=sig.why,
                draft_content=draft_text,
                suggested_action=sig.suggested_action,
                tier=sig.tier,
                confidence=sig.confidence,
                loop_id=sig.loop_id,
                trigger=trigger,
                now_utc=now_utc,
                now_local=now_local,
            )
            if res.get("ok"):
                if sig.loop_id:
                    extra_loop_updates: Dict[str, Any] = {}
                    if draft_text:
                        extra_loop_updates["prep_artifact"] = draft_text
                    if sig.kind == "stale_waiting":
                        cooldown_days = min(14, max(6, int(settings.get("stale_waiting_days", 3)) * 2))
                        extra_loop_updates["check_after"] = policy.iso_utc(now_utc + timedelta(days=cooldown_days))
                    if extra_loop_updates:
                        store.update_loop(sig.loop_id, touch=False, **extra_loop_updates)
                # Urgent (overdue / due <= 3h) goes to immediate nudge; non-urgent queues for check-in.
                res["offer"]["shown_in"] = inbox_mod.deliver(
                    store, res["offer"], inbox, door, queue_for_checkin=(not sig.urgent)
                )
                created_offers.append(res["offer"])
            elif res.get("status") == "suppressed":
                suppressed_count += 1

        for offer in created_offers:
            emit("offer_created", {
                "offer_id": offer["id"],
                "category": offer["category"],
                "tier": offer["tier"],
                "title": offer["title"],
                "shown_in": offer.get("shown_in", "page"),
            })

        for wid, state_str in eval_out["watch_updates"]:
            store.update_watch_state(wid, last_state=state_str, triggered=True)

        # 4b. Deliver urgent nudges waiting for the bot's chat (bounded by daily_message_budget).
        if inbox_mod.describe(store, inbox, door)["goes_to"] == "chat":
            said = (
                chat_mod.say_waiting(
                    store, door, quiet=quiet, manual=manual, now_utc=now_utc, day_words=_local_day, trigger=trigger
                )
                if send
                else {"said": 0, "waiting": 0, "held": "", "titles": []}
            )
        else:
            inbox_mod.move_waiting(store, inbox, door)
            said = {"said": 0, "waiting": 0, "held": "", "titles": []}

        # 4c. Recover today's morning check-in once if it crashed with zero tool calls.
        morning_retried = send and _maybe_retry_timed_out_morning(
            store, settings=settings, door=door, now_utc=now_utc, now_local=now_local, quiet=quiet
        )
        try:
            _note_missed_morning(store, settings=settings, now_utc=now_utc, now_local=now_local)
        except Exception as exc:
            logger.debug("proactive check: missed check-in note skipped: %s", exc)

        # 5. Refresh summary brief.
        brief = None
        brief_changed = False
        if settings.get("morning_checkin", True) or force_brief:
            brief, brief_changed = refresh_brief(store, now_local=now_local)
            if brief_changed:
                emit("brief_ready", {"brief_date": brief["brief_date"], "highlights": len(brief["highlights"])})

        chats_scanned = int(scan_res["sessions_scanned"])
        messages_scanned = int(scan_res["messages_scanned"])
        loops_captured = int(scan_res["loops_captured"])
        loops_closed = int(scan_res["loops_closed"]) + synced["added"] + synced["dismissed"] + reconciled["resolved"]
        sent_to_ideas = sum(1 for o in created_offers if o.get("shown_in") == "ideas")
        suggested = [o for o in created_offers if int(o.get("tier") or 0) >= 1]
        kept_quietly = len(created_offers) - len(suggested)
        for_checkin = sum(1 for o in suggested if o.get("shown_in") == "checkin")
        for_chat = sum(1 for o in suggested if o.get("shown_in") == "chat")
        nothing_new = not (
            created_offers or loops_captured or loops_closed or synced["expired"]
            or eval_out["expired_offers"] or said["said"] or expired_maint["expired_cards"]
            or morning_retried
        )

        parts = []
        if chats_scanned:
            parts.append(f"read {messages_scanned} new message{'s' if messages_scanned != 1 else ''} in {chats_scanned} chat{'s' if chats_scanned != 1 else ''}")
        bots_scanned = int(scan_res.get("bots_scanned") or 0)
        if bots_scanned:
            parts.append(f"checked {bots_scanned} teammate bot{'s' if bots_scanned != 1 else ''}")
        if scan_res.get("inbox_calendar_scanned"):
            parts.append("checked mail and calendar")
        if scan_res["held"] == "quiet_hours":
            parts.append("left new chat messages for after quiet hours")
        elif scan_res["held"] == "model_failed":
            parts.append("could not reach the model, so the chats will be read again next time")
        if loops_captured:
            parts.append(f"noted {loops_captured} open item{'s' if loops_captured != 1 else ''}")
        if loops_closed:
            parts.append(f"closed {loops_closed}")
        if for_checkin:
            parts.append(f"queued {for_checkin} item{'s' if for_checkin != 1 else ''} for the next check-in")
        if for_chat:
            parts.append(f"found {for_chat} urgent thing{'s' if for_chat != 1 else ''}")
        elif suggested and not for_checkin:
            where = " (sent to Tasks › Ideas)" if sent_to_ideas == len(suggested) else ""
            parts.append(f"made {len(suggested)} suggestion{'s' if len(suggested) != 1 else ''}{where}")
        if said["said"]:
            parts.append(f"sent an urgent nudge about {said['said']}")
        if said["held"] and said["waiting"]:
            parts.append(_HELD_WORDS.get(said["held"], _HELD_WORDS["refused"]).format(n=said["waiting"]))
        if kept_quietly:
            parts.append(f"kept {kept_quietly} more for the next check-in")   # [proactivity-080] plain words
        if not parts:
            parts.append("nothing new")
        summary_text = "Checked: " + ", ".join(parts) + "."

        details = {
            "chats_scanned": chats_scanned,
            "messages_scanned": messages_scanned,
            "bots_scanned": bots_scanned,
            "inbox_calendar_scanned": bool(scan_res.get("inbox_calendar_scanned")),
            "loops_captured": loops_captured,
            "loops_closed": loops_closed,
            "tasks_reconciled": reconciled,
            "signals_detected": len(signals),
            "created_offers": len(created_offers),
            "queued_for_checkin": for_checkin,
            "sent_to_ideas": sent_to_ideas,
            "said_in_chat": int(said["said"]),
            "chat_waiting": int(said["waiting"]),
            "chat_held": said["held"],
            "kept_quietly": kept_quietly,
            "already_waiting": already_waiting,
            "suppressed": suppressed_count,
            "ideas_answers": synced,
            "scan_waiting": int(scan_res["waiting"]),
            "scan_more": bool(scan_res["more"]),
            "scan_held": scan_res["held"],
            "scan_error": scan_res.get("error") or "",
            "morning_retried": morning_retried,
            "quiet_hours": quiet,
        }
        store.note_check(trigger=trigger, summary=summary_text, tokens_used=total_tokens, quiet=nothing_new, now=now_utc)
        if manual or not nothing_new or total_tokens:
            store.log_audit(
                event_type="sweep_quiet" if nothing_new else "sweep_completed",
                trigger=trigger,
                summary=summary_text,
                outcome="quiet" if nothing_new else "completed",
                tokens_used=total_tokens,
                cost_usd=round(total_cost, 6) if cost_seen else None,
                details=details,
            )
        return {
            "ran": True,
            "quiet": nothing_new,
            "summary": summary_text,
            "brief_generated": brief_changed,
            "brief": brief,
            "tokens_used": total_tokens,
            **{k: v for k, v in details.items() if k not in ("quiet_hours",)},
        }
    finally:
        lock.release()
