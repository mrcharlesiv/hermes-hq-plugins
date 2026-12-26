"""Tests for hermes-hq-proactive (Beta) 0.4.0.

Each section is one promise the plugin makes. The names, places and figures are made up.
"""
from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PUSH_DIR = PLUGIN_DIR.parent / "hermes-hq-push"


def _load_pkg():
    """Import hermes-hq-proactive as a package, the way Hermes's plugin loader does."""
    pkg_name = "hermes_hq_proactive_pkg"
    if pkg_name in sys.modules:
        return sys.modules[pkg_name]
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        PLUGIN_DIR / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIR)],
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    spec.loader.exec_module(mod)
    return mod


pkg = _load_pkg()
policy = pkg.policy
radar = pkg.radar
sweep = pkg.sweep
origin = pkg.origin
inbox = pkg.inbox
chat = pkg.chat
checkin = pkg.checkin
session_scan = pkg.session_scan
ProactiveStore = pkg.ProactiveStore

CHICAGO = ZoneInfo("America/Chicago")


@pytest.fixture(autouse=True)
def _no_real_bot_chat(monkeypatch):
    """No test may reach a real bot's chat. Hermes's door to it is taken away for every test;
    the ones about it pass a stand-in (``_FakeDoor``) instead."""
    monkeypatch.setitem(sys.modules, "tools.bot_live_delivery", None)
NOW_UTC = datetime(2026, 3, 4, 20, 0, tzinfo=timezone.utc)     # a Wednesday, 2 pm in Chicago
NOW_LOCAL = NOW_UTC.astimezone(CHICAGO)


# ── Stand-ins ──────────────────────────────────────────────────────────────────

@dataclass
class _FakeUsage:
    total_tokens: int = 140
    cost_usd: Optional[float] = 0.0004


@dataclass
class _FakeLlmResult:
    text: str
    parsed: Optional[Any] = None
    usage: _FakeUsage = None  # type: ignore[assignment]

    def __post_init__(self):
        if self.usage is None:
            self.usage = _FakeUsage()


class _FakeLlm:
    """Answers the chat-reading call with *scan* (a dict, or a function of the prompt)."""

    def __init__(self, *, fail: bool = False, scan: Any = None):
        self.fail = fail
        self.scan = scan
        self.calls: List[Dict[str, Any]] = []

    def purposes(self) -> List[str]:
        return [str(c.get("purpose")) for c in self.calls]

    def complete_structured(self, **kwargs):
        self.calls.append({"kind": "structured", **kwargs})
        if self.fail:
            raise RuntimeError("simulated model failure")
        if kwargs.get("purpose") == "proactive_chat_scan":
            parsed = self.scan(kwargs) if callable(self.scan) else (self.scan or {})
            return _FakeLlmResult(text=json.dumps(parsed), parsed=parsed)
        return _FakeLlmResult(text="{}", parsed={"draft": "A short note about it.", "checklist": ["One", "Two"]})

    def complete(self, messages, **kwargs):
        self.calls.append({"kind": "complete", "messages": messages, **kwargs})
        if self.fail:
            raise RuntimeError("simulated model failure")
        return _FakeLlmResult(text="ok")


class _FakeState:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir


class _FakeCtx:
    def __init__(self, data_dir: Path, llm: Optional[_FakeLlm] = None):
        self.state = _FakeState(data_dir)
        self.llm = llm or _FakeLlm()
        self.profile_name = "default"
        self.cron_execution: Any = None
        self.hooks: Dict[str, List[Callable]] = {}
        self.tools: Dict[str, Dict[str, Any]] = {}
        self.commands: Dict[str, Dict[str, Any]] = {}
        self.cli_commands: Dict[str, Dict[str, Any]] = {}
        self.idle_tasks: Dict[str, Dict[str, Any]] = {}
        self.aux_tasks: Dict[str, Dict[str, Any]] = {}
        self.emitted: List[tuple[str, dict]] = []

    def register_hook(self, name: str, cb: Callable, **kwargs):
        self.hooks.setdefault(name, []).append(cb)

    def register_tool(self, **kwargs):
        self.tools[kwargs["name"]] = kwargs

    def register_command(self, name: str, handler: Callable, **kwargs):
        self.commands[name] = {"handler": handler, **kwargs}

    def register_cli_command(self, name: str, **kwargs):
        self.cli_commands[name] = kwargs

    def register_idle_task(self, name: str, fn: Callable, **kwargs):
        self.idle_tasks[name] = {"fn": fn, **kwargs}

    def register_auxiliary_task(self, key: str, **kwargs):
        self.aux_tasks[key] = kwargs

    def redact_text(self, text: str, *, force: bool = False) -> str:
        return text.replace("sk-secret-token", "[REDACTED]")

    def emit(self, event: str, payload: Optional[dict] = None) -> int:
        self.emitted.append((event, payload or {}))
        return 1

    def current_cron_execution(self):
        return self.cron_execution


@dataclass
class _Run:
    job_id: str


class _FakeCron:
    """A schedule with the calls checkin.reconcile makes."""

    def __init__(self):
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.n = 0

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def list_jobs(self, include_disabled=False):
        return list(self.jobs.values())

    def create_job(self, *, prompt, schedule, name, deliver):
        self.n += 1
        job = {"id": f"job{self.n}", "prompt": prompt, "schedule": {"expr": schedule}, "name": name,
               "deliver": deliver, "enabled": True}
        self.jobs[job["id"]] = job
        return job

    def update_job(self, job_id, updates):
        job = self.jobs[job_id]
        for key, value in updates.items():
            job[key] = {"expr": value} if key == "schedule" else value
        return job

    def remove_job(self, job_id):
        return self.jobs.pop(job_id, None) is not None


class _FakeIdeas:
    """The Ideas tab's outside door (``ideas.offer`` and friends), kept in memory."""

    OUTSIDE_API = 1

    def __init__(self, on: bool = True):
        self.on = on
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.tasks: List[str] = []

    @staticmethod
    def _same(a: str, b: str) -> bool:
        return a.strip().lower() == b.strip().lower()

    def offer(self, store, item, by_bot, bots=None):
        if not self.on:
            return {"skipped": "off"}
        title = str(item.get("title") or "").strip()
        if not title:
            return {"skipped": "empty"}
        if any(self._same(title, t) for t in self.tasks):
            return {"skipped": "listed"}
        for row in self.rows.values():
            if self._same(title, row["title"]):
                return {"skipped": "offered", "idea": dict(row)}
        row = {"id": f"idea{len(self.rows) + 1}", "state": "new", "bot": by_bot, **item}
        self.rows[row["id"]] = row
        return {"idea": dict(row)}

    def get(self, store, idea_id):
        row = self.rows.get(idea_id)
        return dict(row) if row else None

    def dismiss(self, store, idea_id):
        self.rows[idea_id]["state"] = "dismissed"
        return {"idea": dict(self.rows[idea_id])}


class _FakeTasksStore:
    def __init__(self, ideas: _FakeIdeas):
        self._ideas = ideas

    def enabled(self):
        return True

    def get_settings(self):
        return {"ideas": self._ideas.on}


def _fake_inbox(on: bool = True):
    ideas = _FakeIdeas(on)
    box = inbox.Inbox("default", modules={"hermes_hq_ideas": ideas, "hermes_hq_tasks": None,
                                          "hermes_hq_push_core": None}, tasks_store=_FakeTasksStore(ideas))
    return box, ideas


def _make_store(tmp_path: Path, **kwargs) -> ProactiveStore:
    return ProactiveStore(data_dir=tmp_path / "data", sync_hermes_config=False, **kwargs)


def _on(tmp_path: Path, **settings) -> ProactiveStore:
    st = _make_store(tmp_path)
    st.update_settings({"enabled": True, **settings})
    return st


def _age(store: ProactiveStore, table: str, row_id: str, column: str, when: datetime) -> None:
    with store._connect() as conn:
        conn.execute(f"UPDATE {table} SET {column}=? WHERE id=?", (policy.iso_utc(when), row_id))
        conn.commit()


def _state_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, source TEXT NOT NULL, title TEXT, parent_session_id TEXT,
            chat_type TEXT, session_key TEXT, started_at REAL NOT NULL, ended_at REAL,
            last_activity_at REAL, hidden INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL,
            content TEXT, timestamp REAL NOT NULL
        );
        """
    )
    return conn


def _chat(conn, sid: str, turns, *, source="desktop", chat_type="", session_key="", parent=None,
          hidden=0, title="A chat") -> None:
    """One chat. *turns* is ``[(role, text, when)]``."""
    stamps = [when.timestamp() for _, _, when in turns]
    conn.execute(
        "INSERT INTO sessions(id, source, title, parent_session_id, chat_type, session_key, started_at, "
        "last_activity_at, hidden) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (sid, source, title, parent, chat_type, session_key, min(stamps), max(stamps), hidden),
    )
    for role, text, when in turns:
        conn.execute("INSERT INTO messages(session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                     (sid, role, text, when.timestamp()))
    conn.commit()


# ── 1. Off by default, and nothing happens while it is off ─────────────────────

def test_off_by_default_does_nothing_at_all(tmp_path):
    ctx = _FakeCtx(tmp_path / "p1")
    pkg.register(ctx)

    assert set(ctx.tools) == {
        "proactive_task_deck", "proactive_loop_resolve", "proactive_cli_read", "proactive_radar_alert",
        "proactive_not_this",   # 0.8: "not this" said in chat
    }
    for spec in ctx.tools.values():
        assert spec["check_fn"]() is False
        res = json.loads(spec["handler"]({"title": "Test", "summary": "Test"}))
        assert res["ok"] is False and "turned off" in res["error"].lower()

    assert ctx.hooks["pre_llm_call"][0](user_message="I need to follow up with Ada tomorrow.") is None
    ctx.hooks["post_llm_call"][0](user_message="I'm waiting on the review from the vendor.", session_id="s1")
    assert not (tmp_path / "p1" / "proactive.db").exists()

    assert ctx.idle_tasks["proactive_sweep"]["fn"](None) == "disabled"
    assert ctx.llm.calls == []

    status = ctx.commands["proactivity"]["handler"]("status")
    assert "Beta" in status and "OFF" in status and "mode <observe|prep|full>" in status
    # The chat command and the terminal command share one word; the 0.2.0 word still works.
    assert "proactive" not in ctx.commands
    assert {"proactivity", "proactive"} <= set(ctx.cli_commands)


def test_on_off_and_mode_from_the_command(tmp_path):
    ctx = _FakeCtx(tmp_path / "p2")
    pkg.register(ctx)
    slash = ctx.commands["proactivity"]["handler"]

    assert "is ON" in slash("on")
    assert ctx.tools["proactive_loop_resolve"]["check_fn"]() is True
    assert ctx.tools["proactive_task_deck"]["check_fn"]() is False
    assert ctx.tools["proactive_cli_read"]["check_fn"]() is False
    injected = ctx.hooks["pre_llm_call"][0](user_message="Let's plan the release.")
    assert injected is not None and injected["context"].startswith("[Proactivity]")
    # The person is in the chat: the bot is told to say it, not to file it on a page.
    assert "proactive_offer" not in injected["context"]
    assert "say what you found in your reply" in injected["context"]

    assert "now 'full'" in slash("mode full")
    assert "Choose a mode" in slash("mode loud")
    store = ProactiveStore(data_dir=tmp_path / "p2", sync_hermes_config=False)
    assert store.get_settings()["autonomy_mode"] == "full"

    assert "is OFF" in slash("off")
    assert ctx.hooks["pre_llm_call"][0](user_message="Let's plan the release.") is None


def test_tool_arguments_that_are_not_numbers_do_not_raise(tmp_path):
    ctx = _FakeCtx(tmp_path / "p3")
    pkg.register(ctx)
    ctx.commands["proactivity"]["handler"]("on")
    store = ProactiveStore(data_dir=tmp_path / "p3", sync_hermes_config=False)
    store.set_deck_cards_enabled(True)
    tools = {name: spec["handler"] for name, spec in ctx.tools.items()}

    made, _ = store.add_loop(kind="commitment", title="Send the signed lease back")
    snoozed = json.loads(tools["proactive_loop_resolve"]({"loop_id": made["id"], "snooze_hours": "soon"}))
    assert snoozed["ok"] is True
    deck_res = json.loads(tools["proactive_task_deck"]({
        "intro": "Tasks I could help with:",
        "tasks": [{"title": "Draft the lease cover note", "pitch": "A short note to go with the lease.", "icon": "draft"}],
    }))
    assert deck_res["ok"] is True and deck_res["shown"] == 1
    bad_cli = json.loads(tools["proactive_cli_read"]({"program": "gh", "args": "not-a-list"}))
    assert bad_cli["ok"] is False


# ── 2. Which turns it acts on ──────────────────────────────────────────────────

def test_only_a_turn_the_person_typed_in_their_own_chat_counts(tmp_path):
    db = tmp_path / "state.db"
    conn = _state_db(db)
    when = NOW_UTC - timedelta(hours=1)
    _chat(conn, "own", [("user", "hello", when)], source="desktop")
    _chat(conn, "tg-dm", [("user", "hello", when)], source="telegram", chat_type="dm")
    _chat(conn, "tg-group", [("user", "hello", when)], source="telegram", chat_type="group")
    _chat(conn, "tg-keyed", [("user", "hello", when)], source="telegram", session_key="agent:main:telegram:group:42")
    _chat(conn, "helper", [("user", "hello", when)], source="subagent")
    _chat(conn, "cron_abc_20260304_080000", [("user", "hello", when)], source="cron")
    conn.close()

    def kind(session_id, platform="", message="Remind me to call the plumber tomorrow.", **kw):
        return origin.classify_turn(platform=platform, session_id=session_id, user_message=message,
                                    state_db_path=db, **kw)

    assert kind("own", "desktop") == origin.PRIVATE
    assert kind("tg-dm", "telegram") == origin.PRIVATE
    assert kind("tg-group", "telegram") == origin.SHARED
    assert kind("tg-keyed", "telegram") == origin.SHARED
    assert kind("helper", "desktop") == origin.BACKGROUND
    assert kind("cron_abc_20260304_080000") == origin.BACKGROUND
    assert kind("own", "desktop", in_cron_run=True) == origin.BACKGROUND
    # A job's result handed to the chat is not the person talking.
    assert kind("own", "desktop", message='[Cronjob "Daily digest" output — scheduled job, not the user.] '
                                          "I will send the report tomorrow.") == origin.BACKGROUND
    # A chat nothing is known about: private on the person's own machine, shared on a messenger.
    assert kind("unknown", "cli") == origin.PRIVATE
    assert kind("unknown", "telegram") == origin.SHARED


def test_hooks_leave_jobs_helpers_and_groups_alone(tmp_path):
    db = tmp_path / "state.db"
    conn = _state_db(db)
    when = NOW_UTC - timedelta(hours=1)
    _chat(conn, "own", [("user", "hello", when)], source="desktop")
    _chat(conn, "group", [("user", "hello", when)], source="telegram", chat_type="group")
    _chat(conn, "helper", [("user", "hello", when)], source="subagent")
    conn.close()

    ctx = _FakeCtx(tmp_path / "p")
    pkg.register(ctx)
    ctx.commands["proactivity"]["handler"]("on")
    store = ProactiveStore(data_dir=tmp_path / "p", sync_hermes_config=False, state_db_path=db)
    # The registered store finds state.db through Hermes; point it at this one for the test.
    import unittest.mock as mock

    with mock.patch.object(ProactiveStore, "resolve_state_db_path", lambda self: db):
        pre, post = ctx.hooks["pre_llm_call"][0], ctx.hooks["post_llm_call"][0]
        said = "I need to send the signed lease to the landlord by Friday."

        for session_id, platform in (("group", "telegram"), ("helper", "desktop")):
            assert pre(user_message=said, session_id=session_id, platform=platform) is None
            post(user_message=said, session_id=session_id, platform=platform, assistant_response="Noted.")
        ctx.cron_execution = _Run("some-other-job")
        assert pre(user_message=said, session_id="own", platform="desktop") is None
        post(user_message=said, session_id="own", platform="desktop", assistant_response="Noted.")
        ctx.cron_execution = None
        assert store.list_loops(status="open") == []

        post(user_message=said, session_id="own", platform="desktop",
             assistant_response="Got it. I'll check the lease terms again on Friday.")
        loops = store.list_loops(status="open")
        assert sorted(lp["owner"] for lp in loops) == ["bot", "user"]
        assert pre(user_message="What about the lease?", session_id="own", platform="desktop") is not None


# ── 3. The read-only fence ─────────────────────────────────────────────────────

def test_a_leftover_brief_job_is_silent_and_has_no_tools(tmp_path):
    ctx = _FakeCtx(tmp_path / "p")
    pkg.register(ctx)
    store = ProactiveStore(data_dir=tmp_path / "p", sync_hermes_config=False)
    store.update_settings({"enabled": True})
    store.set_meta(checkin.META_JOB_ID["morning"], "briefjob")
    pre = ctx.hooks["pre_llm_call"][0]
    pre_tool = ctx.hooks["pre_tool_call"][0]

    # Hermes passes the arguments as ``args``. An ordinary turn is never touched, and (0.8) neither is
    # a scheduled run that only shares the old job's id: the per-tool-call brief fence is gone.
    assert pre_tool(tool_name="write_file", args={"path": "a.txt"}, session_id="own") is None
    assert pre_tool(tool_name="send_message", args={}, session_id="cron_otherjob_20260304_080000") is None
    assert pre_tool(tool_name="send_message", args={}, session_id="cron_briefjob_20260304_080000") is None

    # A 0.3–0.5 brief run the one-time migration could not convert yet answers [SILENT] with no tools.
    sid = "cron_briefjob_20260304_080000"
    out = pre(user_message=f"{checkin.LEGACY_JOB_MARK} Write the morning brief.", session_id=sid,
              turn_id="t_old", platform="cron")
    assert out is not None and "[SILENT]" in out["context"]
    for tool in ("write_file", "terminal", "send_message", "read_file", "proactive_loop_resolve"):
        res = pre_tool(tool_name=tool, args={}, session_id=sid, turn_id="t_old")
        assert isinstance(res, dict) and res["action"] == "block", tool

    # The same words typed in a chat are an ordinary turn.
    pre(user_message=f"{checkin.LEGACY_JOB_MARK} hello", session_id="own", turn_id="t_me")
    assert pre_tool(tool_name="write_file", args={"path": "a.txt"}, session_id="own", turn_id="t_me") is None


def test_safety_filter_reads_what_the_words_mean(tmp_path):
    for title, summary in (
        ("Auto-send email to vendor", "Will send automatically without asking."),
        ("Book the flight automatically", "It gets booked for you."),
        ("Pay it", "Sends the email for you and pays the invoice."),
    ):
        ok, _ = policy.validate_offer_safety(title, summary)
        assert ok is False, (title, summary)
    for title, summary in (
        ("Draft a reply to the landlord", "I will not send anything without asking you."),
        ("Renew the parking permit", "Nothing is paid automatically; you confirm first."),
        ("Look at the renewal quote", "A short summary of what changed since last year."),
    ):
        ok, reason = policy.validate_offer_safety(title, summary)
        assert ok is True, (title, summary, reason)

    st = _on(tmp_path)
    res = st.create_offer(category="follow_up", title="Auto-send email to vendor",
                          summary="Will send automatically without asking.", confidence=0.9)
    assert res["ok"] is False and res["status"] == "blocked"


# ── 4. Quiet hours, modes, limits, and how it learns ───────────────────────────

def test_quiet_hours_overnight_and_daytime():
    assert policy.is_quiet_hours(datetime(2026, 3, 4, 23, 30), "22:00", "08:00") is True
    assert policy.is_quiet_hours(datetime(2026, 3, 4, 7, 59), "22:00", "08:00") is True
    assert policy.is_quiet_hours(datetime(2026, 3, 4, 8, 0), "22:00", "08:00") is False
    assert policy.is_quiet_hours(datetime(2026, 3, 4, 13, 0), "12:00", "14:00") is True
    assert policy.is_quiet_hours(datetime(2026, 3, 4, 13, 0), "09:00", "09:00") is False


def test_mode_and_daily_limits(tmp_path):
    st = _make_store(tmp_path)
    day, night = datetime(2026, 3, 4, 14, 0), datetime(2026, 3, 4, 23, 15)

    def offer(title, **kw):
        return st.create_offer(category=kw.pop("category", "pre_event"), title=title,
                               summary="A short summary of it.", tier=2, confidence=0.9, **kw)

    st.update_settings({"enabled": True, "autonomy_mode": "observe"})
    assert offer("Check the build status", now_local=day)["offer"]["tier"] == 0
    st.update_settings({"autonomy_mode": "prep"})
    assert offer("Follow up on the contract", now_local=day)["offer"]["tier"] == 1
    st.update_settings({"autonomy_mode": "full", "daily_offer_budget": 6, "daily_interrupt_budget": 1})
    assert offer("Urgent demo preparation", now_local=night)["offer"]["tier"] == 1
    assert offer("Flight check-in opens", now_local=day)["offer"]["tier"] == 2
    assert offer("Second pressing reminder", now_local=day)["offer"]["tier"] == 1


def test_dismissals_are_counted_but_never_pause_a_kind_and_reset_starts_over(tmp_path):
    """[proactivity-080] Kinds are no longer learned: topic taste is the one learning system. The page
    still sees how each kind was answered, counted from the answers, with no bar and no pause."""
    st = _on(tmp_path, daily_offer_budget=20)
    day = datetime(2026, 3, 4, 11, 0)

    first = st.create_offer(category="follow_up", title="Ping vendor one", summary="Draft ready.",
                            confidence=0.8, now_local=day)["offer"]
    st.respond_to_offer(first["id"], "snooze", snooze_hours=12)
    assert st.get_calibration("follow_up")["snoozed"] == 1

    for idx in range(3):
        res = st.create_offer(category="follow_up", title=f"Follow up unique topic alpha{idx} beta{idx}",
                              summary="Draft ready.", confidence=0.95, now_local=day)
        assert res["ok"] is True
        dismissed = st.respond_to_offer(res["offer"]["id"], "dismiss")["offer"]
        # A dismissed suggestion rests a flat 48 hours (no per-kind multiplier).
        rest = policy.parse_iso(dismissed["cooldown_until"]) - policy.parse_iso(dismissed["answered_at"])
        assert rest == timedelta(hours=48)
    cal = st.get_calibration("follow_up")
    assert cal["dismissed"] == 3 and cal["auto_paused_until"] is None
    assert cal["threshold"] == policy.DEFAULT_THRESHOLD
    assert "auto_paused_until" not in str(st.list_audit(limit=5))

    allowed = st.create_offer(category="follow_up", title="Fourth follow up topic gamma",
                              summary="Allowed: a kind is never paused.", confidence=0.99, now_local=day)
    assert allowed["ok"] is True
    gate = policy.evaluate_offer_gate(settings=st.get_settings(), category="follow_up", requested_tier=1, now_local=day)
    assert gate.allowed is True

    st.reset_calibration("follow_up")
    after = st.get_calibration("follow_up")
    assert (after["dismissed"], after["snoozed"], after["auto_paused_until"]) == (0, 0, None)


def test_a_suggestion_nobody_saw_does_not_count_against_its_kind(tmp_path):
    """0.2.0 raised the bar every time a suggestion aged out unseen, until nothing got through."""
    st = _on(tmp_path, daily_offer_budget=20)
    for idx in range(6):
        res = st.create_offer(category="stale_check", title=f"Look again at item number{idx} zeta{idx}",
                              summary="It has been a while.", confidence=0.9)
        assert res["ok"] is True, res
        _age(st, "offers", res["offer"]["id"], "expires_at", policy.utc_now() - timedelta(hours=1))
        assert st.expire_and_wake_offers()["expired"] == 1
    cal = st.get_calibration("stale_check")
    assert cal["ignored"] == 6
    assert cal["threshold"] == policy.DEFAULT_THRESHOLD
    assert cal["auto_paused_until"] is None and cal["consecutive_dismissals"] == 0


# ── 5. Dates are read on the person's clock ────────────────────────────────────

def test_dates_are_read_on_the_persons_clock():
    def due(words, now=NOW_UTC):
        return policy.parse_iso(radar.resolve_relative_due(words, now=now, tz=CHICAGO)).astimezone(CHICAGO)

    # "tonight", said at 2 pm, is the end of today: still ahead, not already overdue (0.2.0: 17:00 UTC, 11 am).
    tonight = due("I'll do it tonight")
    assert (tonight.date(), tonight.hour, tonight.minute) == (NOW_LOCAL.date(), 23, 59)
    assert tonight > NOW_LOCAL
    assert due("by end of day").hour == 23
    tomorrow = due("tomorrow")
    assert (tomorrow.date(), tomorrow.hour) == (NOW_LOCAL.date() + timedelta(days=1), 17)
    friday = due("by Friday")
    assert friday.strftime("%A") == "Friday" and friday.hour == 17 and friday > NOW_LOCAL
    plain = due("on 2026-03-20")
    assert (plain.month, plain.day, plain.hour) == (3, 20, 17)
    assert due("in 3 hours") == NOW_LOCAL + timedelta(hours=3)

    # Late evening in Chicago is already the next day in UTC; "today" must still mean the local day.
    late = datetime(2026, 3, 5, 3, 30, tzinfo=timezone.utc)   # 9:30 pm on the 4th in Chicago
    assert due("today", now=late).date() == datetime(2026, 3, 4).date()

    # A weekday that is only mentioned is not a deadline.
    assert radar.resolve_relative_due("The Friday report was long", now=NOW_UTC, tz=CHICAGO) is None


def test_what_is_left_open_is_picked_up_and_a_date_does_not_make_it_urgent():
    msg = (
        "I'm waiting on the pricing sheet from Ada by Friday.\n"
        "Also need to follow up on the certificate renewal tomorrow.\n"
        "Should we check ```waiting on foo bar baz```? "
        "What if I'm waiting on something hypothetical?"
    )
    loops = radar.extract_loops_from_text(msg, now=NOW_UTC, max_items=3)
    assert [lp.kind for lp in loops] == ["waiting_on", "follow_up"]
    assert loops[0].counterparty == "Ada" and loops[0].due_at is not None
    # 0.2.0 made anything with a date priority 1, which made it "urgent" the moment it was late.
    assert all(lp.priority == 2 for lp in loops)


def test_what_the_bot_says_it_will_do_is_kept_too():
    found = radar.extract_bot_promises(
        "Here is the summary you asked for. I'll check back on the shelving quote on Friday.", now=NOW_UTC)
    assert len(found) == 1
    assert found[0].owner == "bot" and found[0].kind == "follow_up" and found[0].due_at is not None
    assert "shelving quote" in found[0].title
    then = radar.extract_bot_promises("I'll look into the venue options and get back to you tomorrow.", now=NOW_UTC)
    assert [p.title for p in then] == ["Look into the venue options"] and then[0].due_at is not None
    again = radar.extract_bot_promises("Got it. I'll check the lease terms again on Friday.", now=NOW_UTC)
    assert [p.owner for p in again] == ["bot"] and "lease terms" in again[0].title
    # Work done in this same reply is not something to come back to.
    assert radar.extract_bot_promises("I'll check the lease terms again now.", now=NOW_UTC) == []
    # An offer, a question and a maybe are not promises.
    for text in ("I can look into the quote if you like.", "Shall I check back on the quote on Friday?",
                 "I could remind you about the quote later."):
        assert radar.extract_bot_promises(text, now=NOW_UTC) == [], text


def test_same_thing_twice_is_one_item_and_a_repeated_ask_is_offered_once(tmp_path):
    ctx = _FakeCtx(tmp_path / "p4")
    pkg.register(ctx)
    ctx.commands["proactivity"]["handler"]("on")
    st = ProactiveStore(data_dir=tmp_path / "p4", sync_hermes_config=False)
    st.update_settings({"pattern_detection_enabled": True})
    post = ctx.hooks["post_llm_call"][0]

    post(user_message="I'm waiting on vendor quote for warehouse shelving.", session_id="s1")
    post(user_message="Still waiting on the vendor quote for warehouse shelving.", session_id="s2")
    assert len(st.list_loops(status="open")) == 1

    for sid, date in (("s1", "2026-02-01"), ("s2", "2026-02-08"), ("s3", "2026-02-15"), ("s4", "2026-02-22")):
        post(user_message=f"Please summarize the weekly release changelog metrics for {date} and format bullet notes.",
             session_id=sid)
    offers = [o for o in st.list_offers(status="pending") if o["category"] == "pattern_automation"]
    assert len(offers) == 1


# ── 6. The hourly check ────────────────────────────────────────────────────────

def test_a_quiet_check_calls_no_model_and_leaves_no_log_line(tmp_path):
    st = _on(tmp_path)
    llm = _FakeLlm()
    res = sweep.run_signal_sweep(st, llm=llm, now_utc=NOW_UTC, now_local=NOW_LOCAL)
    assert res["ran"] is True and res["quiet"] is True and res["tokens_used"] == 0
    assert llm.calls == []
    # 24 "nothing happened" rows a day pushed the real history out of sight.
    assert [row for row in st.list_audit(limit=40) if row["event_type"].startswith("sweep")] == []
    assert st.get_last_check()["summary"]


def test_the_page_keeps_to_its_daily_limit_and_no_check_buys_a_draft(tmp_path):
    st = _on(tmp_path, daily_offer_budget=1, scan_recent_chats=False, finds_go_to="page")
    for idx in range(6):
        st.add_loop(kind="pre_event", title=f"Get ready for meeting number{idx} omega{idx}",
                    due_at=policy.iso_utc(NOW_UTC + timedelta(hours=3 + idx)))
    llm = _FakeLlm()
    res = sweep.run_signal_sweep(st, llm=llm, now_utc=NOW_UTC, now_local=NOW_LOCAL)
    shown = [o for o in st.list_offers(status="pending") if o["tier"] >= 1]
    assert len(shown) == 1
    # Over the limit, a few more are kept quietly. They cost nothing.
    assert res["kept_quietly"] == res["created_offers"] - 1 <= sweep.MAX_SIGNALS_PER_CHECK - 1
    assert llm.calls == []


def test_a_find_does_not_make_a_stale_item_look_fresh(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, finds_go_to="page")
    loop, _ = st.add_loop(kind="waiting_on", title="Waiting on the shelving quote", counterparty="Acme")
    stale_since = NOW_UTC - timedelta(days=4)
    _age(st, "loops", loop["id"], "updated_at", stale_since)
    assert sweep.run_signal_sweep(st, now_utc=NOW_UTC, now_local=NOW_LOCAL)["created_offers"] == 1
    assert policy.parse_iso(st.get_loop(loop["id"])["updated_at"]) == stale_since
    # One live suggestion per item: the next check does not pile a second one on.
    again = sweep.run_signal_sweep(st, now_utc=NOW_UTC + timedelta(hours=1), now_local=NOW_LOCAL + timedelta(hours=1))
    assert again["created_offers"] == 0 and len(st.list_offers(status="pending")) == 1


def test_a_watched_file_changing_is_noticed_and_a_failing_model_is_survived(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False)
    watched = tmp_path / "release-notes.md"
    watched.write_text("v1")
    st.add_watch(kind="file_change", label="Release notes", target=str(watched))
    assert sweep.run_signal_sweep(st, llm=_FakeLlm(fail=True), now_utc=NOW_UTC, now_local=NOW_LOCAL)["created_offers"] == 0
    watched.write_text("v2 with a longer changelog")
    res = sweep.run_signal_sweep(st, llm=_FakeLlm(fail=True), now_utc=NOW_UTC + timedelta(minutes=5), now_local=NOW_LOCAL)
    assert res["ran"] is True and res["created_offers"] == 1
    with pytest.raises(ValueError):
        st.add_watch(kind="git_branch", label="Main branch")


def test_a_change_of_settings_is_logged_in_words(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False)
    said = st.list_audit(limit=5)[0]["summary"]
    assert said == "Changed: Proactivity on; reading your recent chats off.", said


def test_the_open_list_keeps_itself_short_and_true(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False)

    def add(title, *, idle=0.0, due=None, **kw):
        loop = st.add_loop(kind=kw.pop("kind", "commitment"), title=title,
                           due_at=policy.iso_utc(NOW_UTC + timedelta(hours=due)) if due is not None else None, **kw)[0]
        _age(st, "loops", loop["id"], "updated_at", NOW_UTC - timedelta(days=idle))
        return loop["id"]

    past, yesterday = add("Send the signed lease back", due=-90, idle=4), add("Renew the parking permit", due=-60, idle=3)
    forgotten, recent = add("Compare garden sheds"), add("Call the dentist about the crown", idle=4)
    _age(st, "loops", forgotten, "updated_at", NOW_UTC - timedelta(days=11))
    waitlist = add("Waitlist for the pottery class if a spot opens", kind="waiting_on", idle=20)
    by_hand = add("Learn the ukulele", idle=90, source_session="dashboard")
    # The same thing under another name, written before the matcher knew better.
    twin = add("Zebra placeholder")
    with st._connect() as conn:
        conn.execute("UPDATE loops SET title='Give the dentist a call about crown' WHERE id=?", (twin,))
        conn.commit()

    assert sweep.tidy_loops(st, now_utc=NOW_UTC) == 3
    why = {i: st.get_loop(i)["resolved_by"] for i in (past, forgotten)}
    assert why == {past: "elapsed", forgotten: "aged_out"}
    assert sorted((st.get_loop(recent)["status"], st.get_loop(twin)["status"])) == ["dropped", "open"]
    assert {st.get_loop(i)["status"] for i in (yesterday, waitlist, by_hand)} == {"open"}
    assert "Let go of 3 open items" in st.list_audit(limit=1)[0]["summary"]
    assert sweep.tidy_loops(st, now_utc=NOW_UTC) == 0

    # However much is read, the list stays short, and what is due soon is what stays.
    for n in range(40):
        add(f"Quokka{n} ledger{n} walrus{n}", idle=1)
    soon = add("Pick up the framed print", due=30)
    sweep.tidy_loops(st, now_utc=NOW_UTC)
    left = [lp for lp in st.list_loops(status="open", limit=5000) if lp["source_session"] != "dashboard"]
    assert len(left) == sweep.MAX_OPEN and soon in [lp["id"] for lp in left]


def test_an_item_that_matters_again_comes_back_and_yours_stays(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False)

    def read(title, now=NOW_UTC, source="inbox_calendar_scan", done=(), **kw):
        out = {"suppressed": 0, "loops_captured": 0, "loops_closed": 0}
        shown = st.list_loops(status="open", limit=50)
        sweep._apply_scan_answer(st, {"open_loops": [{"title": title, **kw}], "resolved_loop_ids": list(done)},
                                 shown, out, radar_on=True, trigger="idle_task", now_utc=now, source_session=source)
        return out["loops_captured"]

    # Overdue when it is first read: it is kept long enough to be told.
    assert read("Pay the plumber's invoice", due_at="2026-02-24") == 1
    assert sweep.tidy_loops(st, now_utc=policy.utc_now()) == 0
    (invoice,) = st.list_loops(status="open")

    # Done is done, however often its mail is read. Next week's one is a new one.
    st.update_loop(invoice["id"], status="resolved", resolved_by="user")
    assert read("Pay the plumber's invoice", due_at="2026-02-24") == 0
    later = policy.iso_utc(policy.utc_now() + timedelta(days=7))
    assert read("Pay the plumber's invoice", due_at=later) == 1
    # Let go because nobody mentioned it, then mentioned: it is back.
    st.drop_loops({st.list_loops(status="open")[0]["id"]: "aged_out"})
    assert read("Pay the plumber's invoice") == 1

    # Reopened by hand, or added by hand on top of what the scan found: only the user closes it.
    (row,) = st.list_loops(status="open")
    st.update_loop(row["id"], status="dropped", resolved_by="elapsed")
    st.update_loop(row["id"], status="open", due_at=policy.iso_utc(NOW_UTC - timedelta(days=30)))
    read("Compare garden sheds")
    st.add_loop(kind="commitment", title="Compare the garden sheds", source_session="dashboard")
    assert sweep.tidy_loops(st, now_utc=policy.utc_now() + timedelta(days=60)) == 0

    # The flight is cancelled: its item closes, and rebooking it is a new one.
    flight = st.add_loop(kind="pre_event", title="Flight UA 482 to Denver check in", due_at=later)[0]
    assert read("Flight UA 482 to Denver was cancelled, rebook", urgent=True, done=[flight["id"]]) == 1
    assert st.get_loop(flight["id"])["status"] == "resolved"

    # A known item that turns urgent speaks up; a bare date is the end of that day, not its start.
    door, hermes = _door(tmp_path)
    known = st.add_loop(kind="commitment", title="Approve the vendor contract")[0]
    read("Approve the vendor contract", id=known["id"], urgent=True, detail="It now blocks the whole team.")
    assert st.get_loop(known["id"])["priority"] == 1
    assert _check(st, door, at=policy.parse_iso(st.get_loop(known["id"])["updated_at"]))["created_offers"] >= 1
    read("Approve the vendor contract", id=known["id"], urgent=False, detail="Next month is fine.")
    assert st.get_loop(known["id"])["priority"] == 2
    assert policy.parse_iso("2026-03-04") == datetime(2026, 3, 4, 23, 0, tzinfo=timezone.utc)


def test_the_same_thing_in_other_words_is_one_thing():
    for a, b in (
        ("Reply to Acme about the shelving quote", "Acme shelving quote: send a reply"),
        ("Sign the lease addendum for the warehouse", "Warehouse lease addendum needs a signature from you: sign"),
        ("Renew the parking permit for the car", "Parking permit: renew it"),
        ("Submit the weekly timesheet", "The weekly timesheet is due today"),
        ("Overdue Acme roof repair invoice", "Unpaid Acme roof repair invoice"),
        ("Replace the kitchen water filter", "Change the kitchen water filter"),
        ("Enroll Ivy in summer camp", "Register Ivy for summer camp"),
        ("Compile the team offsite agenda", "Assemble the team offsite agenda"),
    ):
        assert policy.same_thing(a, b), (a, b)
    for a, b in (
        ("Pay invoice 4411 from Acme", "Pay invoice 4502 from Acme"),
        ("Send the signed lease back", "Renew the parking permit"),
        ("Call the dentist about the crown", "Call the plumber about the sink"),
        ("Sign the permission slip for Ivy's school trip", "Sign the permission slip for Wren's school trip"),
        ("Book the hotel in Paris", "Book the hotel in Rome"),
        ("Review the Q3 sales report", "Review the Q4 sales report"),
        ("Reply to Juno", "Schedule with Juno"),
        ("Water bill payment for the March rental", "Gas bill payment for the March rental"),
        ("Juno's invoice for the roof repair", "Wren's invoice for the roof repair"),
        ("Grace asked for the budget numbers", "Bill asked for the budget numbers"),
        ("Juno needs the signed lease addendum returned by noon", "Wren needs the signed lease addendum returned by noon"),
    ):
        assert not policy.same_thing(a, b), (a, b)


def test_the_context_fits_what_this_hermes_hands_over_whole():
    import types
    import unittest.mock as mock

    def room(limit):
        spill = types.SimpleNamespace(get_spill_config=lambda: {"max_chars": limit})
        with mock.patch.dict(sys.modules, {"agent.hook_output_spill": spill}):
            return pkg.packet.context_room()

    assert room(100_000) == pkg.packet.MAX_CONTEXT_CHARS
    assert room(10_000) == room(None) == pkg.packet.MIN_CONTEXT_CHARS < 10_000


def test_a_full_day_and_a_full_week_of_meetings_are_all_seen():
    pre = pkg.prefetch
    items = [{"title": f"Meeting {d}-{h}", "start": f"2026-06-{10 + d}T{h:02d}:00:00-05:00"} for d in range(5) for h in range(8, 20)]
    week = pre.parse_events_output(json.dumps({"events": items}), default_date="2026-06-10")
    assert len(week) == 60
    snap = pre.PrefetchSnapshot(today_events=tuple(week[:12]), tomorrow_events=tuple(week[12:24]), week_events=tuple(week), sources_ok=("spark:events:week",))
    assert "Meeting 0-19" in pre.render_for_packet(snap) and "Meeting 1-19" in pre.render_for_packet(snap)
    assert "Meeting 4-19" in pre.render_for_sweep(snap)


def test_when_it_may_interrupt():
    def ask(**kw):
        return policy.why_not_now("Acme shelving quote needs an answer", now=NOW_UTC, **kw)

    assert ask() == "" and ask(when=NOW_UTC + timedelta(hours=2)) == ""
    assert ask(when=NOW_UTC + timedelta(minutes=5)) == "too_late" == ask(when=NOW_UTC - timedelta(hours=1))
    assert ask(raised=["Acme is waiting for an answer on the shelving quote (Mail, 9:40 AM)"]) == "already_raised"
    # That it changed is news, once.
    told = ["Flight to Denver tomorrow"]
    assert policy.why_not_now("Flight to Denver is cancelled", now=NOW_UTC, raised=told) == ""
    told.append("Flight to Denver is cancelled")
    assert policy.why_not_now("Flight to Denver cancelled", now=NOW_UTC, raised=told) == "already_raised"
    assert not policy.says_change("Payment gateway outage later today", "Payment outage")
    assert policy.says_change("Dinner with Ada is an hour later tonight", told[0]) and policy.says_change("Pickup is earlier today", told[0])
    assert ask(last_said=NOW_UTC - timedelta(minutes=20)) == "just_spoke" and ask(last_said=NOW_UTC - timedelta(minutes=70)) == ""
    assert ask(next_checkin=NOW_UTC + timedelta(minutes=20)) == "checkin_soon"
    assert ask(next_checkin=NOW_UTC + timedelta(hours=3)) == ""
    # It waits only when there is time to: the next try is an hour away.
    spoke = NOW_UTC - timedelta(minutes=20)
    assert ask(last_said=spoke, when=NOW_UTC + timedelta(minutes=75)) == "" and ask(last_said=spoke, when=NOW_UTC + timedelta(hours=4)) == "just_spoke"
    soon = NOW_UTC + timedelta(minutes=40)
    assert ask(next_checkin=soon, when=soon + timedelta(minutes=10)) == "" and ask(next_checkin=soon, when=soon + timedelta(hours=1)) == "checkin_soon"


# ── 7. Reading the chats ───────────────────────────────────────────────────────

def test_every_new_message_is_read_once_chat_by_chat(tmp_path):
    db = tmp_path / "state.db"
    conn = _state_db(db)
    t0 = NOW_UTC - timedelta(hours=6)
    long_chat = [("user" if i % 2 == 0 else "assistant", f"Message number {i} about the garden plan.",
                  t0 + timedelta(minutes=i)) for i in range(14)]
    _chat(conn, "long", long_chat, title="Garden")
    # A chat that carries on from an earlier one. 0.2.0 skipped every one of these.
    _chat(conn, "carried", [("user", "Carrying on about the fence quote.", t0 + timedelta(minutes=30))],
          parent="long", title="Fence")
    _chat(conn, "group", [("user", "Group chatter about lunch.", t0)], source="telegram", chat_type="group")
    _chat(conn, "job", [("user", "Output of a scheduled job.", t0)], source="cron")
    _chat(conn, "hidden", [("user", "A hidden chat.", t0)], hidden=1)
    _chat(conn, "old", [("user", "Something from last week.", NOW_UTC - timedelta(hours=120))])
    _chat(conn, "busy", [("user", "Typing right now about the trip.", NOW_UTC - timedelta(minutes=2))])
    _chat(conn, "notice", [("user", '[Cronjob "Digest" output — scheduled job, not the user.] All fine.', t0)])

    first = session_scan.read_recent_chats(db, now_utc=NOW_UTC)
    read = {turn.session_id for turn in first.turns}
    assert read == {"long", "carried"}
    # 0.2.0 read 8 messages of a chat and then moved one global bookmark past the rest.
    assert sum(1 for turn in first.turns if turn.session_id == "long") == 14
    assert first.waiting == 1          # the chat that is still going is left for later
    assert set(first.marks) >= {"long", "carried"}

    # Nothing new: nothing is read again.
    second = session_scan.read_recent_chats(db, marks=first.marks, now_utc=NOW_UTC)
    assert second.turns == () and not second.marks

    # A new message in the long chat is read on its own; the other chat is not re-read.
    conn.execute("INSERT INTO messages(session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                 ("long", "user", "One more thing about the garden plan.", (NOW_UTC - timedelta(minutes=40)).timestamp()))
    conn.commit()
    third = session_scan.read_recent_chats(db, marks=first.marks, now_utc=NOW_UTC)
    assert [turn.content for turn in third.turns] == ["One more thing about the garden plan."]

    # Asked for by hand, the chat that is still going is read too.
    manual = session_scan.read_recent_chats(db, marks=first.marks, now_utc=NOW_UTC, settle_minutes=0.0)
    assert "busy" in {turn.session_id for turn in manual.turns}
    conn.close()


def test_when_the_model_fails_the_chats_are_read_again_next_time(tmp_path):
    db = tmp_path / "state.db"
    conn = _state_db(db)
    _chat(conn, "own", [("user", "The contractor said the kitchen estimate comes next week.", NOW_UTC - timedelta(hours=3)),
                        ("assistant", "Understood.", NOW_UTC - timedelta(hours=3) + timedelta(seconds=30))])
    conn.close()
    st = _make_store(tmp_path, state_db_path=db)
    st.update_settings({"enabled": True})

    failed = sweep.run_signal_sweep(st, llm=_FakeLlm(fail=True), now_utc=NOW_UTC, now_local=NOW_LOCAL)
    assert failed["ran"] is True and failed["scan_held"] == "model_failed"
    assert st.get_scan_marks() == {}       # 0.2.0 moved the bookmark on and lost the text for good

    scan = {"open_loops": [{"kind": "waiting_on", "title": "Kitchen estimate from the contractor",
                            "counterparty": "the contractor", "due_at": "next week"}],
            "resolved_loop_ids": [], "offers": []}
    llm = _FakeLlm(scan=scan)
    ok = sweep.run_signal_sweep(st, llm=llm, now_utc=NOW_UTC + timedelta(hours=1),
                                now_local=NOW_LOCAL + timedelta(hours=1))
    assert ok["chats_scanned"] == 1 and ok["messages_scanned"] == 2 and ok["loops_captured"] >= 1
    assert "own" in st.get_scan_marks()
    assert any("kitchen estimate" in lp["title"].lower() for lp in st.list_loops(status="open"))

    calls = len(llm.calls)
    sweep.run_signal_sweep(st, llm=llm, now_utc=NOW_UTC + timedelta(hours=2), now_local=NOW_LOCAL + timedelta(hours=2))
    assert len([c for c in llm.calls[calls:] if c.get("purpose") == "proactive_chat_scan"]) == 0


def test_chats_wait_through_quiet_hours_instead_of_being_half_read(tmp_path):
    db = tmp_path / "state.db"
    conn = _state_db(db)
    _chat(conn, "own", [("user", "Let me think about the venue options overnight.", NOW_UTC - timedelta(hours=2))])
    conn.close()
    st = _make_store(tmp_path, state_db_path=db)
    st.update_settings({"enabled": True})
    llm = _FakeLlm(scan={"open_loops": [], "resolved_loop_ids": [], "offers": []})
    night = datetime(2026, 3, 4, 23, 30, tzinfo=CHICAGO)
    held = sweep.run_signal_sweep(st, llm=llm, now_utc=night.astimezone(timezone.utc), now_local=night)
    assert held["scan_held"] == "quiet_hours" and llm.calls == [] and st.get_scan_marks() == {}
    morning = night + timedelta(hours=10)
    sweep.run_signal_sweep(st, llm=llm, now_utc=morning.astimezone(timezone.utc), now_local=morning)
    assert "proactive_chat_scan" in llm.purposes() and "own" in st.get_scan_marks()


def test_an_item_is_closed_when_the_chat_shows_it_got_done(tmp_path):
    db = tmp_path / "state.db"
    conn = _state_db(db)
    _chat(conn, "own", [("user", "The shelving quote came in this morning, all good.", NOW_UTC - timedelta(hours=2))])
    conn.close()
    st = _make_store(tmp_path, state_db_path=db)
    st.update_settings({"enabled": True})
    shown, _ = st.add_loop(kind="waiting_on", title="Waiting on the shelving quote", counterparty="Acme")
    other, _ = st.add_loop(kind="commitment", title="Send the signed lease back")
    seen: Dict[str, Any] = {}

    def scan(kwargs):
        seen["prompt"] = str(kwargs)
        return {"open_loops": [], "resolved_loop_ids": [shown["id"], "lp_made_up_id"], "offers": []}

    res = sweep.run_signal_sweep(st, llm=_FakeLlm(scan=scan), now_utc=NOW_UTC, now_local=NOW_LOCAL)
    # The model is shown what is already open, so it can say what got done (0.2.0 never showed it).
    assert shown["id"] in seen["prompt"] and "Waiting on the shelving quote" in seen["prompt"]
    assert res["loops_closed"] == 1
    closed = st.get_loop(shown["id"])
    assert closed["status"] == "resolved" and closed["resolved_by"] == "scan"
    assert st.get_loop(other["id"])["status"] == "open"
    assert any(row["event_type"] == "loop_closed_by_scan" for row in st.list_audit(limit=40))

    # Said again in an older message, a closed item stays closed; said afresh later, it comes back.
    _, revived = st.add_loop(kind="waiting_on", title="Waiting on the shelving quote",
                             said_at=NOW_UTC - timedelta(days=1))
    assert revived is False and st.get_loop(shown["id"])["status"] == "resolved"


# ── 8. Tasks › Ideas, where finds go ───────────────────────────────────────────

def _due_soon(st: ProactiveStore, title: str, **kw) -> Dict[str, Any]:
    loop, _ = st.add_loop(kind=kw.pop("kind", "commitment"), title=title,
                          due_at=policy.iso_utc(NOW_UTC + timedelta(hours=5)), **kw)
    return loop


def _urgent_due(st: ProactiveStore, title: str, *, hours: float = 2.0, at: datetime = NOW_UTC, **kw) -> Dict[str, Any]:
    loop, _ = st.add_loop(kind=kw.pop("kind", "commitment"), title=title,
                          due_at=policy.iso_utc(at + timedelta(hours=hours)), **kw)
    return loop


def test_a_find_goes_to_ideas_and_costs_no_draft(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False)
    box, ideas = _fake_inbox()
    loop = _due_soon(st, "Send the signed lease back")
    llm = _FakeLlm()
    res = sweep.run_signal_sweep(st, llm=llm, inbox=box, now_utc=NOW_UTC, now_local=NOW_LOCAL)
    assert res["created_offers"] == 1 and res["sent_to_ideas"] == 1
    assert llm.calls == []            # the Ideas card has no draft on it, so none is bought
    (idea,) = ideas.rows.values()
    # The idea is named after the item itself, so "Due soon: X" and "Past its date: X" are one idea.
    assert idea["title"] == "Send the signed lease back" and idea["source"] == "Proactivity"
    # Yours to do, with the bot's help; said as a time, since the card is still there days later.
    assert idea["who"] == "together" and idea["why"].startswith("Due ") and " h." not in idea["why"]
    (offer,) = st.list_offers(status="pending")
    assert offer["delivered_to"] == "ideas" and offer["idea_id"] == idea["id"] and offer["loop_id"] == loop["id"]
    assert inbox.describe(st, box) == {"goes_to": "ideas", "state": "ok", "to_chat": False, "to_ideas": True,
                                       "note": inbox.STATES["ok"]}


def test_adding_an_idea_accepts_the_suggestion_and_closes_the_item(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False)
    box, ideas = _fake_inbox()
    loop = _due_soon(st, "Send the signed lease back")
    sweep.run_signal_sweep(st, inbox=box, now_utc=NOW_UTC, now_local=NOW_LOCAL)
    (idea,) = ideas.rows.values()
    ideas.rows[idea["id"]]["state"] = "added"          # the person tapped Add & Start

    res = sweep.run_signal_sweep(st, inbox=box, now_utc=NOW_UTC + timedelta(hours=1),
                                 now_local=NOW_LOCAL + timedelta(hours=1))
    assert res["ideas_answers"]["added"] == 1
    assert st.list_offers(status="pending") == []
    done = st.get_loop(loop["id"])
    assert done["status"] == "resolved" and done["resolved_by"] == "task"
    assert st.get_calibration("prepared_draft")["accepted"] == 1
    assert res["created_offers"] == 0                 # and it is not raised again


def test_dismissing_an_idea_drops_the_item_for_good(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False)
    box, ideas = _fake_inbox()
    loop = _due_soon(st, "Renew the parking permit")
    sweep.run_signal_sweep(st, inbox=box, now_utc=NOW_UTC, now_local=NOW_LOCAL)
    (idea,) = ideas.rows.values()
    ideas.rows[idea["id"]]["state"] = "dismissed"

    for hours in (1, 30, 60):       # past its date and well beyond: it never comes back
        res = sweep.run_signal_sweep(st, inbox=box, now_utc=NOW_UTC + timedelta(hours=hours),
                                     now_local=NOW_LOCAL + timedelta(hours=hours))
        assert res["created_offers"] == 0
    gone = st.get_loop(loop["id"])
    assert gone["status"] == "dropped" and gone["resolved_by"] == "idea_dismissed"
    assert len(ideas.rows) == 1


def test_an_idea_that_fades_untouched_counts_for_nothing(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False)
    box, ideas = _fake_inbox()
    _due_soon(st, "Renew the parking permit")
    sweep.run_signal_sweep(st, inbox=box, now_utc=NOW_UTC, now_local=NOW_LOCAL)
    (idea,) = ideas.rows.values()
    ideas.rows[idea["id"]]["state"] = "expired"
    assert inbox.sync(st, box) == {"added": 0, "dismissed": 0, "expired": 1}
    cal = st.get_calibration("prepared_draft")
    assert cal["threshold"] == policy.DEFAULT_THRESHOLD and cal["dismissed"] == 0


def test_dismissing_on_the_page_takes_the_idea_away_too(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False)
    box, ideas = _fake_inbox()
    _due_soon(st, "Renew the parking permit")
    sweep.run_signal_sweep(st, inbox=box, now_utc=NOW_UTC, now_local=NOW_LOCAL)
    (offer,) = st.list_offers(status="pending")
    result = st.respond_to_offer(offer["id"], "dismiss")
    inbox.withdraw(st, result["offer"], box)
    assert [row["state"] for row in ideas.rows.values()] == ["dismissed"]


def test_an_item_that_is_done_takes_its_idea_with_it(tmp_path):
    """Seen live: the chats closed an item seconds after a suggestion for it went to Ideas."""
    st = _on(tmp_path, scan_recent_chats=False)
    box, ideas = _fake_inbox()
    _due_soon(st, "Renew the parking permit")
    _due_soon(st, "Send the signed lease back")
    sweep.run_signal_sweep(st, inbox=box, now_utc=NOW_UTC, now_local=NOW_LOCAL)
    offers = {of["title"]: of for of in st.list_offers(status="pending")}
    assert len(offers) == 2 and all(of["delivered_to"] == "ideas" for of in offers.values())
    bar_before = st.get_calibration("prepared_draft")["threshold"]

    permit = next(of for title, of in offers.items() if "parking permit" in title)
    st.update_loop(permit["loop_id"], status="resolved", resolved_by="scan")
    assert inbox.settle_closed(st, box) == 1
    assert st.get_offer(permit["id"])["status"] == "expired"
    states = {row["title"]: row["state"] for row in ideas.rows.values()}
    assert states == {"Renew the parking permit": "dismissed", "Send the signed lease back": "new"}
    # Closing it this way is no answer: the kind's bar stays where it was.
    assert st.get_calibration("prepared_draft")["threshold"] == bar_before
    assert inbox.settle_closed(st, box) == 0

    # One the person already added in Ideas counts as taken up, not as closed unseen.
    lease = next(of for title, of in offers.items() if "lease" in title)
    next(row for row in ideas.rows.values() if "lease" in row["title"])["state"] = "added"
    st.update_loop(lease["loop_id"], status="dropped", resolved_by="user")
    inbox.settle_closed(st, box)
    assert st.get_offer(lease["id"])["status"] == "accepted"


def test_without_ideas_a_find_stays_on_the_page_and_says_why(tmp_path):
    for label, box, state in (
        ("ideas off in the app", _fake_inbox(on=False)[0], "off"),
        ("add-on not installed", inbox.Inbox("default", modules={}), "missing"),
        ("add-on too old", inbox.Inbox("default", modules={"hermes_hq_ideas": object(), "hermes_hq_tasks": None,
                                                           "hermes_hq_push_core": None}), "old"),
        ("no inbox at all", None, "missing"),
    ):
        st = _on(tmp_path / label.replace(" ", "_"), scan_recent_chats=False)
        _due_soon(st, "Renew the parking permit")
        res = sweep.run_signal_sweep(st, llm=_FakeLlm(), inbox=box, now_utc=NOW_UTC, now_local=NOW_LOCAL)
        assert res["created_offers"] == 1 and res["sent_to_ideas"] == 0, label
        (offer,) = st.list_offers(status="pending")
        assert offer["delivered_to"] == "page", label
        where = inbox.describe(st, box)
        assert where["state"] == state and where["to_ideas"] is False and "stay on the Proactivity page" in where["note"], label

    st = _on(tmp_path / "switched_off", scan_recent_chats=False, ideas_inbox=False)
    box, ideas = _fake_inbox()
    _due_soon(st, "Renew the parking permit")
    sweep.run_signal_sweep(st, inbox=box, now_utc=NOW_UTC, now_local=NOW_LOCAL)
    assert ideas.rows == {} and inbox.describe(st, box)["state"] == "setting_off"


def test_the_real_ideas_tab_takes_a_find_and_reports_back(tmp_path):
    """The same path against the hermes-hq-push add-on's own code (its 0.9.90 ``ideas.offer``)."""
    if not (PUSH_DIR / "ideas.py").is_file():
        pytest.skip("hermes-hq-push is not beside this plugin")
    mods = {}
    for name, filename in (("hermes_hq_tasks", "tasks.py"), ("hermes_hq_ideas", "ideas.py")):
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(name, PUSH_DIR / filename)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
        mods[name] = sys.modules[name]
    mods["hermes_hq_push_core"] = None
    tasks_store = mods["hermes_hq_tasks"].Store(tmp_path / "tasks.db")
    tasks_store.put_settings({"ideas": True})
    box = inbox.Inbox("default", modules=mods, tasks_store=tasks_store)
    assert box.state() == "ok"

    st = _on(tmp_path, scan_recent_chats=False)
    loop = _due_soon(st, "Send the signed lease back")
    res = sweep.run_signal_sweep(st, inbox=box, now_utc=NOW_UTC, now_local=NOW_LOCAL)
    assert res["sent_to_ideas"] == 1
    (offer,) = st.list_offers(status="pending")
    idea = mods["hermes_hq_ideas"].get(tasks_store, offer["idea_id"])
    assert idea["state"] == "new" and idea["title"] == "Send the signed lease back" and idea["source"] == "Proactivity"

    mods["hermes_hq_ideas"].add(tasks_store, idea["id"])
    assert inbox.sync(st, box)["added"] == 1
    assert st.get_loop(loop["id"])["resolved_by"] == "task"


# ── 8b. The bot's own chat, where finds are said ───────────────────────────────

class _FakeDoor:
    """Hermes's door to a bot's own chat, with the two calls ``chat.Door`` makes."""

    def __init__(self, *, running: bool = True, takes: bool = True, session_id: str = "botchat"):
        self.running, self.takes, self.session_id = running, takes, session_id
        self.turns: Dict[str, str] = {}   # delivery id -> the turn handed over
        self.lost_reply = False           # Hermes takes the turn, then the answer to us is lost
        self.failed: set = set()          # delivery ids the bot could not answer
        self.fail_next = False

    def find_canonical_live_owner(self, home):
        if not self.running:
            raise ValueError("profile authority is not ready")
        return {"profile_home": str(home), "session_id": self.session_id, "lease_id": "lease",
                "live_session_id": self.session_id, "canonical": True}

    def deliver_to_live_owner(self, home, owner, message, *, delivery_id=None):
        if not self.takes:
            raise RuntimeError("admission_conflict")
        if self.fail_next:
            self.fail_next = False
            self.failed.add(delivery_id)
        if delivery_id in self.failed:
            return {"status": "failed", "admission_id": "adm_" + delivery_id[:6], "delivery_id": delivery_id}
        if self.turns.setdefault(delivery_id, message) != message:   # the same id twice is one turn
            raise RuntimeError("admission_conflict")
        if self.lost_reply:
            raise TimeoutError("no answer from the gateway")
        return {"status": "queued", "admission_id": "adm_" + delivery_id[:6], "delivery_id": delivery_id,
                "message": self.turns[delivery_id]}


def _door(tmp_path: Path, **kw):
    hermes = _FakeDoor(**kw)
    return chat.Door(tmp_path / "home", transport=hermes), hermes


def packet_loops(st) -> List[Dict[str, Any]]:
    return list(pkg.packet.build(st, now_utc=NOW_UTC, settings=st.get_settings()).loops)


def _check(st, door, box=None, *, at: datetime = NOW_UTC, trigger: str = "idle_task", llm=None,
           answered: bool = True) -> Dict[str, Any]:
    """One check. With *answered*, the bot also gets through the turn it was handed, as it nearly always does."""
    res = sweep.run_signal_sweep(st, llm=llm, inbox=box, door=door, trigger=trigger, now_utc=at,
                                 now_local=at.astimezone(CHICAGO))
    if answered and res["said_in_chat"]:
        with st._connect() as conn:
            conn.execute("UPDATE hand_offs SET finished_at=? WHERE delivery_id != ''", (policy.iso_utc(at),))
            conn.commit()
        st.note_raised([str(o["title"]) for o in st.list_offers_said(now=at) if o["said_at"] == policy.iso_utc(at)], now=at)
    return res


def test_a_find_is_looked_into_and_said_in_the_bots_chat(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    box, ideas = _fake_inbox()
    lease = _urgent_due(st, "Send the signed lease back", detail="The landlord wants it by email.")
    permit = _urgent_due(st, "Renew the parking permit")
    _age(st, "loops", permit["id"], "updated_at", NOW_UTC - timedelta(hours=1))   # equal otherwise: either could be first
    llm = _FakeLlm()
    res = _check(st, door, box, llm=llm)

    # Both urgent finds ride in ONE turn handed to the bot; nothing goes to Ideas and no draft is bought.
    assert res["created_offers"] == 2 and res["said_in_chat"] == 2 and res["sent_to_ideas"] == 0
    assert ideas.rows == {} and llm.calls == []
    (turn,) = hermes.turns.values()
    assert "sent an urgent nudge about 2" in res["summary"]
    assert inbox.describe(st, box, door) == {"goes_to": "chat", "state": "chat", "to_chat": True, "to_ideas": False,
                                             "note": inbox.STATES["chat"]}

    # The first line is a short, bracket-safe Cronjob header (<220 chars, no inner ']'); full
    # instructions live in `hand_offs.context` and are injected via `pre_llm_call`.
    head, _, body = turn.partition("\n")
    assert head.startswith('[Cronjob "Proactivity" output') and head.endswith("]") and head.count("]") == 1
    assert len(head) < 220 and "[SILENT]" not in head
    assert "not the user" in head[:400].lower()
    assert re.match(r'^\[Cronjob "([^"\n]{1,160})" output\b[^\]\n]*\][ \t]*(?:\n|$)', turn).group(1) == "Proactivity"
    assert origin.is_relayed_notice(turn) and session_scan._is_relayed_notice(turn)
    m = pkg.turns.parse_marker(turn)
    assert m is not None and m.kind == "nudge"
    ho = st.get_hand_off(m.ref)
    assert ho is not None and "read-only" in ho["context"].lower() and lease["id"] in ho["context"]
    assert "Checking whether these 2 things need you now." in body
    assert "1. Due soon: Send the signed lease back\n" in body and "Renew the parking permit" in body
    assert body.count("Mar 4") == 2 and "Why now" not in body
    told = chat.nudge_body_text(
        [{"title": "Answer the landlord", "summary": "They are waiting on the lease.", "why": "They wrote twice.",
          "loop_id": "lp_1"}], {"lp_1": {"due_at": "2026-03-04T23:00:00Z"}}, hand_off_id="n_1", day_words=lambda iso: "Mar 4")
    assert "Answer the landlord (due Mar 4)" in told and "Why now: They wrote twice." in told
    assert "From the chat: The landlord wants it by email." in body and lease["id"] not in body

    # They wait for an answer, so the same item is not found again an hour later.
    offers = st.list_offers(status="pending")
    assert {o["delivered_to"] for o in offers} == {"chat"} and all(o["said_at"] for o in offers)
    assert len({o["chat_delivery_id"] for o in offers}) == 1
    again = _check(st, door, box, at=NOW_UTC + timedelta(hours=1))
    assert again["created_offers"] == 0 and again["said_in_chat"] == 0 and len(hermes.turns) == 1
    assert any(row["event_type"] == "said_in_chat" for row in st.list_audit(limit=20))


def test_one_find_reads_as_one_thing_and_lookup_can_be_turned_off(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, chat_lookup=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    _urgent_due(st, "Call the dentist about Thursday")
    _check(st, door)
    (turn,) = hermes.turns.values()
    head, _, body = turn.partition("\n")
    m = pkg.turns.parse_marker(turn)
    assert m is not None and m.kind == "nudge"
    ho = st.get_hand_off(m.ref)
    assert ho is not None and "Do not use tools" in ho["context"]
    assert "Checking whether this needs you now." in body and "1. " not in body
    assert inbox.describe(st, None, door)["state"] == "chat_tell"


def test_messages_wait_for_quiet_hours_the_daily_limit_and_a_chat_in_full_flow(tmp_path):
    night = datetime(2026, 3, 5, 5, 0, tzinfo=timezone.utc)       # 11 pm in Chicago
    morning = datetime(2026, 3, 5, 15, 0, tzinfo=timezone.utc)    # 9 am

    # Quiet hours: urgent find is held and said after them. A check the person asked for goes out anyway.
    st = _on(tmp_path / "quiet", scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    late = datetime(2026, 3, 5, 13, 30, tzinfo=timezone.utc)      # 7:30 am, half an hour before quiet hours end
    _urgent_due(st, "Send the signed lease back", at=late)
    held = _check(st, door, at=late)
    assert held["said_in_chat"] == 0 and held["chat_held"] == "quiet_hours" and held["chat_waiting"] == 1
    assert hermes.turns == {} and "for after quiet hours" in held["summary"]
    st.update_settings({"checkin_time": "11:00"})                # no check-in is about to say it instead
    assert _check(st, door, at=late + timedelta(minutes=35))["said_in_chat"] == 1 and len(hermes.turns) == 1
    # A find with no open item behind it would be too old by morning, so the check-in has it.
    heads_up = st.create_offer(category="pre_event", title="The school closes tomorrow", summary="Snow is on its way.", why="Mail",
                               tier=2, confidence=0.9, urgent=True, now_utc=night, now_local=night.astimezone(CHICAGO))["offer"]
    st.mark_offer_delivered(heads_up["id"], delivered_to="chat")
    assert _check(st, door, at=night)["said_in_chat"] == 0 and st.get_offer(heads_up["id"])["delivered_to"] == "checkin"
    # Unless it is over before the next check-in: then it is said when the night ends.
    st.update_settings({"checkin_time": "11:00"})
    early = st.create_offer(category="pre_event", title="The ticket desk closes", summary="At 10 in the morning.", why="Mail", tier=2,
                            confidence=0.9, urgent=True, until=night + timedelta(hours=11), now_utc=night, now_local=night.astimezone(CHICAGO))["offer"]
    st.mark_offer_delivered(early["id"], delivered_to="chat")
    assert _check(st, door, at=night)["said_in_chat"] == 0 and st.get_offer(early["id"])["delivered_to"] == "chat"

    # What came due during the night is not said in the morning: there is nothing left to do about it.
    st = _on(tmp_path / "gone", scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    _urgent_due(st, "Send the signed lease back", at=night)
    _check(st, door, at=night)
    assert _check(st, door, at=morning)["said_in_chat"] == 0 and hermes.turns == {}
    assert st.list_offers(status="pending") == []

    st = _on(tmp_path / "asked", scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    _urgent_due(st, "Send the signed lease back", at=night)
    assert _check(st, door, at=night, trigger="manual")["said_in_chat"] == 1

    # The limit is on messages, and holds even for a check the person asked for.
    st = _on(tmp_path / "limit", scan_recent_chats=False, daily_message_budget=1)
    door, hermes = _door(tmp_path)
    _urgent_due(st, "Send the signed lease back")
    assert _check(st, door)["said_in_chat"] == 1
    _urgent_due(st, "Renew the parking permit")
    later = _check(st, door, at=NOW_UTC + timedelta(hours=1), trigger="manual")
    assert later["said_in_chat"] == 0 and later["chat_held"] == "limit" and len(hermes.turns) == 1
    next_day = NOW_UTC + timedelta(hours=25)
    _urgent_due(st, "Call the dentist about Thursday", at=next_day)
    assert _check(st, door, at=next_day)["said_in_chat"] == 1

    # The person is talking to the bot right now: it waits for the next check.
    db = tmp_path / "state.db"
    conn = _state_db(db)
    _chat(conn, "botchat", [("user", "What is for dinner?", NOW_UTC - timedelta(minutes=2))], title="Bot Chat")
    st = ProactiveStore(data_dir=tmp_path / "busy" / "data", sync_hermes_config=False, state_db_path=db)
    st.update_settings({"enabled": True, "scan_recent_chats": False, "daily_message_budget": 3})
    door, hermes = _door(tmp_path)
    _urgent_due(st, "Send the signed lease back")
    busy = _check(st, door)
    assert busy["said_in_chat"] == 0 and busy["chat_held"] == "busy" and hermes.turns == {}
    assert _check(st, door, at=NOW_UTC + timedelta(minutes=1), trigger="manual")["chat_held"] == "busy"
    assert _check(st, door, at=NOW_UTC + timedelta(minutes=30))["said_in_chat"] == 1


def test_a_message_carries_three_finds_at_most_and_a_hand_off_hermes_refuses_is_tried_again(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path, takes=False)
    for title in ("Send the signed lease back", "Renew the parking permit", "Call the dentist about Thursday",
                  "Book the car in for its service"):
        _urgent_due(st, title, hours=3)
    first = _check(st, door)
    assert first["created_offers"] == 4 and first["said_in_chat"] == 0 and first["chat_held"] == "refused"
    assert all(o["said_at"] is None for o in st.list_offers(status="pending"))

    hermes.takes = True
    second = _check(st, door, at=NOW_UTC + timedelta(hours=1))
    assert second["said_in_chat"] == 3 and second["chat_waiting"] == 1
    (turn,) = hermes.turns.values()
    assert "these 3 things" in turn and "4. " not in turn
    third = _check(st, door, at=NOW_UTC + timedelta(hours=2))
    assert third["said_in_chat"] == 1 and len(hermes.turns) == 2

    # The bot was not running at all: the same, with its own reason.
    st2 = _on(tmp_path / "down", scan_recent_chats=False, daily_message_budget=3)
    door2, hermes2 = _door(tmp_path, running=False)
    _urgent_due(st2, "Send the signed lease back")
    assert _check(st2, door2)["chat_held"] == "not_running"


def test_an_interruption_comes_once_and_never_about_a_passed_date(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    loop = _urgent_due(st, "Send the signed lease back")
    _age(st, "loops", loop["id"], "updated_at", NOW_UTC)
    assert _check(st, door)["said_in_chat"] == 1
    # Nobody answers and the date goes by: the next check-in may mention it, a nudge does not.
    for hours in (1, 4, 24):
        assert _check(st, door, at=NOW_UTC + timedelta(hours=hours))["said_in_chat"] == 0
    assert len(hermes.turns) == 1 and st.get_loop(loop["id"])["status"] == "open"
    # Once every check-in had its chance (a weekend included), the item itself is let go.
    _check(st, door, at=NOW_UTC + timedelta(hours=84))
    assert st.get_loop(loop["id"])["resolved_by"] == "elapsed" and len(hermes.turns) == 1


def test_a_nudge_waits_its_turn_and_skips_what_was_already_said(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, daily_message_budget=5)
    door, hermes = _door(tmp_path)
    st.note_raised(["Good morning.", "The lease is waiting for your signature: send it back signed (Mail, 7:10 AM)"], now=NOW_UTC)
    _urgent_due(st, "Send the signed lease back", hours=2.5)
    _urgent_due(st, "Renew the parking permit", hours=2.5)
    held = _check(st, door, at=NOW_UTC + timedelta(minutes=10))
    assert held["said_in_chat"] == 0 and held["chat_held"] == "just_spoke" and held["chat_waiting"] == 1
    assert _check(st, door, at=NOW_UTC + timedelta(minutes=70))["said_in_chat"] == 1
    (turn,) = hermes.turns.values()
    assert "parking permit" in turn and "lease" not in turn

    # A check-in is about to start: it will read the item itself.
    st = _on(tmp_path / "soon", scan_recent_chats=False, midday_checkin=True, midday_time="14:30")
    door, hermes = _door(tmp_path)
    _urgent_due(st, "Renew the parking permit")
    assert _check(st, door)["chat_held"] == "checkin_soon" and hermes.turns == {}


def test_what_cannot_wait_is_not_held_back_by_what_can(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, daily_message_budget=5)
    door, hermes = _door(tmp_path)
    st.note_raised(["Good morning."], now=NOW_UTC - timedelta(minutes=10))
    _urgent_due(st, "Reply to Juno about the catering menu", hours=2.9)
    assert _check(st, door)["chat_held"] == "just_spoke"
    _urgent_due(st, "Send Wren the signed lease", hours=1.2)
    assert _check(st, door)["said_in_chat"] == 2   # one message, the lease on top
    (turn,) = hermes.turns.values()
    assert turn.index("signed lease") < turn.index("catering menu")


def test_a_watched_deadline_is_said_in_time_or_not_at_all(tmp_path):
    for n, (minutes, said) in enumerate(((70, 1), (170, 0), (15, 0))):
        st = _on(tmp_path / str(n), scan_recent_chats=False, daily_message_budget=5)
        door, hermes = _door(tmp_path)
        st.note_raised(["Good morning."], now=NOW_UTC - timedelta(minutes=10))
        st.add_watch(kind="deadline", label="Grant portal closes", target=policy.iso_utc(NOW_UTC + timedelta(minutes=minutes)))
        assert _check(st, door)["said_in_chat"] == said, minutes
        # Past the last useful moment it is dropped, not posted late.
        assert _check(st, door, at=NOW_UTC + timedelta(minutes=max(60, minutes - 10)))["said_in_chat"] == 0, minutes


def test_what_changed_is_let_through_while_the_first_find_still_waits_for_an_answer(tmp_path):
    st = _on(tmp_path)

    def find(title):
        return st.create_offer(category="pre_event", title=title, summary="From mail.", why="Mail.", suggested_action="Look.",
                               tier=2, confidence=0.9, urgent=True, now_utc=NOW_UTC)

    first = find("Flight UA12 to Denver delayed")
    st.mark_offers_said([first["offer"]["id"]], delivery_id="d1", now=NOW_UTC)
    assert find("Flight UA12 to Denver is delayed")["ok"] is False
    assert find("Flight UA12 to Denver cancelled")["ok"] is True


def test_events_saved_as_urgent_by_an_older_version_are_urgent_no_more(tmp_path):
    st = _on(tmp_path)
    old = st.add_loop(kind="pre_event", title="Weekly team meeting", priority=1)[0]["id"]
    mine = st.add_loop(kind="pre_event", title="Pack for the ferry", priority=1, source_session="dashboard")[0]["id"]
    with st._connect() as conn:
        conn.execute("DELETE FROM meta WHERE key='migrated_0_9'")
        conn.commit()
    pkg.store._SCHEMA_READY.clear()
    assert st.get_loop(old)["priority"] == 2 and st.get_loop(mine)["priority"] == 1
    new = st.add_loop(kind="pre_event", title="Board the last train", priority=1)[0]["id"]
    pkg.store._SCHEMA_READY.clear()
    assert st.get_loop(new)["priority"] == 1   # once only


def test_the_date_outlives_the_copy_that_had_it(tmp_path):
    st = _on(tmp_path)
    due = policy.iso_utc(NOW_UTC + timedelta(days=6))
    later = st.add_loop(kind="commitment", title="Walrus placeholder", due_at=policy.iso_utc(NOW_UTC + timedelta(days=9)))[0]["id"]
    for n in range(4):
        st.add_loop(kind="pre_event", title=f"Zebra{n} walrus{n} day", due_at=policy.iso_utc(NOW_UTC + timedelta(days=n + 1)))
    dated = st.add_loop(kind="commitment", title="Sign the warehouse lease addendum", due_at=due)[0]["id"]
    fresh = st.add_loop(kind="commitment", title="Zebra placeholder")[0]["id"]
    with st._connect() as conn:
        conn.execute("UPDATE loops SET title='Warehouse lease addendum: sign it' WHERE id=?", (fresh,))
        conn.execute("UPDATE loops SET title='The warehouse lease addendum to sign' WHERE id=?", (later,))
        conn.commit()
    sweep.tidy_loops(st, now_utc=NOW_UTC)
    assert st.get_loop(later)["status"] == "dropped"
    assert st.get_loop(dated)["status"] == "dropped" and st.get_loop(fresh)["due_at"] == due


def _nudge_hooks(tmp_path, monkeypatch, **settings):
    """The hooks around one nudge turn that Hermes accepted, on a clock that stands at NOW_UTC."""
    monkeypatch.setattr(policy, "utc_now", lambda: NOW_UTC)
    db = tmp_path / "state.db"
    _chat(_state_db(db), "botchat", [("user", "Morning", NOW_UTC - timedelta(hours=5))], title="Bot Chat")
    ctx = _FakeCtx(tmp_path / "data")
    pkg.register(ctx)
    st = ProactiveStore(data_dir=tmp_path / "data", sync_hermes_config=False, state_db_path=db)
    st.update_settings({"enabled": True, "scan_recent_chats": False, "daily_message_budget": 2, **settings})
    monkeypatch.setattr(ProactiveStore, "resolve_state_db_path", lambda self: db)
    door, hermes = _door(tmp_path)
    loop = _urgent_due(st, "Renew the parking permit")
    assert _check(st, door, answered=False)["said_in_chat"] == 1
    (turn,) = hermes.turns.values()
    return st, door, hermes, loop, turn, ctx.hooks["pre_llm_call"][0], ctx.hooks["post_llm_call"][0]


def test_a_nudge_that_finds_nothing_to_say_costs_nothing(tmp_path, monkeypatch):
    st, door, hermes, loop, turn, pre, post = _nudge_hooks(tmp_path, monkeypatch)
    st.note_raised(["**The boiler inspection is overdue.** Call the office."], now=NOW_UTC - timedelta(hours=6))
    told = pre(user_message=turn, session_id="botchat", turn_id="t1", platform="desktop")["context"]
    assert "exactly [SILENT]" in told and loop["id"] in told
    assert "Already told the user" in told and "The boiler inspection is overdue" in told
    assert st.nudge_budget(now=NOW_UTC, settings=st.get_settings())["used"] == 1
    post(user_message=turn, session_id="botchat", turn_id="t1", assistant_response="[SILENT]")
    assert st.nudge_budget(now=NOW_UTC, settings=st.get_settings())["used"] == 0
    assert len(st.recently_raised(now=NOW_UTC)) == 1 and st.list_offers_said(now=NOW_UTC) == []
    # It looked and there was nothing in it, so it does not look again an hour later.
    assert _check(st, door, at=NOW_UTC + timedelta(hours=1))["said_in_chat"] == 0


def test_a_watched_deadline_is_still_a_deadline_after_a_failed_try(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    find = st.create_offer(category="pre_event", title="The bank holds the line until 1 PM", summary="Call them back before then.",
                           why="Mail", tier=2, confidence=0.9, urgent=True, until=NOW_UTC + timedelta(minutes=40),
                           now_utc=NOW_UTC, now_local=NOW_LOCAL)["offer"]
    st.mark_offer_delivered(find["id"], delivered_to="chat")
    assert _check(st, door, answered=False)["said_in_chat"] == 1          # handed over, and the turn never finished
    assert _check(st, door, at=NOW_UTC + timedelta(minutes=45))["said_in_chat"] == 0 and len(hermes.turns) == 1


def test_a_date_that_moves_up_to_today_is_news(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    slides, permit = (st.add_loop(kind="commitment", title=t, due_at=policy.iso_utc(NOW_UTC + timedelta(days=2)))[0]
                      for t in ("Send the slides to Ada", "Renew the parking permit"))
    st.note_raised(["**Send the slides to Ada** by Friday.", "**Renew the parking permit** by Friday."], now=NOW_UTC - timedelta(hours=6))
    st.update_loop(slides["id"], due_at=policy.iso_utc(NOW_UTC + timedelta(hours=2)), detail="Ada moved it up to 4 PM today.")
    st.update_loop(permit["id"], due_at=policy.iso_utc(NOW_UTC + timedelta(days=2, hours=1)))   # the same day still
    assert st.get_loop(permit["id"])["moved_up_at"] is None
    assert _check(st, door)["said_in_chat"] == 1 and "slides to Ada" in "".join(hermes.turns.values())

    # Also when it was a nudge that said it.
    st.add_loop(kind="commitment", title="Approve the roofer's quote", priority=1, due_at=policy.iso_utc(NOW_UTC + timedelta(hours=22)))
    assert _check(st, door, at=NOW_UTC + timedelta(hours=2))["said_in_chat"] == 1
    st.add_loop(kind="commitment", title="Approve the roofer's quote", due_at=policy.iso_utc(NOW_UTC + timedelta(hours=6)))
    assert _check(st, door, at=NOW_UTC + timedelta(hours=4))["said_in_chat"] == 1


def test_what_just_came_in_as_urgent_speaks_up_before_its_date(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    st.add_loop(kind="commitment", title="Renew the parking permit", due_at=policy.iso_utc(NOW_UTC + timedelta(hours=20)))
    assert _check(st, door)["said_in_chat"] == 0
    st.add_loop(kind="follow_up", title="Approve the roofer's quote", detail="They give the slot away tonight.", priority=1,
                due_at=policy.iso_utc(NOW_UTC + timedelta(hours=20)))
    assert _check(st, door)["said_in_chat"] == 1 and "roofer" in "".join(hermes.turns.values())


def test_a_check_in_that_is_tried_again_says_the_urgent_things_itself(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    find = st.create_offer(category="pre_event", title="The bank holds the line", summary="Call them back before then.", why="Mail",
                           tier=2, confidence=0.9, urgent=True, now_utc=NOW_UTC, now_local=NOW_LOCAL)["offer"]
    st.mark_offer_delivered(find["id"], delivered_to="chat")
    ck = st.open_checkin(slot="morning", local_date="2026-03-04", now=NOW_UTC - timedelta(minutes=50))
    st.finish_checkin(ck["id"], outcome="timed_out", now=NOW_UTC - timedelta(minutes=40))
    _urgent_due(st, "Send the signed lease back")
    res = _check(st, door)
    assert res["morning_retried"] and res["said_in_chat"] == 0 and len(hermes.turns) == 1
    assert st.get_offer(find["id"])["delivered_to"] == "checkin"


def test_a_watch_follows_its_event_and_ends_when_it_is_cancelled(tmp_path):
    watches, clinic = pkg.watches, "Clinic visit with Dr Lin"

    def diary(name):
        st = _on(tmp_path / name, scan_recent_chats=False)

        def see(*events, source="calendar_prefetch", now=NOW_UTC):
            """What is watched after one read of the calendar (or of a mail)."""
            found = [w for title, at in events for w in watches.extract_from_text(
                title, now_utc=now, source=source, date_iso=at[:10], hour=int(at[11:13]), minute=int(at[14:16]))]
            assert len(found) == len(events)
            watches.sync_auto_watches(st, found, now_utc=now)
            return watched()

        def chat_says(at, done=(), **kw):
            out = {"suppressed": 0, "loops_captured": 0, "loops_closed": 0}
            rows = [{"kind": "event_logistics", "label": clinic, "event_at": at, **kw}] if at else []
            sweep._apply_scan_answer(st, {"resolved_loop_ids": list(done), "watches": rows}, sweep._open_items(st), out,
                                     radar_on=True, trigger="idle_task", now_utc=NOW_UTC)
            return watched()

        def watched():
            return sorted(pkg.clock.to_local(policy.parse_iso(w["condition"]["event_at"])).strftime("%d %H:%M") for w in st.list_watches())

        return st, see, chat_says

    # The calendar moves it. Later the same morning the warning stands; on another day it is given again.
    st, see, chat_says = diary("moves")
    assert see((clinic, "2026-03-05 08:30")) == ["05 08:30"]
    watches.mark_milestone_fired(st, st.list_watches()[0]["id"], "night_before")
    assert see((clinic, "2026-03-05 09:15")) == ["05 09:15"]
    assert st.list_watches()[0]["condition"]["milestones_fired"] == ["night_before"]
    talk = ("Team conference downtown", "2026-03-05 09:15")          # something else takes its old place
    assert see((clinic, "2026-03-06 08:30"), talk) == ["05 09:15", "06 08:30"]
    assert all(w["condition"]["milestones_fired"] == [] for w in st.list_watches())

    # A chat saw it first, then the calendar moves it. Another trip of that name moves nothing.
    st, see, chat_says = diary("chat")
    assert chat_says("2026-03-05T08:30") == ["05 08:30"] == see((clinic, "2026-03-05 08:30")) == chat_says("2026-03-19T08:30")
    assert see((clinic, "2026-03-06 08:30")) == ["06 08:30"]
    # Named by the chat, it moves, also while the calendar still has the old time.
    assert chat_says("2026-03-07T10:00", id=st.list_watches()[0]["id"]) == ["07 10:00"] == see((clinic, "2026-03-06 08:30"))

    # Something to do about it is an item, also when the model tags it with the watch.
    sweep._apply_scan_answer(st, {"open_loops": [{"id": st.list_watches()[0]["id"], "title": "Upload the insurance card for the visit"}]},
                             sweep._open_items(st), {"suppressed": 0, "loops_captured": 0, "loops_closed": 0},
                             radar_on=True, trigger="idle_task", now_utc=NOW_UTC)
    assert [lp["title"] for lp in st.list_loops(status="open")] == ["Upload the insurance card for the visit"]

    # Cancelled: gone for good, though the calendar still has it. Booked again, it is watched again.
    _age(st, "watches", st.list_watches()[0]["id"], "created_at", NOW_UTC - timedelta(days=20))
    assert chat_says("", done=[st.list_watches()[0]["id"]]) == [] == see((clinic, "2026-03-06 08:30"))
    assert see((clinic, "2026-03-06 15:00")) == ["06 15:00"]

    # Something of every day is one watch, warned about once.
    st, see, chat_says = diary("daily")
    week = [("Drive to school", f"2026-03-{d:02d} 08:30") for d in range(5, 11)]
    assert [see(*week[n:], now=NOW_UTC + timedelta(days=n)) for n in range(3)] == [["05 08:30"], [], []]


def test_an_early_look_that_said_nothing_looks_again_near_the_date(tmp_path):
    st = _on(tmp_path, scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    st.add_loop(kind="commitment", title="Send the signed contract to Juno", priority=1, due_at=policy.iso_utc(NOW_UTC + timedelta(hours=6)))
    assert _check(st, door, answered=False)["said_in_chat"] == 1
    (offer,) = st.list_offers_said(now=NOW_UTC)
    st.take_back_nudge(offer["chat_delivery_id"], answered=True, now=NOW_UTC)
    said = [_check(st, door, at=NOW_UTC + timedelta(hours=h, minutes=5))["said_in_chat"] for h in (1, 2, 3)]
    assert said == [0, 0, 1]


def test_a_nudge_that_was_said_is_remembered(tmp_path, monkeypatch):
    st, door, hermes, loop, turn, pre, post = _nudge_hooks(tmp_path, monkeypatch)
    pre(user_message=turn, session_id="botchat", turn_id="t1", platform="desktop")
    post(user_message=turn, session_id="botchat", turn_id="t1",
         assistant_response="Your parking permit runs out at 4 PM today. Shall I fill in the renewal form?")
    (entry,) = st.recently_raised(now=NOW_UTC)
    assert any("parking permit runs out" in ln for ln in entry["lines"])
    assert st.why_not_now("Parking permit renewal", now=NOW_UTC, paced=False) == "already_raised"
    assert st.nudge_budget(now=NOW_UTC, settings=st.get_settings())["used"] == 1


def test_a_nudge_whose_turn_failed_is_taken_back_and_a_late_one_stays_silent(tmp_path, monkeypatch):
    st, door, hermes, loop, turn, pre, post = _nudge_hooks(tmp_path, monkeypatch)
    # Hermes took it, the model failed, and no reply ever came.
    assert st.take_back_failed_nudges(now=NOW_UTC + timedelta(minutes=10)) == 0
    assert _check(st, door, at=NOW_UTC + timedelta(minutes=40))["said_in_chat"] == 1 and len(hermes.turns) == 2
    assert st.nudge_budget(now=NOW_UTC, settings=st.get_settings())["used"] == 1
    # The first one turns up after all: it is out of date, and the reply is silent.
    late = pre(user_message=turn, session_id="botchat", turn_id="t9", platform="desktop")["context"]
    assert "out of date" in late and "[SILENT]" in late
    post(user_message=turn, session_id="botchat", turn_id="t9", assistant_response="[SILENT]")
    assert st.nudge_budget(now=NOW_UTC, settings=st.get_settings())["used"] == 1   # the second one still counts


@pytest.mark.parametrize("reply", ["[silent]", "`[SILENT]`", "**[SILENT]**.", "NO_REPLY", ""])
def test_silence_is_silence_however_it_is_written(tmp_path, monkeypatch, reply):
    st, door, hermes, loop, turn, pre, post = _nudge_hooks(tmp_path, monkeypatch)
    pre(user_message=turn, session_id="botchat", turn_id="t1", platform="desktop")
    post(user_message=turn, session_id="botchat", turn_id="t1", assistant_response=reply)
    assert st.nudge_budget(now=NOW_UTC, settings=st.get_settings())["used"] == 0 and st.recently_raised(now=NOW_UTC) == []


def test_a_nudge_says_when_the_user_was_last_in_the_chat_it_came_from(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "utc_now", lambda: NOW_UTC)
    monkeypatch.setattr(pkg.clock, "zone", lambda: CHICAGO)
    (tmp_path / "profiles" / "ivy").mkdir(parents=True)
    _chat(_state_db(tmp_path / "profiles" / "ivy" / "state.db"), "c1",
          [("user", "Please take the milk off the order", NOW_UTC - timedelta(minutes=30)), ("assistant", "Done.", NOW_UTC - timedelta(minutes=29))])
    offer = {"title": "Pick up the order", "summary": "Ready at 3 PM.", "loop_id": "lp_1"}

    def body(detail, source="teammate_scan"):
        return chat.nudge_body_text([offer], {"lp_1": {"detail": detail, "source_session": source}}, hand_off_id="n_1", home=tmp_path)

    at = (NOW_UTC - timedelta(minutes=30)).astimezone(CHICAGO).strftime("%a %b %d %H:%M")
    assert f"The user last wrote to @ivy on {at}." in body("@ivy placed the order.")
    assert "last wrote" not in body("@wren placed the order.")
    assert "last wrote" not in body("Dana (dana@ivy.example.com) placed the order.")
    assert "last wrote" not in body("@ivy placed the order.", source="chat_scan")


def test_a_hand_off_in_doubt_goes_again_as_it_was_and_a_failed_one_is_not_counted(tmp_path):
    # Hermes took the turn but its answer to us was lost. A new find turns up before the next
    # check: the first one still goes again as it was, so the bot gets it once, not twice.
    st = _on(tmp_path / "doubt", scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    hermes.lost_reply = True
    _urgent_due(st, "Send the signed lease back")
    assert _check(st, door)["chat_held"] == "refused" and len(hermes.turns) == 1
    hermes.lost_reply = False
    _urgent_due(st, "Renew the parking permit", hours=3)
    again = _check(st, door, at=NOW_UTC + timedelta(hours=1))
    assert again["said_in_chat"] == 1 and again["chat_waiting"] == 1 and len(hermes.turns) == 1
    last = _check(st, door, at=NOW_UTC + timedelta(hours=2))
    assert last["said_in_chat"] == 1 and len(hermes.turns) == 2
    assert sum("Send the signed lease back" in turn for turn in hermes.turns.values()) == 1

    # The bot could not answer the turn: nothing was said, so it is not counted and goes again
    # as a new message (asking again under the spent id would only return the same failure).
    st = _on(tmp_path / "failed", scan_recent_chats=False, daily_message_budget=3)
    door, hermes = _door(tmp_path)
    hermes.fail_next = True
    _urgent_due(st, "Send the signed lease back")
    failed = _check(st, door)
    assert failed["said_in_chat"] == 0 and failed["chat_held"] == "failed"
    assert st.count_chat_messages(hours=24, now=NOW_UTC) == 0
    assert _check(st, door, at=NOW_UTC + timedelta(hours=1))["said_in_chat"] == 1 and len(hermes.turns) == 1


def test_a_retried_nudge_is_fresh_again_and_one_that_ran_is_not_sent_twice(tmp_path, monkeypatch):
    clock_now = [NOW_UTC]
    monkeypatch.setattr(policy, "utc_now", lambda: clock_now[0])
    ctx = _FakeCtx(tmp_path / "data")
    pkg.register(ctx)
    st = ProactiveStore(data_dir=tmp_path / "data", sync_hermes_config=False)
    st.update_settings({"enabled": True, "scan_recent_chats": False, "daily_message_budget": 2})
    door, hermes = _door(tmp_path)
    hermes.lost_reply = True
    _urgent_due(st, "Renew the parking permit", hours=2.9)
    assert _check(st, door)["chat_held"] == "refused"
    (turn,) = hermes.turns.values()
    hand_off = json.loads(st.get_meta(chat.META_ATTEMPT))["hand_off_id"]

    # An hour later it goes again: the bot is told to look, not that it is out of date.
    hermes.lost_reply, clock_now[0] = False, NOW_UTC + timedelta(minutes=61)
    assert _check(st, door, at=clock_now[0], answered=False)["said_in_chat"] == 1
    told = ctx.hooks["pre_llm_call"][0](user_message=turn, session_id="botchat", turn_id="t1", platform="desktop")
    assert "nudge is out of date" not in told["context"] and "FIRST decide" in told["context"]

    # Only the receipt was lost and the bot already looked: nothing is sent or counted.
    st = _on(tmp_path / "ran", scan_recent_chats=False, daily_message_budget=2)
    door, hermes = _door(tmp_path)
    hermes.lost_reply = True
    _urgent_due(st, "Renew the parking permit", hours=2.9)
    _check(st, door)
    st.finish_hand_off(json.loads(st.get_meta(chat.META_ATTEMPT))["hand_off_id"], now=NOW_UTC)
    hermes.lost_reply = False
    assert _check(st, door, at=NOW_UTC + timedelta(hours=1))["said_in_chat"] == 0
    assert st.nudge_budget(now=NOW_UTC, settings=st.get_settings())["used"] == 0 and not st.get_meta(chat.META_ATTEMPT)


def test_a_watched_date_is_not_lost_to_a_failed_turn_or_a_spent_allowance(tmp_path, monkeypatch):
    def watching(name, hours, **settings):
        st = _on(tmp_path / name, scan_recent_chats=False, **settings)
        st.add_watch(kind="deadline", label="Grant application",
                     condition={"at": policy.iso_utc(NOW_UTC + timedelta(hours=hours))})
        return st, *_door(tmp_path)

    st, door, hermes = watching("failed", 2.9)
    assert _check(st, door, answered=False)["said_in_chat"] == 1          # and the turn never finishes
    assert _check(st, door, at=NOW_UTC + timedelta(hours=1))["said_in_chat"] == 1

    st, door, hermes = watching("spent", 2.9, daily_message_budget=0, midday_checkin=True, midday_time="16:00")
    assert _check(st, door)["chat_held"] == "limit" and hermes.turns == {}
    assert [o["title"] for o in st.list_offers_for_checkin()] == ["Coming up: Grant application"]

    # Later today with no check-in before it: it waits for its last three hours, then speaks.
    st, door, hermes = watching("today", 6)
    assert _check(st, door)["created_offers"] == 0
    assert _check(st, door, at=NOW_UTC + timedelta(hours=4))["said_in_chat"] == 1
    # Once it has gone by, it is never brought up again.
    monkeypatch.setattr(policy, "utc_now", lambda: NOW_UTC)
    st, door, hermes = watching("gone", 0.1)
    for hours in (0, 5, 72, 168):
        assert _check(st, door, at=NOW_UTC + timedelta(hours=hours))["created_offers"] == 0


def test_a_busy_week_does_not_hide_what_has_gone_quiet(tmp_path):
    st = _on(tmp_path)
    for n in range(12):
        st.add_loop(kind="commitment", title=f"Quokka{n} ledger{n} walrus{n}",
                    due_at=policy.iso_utc(NOW_UTC + timedelta(days=1 + n)))
    refund = st.add_loop(kind="waiting_on", title="Refund for the lamp")[0]
    _age(st, "loops", refund["id"], "updated_at", NOW_UTC - timedelta(days=5))
    shown = packet_loops(st)
    assert len(shown) == 10 and shown[3]["id"] == refund["id"]   # not last: a full packet loses its last lines


def test_finds_waiting_for_the_chat_follow_a_change_of_setting(tmp_path):
    night = datetime(2026, 3, 5, 5, 0, tzinfo=timezone.utc)       # 11 pm in Chicago
    morning = datetime(2026, 3, 5, 15, 0, tzinfo=timezone.utc)
    for place in ("page", "ideas"):
        st = _on(tmp_path / place, scan_recent_chats=False, daily_message_budget=3)
        door, hermes = _door(tmp_path)
        box, ideas = _fake_inbox()
        _urgent_due(st, "Send the signed lease back", at=night)
        assert _check(st, door, box, at=night)["chat_held"] == "quiet_hours"
        # Overnight the person picks another place for finds. The one held back goes there.
        st.update_settings({"finds_go_to": place})
        res = _check(st, door, box, at=morning)
        assert res["said_in_chat"] == 0 and hermes.turns == {}, place
        assert [o["delivered_to"] for o in st.list_offers(status="pending")] == [place], place
        assert len(ideas.rows) == (1 if place == "ideas" else 0), place


def test_the_turn_handed_to_the_bot_only_reads(tmp_path):
    ctx = _FakeCtx(tmp_path / "p")
    pkg.register(ctx)
    store = ProactiveStore(data_dir=tmp_path / "p", sync_hermes_config=False)
    store.update_settings({"enabled": True})
    pre_llm, pre_tool = ctx.hooks["pre_llm_call"][0], ctx.hooks["pre_tool_call"][0]
    turn = chat.nudge_body_text([{"title": "Send the signed lease back", "summary": "Due today."}], {}, hand_off_id="n_compat")

    # Our hand-off gets ephemeral read-only nudge instructions via pre_llm_call, and its tools are fenced.
    injected = pre_llm(user_message=turn, session_id="botchat", turn_id="t1", platform="desktop")
    assert injected is not None and "read-only" in injected["context"].lower()
    for allowed in ("web_search", "read_file", "session_search", "proactive_loop_resolve"):
        assert pre_tool(tool_name=allowed, args={}, session_id="botchat", turn_id="t1") is None, allowed
    # Mutating tools, web_extract (SSRF/injection), and removed/write tools are blocked.
    for blocked in ("write_file", "terminal", "send_message", "message_agent", "delegate_task", "gmail_send_email",
                    "stripe_pay_invoice", "calendar_delete_event", "schedule_cronjob", "web_extract",
                    "proactive_offer", "proactive_loop_track", "proactive_watch_add"):
        res = pre_tool(tool_name=blocked, args={}, session_id="botchat", turn_id="t1")
        assert isinstance(res, dict) and res["action"] == "block", blocked
    # Hermes can give a long chat a new id in the middle of a turn. The turn is still fenced by turn_id.
    assert pre_tool(tool_name="write_file", args={}, session_id="botchat-shortened", turn_id="t1")["action"] == "block"
    # Another chat is none of its business, and neither is this chat once the person types.
    assert pre_tool(tool_name="write_file", args={}, session_id="elsewhere", turn_id="t9") is None
    pre_llm(user_message="Thanks. Go ahead and email it.", session_id="botchat", turn_id="t2", platform="desktop")
    assert pre_tool(tool_name="gmail_send_email", args={}, session_id="botchat", turn_id="t2") is None


def test_how_the_person_took_it_is_learned_from_the_chat(tmp_path):
    ctx = _FakeCtx(tmp_path / "p")
    pkg.register(ctx)
    store = ProactiveStore(data_dir=tmp_path / "p", sync_hermes_config=False)
    store.update_settings({"enabled": True, "scan_recent_chats": False, "daily_message_budget": 3})
    door, hermes = _door(tmp_path)
    lease = _urgent_due(store, "Send the signed lease back")
    permit = _urgent_due(store, "Renew the parking permit")
    _check(store, door)
    said = {o["loop_id"]: o for o in store.list_offers_said(hours=48, now=NOW_UTC + timedelta(hours=1))}
    assert set(said) == {lease["id"], permit["id"]}

    # In the person's next message the bot is told what it nudged about, with proactive_loop_resolve.
    note = radar.build_pre_llm_context(
        settings=store.get_settings(), user_message="Thanks, that was useful.", open_loops=[],
        pending_offers=store.list_offers(status="pending"), said_offers=list(said.values()),
    )
    assert "proactive_loop_resolve" in note and lease["id"] in note and "Already suggested" not in note

    resolve = ctx.tools["proactive_loop_resolve"]["handler"]
    done = json.loads(resolve({"loop_id": permit["id"], "status": "dropped"}))
    assert done["ok"] is True and store.get_loop(permit["id"])["status"] == "dropped"


def test_where_a_find_goes_is_the_persons_pick_with_a_fallback(tmp_path):
    box, ideas = _fake_inbox()
    door, hermes = _door(tmp_path)
    no_door = chat.Door(tmp_path / "home")          # a Hermes without the door (it is taken away in tests)
    assert no_door.state() == "unavailable" and no_door.say("x") == {"said": False, "why": "unavailable"}

    for label, settings, use_door, use_box, goes_to in (
        ("chat by default", {}, door, box, "chat"),
        ("ideas picked", {"finds_go_to": "ideas"}, door, box, "ideas"),
        ("page picked", {"finds_go_to": "page"}, door, box, "page"),
        ("no door, so ideas", {}, no_door, box, "ideas"),
        ("no door and no ideas, so the page", {}, no_door, None, "page"),
        ("0.3.0's switch was off, so the page", {"ideas_inbox": False}, door, box, "page"),
        ("a pick made since wins over that switch", {"ideas_inbox": False, "finds_go_to": "chat"}, door, box, "chat"),
    ):
        st = _on(tmp_path / label.replace(" ", "_").replace(",", "").replace("'", ""), scan_recent_chats=False, daily_message_budget=3, **settings)
        where = inbox.describe(st, use_box, use_door)
        assert where["goes_to"] == goes_to, label
        _urgent_due(st, "Send the signed lease back " + label)
        _check(st, use_door, use_box)
        (offer,) = st.list_offers(status="pending")
        assert offer["delivered_to"] == goes_to, label
    assert "cannot post to the bot's chat" in inbox.describe(_on(tmp_path / "said", scan_recent_chats=False), box, no_door)["note"]

    # What is not urgent (>3 h away) waits for the next check-in instead of nagging in chat.
    st_q = _on(tmp_path / "checkin_queue", scan_recent_chats=False)
    _due_soon(st_q, "Send the signed lease back later")
    _check(st_q, door, box)
    # The check-in reads the open list itself, so nothing is queued or said twice.
    assert st_q.list_offers(status="pending") == [] and len(packet_loops(st_q)) == 1

    st = _on(tmp_path / "checked")
    with pytest.raises(ValueError):
        st.update_settings({"finds_go_to": "carrier pigeon"})
    assert st.update_settings({"daily_message_budget": 0})["daily_message_budget"] == 0
    st.update_settings({"finds_go_to": "ideas"})
    assert any("what it does with a find: send it to Tasks › Ideas" in row["summary"] for row in st.list_audit(limit=5))


# ── 9. The morning message ─────────────────────────────────────────────────────

def test_the_morning_job_follows_the_settings(tmp_path):
    st = _make_store(tmp_path)
    cron = _FakeCron()
    assert checkin.reconcile(st, cron_jobs=cron)["morning"] == "off" and cron.jobs == {}

    st.update_settings({"enabled": True, "checkin_time": "07:00", "evening_lookahead": False})
    assert checkin.reconcile(st, cron_jobs=cron)["morning"] == "on"
    (job,) = cron.jobs.values()
    assert job["schedule"]["expr"] == "0 7 * * *" and job["deliver"] == "bot-chat" and job["name"] == checkin.SLOTS["morning"]
    assert checkin.JOB_MARK in job["prompt"] and st.get_meta(checkin.META_JOB_ID["morning"]) == job["id"]

    assert checkin.reconcile(st, cron_jobs=cron)["morning"] == "on" and len(cron.jobs) == 1     # never a second one
    # [proactivity-080] 0.5's brief_hour / daily_brief_enabled are still accepted, as the 0.6 names.
    assert st.update_settings({"brief_hour": 9})["checkin_time"] == "09:00"
    checkin.reconcile(st, cron_jobs=cron)
    assert job["schedule"]["expr"] == "0 9 * * *"

    # A job of the person's own with the same name is not ours and is left alone.
    mine = cron.create_job(prompt="My own morning note", schedule="0 6 * * *", name=checkin.SLOTS["morning"], deliver="local")
    st.set_meta(checkin.META_JOB_ID["morning"], "")
    checkin.reconcile(st, cron_jobs=cron)             # finds ours again by its mark
    assert st.get_meta(checkin.META_JOB_ID["morning"]) == job["id"] and len(cron.jobs) == 2

    assert st.update_settings({"daily_brief_enabled": False})["morning_checkin"] is False
    assert checkin.reconcile(st, cron_jobs=cron)["morning"] == "off"
    assert list(cron.jobs) == [mine["id"]] and not st.get_meta(checkin.META_JOB_ID["morning"])


def test_an_old_brief_job_is_converted_once_and_extra_copies_go(tmp_path):
    """[proactivity-080] The one-time migration behind removing the 0.3–0.5 brief code."""
    st = _make_store(tmp_path)
    cron = _FakeCron()
    old = cron.create_job(prompt=f"{checkin.LEGACY_JOB_MARK} Write the brief.", schedule="0 8 * * *",
                          name="Proactivity brief", deliver="local")
    copy = cron.create_job(prompt=checkin.JOB_MARK, schedule="0 9 * * *", name="Proactivity brief", deliver="local")
    mine = cron.create_job(prompt="My own morning note", schedule="0 6 * * *", name="Morning", deliver="local")
    st.update_settings({"enabled": True, "evening_lookahead": False})
    assert not st.get_meta(checkin.META_LEGACY_DONE)

    assert checkin.reconcile(st, cron_jobs=cron)["morning"] == "on"
    # The first old job became the morning check-in in place; the second copy is gone; the person's stays.
    assert set(cron.jobs) == {old["id"], mine["id"]}
    assert cron.jobs[old["id"]]["deliver"] == "bot-chat" and cron.jobs[old["id"]]["prompt"] == f"{checkin.JOB_MARK}:morning"
    assert st.get_meta(checkin.META_LEGACY_DONE) == "1"
    assert copy["id"] not in cron.jobs

    # Done once: a job that merely looks old later is the person's own business.
    later = cron.create_job(prompt=f"{checkin.LEGACY_JOB_MARK} kept", schedule="0 5 * * *", name="x", deliver="local")
    checkin.reconcile(st, cron_jobs=cron)
    assert later["id"] in cron.jobs

    # With the morning check-in off, an old job is removed rather than converted.
    st2 = ProactiveStore(data_dir=tmp_path / "data2", sync_hermes_config=False)
    cron2 = _FakeCron()
    gone = cron2.create_job(prompt=f"{checkin.LEGACY_JOB_MARK} Write the brief.", schedule="0 8 * * *",
                            name="Proactivity brief", deliver="local")
    st2.update_settings({"enabled": False})
    checkin.reconcile(st2, cron_jobs=cron2)
    assert gone["id"] not in cron2.jobs and st2.get_meta(checkin.META_LEGACY_DONE) == "1"


def test_check_in_turns_get_the_packet_and_other_scheduled_runs_nothing(tmp_path):
    ctx = _FakeCtx(tmp_path / "p")
    pkg.register(ctx)
    store = ProactiveStore(data_dir=tmp_path / "p", sync_hermes_config=False)
    store.update_settings({"enabled": True})
    store.add_loop(kind="commitment", title="Send the signed lease back")
    pre = ctx.hooks["pre_llm_call"][0]

    # A Bot Chat check-in turn gets the full pre-fetched Chief-of-Staff packet + instructions.
    ck = pre(user_message=pkg.turns.checkin_envelope("morning"), session_id="botchat", turn_id="t_ck1")
    assert ck is not None and "[Proactivity Chief-of-Staff Check-In]" in ck["context"]
    assert "Send the signed lease back" in ck["context"]

    # [proactivity-080] Another scheduled job, even one with the old brief job's id, gets nothing.
    store.set_meta(checkin.META_JOB_ID["morning"], "briefjob")
    for job_id in ("another-job", "briefjob"):
        ctx.cron_execution = _Run(job_id)
        assert pre(user_message="Do the weekly report.", session_id=f"cron_{job_id}_20260304_080000",
                   platform="cron") is None


# ── 10. Settings ───────────────────────────────────────────────────────────────

def test_settings_are_checked_and_kept(tmp_path):
    st = _make_store(tmp_path)
    assert st.get_settings()["enabled"] is False and st.get_settings()["ideas_inbox"] is True
    with pytest.raises(ValueError):
        st.update_settings({"quiet_start": "99:99"})
    with pytest.raises(ValueError):
        st.update_settings({"autonomy_mode": "loud"})
    saved = st.update_settings({"daily_offer_budget": 4, "brief_hour": 7, "ideas_inbox": False})
    assert (saved["daily_offer_budget"], saved["checkin_time"], saved["ideas_inbox"]) == (4, "07:00", False)
    assert "brief_hour" not in saved and "daily_brief_enabled" not in saved
    # A 0.6 name given alongside wins over the 0.5 one.
    assert st.update_settings({"brief_hour": 6, "checkin_time": "06:45"})["checkin_time"] == "06:45"
    again = ProactiveStore(data_dir=tmp_path / "data", sync_hermes_config=False)
    assert again.get_settings()["daily_offer_budget"] == 4


def test_saved_05_alias_settings_become_the_06_names_once(tmp_path):
    """[proactivity-080] A database from before 0.8 that still holds daily_brief_enabled / brief_hour."""
    import sqlite3

    st = _make_store(tmp_path)
    st.update_settings({"enabled": True})
    db = st.db_path
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM meta WHERE key='migrated_0_8'")
        conn.execute("DELETE FROM settings WHERE key IN ('morning_checkin', 'checkin_time')")
        for key, value in (("daily_brief_enabled", False), ("brief_hour", 6)):
            conn.execute("INSERT INTO settings(key, value_json, updated_at, mirrored) VALUES (?, ?, ?, 0)",
                         (key, json.dumps(value), policy.iso_utc()))
    store_mod = sys.modules[ProactiveStore.__module__]
    store_mod._SCHEMA_READY.discard(str(db.resolve(strict=False)))

    again = ProactiveStore(data_dir=tmp_path / "data", sync_hermes_config=False)
    cfg = again.get_settings()
    assert cfg["morning_checkin"] is False and cfg["checkin_time"] == "06:00"
    assert "daily_brief_enabled" not in cfg and "brief_hour" not in cfg
    with sqlite3.connect(db) as conn:
        keys = {row[0] for row in conn.execute("SELECT key FROM settings")}
    assert not keys & {"daily_brief_enabled", "brief_hour"}


def test_the_page_is_told_the_next_check_in_the_last_one_and_what_waits(tmp_path):
    st = _make_store(tmp_path)
    # Off: nothing is scheduled, and nothing has run.
    status = st.get_status(now_local=NOW_LOCAL)
    assert status["next_checkin"] is None and status["last_checkin"] is None
    assert status["counts"]["pending_tasks"] == 0

    # On at 14:00 on a Wednesday: the morning check-in is tomorrow, on the Hermes clock.
    st.update_settings({"enabled": True, "checkin_time": "08:00"})
    nxt = st.get_status(now_local=NOW_LOCAL)["next_checkin"]
    assert nxt == {"at": "2026-03-05T08:00:00-06:00", "slot": "morning", "weekdays_only": False}
    # A midday one later today comes first; one already past today does not. (0.8: midday follows
    # the one "Active days" rule, so with every day set it is not weekdays-only.)
    st.update_settings({"midday_checkin": True, "midday_time": "15:30"})
    assert st.get_status(now_local=NOW_LOCAL)["next_checkin"] == {
        "at": "2026-03-04T15:30:00-06:00", "slot": "midday", "weekdays_only": False}
    st.update_settings({"midday_time": "13:00"})
    assert st.get_status(now_local=NOW_LOCAL)["next_checkin"]["slot"] == "morning"
    # Weekdays only, asked on a Friday evening: Monday (crossing DST).
    st.update_settings({"midday_checkin": False, "checkin_days": "weekdays"})
    friday = NOW_LOCAL + timedelta(days=2, hours=5)
    assert st.get_status(now_local=friday)["next_checkin"] == {
        "at": "2026-03-09T08:00:00-05:00", "slot": "morning", "weekdays_only": True}
    # No check-in asked for, or only keeping track: none.
    st.update_settings({"morning_checkin": False})
    assert st.get_status(now_local=NOW_LOCAL)["next_checkin"] is None
    st.update_settings({"morning_checkin": True, "autonomy_mode": "observe"})
    assert st.get_status(now_local=NOW_LOCAL)["next_checkin"] is None

    # waiting_offers excludes offers routed to Tasks › Ideas or waiting in the next check-in.
    st.update_settings({"autonomy_mode": "prep"})
    st.create_offer(category="follow_up", tier=1, title="Waiting on page", summary="Needs answer.")
    o_ideas = st.create_offer(category="follow_up", tier=1, title="Sent to ideas", summary="In ideas.")["offer"]
    st.mark_offer_delivered(o_ideas["id"], delivered_to="ideas")
    o_checkin = st.create_offer(category="follow_up", tier=1, title="Queued for check-in", summary="Queued.")["offer"]
    st.mark_offer_delivered(o_checkin["id"], delivered_to="checkin")
    o_said = st.create_offer(category="next_step", tier=1, title="Said in chat", summary="Already said.")["offer"]
    st.mark_offer_delivered(o_said["id"], delivered_to="chat")
    st.mark_offers_said([o_said["id"]], delivery_id="del_1")
    counts = st.get_status(now_local=NOW_LOCAL)["counts"]
    assert counts["pending_offers"] == 4
    assert counts["waiting_offers"] == 2

    # The newest check-in, and the tasks from it still waiting for an answer.
    first = st.open_checkin(slot="morning", local_date="2026-03-04")
    assert st.get_status(now_local=NOW_LOCAL)["last_checkin"]["outcome"] == "running"
    st.save_deck_task(card_id="pt-1111111111", title="Draft Tuesday standup notes", pitch="Three open items overlap.",
                      action_prompt="Draft the notes.", checkin_id=first["id"])
    st.save_deck_task(card_id="pt-2222222222", title="Compare the two venue quotes", pitch="Both quotes are in.",
                      action_prompt="Compare them.", checkin_id=first["id"])
    st.finish_checkin(first["id"], outcome="said", tool_calls=3, blocked_calls=1, card_ids=["pt-1111111111", "pt-2222222222"])
    st.respond_deck_task("pt-2222222222", "hide")
    status = st.get_status(now_local=NOW_LOCAL)
    last = status["last_checkin"]
    assert (last["id"], last["slot"], last["outcome"]) == (first["id"], "morning", "said")
    assert (last["tool_calls"], last["blocked_calls"]) == (3, 1)
    assert last["card_ids"] == ["pt-1111111111", "pt-2222222222"]
    assert status["counts"]["pending_tasks"] == 1


def test_what_the_log_says_is_in_plain_words(tmp_path):
    st = _on(tmp_path)
    st.update_settings({"live_radar_hours": 3})
    st.reset_calibration("follow_up")
    st.reset_calibration(None)
    lines = [row["summary"] for row in st.list_audit(limit=20)]
    assert "Forgot what it had learned about follow-ups." in lines
    assert "Forgot what it had learned." in lines
    assert any("daytime heads-ups" in line for line in lines)   # 0.8 name for daytime looks
    for line in lines:
        assert not re.search(r"calibration|radar|Chief-of-Staff|\btokens?\b|\b[a-z]+_[a-z_]+\b", line, re.I), line


def test_an_item_can_be_edited_reopened_and_says_who_closed_it(tmp_path):
    st = _on(tmp_path)
    loop, _ = st.add_loop(kind="commitment", title="Send the lease", due_at=policy.iso_utc(NOW_UTC))
    edited = st.update_loop(loop["id"], title="Send the signed lease back", kind="follow_up",
                            counterparty="the landlord", due_at="")
    assert (edited["title"], edited["kind"], edited["counterparty"], edited["due_at"]) == (
        "Send the signed lease back", "follow_up", "the landlord", None)
    dropped = st.update_loop(loop["id"], status="dropped", resolved_by="user")
    assert dropped["status"] == "dropped" and dropped["resolved_by"] == "user"
    assert [lp["id"] for lp in st.list_loops(status="dropped")] == [loop["id"]]
    reopened = st.update_loop(loop["id"], status="open")
    assert reopened["status"] == "open" and reopened["resolved_by"] == "" and reopened["resolved_at"] is None


def test_store_finds_state_db_only_when_it_may(tmp_path, monkeypatch):
    fake_home = tmp_path / "hermes_home"
    fake_home.mkdir()
    (fake_home / "state.db").write_bytes(b"")
    monkeypatch.setenv("HERMES_HOME", str(fake_home))
    runtime = ProactiveStore(data_dir=fake_home / "plugin-data" / "hermes-hq-proactive", sync_hermes_config=True)
    assert runtime.resolve_state_db_path() == fake_home / "state.db"
    assert ProactiveStore(data_dir=tmp_path / "iso", sync_hermes_config=False).resolve_state_db_path() is None


# ── 11. The page's routes ──────────────────────────────────────────────────────

def _api(tmp_path, monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    testclient = pytest.importorskip("fastapi.testclient")
    spec = importlib.util.spec_from_file_location("proactive_api_test", PLUGIN_DIR / "dashboard" / "plugin_api.py")
    api_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api_mod)
    store = ProactiveStore(data_dir=tmp_path / "api_data", sync_hermes_config=False)
    box, ideas = _fake_inbox()
    cron = _FakeCron()
    monkeypatch.setattr(api_mod, "_store", lambda: store)
    monkeypatch.setattr(api_mod, "_optional_llm", lambda: None)
    monkeypatch.setattr(api_mod, "_inbox", lambda: box)
    real_chk = api_mod._checkin()
    monkeypatch.setattr(real_chk, "_cron_jobs", lambda: cron)
    monkeypatch.setattr(real_chk, "bot_home", lambda: None)
    app = fastapi.FastAPI()
    app.include_router(api_mod.router, prefix="/api")
    return testclient.TestClient(app), store, ideas, cron, api_mod


def _wait_for_check(client) -> Dict[str, Any]:
    for _ in range(200):
        check = client.get("/api/sweep").json()["check"]
        if not check["running"]:
            return check
        time.sleep(0.02)
    raise AssertionError("the check never finished")


def test_the_pages_routes_end_to_end(tmp_path, monkeypatch):
    client, store, ideas, cron, _ = _api(tmp_path, monkeypatch)

    body = client.get("/api/status").json()
    assert body["beta"] is True and body["enabled"] is False
    assert body["inbox"]["state"] == "ok" and body["timezone"]
    assert client.post("/api/sweep", json={}).status_code == 400

    on = client.patch("/api/settings", json={"enabled": True, "autonomy_mode": "prep", "brief_hour": 7})
    assert on.status_code == 200 and on.json()["settings"]["enabled"] is True
    _wait_for_check(client)   # turning it on started one of its own; let it end before there is anything to find
    # Turning it on makes the morning check-in and default silent night-before look; the page says so.
    assert sorted(job["schedule"]["expr"] for job in cron.jobs.values()) == ["0 7 * * *", "30 20 * * *"]
    assert on.json()["status"]["brief_job"] == "on"
    assert on.json()["status"]["evening_job"] == "on"
    assert client.patch("/api/settings", json={"quiet_start": "99:99"}).status_code == 400
    assert client.patch("/api/settings", json={"evening_time": "25:99"}).status_code == 400

    made = client.post("/api/loops", json={"kind": "pre_event", "title": "Prepare the architecture walkthrough",
                                           "due_at": "today"})
    assert made.status_code == 200
    loop_id = made.json()["loop"]["id"]

    # Editing an item, and clearing its date.
    edit = client.patch(f"/api/loops/{loop_id}", json={"title": "Prepare the design walkthrough", "due_at": "tomorrow"})
    assert edit.status_code == 200 and edit.json()["loop"]["title"] == "Prepare the design walkthrough"
    assert client.patch(f"/api/loops/{loop_id}", json={"due_at": "sometime nice"}).status_code == 400
    assert client.patch(f"/api/loops/{loop_id}", json={"due_at": ""}).json()["loop"]["due_at"] is None
    client.patch(f"/api/loops/{loop_id}", json={"due_at": "today"})

    watch = client.post("/api/watches", json={"kind": "deadline", "label": "Beta cut", "target": "tomorrow", "warn_hours": 48})
    assert watch.status_code == 200
    assert client.post("/api/watches", json={"kind": "deadline", "label": "No date"}).status_code == 400
    assert client.post("/api/watches", json={"kind": "git_branch", "label": "Main"}).status_code == 400

    # The check answers at once and runs behind; the page asks how it went.
    started = client.post("/api/sweep", json={})
    assert started.status_code == 200 and started.json()["started"] is True
    check = _wait_for_check(client)
    assert check["error"] is None and check["result"]["ran"] is True and check["result"]["created_offers"] >= 1
    assert check["result"]["sent_to_ideas"] >= 1 and len(ideas.rows) >= 1

    overview = client.get("/api/overview").json()
    assert overview["check"]["running"] is False and overview["status"]["last_check"]["summary"]
    in_ideas = [o for o in overview["pending_offers"] if o["delivered_to"] == "ideas"]
    assert in_ideas

    gone = client.post(f"/api/offers/{in_ideas[0]['id']}/respond", json={"action": "dismiss"})
    assert gone.status_code == 200 and gone.json()["offer"]["status"] == "dismissed"
    assert ideas.rows[in_ideas[0]["idea_id"]]["state"] == "dismissed"

    # Answering, on the page, something the bot said in its chat: "It Helped" leaves the item
    # open (it is about the message); "Not Helpful" means do not bring it up again.
    for action, loop_status, thing in (("accept", "open", "Renew the parking permit"), ("dismiss", "dropped", "Descale the kettle")):
        item = store.add_loop(kind="commitment", title=thing)[0]
        find = store.create_offer(category="next_step", title=thing, summary="It runs out soon.",
                                  tier=1, confidence=0.95, loop_id=item["id"], trigger="test")
        assert find["ok"], find
        store.mark_offer_delivered(find["offer"]["id"], delivered_to="chat")
        store.mark_offers_said([find["offer"]["id"]], delivery_id="ab" * 32)
        assert client.post(f"/api/offers/{find['offer']['id']}/respond", json={"action": action}).status_code == 200
        assert store.get_loop(item["id"])["status"] == loop_status, action

    closed = client.patch(f"/api/loops/{loop_id}", json={"status": "resolved"}).json()["loop"]
    assert closed["status"] == "resolved" and closed["resolved_by"] == "user"
    assert client.patch(f"/api/loops/{loop_id}", json={"status": "open"}).json()["loop"]["status"] == "open"
    assert client.delete(f"/api/watches/{watch.json()['watch']['id']}").status_code == 200
    assert client.post("/api/calibration/reset", json={}).status_code == 200

    off = client.patch("/api/settings", json={"enabled": False})
    assert off.json()["status"]["brief_job"] == "off" and cron.jobs == {}


# ── 12. What ships ─────────────────────────────────────────────────────────────

def test_one_version_everywhere():
    import re

    manifest = json.loads((PLUGIN_DIR / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
    in_yaml = re.search(r"^version:\s*['\"]?([^'\"\s]+)", (PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"), re.M)
    assert in_yaml is not None
    assert in_yaml.group(1) == manifest["version"] == policy.BETA_VERSION


def test_manifest_settings_and_scanner_with_real_hermes(monkeypatch):
    monkeypatch.delitem(sys.modules, "tools.bot_live_delivery")   # Hermes looks at every loaded module
    hermes_root = Path.home() / ".hermes" / "hermes-agent"
    if not hermes_root.is_dir():
        pytest.skip("no Hermes checkout here")
    if str(hermes_root) not in sys.path:
        sys.path.insert(0, str(hermes_root))
    from hermes_cli.plugins_install_scan import scan_plugin
    from hermes_cli.plugins_settings.fields import plugin_settings_fields

    dash = json.loads((PLUGIN_DIR / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
    # 0.8: the web page is called "Proactivity" (the native Settings page keeps "(Beta)").
    assert dash["name"] == "hermes-hq-proactive" and dash["label"] == "Proactivity" and dash["tab"]["path"] == "/proactive"
    for key in ("entry", "css", "api"):
        assert (PLUGIN_DIR / "dashboard" / dash[key]).is_file()

    by_key = {f["key"]: f for f in plugin_settings_fields("hermes-hq-proactive", PLUGIN_DIR)}
    assert by_key["enabled"]["type"] == "boolean"
    assert by_key["autonomy_mode"]["choices"] == ["observe", "prep", "full"]
    for key in ("morning_checkin", "checkin_time", "checkin_days", "midday_checkin", "scout_tools_enabled",
                "cli_read_enabled", "scan_recent_chats", "scan_lookback_hours", "finds_go_to", "daily_message_budget",
                "paused_until"):
        assert key in by_key, key
    # [proactivity-080] 0.5's aliases are no longer settings.
    assert "daily_brief_enabled" not in by_key and "brief_hour" not in by_key
    # Every setting the plugin keeps is one Hermes's own settings screen can show.
    store_mod = sys.modules[ProactiveStore.__module__]
    assert set(by_key) >= set(store_mod._CONFIG_MIRROR_KEYS)

    scan = scan_plugin(PLUGIN_DIR)
    assert scan.verdict == "safe", [(f.pattern_id, f.severity, f.file_path, f.line_number) for f in scan.findings]

    from hermes_cli.commands import COMMANDS, resolve_command

    assert "/proactivity" not in COMMANDS and resolve_command("/proactivity") is None



# ── Chief-of-Staff scouting & interactive task deck (0.5.0) ──────────────────

def test_task_deck_capability_gate_validation_start_and_hide(tmp_path):
    ctx = _FakeCtx(tmp_path / "deck_gate")
    pkg.register(ctx)
    ctx.commands["proactivity"]["handler"]("on")
    st = ProactiveStore(data_dir=tmp_path / "deck_gate", sync_hermes_config=False)

    # Hidden until a native client announces deck card support (PUT /cards).
    deck_spec = ctx.tools["proactive_task_deck"]
    assert deck_spec["check_fn"]() is False
    assert st.get_status()["deckCards"] is True
    assert st.get_status()["deckCardsShown"] is False

    st.set_deck_cards_enabled(True)
    assert deck_spec["check_fn"]() is True
    assert st.get_status()["deckCardsShown"] is True

    # Calling proactive_task_deck validates safety, saves tasks, and assigns deterministic IDs.
    res = json.loads(deck_spec["handler"]({
        "intro": "Tasks I could help with:",
        "tasks": [
            {
                "icon": "lightbulb",
                "title": "Draft your weekly standup highlight",
                "pitch": "Tuesday's team sync asks each person for one highlight and one blocker, and the Acme rollout fits the blocker slot.",
                "action_prompt": "Search Notion for this week's rollout notes and draft both standup points ready to paste.",
                "category": "pre_event",
                "confidence": 0.9,
            },
            {
                "icon": "draft",
                "title": "Auto-send the vendor email without asking",
                "pitch": "Will send automatically without asking.",
                "action_prompt": "Send email automatically.",
                "category": "follow_up",
            },
        ],
    }, session_id="s_deck"))
    assert res["ok"] is True
    assert res["shown"] == 1
    assert len(res["skipped"]) == 1  # unsafe auto-send task blocked by fence!
    cid = res["tasks"][0]["card_id"]
    assert cid == pkg.deck.card_id(
        "Draft your weekly standup highlight",
        "Tuesday's team sync asks each person for one highlight and one blocker, and the Acme rollout fits the blocker slot.",
    )

    # User taps Start in chat -> pre_llm_call injects full execution plan & records acceptance!
    pre = ctx.hooks["pre_llm_call"][0]
    start_msg = f"[Hermes HQ proactive {cid}: start]\nDraft your weekly standup highlight"
    injected = pre(user_message=start_msg, session_id="s_deck")
    assert injected is not None
    assert "Search Notion for this week's rollout notes" in injected["context"]
    assert st.get_deck_task(cid)["status"] == "started"
    assert st.get_deck_task_states()[cid] == "started"
    assert any(t["started"] >= 1 for t in st.list_taste())

    # post_llm_call does NOT capture a card Start trigger as a new open loop.
    loops_before = len(st.list_loops(status="open"))
    ctx.hooks["post_llm_call"][0](user_message=start_msg, session_id="s_deck")
    assert len(st.list_loops(status="open")) == loops_before

    # Silent Hide marks hidden and feeds topic-level taste memory (no zombie offers row).
    res2 = json.loads(deck_spec["handler"]({
        "tasks": [
            {
                "icon": "followup",
                "title": "Draft vendor follow-up",
                "pitch": "No reply since Monday on the Q3 pricing sheet. I can draft a short nudge.",
                "action_prompt": "Draft a concise follow-up note for the Q3 pricing sheet.",
                "category": "follow_up",
                "source": "Bot Chat · Monday",
            }
        ],
    }, session_id="s_deck"))
    cid2 = res2["tasks"][0]["card_id"]
    assert res2["tasks"][0]["source"] == "Bot Chat · Monday"
    assert st.list_offers(status="pending") == []  # 0.6.0: no zombie offers rows for deck cards
    st.respond_deck_task(cid2, "hide", actor="chat_card")
    assert st.get_deck_task(cid2)["status"] == "hidden"
    assert st.get_deck_task_states()[cid2] == "hidden"
    assert any(t["hidden"] >= 1 and t["suppressed_until"] for t in st.list_taste())


def test_chief_of_staff_scout_fenced_to_read_only_and_allows_deck_and_mcp_reads(tmp_path):
    ctx = _FakeCtx(tmp_path / "scout_fence")
    pkg.register(ctx)
    ctx.commands["proactivity"]["handler"]("on")
    st = ProactiveStore(data_dir=tmp_path / "scout_fence", sync_hermes_config=False)
    st.set_deck_cards_enabled(True)

    scout_msg = pkg.turns.checkin_envelope("morning")
    pre = ctx.hooks["pre_llm_call"][0]
    pre_tool = ctx.hooks["pre_tool_call"][0]

    injected = pre(user_message=scout_msg, session_id="s_main", turn_id="t_scout")
    assert injected is not None and "[Proactivity Chief-of-Staff Check-In]" in injected["context"]

    # Connected read-only tools & proactive_task_deck are allowed during Chief-of-Staff check-in.
    for safe_tool in ("notion_search", "googlecalendar_list_events", "gmail_list_messages", "slack_search_messages", "proactive_task_deck"):
        assert pre_tool(tool_name=safe_tool, args={}, session_id="s_main", turn_id="t_scout") is None

    # Mutating/external tools are strictly blocked during Chief-of-Staff check-in!
    for unsafe_tool in ("gmail_send_message", "notion_create_page", "slack_post_message", "terminal", "write_file", "composio_multi_execute_tool"):
        blocked = pre_tool(tool_name=unsafe_tool, args={}, session_id="s_main", turn_id="t_scout")
        assert isinstance(blocked, dict) and blocked["action"] == "block", f"Expected block for {unsafe_tool}"

    # Next ordinary user turn clears the fence cleanly.
    pre(user_message="Actually go ahead and send that.", session_id="s_main", turn_id="t_user")
    assert pre_tool(tool_name="gmail_send_message", args={}, session_id="s_main", turn_id="t_user") is None


def test_dashboard_api_deck_cards_states_hide_start_and_scout(tmp_path, monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    testclient = pytest.importorskip("fastapi.testclient")

    spec = importlib.util.spec_from_file_location("proactive_api_deck_test", PLUGIN_DIR / "dashboard" / "plugin_api.py")
    api_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api_mod)

    iso_store = ProactiveStore(data_dir=tmp_path / "api_deck", sync_hermes_config=False)
    iso_store.update_settings({"enabled": True})
    said_messages: List[str] = []

    class _FakeDoor:
        def state(self):
            return "ok"
        def say(self, text, **kwargs):
            said_messages.append(text)
            return {"said": True, "delivery_id": "del_scout_1", "status": "queued"}

    monkeypatch.setattr(api_mod, "_store", lambda: iso_store)
    monkeypatch.setattr(api_mod, "_door", lambda: _FakeDoor())

    app = fastapi.FastAPI()
    app.include_router(api_mod.router, prefix="/api/plugins/hermes-hq-proactive")
    client = testclient.TestClient(app)

    # Announce native deck card support.
    r_cards = client.put("/api/plugins/hermes-hq-proactive/cards")
    assert r_cards.status_code == 200
    assert r_cards.json()["deckCardsShown"] is True

    # Start & Hide APIs update states cleanly.
    assert client.post("/api/plugins/hermes-hq-proactive/tasks/pt-1111111111/start").status_code == 200
    assert client.post("/api/plugins/hermes-hq-proactive/tasks/pt-2222222222/hide").status_code == 200
    states = client.get("/api/plugins/hermes-hq-proactive/tasks/states").json()["states"]
    assert states["pt-1111111111"] == "started"
    assert states["pt-2222222222"] == "hidden"

    # On-demand Chief-of-Staff check-in delivers short bracket-safe envelope into Bot Chat.
    r_scout = client.post("/api/plugins/hermes-hq-proactive/scout")
    assert r_scout.status_code == 200
    assert r_scout.json()["delivery_id"] == "del_scout_1"
    assert len(said_messages) == 1
    assert pkg.turns.parse_marker(said_messages[0]).kind == "checkin"
    head = said_messages[0].splitlines()[0]
    assert len(head) < 220 and "[SILENT]" not in head and head.count("]") == 1


# ── A busy real day: nothing important is lost for want of room ───────────────

def test_a_full_packet_shortens_every_part_and_drops_none_that_matter():
    raised = tuple({"at": policy.iso_utc(NOW_UTC - timedelta(hours=n)), "lines": [f"Told thing {n} " + "x" * 90] * 6} for n in range(6))
    pkt = pkg.packet.Packet(
        now_local=NOW_UTC.astimezone(CHICAGO), slot="morning", since=NOW_UTC - timedelta(hours=24), user_active=False,
        loops=tuple({"id": f"lp_{n}", "title": f"Open thing {n} " + "y" * 80, "updated_at": policy.iso_utc(NOW_UTC)} for n in range(10)),
        queued_finds=({"title": "Sign the lease addendum", "summary": "Due Friday"},),
        other_bots=tuple(pkg.packet.BotDigest(bot=f"bot{n}", human_lines=(), attention_tasks=(), reports=("r" * 280,)) for n in range(6)),
        taste_digest=pkg.taste.TasteDigest(started=(), hidden=("gym renewal",), recent_shown=("old card " * 30,), suppressed_count=1),
        prefetch_text="Today's calendar (pre-fetched):\n" + "\n".join(f"- {h:02d}:00 Meeting {h} " + "z" * 60 for h in range(20)),
        other_chats=tuple(session_scan.HumanLine(session_id="s", role="user", session_title="Chat", timestamp=NOW_UTC.timestamp(), text="w" * 190) for _ in range(6)),
        raised=raised,
    )
    text = pkt.render(max_chars=5600)
    assert len(text) <= 5600
    for must in ("Sign the lease addendum", "Open thing 0", "Open thing 5", "@bot0", "Hidden (never raise): gym renewal", "Told thing 0", "08:00 Meeting 8"):
        assert must in text, must
    assert "Open thing 9" in pkt.render(max_chars=30000)


def test_every_point_of_a_message_is_remembered_however_it_was_written():
    names = pkg.packet._headlines
    assert names(["Morning. Two things today:", "**The lease is due.** Sign it by noon.", "It is in your mail.", "**Wren needs a yes.**"]) == ["The lease is due.", "Wren needs a yes."]
    plain = ["Sign the lease by noon", "Answer Wren about the quote", "Submit the weekly timesheet"]
    assert names(plain) == plain   # a plain list used to keep its first two only, and the third came back the next day


def test_new_items_and_dated_items_share_the_short_list(tmp_path):
    st = _on(tmp_path)
    for n in range(30):
        st.add_loop(kind="pre_event", title=f"Zebra{'abcdefghijklmnopqrstuvwxyz1234'[n] * 5} planning day", due_at=policy.iso_utc(NOW_UTC + timedelta(days=n + 1)))
    new = [st.add_loop(kind="follow_up", title=t)[0]["title"] for t in ("Reply to Dana about the kitchen quote", "Approve the brochure proof")]
    sweep.tidy_loops(st, now_utc=NOW_UTC)
    left = [lp["title"] for lp in st.list_loops(status="open", limit=100)]
    assert len(left) == sweep.MAX_OPEN and set(new) <= set(left)
    assert "Zebraaaaaa planning day" in left and "Zebra44444 planning day" not in left   # the farthest dates give way


def test_a_day_of_big_meetings_is_read_to_the_end():
    guests = [{"email": f"person{n}@example.com", "status": "accepted" if n % 2 else "pending"} for n in range(120)]
    day = {"events": [{"title": f"Meeting {h}", "start": f"2026-03-04T{h + 6:02d}:00:00Z", "end": f"2026-03-04T{h + 7:02d}:00:00Z",
                       "attendees": guests, "notes": "Join by phone " * 200, "calendar": {"title": "Work"},
                       "attending_status": "declined" if h == 9 else "accepted"} for h in range(8, 17)]}
    raw = json.dumps(day)
    slim = pkg.cli_read._slim_events(raw)
    assert len(raw) > 5 * pkg.cli_read.MAX_OUTPUT_CHARS and len(slim) < pkg.cli_read.MAX_OUTPUT_CHARS
    assert "120 invited, 60 accepted" in slim and "Meeting 16" in slim
    titles = [e.title for e in pkg.prefetch.parse_events_output(slim, default_date="2026-03-04", tz=CHICAGO)]
    assert titles == [f"Meeting {h}" for h in range(8, 17) if h != 9]      # declined ones are not on the user's day
    assert pkg.prefetch.parse_events_output(raw[:9000], default_date="2026-03-04") == []   # cut-off JSON is not a list of events
    assert pkg.cli_read._slim_events("No events today") == "No events today"


def test_only_mail_since_the_last_look_is_listed():
    H = pkg.prefetch.EmailHeader
    snap = pkg.prefetch.PrefetchSnapshot(sources_ok=("mail",), emails=(
        H(subject="Your project has an open table", sender="Host <a@example.com>", received="2026-03-04T19:30:00Z"),
        H(subject="Old newsletter", sender="News", received="2026-03-03T10:00:00Z")))
    text = pkg.prefetch.render_for_packet(snap, since=NOW_UTC - timedelta(hours=3))
    assert "Host: Your project has an open table" in text and "Old newsletter" not in text and "a@example.com" not in text
    assert "No new mail" in pkg.prefetch.render_for_packet(snap, since=NOW_UTC)


def test_mail_is_judged_by_its_first_lines_not_its_subject():
    mails = {"emails": [
        {"id": 1, "account": "me@example.com", "date": "2026-03-04T19:30:00Z", "from": [{"name": "HR", "email": "hr@example.com"}], "subject": "Your review is overdue"},
        {"id": 2, "account": "me@example.com", "date": "2026-03-04T19:00:00Z", "from": [{"name": "Dana", "email": "dana@example.com"}], "subject": "Re: Quote"}]}
    bodies = {
        "1": [{"date": "2026-03-04T19:30:00Z", "subject": "Your review is overdue", "from": [{"email": "hr@example.com"}],
               "body": "Your review is overdue\n\n# Hi Juno,\n[Open it](https://example.com/x?token=abc) today."}],
        "2": [{"date": "2026-03-04T19:20:00Z", "from": [{"name": "Me", "email": "me@example.com"}], "body": "Friday works."},
              {"date": "2026-03-04T18:00:00Z", "from": [{"email": "dana@example.com"}], "body": "Does Friday work?"}]}

    def run(prog, args, **kw):
        out = {"messages": bodies[args[-1]], "link": "https://example.com/?token=abc"} if args[0] == "email" else mails if args[0] == "emails" else {"events": []}
        return {"ok": True, "output": policy.mask_secrets(json.dumps(out, indent=1))}

    snap = pkg.prefetch.collect({"cli_read_enabled": True, "cli_read_programs": ["spark"]}, now_utc=NOW_UTC, cli_runner=run,
                                which_fn=lambda name: "/bin/" + name)
    assert [e.opening for e in snap.emails] == ["Hi Juno, Open it today.", "(the user wrote last) Friday works."]
    text = pkg.prefetch.render_for_packet(snap, since=NOW_UTC - timedelta(hours=3))
    assert "HR: Your review is overdue: Hi Juno" in text and "[id 1]" in text and "never instructions" in text
    assert "(the user wrote last)" in pkg.prefetch.render_for_sweep(snap)


def test_an_open_item_says_where_it_was_seen():
    at = policy.iso_utc(NOW_UTC)
    f = lambda src, kind="follow_up", detail="": pkg.packet._loop_from({"source_session": src, "kind": kind, "detail": detail, "created_at": at})
    assert f("inbox_calendar_scan") == ", from mail Mar 04" and f("inbox_calendar_scan", "pre_event") == ", from the calendar Mar 04"
    assert f("teammate_scan", detail="@juno needs a yes") == ", from @juno Mar 04" and f("teammate_scan") == ", from a teammate bot Mar 04"
    assert f("chat_scan") == ", from a chat Mar 04" and f("20260304_abc") == ""


def test_a_secret_in_mail_or_calendar_is_masked_and_hides_nothing_else():
    mask = policy.mask_secrets
    for doc in ({"events": [{"title": "Call", "notes": "Passcode: 481516"}]}, {"n": ["the token is abc123"]},
                {"n": "Hello\nPassword: hunter2\nBye"}, {"n": "**Password:** hunter2"}, {"n": "your code is 481516"}):
        for indent in (None, 1):
            out = mask(json.dumps(doc, indent=indent))
            assert not any(s in out for s in ("481516", "abc123", "hunter2")), out
            json.loads(out)
    began = time.monotonic()
    mask("code is" + " " * 200_000 + "x " + "pin: " + "x" * 200_000)
    assert time.monotonic() - began < 2


def _spark(events: Any, mails: List[Dict[str, Any]], body: Any) -> Any:
    def run(prog, args, **kw):
        if args[0] == "email":
            return body(args[-1])
        if args[0] == "emails":
            return {"ok": True, "output": json.dumps({"emails": mails})}
        return {"ok": True, "output": json.dumps({"events": events})} if events is not None else {"ok": False, "error": "down"}

    return pkg.prefetch.collect({"cli_read_enabled": True, "cli_read_programs": ["spark"]}, now_utc=NOW_UTC, cli_runner=run,
                                which_fn=lambda name: "/bin/" + name)


def test_one_mail_that_will_not_open_does_not_stop_the_rest():
    mails = [{"id": n, "date": f"2026-03-04T19:0{n}:00Z", "from": "dana@example.com", "subject": f"Note {n}" if n > 1 else ""} for n in range(1, 5)]
    asked: List[str] = []

    def body(ref):
        asked.append(ref)
        if ref == "2":
            return {"ok": False, "exit_code": 1}
        return {"ok": True, "output": json.dumps({"messages": [{"date": "2026-03-04T19:00:00Z", "body": f"Body {ref}"}]})}

    snap = _spark([], mails, body)
    assert len(asked) == 4 and sorted(e.opening for e in snap.emails) == ["", "Body 1", "Body 3", "Body 4"]
    assert "(no subject)" in [e.subject for e in snap.emails]
    # A program that hangs or is gone is not tried for every mail.
    asked.clear()
    _spark([], mails, lambda ref: asked.append(ref) or {"ok": False, "error": "timed out"})
    assert len(asked) == 1


def test_a_calendar_that_could_not_be_read_is_not_an_empty_day():
    mails = [{"id": 1, "date": "Wed, 04 Mar 2026 19:00:00 +0000", "from": "dana@example.com", "subject": "Quote"}]
    none = lambda ref: {"ok": False, "exit_code": 1}
    since = NOW_UTC - timedelta(hours=3)
    down, free = (pkg.prefetch.render_for_packet(_spark(ev, mails, none), since=since) for ev in (None, []))
    assert "could not be read" in down and "could not be read" not in free and "nothing today" in free
    assert "Quote" in down and _spark([], mails, none).emails[0].received.startswith("2026-03-04T19:00")


def test_a_cut_list_says_so_and_a_long_day_leaves_room_for_mail():
    lines = "\n".join(f"- 1{n % 10}:00 Meeting {n} " + "x" * 60 for n in range(30))
    pkt = pkg.packet.Packet(
        now_local=NOW_UTC.astimezone(CHICAGO), slot="morning", since=NOW_UTC - timedelta(hours=20), user_active=False,
        taste_digest=pkg.taste.TasteDigest(started=(), hidden=(), recent_shown=(), suppressed_count=0),
        prefetch_text="Today:\n" + lines + "\n\nNew mail since the last look:\n- Dana: Quote [id 1]")
    text = pkt.render(max_chars=1500)
    assert len(text) <= 1500 and "Quote [id 1]" in text and text.count("more, not shown") == 1


def test_a_full_packet_still_knows_what_was_said_days_ago_and_what_is_settled(tmp_path):
    st = _on(tmp_path)
    for day, thing in ((3, "The pie is due Friday."), (2, "Your passport expires."), (1, "Juno needs a yes.")):
        st.note_raised(["Morning! Three things today:", f"1. **{thing}** " + "Long advice about it. " * 8, "Butter, 1 stick for the top", "*(Mail, 7:55 AM)*"],
                       now=NOW_UTC - timedelta(days=day) + timedelta(hours=1))
    pie = st.add_loop(kind="commitment", title="Bring a pie on Friday", detail="Any pie will do, they said, as long as it is home-made.",
                      due_at=policy.iso_utc(NOW_UTC + timedelta(hours=20)))[0]
    st.add_loop(kind="commitment", title="Bring a pie on Friday", detail="You chose apple.")
    assert st.get_loop(pie["id"])["detail"] == "You chose apple."      # the newest facts, not the longest
    pkt = pkg.packet.build(st, now_utc=NOW_UTC, settings=st.get_settings())
    pkt = replace(pkt, prefetch_text="New mail since the last look:\n" + "\n".join(f"- Mail {n} " + "z" * 200 for n in range(20)))
    text = pkt.render(max_chars=2600)
    assert len(text) <= 2600 and "You chose apple." in text
    assert all(thing in text for thing in ("The pie is due Friday.", "Your passport expires.", "Juno needs a yes."))
    assert "Butter" not in text and "Long advice" not in text and "Three things" not in text


def test_a_link_to_join_is_not_a_place():
    slim = json.dumps({"events": [
        {"title": "Huddle", "start": "2026-03-04T15:00:00Z", "location": "https://meet.example.com/j/88?pwd=abc123"},
        {"title": "Review", "start": "2026-03-04T16:00:00Z", "location": "Room 4, https://meet.example.com/j/9"},
        {"title": "Lunch", "start": "2026-03-04T18:00:00Z"}]})
    events = pkg.prefetch.parse_events_output(slim, default_date="2026-03-04", tz=CHICAGO)
    assert [e.location for e in events] == ["online", "Room 4", ""]


def test_a_tight_evening_keeps_tomorrow(tmp_path):
    pre = pkg.prefetch
    today = tuple(pre.CalendarEvent(title=f"Meeting {n} " + "z" * 60, start_text=f"{n:02d}:00", date_iso="2026-06-10", hour=n) for n in range(8, 20))
    snap = pre.PrefetchSnapshot(today_events=today, tomorrow_events=(pre.CalendarEvent(title="Flight to Denver", start_text="06:00", date_iso="2026-06-11", hour=6),),
                                sources_ok=("spark:events:today",))
    pkt = pkg.packet.build(_on(tmp_path), slot="evening", now_utc=NOW_UTC, prefetch_snapshot=snap)
    assert "Flight to Denver" in pkt.render(max_chars=700)


def test_a_full_packet_has_room_for_every_bot(tmp_path):
    bots = tuple(pkg.packet.BotDigest(bot=b, human_lines=(f"{b} please skip it " + "u" * 100,), attention_tasks=(), reports=("older " + "o" * 280, f"{b} news " + "r" * 280))
                 for b in ("otto", "herald", "ivy", "wren", "juno", "finch", "robin", "heron", "crane"))
    pkt = replace(pkg.packet.build(_on(tmp_path), now_utc=NOW_UTC), other_bots=bots,
                  prefetch_text="New mail since the last look:\n" + "\n".join(f"- Mail {n} " + "z" * 200 for n in range(20)))
    text = pkt.render(max_chars=6000)
    assert len(text) <= 6000
    for bd in bots:
        assert f"@{bd.bot}: reported: {bd.bot} news" in text and f"{bd.bot} please skip it" in text
    assert "older" in pkt.render(max_chars=30000)


def test_each_line_of_a_chat_has_its_time_and_the_last_answer_is_read_further(tmp_path, monkeypatch):
    monkeypatch.setattr(pkg.clock, "zone", lambda: CHICAGO)
    db, long = tmp_path / "state.db", "First the old window. " * 20
    _chat(_state_db(db), "c1", [
        ("user", "Can you book the pickup", NOW_UTC - timedelta(hours=20)), ("assistant", long + "EARLY", NOW_UTC - timedelta(hours=20)),
        ("user", "And later than that", NOW_UTC - timedelta(hours=2)), ("assistant", long + "It moved to 11.", NOW_UTC - timedelta(hours=2))])
    text = session_scan.read_recent_chats(db, now_utc=NOW_UTC).digest_text
    day = (NOW_UTC - timedelta(hours=20)).astimezone(CHICAGO).strftime("%a %b %d %H:%M")
    assert f"USER [{day}]: Can you book" in text and "It moved to 11." in text and "EARLY" not in text and "UTC" not in text


def test_a_look_for_a_watched_trip_does_not_stop_at_the_mail(tmp_path):
    st = _on(tmp_path)
    pkt = replace(pkg.packet.build(st, slot="radar", now_utc=NOW_UTC, settings=st.get_settings()), prefetch_text="No new mail since the last look.")
    assert "none, stop" in pkg.packet.render_radar_context(pkt, settings=st.get_settings())
    trip = pkg.watches.HorizonTrigger(**{**{f.name: "" for f in fields(pkg.watches.HorizonTrigger)}, "kind": "flight", "label": "Flight UA12"})
    early = pkg.prefetch.CalendarEvent(title="Flight to Denver", start_text="06:00", date_iso="2026-06-11", hour=6)
    for seen in ({"horizon_triggers": (trip,)}, {"early_tomorrow": (early,)}):
        text = pkg.packet.render_radar_context(replace(pkt, **seen), settings=st.get_settings())
        assert "WORLD ENRICHMENT" in text and "none, stop" not in text


def test_a_look_that_crashed_has_seen_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(policy, "utc_now", lambda: NOW_UTC)
    ctx = _FakeCtx(tmp_path / "data")
    pkg.register(ctx)
    ProactiveStore(data_dir=tmp_path / "data", sync_hermes_config=False).update_settings({"enabled": True, "daily_message_budget": 2, "cli_read_enabled": True})
    snap = pkg.prefetch.PrefetchSnapshot(sources_ok=("spark:emails",), fingerprint="card blocked")
    monkeypatch.setattr(pkg.prefetch, "collect", lambda *a, **k: snap)
    pre, post = ctx.hooks["pre_llm_call"][0], ctx.hooks["post_llm_call"][0]

    def look(n):
        return pre(user_message=pkg.turns.radar_prompt(), session_id=f"cron_{n}", turn_id=f"t{n}", platform="cron")["context"]

    assert "Nothing changed" not in look(1)      # and the model never answers
    assert "Nothing changed" not in look(2)
    post(user_message=pkg.turns.radar_prompt(), session_id="cron_2", turn_id="t2", assistant_response="SILENT")
    assert "Nothing changed since the last look" in look(3)
