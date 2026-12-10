"""Comprehensive 0.7.0 Phase 1 bugfix & Phase 2 horizon engine stress/regression suite.

All fixtures use generic synthetic stand-ins only (zero real personal data).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import unittest.mock as mock
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import pytest
import test_stress_060 as base

pkg = base.pkg
ProactiveStore = base.ProactiveStore
policy = base.policy
fence = base.fence
cli_read = base.cli_read
turns = base.turns
taste = base.taste
tasks_link = base.tasks_link
packet = base.packet
checkin = base.checkin
session_scan = base.session_scan
origin = base.origin
chat = base.chat
deck = base.deck
radar = pkg.radar
sweep = pkg.sweep
prefetch = pkg.prefetch
watches = pkg.watches

CHICAGO = ZoneInfo("America/Chicago")
NOW_UTC = datetime(2026, 6, 10, 15, 0, tzinfo=timezone.utc)  # Wed 10:00 AM Chicago


# ── Helpers ────────────────────────────────────────────────────────────────────

def _assert_all_objects_deny_additional_properties(node: Any, path: str = "$") -> None:
    if isinstance(node, list):
        for idx, item in enumerate(node):
            _assert_all_objects_deny_additional_properties(item, f"{path}[{idx}]")
        return
    if not isinstance(node, dict):
        return
    if node.get("type") == "object":
        assert node.get("additionalProperties") is False, f"{path} missing additionalProperties=False"
    for k, v in node.items():
        if k == "properties" and isinstance(v, dict):
            for pk, pv in v.items():
                _assert_all_objects_deny_additional_properties(pv, f"{path}.properties.{pk}")
        elif k in ("items", "anyOf", "oneOf", "allOf"):
            _assert_all_objects_deny_additional_properties(v, f"{path}.{k}")


class _HorizonFakeCtx(base._FakeCtx):
    def __init__(self, data_dir: Path):
        super().__init__(data_dir)
        self.aux_tasks: Dict[str, Dict[str, Any]] = {}

    def register_auxiliary_task(self, task_name: str, **kwargs):
        self.aux_tasks[task_name] = kwargs


@dataclass
class _FakeUsage:
    total_tokens: int = 90
    cost_usd: Optional[float] = 0.0002


@dataclass
class _FakeRes:
    text: str
    parsed: Optional[Any] = None
    usage: _FakeUsage = None  # type: ignore[assignment]

    def __post_init__(self):
        if self.usage is None:
            self.usage = _FakeUsage()


# ── 1. Hard 8,800-char pre_llm_call ceiling across ALL slots ───────────────────

def test_hard_8800_char_ceiling_across_all_slots_and_huge_packets(tmp_path: Path):
    """Worst-case packet + instructions MUST NEVER exceed 8,800 chars (Hermes spills at 10,000)."""
    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True)
    main_db = home / "state.db"
    conn = base._make_state_db(main_db)
    t_msg = (NOW_UTC - timedelta(hours=2)).timestamp()
    conn.execute("INSERT INTO sessions(id, source, title, hidden, archived, started_at) VALUES ('bc', 'desktop', 'Bot Chat', 1, 0, ?)", (t_msg,))
    secret_tok = "sk-ant-" + "api03-FAKESECRETTOKEN9999888877776666"
    for i in range(40):
        conn.execute(
            "INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('bc', 'user', ?, ?, '', 1)",
            (f"Long user update {i} {secret_tok} " + ("details " * 40), t_msg + i * 2),
        )
        conn.execute(
            "INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('bc', 'assistant', ?, ?, '', 1)",
            (f"Already alerted you earlier about topic {i} with full details " + ("info " * 20), t_msg + i * 2 + 1),
        )
    conn.commit()
    conn.close()

    # Create 12 noisy teammate bots.
    for b_idx in range(12):
        bdir = home / "profiles" / f"bot{b_idx}"
        bdir.mkdir(parents=True)
        bdb = bdir / "state.db"
        bconn = base._make_state_db(bdb)
        bconn.execute("INSERT INTO sessions(id, source, title, hidden, archived, started_at) VALUES ('s', 'desktop', 'Bot Chat', 1, 0, ?)", (t_msg,))
        bconn.execute(
            "INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('s', 'user', ?, ?, 'internal_notification', 1)",
            ('[Cronjob "Monitor" output — scheduled job, not the user.] Check.', t_msg + 10),
        )
        bconn.execute(
            "INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('s', 'assistant', ?, ?, '', 1)",
            (f"Teammate bot{b_idx} report with lots of updates " + ("summary " * 30), t_msg + 11),
        )
        bconn.commit()
        bconn.close()

    tdb = tmp_path / "tasks.db"
    tconn = base._make_tasks_db(tdb)
    for i in range(30):
        tconn.execute(
            "INSERT INTO tasks(id, title, status, who, bot, due, status_note, priority, updated_at) "
            "VALUES (?, ?, 'needs_you', 'me', 'default', ?, ?, 2, ?)",
            (f"t_{i}", f"Major milestone {i} " + ("description " * 10), policy.iso_utc(NOW_UTC + timedelta(hours=i + 1)), "Needs decision", policy.iso_utc(NOW_UTC)),
        )
    tconn.commit()
    tconn.close()

    st = ProactiveStore(data_dir=tmp_path / "data", sync_hermes_config=False, state_db_path=main_db)
    st.update_settings({
        "enabled": True,
        "cli_read_enabled": True,
        "focus_note": "Focus on travel and launch deadlines " * 15,
        "skip_note": "Skip marketing newsletters " * 15,
    })
    for i in range(20):
        st.add_loop(kind="waiting_on", title=f"Waiting on vendor quote {i} for warehouse renovation " + ("z" * 40))

    pf = prefetch.PrefetchSnapshot(
        today_events=tuple(
            prefetch.CalendarEvent(title=f"Today meeting {i} with Acme team", start_text=f"{9+i:02d}:00", date_iso="2026-06-10", hour=9 + i, location="Room A")
            for i in range(8)
        ),
        tomorrow_events=(
            prefetch.CalendarEvent(title="Flight UA 412 AUS to DEN", start_text="06:45", date_iso="2026-06-11", hour=6, minute=45, location="AUS Airport"),
            prefetch.CalendarEvent(title="Client offsite presentation", start_text="09:00", date_iso="2026-06-11", hour=9, minute=0, location="Downtown Plaza"),
        ),
        emails=tuple(
            prefetch.EmailHeader(subject=f"Important thread {i} about Q3 rollout", sender=f"alex{i}@example.com")
            for i in range(10)
        ),
        sources_ok=("spark:events:today", "spark:events:tomorrow", "spark:emails"),
        fingerprint="abc123",
        collected_at=policy.iso_utc(NOW_UTC),
    )
    triggers = [
        watches.HorizonTrigger(
            watch_id="wt_1",
            kind="flight",
            milestone="night_before",
            label="Flight UA 412 AUS to DEN",
            reason="Flight tomorrow at 6:45 AM",
            enrichment_hint="Check weather/TAF and live flight status.",
            event_at="2026-06-11T11:45:00Z",
        )
    ]

    cfg = st.get_settings()
    for slot in ("morning", "midday", "manual", "radar", "evening"):
        pkt = packet.build(
            st, slot=slot, home=home, tasks_db_path=tdb, now_utc=NOW_UTC,
            prefetch_snapshot=pf, horizon_triggers=triggers,
        )
        if slot == "radar":
            rendered = packet.render_radar_context(pkt, settings=cfg)
        elif slot == "evening":
            rendered = packet.render_evening_context(pkt, settings=cfg)
        else:
            rendered = packet.render_checkin_context(pkt, settings=cfg, deck_cards=True)
        assert len(rendered) <= packet.MAX_TOTAL_CONTEXT_CHARS, f"slot={slot} exceeded cap: {len(rendered)}"
        assert "FAKESECRETTOKEN" not in rendered
        assert "WORLD ENRICHMENT" in rendered
        assert "Upcoming horizon watches due now" in rendered


# ── 2. Strict JSON schemas + schema-rejection fallback + error visibility ──────

def test_strict_json_schemas_fallback_and_warning_logging(tmp_path: Path, caplog):
    _assert_all_objects_deny_additional_properties(sweep._SCAN_SCHEMA, "SCAN_SCHEMA")
    _assert_all_objects_deny_additional_properties(sweep._DRAFT_SCHEMA, "DRAFT_SCHEMA")

    # Verify ensure_strict_schema fixes arbitrary nested schemas.
    loose = {
        "type": "object",
        "properties": {
            "nested": {"type": "object", "properties": {"x": {"type": "string"}}},
            "arr": {"type": "array", "items": {"type": "object", "properties": {"y": {"type": "integer"}}}},
        },
    }
    _assert_all_objects_deny_additional_properties(sweep.ensure_strict_schema(loose), "loose")

    # Provider rejects strict schema once with Anthropic-style 400 -> resilient fallback succeeds!
    class _SchemaFallbackLlm:
        def __init__(self):
            self.calls: List[Dict[str, Any]] = []

        def complete_structured(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs.get("json_schema") is not None:
                raise RuntimeError("ClaudeAPIError: status 400 output_config.format.schema: additionalProperties must be false")
            return _FakeRes(
                text='{"open_loops": [], "resolved_loop_ids": [], "offers": [], "watches": [{"kind": "flight", "label": "Flight UA 412 AUS to DEN", "event_at": "2026-06-11T11:45:00Z", "origin": "AUS", "destination": "DEN"}]}',
                parsed={
                    "open_loops": [],
                    "resolved_loop_ids": [],
                    "offers": [],
                    "watches": [{"kind": "flight", "label": "Flight UA 412 AUS to DEN", "event_at": "2026-06-11T11:45:00Z", "origin": "AUS", "destination": "DEN"}],
                },
            )

    db = tmp_path / "state.db"
    conn = base._make_state_db(db)
    t_old = (NOW_UTC - timedelta(hours=2)).timestamp()
    conn.execute("INSERT INTO sessions(id, source, title, hidden, archived, started_at) VALUES ('bc', 'desktop', 'Bot Chat', 1, 0, ?)", (t_old,))
    conn.execute("INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('bc', 'user', ?, ?, '', 1)",
                 ("Booked my flight UA 412 from AUS to DEN tomorrow morning at 6:45 AM.", t_old))
    conn.commit()
    conn.close()

    st = ProactiveStore(data_dir=tmp_path / "s_fb", sync_hermes_config=False, state_db_path=db)
    st.update_settings({"enabled": True})
    fb_llm = _SchemaFallbackLlm()
    res = sweep.run_signal_sweep(st, llm=fb_llm, now_utc=NOW_UTC, now_local=NOW_UTC.astimezone(CHICAGO))
    assert res["ran"] is True and res["scan_held"] == ""
    assert len(fb_llm.calls) == 2
    assert fb_llm.calls[0]["json_schema"] is not None
    assert fb_llm.calls[1]["json_schema"] is None and fb_llm.calls[1]["json_mode"] is True
    # Watch emitted by LLM scan was persisted automatically!
    w_rows = st.list_watches(active_only=True)
    assert any(w["kind"] == "flight" and "UA 412" in w["label"] for w in w_rows)

    # Hard failure: logs WARNING, masks secrets in scan_error, keeps bookmarks unadvanced!
    class _HardFailLlm:
        def complete_structured(self, **kwargs):
            tok = "sk-ant-" + "api03-SECRETLEAK123456789012345678"
            raise RuntimeError(f"Upstream 503 failure with key {tok}")

    st2 = ProactiveStore(data_dir=tmp_path / "s_err", sync_hermes_config=False, state_db_path=db)
    st2.update_settings({"enabled": True})
    with caplog.at_level(logging.WARNING, logger="hermes-hq-proactive"):
        r_fail = sweep.run_signal_sweep(st2, llm=_HardFailLlm(), now_utc=NOW_UTC, now_local=NOW_UTC.astimezone(CHICAGO))
    assert r_fail["scan_held"] == "model_failed"
    assert r_fail["scan_error"] and "SECRETLEAK" not in r_fail["scan_error"] and "[hidden]" in r_fail["scan_error"]
    assert st2.get_scan_marks() == {}
    assert any("model call failed" in rec.message for rec in caplog.records)


# ── 3. cli_read flags/helpers + fence meta-tool exemption & budget vs write ────

def test_cli_read_gws_helpers_spark_flags_and_fence_meta_budget_split(tmp_path: Path):
    # Valid spark & gws read-only invocations.
    for prog, args in (
        ("spark", ["events", "--today"]),
        ("spark", ["events", "--tomorrow"]),
        ("spark", ["events", "--week"]),
        ("spark", ["events", "--start", "2026-06-10", "--end", "2026-06-14"]),
        ("gws", ["calendar", "+agenda", "--days", "2"]),
        ("gws", ["gmail", "+triage"]),
        ("gws", ["calendar", "events", "list"]),
    ):
        ok, err, _ = cli_read.validate_invocation(prog, args, allowed_programs=["spark", "gws"])
        assert ok is True, f"Expected allow for {prog} {args}: {err}"

    # Mutating gws `+` helpers or disallowed flags stay strictly blocked.
    for prog, args in (
        ("gws", ["gmail", "+send"]),
        ("gws", ["calendar", "+create"]),
        ("gws", ["calendar", "+agenda", "--body=evil"]),
        ("gws", ["drive", "+upload"]),
        ("spark", ["events", "--download"]),
    ):
        ok, _, _ = cli_read.validate_invocation(prog, args, allowed_programs=["spark", "gws"])
        assert ok is False, f"Expected deny for {prog} {args}"

    # Tool schema example uses real spark flags (no broken `--from`).
    schema_desc = cli_read.tool_schema()["description"]
    assert "--from" not in schema_desc and "--today" in schema_desc and "+agenda" in schema_desc

    # Fence meta-tool exemption: discovery calls do NOT burn the primary read call cap!
    ctx = base._FakeCtx(tmp_path / "meta_f")
    pkg.register(ctx)
    st = ProactiveStore(data_dir=tmp_path / "meta_f", sync_hermes_config=False)
    st.update_settings({"enabled": True, "live_radar_hours": 3, "daily_message_budget": 2})

    pre_llm = ctx.hooks["pre_llm_call"][0]
    pre_tool = ctx.hooks["pre_tool_call"][0]
    post_llm = ctx.hooks["post_llm_call"][0]

    midday_utc = datetime(2026, 6, 10, 16, 0, tzinfo=timezone.utc)
    with mock.patch.object(policy, "utc_now", lambda: midday_utc):
        pre_llm(user_message=turns.radar_prompt(), session_id="cron_m1", turn_id="t_meta", platform="cron")
        # 5 discovery calls succeed without spending ANY of the 8 real read calls!
        for _ in range(5):
            assert pre_tool(tool_name="tool_describe", args={"name": "proactive_cli_read"}, session_id="cron_m1", turn_id="t_meta") is None
        # All 8 real read calls still succeed!
        for i in range(8):
            assert pre_tool(tool_name="read_file", args={"path": f"f{i}.txt"}, session_id="cron_m1", turn_id="t_meta") is None
        # 9th real read hits budget -> blocked with fence_budget_reached (NOT fence_blocked_tool / NOT write violation!).
        hit_cap = pre_tool(tool_name="read_file", args={"path": "f9.txt"}, session_id="cron_m1", turn_id="t_meta")
        assert isinstance(hit_cap, dict) and hit_cap["action"] == "block"
        # Final alert tool is STILL allowed even after read budget is spent!
        assert pre_tool(tool_name="proactive_radar_alert", args={}, session_id="cron_m1", turn_id="t_meta") is None
        post_llm(user_message=turns.radar_prompt(), session_id="cron_m1", turn_id="t_meta", assistant_response="SILENT")

    ck = st.list_checkins(limit=1)[0]
    assert ck["tool_calls"] == 9  # 8 reads + 1 alert (5 tool_describe NOT counted!)
    assert ck["blocked_calls"] == 0  # budget cap is NOT counted as a blocked write!
    audits = st.list_audit(limit=10)
    assert any(a["event_type"] == "fence_budget_reached" and "Reached the read limit" in a["summary"] for a in audits)
    assert not any(a["event_type"] == "fence_blocked_tool" for a in audits)

    # Meta-tool cap prevents infinite discovery loops.
    cfg = fence.FenceConfig(kind="radar", max_calls=8, max_meta_calls=8)
    v_meta_cap = fence.check("tool_describe", {}, cfg, calls=0, meta_calls=8)
    assert v_meta_cap.allowed is False and v_meta_cap.budget_exceeded is True and v_meta_cap.is_meta is True


# ── 4. Timed-out check-ins never corrupt `since` + single morning auto-retry ───

def test_timed_out_checkin_watermark_integrity_and_single_morning_retry(tmp_path: Path):
    st = ProactiveStore(data_dir=tmp_path / "to_ck", sync_hermes_config=False)
    st.update_settings({"enabled": True, "morning_checkin": True, "scan_recent_chats": False})

    # Yesterday's successful morning check-in.
    yest = NOW_UTC - timedelta(hours=24)
    ck_ok = st.open_checkin(slot="morning", local_date="2026-06-09", now=yest)
    st.finish_checkin(ck_ok["id"], outcome="said", tool_calls=3, now=yest + timedelta(minutes=1))

    # Today's morning check-in started 40 minutes ago and crashed mid-LLM (0 tool calls).
    crashed_at = NOW_UTC - timedelta(minutes=40)
    ck_bad = st.open_checkin(slot="morning", local_date="2026-06-10", now=crashed_at)

    # Listing/querying reaps the crashed check-in with finished_at == started_at and outcome == 'timed_out'.
    with mock.patch.object(policy, "utc_now", lambda: NOW_UTC):
        rows = st.list_checkins(limit=5)
        reaped = next(r for r in rows if r["id"] == ck_bad["id"])
        assert reaped["outcome"] == "timed_out"
        assert reaped["finished_at"] == reaped["started_at"]

        # get_last_finished_checkin MUST skip the timed_out row and return yesterday's completed check-in!
        last_ok = st.get_last_finished_checkin(slots=("morning", "midday", "manual"))
        assert last_ok is not None and last_ok["id"] == ck_ok["id"]

        # Hourly sweep retries today's 0-tool timed-out morning check-in AT MOST ONCE!
        sent: List[str] = []

        class _FakeDoor:
            def state(self):
                return "ok"

            def say(self, text, **kw):
                sent.append(text)
                return {"said": True, "delivery_id": "del_retry_1"}

        r1 = sweep.run_signal_sweep(st, door=_FakeDoor(), now_utc=NOW_UTC, now_local=NOW_UTC.astimezone(CHICAGO))
        assert r1["morning_retried"] is True
        assert len(sent) == 1
        assert turns.parse_marker(sent[0]).kind == "checkin"

        # Second sweep on the same day MUST NOT retry again!
        r2 = sweep.run_signal_sweep(st, door=_FakeDoor(), now_utc=NOW_UTC + timedelta(minutes=30), now_local=(NOW_UTC + timedelta(minutes=30)).astimezone(CHICAGO))
        assert r2["morning_retried"] is False
        assert len(sent) == 1


# ── 5. Loop hygiene + elapsed pre_event auto-close + passive waitlist cooling ──

def test_loop_hygiene_elapsed_pre_event_autoclose_and_passive_waitlist(tmp_path: Path):
    # Bot-to-bot & system notices are strictly ignored as non-human.
    for msg in (
        "Message from 🤖 helper (@helper): Checking in on vendor thread.",
        "Message from @billing: Invoice summary attached.",
        "[CONTEXT COMPACTION — REFERENCE ONLY] Summary...",
        "[Your active task list has 3 items]",
        "[System: heartbeat check]",
        "[Async delegation completed]",
        "[Still in progress: waiting on tool]",
    ):
        assert origin.is_relayed_notice(msg) is True, msg
        assert session_scan._is_relayed_notice(msg) is True, msg
        assert origin.classify_turn(platform="desktop", user_message=msg) == origin.BACKGROUND

    assert origin.classify_turn(platform="desktop", user_message="Normal text", display_kind="internal_notification") == origin.BACKGROUND
    assert origin.classify_turn(platform="desktop", user_message="Normal text", display_kind="steer") == origin.PRIVATE

    # Bot promises: ignore capability bullets & vague pronoun-only clauses, keep real concrete promises.
    junk_replies = [
        "- **Big tasks get shrunk** automatically and I'll check back after you start.",
        "I'll check back once it reports.",
        "Whenever you kick off a build, I'll check back on it later.",
    ]
    for reply in junk_replies:
        assert radar.extract_bot_promises(reply, now=NOW_UTC) == [], reply

    good = radar.extract_bot_promises("Got it. I'll check back on the warehouse shelving quote on Friday.", now=NOW_UTC)
    assert len(good) == 1 and "shelving quote" in good[0].title

    # Elapsed pre_event auto-resolves instead of firing "Past its date" urgent nagging!
    st = ProactiveStore(data_dir=tmp_path / "hyg", sync_hermes_config=False)
    st.update_settings({"enabled": True, "scan_recent_chats": False, "stale_waiting_days": 3})

    past_ev, _ = st.add_loop(kind="pre_event", title="Prep for quarterly board demo", due_at=policy.iso_utc(NOW_UTC - timedelta(hours=6)))
    in_progress_ev, _ = st.add_loop(kind="pre_event", title="Prep for lunch workshop", due_at=policy.iso_utc(NOW_UTC - timedelta(hours=1)))
    passive_wl, _ = st.add_loop(kind="waiting_on", title="Waitlist for fall 2027 camp if a spot opens")
    normal_stale, _ = st.add_loop(kind="waiting_on", title="Waiting on Acme roofing estimate", counterparty="Acme")

    # Age both waiting_on loops by 5 days.
    old_ts = policy.iso_utc(NOW_UTC - timedelta(days=5))
    with st._connect() as conn:
        conn.execute("UPDATE loops SET updated_at=? WHERE id IN (?, ?)", (old_ts, passive_wl["id"], normal_stale["id"]))
        conn.commit()

    ev_out = sweep.evaluate_signals(st, now_utc=NOW_UTC, now_local=NOW_UTC.astimezone(CHICAGO))
    sig_loop_ids = [s.loop_id for s in ev_out["signals"]]
    # Past pre_event auto-closed as elapsed; in-progress pre_event quiet; passive waitlist quiet; normal stale surfaced!
    assert st.get_loop(past_ev["id"])["status"] == "resolved"
    assert st.get_loop(past_ev["id"])["resolved_by"] == "elapsed"
    assert past_ev["id"] not in sig_loop_ids
    assert in_progress_ev["id"] not in sig_loop_ids
    assert passive_wl["id"] not in sig_loop_ids
    assert normal_stale["id"] in sig_loop_ids

    # After surfacing normal_stale, check_after is bumped with touch=False so updated_at stays unchanged & re-nagging cools!
    res = sweep.run_signal_sweep(st, now_utc=NOW_UTC, now_local=NOW_UTC.astimezone(CHICAGO))
    assert res["created_offers"] == 1
    refreshed = st.get_loop(normal_stale["id"])
    assert refreshed["updated_at"] == old_ts
    assert refreshed["check_after"] is not None
    # Even if that offer expires 2 days later, check_after prevents immediate re-nagging!
    ev_later = sweep.evaluate_signals(st, now_utc=NOW_UTC + timedelta(days=2), now_local=(NOW_UTC + timedelta(days=2)).astimezone(CHICAGO))
    assert normal_stale["id"] not in [s.loop_id for s in ev_later["signals"]]


# ── 6. Settings cache + SQLite fault tolerance ─────────────────────────────────

def test_settings_cache_and_sqlite_fault_tolerance(tmp_path: Path):
    ctx = base._FakeCtx(tmp_path / "fault")
    pkg.register(ctx)
    st = ProactiveStore(data_dir=tmp_path / "fault", sync_hermes_config=False)
    st.update_settings({"enabled": True, "evening_time": "20:15"})

    # Cache hit & immediate invalidation on update_settings.
    assert st.get_settings()["evening_time"] == "20:15"
    st.update_settings({"evening_time": "21:00"})
    assert st.get_settings()["evening_time"] == "21:00"

    # Inject sqlite3.OperationalError: check_fn returns False cleanly, non-fenced pre_tool_call returns None (no block!).
    pre_tool = ctx.hooks["pre_tool_call"][0]
    pre_llm = ctx.hooks["pre_llm_call"][0]
    with mock.patch.object(ProactiveStore, "_connect", side_effect=sqlite3.OperationalError("unable to open database file")):
        for spec in ctx.tools.values():
            assert spec["check_fn"]() is False
        assert pre_tool(tool_name="memory", args={"action": "add"}, session_id="normal_chat", turn_id="t_norm") is None

    # Active in-memory fenced turn MUST STAY FAIL-CLOSED even if SQLite errors mid-turn!
    pre_llm(user_message=turns.checkin_envelope("morning"), session_id="bc_f", turn_id="t_fenced", platform="desktop")
    with mock.patch.object(ProactiveStore, "_connect", side_effect=sqlite3.OperationalError("unable to open database file")):
        blocked = pre_tool(tool_name="terminal", args={"command": "ls"}, session_id="bc_f", turn_id="t_fenced")
        assert isinstance(blocked, dict) and blocked["action"] == "block"


# ── 7. Deterministic pre-fetch & 0-token unchanged radar skip ──────────────────

def test_prefetch_parsing_redaction_and_zero_token_radar_skip(tmp_path: Path):
    cal_today = json.dumps([
        {"summary": "Standup", "start": {"dateTime": "2026-06-10T09:00:00-05:00"}, "location": "Room 2"},
    ])
    cal_tom = "06:45 - 09:30 Flight UA 412 AUS to DEN @ AUS Airport\n14:00 Architecture review\n"
    mail_tok = "sk-ant-" + "api03-SECRETMAILTOKEN12345678901234"
    mail_v1 = f"Alex | Q3 budget draft | 10:00 AM\nSupport | Token {mail_tok}\n"
    mail_v2 = mail_v1 + "Jordan | Urgent: client call moved to 11:30 AM | 10:45 AM\n"

    current_mail = [mail_v1]

    def _fake_cli(prog, args, **kw):
        if prog == "spark" and "--today" in args:
            return {"ok": True, "output": cal_today}
        if prog == "spark" and "--tomorrow" in args:
            return {"ok": True, "output": cal_tom}
        if prog == "spark" and "emails" in args:
            return {"ok": True, "output": current_mail[0]}
        return {"ok": False, "error": "unexpected"}

    st = ProactiveStore(data_dir=tmp_path / "pf", sync_hermes_config=False)
    st.update_settings({"enabled": True, "cli_read_enabled": True, "cli_read_programs": ["spark"], "live_radar_hours": 3, "daily_message_budget": 3})

    snap1 = prefetch.collect(
        st.get_settings(),
        now_utc=NOW_UTC,
        now_local=NOW_UTC.astimezone(CHICAGO),
        cli_runner=_fake_cli,
        which_fn=lambda p: "/usr/bin/spark" if p == "spark" else None,
    )
    assert snap1.available is True
    assert len(snap1.today_events) == 1 and len(snap1.tomorrow_events) == 2 and len(snap1.emails) == 2
    assert "SECRETMAILTOKEN" not in prefetch.render_for_packet(snap1)
    assert len(prefetch.early_tomorrow_events(snap1, checkin_time="08:00")) == 1

    # End-to-end daytime radar: 1st run runs normally and saves hash; 2nd unchanged run skips with deny_all=True!
    ctx = base._FakeCtx(tmp_path / "pf_rad")
    pkg.register(ctx)
    st_r = ProactiveStore(data_dir=tmp_path / "pf_rad", sync_hermes_config=False)
    st_r.update_settings({"enabled": True, "cli_read_enabled": True, "cli_read_programs": ["spark"], "live_radar_hours": 3, "daily_message_budget": 3})
    pre_llm = ctx.hooks["pre_llm_call"][0]
    pre_tool = ctx.hooks["pre_tool_call"][0]
    post_llm = ctx.hooks["post_llm_call"][0]

    # Use afternoon time (11 AM local, no tomorrow flight trigger yet) to verify pure hash skip.
    day_snap = prefetch.PrefetchSnapshot(
        today_events=(prefetch.CalendarEvent(title="Team sync", start_text="14:00", date_iso="2026-06-10", hour=14),),
        emails=(prefetch.EmailHeader(subject="Weekly notes", sender="alex@example.com"),),
        sources_ok=("spark:events:today", "spark:emails"),
        fingerprint="hash_v1",
        collected_at=policy.iso_utc(NOW_UTC),
    )
    day_snap_v2 = prefetch.PrefetchSnapshot(
        today_events=day_snap.today_events,
        emails=day_snap.emails + (prefetch.EmailHeader(subject="Urgent schedule change", sender="jordan@example.com"),),
        sources_ok=("spark:events:today", "spark:emails"),
        fingerprint="hash_v2",
        collected_at=policy.iso_utc(NOW_UTC),
    )
    snaps = [day_snap, day_snap, day_snap_v2]

    with mock.patch.object(policy, "utc_now", lambda: NOW_UTC), \
         mock.patch.object(prefetch, "collect", side_effect=lambda *a, **kw: snaps.pop(0)):
        # Run 1: new hash -> active radar, read tools allowed, pre-fetched calendar already in context!
        c1 = pre_llm(user_message=turns.radar_prompt(), session_id="cr1", turn_id="tr1", platform="cron")
        assert c1 is not None and "Today's calendar (pre-fetched):" in c1["context"]
        assert pre_tool(tool_name="read_file", args={}, session_id="cr1", turn_id="tr1") is None
        post_llm(user_message=turns.radar_prompt(), session_id="cr1", turn_id="tr1", assistant_response="SILENT")

        # Run 2: identical hash & no horizon triggers -> 0-token deny_all skip!
        c2 = pre_llm(user_message=turns.radar_prompt(), session_id="cr2", turn_id="tr2", platform="cron")
        assert c2 is not None and "Nothing changed" in c2["context"]
        assert pre_tool(tool_name="read_file", args={}, session_id="cr2", turn_id="tr2")["action"] == "block"
        post_llm(user_message=turns.radar_prompt(), session_id="cr2", turn_id="tr2", assistant_response="SILENT")

        # Run 3: new urgent email changed hash -> radar wakes up again!
        c3 = pre_llm(user_message=turns.radar_prompt(), session_id="cr3", turn_id="tr3", platform="cron")
        assert c3 is not None and "Urgent schedule change" in c3["context"]
        assert pre_tool(tool_name="read_file", args={}, session_id="cr3", turn_id="tr3") is None
        post_llm(user_message=turns.radar_prompt(), session_id="cr3", turn_id="tr3", assistant_response="SILENT")


# ── 8. End-to-End Flight + Weather Horizon & Situational Alert ─────────────────

def test_night_before_flight_horizon_and_situational_alert_lifecycle(tmp_path: Path):
    """Full end-to-end horizon lifecycle (100% synthetic AUS->DEN flight):
    - Auto-detected flight watch -> T-24h -> Night-Before 20:30 look -> Situational Alert (no card!)
    - Anti-spoofing blocks chat platforms from triggering evening lookahead
    - Quiet night with nothing early tomorrow skips at 0 tool calls
    - Milestone deduplication prevents double-firing night_before
    - T-3h day-of milestone fires next morning -> auto-expires after departure!
    """
    evening_utc = datetime(2026, 6, 11, 1, 30, tzinfo=timezone.utc)  # Wed Jun 10, 8:30 PM Chicago
    db = tmp_path / "state.db"
    conn = base._make_state_db(db)
    t_old = (evening_utc - timedelta(hours=1)).timestamp()
    conn.execute("INSERT INTO sessions(id, source, title, hidden, archived, started_at) VALUES ('bc_priv', 'desktop', 'Bot Chat', 1, 0, ?)", (t_old,))
    conn.execute("INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('bc_priv', 'assistant', ?, ?, '', 1)",
                 ("Done — removed tomorrow's 8:30 AM sync instance; the recurring series is untouched.", t_old))
    conn.commit()
    conn.close()

    ctx = _HorizonFakeCtx(tmp_path / "horizon_e2e")
    pkg.register(ctx)
    # Verify BOTH auxiliary tasks are registered!
    # [proactivity-080] The "proactive_radar" model slot is gone: nothing ever used it.
    assert "proactive_sweep" in ctx.aux_tasks and "proactive_radar" not in ctx.aux_tasks

    st = ProactiveStore(data_dir=tmp_path / "horizon_e2e", sync_hermes_config=False, state_db_path=db)
    st.update_settings({"enabled": True, "evening_lookahead": True, "evening_time": "20:30", "cli_read_enabled": True, "daily_message_budget": 3})
    st.set_deck_cards_enabled(True)

    pre_llm = ctx.hooks["pre_llm_call"][0]
    pre_tool = ctx.hooks["pre_tool_call"][0]
    post_llm = ctx.hooks["post_llm_call"][0]
    alert_fn = ctx.tools["proactive_radar_alert"]["handler"]

    # Anti-spoofing: chat platforms CANNOT enter evening lookahead!
    assert pre_llm(user_message=turns.evening_prompt(), session_id="bc_priv", turn_id="t_sp", platform="desktop") is None
    assert pre_llm(user_message=turns.evening_prompt(), session_id="grp", turn_id="t_sp2", platform="telegram") is None

    # Quiet night (20:30 local = 01:30Z next day, pre-fetch shows NO early events tomorrow) -> deny_all 0-token skip!
    quiet_pf = prefetch.PrefetchSnapshot(
        today_events=(),
        tomorrow_events=(prefetch.CalendarEvent(title="Afternoon design review", start_text="14:00", date_iso="2026-06-11", hour=14),),
        emails=(),
        sources_ok=("spark:events:tomorrow",),
        fingerprint="quiet_night",
        collected_at=policy.iso_utc(evening_utc),
    )
    with mock.patch.object(policy, "utc_now", lambda: evening_utc), \
         mock.patch.object(ProactiveStore, "resolve_state_db_path", lambda self: db), \
         mock.patch.object(prefetch, "collect", return_value=quiet_pf):
        c_quiet = pre_llm(user_message=turns.evening_prompt(), session_id="cron_ev_q", turn_id="t_ev_q", platform="cron")
        assert c_quiet is not None and "Nothing early tomorrow" in c_quiet["context"]
        assert pre_tool(tool_name="web_search", args={}, session_id="cron_ev_q", turn_id="t_ev_q")["action"] == "block"
        post_llm(user_message=turns.evening_prompt(), session_id="cron_ev_q", turn_id="t_ev_q", assistant_response="SILENT")

    # Flight night: tomorrow 6:45 AM flight UA 412 AUS -> DEN appears in pre-fetch!
    flight_pf = prefetch.PrefetchSnapshot(
        today_events=(),
        tomorrow_events=(
            prefetch.CalendarEvent(title="Flight UA 412 AUS to DEN", start_text="06:45", date_iso="2026-06-11", hour=6, minute=45, location="AUS Airport"),
        ),
        emails=(),
        sources_ok=("spark:events:tomorrow",),
        fingerprint="flight_night",
        collected_at=policy.iso_utc(evening_utc),
    )
    sent_envelopes: List[str] = []

    def _fake_say(self, text, **kw):
        sent_envelopes.append(text)
        return {"said": True, "delivery_id": f"del_ev_{len(sent_envelopes)}"}

    with mock.patch.object(policy, "utc_now", lambda: evening_utc), \
         mock.patch.object(ProactiveStore, "resolve_state_db_path", lambda self: db), \
         mock.patch.object(prefetch, "collect", return_value=flight_pf), \
         mock.patch.object(chat.Door, "say", _fake_say):
        c_ev = pre_llm(user_message=turns.evening_prompt(), session_id="cron_ev_1", turn_id="t_ev_1", platform="cron")
        assert c_ev is not None
        assert len(c_ev["context"]) <= packet.MAX_TOTAL_CONTEXT_CHARS
        assert "Proactivity Night-Before Horizon Lookahead" in c_ev["context"]
        assert "WORLD ENRICHMENT" in c_ev["context"]
        assert "UA 412" in c_ev["context"]
        # Recent Bot Chat anti-duplication is present!
        assert "Already told the user in this chat recently" in c_ev["context"]
        assert "8:30 AM sync instance" in c_ev["context"]

        # Flight watch was auto-created!
        f_watches = [w for w in st.list_watches(active_only=True) if w["kind"] == "flight"]
        assert len(f_watches) == 1

        # web_search is allowed for weather/TAF & live flight status!
        assert pre_tool(tool_name="web_search", args={"query": "AUS airport weather forecast tomorrow morning"}, session_id="cron_ev_1", turn_id="t_ev_1") is None
        # Writes remain strictly blocked!
        assert pre_tool(tool_name="send_message", args={}, session_id="cron_ev_1", turn_id="t_ev_1")["action"] == "block"

        # Bot emits a zero-card Situational Alert!
        assert pre_tool(tool_name="proactive_radar_alert", args={}, session_id="cron_ev_1", turn_id="t_ev_1") is None
        res_al = json.loads(alert_fn({
            "title": "Alert: weather for tomorrow morning's drive to AUS",
            "summary": "Rain showers, gusts 23-25 knots, and 30% thunderstorm chance between 6 AM and noon. UA 412 is still on time, but the drive and airport will be slower — leave earlier than usual.",
            "source": "Calendar + Aviation Weather · Tomorrow 6:45 AM",
            "mode": "situational",
            "topic": "tomorrow morning flight weather",
        }, session_id="cron_ev_1"))
        assert res_al["ok"] is True and res_al["alerted"] is True and res_al["mode"] == "situational"
        assert len(sent_envelopes) == 1
        # Neutral delivery envelope hides private details!
        assert "23-25 knots" not in sent_envelopes[0]

        post_llm(user_message=turns.evening_prompt(), session_id="cron_ev_1", turn_id="t_ev_1", assistant_response="ALERTED")

        # Hand-off delivered into Bot Chat: situational alert FORBIDS proactive_task_deck!
        bc_ctx = pre_llm(user_message=sent_envelopes[0], session_id="bc_priv", turn_id="t_bc_sit", platform="desktop")
        assert bc_ctx is not None and "[Proactivity Situational Alert]" in bc_ctx["context"]
        assert "leave earlier than usual" in bc_ctx["context"]
        assert pre_tool(tool_name="proactive_task_deck", args={}, session_id="bc_priv", turn_id="t_bc_sit")["action"] == "block"
        post_llm(user_message=sent_envelopes[0], session_id="bc_priv", turn_id="t_bc_sit", assistant_response="Alert: weather for tomorrow morning's drive to AUS.")

    # night_before milestone is now marked fired (won't double-fire at 21:00)!
    assert watches.evaluate_horizon(st, slot="evening", now_utc=evening_utc + timedelta(minutes=30), now_local=(evening_utc + timedelta(minutes=30)).astimezone(CHICAGO)) == []

    # Next morning T-3h (4:15 AM local = 09:15Z): t3h milestone fires!
    t3h_utc = datetime(2026, 6, 11, 9, 15, tzinfo=timezone.utc)
    t3_trigs = watches.evaluate_horizon(st, slot="radar", now_utc=t3h_utc, now_local=t3h_utc.astimezone(CHICAGO))
    assert len(t3_trigs) == 1 and t3_trigs[0].milestone == "t3h"

    # 5 hours after departure (16:45Z): watch auto-expires and leaves active list!
    after_dep_utc = datetime(2026, 6, 11, 16, 45, tzinfo=timezone.utc)
    assert watches.evaluate_horizon(st, slot="radar", now_utc=after_dep_utc, now_local=after_dep_utc.astimezone(CHICAGO)) == []
    assert [w for w in st.list_watches(active_only=True) if w["kind"] == "flight"] == []


# ── 9. Action Card Attribution + Implicit Chat-Reply Taste Learning ────────────

def test_action_card_attribution_and_implicit_chat_reply_taste_learning(tmp_path: Path):
    db = tmp_path / "state.db"
    conn = base._make_state_db(db)
    conn.execute("INSERT INTO sessions(id, source, title, hidden, archived, started_at) VALUES ('bc_priv', 'desktop', 'Bot Chat', 1, 0, 1000)")
    conn.commit()
    conn.close()

    ctx = base._FakeCtx(tmp_path / "act_taste")
    pkg.register(ctx)
    st = ProactiveStore(data_dir=tmp_path / "act_taste", sync_hermes_config=False, state_db_path=db)
    st.update_settings({"enabled": True, "live_radar_hours": 3, "daily_message_budget": 3})
    st.set_deck_cards_enabled(True)

    pre_llm = ctx.hooks["pre_llm_call"][0]
    post_llm = ctx.hooks["post_llm_call"][0]
    alert_fn = ctx.tools["proactive_radar_alert"]["handler"]
    deck_fn = ctx.tools["proactive_task_deck"]["handler"]

    sent: List[str] = []
    with mock.patch.object(policy, "utc_now", lambda: NOW_UTC), \
         mock.patch.object(ProactiveStore, "resolve_state_db_path", lambda self: db), \
         mock.patch.object(chat.Door, "say", lambda self, text, **kw: (sent.append(text), {"said": True, "delivery_id": "del_1"})[1]):
        pre_llm(user_message=turns.radar_prompt(), session_id="cr_a", turn_id="t_ra", platform="cron")
        ck_rad = st.list_checkins(limit=1)[0]
        al = json.loads(alert_fn({
            "title": "Vendor contract needs redline reply",
            "summary": "Legal flagged two clauses in the Acme agreement due today at 3 PM.",
            "source": "Gmail · 10:05 AM",
            "mode": "action_card",
            "topic": "acme contract redline",
            "action_prompt": "Draft a concise reply accepting clause 1 and proposing edits to clause 2.",
        }, session_id="cr_a"))
        assert al["ok"] is True and al["mode"] == "action_card"
        post_llm(user_message=turns.radar_prompt(), session_id="cr_a", turn_id="t_ra", assistant_response="ALERTED")

        # Hand-off runs in Bot Chat -> spawns deck card WITH checkin_id & offer_id properly attributed!
        ho_ctx = pre_llm(user_message=sent[0], session_id="bc_priv", turn_id="t_nudge_a", platform="desktop")
        assert ho_ctx is not None and '"tasks"' in ho_ctx["context"]
        d_res = json.loads(deck_fn({
            "tasks": [{
                "title": "Draft Acme redline reply",
                "pitch": "Two clauses need a response before 3 PM.",
                "action_prompt": "Draft a concise reply for Acme legal.",
                "source": "Gmail · 10:05 AM",
                "topic": "acme contract redline",
            }]
        }, session_id="bc_priv", turn_id="t_nudge_a"))
        assert d_res["ok"] is True
        saved_card = st.get_deck_task(d_res["tasks"][0]["card_id"])
        assert saved_card["checkin_id"] == ck_rad["id"]
        assert saved_card["offer_id"] == al["offer_id"]
        post_llm(user_message=sent[0], session_id="bc_priv", turn_id="t_nudge_a", assistant_response="Flagged the Acme redline.")

        # User replies dismissively in chat -> implicit taste learning records `hidden`!
        assert taste.detect_chat_feedback("Can we talk about this later?") is None
        assert taste.detect_chat_feedback("No need, stop alerting me about this.") == "hidden"
        assert taste.detect_chat_feedback("Thanks, good catch!") == "started"

        post_llm(
            user_message="No need, don't alert me about this again.",
            session_id="bc_priv",
            turn_id="t_user_fb",
            assistant_response="Understood, I'll skip it.",
            platform="desktop",
        )
        assert taste.suppressed(st, taste.topic_key("acme contract redline"), "acme contract redline", now=NOW_UTC + timedelta(days=1)) is not None
        assert any(a["event_type"] == "taste_chat_feedback" for a in st.list_audit(limit=10))


# ── 10. Multi-threaded Concurrency Stress (Settings, Watches, Checkins) ────────

def test_16_thread_concurrent_watches_settings_and_checkins(tmp_path: Path):
    st = ProactiveStore(data_dir=tmp_path / "conc_070", sync_hermes_config=False)
    st.update_settings({"enabled": True})
    errors: List[Exception] = []
    barrier = threading.Barrier(16)

    def worker(idx: int) -> None:
        barrier.wait()
        try:
            st.get_settings()
            if idx % 4 == 0:
                st.update_settings({"evening_time": f"20:{10 + idx:02d}"})
            cand = watches.WatchCandidate(
                kind="flight",
                label="Flight UA 412 AUS to DEN",
                event_at="2026-06-11T11:45:00Z",
                expires_at="2026-06-11T15:45:00Z",
                target="AUS->DEN",
                condition={"event_at": "2026-06-11T11:45:00Z", "expires_at": "2026-06-11T15:45:00Z", "flight_number": "UA412", "auto": True, "milestones_fired": []},
            )
            watches.sync_auto_watches(st, [cand], now_utc=NOW_UTC)
            watches.evaluate_horizon(st, slot="evening", now_utc=NOW_UTC, now_local=NOW_UTC.astimezone(CHICAGO))
            ck = st.open_checkin(slot="radar", local_date="2026-06-10", turn_id=f"t_{idx}", now=NOW_UTC)
            st.finish_checkin(ck["id"], outcome="quiet", now=NOW_UTC)
            st.list_checkins(limit=10)
        except Exception as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(worker, range(16)))

    assert errors == [], f"Concurrency errors: {errors}"
    # Exact deduplication under 16-thread contention: exactly ONE flight watch!
    active_flights = [w for w in st.list_watches(active_only=True) if w["kind"] == "flight"]
    assert len(active_flights) == 1

    # Concurrent milestone writes do not clobber each other.
    wid = active_flights[0]["id"]
    b2 = threading.Barrier(3)
    ms_errors: List[Exception] = []

    def mark_worker(ms: str) -> None:
        b2.wait()
        try:
            watches.mark_milestone_fired(st, wid, ms)
        except Exception as exc:
            ms_errors.append(exc)

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(mark_worker, ["t24h", "night_before", "t3h"]))
    assert ms_errors == []
    final_w = next(w for w in st.list_watches(active_only=True) if w["id"] == wid)
    assert set(final_w["condition"]["milestones_fired"]) == {"t24h", "night_before", "t3h"}


# ── 11. All Horizon Watch Kinds + Auto-Watch Cap ───────────────────────────────

def test_event_logistics_shipment_reply_watch_lifecycles_and_cap(tmp_path: Path):
    st = ProactiveStore(data_dir=tmp_path / "w_all", sync_hermes_config=False)
    st.update_settings({"enabled": True})

    # 1. Event logistics: early outdoor golf tee time tomorrow at 7:00 AM Chicago (12:00Z).
    ev_cands = watches.extract_from_text(
        "Outdoor golf tee time tomorrow at 7:00 AM",
        now_utc=NOW_UTC,
        tz=CHICAGO,
        source="calendar_prefetch",
        location="Riverside Park",
    )
    assert len(ev_cands) == 1 and ev_cands[0].kind == "event_logistics"

    # 2. Shipment: UPS delivery expected today (2026-06-10).
    ship_cands = watches.extract_from_text(
        "UPS package out for delivery today 2026-06-10 signature required",
        now_utc=NOW_UTC,
        tz=CHICAGO,
        source="mail_prefetch",
    )
    assert len(ship_cands) == 1 and ship_cands[0].kind == "shipment"

    # 3. Reply watch via LLM candidate validation.
    reply_cands = watches.candidates_from_llm_watches(
        [{"kind": "reply_watch", "label": "Confirm venue contract with Taylor", "event_at": "2026-06-11T14:00:00Z"}],
        now_utc=NOW_UTC,
        tz=CHICAGO,
    )
    assert len(reply_cands) == 1 and reply_cands[0].kind == "reply_watch"

    res_sync = watches.sync_auto_watches(st, ev_cands + ship_cands + reply_cands, now_utc=NOW_UTC)
    assert res_sync["added"] == 3

    # Morning/midday (10:00 AM local): shipment triggers delivery_day AND reply_watch triggers due_soon!
    day_trigs = watches.evaluate_horizon(st, slot="morning", now_utc=NOW_UTC, now_local=NOW_UTC.astimezone(CHICAGO))
    assert {(t.kind, t.milestone) for t in day_trigs} == {("shipment", "delivery_day"), ("reply_watch", "due_soon")}
    for t in day_trigs:
        watches.mark_milestone_fired(st, t.watch_id, t.milestone)

    # Evening 20:30 local (01:30Z): event_logistics triggers night_before!
    ev_utc = datetime(2026, 6, 11, 1, 30, tzinfo=timezone.utc)
    ev_trigs = watches.evaluate_horizon(st, slot="evening", now_utc=ev_utc, now_local=ev_utc.astimezone(CHICAGO))
    assert [(t.kind, t.milestone) for t in ev_trigs] == [("event_logistics", "night_before")]
    watches.mark_milestone_fired(st, ev_trigs[0].watch_id, "night_before")

    # Next morning T-2h (5:15 AM local = 10:15Z): event_logistics triggers t2h!
    t2h_utc = datetime(2026, 6, 11, 10, 15, tzinfo=timezone.utc)
    t2_trigs = watches.evaluate_horizon(st, slot="radar", now_utc=t2h_utc, now_local=t2h_utc.astimezone(CHICAGO))
    assert [(t.kind, t.milestone) for t in t2_trigs] == [("event_logistics", "t2h")]

    # 3.5 days past expected delivery (2026-06-14 10:00Z): shipment triggers overdue_3d, event_logistics expired!
    late_utc = datetime(2026, 6, 14, 10, 0, tzinfo=timezone.utc)
    late_trigs = watches.evaluate_horizon(st, slot="morning", now_utc=late_utc, now_local=late_utc.astimezone(CHICAGO))
    assert [(t.kind, t.milestone) for t in late_trigs] == [("shipment", "overdue_3d")]
    active_kinds = {w["kind"] for w in st.list_watches(active_only=True)}
    assert "event_logistics" not in active_kinds and "reply_watch" not in active_kinds

    # 5 days past expected delivery: shipment auto-expires too!
    done_utc = datetime(2026, 6, 16, 10, 0, tzinfo=timezone.utc)
    assert watches.evaluate_horizon(st, slot="morning", now_utc=done_utc, now_local=done_utc.astimezone(CHICAGO)) == []
    assert st.list_watches(active_only=True) == []

    # Auto-watch cap enforces MAX_ACTIVE_AUTO_WATCHES (20) cleanly.
    st_cap = ProactiveStore(data_dir=tmp_path / "w_cap", sync_hermes_config=False)
    distinct_topics = [
        "Dental checkup Cedar Clinic", "Soccer tournament Oak Field", "Dentist cleaning Maple Suite",
        "Symphony concert Harbor Hall", "Ferry crossing Puget Dock", "Amtrak departure Union Station",
        "Roof inspection Pine Street", "Client interview Beacon Tower", "Surgery consult Valley Center",
        "Wedding rehearsal Meadow Barn", "Graduation ceremony Civic Arena", "Marathon packet Expo Plaza",
        "Hiking trip Summit Trail", "Camping departure Canyon Ridge", "Recital performance Lyric Theater",
        "Closing signing Title Office", "Site visit Foundry Warehouse", "Conference keynote Metro Convention",
        "Golf outing Willow Links", "Hospital lab North Pavilion", "Shuttle pickup East Terminal",
        "Clinic visit Birch Medical", "Stadium game River Park", "Offsite retreat Lake Lodge",
        "Doctor appointment Elm Health",
    ]
    many = [
        watches.WatchCandidate(
            kind="event_logistics",
            label=title,
            event_at="2026-06-11T12:00:00Z",
            expires_at="2026-06-11T15:00:00Z",
            target=f"Site {i}",
            condition={"event_at": "2026-06-11T12:00:00Z", "expires_at": "2026-06-11T15:00:00Z", "auto": True, "milestones_fired": []},
        )
        for i, title in enumerate(distinct_topics)
    ]
    cap_res = watches.sync_auto_watches(st_cap, many, now_utc=NOW_UTC)
    assert cap_res["added"] == watches.MAX_ACTIVE_AUTO_WATCHES
    assert len(st_cap.list_watches(active_only=True)) == watches.MAX_ACTIVE_AUTO_WATCHES


# ── 12. gws Pre-fetch + Dashboard Evening API + Anthropic Strict Schema Rules ──

def test_gws_prefetch_dashboard_evening_preview_and_anthropic_schema_subset(tmp_path: Path):
    # 1. Verify gws calendar +agenda --days 2 splits today vs tomorrow cleanly and gws gmail +triage parses.
    gws_agenda = (
        "Wednesday, 2026-06-10:\n"
        "- 10:30 Product sync @ Room 3\n"
        "Thursday, 2026-06-11:\n"
        "- 07:15 Flight DL 805 SEA to SFO @ SEA Airport\n"
    )
    gws_triage = json.dumps({
        "messages": [
            {"from": "ops@example.com", "subject": "UPS package arriving tomorrow 2026-06-11", "snippet": "Tracking updated"},
        ]
    })

    def _fake_gws(prog, args, **kw):
        assert prog == "gws"
        if args[:2] == ["calendar", "+agenda"]:
            assert "--days" in args and "2" in args
            return {"ok": True, "output": gws_agenda}
        if args[:2] == ["gmail", "+triage"]:
            return {"ok": True, "output": gws_triage}
        return {"ok": False, "error": "unexpected"}

    st = ProactiveStore(data_dir=tmp_path / "gws_pf", sync_hermes_config=False)
    st.update_settings({"enabled": True, "cli_read_enabled": True, "cli_read_programs": ["gws"]})
    snap = prefetch.collect(
        st.get_settings(),
        now_utc=NOW_UTC,
        now_local=NOW_UTC.astimezone(CHICAGO),
        cli_runner=_fake_gws,
        which_fn=lambda p: "/usr/local/bin/gws" if p == "gws" else None,
    )
    assert snap.available is True
    assert len(snap.today_events) == 1 and "Product sync" in snap.today_events[0].title
    assert len(snap.tomorrow_events) == 1 and "DL 805" in snap.tomorrow_events[0].title
    assert len(snap.emails) == 1 and "UPS package" in snap.emails[0].subject
    rendered_pf = prefetch.render_for_packet(snap)
    # No duplicate `@ SEA Airport @ SEA Airport`
    assert "@ SEA Airport @ SEA Airport" not in rendered_pf

    # Auto-watches extracted from gws pre-fetch include both the flight and the shipment,
    # and do NOT create noisy watches for routine mid-morning office/virtual meetings!
    cands = watches.extract_from_prefetch(snap, now_utc=NOW_UTC, tz=CHICAGO)
    assert {c.kind for c in cands} == {"flight", "shipment"}
    assert watches.extract_from_text("11:00 Standup", now_utc=NOW_UTC, tz=CHICAGO, date_iso="2026-06-11", hour=11, location="https://zoom.us/j/123456") == []

    # 2. Dashboard plugin API supports evening_lookahead, evening_time, and /packet/preview?slot=evening|radar.
    import importlib.util
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    api_path = Path(pkg.__file__).with_name("dashboard") / "plugin_api.py"
    api_spec = importlib.util.spec_from_file_location("test_horizon_plugin_api", api_path)
    api_mod = importlib.util.module_from_spec(api_spec)
    assert api_spec is not None and api_spec.loader is not None
    api_spec.loader.exec_module(api_mod)
    app = FastAPI()
    app.include_router(api_mod.router, prefix="/api/plugins/hermes-hq-proactive")
    with mock.patch.object(api_mod, "_store", lambda: st):
        client = TestClient(app)

        r_ok = client.patch("/api/plugins/hermes-hq-proactive/settings", json={"evening_lookahead": True, "evening_time": "21:15"})
        assert r_ok.status_code == 200
        assert r_ok.json()["settings"]["evening_time"] == "21:15"

        r_bad = client.patch("/api/plugins/hermes-hq-proactive/settings", json={"evening_time": "25:99"})
        assert r_bad.status_code == 400

        r_ev = client.get("/api/plugins/hermes-hq-proactive/packet/preview?slot=evening")
        assert r_ev.status_code == 200
        ev_body = r_ev.json()
        assert ev_body["slot"] == "evening"
        assert "(evening check-in;" in ev_body["rendered"]
        assert len(ev_body["rendered"]) <= packet.MAX_TOTAL_CONTEXT_CHARS

        r_rad = client.get("/api/plugins/hermes-hq-proactive/packet/preview?slot=radar")
        assert r_rad.status_code == 200
        assert r_rad.json()["slot"] == "radar"
        assert "(radar check-in;" in r_rad.json()["rendered"]

    # 3. Verify _SCAN_SCHEMA & _DRAFT_SCHEMA obey Anthropic DirectSDK strict JSON Schema keyword rules.
    allowed_keywords = {
        "type", "properties", "required", "additionalProperties", "items", "enum",
        "description", "title", "anyOf", "oneOf", "allOf", "$defs", "$ref", "const", "nullable",
    }

    def _check_anthropic_strict(node: Any, path: str = "$") -> None:
        if isinstance(node, list):
            for idx, item in enumerate(node):
                _check_anthropic_strict(item, f"{path}[{idx}]")
            return
        if not isinstance(node, dict):
            return
        for k, v in node.items():
            assert k in allowed_keywords, f"Unsupported strict schema keyword {k!r} at {path}"
            if k == "properties" and isinstance(v, dict):
                for pk, pv in v.items():
                    _check_anthropic_strict(pv, f"{path}.properties.{pk}")
            elif k in ("items", "anyOf", "oneOf", "allOf"):
                _check_anthropic_strict(v, f"{path}.{k}")
        if node.get("type") == "object":
            assert node.get("additionalProperties") is False, f"Missing additionalProperties=False at {path}"

    _check_anthropic_strict(sweep._SCAN_SCHEMA, "SCAN_SCHEMA")
    _check_anthropic_strict(sweep._DRAFT_SCHEMA, "DRAFT_SCHEMA")


# ── 13. Spark --json UTC->local parsing, all_day, from-lists & metadata guard ──

def test_spark_json_prefetch_utc_conversion_and_text_metadata_guard(tmp_path: Path):
    # Spark --json returns UTC ISO start timestamps, all_day flag, and from=[{name, email}]!
    spark_week = json.dumps({
        "start": "2026-06-10T00:00:00Z",
        "end": "2026-06-17T00:00:00Z",
        "events": [
            {
                "title": "Flight UA 900 ORD to BOS",
                "start": "2026-06-11T12:15:00Z",  # 07:15 AM America/Chicago (CDT = UTC-5)
                "end": "2026-06-11T15:30:00Z",
                "all_day": False,
                "location": "ORD Terminal 1",
            },
            {
                "title": "Quarterly planning dinner",
                "start": "2026-06-11T00:30:00Z",  # 19:30 PM on 2026-06-10 America/Chicago!
                "end": "2026-06-11T02:00:00Z",
                "all_day": False,
                "location": "Harbor Bistro",
            },
            {
                "title": "Company holiday",
                "start": "2026-06-12T00:00:00Z",
                "end": "2026-06-13T00:00:00Z",
                "all_day": True,
                "location": "",
            },
        ],
    })
    spark_unreplied = json.dumps({
        "emails": [
            {
                "id": 101,
                "from": [{"name": "Jordan Lee", "email": "jordan@example.com"}],
                "subject": "Invoice #4821 due Friday — please confirm",
                "date": "2026-06-10T14:00:00Z",
                "flags": ["unread"],
            }
        ]
    })
    spark_recent = json.dumps({
        "emails": [
            {
                "id": 101,
                "from": [{"name": "Jordan Lee", "email": "jordan@example.com"}],
                "subject": "Invoice #4821 due Friday — please confirm",
                "date": "2026-06-10T14:00:00Z",
                "flags": ["unread"],
            },
            {
                "id": 102,
                "from": [{"name": "UPS", "email": "notify@example.com"}],
                "subject": "UPS package arriving tomorrow 2026-06-11",
                "date": "2026-06-10T14:30:00Z",
                "flags": [],
            },
        ]
    })

    def _fake_spark(prog, args, **kw):
        assert prog == "spark" and "--json" in args
        if args[0] == "events" and "--week" in args:
            return {"ok": True, "output": spark_week}
        if args[0] == "emails" and "--filter" in args:
            return {"ok": True, "output": spark_unreplied}
        if args[0] == "emails":
            return {"ok": True, "output": spark_recent}
        return {"ok": False, "error": f"unexpected {args}"}

    st = ProactiveStore(data_dir=tmp_path / "sp_json", sync_hermes_config=False)
    st.update_settings({"enabled": True, "cli_read_enabled": True, "cli_read_programs": ["spark"]})
    snap = prefetch.collect(
        st.get_settings(),
        now_utc=NOW_UTC,
        now_local=NOW_UTC.astimezone(CHICAGO),
        include_tomorrow=True,
        include_week=True,
        include_unreplied=True,
        cli_runner=_fake_spark,
        which_fn=lambda p: "/usr/local/bin/spark" if p == "spark" else None,
    )
    assert snap.available is True
    assert len(snap.week_events) == 3
    # 2026-06-11T00:30:00Z converted to America/Chicago (CDT -5h) is 2026-06-10 19:30 -> TODAY, NOT tomorrow!
    assert len(snap.today_events) == 1 and snap.today_events[0].start_text == "19:30"
    # 2026-06-11T12:15:00Z converted to America/Chicago is 2026-06-11 07:15 -> TOMORROW!
    assert len(snap.tomorrow_events) == 1 and snap.tomorrow_events[0].start_text == "07:15"
    # All-day event parsed cleanly.
    all_day_ev = next(e for e in snap.week_events if "holiday" in e.title.lower())
    assert all_day_ev.start_text == "all-day" and all_day_ev.hour is None
    # Deduplicated emails preserve sender name + email and unreplied tag!
    assert len(snap.emails) == 2
    inv = next(e for e in snap.emails if "Invoice" in e.subject)
    assert inv.unreplied is True and "Jordan Lee <jordan@example.com>" == inv.sender
    sweep_digest = prefetch.render_for_sweep(snap)
    assert "[unreplied]" in sweep_digest and "Flight UA 900" in sweep_digest

    # Plain-text fallback strictly ignores Spark multi-line metadata lines (zero garbage watches!).
    spark_plain = (
        "Calendar Events (2026-06-11 00:00 - 2026-06-12 00:00)\n"
        "  Calendar: person@example.com\n"
        "  Location: Harbor Hotel, 200 Main St\n"
        "  Organizer: alex@example.com\n"
        "  Notes: Bring badge\n"
        "07:15 Flight UA 900 ORD to BOS\n"
    )
    parsed_plain = prefetch.parse_events_output(spark_plain, default_date="2026-06-11", tz=CHICAGO)
    assert len(parsed_plain) == 1 and "Flight UA 900" in parsed_plain[0].title


# ── 14. Active Bot Chat Settle-Slicing (Never Starves Older History) ───────────

def test_active_bot_chat_scans_older_settled_turns_while_leaving_fresh_tail(tmp_path: Path):
    db = tmp_path / "state.db"
    conn = base._make_state_db(db)
    t_old = (NOW_UTC - timedelta(hours=3)).timestamp()
    t_fresh = (NOW_UTC - timedelta(minutes=3)).timestamp()
    conn.execute("INSERT INTO sessions(id, source, title, hidden, archived, started_at) VALUES ('bc_live', 'tui', 'Bot Chat', 1, 0, ?)", (t_old,))
    conn.execute("INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('bc_live', 'user', ?, ?, '', 1)",
                 ("I need to pay the studio insurance invoice by Friday.", t_old))
    conn.execute("INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('bc_live', 'assistant', ?, ?, '', 1)",
                 ("Got it, noted for Friday.", t_old + 5))
    conn.execute("INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('bc_live', 'user', ?, ?, '', 1)",
                 ("Hey quick question right now.", t_fresh))
    conn.execute("INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('bc_live', 'assistant', ?, ?, '', 1)",
                 ("Sure, what's up?", t_fresh + 5))
    # Also a brand-new session where EVERY message is fresh -> stays completely waiting!
    conn.execute("INSERT INTO sessions(id, source, title, hidden, archived, started_at) VALUES ('fresh_chat', 'desktop', 'Quick chat', 0, 0, ?)", (t_fresh,))
    conn.execute("INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('fresh_chat', 'user', ?, ?, '', 1)",
                 ("Just started typing this 3 minutes ago.", t_fresh))
    conn.commit()
    conn.close()

    bundle = session_scan.read_recent_chats(db, now_utc=NOW_UTC, settle_minutes=20.0)
    # Older settled Bot Chat turn WAS scanned immediately, while fresh tail + brand-new chat wait!
    assert bundle.sessions_scanned == 1
    assert bundle.waiting == 2
    assert "studio insurance invoice" in bundle.digest_text
    assert "quick question right now" not in bundle.digest_text

    # 30 minutes later, the fresh tail in Bot Chat AND the brand-new chat have settled and scan cleanly!
    later = session_scan.read_recent_chats(
        db, marks=bundle.marks, id_marks=bundle.id_marks, now_utc=NOW_UTC + timedelta(minutes=30), settle_minutes=20.0
    )
    assert later.sessions_scanned == 2
    assert "quick question right now" in later.digest_text
    assert "Just started typing" in later.digest_text


# ── 15. Multi-Bot + Inbox/Calendar Open-Item Extraction & High-Cap Sweeps ──────

def test_teammate_bots_and_inbox_calendar_open_item_extraction(tmp_path: Path):
    home = tmp_path / "home"
    main_db = home / "state.db"
    home.mkdir(parents=True)
    mconn = base._make_state_db(main_db)
    mconn.commit()
    mconn.close()

    # Create two watched teammate bots: @mailbot (scheduled report) and @opsbot (1:1 human chat).
    t_old = (NOW_UTC - timedelta(hours=2)).timestamp()
    mail_dir = home / "profiles" / "mailbot"
    mail_dir.mkdir(parents=True)
    b1 = base._make_state_db(mail_dir / "state.db")
    b1.execute("INSERT INTO sessions(id, source, title, hidden, archived, started_at) VALUES ('mb_bc', 'desktop', 'Bot Chat', 1, 0, ?)", (t_old,))
    b1.execute("INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('mb_bc', 'user', ?, ?, 'internal_notification', 1)",
               ('[Cronjob "Inbox Triage" output — scheduled job, not the user.] Check inbox.', t_old))
    b1.execute("INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('mb_bc', 'assistant', ?, ?, '', 1)",
               ("Flagged 2 urgent items: renewal notice from Northstar Hosting due June 15, and Chris is waiting on a signed W-9.", t_old + 5))
    b1.commit()
    b1.close()

    ops_dir = home / "profiles" / "opsbot"
    ops_dir.mkdir(parents=True)
    b2 = base._make_state_db(ops_dir / "state.db")
    b2.execute("INSERT INTO sessions(id, source, title, hidden, archived, started_at) VALUES ('ob_1', 'desktop', 'Quarterly ops', 0, 0, ?)", (t_old,))
    b2.execute("INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('ob_1', 'user', ?, ?, '', 1)",
               ("We still need to approve the Q3 vendor contract before Thursday.", t_old))
    b2.execute("INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES ('ob_1', 'assistant', ?, ?, '', 1)",
               ("Noted — I'll track the Q3 vendor contract approval.", t_old + 5))
    b2.commit()
    b2.close()

    pf_snap = prefetch.PrefetchSnapshot(
        today_events=(prefetch.CalendarEvent(title="Budget sync", start_text="14:00", date_iso="2026-06-10", hour=14),),
        tomorrow_events=(prefetch.CalendarEvent(title="Flight DL 402 ORD to DEN", start_text="07:00", date_iso="2026-06-11", hour=7, location="ORD"),),
        week_events=(
            prefetch.CalendarEvent(title="Budget sync", start_text="14:00", date_iso="2026-06-10", hour=14),
            prefetch.CalendarEvent(title="Flight DL 402 ORD to DEN", start_text="07:00", date_iso="2026-06-11", hour=7, location="ORD"),
        ),
        emails=(
            prefetch.EmailHeader(subject="Reply needed: Lease addendum signature", sender="Taylor <taylor@example.com>", unreplied=True),
            prefetch.EmailHeader(subject="Annual domain renewal due June 14", sender="Registrar <billing@example.com>", unreplied=True),
        ),
        sources_ok=("spark:events:week", "spark:emails:unreplied"),
        fingerprint="inbox_fp_1",
        collected_at=policy.iso_utc(NOW_UTC),
    )

    class _CapturingLlm:
        def __init__(self):
            self.purposes: List[str] = []
            self.payloads: List[str] = []

        def complete_structured(self, *args, **kwargs):
            purpose = kwargs.get("purpose", "")
            self.purposes.append(purpose)
            blocks = kwargs.get("input_blocks") or (args[1] if len(args) > 1 else [])
            text_in = blocks[0]["text"] if blocks else ""
            self.payloads.append(text_in)
            if purpose == "proactive_teammate_bots_scan":
                # Return 8 items to prove the old 5-item cap is lifted!
                loops_out = [
                    {"kind": "commitment", "title": "Review Northstar Hosting renewal notice", "detail": "@mailbot flagged due June 15", "due_at": "2026-06-15T17:00:00Z"},
                    {"kind": "waiting_on", "title": "Send signed W-9 to Chris", "counterparty": "Chris", "detail": "@mailbot triage"},
                    {"kind": "commitment", "title": "Approve Q3 vendor contract", "detail": "@opsbot chat"},
                    {"kind": "follow_up", "title": "Confirm warehouse insurance binder", "detail": "item 4"},
                    {"kind": "follow_up", "title": "Verify quarterly tax filing receipt", "detail": "item 5"},
                    {"kind": "follow_up", "title": "Reply to facilities maintenance quote", "detail": "item 6"},
                    {"kind": "follow_up", "title": "Check prototype shipment customs hold", "detail": "item 7"},
                ]
                return _FakeRes(text=json.dumps({"open_loops": loops_out, "resolved_loop_ids": [], "offers": [], "watches": []}), parsed={"open_loops": loops_out, "resolved_loop_ids": [], "offers": [], "watches": []})
            if purpose == "proactive_inbox_and_calendar_scan":
                loops_out = [
                    {"kind": "follow_up", "title": "Reply to Taylor on lease addendum signature", "counterparty": "Taylor"},
                    {"kind": "commitment", "title": "Renew annual domain before June 14", "due_at": "2026-06-14T17:00:00Z"},
                ]
                w_out = [{"kind": "reply_watch", "label": "Reply to Taylor on lease addendum", "event_at": "2026-06-11T22:00:00Z"}]
                return _FakeRes(text=json.dumps({"open_loops": loops_out, "resolved_loop_ids": [], "offers": [], "watches": w_out}), parsed={"open_loops": loops_out, "resolved_loop_ids": [], "offers": [], "watches": w_out})
            return _FakeRes(text='{"open_loops": [], "resolved_loop_ids": [], "offers": [], "watches": []}', parsed={"open_loops": [], "resolved_loop_ids": [], "offers": [], "watches": []})

    st = ProactiveStore(data_dir=tmp_path / "multi_open", sync_hermes_config=False, state_db_path=main_db)
    st.update_settings({
        "enabled": True,
        "cli_read_enabled": True,
        "watch_bots": ["mailbot", "opsbot"],
        "focus_note": "Replies I owe people, invoices and renewals",
    })
    fake_llm = _CapturingLlm()
    with mock.patch.object(prefetch, "collect", return_value=pf_snap):
        res1 = sweep.run_signal_sweep(
            st, llm=fake_llm, home=home, profile="default",
            trigger="idle_task", now_utc=NOW_UTC, now_local=NOW_UTC.astimezone(CHICAGO),
        )
        assert res1["ran"] is True
        assert res1["bots_scanned"] == 2
        assert res1["inbox_calendar_scanned"] is True
        # Captured ALL 7 teammate items (> old cap of 5!) + 2 inbox items = 9 open items!
        assert res1["loops_captured"] == 9
        open_titles = [lp["title"] for lp in st.list_loops(status="open", limit=30)]
        assert any("Northstar Hosting" in t for t in open_titles)
        assert any("Q3 vendor contract" in t for t in open_titles)
        assert any("lease addendum" in t for t in open_titles)
        # Watches include both deterministic flight from calendar AND reply_watch from LLM!
        w_kinds = {w["kind"] for w in st.list_watches(active_only=True)}
        assert {"flight", "reply_watch"}.issubset(w_kinds)

        # Second idle sweep with NO new bot chats & unchanged inbox fingerprint -> ZERO LLM calls!
        calls_before = len(fake_llm.purposes)
        res2 = sweep.run_signal_sweep(
            st, llm=fake_llm, home=home, profile="default",
            trigger="idle_task", now_utc=NOW_UTC + timedelta(minutes=30), now_local=(NOW_UTC + timedelta(minutes=30)).astimezone(CHICAGO),
        )
        assert len(fake_llm.purposes) == calls_before
        assert res2["bots_scanned"] == 0 and res2["inbox_calendar_scanned"] is False


# ── 16. Broadened High-Precision In-Turn Radar Patterns ────────────────────────

def test_broadened_radar_in_turn_patterns():
    loops = radar.extract_loops_from_text(
        "I need to pay the electric invoice by Friday. "
        "Also gotta reply to Morgan about the lease renewal. "
        "Still waiting to hear back from Summit Roofing on the quote.",
        now=NOW_UTC,
        max_items=5,
    )
    kinds = [lp.kind for lp in loops]
    assert "commitment" in kinds
    assert "follow_up" in kinds
    assert "waiting_on" in kinds
