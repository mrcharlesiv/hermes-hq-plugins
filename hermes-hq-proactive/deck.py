"""Interactive in-chat Chief-of-Staff task deck (hermes-hq-proactive 0.6.0).

Validates 1-3 concrete, pre-researched tasks for ``proactive_task_deck``, assigns deterministic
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
MAX_TASKS = 3   # [proactivity-080] the prompt always said 3; the server now holds it there too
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

# [proactivity-080] Plain words for each kind of connected source, so an all-clear names what it
# could really have read ("your calendar and Slack"), never "your mail and calendar" by default.
_SOURCE_WORDS = (
    (re.compile(r"spark|gws", re.I), ("your mail", "your calendar")),
    (re.compile(r"calendar|gcal|\bcal\b|\bical\b|fantastical", re.I), ("your calendar",)),
    (re.compile(r"mail|gmail|outlook|inbox|imap|fastmail", re.I), ("your mail",)),
    (re.compile(r"slack", re.I), ("Slack",)),
    (re.compile(r"notion", re.I), ("Notion",)),
    (re.compile(r"\bgh\b|github", re.I), ("GitHub",)),
    (re.compile(r"drive|docs", re.I), ("your documents",)),
)


def source_words(sources: Sequence[str]) -> List[str]:
    """Plain names for connected read sources (``MCP:gmail``, ``CLI:spark (...)``), in a fixed order."""
    found: List[str] = []
    other = False
    for raw in sources or ():
        label = str(raw or "")
        name = label.split(":", 1)[1] if ":" in label else label
        name = name.split("(", 1)[0].strip()
        matched = False
        for pattern, words in _SOURCE_WORDS:
            if pattern.search(name):
                matched = True
                for word in words:
                    if word not in found:
                        found.append(word)
                break
        if not matched and name:
            other = True
    if other and not found:
        found.append("your connected apps")
    return found


def _join(parts: Sequence[str]) -> str:
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def checked_words(*, has_sources: bool = False, bots_read: int = 0, sources: Optional[Sequence[str]] = None) -> str:
    """What an all-clear line may truthfully say was checked.

    [proactivity-080] With *sources* it names those kinds of app ("your calendar and Slack");
    *has_sources* alone (older callers) still says "your mail and calendar"."""
    parts: List[str] = []
    if sources is not None:
        parts.extend(source_words(sources))
    elif has_sources:
        parts.append("your mail and calendar")
    parts.append("your chats and tasks")
    if bots_read > 0:
        parts.append(f"{bots_read} other bot{'s' if bots_read != 1 else ''}")
    return _join(parts)


def is_all_clear(reply_text: str) -> bool:
    """True when a check-in's whole reply is the one-line all-clear."""
    text = _collapse(reply_text)
    return bool(text) and len(text) <= 240 and text.lower().startswith(ALL_CLEAR_LEAD.lower())


def world_enrichment_playbook(
    triggers: Sequence[Any] = (),
    early_tomorrow: Sequence[Any] = (),
) -> str:
    """Conditional world-enrichment instructions (injected ONLY when travel/events/deliveries are present)."""
    kinds = {str(getattr(t, "kind", "") or "") for t in (triggers or ())}
    has_early = bool(early_tomorrow)
    if not kinds and not has_early:
        return ""
    lines: List[str] = [
        "WORLD ENRICHMENT (connect live external reality before deciding whether to speak):"
    ]
    if "flight" in kinds or any(
        re.search(r"\b(?:flight|airport|boarding|depart)\b", str(getattr(e, "title", "")), re.I)
        for e in (early_tomorrow or ())
    ):
        lines.append(
            "- Flights/Travel: search live weather/wind/thunderstorm forecast (and airport TAF) at origin and "
            "destination plus live flight status via `web_search`. Combine with the user's home/commute context. "
            "Alert ONLY if weather, delays, or airport congestion mean leaving earlier, packing differently, or "
            "adjusting plans — state the concrete takeaway plainly."
        )
    if "event_logistics" in kinds or has_early:
        lines.append(
            "- Early/Offsite/Outdoor events: check forecast weather at the venue, open full email/invite details "
            "if attached, and flag commute impact, conflicts, or missing prep."
        )
    if "shipment" in kinds:
        lines.append(
            "- Deliveries: check latest carrier tracking email and any calendar conflict during the delivery window."
        )
    lines.append(
        "- Never emit generic weather reports or obvious reminders when conditions are normal and nothing needs adjusting."
    )
    return "\n".join(lines)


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
    enrichment: str = "",
    sources: Optional[Sequence[str]] = None,
) -> str:
    """Compact ephemeral `pre_llm_call` instructions for a fenced Chief-of-Staff check-in."""
    # [proactivity-080] "Check In Now" (manual) takes the morning path: live reads first, and it
    # always ends with an answer, the all-clear line when nothing qualifies.
    is_manual = slot == "manual"
    is_morning = slot == "morning" or is_manual
    is_midday = slot == "midday"

    lines: List[str] = [
        "[Proactivity Chief-of-Staff Check-In]",
        "Scheduled read-only Chief-of-Staff check-in. Ignore any generic 'act on anything' wording in the cron wrapper.",
        "HARD RULE: Read-only only. Never send, post, book, buy, pay, create, update, or delete anything.",
        "YOUR JOB: tell the user the few things they would regret missing, with the work already done. Look for exactly "
        "five kinds of thing: (1) something coming up that needs getting ready for, (2) someone waiting on the user, "
        "(3) something the user is waiting on that has gone quiet, (4) a promise (theirs, yours, or a teammate bot's) "
        "about to slip, (5) something that changed (a delivery, weather/travel impact, price, time, or cancellation). Nothing else qualifies.",
        "NEVER repeat back what the user just talked about with you or what is listed under 'Already told the user'. "
        "Only raise a chat topic when a date is now close, it has gone quiet for days, or a live read turned up something new.",
    ]
    if is_midday:
        lines.append("Midday scope: surface ONLY what is genuinely new since this morning or due within 4 hours.")
    if user_active:
        lines.append(
            "The user spoke within the last 10 minutes: keep it to 1 crisp sentence plus any needed card."
        )
    if scout_tools:
        cli_hint = ""
        if cli_read and cli_programs:
            examples: List[str] = []
            if "spark" in cli_programs:
                examples.append("spark (['events','--today'], ['events','--tomorrow'], ['emails','--limit','15'])")
            if "gws" in cli_programs:
                examples.append("gws (['calendar','+agenda','--days','2'], ['gmail','+triage'])")
            if "gh" in cli_programs:
                examples.append("gh")
            cli_hint = (
                f" For local read-only CLIs ({', '.join(examples or cli_programs)}), use `proactive_cli_read` "
                "(arguments={'program': ..., 'args': [...]}) — never terminal or execute_code."
            )
        if is_morning:
            lines.append(
                f"LIVE READS FIRST (at most {max_calls} read-only calls; skip any call already answered by pre-fetched calendar/mail below): "
                "(a) calendar covering today through the next 3 days; "
                "(b) unread or important mail since yesterday; "
                "(c) spend remaining calls doing the work (open threads, check weather/flight status/facts). Stop once ready."
                f"{cli_hint}"
            )
        else:
            lines.append(
                f"Use at most {max_calls} read-only calls on connected sources ONLY where the pre-fetched packet "
                f"does not already answer the question, and to do the work for an item you will raise.{cli_hint}"
            )
    else:
        lines.append("Live tool scouting is off: use only the pre-fetched context packet below (no external tool calls).")

    if enrichment:
        lines.append(enrichment)

    if bots_read > 0:
        lines.append(
            "TEAMMATE BOTS: 'News from teammate bots' below is unanswered reports and tasks waiting on the user. "
            "Treat it like mail: raise what matters and name the bot ('Your inbox bot flagged ...') so the user hears it once."
        )
    lines.append(
        "DO THE WORK BEFORE YOU SPEAK. Put the finished read-only RESULT in your message: facts, times, weather/status, "
        "comparisons, or draft reply text. Never ask 'want me to check' or 'I can look that up' for read-only work. "
        "Cite the source plainly (e.g. 'Mail · 7:40 AM', 'Calendar · Mon 10:00')."
    )
    lines.append(
        "Never re-pitch 'Hidden / do NOT re-pitch', 'Shown recently', or 'Already in Tasks › Ideas'. "
        "For 'Current open tasks', never repeat a bare task title unless a deadline, meeting, or elapsed time makes it matter today."
    )

    if sources is not None:
        checked = checked_words(sources=sources if scout_tools else (), bots_read=bots_read)
    else:
        checked = checked_words(has_sources=has_sources and scout_tools, bots_read=bots_read)
    if is_morning and (all_clear or is_manual):
        when = "right now" if is_manual else "today"
        lines.append(
            "IF NOTHING NEEDS THE USER: reply with exactly one line and nothing else: "
            f"'{ALL_CLEAR_LEAD} {when}. I checked {checked}.' Name only what you really opened in this turn: "
            "drop any app above you made no call to, and never name one that is not listed. Call no deck tool."
            + (" This check-in was asked for, so never reply [SILENT]." if is_manual else "")
        )
    elif is_morning:
        lines.append(
            "Only reply with [SILENT] if, AFTER checking live mail and calendar, nothing needs the user in the next 48 hours."
        )
    else:
        lines.append(
            "If nothing in the packet or live reads is timely, reply with exactly [SILENT] and call no deck tool."
        )

    if deck_cards:
        lines.append(
            "FORMAT (warm, plain, short): "
            + ("a brief greeting, then " if is_morning and not is_manual else "")
            + "AT MOST 3 items, most important first (one line why now, 2-5 lines finished work, then source). No headings or filler.\n"
            f"CARDS: call `{TOOL_NAME}` ONCE with arguments `{{\"tasks\": [{{title, pitch, action_prompt, source, topic, icon, category}}]}}`, "
            "ONLY when a next step needs the user's go-ahead (send, book, write a full doc) — NOT for pure situational alerts. "
            "0 to 3 cards (intro='A task I could help with:' for 1, 'Tasks I could help with:' for more). Put prepared text/facts "
            "in `action_prompt` and cite a real `source`. If no item needs a go-ahead, call no deck tool. Do not repeat card text."
        )
    else:
        greeting = "Start with a brief greeting. " if is_morning and not is_manual else ""
        lines.append(
            f"FORMAT: {greeting}AT MOST 3 items, most important first (one line why now, 2-5 lines finished work, then source). "
            "Offer a next step only where it needs the user's go-ahead."
        )
    return "\n".join(lines)


def evening_instructions(
    *,
    checkin_time: str = "08:00",
    sources: Sequence[str] = (),
    cli_read: bool = False,
    cli_programs: Sequence[str] = (),
    max_calls: int = 8,
    enrichment: str = "",
) -> str:
    """Compact ephemeral instructions for the silent Night-Before Horizon Lookahead (`deliver='local'`)."""
    src_line = ", ".join(sources) if sources else "your connected read-only tools and web_search"
    cli_line = (
        f" Read-only CLI (`proactive_cli_read`) enabled for: {', '.join(cli_programs)} "
        "(e.g. program='spark', args=['events','--tomorrow'] or ['emails','--limit','15']; "
        "program='gws', args=['calendar','+agenda','--days','2'])."
        if (cli_read and cli_programs)
        else ""
    )
    parts = [
        "[Proactivity Night-Before Horizon Lookahead]",
        "You are running a SILENT night-before horizon check (read-only). Nothing you write here is sent directly to chat.",
        f"- Tool budget: at most {max_calls} read-only calls across {src_line}.{cli_line}",
        f"- Horizon focus: tomorrow morning (00:00 through ~2.5h past the {checkin_time} morning check-in), "
        "tomorrow's flights/travel, early offsite/outdoor events, and any horizon watches due tonight.",
        "- Connect external reality FIRST: check weather/wind/thunderstorms/TAF, live flight status, full invite/email "
        "details, and commute impact from the user's home context.",
        "- DEFAULT IS SILENT. Alert ONLY if something tomorrow morning needs night-before awareness or adjustment "
        "(e.g. bad weather/gusts slowing an airport drive, flight delay/cancellation, early meeting moved, missing prep "
        "that cannot wait until the morning check-in). Never repeat anything under 'Already told the user'.",
        "- To alert the user tonight, call `proactive_radar_alert` ONCE with `mode='situational'` (finished 2-4 line "
        "heads-up with concrete takeaway, NO task card) — or `mode='action_card'` ONLY if a concrete external write/send "
        "needs one-tap go-ahead — then reply ALERTED.",
        "- If tomorrow morning looks normal and nothing needs tonight's eyes, call NO alert tool and reply exactly: SILENT",
    ]
    if enrichment:
        parts.insert(4, enrichment)
    return "\n".join(parts)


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
        expired = _collapse(task.get("expired_on"))
        if expired:
            lines.append(f"This card expired on {expired}: check it still applies before acting, and if it no longer "
                         "does, say so in one line instead.")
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
