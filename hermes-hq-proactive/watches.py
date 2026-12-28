"""Autonomous typed self-expiring horizon watches (hermes-hq-proactive 0.7.0).

Turns upcoming flights, early/offsite events, deliveries, and time-bounded replies from
calendar, mail, or chats into structured self-expiring watches that fire at the exact
decision-making milestones (e.g. T-24h check-in, night-before weather/status lookahead,
T-3h day-of departure check) and automatically expire once the event passes.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from . import clock, policy, prefetch as prefetch_mod, radar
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
    prefetch_mod = _load("hermes_hq_proactive_prefetch", "prefetch.py")

MAX_ACTIVE_AUTO_WATCHES = 20
_STORE_LOCKS_GUARD = threading.Lock()
_STORE_LOCKS: Dict[str, threading.RLock] = {}


def _lock_for_store(store: Any) -> threading.RLock:
    key = str(getattr(store, "db_path", None) or id(store))
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STORE_LOCKS[key] = lock
        return lock

# Flight detection: airline + number, or flight keywords + IATA airport code.
_FLIGHT_CODE_RE = re.compile(
    r"\b(?:AA|DL|UA|WN|B6|AS|NK|F9|BA|LH|AF|KL|AC|SQ|QF|EK)\s?\d{2,4}\b"
)
_FLIGHT_KEYWORD_RE = re.compile(
    r"\b(?:flight|flying|departing|boarding|airport|airline|nonstop|layover|delta|united|american\s+airlines|"
    r"southwest|jetblue|alaska\s+airlines)\b",
    re.I,
)
_ROUTE_IATA_RE = re.compile(r"\b([A-Z]{3})\s*(?:->|→|to|-)\s*([A-Z]{3})\b")
_SINGLE_IATA_RE = re.compile(r"\b(?:from|to|at|via|into|out\s+of)\s+([A-Z]{3})\b")
_NOT_IATA = frozenset({
    "THE", "AND", "FOR", "YOU", "ARE", "NOT", "BUT", "ALL", "DAY", "NEW", "OLD", "NOW",
    "MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN", "JAN", "FEB", "MAR", "APR", "MAY",
    "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC", "EST", "CST", "MST", "PST", "UTC",
    "GMT", "PDT", "CDT", "EDT", "MDT", "AM", "PM", "ETA", "TBD", "FYI", "OOO", "CEO",
    "CFO", "CTO", "VIP", "USA", "USD", "PDF", "API", "SQL", "PR", "QA", "HR", "IT",
})

# Offsite / outdoor / travel / logistics events where weather or commute matters.
_LOGISTICS_EVENT_RE = re.compile(
    r"\b(?:tee\s+time|golf|outdoor|stadium|concert|ferry|train|amtrak|shuttle|"
    r"driving\s+to|drive\s+to|commute|clinic|hospital|dentist|doctor|surgery|"
    r"interview|conference|offsite|site\s+visit|client\s+visit|inspection|closing|"
    r"ceremony|graduation|recital|tournament|marathon|hike|camping|wedding)\b",
    re.I,
)
_VIRTUAL_OR_ROOM_LOC_RE = re.compile(
    r"(?:https?://|\b(?:zoom|google\s+meet|meet\.google|teams|webex|huddle|phone|call|"
    r"room\s+\w+|conf(?:erence)?\s+room|desk|online|remote|virtual)\b)",
    re.I,
)

# Delivery / shipment tracking cues.
_SHIPMENT_RE = re.compile(
    r"\b(?:out\s+for\s+delivery|arriving\s+(?:today|tomorrow|on\s+\w+)|expected\s+delivery|"
    r"estimated\s+delivery|package\s+(?:arriving|delivery)|shipment\s+(?:update|arriving|delayed)|"
    r"signature\s+required|tracking\s*(?:#|number)|(?:ups|fedex|usps|dhl)\s+(?:delivery|package|tracking))\b",
    re.I,
)
_CARRIER_RE = re.compile(r"\b(UPS|FedEx|USPS|DHL|Amazon)\b", re.I)

_TIME_12H_RE = re.compile(r"\b(1[0-2]|0?[1-9]):([0-5]\d)\s*(am|pm)\b", re.I)
_TIME_24H_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")


@dataclass(frozen=True)
class WatchCandidate:
    kind: str  # flight | event_logistics | shipment | reply_watch
    label: str
    event_at: str  # ISO UTC
    expires_at: str  # ISO UTC
    target: str = ""
    condition: Dict[str, Any] = field(default_factory=dict)
    moves: str = ""  # the watch this is a new time for


@dataclass(frozen=True)
class HorizonTrigger:
    watch_id: str
    kind: str
    milestone: str  # t24h | night_before | t3h | t2h | delivery_day | overdue_3d | due_soon
    label: str
    reason: str
    enrichment_hint: str
    event_at: str = ""
    condition: Mapping[str, Any] = field(default_factory=dict)


def _clean_label(text: str, limit: int = 120) -> str:
    return policy.mask_secrets(" ".join(str(text or "").split()).strip())[:limit]


def _extract_time_hm(text: str) -> Optional[Tuple[int, int]]:
    m12 = _TIME_12H_RE.search(text or "")
    if m12:
        hh = int(m12.group(1))
        mm = int(m12.group(2))
        ampm = m12.group(3).lower()
        if ampm == "pm" and hh != 12:
            hh += 12
        elif ampm == "am" and hh == 12:
            hh = 0
        return hh, mm
    m24 = _TIME_24H_RE.search(text or "")
    if m24:
        return int(m24.group(1)), int(m24.group(2))
    return None


def _resolve_event_dt(
    text: str,
    *,
    now_utc: datetime,
    tz=None,
    date_iso: str = "",
    hour: Optional[int] = None,
    minute: int = 0,
) -> Optional[datetime]:
    local_now = clock.to_local(now_utc, tz)
    zone = local_now.tzinfo

    day = None
    if date_iso:
        try:
            day = datetime.fromisoformat(date_iso[:10]).date()
        except ValueError:
            day = None
    if day is None:
        m_iso = _ISO_DATE_RE.search(text or "")
        if m_iso:
            try:
                day = datetime.fromisoformat(m_iso.group(1)).date()
            except ValueError:
                day = None
    if day is None:
        due_iso = radar.resolve_relative_due(text or "", now=now_utc, tz=zone)
        if due_iso:
            parsed = policy.parse_iso(due_iso)
            if parsed is not None:
                day = clock.to_local(parsed, zone).date()
    if day is None:
        return None

    hm = (hour, minute) if hour is not None else _extract_time_hm(text)
    if hm is not None:
        hh, mm = hm
        dt_local = datetime(day.year, day.month, day.day, max(0, min(23, hh)), max(0, min(59, mm)), tzinfo=zone)
    else:
        dt_local = datetime(day.year, day.month, day.day, 9, 0, tzinfo=zone)
    return dt_local.astimezone(timezone.utc)


def _extract_route(text: str) -> Tuple[str, str]:
    m_pair = _ROUTE_IATA_RE.search(text or "")
    if m_pair:
        a, b = m_pair.group(1), m_pair.group(2)
        if a not in _NOT_IATA and b not in _NOT_IATA and a != b:
            return a, b
    codes = [m.group(1) for m in _SINGLE_IATA_RE.finditer(text or "") if m.group(1) not in _NOT_IATA]
    if len(codes) >= 2:
        return codes[0], codes[1]
    if len(codes) == 1:
        low = (text or "").lower()
        code = codes[0]
        if re.search(rf"\b(?:from|out\s+of)\s+{code.lower()}\b", low):
            return code, ""
        return "", code
    return "", ""


def extract_from_text(
    text: str,
    *,
    now_utc: Optional[datetime] = None,
    tz=None,
    source: str = "",
    date_iso: str = "",
    hour: Optional[int] = None,
    minute: int = 0,
    location: str = "",
    checkin_time: str = "08:00",
) -> List[WatchCandidate]:
    """Deterministically detect horizon watch candidates (flight, event_logistics, shipment)."""
    if not text or not isinstance(text, str):
        return []
    now_utc = now_utc or policy.utc_now()
    local_now = clock.to_local(now_utc, tz)
    zone = local_now.tzinfo
    clean = _clean_label(text, 220)
    if len(clean) < 6:
        return []

    out: List[WatchCandidate] = []
    event_dt = _resolve_event_dt(clean, now_utc=now_utc, tz=zone, date_iso=date_iso, hour=hour, minute=minute)

    # 1. Flight watch
    flight_code_m = _FLIGHT_CODE_RE.search(clean)
    has_flight_kw = bool(_FLIGHT_KEYWORD_RE.search(clean))
    origin_code, dest_code = _extract_route(clean) if (flight_code_m or has_flight_kw) else ("", "")
    if (flight_code_m or (has_flight_kw and (origin_code or dest_code or "flight" in clean.lower()))) and event_dt is not None:
        if event_dt >= now_utc - timedelta(hours=2):
            fnum = flight_code_m.group(0).replace(" ", "") if flight_code_m else ""
            route_str = f"{origin_code}→{dest_code}" if (origin_code and dest_code) else (origin_code or dest_code)
            label = clean[:120]
            cond = {
                "event_at": policy.iso_utc(event_dt),
                "expires_at": policy.iso_utc(event_dt + timedelta(hours=4)),
                "flight_number": fnum,
                "origin": origin_code,
                "destination": dest_code,
                "location": _clean_label(location, 80),
                "auto": True,
                "source": source[:60],
                "milestones_fired": [],
            }
            out.append(
                WatchCandidate(
                    kind="flight",
                    label=label,
                    event_at=cond["event_at"],
                    expires_at=cond["expires_at"],
                    target=route_str or fnum or date_iso,
                    condition=cond,
                )
            )
            return out

    # 2. Shipment / delivery watch
    if _SHIPMENT_RE.search(clean):
        ship_dt = event_dt or (now_utc + timedelta(hours=18))
        if ship_dt >= now_utc - timedelta(hours=24):
            carrier_m = _CARRIER_RE.search(clean)
            carrier = carrier_m.group(1) if carrier_m else ""
            cond = {
                "event_at": policy.iso_utc(ship_dt),
                "expires_at": policy.iso_utc(ship_dt + timedelta(hours=96)),
                "carrier": carrier,
                "auto": True,
                "source": source[:60],
                "milestones_fired": [],
            }
            out.append(
                WatchCandidate(
                    kind="shipment",
                    label=clean[:120],
                    event_at=cond["event_at"],
                    expires_at=cond["expires_at"],
                    target=carrier or clean[:60],
                    condition=cond,
                )
            )
            return out

    # 3. Early-morning or offsite/outdoor logistics event watch
    if event_dt is not None and event_dt >= now_utc - timedelta(hours=1):
        ev_local = clock.to_local(event_dt, zone)
        ch, cm = policy.parse_hhmm(checkin_time, (8, 0))
        early_cutoff = int(round(ch * 60 + cm + 90))  # checkin_time + 1.5h (e.g. <= 09:30 for 08:00 check-in)
        ev_mins = ev_local.hour * 60 + ev_local.minute
        is_early = (hour is not None or _extract_time_hm(clean) is not None) and ev_mins <= early_cutoff
        is_logistics = bool(_LOGISTICS_EVENT_RE.search(f"{clean} {location}"))
        loc_clean = _clean_label(location, 80)
        has_physical_loc = bool(loc_clean and len(loc_clean) >= 8 and not _VIRTUAL_OR_ROOM_LOC_RE.search(loc_clean))
        if is_early or is_logistics or has_physical_loc:
            cond = {
                "event_at": policy.iso_utc(event_dt),
                "expires_at": policy.iso_utc(event_dt + timedelta(hours=3)),
                "location": loc_clean,
                "early": bool(is_early),
                "weather_sensitive": bool(is_logistics),
                "auto": True,
                "source": source[:60],
                "milestones_fired": [],
            }
            out.append(
                WatchCandidate(
                    kind="event_logistics",
                    label=clean[:120],
                    event_at=cond["event_at"],
                    expires_at=cond["expires_at"],
                    target=loc_clean or ev_local.strftime("%Y-%m-%d %H:%M"),
                    condition=cond,
                )
            )
    return out


def extract_from_prefetch(
    snapshot: Any,
    *,
    now_utc: Optional[datetime] = None,
    tz=None,
    checkin_time: str = "08:00",
) -> List[WatchCandidate]:
    """Extract autonomous horizon watches from a `PrefetchSnapshot`."""
    if snapshot is None or not getattr(snapshot, "available", False):
        return []
    now_utc = now_utc or policy.utc_now()
    candidates: List[WatchCandidate] = []
    seen_ev: set[Tuple[str, str, str]] = set()
    all_evs = list(getattr(snapshot, "today_events", ())) + list(getattr(snapshot, "tomorrow_events", ())) + list(getattr(snapshot, "week_events", ()))
    for ev in all_evs:
        ekey = (ev.date_iso, ev.start_text, ev.title.lower())
        if ekey in seen_ev:
            continue
        seen_ev.add(ekey)
        ev_text = ev.title if (not ev.location or ev.location.lower() in ev.title.lower()) else f"{ev.title} {ev.location}"
        candidates.extend(
            extract_from_text(
                ev_text.strip(),
                now_utc=now_utc,
                tz=tz,
                source="calendar_prefetch",
                date_iso=ev.date_iso,
                hour=ev.hour,
                minute=ev.minute,
                location=ev.location,
                checkin_time=checkin_time,
            )
        )
    for em in getattr(snapshot, "emails", ()):
        text = f"{em.subject} {em.snippet}".strip()
        # Only pull clear flights and deliveries from email headers to keep noise near zero.
        if _FLIGHT_CODE_RE.search(text) or _FLIGHT_KEYWORD_RE.search(text) or _SHIPMENT_RE.search(text):
            candidates.extend(
                extract_from_text(
                    text,
                    now_utc=now_utc,
                    tz=tz,
                    source="mail_prefetch",
                    checkin_time=checkin_time,
                )
            )
    return candidates


def candidates_from_llm_watches(
    raw_watches: Sequence[Mapping[str, Any]],
    *,
    now_utc: Optional[datetime] = None,
    tz=None,
) -> List[WatchCandidate]:
    """Validate optional horizon watch objects emitted by the chat-scan LLM."""
    now_utc = now_utc or policy.utc_now()
    out: List[WatchCandidate] = []
    for raw in raw_watches[:6]:
        if not isinstance(raw, Mapping):
            continue
        kind = str(raw.get("kind") or "").strip().lower()
        if kind not in policy.HORIZON_WATCH_KINDS:
            continue
        label = _clean_label(str(raw.get("label") or ""), 120)
        if len(label) < 5:
            continue
        ev_raw = str(raw.get("event_at") or "").strip()
        ev_dt = policy.parse_iso(ev_raw) if ev_raw else None
        if ev_dt is None and ev_raw:
            ev_dt = _resolve_event_dt(ev_raw, now_utc=now_utc, tz=tz)
        if ev_dt is None:
            ev_dt = _resolve_event_dt(label, now_utc=now_utc, tz=tz)
        if ev_dt is None:
            continue
        if ev_dt < now_utc - timedelta(hours=2):
            continue
        ttl_after = {"flight": 4, "event_logistics": 3, "shipment": 96, "reply_watch": 48}.get(kind, 12)
        cond = {
            "event_at": policy.iso_utc(ev_dt),
            "expires_at": policy.iso_utc(ev_dt + timedelta(hours=ttl_after)),
            "origin": _clean_label(str(raw.get("origin") or ""), 24),
            "destination": _clean_label(str(raw.get("destination") or ""), 24),
            "location": _clean_label(str(raw.get("location") or ""), 80),
            "carrier": _clean_label(str(raw.get("carrier") or ""), 40),
            "auto": True,
            "source": "chat_scan",
            "milestones_fired": [],
        }
        target = cond["destination"] or cond["location"] or cond["carrier"] or cond["event_at"][:10]
        out.append(
            WatchCandidate(
                kind=kind,
                label=label,
                event_at=cond["event_at"],
                expires_at=cond["expires_at"],
                target=target,
                condition=cond,
                moves=str(raw.get("id") or "").strip(),
            )
        )
    return out


def expire_elapsed(store: Any, *, now_utc: Optional[datetime] = None) -> int:
    """Mark active watches whose `expires_at` has passed as `expired`."""
    now_utc = now_utc or policy.utc_now()
    expired = 0
    for w in store.list_watches(active_only=True):
        cond = w.get("condition") or {}
        exp = policy.parse_iso(str(cond.get("expires_at") or ""))
        if exp is not None and exp <= now_utc:
            store.expire_watch(str(w["id"]))
            expired += 1
    return expired


def _same_watch(cand: WatchCandidate, existing: Mapping[str, Any]) -> bool:
    if str(existing.get("kind") or "") != cand.kind:
        return False
    e_cond = existing.get("condition") or {}
    c_fn = str(cand.condition.get("flight_number") or "").strip().upper()
    e_fn = str(e_cond.get("flight_number") or "").strip().upper()
    if c_fn and e_fn and c_fn == e_fn:
        if str(cand.event_at)[:10] == str(e_cond.get("event_at") or "")[:10]:
            return True
    if policy.token_similarity(cand.label, str(existing.get("label") or "")) >= 0.70:
        return True
    return False


def _move(store: Any, watch: Dict[str, Any], cand: WatchCandidate, **also: Any) -> None:
    """Give a watch its new time. On another day its warnings start over."""
    day = lambda iso: clock.to_local(policy.parse_iso(iso)).date()
    cond = {**watch["condition"], "event_at": cand.event_at, "expires_at": cand.expires_at, **also}
    if day(cand.event_at) != day(watch["condition"]["event_at"]):
        cond["milestones_fired"] = []
    watch["condition"] = cond
    store.update_watch_state(str(watch["id"]), condition=cond)


def sync_auto_watches(
    store: Any,
    candidates: Sequence[WatchCandidate],
    *,
    now_utc: Optional[datetime] = None,
) -> Dict[str, int]:
    """Expire elapsed watches, follow the ones that moved and insert deduplicated new ones.

    One name is one watch, on its nearest date. The calendar lists everything, so when the time it gave is gone
    from it, the event moved (``calendar_at``). A chat moves a watch only by naming it."""
    now_utc = now_utc or policy.utc_now()
    with _lock_for_store(store):
        expired = expire_elapsed(store, now_utc=now_utc)
        if not candidates:
            return {"added": 0, "expired": expired}

        all_watches = store.list_watches(active_only=False)
        active_auto = [
            w for w in all_watches
            if w.get("status") == "active" and (w.get("condition") or {}).get("auto")
        ]
        recent_cutoff = now_utc - timedelta(days=7)
        comparable = [
            w for w in all_watches
            if w.get("status") in ("active", "cancelled")
            or ((policy.parse_iso(w.get("created_at")) or recent_cutoff) >= recent_cutoff)
        ]
        calendar = [c for c in candidates if c.condition.get("source") == "calendar_prefetch"]

        added = 0
        for cand in sorted(candidates, key=lambda c: c.event_at):
            live = next((w for w in active_auto if w["id"] == cand.moves), None)
            if live is not None:
                _move(store, live, cand)
                continue
            live = next((w for w in active_auto if _same_watch(cand, w)), None)
            if live is not None and cand in calendar:
                at, was = live["condition"].get("event_at"), live["condition"].get("calendar_at")
                listed = {c.event_at for c in calendar if _same_watch(c, live)}
                if not was:
                    live["condition"]["calendar_at"] = at if at in listed else cand.event_at
                    store.update_watch_state(str(live["id"]), condition=live["condition"])
                elif was not in listed and was > policy.iso_utc(now_utc):
                    _move(store, live, cand, calendar_at=cand.event_at)
                continue
            if len(active_auto) + added >= MAX_ACTIVE_AUTO_WATCHES:
                continue
            if any(
                _same_watch(cand, w) and (w.get("status") != "cancelled" or cand.event_at in
                                          (w["condition"].get("event_at"), w["condition"].get("calendar_at")))
                for w in comparable
            ):
                continue
            condition = {**cand.condition, **({"calendar_at": cand.event_at} if cand in calendar else {})}
            created = store.add_watch(
                kind=cand.kind,
                label=cand.label,
                target=cand.target,
                condition=condition,
                cooldown_hours=4.0,
            )
            comparable.append({**created, "condition": condition})
            added += 1
            store.log_audit(
                event_type="watch_auto_added",
                category="pre_event",
                trigger="proactivity",
                summary=f"Started watching: {cand.label}",
                outcome="active",
                details={"watch_id": created.get("id"), "kind": cand.kind, "event_at": cand.event_at},
            )
        return {"added": added, "expired": expired}


def _enrichment_hint(kind: str, milestone: str, label: str, cond: Mapping[str, Any]) -> str:
    if kind == "flight":
        route = " -> ".join(p for p in (cond.get("origin"), cond.get("destination")) if p)
        fnum = str(cond.get("flight_number") or "").strip()
        ident = " ".join(p for p in (fnum, route) if p) or label
        if milestone == "night_before":
            return (
                f"Flight {ident}: check tomorrow morning's weather/wind/storms (forecast & airport TAF) "
                "at origin & destination plus live flight status via web_search; combine with the user's "
                "home/commute context and alert if weather, delays, or airport congestion mean leaving earlier."
            )
        if milestone == "t24h":
            return f"Flight {ident}: 24-hour check-in window is opening; check live flight status and seat/check-in timing."
        return f"Flight {ident}: departs within hours — check live flight status, delays/gate changes, and airport weather/traffic."
    if kind == "event_logistics":
        loc = str(cond.get("location") or "").strip()
        loc_bit = f" at {loc}" if loc else ""
        if milestone == "night_before":
            return (
                f"Early/offsite event '{label}'{loc_bit}: check tomorrow's weather, commute/parking impact, "
                "and any calendar invite or email details tonight so the user isn't surprised in the morning."
            )
        return f"Upcoming event '{label}'{loc_bit}: check last-minute weather, messages, or schedule changes."
    if kind == "shipment":
        carrier = str(cond.get("carrier") or "").strip()
        c_bit = f" ({carrier})" if carrier else ""
        if milestone == "overdue_3d":
            return f"Shipment '{label}'{c_bit} is >3 days past expected delivery — check latest carrier email/status."
        return f"Delivery expected today for '{label}'{c_bit}: check latest tracking email and calendar conflicts."
    return f"Reply watch '{label}': check whether a reply arrived in mail/chats before the deadline."


def evaluate_horizon(
    store: Any,
    *,
    slot: str = "morning",
    now_utc: Optional[datetime] = None,
    now_local: Optional[datetime] = None,
    checkin_time: str = "08:00",
) -> List[HorizonTrigger]:
    """Evaluate active horizon watches and return newly due milestones."""
    now_utc = now_utc or policy.utc_now()
    now_local = now_local or clock.to_local(now_utc)
    zone = now_local.tzinfo
    expire_elapsed(store, now_utc=now_utc)

    today_local = now_local.date()
    tomorrow_local = (now_local + timedelta(days=1)).date()
    is_evening_window = (slot == "evening") or (now_local.hour >= 17)
    ch, cm = policy.parse_hhmm(checkin_time, (8, 0))
    early_cutoff_min = int(round(ch * 60 + cm + 150))

    triggers: List[HorizonTrigger] = []
    for w in store.list_watches(active_only=True):
        kind = str(w.get("kind") or "")
        if kind not in policy.HORIZON_WATCH_KINDS:
            continue
        cond = dict(w.get("condition") or {})
        ev_dt = policy.parse_iso(str(cond.get("event_at") or ""))
        if ev_dt is None:
            continue
        fired = set(str(m) for m in (cond.get("milestones_fired") or []))
        hours_until = (ev_dt - now_utc).total_seconds() / 3600.0
        ev_local = clock.to_local(ev_dt, zone)
        ev_date = ev_local.date()
        label = str(w.get("label") or "Upcoming item")
        wid = str(w["id"])

        milestone: Optional[str] = None
        reason = ""

        if kind == "flight":
            if 0.5 <= hours_until <= 4.0 and "t3h" not in fired:
                milestone = "t3h"
                reason = f"Flight departs in ~{max(1, int(round(hours_until)))}h ({ev_local.strftime('%I:%M %p').lstrip('0')})"
            elif is_evening_window and ev_date == tomorrow_local and "night_before" not in fired:
                milestone = "night_before"
                reason = f"Flight tomorrow at {ev_local.strftime('%I:%M %p').lstrip('0')}"
            elif 18.0 <= hours_until <= 26.0 and "t24h" not in fired:
                milestone = "t24h"
                reason = "24-hour flight check-in window"
        elif kind == "event_logistics":
            ev_mins = ev_local.hour * 60 + ev_local.minute
            is_early_or_weather = bool(cond.get("early") or cond.get("weather_sensitive") or ev_mins <= early_cutoff_min)
            if 0.5 <= hours_until <= 3.0 and "t2h" not in fired:
                milestone = "t2h"
                reason = f"Starts in ~{max(1, int(round(hours_until)))}h ({ev_local.strftime('%I:%M %p').lstrip('0')})"
            elif is_evening_window and ev_date == tomorrow_local and is_early_or_weather and "night_before" not in fired:
                milestone = "night_before"
                reason = f"Early/offsite event tomorrow at {ev_local.strftime('%I:%M %p').lstrip('0')}"
        elif kind == "shipment":
            if hours_until <= -72.0 and "overdue_3d" not in fired:
                milestone = "overdue_3d"
                reason = "More than 3 days past expected delivery"
            elif ev_date == today_local and slot != "evening" and "delivery_day" not in fired:
                milestone = "delivery_day"
                reason = "Delivery expected today"
        elif kind == "reply_watch":
            if 0.0 < hours_until <= 24.0 and "due_soon" not in fired:
                milestone = "due_soon"
                reason = f"Reply deadline in ~{max(1, int(round(hours_until)))}h"

        if milestone:
            triggers.append(
                HorizonTrigger(
                    watch_id=wid,
                    kind=kind,
                    milestone=milestone,
                    label=label,
                    reason=reason,
                    enrichment_hint=_enrichment_hint(kind, milestone, label, cond),
                    event_at=str(cond.get("event_at") or ""),
                    condition=cond,
                )
            )
    return triggers


def mark_milestone_fired(store: Any, watch_id: str, milestone: str) -> None:
    """Persist that *milestone* was already surfaced for *watch_id* so it won't double-fire."""
    with _lock_for_store(store):
        for w in store.list_watches(active_only=True):
            if str(w.get("id")) != str(watch_id):
                continue
            cond = dict(w.get("condition") or {})
            fired = [str(m) for m in (cond.get("milestones_fired") or [])]
            if milestone not in fired:
                fired.append(milestone)
            cond["milestones_fired"] = fired[-10:]
            store.update_watch_state(str(watch_id), last_state=f"milestone:{milestone}", triggered=True, condition=cond)
            return
