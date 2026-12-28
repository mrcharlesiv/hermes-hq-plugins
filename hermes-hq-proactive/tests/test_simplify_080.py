"""0.8.0 "simplify" server behaviour: night-before heads-up, today's nudge allowance, pause, the
Proactivity page, "not this", Undo, and the plain-words status the app reads.

All fixtures use made-up stand-ins only (demo bots, example.com, invented items).
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import types
import unittest.mock as mock
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

import pytest
import test_stress_060 as base

pkg = base.pkg
ProactiveStore = base.ProactiveStore
policy = base.policy
turns = base.turns
taste = base.taste
deck = base.deck
chat = base.chat
checkin = base.checkin
clock = pkg.clock
sweep = pkg.sweep
store_mod = pkg.store

CHICAGO = ZoneInfo("America/Chicago")
DAY_UTC = datetime(2026, 6, 10, 15, 0, tzinfo=timezone.utc)        # Wed 10:00 AM Chicago
EVENING_UTC = datetime(2026, 6, 11, 1, 30, tzinfo=timezone.utc)    # Wed 8:30 PM Chicago
PLUGIN_DIR = base.PLUGIN_DIR


@pytest.fixture(autouse=True)
def _chicago_clock(monkeypatch):
    """Every test runs on a fixed Hermes clock (America/Chicago), never the machine's."""
    monkeypatch.setattr(clock, "zone", lambda: CHICAGO)
    monkeypatch.setattr(clock, "zone_name", lambda: "America/Chicago")


def _store(tmp_path: Path, name: str = "data", **settings: Any) -> ProactiveStore:
    st = ProactiveStore(data_dir=tmp_path / name, sync_hermes_config=False)
    st.update_settings({"enabled": True, **settings})
    return st


def _said_nudge(st: ProactiveStore, at: datetime, delivery_id: str = "del_nudge_1") -> None:
    """One extra nudge the bot already wrote in its chat at *at*."""
    with sqlite3.connect(str(st.db_path)) as conn:
        conn.execute(
            "INSERT INTO offers(id, category, tier, title, summary, fingerprint, created_at, status, delivered_to, "
            "said_at, chat_delivery_id) VALUES (?, 'follow_up', 2, 'Reply to the venue', 'They asked twice.', ?, ?, "
            "'pending', 'chat', ?, ?)",
            (f"of_{delivery_id}", f"fp_{delivery_id}", policy.iso_utc(at), policy.iso_utc(at), delivery_id),
        )
    st.clear_settings_cache()


def _api(tmp_path: Path, st: ProactiveStore, monkeypatch, door: Any = None):
    fastapi = pytest.importorskip("fastapi")
    testclient = pytest.importorskip("fastapi.testclient")
    spec = importlib.util.spec_from_file_location(f"proactive_api_080_{tmp_path.name}", PLUGIN_DIR / "dashboard" / "plugin_api.py")
    api_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api_mod)
    monkeypatch.setattr(api_mod, "_store", lambda: st)
    if door is not None:
        monkeypatch.setattr(api_mod, "_door", lambda: door)
    app = fastapi.FastAPI()
    app.include_router(api_mod.router, prefix="/p")
    return api_mod, testclient.TestClient(app)


class _Cron:
    """A schedule that keeps the fields check-in jobs use."""

    def __init__(self):
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.n = 0

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def list_jobs(self, include_disabled=False):
        return list(self.jobs.values())

    def create_job(self, **fields):
        self.n += 1
        job = dict(fields, id=f"job{self.n}", schedule={"expr": fields["schedule"]}, enabled=True)
        self.jobs[job["id"]] = job
        return job

    def update_job(self, job_id, updates):
        job = self.jobs[job_id]
        for key, value in updates.items():
            job[key] = {"expr": value} if key == "schedule" else value
        return job

    def remove_job(self, job_id):
        return self.jobs.pop(job_id, None) is not None


# ── 1. Night-before heads-up: its own allowance, and no model turn on a quiet night ──────────────

def test_night_before_heads_up_has_its_own_allowance_and_skips_quiet_nights(tmp_path):
    ctx = base._FakeCtx(tmp_path / "ev")
    pkg.register(ctx)
    st = _store(tmp_path, "ev", daily_message_budget=1)
    _said_nudge(st, EVENING_UTC - timedelta(hours=6))   # today's one extra nudge is already used
    pre_llm = ctx.hooks["pre_llm_call"][0]
    pre_tool = ctx.hooks["pre_tool_call"][0]
    post_llm = ctx.hooks["post_llm_call"][0]
    alert_fn = ctx.tools["proactive_radar_alert"]["handler"]
    sent: List[str] = []

    def _say(self, text, **kw):
        sent.append(text)
        return {"said": True, "delivery_id": f"del_ev_{len(sent)}"}

    with mock.patch.object(policy, "utc_now", lambda: EVENING_UTC), mock.patch.object(chat.Door, "say", _say):
        assert st.nudge_budget(now=EVENING_UTC)["used_up"] is True
        # No pre-fetch (the read-only CLI is off) and nothing local early tomorrow: skipped, read nothing.
        quiet = pre_llm(user_message=turns.evening_prompt(), session_id="cron_ev_1", turn_id="t1", platform="cron")
        assert "Nothing early tomorrow" in quiet["context"]
        assert pre_tool(tool_name="web_search", args={}, session_id="cron_ev_1", turn_id="t1")["action"] == "block"
        post_llm(user_message=turns.evening_prompt(), session_id="cron_ev_1", turn_id="t1", assistant_response="SILENT")

        # Something early tomorrow: it runs, even though today's extra nudges are used up.
        st.add_loop(kind="pre_event", title="Leave for the 7 AM train", due_at="2026-06-11T07:00:00-05:00")
        ctx_ev = pre_llm(user_message=turns.evening_prompt(), session_id="cron_ev_2", turn_id="t2", platform="cron")
        assert "Night-Before Horizon Lookahead" in ctx_ev["context"] and "Skipped" not in ctx_ev["context"]
        broke = {"title": "New leads stopped reaching the list", "summary": "It was switched off after three errors.",
                 "source": "Mail · 5:24 PM", "when": policy.iso_utc(EVENING_UTC - timedelta(hours=2))}
        late = json.loads(alert_fn(broke, session_id="cron_ev_2"))   # when it broke is not a deadline: say so, do not drop it
        assert late["alerted"] is False and "without `when`" in late["error"] and not sent
        soon = json.loads(alert_fn({**broke, "when": policy.iso_utc(EVENING_UTC + timedelta(minutes=5))}, session_id="cron_ev_2"))
        assert soon["alerted"] is False and "no time left" in soon["error"]
        # Something on the task list is known; that it changed is not. With the user typing, the next hourly check says it.
        trip = types.SimpleNamespace(title="Flight to Denver", status="ready")
        until = EVENING_UTC + timedelta(hours=12)
        flight = {"summary": "The airline has not rebooked it yet.", "source": "Mail · 8:10 PM", "when": policy.iso_utc(until)}
        with mock.patch.object(pkg.tasks_link, "open_tasks", lambda *a, **k: [trip]), \
             mock.patch.object(chat.Door, "say", lambda self, text, **kw: {"said": False, "why": "busy"}):
            known = json.loads(alert_fn({**flight, "title": "Flight to Denver"}, session_id="cron_ev_2"))
            assert "task list" in known["error"]
            news = json.loads(alert_fn({**flight, "title": "Flight to Denver cancelled"}, session_id="cron_ev_2"))
        assert news["why"] == "busy" and st.get_offer(news["offer_id"])["delivered_to"] == "chat"
        assert policy.parse_iso(st.get_offer(news["offer_id"])["expires_at"]) == until - timedelta(minutes=policy.LEAD_MINUTES)
        res = json.loads(alert_fn({
            "title": "Early train: leave 20 minutes sooner",
            "summary": "Heavy rain is forecast at 6 AM along the station road, so plan extra time.",
            "source": "Calendar + Weather · Tomorrow 7:00 AM",
            "mode": "situational",
            "topic": "early train weather",
        }, session_id="cron_ev_2"))
        assert res["ok"] is True and res["alerted"] is True and len(sent) == 1
        post_llm(user_message=turns.evening_prompt(), session_id="cron_ev_2", turn_id="t2", assistant_response="ALERTED")

        hour_on = EVENING_UTC + timedelta(hours=1, minutes=5)
        quiet_from = policy.is_quiet_hours(hour_on.astimezone(CHICAGO), "22:00", "08:00")
        said = chat.say_waiting(st, chat.Door(tmp_path), quiet=quiet_from, now_utc=hour_on)
        assert said["said"] == 1 and "Flight to Denver cancelled" in sent[-1]

        # The heads-up never counts against the extra nudges, and it is one an evening.
        assert st.nudge_budget(now=EVENING_UTC)["used"] == 1
        again = pre_llm(user_message=turns.evening_prompt(), session_id="cron_ev_3", turn_id="t3", platform="cron")
        assert "Tonight's heads-up was already sent" in again["context"]


def test_evening_gate_script_runs_no_model_on_a_quiet_night(tmp_path):
    st = _store(tmp_path, "gate")
    home = tmp_path / "home"
    gate = checkin.gate_path(st, "evening")
    script = checkin.install_script(home, slot="evening", gate=gate)
    assert script is not None and script.name == checkin.EVENING_SCRIPT_NAME

    def _run() -> str:
        return subprocess.run(["bash", str(script)], capture_output=True, text=True, check=True, timeout=5).stdout.strip()

    assert _run() == "Night-before heads-up"   # no gate yet: the run goes ahead
    now = datetime.now(timezone.utc)
    lines = checkin.refresh_gates(st, now_utc=now, early_tomorrow=lambda run: False)
    assert lines["evening"].startswith("skip ")
    # A "nothing early" answer is trusted for two hours at most.
    assert int(lines["evening"].split()[1]) <= int((now + checkin.EVENING_GATE_FRESH).timestamp())
    assert _run() == ""                         # Hermes skips the model turn on empty output
    assert checkin.refresh_gates(st, now_utc=now, early_tomorrow=lambda run: True)["evening"] == "wake 0"
    assert _run() == "Night-before heads-up"
    # Not knowing (no answer given) or a pre-fetch to read always lets it run.
    assert checkin.refresh_gates(st, now_utc=now)["evening"] == "wake 0"
    st.update_settings({"cli_read_enabled": True})
    assert checkin.refresh_gates(st, now_utc=now, early_tomorrow=lambda run: False)["evening"] == "wake 0"


def test_quiet_hours_clash_and_schedule_trouble_include_the_night_before_heads_up(tmp_path):
    st = _store(tmp_path, "clash", quiet_start="20:00", quiet_end="07:00")
    status = st.get_status(now_local=DAY_UTC.astimezone(CHICAGO))
    assert {"slot": "evening", "at": "20:30", "quiet_end": "07:00"} in status["quiet_clash"]
    assert all(c["slot"] != "morning" for c in status["quiet_clash"])
    # Inside quiet hours the gate skips it, whatever tomorrow holds.
    assert checkin.evening_skip_until(st.get_settings(), now_utc=DAY_UTC, early_tomorrow=lambda run: True) is not None

    assert st.get_status()["schedule_trouble"] is None
    st.set_meta("evening_job_state", "degraded")
    assert st.get_status()["schedule_trouble"] == {
        "job": "evening", "kind": "refused", "message": "Hermes refused the night-before timer."}
    st.set_meta("brief_job_state", "unavailable")
    assert st.get_status()["schedule_trouble"] == {
        "job": "morning", "kind": "unsupported", "message": "This Hermes can't run scheduled jobs."}


# ── 2. Extra nudges: reset at local midnight; held looks say so in History ───────────────────────

def test_extra_nudges_reset_at_local_midnight_and_held_looks_write_history(tmp_path):
    st = _store(tmp_path, "nudge", daily_message_budget=1, live_radar_hours=3)
    late = datetime(2026, 6, 11, 4, 0, tzinfo=timezone.utc)          # Wed 11:00 PM Chicago
    _said_nudge(st, late)
    nb = st.nudge_budget(now=late + timedelta(minutes=30))
    assert nb["used"] == 1 and nb["used_up"] is True
    assert nb["paused_until"] == nb["reset_at"] == "2026-06-11T00:00:00-05:00"
    # A rolling 24 hours would still count it; local midnight does not.
    after_midnight = datetime(2026, 6, 11, 5, 30, tzinfo=timezone.utc)   # Thu 12:30 AM Chicago
    assert st.nudge_budget(now=after_midnight)["used"] == 0

    with mock.patch.object(policy, "utc_now", lambda: late + timedelta(minutes=30)):
        status = st.get_status(now_local=(late + timedelta(minutes=30)).astimezone(CHICAGO))
    b = status["budgets"]
    assert b["messages_used_today"] == b["messages_used_24h"] == 1
    assert b["messages_limit_today"] == b["messages_limit_24h"] == 1
    assert b["messages_reset_at"] == "2026-06-11T00:00:00-05:00"
    assert status["nudges_paused_until"] == "2026-06-11T00:00:00-05:00"

    # A daytime heads-up while the allowance is used up is held, and History says so.
    ctx = base._FakeCtx(tmp_path / "nudge")
    pkg.register(ctx)
    noon = datetime(2026, 6, 11, 17, 0, tzinfo=timezone.utc)          # Thu noon Chicago
    _said_nudge(st, noon - timedelta(hours=1), delivery_id="del_nudge_2")
    with mock.patch.object(policy, "utc_now", lambda: noon):
        held = ctx.hooks["pre_llm_call"][0](user_message=turns.radar_prompt(), session_id="cr_h", turn_id="th", platform="cron")
    assert "Today's extra nudges are used" in held["context"]
    assert "Held back: today's extra nudges are used." in [a["summary"] for a in st.list_audit(limit=10)]


def test_suggestion_counts_reset_at_local_midnight(tmp_path):
    """[proactivity-080] Suggestions Today means today, like Nudges Today: a suggestion made before local
    midnight no longer counts after it, in the status and in the allowance."""
    st = _store(tmp_path, "offers")
    late = datetime(2026, 6, 11, 4, 0, tzinfo=timezone.utc)          # Wed 11:00 PM Chicago
    _said_nudge(st, late)
    before = late + timedelta(minutes=30)
    after_midnight = datetime(2026, 6, 11, 5, 30, tzinfo=timezone.utc)   # Thu 12:30 AM Chicago
    assert st.count_recent_offers(min_tier=1, since=st._today_start(before)) == 1
    assert st.count_recent_offers(min_tier=1, since=st._today_start(after_midnight)) == 0
    with mock.patch.object(policy, "utc_now", lambda: after_midnight):
        status = st.get_status(now_local=after_midnight.astimezone(CHICAGO))
    b = status["budgets"]
    assert b["offers_used_today"] == b["offers_used_24h"] == 0
    assert b["offers_limit_today"] == b["offers_limit_24h"]


def test_waiting_nudges_hold_while_paused_and_count_from_midnight(tmp_path):
    st = _store(tmp_path, "wait", daily_message_budget=1)
    with sqlite3.connect(str(st.db_path)) as conn:
        conn.execute(
            "INSERT INTO offers(id, category, tier, title, summary, fingerprint, created_at, status, delivered_to) "
            "VALUES ('of_w', 'follow_up', 2, 'Pay the parking permit', 'Due today.', 'fp_w', ?, 'pending', 'chat')",
            (policy.iso_utc(DAY_UTC),),
        )

    class _Door:
        said: List[str] = []

        def say(self, text, **kw):
            self.said.append(text)
            return {"said": True, "delivery_id": "del_w"}

    with mock.patch.object(policy, "utc_now", lambda: DAY_UTC):
        st.update_settings({"paused_until": "tomorrow"})
        out = chat.say_waiting(st, _Door(), now_utc=DAY_UTC)
        assert out["held"] == "paused" and _Door.said == []
        st.update_settings({"paused_until": ""})
        assert chat.say_waiting(st, _Door(), now_utc=DAY_UTC)["said"] == 1


def test_update_open_items_scan_posts_nothing(tmp_path):
    st = _store(tmp_path, "scan", daily_message_budget=3)
    with sqlite3.connect(str(st.db_path)) as conn:
        conn.execute(
            "INSERT INTO offers(id, category, tier, title, summary, fingerprint, created_at, status, delivered_to) "
            "VALUES ('of_s', 'follow_up', 2, 'Return the rental drill', 'Due by 5 PM.', 'fp_s', ?, 'pending', 'chat')",
            (policy.iso_utc(DAY_UTC),),
        )

    class _Door:
        said: List[str] = []

        def state(self):
            return "ok"

        def say(self, text, **kw):
            self.said.append(text)
            return {"said": True, "delivery_id": "del_s"}

    res = sweep.run_signal_sweep(st, door=_Door(), trigger="manual", send=False,
                                 now_utc=DAY_UTC, now_local=DAY_UTC.astimezone(CHICAGO))
    assert res["ran"] is True and res["said_in_chat"] == 0 and _Door.said == []
    # The hourly check still says it.
    res = sweep.run_signal_sweep(st, door=_Door(), now_utc=DAY_UTC, now_local=DAY_UTC.astimezone(CHICAGO))
    assert res["said_in_chat"] == 1 and len(_Door.said) == 1


# ── 3. Times without an offset are the person's clock; the scan prompt says what time it is ─────

def test_times_without_offset_read_as_local_and_the_scan_prompt_states_now():
    assert policy.parse_iso("2026-06-10T17:00:00") == datetime(2026, 6, 10, 22, 0, tzinfo=timezone.utc)
    assert policy.parse_iso("2026-06-10T17:00:00Z") == datetime(2026, 6, 10, 17, 0, tzinfo=timezone.utc)
    # A bare date in tasks.db is the end of the workday on the person's clock.
    assert pkg.tasks_link._parse_due("2026-06-10") == datetime(2026, 6, 10, 22, 0, tzinfo=timezone.utc)

    seen: Dict[str, str] = {}

    class _Llm:
        def complete_structured(self, **kw):
            seen["instructions"] = kw["instructions"]
            return SimpleNamespace(parsed={"open_loops": [], "resolved_loop_ids": [], "offers": [], "watches": []},
                                   text="", usage=None)

    sweep._extract_from_chats_with_llm(_Llm(), "user: the form is due tomorrow 5 pm", open_loops=[],
                                       now_local=DAY_UTC.astimezone(CHICAGO))
    assert seen["instructions"].startswith("Now: 2026-06-10T10:00-05:00 (America/Chicago).")
    # Today's offset would be an hour wrong on the other side of a clock change.
    assert "like 2026-06-10T17:00, with no offset" in seen["instructions"]


# ── 4. "Check In Now": morning path, always an answer, plain failure words ──────────────────────

def test_check_in_now_takes_the_morning_path_and_always_answers():
    words = deck.checkin_instructions(slot="manual", all_clear=False, sources=("MCP:google-calendar",), bots_read=0)
    assert "LIVE READS FIRST" in words
    assert "Nothing needs you right now. I checked your calendar and your chats and tasks." in words
    assert "never reply [SILENT]" in words and "brief greeting" not in words
    assert "your mail" not in words      # only what is connected is named
    morning = deck.checkin_instructions(slot="morning", sources=(), bots_read=2)
    assert "Nothing needs you today. I checked your chats and tasks and 2 other bots." in morning

    assert deck.checked_words(sources=["Connector:slack", "CLI:spark (via proactive_cli_read)"]) == (
        "Slack, your mail, your calendar and your chats and tasks")
    assert deck.checked_words(sources=["MCP:acme-crm"]) == "your connected apps and your chats and tasks"
    assert deck.checked_words(has_sources=True, bots_read=0) == "your mail and calendar and your chats and tasks"


def test_check_in_now_failure_words_promise_no_retry_and_show_no_codes(tmp_path, monkeypatch):
    for why in ("busy", "not_running", "no_chat", "shared_chat", "refused", "ambiguous", "failed", "unavailable", "odd_code"):
        text = chat.manual_failure(why)
        assert "_" not in text and "next check" not in text and "tried again" not in text, (why, text)
    assert chat.manual_failure("odd_code") == chat.MANUAL_FAILED

    class _Door:
        def state(self):
            return "ok"

        def say(self, text, **kw):
            return {"said": False, "why": "shared_chat"}

    st = _store(tmp_path, "manual")
    _, client = _api(tmp_path, st, monkeypatch, door=_Door())
    r = client.post("/p/checkin", json={"slot": "manual"})
    assert r.status_code == 409 and r.json()["detail"] == chat.MANUAL_HELD["shared_chat"]


# ── 5. Pause Until Tomorrow, and "Only on the Proactivity page" ─────────────────────────────────

def test_pause_until_tomorrow_holds_every_post_and_expires(tmp_path):
    ctx = base._FakeCtx(tmp_path / "pause")
    pkg.register(ctx)
    st = _store(tmp_path, "pause")
    with mock.patch.object(policy, "utc_now", lambda: DAY_UTC):
        cfg = st.update_settings({"paused_until": "tomorrow"})
        assert cfg["paused_until"] == "2026-06-11T00:00:00-05:00"
        status = st.get_status(now_local=DAY_UTC.astimezone(CHICAGO))
        assert status["paused_until"] == "2026-06-11T00:00:00-05:00"
        assert any("paused until tomorrow" in a["summary"] for a in st.list_audit(limit=10))

        # A scheduled check-in posts nothing (in-chat backstop) ...
        env = turns.checkin_envelope("morning")
        held = ctx.hooks["pre_llm_call"][0](user_message=env, session_id="bc", turn_id="tp", platform="desktop")
        assert "[SILENT]" in held["context"] and "paused" in held["context"]
        assert ctx.hooks["pre_tool_call"][0](tool_name="read_file", args={}, session_id="bc", turn_id="tp")["action"] == "block"
        # ... and the script gate keeps Hermes from posting at all.
        lines = checkin.refresh_gates(st, now_utc=DAY_UTC)
        until = int(datetime(2026, 6, 11, 5, 0, tzinfo=timezone.utc).timestamp())
        assert lines["morning"] == lines["midday"] == f"skip {until}"
        # A later pause skips the check-ins it covers.
        st.update_settings({"paused_until": "2026-06-12T09:00:00-05:00"})
        nxt = st.get_status(now_local=DAY_UTC.astimezone(CHICAGO))["next_checkin"]
        assert nxt["at"] == "2026-06-13T08:00:00-05:00"
        with pytest.raises(ValueError):
            st.update_settings({"paused_until": "someday"})

    with mock.patch.object(policy, "utc_now", lambda: DAY_UTC + timedelta(days=3)):
        assert st.get_settings()["paused_until"] == ""
        assert st.get_status()["paused_until"] is None


def test_paused_until_patch_and_first_scan_on_enable_over_the_api(tmp_path, monkeypatch):
    st = ProactiveStore(data_dir=tmp_path / "api", sync_hermes_config=False)
    api_mod, client = _api(tmp_path, st, monkeypatch)
    runs: List[Any] = []
    monkeypatch.setattr(api_mod, "_run_check", lambda *a, **kw: runs.append(a))
    monkeypatch.setattr(api_mod, "_checkin", lambda: SimpleNamespace(
        reconcile=lambda *a, **kw: {}, bot_home=lambda: None, refresh_gates=lambda *a, **kw: {}))

    first = client.patch("/p/settings", json={"enabled": True}).json()
    assert first["first_scan_started"] is True
    # Only the switch from off to on starts it.
    assert "first_scan_started" not in client.patch("/p/settings", json={"checkin_time": "07:30"}).json()
    paused = client.patch("/p/settings", json={"paused_until": "tomorrow"}).json()
    assert paused["settings"]["paused_until"] and paused["status"]["paused_until"] == paused["settings"]["paused_until"]
    assert client.patch("/p/settings", json={"paused_until": ""}).json()["status"]["paused_until"] is None
    assert client.patch("/p/settings", json={"paused_until": "nope"}).status_code == 400


def test_only_on_the_proactivity_page_posts_nothing(tmp_path):
    st = _store(tmp_path, "page", finds_go_to="page", live_radar_hours=3)
    cron = _Cron()
    states = checkin.reconcile(st, cron_jobs=cron, home=tmp_path / "home_page")
    assert states == {"morning": "off", "midday": "off", "evening": "off", "radar": "off"} and cron.jobs == {}
    assert st.get_status()["next_checkin"] is None
    status = st.get_status(inbox={"goes_to": "page", "state": "setting_off", "note": "Stays on the page."})
    assert status["inbox"]["where"] == "page"

    # Back to chat: the jobs come back, the morning one with its gate script.
    st.update_settings({"finds_go_to": "chat"})
    states = checkin.reconcile(st, cron_jobs=cron, home=tmp_path / "home_page")
    assert states["morning"] == "on" and states["evening"] == "on"
    scripts = {j["name"]: j.get("script") for j in cron.jobs.values()}
    assert scripts[turns.CHECKIN_JOB_MORNING] == checkin.SCRIPT_NAME
    assert scripts[turns.EVENING_JOB_NAME] == checkin.EVENING_SCRIPT_NAME


# ── 6. Morning at most once a local day; missed mornings are recorded ──────────────────────────

def test_morning_check_in_runs_once_a_local_day(tmp_path):
    ctx = base._FakeCtx(tmp_path / "once")
    pkg.register(ctx)
    st = _store(tmp_path, "once")
    pre_llm, post_llm = ctx.hooks["pre_llm_call"][0], ctx.hooks["post_llm_call"][0]
    env = turns.checkin_envelope("morning")
    with mock.patch.object(policy, "utc_now", lambda: DAY_UTC):
        first = pre_llm(user_message=env, session_id="bc", turn_id="m1", platform="desktop")
        assert "[SILENT]" not in first["context"].splitlines()[-1]
        post_llm(user_message=env, session_id="bc", turn_id="m1", assistant_response="Good morning. One thing today.")
        # The time moved later the same day: the second one is held, and the script gate says so too.
        second = pre_llm(user_message=env, session_id="bc", turn_id="m2", platform="desktop")
        assert second["context"].startswith("The morning check-in already ran today")
        assert checkin.refresh_gates(st, now_utc=DAY_UTC)["morning"] == (
            f"skip {int(datetime(2026, 6, 11, 5, 0, tzinfo=timezone.utc).timestamp())}")
        # "Check In Now" is asked for, so it still runs.
        manual = pre_llm(user_message=turns.checkin_envelope("manual"), session_id="bc", turn_id="m3", platform="desktop")
        assert "Nothing needs you right now" in manual["context"]
    assert len([c for c in st.list_checkins(limit=10) if c["slot"] == "morning"]) == 1


def test_a_missed_morning_is_recorded_once_and_cleared_by_the_next(tmp_path):
    st = _store(tmp_path, "missed", checkin_time="08:00")
    settings = st.get_settings()
    noon = datetime(2026, 6, 10, 17, 30, tzinfo=timezone.utc)   # Wed 12:30 PM Chicago, 4.5 h past 8:00
    # An install from before 0.8 starts counting now, so nothing is claimed for today.
    assert sweep._note_missed_morning(st, settings=settings, now_utc=noon, now_local=noon.astimezone(CHICAGO)) is None
    st.set_meta("morning_schedule_since", "2026-06-01T00:00:00Z")
    rec = sweep._note_missed_morning(st, settings=settings, now_utc=noon, now_local=noon.astimezone(CHICAGO))
    assert rec == {"slot": "morning", "date": "2026-06-10", "reason": "host_offline"}
    assert st.get_status()["missed_checkin"] == rec
    assert "Hermes was not running then" in st.list_audit(limit=1)[0]["summary"]
    assert sweep._note_missed_morning(st, settings=settings, now_utc=noon, now_local=noon.astimezone(CHICAGO)) is None
    # Within Hermes's 3-hour catch-up it is not missed yet.
    st.set_meta("missed_checkin", "")
    early = datetime(2026, 6, 10, 15, 30, tzinfo=timezone.utc)
    assert sweep._note_missed_morning(st, settings=settings, now_utc=early, now_local=early.astimezone(CHICAGO)) is None
    st.set_meta("missed_checkin", json.dumps(rec))
    checkin.mark_morning_done(st, now_utc=noon + timedelta(days=1))
    assert st.get_status()["missed_checkin"] is None


# ── 7. Hide: capped ladder, Undo for 10 minutes, "expired" state, at most 3 cards ───────────────

def _card(st: ProactiveStore, title: str, now: datetime, pitch: str = "A ready plan for it.") -> str:
    cid = deck.card_id(title, pitch)
    st.save_deck_task(card_id=cid, title=title, pitch=pitch, action_prompt="Do it.",
                      topic_key=taste.topic_key(title), now=now)
    return cid


def test_hide_ladder_stops_at_30_days_and_undo_puts_everything_back(tmp_path, monkeypatch):
    st = _store(tmp_path, "hide")
    now = datetime.now(timezone.utc)
    tk = taste.topic_key("Plan the garden shed")
    for n in range(3):   # the same topic, hidden three times
        cid = _card(st, "Plan the garden shed", now + timedelta(minutes=n), pitch=f"A ready plan, take {n + 1}.")
        st.respond_deck_task(cid, "hide", now=now + timedelta(minutes=n))
    row = st.get_taste(tk)
    assert row["consecutive_hides"] == 3 and not row["suppressed_until"].startswith("9999")
    assert policy.parse_iso(row["suppressed_until"]) <= now + timedelta(days=31)

    # Undo within 10 minutes: the card is pending again and the topic is as it was before that hide.
    fresh = _card(st, "Book the gutter cleaning", now)
    before = st.get_taste(taste.topic_key("Book the gutter cleaning"))
    st.respond_deck_task(fresh, "hide", now=now)
    assert st.get_taste(taste.topic_key("Book the gutter cleaning"))["hidden"] == 1
    _, client = _api(tmp_path, st, monkeypatch)
    r = client.post(f"/p/tasks/{fresh}/unhide")
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["task"]["status"] == "pending"
    assert st.get_taste(taste.topic_key("Book the gutter cleaning")) == before
    assert taste.suppressed(st, taste.topic_key("Book the gutter cleaning"), "Book the gutter cleaning") is None
    assert client.post(f"/p/tasks/{fresh}/unhide").status_code == 409        # nothing left to undo
    assert client.post("/p/tasks/pt-0000000000/unhide").status_code == 404   # unknown card

    # Too late after 10 minutes.
    late = _card(st, "Renew the library card", now)
    st.respond_deck_task(late, "hide", now=now - timedelta(minutes=11))
    _, undone = st.unhide_deck_task(late)
    assert undone is False and st.get_deck_task(late)["status"] == "hidden"


def test_expired_cards_are_reported_and_decks_hold_three(tmp_path):
    st = _store(tmp_path, "exp")
    old = datetime.now(timezone.utc) - timedelta(days=4)
    cid = _card(st, "Sort the photo backups", old)
    taste.expire_unanswered(st)
    assert st.get_deck_task_states()[cid] == "expired"

    raw = [{"title": f"Prepare item number {n}", "pitch": f"Pitch for item {n} here.", "source": "Tasks"} for n in range(5)]
    valid, _ = deck.validate_tasks(raw, validate_safety=policy.validate_offer_safety, valid_categories=policy.OFFER_CATEGORIES)
    assert len(valid) == deck.MAX_TASKS == 3
    ctx = base._FakeCtx(tmp_path / "exp_ctx")
    pkg.register(ctx)
    assert ctx.tools["proactive_task_deck"]["schema"]["parameters"]["properties"]["tasks"]["maxItems"] == 3


# ── 8. "Not this" in chat, and what the last check-in raised ────────────────────────────────────

def test_not_this_tool_and_raised_items_on_the_next_turn(tmp_path):
    db = tmp_path / "state.db"
    conn = base._make_state_db(db)
    conn.execute("INSERT INTO sessions(id, source, title, hidden, archived, started_at) VALUES ('bc', 'desktop', 'Bot Chat', 1, 0, 1000)")
    conn.commit()
    conn.close()
    ctx = base._FakeCtx(tmp_path / "nt")
    pkg.register(ctx)
    st = ProactiveStore(data_dir=tmp_path / "nt", sync_hermes_config=False, state_db_path=db)
    st.update_settings({"enabled": True})
    pre_llm, post_llm = ctx.hooks["pre_llm_call"][0], ctx.hooks["post_llm_call"][0]
    not_this = ctx.tools["proactive_not_this"]["handler"]
    assert ctx.tools["proactive_not_this"]["check_fn"]() is True
    env = turns.checkin_envelope("manual")
    with mock.patch.object(policy, "utc_now", lambda: DAY_UTC), \
         mock.patch.object(ProactiveStore, "resolve_state_db_path", lambda self: db):
        pre_llm(user_message=env, session_id="bc", turn_id="c1", platform="desktop")
        post_llm(user_message=env, session_id="bc", turn_id="c1",
                 assistant_response="Your gym membership renews Friday; the quote from the roofer is still missing.")
        first = pre_llm(user_message="not the gym one please", session_id="bc", turn_id="u1", platform="desktop")
        assert first is not None and "[Proactivity: what it raised at" in first["context"]
        assert "gym membership renews Friday" in first["context"] and "proactive_not_this" in first["context"]
        again = pre_llm(user_message="thanks", session_id="bc", turn_id="u2", platform="desktop")
        assert again is None or "what it raised" not in again["context"]     # given once

        out = json.loads(not_this({"topic": "gym membership renewal"}, session_id="bc"))
        assert out["ok"] is True and out["hidden_until"] != "never" and "Jun 17" in out["note"]
        assert taste.suppressed(st, "", "Gym membership renewal reminder", now=DAY_UTC + timedelta(days=2)) is not None
        never = json.loads(not_this({"topic": "roofer quote", "forever": True}, session_id="bc"))
        assert never["hidden_until"] == "never"
    assert any(a["event_type"] == "taste_not_this" for a in st.list_audit(limit=10))


def test_a_bare_no_need_is_not_a_dislike():
    assert taste.detect_chat_feedback("No need, already done.") is None
    assert taste.detect_chat_feedback("no need for that") is None
    assert taste.detect_chat_feedback("No need, stop reminding me about it.") == "hidden"
    assert taste.detect_chat_feedback("Not helpful.") == "hidden"


# ── 9. The alert tool lives only inside heads-up runs ───────────────────────────────────────────

def test_radar_alert_is_offered_only_inside_heads_up_runs(tmp_path):
    ctx = base._FakeCtx(tmp_path / "fence")
    pkg.register(ctx)
    st = _store(tmp_path, "fence", live_radar_hours=3, daily_message_budget=3)
    check = ctx.tools["proactive_radar_alert"]["check_fn"]
    alert_fn = ctx.tools["proactive_radar_alert"]["handler"]
    assert check() is False                       # an ordinary chat never sees it
    with mock.patch.object(policy, "utc_now", lambda: DAY_UTC):
        ctx.hooks["pre_llm_call"][0](user_message=turns.radar_prompt(), session_id="cr_1", turn_id="r1", platform="cron")
        assert check() is True
        # A different (ordinary) session can not borrow the running look.
        res = json.loads(alert_fn({"title": "Meeting moved to 3 PM", "summary": "The planning sync moved to 3 PM today.",
                                   "source": "Calendar · Today 3:00 PM"}, session_id="bc_other"))
        assert res["ok"] is False and res["alerted"] is False
        ctx.hooks["post_llm_call"][0](user_message=turns.radar_prompt(), session_id="cr_1", turn_id="r1", assistant_response="SILENT")
        assert check() is False
        ctx.current_cron_execution = lambda: SimpleNamespace(job_id="job_x", job_name=turns.RADAR_JOB_NAME)
        assert check() is True


# ── 10. One "Active days" rule; watch_bots follows config.yaml; version ─────────────────────────

def test_active_days_rule_covers_every_check_in_and_heads_up(tmp_path):
    cfg = {"checkin_days": "weekdays", "midday_time": "13:00", "evening_time": "20:30", "checkin_time": "08:00"}
    assert checkin._slot_schedule(cfg, "midday") == "0 13 * * 1-5"
    assert checkin.evening_schedule(cfg) == "30 20 * * 0-4"
    assert checkin.evening_schedule({**cfg, "checkin_days": "daily"}) == "30 20 * * *"
    assert checkin._slot_schedule({**cfg, "checkin_days": "daily"}, "midday") == "0 13 * * *"
    friday = datetime(2026, 6, 12, 15, 0, tzinfo=timezone.utc)
    nxt = checkin.next_evening_run(cfg, friday.astimezone(CHICAGO))
    assert nxt.strftime("%a %H:%M") == "Sun 20:30"

    ctx = base._FakeCtx(tmp_path / "days")
    pkg.register(ctx)
    _store(tmp_path, "days", checkin_days="weekdays", live_radar_hours=3)
    saturday = datetime(2026, 6, 13, 15, 0, tzinfo=timezone.utc)
    with mock.patch.object(policy, "utc_now", lambda: saturday):
        out = ctx.hooks["pre_llm_call"][0](user_message=turns.radar_prompt(), session_id="cr_s", turn_id="s1", platform="cron")
    assert "not an active day" in out["context"]


def test_watch_bots_follows_config_like_every_other_setting_and_versions_agree(tmp_path):
    assert "watch_bots" in store_mod._CONFIG_MIRROR_KEYS
    # paused_until is in plugin.yaml (Hermes's own settings screen shows it), so it is mirrored like
    # every other setting there; config.yaml only ever gets a time, and the word "tomorrow" read
    # from config.yaml is ignored (it would never end).
    assert "paused_until" in store_mod._CONFIG_MIRROR_KEYS
    st = ProactiveStore(data_dir=tmp_path / "cfg", sync_hermes_config=True)
    with mock.patch.object(store_mod, "_read_hermes_plugin_config",
                           lambda: {"paused_until": "tomorrow", "brief_hour": 6, "daily_brief_enabled": False}):
        cfg = st.get_settings()
    assert cfg["paused_until"] == "" and cfg["checkin_time"] == "06:00" and cfg["morning_checkin"] is False

    assert policy.BETA_VERSION == "0.9.0-beta.1"
    yaml_text = (PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8")
    assert 'version: "0.9.0-beta.1"' in yaml_text and "- proactive_not_this" in yaml_text


# ── Review fixes: settings reads, Undo, the morning retry, the upgrade ──────────────────────────

@pytest.mark.parametrize("bad", ["8am", None, "", [7]])
def test_a_bad_leftover_brief_hour_in_config_never_breaks_settings(tmp_path, bad):
    """A config.yaml that still holds 0.5's brief_hour, with a value that is not an hour, is skipped
    like any other bad value instead of making every settings read (and every hook) fail."""
    st = _store(tmp_path, "cfg")
    st._sync_hermes_config = True
    st.clear_settings_cache()
    with mock.patch.object(store_mod, "_read_hermes_plugin_config", return_value={"brief_hour": bad, "enabled": True}):
        cfg = st.get_settings()
        assert cfg["checkin_time"] == "08:00" and "brief_hour" not in cfg
        assert st.is_enabled() is True
    # A good one is still read as the morning time, and a direct PATCH with a bad one is still refused.
    st.clear_settings_cache()
    with mock.patch.object(store_mod, "_read_hermes_plugin_config", return_value={"brief_hour": 6}):
        assert st.get_settings()["checkin_time"] == "06:00"
    with pytest.raises(ValueError):
        store_mod._sanitize_settings_patch({"brief_hour": "8am"})


def test_undo_restores_the_cards_own_status_and_settles_a_replaced_deck(tmp_path):
    st = _store(tmp_path, "undo_status")
    now = datetime.now(timezone.utc)
    # A card the server had already retired goes back to expired, not to pending.
    gone = _card(st, "Water the window boxes", now - timedelta(days=4))
    taste.expire_unanswered(st, now=now)
    assert st.get_deck_task(gone)["status"] == "expired"
    st.respond_deck_task(gone, "hide", now=now)
    row, undone = st.unhide_deck_task(gone, now=now + timedelta(minutes=1))
    assert undone is True and row["status"] == "expired"

    # Yesterday's card, hidden just before this morning's check-in replaced its deck: Undo settles it.
    yday = now - timedelta(hours=24)
    old_ck = st.open_checkin(slot="morning", local_date="2026-06-09", trigger="cron", session_id="bc",
                             turn_id="t-old", packet_chars=0, packet_summary={}, now=yday)
    cid = deck.card_id("Order the bike lights", "A ready plan for it.")
    st.save_deck_task(card_id=cid, title="Order the bike lights", pitch="A ready plan for it.", action_prompt="Do it.",
                      topic_key=taste.topic_key("Order the bike lights"), checkin_id=old_ck["id"], now=yday)
    st.respond_deck_task(cid, "hide", now=now - timedelta(minutes=2))
    new_ck = st.open_checkin(slot="morning", local_date="2026-06-10", trigger="cron", session_id="bc",
                             turn_id="t-new", packet_chars=0, packet_summary={}, now=now - timedelta(minutes=1))
    taste.expire_unanswered(st, before_checkin_id=new_ck["id"], now=now - timedelta(minutes=1))
    row, undone = st.unhide_deck_task(cid, now=now)
    assert undone is True and row["status"] == "expired"
    assert st.get_deck_task_states()[cid] == "expired"

    # A card of the current deck still comes back to pending.
    fresh = deck.card_id("Return the drill", "A ready plan for it.")
    st.save_deck_task(card_id=fresh, title="Return the drill", pitch="A ready plan for it.", action_prompt="Do it.",
                      topic_key=taste.topic_key("Return the drill"), checkin_id=new_ck["id"], now=now - timedelta(minutes=1))
    st.respond_deck_task(fresh, "hide", now=now)
    row, undone = st.unhide_deck_task(fresh, now=now + timedelta(minutes=1))
    assert undone is True and row["status"] == "pending" and row["answered_at"] is None


def test_undo_takes_back_only_its_own_hide_and_keeps_later_changes(tmp_path):
    st = _store(tmp_path, "undo_own")
    now = datetime.now(timezone.utc)
    title = "Plan the porch repaint"
    tk = taste.topic_key(title)
    a = _card(st, title, now, pitch="Take one.")
    b = _card(st, title, now, pitch="Take two.")
    st.respond_deck_task(a, "hide", now=now)
    st.respond_deck_task(b, "hide", now=now + timedelta(minutes=2))
    assert st.get_taste(tk)["consecutive_hides"] == 2
    _, undone = st.unhide_deck_task(a, now=now + timedelta(minutes=3))
    assert undone is True
    row = st.get_taste(tk)
    # B's hide still counts: one hide, resting 7 days from B.
    assert (row["hidden"], row["consecutive_hides"]) == (1, 1)
    assert row["last_hidden_at"] == policy.iso_utc(now + timedelta(minutes=2))
    assert policy.parse_iso(row["suppressed_until"]) == now.replace(microsecond=0) + timedelta(minutes=2, days=7)
    assert taste.suppressed(st, tk, title) is not None
    assert st.get_deck_task(b)["status"] == "hidden"

    # An open item the person closed on the page after the hide stays closed after Undo.
    loop, _ = st.add_loop(kind="commitment", title="Send the porch quote back")
    with sqlite3.connect(str(st.db_path)) as conn:
        conn.execute(
            "INSERT INTO offers(id, category, tier, title, summary, fingerprint, created_at, status, delivered_to, loop_id) "
            "VALUES ('of_porch', 'follow_up', 1, 'Send the porch quote back', 'They asked.', 'fp_porch', ?, 'pending', 'deck', ?)",
            (policy.iso_utc(now), loop["id"]),
        )
    c = deck.card_id("Send the porch quote back", "Ready to send.")
    st.save_deck_task(card_id=c, title="Send the porch quote back", pitch="Ready to send.", action_prompt="Do it.",
                      offer_id="of_porch", loop_id=loop["id"], topic_key=taste.topic_key("Send the porch quote back"), now=now)
    st.respond_deck_task(c, "hide", now=now)
    assert st.get_loop(loop["id"])["status"] == "dropped" and st.get_offer("of_porch")["status"] == "dismissed"
    st.update_loop(loop["id"], status="resolved", resolved_by="user")
    _, undone = st.unhide_deck_task(c, now=now + timedelta(minutes=1))
    assert undone is True and st.get_loop(loop["id"])["status"] == "resolved"
    assert st.get_offer("of_porch")["status"] == "pending"   # the offer still showed this hide: put back

    # Snapshots too old to undo are cleaned up by the next hide.
    stale = _card(st, "Sweep the garage", now - timedelta(hours=1))
    st.respond_deck_task(stale, "hide", now=now - timedelta(hours=1))
    st.respond_deck_task(_card(st, "Oil the gate", now), "hide", now=now)
    with sqlite3.connect(str(st.db_path)) as conn:
        keys = {r[0] for r in conn.execute("SELECT key FROM meta WHERE key LIKE 'hide_undo:%'")}
    assert f"hide_undo:{stale}" not in keys and len(keys) >= 1


def test_the_morning_retry_waits_on_a_pause_and_on_page_only(tmp_path):
    st = _store(tmp_path, "retry")
    now = DAY_UTC
    ck = st.open_checkin(slot="morning", local_date="2026-06-10", trigger="cron", session_id="bc",
                         turn_id="t1", packet_chars=0, packet_summary={}, now=now - timedelta(hours=1))
    st.finish_checkin(ck["id"], outcome="timed_out", tool_calls=0, now=now - timedelta(minutes=50))

    class _Door:
        def __init__(self):
            self.said: List[str] = []

        def say(self, text, **_kw):
            self.said.append(text)
            return {"said": True, "delivery_id": "del_retry"}

    def retry(settings):
        door = _Door()
        done = sweep._maybe_retry_timed_out_morning(
            st, settings=settings, door=door, now_utc=now, now_local=now.astimezone(CHICAGO), quiet=False)
        return done, door.said

    base_cfg = st.get_settings()
    paused = dict(base_cfg, paused_until=policy.iso_utc(now + timedelta(hours=5)))
    assert retry(paused) == (False, [])
    assert retry(dict(base_cfg, finds_go_to="page")) == (False, [])
    # An ended pause no longer holds it, and then it retries once.
    done, said = retry(dict(base_cfg, paused_until=policy.iso_utc(now - timedelta(minutes=1))))
    assert done is True and len(said) == 1


def test_the_upgrade_keeps_check_ins_for_an_old_ideas_switch_and_ends_automatic_never(tmp_path):
    """A database from 0.7: ideas_inbox saved off with no place picked, and a topic the old ladder
    hid for good on its third Hide."""
    st = _store(tmp_path, "upgrade")
    db = st.db_path
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM meta WHERE key='migrated_0_8'")
        conn.execute("DELETE FROM settings WHERE key='finds_go_to'")
        conn.execute("INSERT OR REPLACE INTO settings(key, value_json, updated_at, mirrored) VALUES ('ideas_inbox', 'false', ?, 0)",
                     (policy.iso_utc(),))
        conn.execute(
            "INSERT INTO taste(topic_key, label, category, shown, started, hidden, ignored, consecutive_hides, "
            "last_hidden_at, suppressed_until, updated_at) VALUES ('mow|lawn', 'Mow the lawn', '', 3, 0, 3, 0, 3, ?, ?, ?)",
            (policy.iso_utc(), "9999-12-31T23:59:59Z", policy.iso_utc()),
        )
    store_mod._SCHEMA_READY.discard(str(db.resolve(strict=False)))

    again = ProactiveStore(data_dir=tmp_path / "upgrade", sync_hermes_config=False)
    cfg = again.get_settings()
    assert cfg["finds_go_to"] == "chat" and checkin._slot_wanted(cfg, "morning") is True
    assert any(row["summary"] == store_mod.IDEAS_INBOX_MIGRATED_LINE for row in again.list_audit(limit=10))
    until = again.get_taste("mow|lawn")["suppressed_until"]
    assert not until.startswith("9999") and policy.parse_iso(until) <= policy.utc_now() + timedelta(days=31)
    # It happens once: a "never" said after the upgrade stays permanent.
    taste.not_this(again, "Mow the lawn", forever=True)
    store_mod._SCHEMA_READY.discard(str(db.resolve(strict=False)))
    third = ProactiveStore(data_dir=tmp_path / "upgrade", sync_hermes_config=False)
    assert any(str(r["suppressed_until"]).startswith("9999") for r in third.list_taste(limit=10))
