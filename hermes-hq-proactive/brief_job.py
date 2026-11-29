"""Backward-compatible shim over ``checkin.py`` (hermes-hq-proactive 0.6.0).

0.6.0 replaced the two-turn agent cron brief with a ``no_agent=True`` script job that delivers
straight into Bot Chat in one fenced turn (``checkin.py``). This module preserves the old
imports and ``reconcile(store, ...) -> "on"|"off"|"unavailable"`` return value for older callers
and tests.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Optional

try:
    from . import checkin, deck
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

    deck = _load("hermes_hq_proactive_deck", "deck.py")
    checkin = _load("hermes_hq_proactive_checkin", "checkin.py")

JOB_NAME = checkin.SLOTS["morning"]
JOB_MARK = checkin.JOB_MARK
META_JOB_ID = checkin.META_JOB_ID["morning"]
META_JOB_STATE = checkin.META_JOB_STATE
SILENT = checkin.SILENT

bot_home = checkin.bot_home
run_job_id = checkin.run_job_id
is_brief_run = checkin.is_brief_run


def schedule_for(hour: int) -> str:
    return f"0 {max(0, min(23, int(hour)))} * * *"


def wanted(settings: Mapping[str, Any]) -> bool:
    return checkin._slot_wanted(settings, "morning")


def reconcile(store: Any, *, cron_jobs: Any = None, home: Optional[Path] = None) -> str:
    return checkin.reconcile(store, cron_jobs=cron_jobs, home=home).get("morning", "unavailable")


def context_for_run(
    brief: Optional[Mapping[str, Any]],
    *,
    scout_tools: bool = False,
    deck_cards: bool = False,
    focus_note: str = "",
    skip_note: str = "",
    suppressed_categories: tuple[str, ...] = (),
) -> str:
    """Legacy fallback context if a pre-0.6 agent brief run is still in flight."""
    highlights = list((brief or {}).get("highlights") or [])
    if scout_tools:
        instr = deck.checkin_instructions(slot="morning", deck_cards=deck_cards, scout_tools=True)
        lines = ["Proactivity brief items:", instr]
        if focus_note:
            lines.append(f"Watch for: {focus_note[:220]}")
        if skip_note:
            lines.append(f"Leave alone: {skip_note[:220]}")
        if highlights:
            lines.append("Tracked open items:")
            for h in highlights[:8]:
                note = f" ({h['note']})" if h.get("note") else ""
                lines.append(f"- {h.get('title', '')}{note}")
        return "\n".join(line for line in lines if line)

    if not highlights:
        return "Proactivity brief items:\nNothing to report today."
    lines = [
        "Proactivity brief items:",
        "Use only the items below (do not call tools). Write at most 6 short plain lines, most pressing first, "
        "ending with: 'These are reminders only. Nothing here has been done or sent.'",
        str((brief or {}).get("summary") or "").strip(),
    ]
    for h in highlights[:8]:
        note = f" ({h['note']})" if h.get("note") else ""
        lines.append(f"- {h.get('title', '')}{note}")
    return "\n".join(line for line in lines if line)
