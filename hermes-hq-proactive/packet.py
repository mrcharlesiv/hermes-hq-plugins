"""Deterministic read-only Chief-of-Staff context packet builder (0.6.0).

Assembles a compact, redacted local snapshot, small enough that Hermes hands it over whole
(`context_room`), before a check-in LLM turn starts. Every read is local
and read-only (`mode=ro`, `PRAGMA query_only=ON`, 2 s busy timeout).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from . import cli_read, clock, deck, policy, prefetch, session_scan, tasks_link, taste, watches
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
    deck = _load("hermes_hq_proactive_deck", "deck.py")
    cli_read = _load("hermes_hq_proactive_cli_read", "cli_read.py")
    prefetch = _load("hermes_hq_proactive_prefetch", "prefetch.py")
    watches = _load("hermes_hq_proactive_watches", "watches.py")
    session_scan = _load("hermes_hq_proactive_session_scan", "session_scan.py")
    tasks_link = _load("hermes_hq_proactive_tasks_link", "tasks_link.py")
    taste = _load("hermes_hq_proactive_taste", "taste.py")

_MORE = "- … (more, not shown)"
# Hermes swaps a longer `pre_llm_call` context for a stub: above 10,000 characters until December 2026,
# above 100,000 since. A full day of a busy user fits in MAX_CONTEXT_CHARS.
MIN_CONTEXT_CHARS, MAX_CONTEXT_CHARS = 8800, 14000
USER_ACTIVE_MINUTES = 10.0
CHECKIN_READS = 10      # look-ups a check-in is told it may make (the fence allows a few more)
MAX_BOTS_READ = 16      # teammate bots whose chats and tasks one check-in reads


@dataclass(frozen=True)
class BotDigest:
    bot: str
    human_lines: Tuple[str, ...]
    attention_tasks: Tuple[str, ...]
    # What the bot said on its own (after a job or a notice) that nobody has answered yet.
    reports: Tuple[str, ...] = ()
    newest: float = 0.0


@dataclass(frozen=True)
class Packet:
    now_local: datetime
    slot: str
    since: datetime
    user_active: bool
    bot_chat: Tuple[session_scan.HumanLine, ...] = ()
    other_chats: Tuple[session_scan.HumanLine, ...] = ()
    bot_promises: Tuple[session_scan.HumanLine, ...] = ()
    tasks: Tuple[tasks_link.TaskRow, ...] = ()
    ideas_titles: Tuple[str, ...] = ()
    loops: Tuple[Mapping[str, Any], ...] = ()
    queued_finds: Tuple[Mapping[str, Any], ...] = ()
    other_bots: Tuple[BotDigest, ...] = ()
    # Every teammate bot that was read, quiet ones included (so an all-clear can say how many).
    bots_read: Tuple[str, ...] = ()
    taste_digest: taste.TasteDigest = field(
        default_factory=lambda: taste.TasteDigest(started=(), hidden=(), recent_shown=(), suppressed_count=0)
    )
    sources: Tuple[str, ...] = ()
    focus_note: str = ""
    skip_note: str = ""
    recent_bot_said: Tuple[str, ...] = ()
    raised: Tuple[Mapping[str, Any], ...] = ()   # what Proactivity told the user in the last three days
    prefetch_text: str = ""
    gbrain_text: str = ""
    horizon_triggers: Tuple[watches.HorizonTrigger, ...] = ()
    early_tomorrow: Tuple[prefetch.CalendarEvent, ...] = ()
    quiet_days: int = 3

    def is_quiet(self) -> bool:
        """True when nothing new arrived since the last check-in and nothing is due within 4 hours."""
        if self.bot_chat or self.other_chats or self.queued_finds:
            return False
        now_utc = self.now_local.astimezone(timezone.utc)
        for t in self.tasks:
            due = tasks_link._parse_due(t.due)
            if due is not None and (due - now_utc).total_seconds() <= 4 * 3600:
                return False
            # Only treat `needs_you`/`ready` as midday delta if updated since the previous check-in.
            if t.status in ("needs_you", "ready"):
                upd = policy.parse_iso(t.updated_at)
                if upd is not None and upd >= self.since:
                    return False
        for lp in self.loops:
            due = policy.parse_iso(lp.get("due_at"))
            if due is not None and (due - now_utc).total_seconds() <= 4 * 3600:
                return False
        if self.horizon_triggers:
            return False
        if any(b.reports or b.human_lines or b.attention_tasks for b in self.other_bots):
            return False
        return True

    def to_summary_dict(self) -> Dict[str, Any]:
        return {
            "slot": self.slot,
            "local_time": self.now_local.strftime("%Y-%m-%d %H:%M"),
            "since": policy.iso_utc(self.since),
            "user_active": self.user_active,
            "counts": {
                "bot_chat": len(self.bot_chat),
                "other_chats": len(self.other_chats),
                "bot_promises": len(self.bot_promises),
                "tasks": len(self.tasks),
                "ideas": len(self.ideas_titles),
                "loops": len(self.loops),
                "queued_finds": len(self.queued_finds),
                "other_bots": len(self.other_bots),
                "bots_read": len(self.bots_read),
                "suppressed_topics": self.taste_digest.suppressed_count,
                "horizon_triggers": len(self.horizon_triggers),
                "recent_bot_said": len(self.recent_bot_said),
                "raised": len(self.raised),
            },
            "sources": list(self.sources),
        }

    def _bot_news(self, width: int) -> str:
        """What the teammate bots have for the user, each thing in at most *width* characters."""
        out = ["News from teammate bots (say which bot it came from; 'reported' = after its own job, no reply from the user yet):"]
        n = -2 if width > 200 else -1
        for bd in self.other_bots:
            said = (("reported", bd.reports[n:]), ("needs attention", bd.attention_tasks[:3]), ("the user told it", bd.human_lines[n:]))
            bits = [f"{what}: " + " | ".join(policy.mask_secrets(x)[:width] for x in things) for what, things in said if things]
            if bits:
                out.append(f"- @{bd.bot}: " + " · ".join(bits))
        return "\n".join(out)

    def render(self, max_chars: int = MAX_CONTEXT_CHARS) -> str:
        """Render the context packet within *max_chars*, dropping lowest-priority sections first."""
        mins_since = max(0, int((self.now_local.astimezone(timezone.utc) - self.since).total_seconds() // 60))
        hours_str = f"{mins_since // 60}h {mins_since % 60}m" if mins_since >= 60 else f"{mins_since}m"
        header = (
            f"Now: {self.now_local.strftime('%a %b %d, %H:%M')} ({self.slot} check-in; "
            f"delta window {hours_str}; user_active={'yes' if self.user_active else 'no'})"
        )

        # A check-in runs in the bot's own chat, so what was said there is in front of it already.
        in_own_chat = self.slot not in ("radar", "evening")
        sec: Dict[str, str] = {}

        src_lines: List[str] = []
        if self.sources:
            src_lines.append("Connected read sources: " + ", ".join(self.sources))
        if self.bots_read:
            src_lines.append(
                f"Teammate bots already read for you ({len(self.bots_read)}): " + ", ".join(self.bots_read[:MAX_BOTS_READ])
            )
        if src_lines:
            sec["sources"] = "\n".join(src_lines)

        notes_lines = []
        if self.focus_note:
            notes_lines.append("Watch for: " + policy.mask_secrets(self.focus_note[:220]))
        if self.skip_note:
            notes_lines.append("Leave alone: " + policy.mask_secrets(self.skip_note[:220]))
        if notes_lines:
            sec["notes"] = "\n".join(notes_lines)

        if self.tasks:
            t_lines = ["Current open tasks:"]
            for t in self.tasks[:12]:
                bits = [t.status]
                if t.due:
                    bits.append(f"due {t.due[:16]}")
                if t.bot and t.bot != "default":
                    bits.append(f"@{t.bot}")
                note = f" — {policy.mask_secrets(t.status_note[:80])}" if t.status_note else ""
                t_lines.append(f"- {policy.mask_secrets(t.title[:100])} ({', '.join(bits)}){note}")
            sec["tasks"] = "\n".join(t_lines)

        if self.bot_chat and not in_own_chat:
            b_lines = ["Recent Bot Chat messages from user, newest first:"]
            for ln in self.bot_chat[:-13:-1]:
                when = clock.to_local(datetime.fromtimestamp(ln.timestamp, tz=timezone.utc)).strftime("%b %d %H:%M")
                b_lines.append(f"- [{when}] {policy.mask_secrets(ln.text[:220])}")
            sec["bot_chat"] = "\n".join(b_lines)

        taste_lines: List[str] = []   # most important first: a tight packet loses the last lines
        if self.taste_digest.hidden:
            taste_lines.append("Hidden (never raise): " + "; ".join(self.taste_digest.hidden[:8]))
        if self.taste_digest.recent_shown:
            taste_lines.append("Shown recently (avoid repeating): " + "; ".join(self.taste_digest.recent_shown[:6]))
        if self.ideas_titles:
            taste_lines.append("Already in Tasks › Ideas (skip): " + "; ".join(t[:70] for t in self.ideas_titles[:6]))
        if self.taste_digest.started:
            taste_lines.append("Do more like this (started recently): " + "; ".join(self.taste_digest.started[:4]))
        if taste_lines:
            sec["taste"] = "\n".join(taste_lines)

        if self.loops:
            l_lines = ["Tracked open items (close with proactive_loop_resolve if settled):"]
            for lp in self.loops[:10]:
                l_lines.append(f"- {policy.mask_secrets(str(lp.get('title') or '')[:120])}{_loop_note(lp, self.now_local, self.quiet_days)}{_loop_from(lp)} [id={lp['id']}]{_loop_facts(lp, self.now_local)}")
            sec["loops"] = "\n".join(l_lines)

        if self.bot_promises and not in_own_chat:
            p_lines = ["Recent promises you made to the user, newest first:"]
            for ln in self.bot_promises[:-5:-1]:
                p_lines.append(f"- {policy.mask_secrets(ln.text[:160])}")
            sec["promises"] = "\n".join(p_lines)

        if self.other_chats:
            o_lines = ["Other recent private chats, newest first:"]
            for ln in self.other_chats[:-7:-1]:
                chat_lbl = ln.session_title[:40] or "Chat"
                o_lines.append(f"- ({chat_lbl}) {policy.mask_secrets(ln.text[:200])}")
            sec["other_chats"] = "\n".join(o_lines)

        if any(bd.reports or bd.attention_tasks or bd.human_lines for bd in self.other_bots):
            sec["other_bots"] = self._bot_news(290)

        if self.horizon_triggers:
            h_lines = ["Upcoming horizon watches due now (enrich with live reality before speaking):"]
            for tr in self.horizon_triggers[:5]:
                h_lines.append(f"- [{tr.kind}/{tr.milestone}] {policy.mask_secrets(tr.label[:110])} — {tr.reason}. {tr.enrichment_hint[:280]}")
            sec["horizon"] = "\n".join(h_lines)

        for part in filter(None, self.prefetch_text.split("\n\n")):
            sec["mail" if part.startswith(("New mail", "No new mail")) else "calendar"] = part

        if self.gbrain_text:
            sec["gbrain"] = self.gbrain_text

        r_lines = told_lines(self.raised)
        for line in () if in_own_chat else self.recent_bot_said[:-6:-1]:
            if not any(line[:40] in str(ln) for e in self.raised for ln in e["lines"]):
                r_lines.append(f"- {policy.mask_secrets(line[:135])}")
        if r_lines:
            sec["already_said"] = "\n".join([TOLD_HEAD] + r_lines)

        if self.queued_finds:
            q_lines = ["Queued findings from hourly checks:"]
            for of in self.queued_finds[:5]:
                q_lines.append(f"- {policy.mask_secrets(str(of.get('title') or '')[:120])}: {policy.mask_secrets(str(of.get('summary') or '')[:140])}")
            sec["queued_finds"] = "\n".join(q_lines)

        display_order = [
            "sources", "notes", "horizon", "queued_finds", "loops", "other_bots", "calendar", "mail", "tasks",
            "gbrain", "bot_chat", "promises", "other_chats", "taste", "already_said",
        ]
        # Too long: every section loses its last lines before any section goes, least important first.
        # The number is what a section keeps (its heading included) in the first pass; the second halves it.
        trim_order = {
            "gbrain": 4, "other_chats": 3, "promises": 3, "bot_chat": 4, "tasks": 5, "taste": 2, "other_bots": len(self.other_bots) + 1,
            "mail": 8, "loops": 8, "calendar": 10, "horizon": 4, "queued_finds": 6, "already_said": 8,
        }

        def _assemble() -> str:
            return "\n\n".join([header] + [sec[k] for k in display_order if k in sec])

        rendered = _assemble()
        for name, keep in [*trim_order.items(), *((n, max(2, k // 2)) for n, k in trim_order.items())]:
            for width in (200, 130, 90) if name == "other_bots" and name in sec else ():   # every bot a little, not one bot all
                if len(rendered) > max_chars:
                    sec[name] = self._bot_news(width)
                    rendered = _assemble()
            lines = [ln for ln in sec.get(name, "").split("\n") if ln != _MORE]
            while len(rendered) > max_chars and len(lines) > keep:
                lines.pop()
                sec[name] = "\n".join([*lines, _MORE])
                rendered = _assemble()
        for name in sorted(trim_order, key=lambda n: n in ("taste", "already_said")):   # what not to repeat goes last
            if len(rendered) > max_chars and sec.pop(name, None):
                rendered = _assemble()

        if len(rendered) > max_chars:
            rendered = rendered[: max_chars - 2].rstrip() + "…"
        return rendered


def _task_matters(task: tasks_link.TaskRow, now_utc: datetime) -> bool:
    """A task is worth a check-in's room when its date is near, or it has none and is waiting on the user."""
    due = tasks_link._parse_due(task.due)
    if due is None:
        return task.status in ("needs_you", "ready")
    return -14 <= (due - now_utc).total_seconds() / 86400 <= 3


def _headlines(lines: Sequence[Any]) -> List[str]:
    """What one message was about: its numbered or bold points, or else its first lines."""
    points = [str(ln) for ln in lines if re.match(r"(\d+[.)]\s|\*\*)|.*\w\*\*", str(ln))] or [str(ln) for ln in lines[:5]]
    return [re.sub(r"^\d+[.)]\s*", "", ln).lstrip("*").split("**")[0].strip()[:70] for ln in points[:6]]


TOLD_HEAD = "Already told the user (do not repeat, in any wording, unless its date has moved up since):"


def told_lines(raised: Sequence[Mapping[str, Any]]) -> List[str]:
    """What the user was told lately, a line per message, newest first."""
    out = []
    for e in raised[:9]:
        at = policy.parse_iso(e.get("at"))
        when = f"[{clock.to_local(at).strftime('%a %H:%M')}] " if at is not None else ""
        out.append(f"- {when}" + " / ".join(_headlines(e["lines"])))
    return out


def _loop_facts(lp: Mapping[str, Any], now_local: datetime) -> str:
    """What is known about an item that is close, so that nothing already settled is asked or suggested again."""
    due = policy.parse_iso(lp.get("due_at"))
    near = lp.get("priority") == 1 or (due is not None and abs((due - now_local).total_seconds()) < 2 * 86400)
    detail = " ".join(str(lp.get("detail") or "").split())
    return f": {policy.mask_secrets(detail)[:150]}" if near and detail else ""


def _loop_from(lp: Mapping[str, Any]) -> str:
    """", from mail Dec 22": where an open item was seen, so a message can say so."""
    bot = policy.teammate_of(lp)
    where = {"chat_scan": "a chat", "teammate_scan": f"@{bot}" if bot else "a teammate bot",
             "inbox_calendar_scan": "the calendar" if lp.get("kind") == "pre_event" else "mail"}.get(str(lp.get("source_session")))
    seen = policy.parse_iso(lp.get("created_at"))
    return f", from {where} {clock.to_local(seen).strftime('%b %d')}" if where and seen else ""


def _loop_note(lp: Mapping[str, Any], now_local: datetime, quiet_days: int = 3) -> str:
    """", due today 15:00" / ", was due Dec 20" / ", nothing new for 5 days": why an open item may matter now."""
    due = policy.parse_iso(lp.get("due_at"))
    if due is not None:
        local = clock.to_local(due)
        day = "today " + local.strftime("%H:%M") if local.date() == now_local.date() else local.strftime("%a %b %d")
        return f", was due {day}" if due < now_local else f", due {day}"
    moved = policy.parse_iso(lp.get("updated_at"))
    days = (now_local - moved).days if moved is not None else 0
    if days < quiet_days:
        return ""
    return f", {'no answer' if lp.get('kind') == 'waiting_on' else 'nothing new'} for {days} days"


def _detect_sources(home: Optional[Path], settings: Mapping[str, Any]) -> Tuple[str, ...]:
    """Inspect `<home>/config.yaml` (read-only) + enabled CLI presets to name live read sources."""
    try:
        from . import fence as _fence
    except ImportError:
        import sys
        _fence = sys.modules.get("hermes_hq_proactive_fence")  # type: ignore[assignment]

    found: List[str] = []
    seen: set[str] = set()

    def _add(label: str) -> None:
        key = label.lower()
        if "gbrain" in key and not settings.get("gbrain_enabled", False):
            return
        if key not in seen:
            seen.add(key)
            found.append(label)

    if home is not None:
        cfg_path = Path(home) / "config.yaml"
        if cfg_path.is_file():
            try:
                import yaml

                raw_cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8", errors="ignore")) or {}
            except Exception:
                raw_cfg = {}
            if isinstance(raw_cfg, Mapping):
                mcp = raw_cfg.get("mcp_servers")
                if isinstance(mcp, Mapping):
                    for srv, spec in mcp.items():
                        name = str(srv or "").strip()
                        if not name:
                            continue
                        if isinstance(spec, Mapping) and spec.get("enabled") is False:
                            continue
                        if _fence is not None and _fence._BLOCKED_MCP_SERVER_RE.search(name):
                            continue
                        _add(f"MCP:{name}")
                conns = raw_cfg.get("connectors")
                if isinstance(conns, Mapping):
                    for cname, spec in conns.items():
                        name = str(cname or "").strip()
                        if not name:
                            continue
                        if isinstance(spec, Mapping) and spec.get("enabled") is False:
                            continue
                        _add(f"Connector:{name}")
    if settings.get("cli_read_enabled"):
        progs = cli_read.available_programs(settings.get("cli_read_programs"))
        for prog in progs:
            _add(f"CLI:{prog} (via proactive_cli_read)")
    return tuple(found)


def _profile_home(profile_name: str, base_home: Optional[Path]) -> Optional[Path]:
    name = (profile_name or "").strip()
    if not name:
        return None
    if base_home is not None:
        root = Path(base_home)
        if name == "default":
            return root if root.is_dir() else None
        cand = root / "profiles" / name
        return cand if cand.is_dir() else None
    try:
        from hermes_cli.profiles import get_profile_dir

        p = Path(get_profile_dir(name))
        return p if p.is_dir() else None
    except Exception:
        pass
    env = os.environ.get("HERMES_HOME")
    root = Path(env) if env else (Path.home() / ".hermes")
    if name == "default":
        return root if root.is_dir() else None
    cand = root / "profiles" / name
    return cand if cand.is_dir() else None


_ATTACHMENT_RE = re.compile(r'MEDIA:\s*(?:"[^"\n]*"|\S+)', re.I)
_MEMO_LEAD_RE = re.compile(r"^\s*voice memo transcript:\s*", re.I)


def _said_line(text: str, max_chars: int = 140) -> str:
    """One thing the user told a teammate bot, without attachment paths; '' when it says nothing by itself."""
    t = _ATTACHMENT_RE.sub(" ", str(text or ""))
    t = _MEMO_LEAD_RE.sub("", " ".join(t.split()))
    if len(t) < 12:
        return ""
    return t if len(t) <= max_chars else t[: max_chars - 1].rstrip() + "…"


def watched_bots(settings: Mapping[str, Any], profile: str, home: Optional[Path]) -> List[str]:
    """The teammate bots this bot reads for its check-ins.

    Names the user picked win. With none picked, the main bot reads every other bot on this
    Hermes (`watch_all_bots`, on by default), so one bot can speak for all of them. A bot that
    is not the main one reads only itself unless names are picked for it.
    """
    me = (profile or "default").strip().lower()
    picked = settings.get("watch_bots") or []
    if isinstance(picked, list):
        names = [str(b or "").strip() for b in picked if str(b or "").strip()]
        names = [b for b in names if b.lower() != me]
        if names:
            return names[:MAX_BOTS_READ]
    if not settings.get("watch_all_bots", True) or me != "default" or home is None:
        return []
    root = Path(home) / "profiles"
    try:
        found = sorted(
            d.name for d in root.iterdir()
            if d.is_dir() and not d.name.startswith(".") and (d / "state.db").is_file()
        )
    except OSError:
        return []
    return found[:MAX_BOTS_READ]


def build(
    store: Any,
    *,
    slot: str = "morning",
    now_utc: Optional[datetime] = None,
    home: Optional[Path] = None,
    profile: str = "default",
    settings: Optional[Mapping[str, Any]] = None,
    state_db_path: Optional[Path] = None,
    tasks_db_path: Optional[Path] = None,
    prefetch_snapshot: Optional[prefetch.PrefetchSnapshot] = None,
    horizon_triggers: Optional[Sequence[watches.HorizonTrigger]] = None,
) -> Packet:
    """Build a bounded, deterministic local Chief-of-Staff packet (zero LLM calls, zero writes)."""
    now_utc = now_utc or policy.utc_now()
    now_local = clock.to_local(now_utc)
    cfg = dict(settings) if settings is not None else store.get_settings()

    # Delta window: since last finished check-in (fallback 24h, capped at 72h).
    # Morning/midday ignore silent background `radar`/`evening` rows so they don't clip chat coverage.
    if hasattr(store, "get_last_finished_checkin"):
        try:
            if slot in ("radar", "evening"):
                last_ck = store.get_last_finished_checkin()
            else:
                last_ck = store.get_last_finished_checkin(slots=("morning", "midday", "manual"))
        except TypeError:
            last_ck = store.get_last_finished_checkin()
    else:
        last_ck = None
    last_dt = policy.parse_iso((last_ck or {}).get("finished_at") or (last_ck or {}).get("started_at"))
    floor_dt = now_utc - timedelta(hours=72)
    default_since = now_utc - timedelta(hours=24)
    if last_dt is not None and last_dt < now_utc:
        since = max(floor_dt, last_dt)
    else:
        since = default_since
    since_ts = since.timestamp()

    db_path = state_db_path if state_db_path is not None else store.resolve_state_db_path()
    bc_lines, promises, newest_bc_human = session_scan.read_human_lines(
        db_path, sessions="botchat", since_ts=since_ts, limit=12, max_chars=220, include_promises=True
    )
    other_lines, _, _ = session_scan.read_human_lines(
        db_path, sessions="private", since_ts=since_ts, limit=6, max_chars=200, include_promises=False
    )
    recent_bot_said = session_scan.read_recent_assistant_lines(
        db_path, hours=6.0, limit=5, max_chars_each=140, now_utc=now_utc
    )
    user_active = bool(
        newest_bc_human is not None and (now_utc.timestamp() - newest_bc_human) <= USER_ACTIVE_MINUTES * 60.0
    )

    open_t = [t for t in tasks_link.open_tasks(profile, path=tasks_db_path, now_utc=now_utc) if _task_matters(t, now_utc)][:8]
    ideas = tasks_link.new_ideas(path=tasks_db_path, limit=12)

    # Open loops not already mirrored in tasks.db.
    loops = [lp for lp in store.list_loops(status="open", limit=60) if not lp.get("tasks_match_id")]
    loops.sort(key=lambda lp: policy.loop_rank(lp, now_utc))
    if cfg.get("autonomy_mode") == "full":   # Put Overdue Items First
        loops.sort(key=lambda lp: (policy.parse_iso(lp.get("due_at")) or now_utc) >= now_utc)
    loops.sort(key=lambda lp: lp["priority"] != 1)   # urgent first, as in the short list itself
    # Ten at most, two of them kept for what has gone quiet longest, or a busy week would hide it for good.
    quiet_since = policy.iso_utc(now_utc - timedelta(days=max(1, int(cfg.get("stale_waiting_days") or 3))))
    quiet = [lp for lp in loops[10:] if not lp.get("due_at") and lp["updated_at"] <= quiet_since][-2:]
    loops = loops[:3] + quiet + loops[3:10 - len(quiet)]   # not last: a full packet loses its last lines

    queued_finds = store.list_offers_for_checkin(limit=5) if hasattr(store, "list_offers_for_checkin") else []
    taste_dig = taste.digest(store, now=now_utc)

    # Teammate bots: what each reported on its own, what needs the user, what the user told it.
    bot_digests: List[BotDigest] = []
    bots_read: List[str] = []
    watch_list = watched_bots(cfg, profile, home)
    if watch_list:
        all_tasks = tasks_link.open_tasks(profile, path=tasks_db_path, include_all_bots=True, limit=120, now_utc=now_utc)
        day_ago_ts = (now_utc - timedelta(hours=24)).timestamp()
        # The morning (and "Check In Now", which takes the morning path) looks back a full day;
        # later looks only at what is new since the last one.
        report_since_ts = min(since_ts, day_ago_ts) if slot in ("morning", "manual") else since_ts
        for bname in watch_list:
            bhome = _profile_home(bname, home)
            b_lines: List[str] = []
            b_reports: List[str] = []
            newest = 0.0
            if bhome is not None and (bhome / "state.db").is_file():
                bots_read.append(bname)
                hl, _, _ = session_scan.read_human_lines(
                    bhome / "state.db", sessions="all", since_ts=day_ago_ts, limit=4, max_chars=320,
                )
                b_lines = [f"[{session_scan.stamp(x.timestamp)}] {policy.mask_secrets(t)}" for x, t in ((x, _said_line(x.text)) for x in hl) if t][-2:]
                reports = session_scan.read_unanswered_reports(bhome / "state.db", since_ts=report_since_ts, limit=2, max_chars=240)
                b_reports = [f"[{session_scan.stamp(r.timestamp)}] " + policy.mask_secrets((f"[{r.job[:40]}] " if r.job else "") + r.text) for r in reports]
                newest = max([x.timestamp for x in (*hl, *reports)], default=0.0)
            b_tasks = [
                f"{policy.mask_secrets(t.title[:80])} ({t.status})"
                for t in all_tasks
                if t.bot.lower() == bname.lower() and t.status in ("needs_you", "ready")
            ][:3]
            if b_lines or b_tasks or b_reports:
                bot_digests.append(
                    BotDigest(bot=bname, human_lines=tuple(b_lines), attention_tasks=tuple(b_tasks), reports=tuple(b_reports), newest=newest)
                )
        # Bots with an unanswered report or a task waiting on the user come first, the latest news on top.
        bot_digests.sort(key=lambda d: (not d.reports, not d.attention_tasks, -d.newest))

    sources = _detect_sources(home, cfg) if cfg.get("scout_tools_enabled", True) else ()
    pf_text = prefetch.render_for_packet(prefetch_snapshot, since=since, evening=slot == "evening") if prefetch_snapshot and prefetch_snapshot.available else ""
    early_tom = (
        tuple(prefetch.early_tomorrow_events(prefetch_snapshot, checkin_time=str(cfg.get("checkin_time") or "08:00")))
        if prefetch_snapshot and prefetch_snapshot.available
        else ()
    )
    gb_text = ""
    if bool(cfg.get("gbrain_enabled", False)):
        try:
            try:
                from . import gbrain_context as _gb
            except ImportError:
                _gb = _load("hermes_hq_proactive_gbrain_context", "gbrain_context.py")
            pf_events = (
                tuple(getattr(prefetch_snapshot, "today_events", ()))
                + tuple(getattr(prefetch_snapshot, "tomorrow_events", ()))
                if prefetch_snapshot and prefetch_snapshot.available
                else ()
            )
            gb_text = _gb.collect_context(loops=loops, tasks=open_t, events=pf_events)
            if gb_text and "gbrain" not in sources:
                sources = tuple(list(sources) + ["gbrain"])
        except Exception:
            gb_text = ""
    trig_tuple = tuple(horizon_triggers or ())

    return Packet(
        now_local=now_local,
        slot=slot,
        since=since,
        user_active=user_active,
        bot_chat=tuple(bc_lines),
        other_chats=tuple(other_lines),
        bot_promises=tuple(promises),
        tasks=tuple(open_t),
        ideas_titles=tuple(ideas),
        loops=tuple(loops),
        queued_finds=tuple(queued_finds),
        other_bots=tuple(bot_digests),
        bots_read=tuple(bots_read),
        taste_digest=taste_dig,
        sources=sources,
        focus_note=str(cfg.get("focus_note") or "").strip(),
        skip_note=str(cfg.get("skip_note") or "").strip(),
        recent_bot_said=tuple(recent_bot_said),
        raised=tuple(store.recently_raised(now=now_utc)),
        prefetch_text=pf_text,
        gbrain_text=gb_text,
        horizon_triggers=trig_tuple,
        early_tomorrow=early_tom,
        quiet_days=max(1, int(cfg.get("stale_waiting_days") or 3)),
    )


def context_room() -> int:
    """How long instructions and packet may be together, so that this Hermes hands them over whole."""
    try:
        from agent.hook_output_spill import get_spill_config
        limit = int(get_spill_config()["max_chars"])
    except Exception:
        limit = 0
    return min(MAX_CONTEXT_CHARS, max(MIN_CONTEXT_CHARS, limit - 2000))


def _assemble_bounded(instr: str, sep: str, pkt: Packet) -> str:
    """Instructions and packet together, never longer than `context_room`."""
    room = context_room()
    full = f"{instr}{sep}{pkt.render(max_chars=max(400, room - len(instr) - len(sep)))}"
    return full if len(full) <= room else full[: room - 2].rstrip() + "…"


def render_checkin_context(
    pkt: Packet,
    *,
    settings: Mapping[str, Any],
    deck_cards: bool,
) -> str:
    """Compose the full ephemeral `pre_llm_call` context block (prompt + bounded packet)."""
    scout_on = bool(settings.get("scout_tools_enabled", True))
    if pkt.slot == "midday" and pkt.is_quiet():
        if not scout_on or not pkt.sources:
            return (
                "[Proactivity Chief-of-Staff Check-In]\n"
                "Nothing new has happened locally since this morning and nothing is due within 4 hours. "
                "Reply with exactly [SILENT] and do not call any tools."
            )
        return (
            "[Proactivity Chief-of-Staff Check-In]\n"
            "Midday check-in (read-only): nothing changed in local chats or tasks since this morning. "
            f"Connected read sources: {', '.join(pkt.sources)}.\n"
            "Make at most 2 quick read-only checks (calendar events starting within 4 hours or urgent inbox). "
            "If nothing new or urgent turns up, reply with exactly [SILENT] and call no deck tool."
        )
    cli_on = bool(settings.get("cli_read_enabled", False))
    cli_progs = cli_read.available_programs(settings.get("cli_read_programs")) if cli_on else ()
    enrichment = deck.world_enrichment_playbook(pkt.horizon_triggers, pkt.early_tomorrow)
    instr = deck.checkin_instructions(
        slot=pkt.slot,
        deck_cards=deck_cards,
        scout_tools=bool(settings.get("scout_tools_enabled", True)),
        cli_read=cli_on and bool(cli_progs),
        cli_programs=cli_progs,
        user_active=pkt.user_active,
        max_calls=CHECKIN_READS,
        all_clear=bool(settings.get("morning_all_clear", True)),
        bots_read=len(pkt.bots_read),
        has_sources=bool(pkt.sources),
        enrichment=enrichment,
        sources=pkt.sources,   # [proactivity-080] all-clear names only these kinds of app
    )
    return _assemble_bounded(instr, "\n\n--- Pre-fetched local context ---\n", pkt)


def render_radar_context(
    pkt: Packet,
    *,
    settings: Mapping[str, Any],
    max_calls: int = 8,
) -> str:
    """Compose the silent daytime live-radar prompt (`deliver='local'`)."""
    cli_on = bool(settings.get("cli_read_enabled", False))
    cli_progs = cli_read.available_programs(settings.get("cli_read_programs")) if cli_on else ()
    src_line = ", ".join(pkt.sources) if pkt.sources else "your connected read-only tools"
    cli_line = (
        f" Read-only CLI lookups (`proactive_cli_read`) are enabled for: {', '.join(cli_progs)} "
        "(e.g. program='spark', args=['emails','--limit','15'] or ['events','--today'] or ['events','--tomorrow']; "
        "program='gws', args=['calendar','+agenda','--days','2'] — never use terminal or execute_code)."
        if (cli_on and cli_progs)
        else ""
    )
    enrichment = deck.world_enrichment_playbook(pkt.horizon_triggers, pkt.early_tomorrow)
    enrich_line = f"\n{enrichment}" if enrichment else ""
    first = (
        "go through the new mail and today's calendar below. OPEN each mail that says something is wrong with an account, "
        "project, payment, booking or meeting of the user's, or that asks the user for something"
        + (" (program='spark', args=['email','<its id>'])" if "spark" in cli_progs else "")
        + ", before you decide: never call such a mail routine from its first lines. If there is none, "
        + ("open no mail." if enrichment else "stop.")
        if pkt.prefetch_text else "read the mail that came in since the last look and today's calendar."
    )
    instr = (
        "[Proactivity Silent Daytime Live Radar]\n"
        "You are running a SILENT background radar check (read-only). Nothing you write in this reply "
        "is sent to the user's chat.\n"
        f"- Tool budget: at most {max_calls} quick read-only checks across {src_line}.{cli_line}\n"
        f"- FIRST {first}\n"
        "- Look ONLY for something that CHANGED since the last check and that the user must act on before their next "
        "check-in: a meeting moved or canceled today, a direct request to the user that blocks someone, an outage of "
        "theirs, a disruption to travel in the next hours, a security or money problem on an account of theirs, or a new "
        "deadline today.\n"
        "- DEFAULT IS SILENT. Before alerting, all four must be true: it is NEW (or a serious warning that came again "
        "and is not settled), it is the USER'S OWN to handle (not something they are only copied on), there is still "
        "TIME to act, and they would be annoyed to learn it only tonight. A meeting that is simply starting soon is not "
        "news; neither are newsletters, receipts, routine FYI threads, topics the user hid, or anything under 'Already "
        "told the user', open tasks or recent cards below.\n"
        "- Do not look up whether the user knows about it: that is checked in their own chat before anything is said. "
        "Old talk about it, or bots telling each other, is no reason to stay silent unless it shows the matter is settled.\n"
        "- Do NOT send, edit, reply, book, pay, post, or delete anything."
        f"{enrich_line}\n"
        "- If you find something that truly needs the user's attention NOW, call `proactive_radar_alert` "
        "ONCE (two such things go in the one alert, the one with less time left first) with a crisp title, 1-2 sentence summary, exact source citation (e.g. 'Gmail · 10:40 AM' or "
        "'Calendar · Today 1:00 PM'), short topic, and `mode='situational'` (finished heads-up, no card) or "
        "`mode='action_card'` with concrete `action_prompt` when one-tap execution is needed, then reply ALERTED.\n"
        "- If nothing urgent needs attention right now, call NO alert tool and reply with exactly: SILENT"
    )
    return _assemble_bounded(instr, "\n\n--- What is known ---\n", pkt)


def render_evening_context(
    pkt: Packet,
    *,
    settings: Mapping[str, Any],
    max_calls: int = 8,
) -> str:
    """Compose the silent Night-Before Horizon Lookahead prompt (`deliver='local'`)."""
    cli_on = bool(settings.get("cli_read_enabled", False))
    cli_progs = cli_read.available_programs(settings.get("cli_read_programs")) if cli_on else ()
    enrichment = deck.world_enrichment_playbook(pkt.horizon_triggers, pkt.early_tomorrow)
    instr = deck.evening_instructions(
        checkin_time=str(settings.get("checkin_time") or "08:00"),
        sources=pkt.sources,
        cli_read=cli_on and bool(cli_progs),
        cli_programs=cli_progs,
        max_calls=max_calls,
        enrichment=enrichment,
    )
    return _assemble_bounded(instr, "\n\n--- What is known ---\n", pkt)
