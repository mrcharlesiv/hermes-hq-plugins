"""Interactive in-chat Chief-of-Staff task deck (hermes-hq-proactive 0.6.0).

Validates 1-4 concrete, pre-researched tasks for ``proactive_task_deck``, assigns deterministic
``card_id``s, carries optional ``topic`` and ``source`` labels, and builds the ``pre_llm_call``
execution plan when the user taps Start on a card.

0.6.0 changes:
- Removed the 1,500-char ``SCOUT_HEAD`` / ``scout_hand_off_text`` prompt-in-header hack (which
  embedded literal ``[SILENT]`` and broke Hermes HQ's ``Deliveries.swift`` parser). Check-in
  instructions are now injected ephemerally via ``pre_llm_call`` using ``packet.py``.
- ``proactive_task_deck`` returns full admitted card objects (including ``card_id``, ``title``,
  ``pitch``, ``action_prompt``, ``icon``, ``category``, ``source``, ``loop_id``) so clients
  render ONLY server-admitted cards using server-issued IDs.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

TOOL_NAME = "proactive_task_deck"
DEFAULT_INTRO = "Tasks I could help with:"
MAX_TASKS = 4
ICONS = ("lightbulb", "draft", "compare", "research", "calendar", "followup")

START_MARK_LEAD = "[Hermes HQ proactive "
_START_MARK_RE = re.compile(r"^\s*\[Hermes HQ proactive ([a-z0-9_-]{6,32}):\s*(start|hide)\]", re.I)

# Legacy symbol kept empty-safe for callers checking older 0.5 hand-off prefixes.
SCOUT_JOB_NAME = "Proactivity"
SCOUT_HEAD = (
    f'[Cronjob "{SCOUT_JOB_NAME}" output — scheduled job, not the user. '
    "From the Proactivity plugin, Chief-of-Staff check-in: "
)


def _collapse(text: Any) -> str:
    return " ".join(str(text or "").split()).strip()


def card_id(title: str, pitch: str) -> str:
    """Deterministic card ID matching Swift's ``ProactiveDeckCards.cardId``."""
    norm = f"{_collapse(title).lower()}\n{_collapse(pitch).lower()}"
    return "pt-" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:10]


def is_scout_hand_off(user_message: str) -> bool:
    """True for 0.6 check-in envelopes or legacy 0.5 Chief-of-Staff hand-off headers."""
    text = (user_message or "").lstrip()
    if text.startswith(SCOUT_HEAD):
        return True
    try:
        from . import turns
    except ImportError:
        import sys
        turns = sys.modules.get("hermes_hq_proactive_turns")  # type: ignore[assignment]
    if turns is not None:
        m = turns.parse_marker(text)
        return m is not None and m.kind == "checkin"
    return False


def parse_card_action(user_message: str) -> Optional[tuple[str, str]]:
    """Return ``(card_id, action)`` when *user_message* begins with a proactive card mark."""
    if not user_message:
        return None
    m = _START_MARK_RE.match(user_message)
    if not m:
        return None
    return m.group(1), m.group(2).lower()


def validate_tasks(
    raw_tasks: Any,
    *,
    validate_safety: Callable[[str, str, str], tuple[bool, str]],
    valid_categories: Sequence[str],
    require_source: bool = False,
) -> tuple[List[Dict[str, Any]], List[str]]:
    """Clean up to ``MAX_TASKS`` task proposals, returning ``(valid, rejected_reasons)``."""
    if not isinstance(raw_tasks, list):
        return [], ["tasks must be a non-empty list."]
    cleaned: List[Dict[str, Any]] = []
    rejected: List[str] = []
    seen_ids: set[str] = set()
    valid_cat_set = set(valid_categories)

    for raw in raw_tasks[: MAX_TASKS * 2]:
        if len(cleaned) >= MAX_TASKS:
            break
        if not isinstance(raw, Mapping):
            continue
        title = _collapse(raw.get("title"))[:90]
        pitch = _collapse(raw.get("pitch") or raw.get("summary"))[:320]
        action_prompt = str(raw.get("action_prompt") or raw.get("suggested_action") or "").strip()[:1600]
        source = _collapse(raw.get("source"))[:80]
        topic = _collapse(raw.get("topic"))[:60]
        if len(title) < 4 or len(pitch) < 8:
            rejected.append(f"Skipped incomplete task '{title or '(untitled)'}'.")
            continue
        if require_source and not source:
            rejected.append(f"Skipped '{title}': include a short `source` citing the calendar event, chat, or doc.")
            continue
        if not action_prompt:
            action_prompt = f"{title}. Context: {pitch}"
        ok, reason = validate_safety(title, pitch, action_prompt)
        if not ok:
            rejected.append(f"Blocked '{title}': {reason}")
            continue
        cid = card_id(title, pitch)
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        icon = str(raw.get("icon") or "lightbulb").strip().lower()
        if icon not in ICONS:
            icon = "lightbulb"
        cat = str(raw.get("category") or "prepared_draft").strip().lower()
        if cat not in valid_cat_set:
            cat = "prepared_draft"
        loop_id = str(raw.get("loop_id") or "").strip() or None
        cleaned.append({
            "card_id": cid,
            "icon": icon,
            "title": title,
            "pitch": pitch,
            "action_prompt": action_prompt,
            "category": cat,
            "topic": topic,
            "source": source,
            "loop_id": loop_id,
        })
    return cleaned, rejected


ALL_CLEAR_LEAD = "Nothing needs you"


def checked_words(*, has_sources: bool, bots_read: int) -> str:
    """What an all-clear line may truthfully say was checked."""
    parts: List[str] = []
    if has_sources:
        parts.append("your mail and calendar")
    parts.append("your chats and tasks")
    if bots_read > 0:
        parts.append(f"{bots_read} other bot{'s' if bots_read != 1 else ''}")
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def is_all_clear(reply_text: str) -> bool:
    """True when a check-in's whole reply is the one-line all-clear."""
    text = _collapse(reply_text)
    return bool(text) and len(text) <= 240 and text.lower().startswith(ALL_CLEAR_LEAD.lower())


def checkin_instructions(
    *,
    slot: str = "morning",
    deck_cards: bool = True,
    scout_tools: bool = True,
    cli_read: bool = False,
    cli_programs: Sequence[str] = (),
    user_active: bool = False,
    max_calls: int = 10,
    all_clear: bool = True,
    bots_read: int = 0,
    has_sources: bool = True,
) -> str:
    """Compact ephemeral `pre_llm_call` instructions for a fenced Chief-of-Staff check-in."""
    is_morning = slot == "morning"
    is_midday = slot == "midday"

    lines: List[str] = [
        "[Proactivity Chief-of-Staff Check-In]",
        "This is your scheduled, read-only Chief-of-Staff check-in. Ignore any generic 'act on anything' wording in the cron wrapper above.",
        "HARD RULE: Read-only only. Never send, post, book, buy, pay, create, update, or delete anything. Mutating tools are blocked.",
        "YOUR JOB: tell the user the few things they would regret missing, with the work already done. Look for exactly "
        "five kinds of thing: (1) something coming up that needs getting ready for, (2) someone waiting on the user, "
        "(3) something the user is waiting on that has gone quiet, (4) a promise (theirs, yours, or a teammate bot's) "
        "about to slip, (5) something that changed (a delivery, a price, a time, a cancellation). Nothing else qualifies.",
        "NEVER repeat back what the user just talked about with you. A next step from a conversation they had is not "
        "news to them. Only raise a chat topic when a date is now close, it has gone quiet for days, or a live read "
        "turned up something new about it.",
    ]
    if is_midday:
        lines.append("Midday scope: surface ONLY what is genuinely new since this morning or due within 4 hours.")
    if user_active:
        lines.append(
            "The user was talking to you within the last 10 minutes: keep it to 1 crisp sentence plus the deck, "
            "and do not interrupt their active thread unless something is truly timely."
        )
    if scout_tools:
        cli_hint = ""
        if cli_read and cli_programs:
            examples: List[str] = []
            if "spark" in cli_programs:
                examples.append("spark (e.g. ['emails', '--limit', '15'], ['events'])")
            if "gws" in cli_programs:
                examples.append("gws")
            if "gh" in cli_programs:
                examples.append("gh")
            cli_hint = (
                f" For local read-only CLIs ({', '.join(examples or cli_programs)}), call `proactive_cli_read` "
                "(arguments={'program': ..., 'args': [...]}) — do NOT use terminal or execute_code."
            )
        if is_morning:
            lines.append(
                f"LIVE READS FIRST (at most {max_calls} read-only calls in all, so plan them): "
                "(a) one calendar read covering today through the next 3 days; "
                "(b) one mail read of unread or important messages since yesterday; "
                "(c) spend the rest on doing the work for the items you will raise (open the thread, pull the "
                f"address or time, look up the fact). Stop reading once you have what you need.{cli_hint}"
            )
        else:
            lines.append(
                f"Use at most {max_calls} read-only tool calls on the connected sources listed below "
                f"(calendar over the next 24-48h, unanswered mail or messages) ONLY where the pre-fetched packet "
                f"does not already answer the question, and to do the work for an item you will raise.{cli_hint}"
            )
    else:
        lines.append("Live tool scouting is off: use only the pre-fetched context packet below (no external tool calls).")

    if bots_read > 0:
        lines.append(
            "TEAMMATE BOTS: 'News from teammate bots' below is what the user's other bots reported that the user has "
            "not answered, and tasks of theirs waiting on the user. Treat it like mail: raise what matters and name "
            "the bot ('Your inbox bot flagged ...'). You speak for all of them, so the user hears it once, from you."
        )
    lines.append(
        "DO THE WORK BEFORE YOU SPEAK. For each item you raise, do the read-only part now and put the RESULT in your "
        "message: the facts you looked up, the times and addresses, the comparison, the text of the reply you would "
        "send. Never write 'I can look that up', 'want me to check', or 'prepare a note' for something you could have "
        "read or written in this turn. Say plainly what each item came from (e.g. 'Mail · 7:40 AM', 'Calendar · Mon 10:00', "
        "'Inbox bot · yesterday')."
    )
    lines.append(
        "Never re-pitch anything in 'Hidden / do NOT re-pitch', 'Shown recently', or 'Already in Tasks › Ideas'. "
        "For 'Current open tasks', never repeat a bare task title: raise a task only where a real deadline, an "
        "upcoming meeting, or elapsed time makes it matter today."
    )

    checked = checked_words(has_sources=has_sources and scout_tools, bots_read=bots_read)
    if is_morning and all_clear:
        lines.append(
            "IF NOTHING NEEDS THE USER: do not go silent in the morning. After your reads, reply with exactly one "
            f"line and nothing else: '{ALL_CLEAR_LEAD} today. I checked {checked}.' (name only what you really "
            "read) and call no deck tool. Use it only when there is truly nothing: no meeting to get ready for in the "
            "next 48 hours, nobody waiting, nothing slipping, nothing changed."
        )
    elif is_morning:
        lines.append(
            "Only reply with [SILENT] if, AFTER checking live mail and calendar, there is genuinely nothing: no meeting "
            "to get ready for in the next 48 hours, nobody waiting, nothing slipping, nothing changed."
        )
    else:
        lines.append(
            "If nothing in the packet or live reads is timely or worth the user's attention, reply with exactly "
            "[SILENT] and call no deck tool."
        )

    if deck_cards:
        lines.append(
            "FORMAT (warm, plain, short, like a great Chief of Staff): "
            + ("a brief greeting, then " if is_morning else "")
            + "AT MOST 3 items, most important first. Each item: one line saying what it is and why now, then the "
            "finished work under it (2-5 short lines), then its source. No headings, no filler, no list of things you "
            "checked.\n"
            f"CARDS: call `{TOOL_NAME}` ONCE, only for items where a next step needs the user's go-ahead or would take "
            "longer than this check-in (send this reply, book this slot, write the full document). One card per such "
            "item, 0 to 3 cards (intro='A task I could help with:' for 1, 'Tasks I could help with:' for more). Put what "
            "you already prepared (the draft text, the facts) into the card's `action_prompt` so Start finishes it "
            "without redoing the reading. Every card MUST cite a real `source`. If no item needs a go-ahead, call no "
            "deck tool. Do not repeat card text in prose."
        )
    else:
        greeting = "Start with a brief natural greeting (e.g. 'Good morning.'). " if is_morning else ""
        lines.append(
            f"FORMAT: {greeting}AT MOST 3 items, most important first. Each item: one line saying what it is and why "
            "now, then the finished work under it (2-5 short lines), then its source. Offer a next step only where it "
            "needs the user's go-ahead."
        )
    return "\n".join(lines)


def start_context(task: Optional[Mapping[str, Any]], *, fallback_text: str = "") -> str:
    """Context injected on ``pre_llm_call`` when the user taps/swipes Start on a task card."""
    if task is not None:
        title = _collapse(task.get("title"))
        pitch = _collapse(task.get("pitch"))
        plan = str(task.get("action_prompt") or "").strip()
        source = _collapse(task.get("source"))
        loop_id = str(task.get("loop_id") or "").strip()
        lines = [
            f"[Proactivity Task Started: {title}]",
            "The user tapped Start on your proactive task card. Begin executing immediately — do not ask permission to start.",
        ]
        if source:
            lines.append(f"Source cited: {source}")
        if pitch:
            lines.append(f"What you offered: {pitch}")
        if plan:
            lines.append(f"Execution plan: {plan}")
        if loop_id:
            lines.append(f"Related open item id: {loop_id} (close with proactive_loop_resolve if settled).")
        lines.append(
            "Use your tools to gather any needed facts and deliver the finished draft, analysis, or plan directly in "
            "this reply. Never send an email/message or modify external systems without approval — if an external send "
            "is the next step, stage it with draft_message or ask_to_act."
        )
        return "\n".join(lines)

    return (
        "[Proactivity Task Started]\n"
        "The user tapped Start on a proactive task card you offered earlier in this chat. "
        "Begin executing it immediately using your tools and deliver the finished draft or analysis here. "
        "Do not send external messages or mutate external systems without approval."
        + (f"\nCard note: {_collapse(fallback_text)[:400]}" if fallback_text else "")
    )
