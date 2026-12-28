"""Saying urgent nudges and manual check-ins in the bot's own chat (hermes-hq-proactive 0.6.0).

0.6.0 fixes:
- Ambiguous delivery receipts (`status == "ambiguous"`) are NO LONGER marked `said=True`: the
  same `delivery_id` and payload are preserved in `META_ATTEMPT` for idempotent reconciliation.
- Nudge hand-offs use a short, bracket-safe header (`turns.nudge_head(hand_off_id)`) so Hermes
  HQ's `Deliveries.swift` collapses it cleanly, while full instructions live in `hand_offs.context`
  and are injected ephemerally via `pre_llm_call`.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import logging
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

try:
    from . import clock, origin, policy, session_scan, turns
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

    origin = _load("hermes_hq_proactive_origin", "origin.py")
    policy = _load("hermes_hq_proactive_policy", "policy.py")
    turns = _load("hermes_hq_proactive_turns", "turns.py")
    clock = _load("hermes_hq_proactive_clock", "clock.py")
    session_scan = _load("hermes_hq_proactive_session_scan", "session_scan.py")

MAX_AMBIGUOUS_RETRIES = 2

logger = logging.getLogger("hermes-hq-proactive")

JOB_NAME = "Proactivity"
# Legacy 0.4/0.5 prefix kept for detecting any old hand-offs still in flight.
HEAD = f'[Cronjob "{JOB_NAME}" output — scheduled job, not the user. From the Proactivity plugin, on its own: '

MAX_PER_MESSAGE = 3
MAX_WAIT_HOURS = 3.0   # an urgent find that could not be said by then is not urgent any more
QUIET_CHAT_MINUTES = 5.0
KEEP_HOURS = 72.0
EVENING = "evening:"   # the same mark as store.EVENING_DELIVERY_PREFIX
META_ATTEMPT = "chat_attempt"

_LOOK = (
    "This is a read-only Proactivity look at something that may need the user before the next check-in. Read-only "
    "tools only: never send, post, book, buy, pay, create, update or delete anything, and do not start other agents.\n"
    "FIRST decide whether to speak at all. Reply with exactly [SILENT] and nothing else when any of these is true: "
    "this chat already covers it (you raised it, they answered, it is started or settled, in any wording); they are "
    "already dealing with it in the other bot's chat it came from; it is "
    "really someone else's to handle (open the mail itself: one that greets another person is theirs); you cannot find "
    "what it came from; it is only news, with nothing for them to do; it can wait for the next "
    "check-in; or there is no longer time to act on it. Silence is the usual, good answer and costs nothing. "
    "Close anything settled with proactive_loop_resolve, silently: never write about closing items, reminders being "
    "out of date, or your own tracking.\n"
    "OTHERWISE do the reading first, then write at most 4 short sentences in plain words: what it is and why now, "
    "where you saw it (e.g. 'Mail, 9:40 AM'), what you found out, and the one thing you need from them. No headings, "
    "no list of what you checked, and no 'I found no ...'."
)
_LOOK_DECK_EXTRA = (
    " If your look-up surfaces 1 to 3 concrete tasks you can draft or prepare right now, call "
    "`tool_call` with name='proactive_task_deck' once with those cards (each citing a real `source` "
    "and a self-contained `action_prompt` to run when the user taps Start)."
)
_TELL = (
    "This is a Proactivity reminder. Do not use tools. Write the user one short message in plain words: "
    "for each item below, what is open and the one next step you could take if they say so. If this chat already "
    "covers it, or it is no longer theirs to act on, reply with exactly [SILENT] instead. "
    "Never send, book, buy, pay, create, or delete anything. No headings."
)

# [proactivity-080] "Check In Now" is one tap and is never tried again by itself, so its failure
# words promise no retry and never show a raw code.
MANUAL_HELD = {
    "busy": "The bot is busy in its chat, so the check-in didn't start. Try again in a moment.",
    "not_running": "The bot isn't running right now, so the check-in didn't start.",
    "no_chat": "This bot has no chat of its own yet, so there's nowhere to post a check-in.",
    "shared_chat": "This bot's chat was handed to a group, so the check-in wasn't posted there.",
    "refused": "Hermes didn't take the check-in, so nothing was posted.",
    "ambiguous": "Hermes didn't confirm the check-in started. If nothing shows in the chat in a minute, try again.",
    "failed": "The bot couldn't start the check-in, so nothing was posted.",
    "unavailable": "This Hermes can't post to the bot's chat.",
}
MANUAL_FAILED = "The check-in didn't start, so nothing was posted."


def manual_failure(why: str) -> str:
    """Plain words for a "Check In Now" that did not start (no retry promise, no raw code)."""
    return MANUAL_HELD.get(str(why or ""), MANUAL_FAILED)

_PLAIN_WHYS = (
    "seen in a recent chat.",
    "an open item is due within a day.",
    "an open item passed its date.",
    "open for more than ",
)


def _one_line(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit].strip()


def nudge_context(
    offers: Sequence[Mapping[str, Any]],
    *,
    lookup: bool = True,
    deck_cards: bool = False,
) -> str:
    """Ephemeral `pre_llm_call` instructions stored in `hand_offs.context` (never in the header line)."""
    loop_ids = [str(o.get("loop_id") or "") for o in offers]
    body = (_LOOK + (_LOOK_DECK_EXTRA if deck_cards else "")) if lookup else _TELL
    if lookup and any(loop_ids):
        safe = [i if i.replace("_", "").isalnum() else "" for i in loop_ids]
        body += " Item ids, in order: " + ", ".join(i or "none" for i in safe) + "."
    return f"[Proactivity Nudge]\n{body}"


def nudge_body_text(
    offers: Sequence[Mapping[str, Any]],
    loops: Mapping[str, Mapping[str, Any]],
    *,
    hand_off_id: str,
    day_words: Callable[[str], str] = str,
    home: Optional[Path] = None,
) -> str:
    """Short bracket-safe header + plain-text list of items shown in the collapsed cron card."""
    head = turns.nudge_head(hand_off_id)
    count = len(offers)
    if count == 1:
        opening = "Checking whether this needs you now."
    else:
        opening = f"Checking whether these {count} things need you now."
    lines: List[str] = [head, "", opening, ""]
    for n, offer in enumerate(offers, start=1):
        loop = loops.get(str(offer.get("loop_id") or "")) or {}
        title = _one_line(offer.get("title"), 160)
        summary = _one_line(offer.get("summary"), 400)
        if loop.get("due_at"):
            day = day_words(str(loop["due_at"]))
            if day not in summary:
                title += f" (due {day})"
        lines.append(f"{n}. {title}" if count > 1 else title)
        pad = "   " if count > 1 else ""
        if summary:
            lines.append(pad + summary)
        why = _one_line(offer.get("why"), 200)
        if why and not why.lower().startswith(_PLAIN_WHYS):
            lines.append(pad + "Why now: " + why)
        detail = _one_line(loop.get("detail"), 300)
        if detail and detail.lower() not in summary.lower():
            lines.append(pad + "From the chat: " + detail)
        seen_there = _last_seen_with(policy.teammate_of(loop), home)
        if seen_there:
            lines.append(pad + seen_there)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _last_seen_with(bot: str, home: Optional[Path]) -> str:
    """"The user last wrote to @ivy at 11:49.": what another bot said while they talked, they have read."""
    db = Path(home) / "profiles" / bot / "state.db" if bot and home else None
    if db is None or not db.is_file():
        return ""
    since = (policy.utc_now() - timedelta(hours=12)).timestamp()
    _, _, newest = session_scan.read_human_lines(db, sessions="all", since_ts=since, limit=1)
    return f"The user last wrote to @{bot} on {session_scan.stamp(newest)}." if newest else ""


def _last_human_activity(state_db_path: Optional[Path], session_id: str) -> Optional[float]:
    """Newest human message timestamp in *session_id* (ignoring automated cron notifications)."""
    if state_db_path is None or not session_id:
        return None
    try:
        conn = sqlite3.connect(f"file:{Path(state_db_path).resolve()}?mode=ro", uri=True, timeout=1.0)
    except (sqlite3.Error, OSError):
        return None
    try:
        with closing(conn):
            conn.execute("PRAGMA query_only = ON")
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
            if "display_kind" in cols:
                row = conn.execute(
                    "SELECT MAX(timestamp) FROM messages WHERE session_id=? AND role='user' "
                    "AND (display_kind IS NULL OR display_kind = '' OR display_kind = 'steer')",
                    (session_id,),
                ).fetchone()
            else:
                row = conn.execute("SELECT MAX(timestamp) FROM messages WHERE session_id=?", (session_id,)).fetchone()
    except (sqlite3.Error, OSError):
        return None
    try:
        return float(row[0]) if row and row[0] is not None else None
    except (TypeError, ValueError):
        return None


class Door:
    """The bot's own chat, for one bot. Every method is safe to call on a Hermes that has no such door."""

    def __init__(self, home: Optional[Path], *, transport: Any = None):
        self.home = Path(home) if home else None
        self._transport = transport

    def _api(self) -> Any:
        if self._transport is not None:
            return self._transport
        try:
            api = importlib.import_module("tools.bot_live_delivery")
        except Exception:
            return None
        if not all(callable(getattr(api, name, None)) for name in ("find_canonical_live_owner", "deliver_to_live_owner")):
            return None
        return api

    def state(self) -> str:
        """``ok`` when this Hermes can post a turn to the bot's chat, else ``unavailable``."""
        return "ok" if self.home is not None and self._api() is not None else "unavailable"

    def say(
        self,
        text: str,
        *,
        key: str = "",
        state_db_path: Optional[Path] = None,
        now: Optional[float] = None,
        even_if_busy: bool = False,
    ) -> Dict[str, Any]:
        """Hand one turn to the bot's chat.

        Returns ``{"said": True, "delivery_id": ..., "status": ...}`` ONLY when Hermes confirms
        admission (`queued`, `claimed`, `settled`, or blank status on legacy transports).
        An ``ambiguous`` receipt returns ``{"said": False, "why": "ambiguous", "delivery_id": ...}``
        so callers retry with the exact same delivery id and immutable payload.
        """
        api = self._api()
        if self.home is None or api is None:
            return {"said": False, "why": "unavailable"}
        try:
            owner = api.find_canonical_live_owner(self.home)
        except Exception:
            return {"said": False, "why": "not_running"}
        if owner is None:
            return {"said": False, "why": "no_chat"}
        owner_sid = str(owner.get("session_id") or "")
        # Never deliver private Proactivity content into a Bot Chat that was /handoff-ed to a group/shared lane.
        if state_db_path is not None and owner_sid:
            if not origin.is_private_session(session_id=owner_sid, state_db_path=state_db_path, fresh=True):
                logger.info("hermes-hq-proactive: refusing delivery to shared/handed-off session %s", owner_sid)
                return {"said": False, "why": "shared_chat"}
        if not even_if_busy:
            last = _last_human_activity(state_db_path, owner_sid)
            if last is not None and (now or time.time()) - last < QUIET_CHAT_MINUTES * 60.0:
                return {"said": False, "why": "busy"}
        delivery_id = hashlib.sha256((key or text).encode("utf-8")).hexdigest()
        try:
            receipt = api.deliver_to_live_owner(self.home, owner, text, delivery_id=delivery_id)
        except Exception as exc:
            logger.debug("hermes-hq-proactive: the bot's chat did not take the hand-off: %s", exc)
            return {"said": False, "why": "refused", "delivery_id": delivery_id}
        if not isinstance(receipt, Mapping):
            return {"said": False, "why": "refused", "delivery_id": delivery_id}
        status = str(receipt.get("status") or "").strip().lower()
        if status == "ambiguous":
            return {"said": False, "why": "ambiguous", "delivery_id": delivery_id}
        if status in ("failed", "cancelled"):
            return {"said": False, "why": "failed", "delivery_id": delivery_id}
        if receipt.get("refused") or not receipt.get("admission_id"):
            return {"said": False, "why": "refused", "delivery_id": delivery_id}
        return {"said": True, "delivery_id": delivery_id, "status": status}


def _attempt(store, waiting_ids: Sequence[str]) -> Optional[Dict[str, Any]]:
    """The hand-off left in doubt last time, if every find in it is still waiting."""
    try:
        kept = json.loads(store.get_meta(META_ATTEMPT) or "null")
    except ValueError:
        kept = None
    if not isinstance(kept, dict) or not isinstance(kept.get("text"), str):
        return None
    ids = [str(i) for i in kept.get("ids") or []]
    if not ids or not set(ids) <= set(waiting_ids):
        return None
    try:
        return {
            "ids": ids,
            "text": kept["text"],
            "n": int(kept.get("n") or 0),
            "hand_off_id": str(kept.get("hand_off_id") or ""),
            "ambig": int(kept.get("ambig") or 0),
        }
    except (TypeError, ValueError):
        return None


def say_waiting(
    store,
    door: Optional[Door],
    *,
    quiet: bool = False,
    manual: bool = False,
    now_utc: Any = None,
    day_words: Callable[[str], str] = str,
    trigger: str = "idle_task",
    home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Hand urgent waiting finds to the bot's chat as one bracket-safe nudge turn."""
    out: Dict[str, Any] = {"said": 0, "waiting": 0, "held": "", "titles": []}
    if door is None:
        return out
    waiting = store.list_offers_waiting_for_chat()
    if not waiting:
        return out

    now_dt = now_utc or policy.utc_now()
    batch: List[Dict[str, Any]] = []
    waits: Dict[str, str] = {}
    for offer in waiting:
        loop = store.get_loop(str(offer["loop_id"])) if offer.get("loop_id") else None
        made = policy.parse_iso(offer.get("created_at")) or now_dt
        stale = now_dt - made > timedelta(hours=MAX_WAIT_HOURS)
        good_until = policy.parse_iso(offer.get("expires_at")) if loop is None else None
        when = good_until + timedelta(minutes=policy.LEAD_MINUTES) if good_until else policy.parse_iso((loop or {}).get("due_at"))
        why = store.why_not_now(str((loop or offer).get("title") or ""), when=when, now=now_dt, paced=not manual,
                                since=str((loop or {}).get("moved_up_at") or ""))
        if stale and loop is None and why not in ("too_late", "already_raised"):   # no longer pressing, and still worth a line
            store.mark_offer_delivered(str(offer["id"]), delivered_to="checkin")
            continue
        if stale or why in ("too_late", "already_raised"):
            store.close_offer_quietly(str(offer["id"]), status="expired", note=f"Left it out: {offer['title']}")
            continue
        waits[str(offer["id"])] = why
        batch.append(offer)
    batch.sort(key=lambda o: bool(waits[str(o["id"])]))   # what cannot wait goes first, and the rest goes along with it
    eligible = len(batch)
    out["waiting"] = eligible
    if not batch:
        return out

    settings = store.get_settings()

    def leave_for_checkin() -> None:
        nxt = store.next_checkin(settings, clock.to_local(now_dt))
        for offer in batch:
            # An open item reaches the check-in by itself, and what is over by then waits here.
            if not offer.get("loop_id") and nxt and not (offer.get("act_by") and policy.parse_iso(offer["act_by"]) < policy.parse_iso(nxt["at"])):
                store.mark_offer_delivered(str(offer["id"]), delivered_to="checkin")

    if quiet and not manual:
        out["held"] = "quiet_hours"
        leave_for_checkin()
        return out
    paused = policy.parse_iso(str(settings.get("paused_until") or ""))
    if paused is not None and paused > now_dt:
        out["held"] = "paused"
        return out
    # [proactivity-080] The extra-nudge allowance counts from local midnight (it was a rolling 24 hours).
    # What the night-before look found has its own.
    evening = [o for o in batch if str(o.get("chat_delivery_id") or "").startswith(EVENING)]
    if store.nudge_budget(now=now_utc, settings=settings)["used_up"]:
        batch = [o for o in batch if o not in evening]
        leave_for_checkin()
        batch = evening
        if not batch:
            out["held"] = "limit"
            return out
    if all(waits[str(o["id"])] for o in batch):
        out["held"] = waits[str(batch[0]["id"])]
        return out

    kept = _attempt(store, [str(o["id"]) for o in batch])
    if kept is not None:
        by_id = {str(o["id"]): o for o in batch}
        batch = [by_id[i] for i in kept["ids"]]
        text, tries, hid, ambig = kept["text"], kept["n"], kept["hand_off_id"], kept["ambig"]
        before = store.get_hand_off(hid) or {}
        if before.get("finished_at"):   # it ran after all; only the receipt was lost
            for offer in batch:
                store.close_offer_quietly(str(offer["id"]), note=f"Already looked at: {offer['title']}")
            store.set_meta(META_ATTEMPT, "")
            return out
        # Sent again now, so it is fresh again.
        store.save_hand_off(kind="nudge", context=str(before.get("context") or ""), hand_off_id=hid, now=now_utc)
    else:
        batch = batch[:MAX_PER_MESSAGE]
        loops: Dict[str, Mapping[str, Any]] = {}
        for offer in batch:
            if offer.get("loop_id"):
                loop = store.get_loop(str(offer["loop_id"]))
                if loop is not None:
                    loops[str(offer["loop_id"])] = loop
        lookup = bool(settings.get("chat_lookup", True))
        deck_cards = bool(store.deck_cards_enabled()) if hasattr(store, "deck_cards_enabled") else False
        ctx_text = nudge_context(batch, lookup=lookup, deck_cards=deck_cards)
        saved_ho = store.save_hand_off(kind="nudge", context=ctx_text, now=now_utc)
        hid = str(saved_ho["id"])
        text = nudge_body_text(batch, loops, hand_off_id=hid, day_words=day_words, home=home)
        tries = 0
        ambig = 0

    ids = [str(o["id"]) for o in batch]
    # Write-ahead record of the exact payload/ids BEFORE calling deliver_to_live_owner so a crash
    # after gateway admission still replays under the identical delivery_id (no duplicate sends).
    store.set_meta(META_ATTEMPT, json.dumps({"ids": ids, "text": text, "n": tries, "hand_off_id": hid, "ambig": ambig}))
    res = door.say(
        text,
        key=json.dumps([ids, tries, text]),
        state_db_path=store.resolve_state_db_path(),
        now=now_utc.timestamp() if now_utc is not None else None,
    )
    if not res.get("said"):
        why = str(res.get("why") or "refused")
        if why == "ambiguous":
            next_ambig = ambig + 1
            if next_ambig > MAX_AMBIGUOUS_RETRIES:
                # Avoid permanent queue head-of-line blocking on a durable terminal ambiguous receipt.
                for oid in ids:
                    store.mark_offer_delivered(oid, delivered_to="page")
                store.set_meta(META_ATTEMPT, "")
            else:
                store.set_meta(META_ATTEMPT, json.dumps({"ids": ids, "text": text, "n": tries, "hand_off_id": hid, "ambig": next_ambig}))
        elif why == "refused":
            store.set_meta(META_ATTEMPT, json.dumps({"ids": ids, "text": text, "n": tries, "hand_off_id": hid, "ambig": ambig}))
        elif why == "failed":
            store.set_meta(META_ATTEMPT, json.dumps({"ids": ids, "text": text, "n": tries + 1, "hand_off_id": hid, "ambig": 0}))
        elif why in ("busy", "not_running", "no_chat", "unavailable", "shared_chat", "paused"):
            # Nothing was sent to the gateway, so clear the write-ahead entry cleanly.
            store.set_meta(META_ATTEMPT, "")
        out["held"] = why
        return out
    store.set_meta(META_ATTEMPT, "")

    delivery_id = (EVENING if all(o in evening for o in batch) else "") + str(res["delivery_id"])
    store.set_hand_off_delivery(hid, delivery_id)
    store.mark_offers_said([str(o["id"]) for o in batch], delivery_id=delivery_id, keep_hours=KEEP_HOURS, now=now_utc)
    titles = [str(o["title"]) for o in batch]
    store.log_audit(
        event_type="said_in_chat",
        trigger=trigger,
        summary="Sent an urgent nudge about: " + "; ".join(titles) + ".",
        outcome="said",
        details={"offer_ids": [str(o["id"]) for o in batch], "delivery_id": res["delivery_id"], "hand_off_id": hid},
    )
    out.update(said=len(batch), waiting=eligible - len(batch), titles=titles)
    return out
