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


def checkin_instructions(
    *,
    slot: str = "morning",
    deck_cards: bool = True,
    scout_tools: bool = True,
    cli_read: bool = False,
    cli_programs: Sequence[str] = (),
    user_active: bool = False,
    max_calls: int = 8,
) -> str:
    """Compact ephemeral `pre_llm_call` instructions for a fenced Chief-of-Staff check-in."""
    is_morning = slot == "morning"
    is_midday = slot == "midday"

    lines: List[str] = [
        "[Proactivity Chief-of-Staff Check-In]",
        "This is your scheduled, read-only Chief-of-Staff check-in. Ignore any generic 'act on anything' wording in the cron wrapper above.",
        "HARD RULE: Read-only only. Never send, post, book, buy, pay, create, update, or delete anything. Mutating tools are blocked.",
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
                f"LIVE READS FIRST: Before deciding what to say (or staying silent), make 1-4 quick read-only checks "
                f"(at most {max_calls} total) across the connected sources below — especially recent unread/important "
                f"email, calendar events over the next 3-5 days, and active messages.{cli_hint}"
            )
        else:
            lines.append(
                f"Use at most {max_calls} read-only tool calls to check live connected sources listed below "
                f"(calendar over the next 24-48h, unanswered email/Slack, active docs/Notion) ONLY where the "
                f"pre-fetched packet does not already answer the question.{cli_hint}"
            )
    else:
        lines.append("Live tool scouting is off: use only the pre-fetched context packet below (no external tool calls).")

    lines.append(
        "Never re-pitch anything in 'Hidden / do NOT re-pitch', 'Shown recently', or 'Already in Tasks › Ideas'. "
        "For 'Current open tasks', never repeat a bare task title as a duplicate card — instead, surface 1-2 crisp, "
        "specific updates where a real deadline, upcoming meeting, or elapsed time matters, and offer concrete prep "
        "or next-step cards."
    )
    if is_morning:
        lines.append(
            "Only reply with [SILENT] if — AFTER checking live email/calendar — there is genuinely nothing new, "
            "no upcoming meeting within 48 hours, no queued finding, and no active task update worth mentioning."
        )
    else:
        lines.append(
            "If nothing in the packet or live reads is timely or worth the user's attention, reply with exactly "
            "[SILENT] and call no deck tool."
        )

    if deck_cards:
        if is_morning:
            lines.append(
                "Format (warm, human, crisp — like a great Chief of Staff):\n"
                "1. Opening (1-2 sentences): Brief natural greeting + the single sharpest live finding (e.g. an urgent "
                "or notable email, security alert, schedule conflict, or fresh change since yesterday).\n"
                "2. 'Updates on your current tasks:' (optional, 1-3 short numbered items): Only tasks where an upcoming "
                "meeting, overdue date ('X days past...'), or new info makes it actionable today — include a clear "
                "recommendation or concrete offer.\n"
                f"3. Card deck: Call `{TOOL_NAME}` ONCE with 1-4 concrete, pre-researched next steps you can execute "
                "immediately when the user taps Start (use intro='A task I could help with:' for 1 card, or "
                "'Tasks I could help with:' for 2-4 cards). Every card MUST cite a real `source` (e.g. 'Email · 7:40 AM', "
                "'Calendar · Mon 10:00', 'Bot Chat · yesterday') and specific dates/docs/facts. Do not repeat card text in prose."
            )
        else:
            lines.append(
                "Otherwise: Write ONE short, warm, specific opening note (1-3 sentences max) about the single "
                "most important decision, conflict, or commitment needing the user. No headings, no bullet dumps, no boilerplate. "
                f"Then call `{TOOL_NAME}` ONCE with intro='A task I could help with:' (1 card) or 'Tasks I could help with:' "
                "(2-4 cards) and tasks=[{'title', 'pitch', 'action_prompt', 'source', 'topic', 'icon'}] for 1 to 4 concrete, "
                "pre-researched tasks you can start immediately when the user taps Start. Every card MUST cite a real `source` "
                "and specific dates/docs/facts. Do not repeat card text in prose."
            )
    else:
        greeting = "Start with a brief natural greeting (e.g. 'Good morning.'). " if is_morning else ""
        lines.append(
            f"Otherwise: {greeting}Write ONE short, warm, specific check-in (1-3 sentences) plus at most 3 crisp 1-line "
            "updates or offers of concrete things you can draft or prepare right now, each citing the real meeting, date, or doc."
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
