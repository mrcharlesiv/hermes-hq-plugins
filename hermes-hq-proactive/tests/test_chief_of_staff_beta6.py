"""0.6.0-beta.6: one voice for every bot, the work done before speaking, no chat echo, no silent morning.

All fixtures use made-up stand-ins only.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import test_stress_060 as base

packet = base.packet
deck = base.deck
session_scan = base.session_scan
ProactiveStore = base.ProactiveStore
NOW = base.NOW_UTC
sweep = base.pkg.sweep


def _chat(db: Path, rows, *, source: str = "desktop", title: str = "Bot Chat", sid: str = "chat_1"):
    """rows: (role, text, minutes_ago, display_kind)."""
    conn = base._make_state_db(db) if not db.exists() else __import__("sqlite3").connect(str(db))
    start = (NOW - timedelta(hours=20)).timestamp()
    conn.execute(
        "INSERT INTO sessions(id, source, title, hidden, archived, started_at) VALUES (?, ?, ?, 1, 0, ?)",
        (sid, source, title, start),
    )
    for role, text, minutes_ago, kind in rows:
        conn.execute(
            "INSERT INTO messages(session_id, role, content, timestamp, display_kind, active) VALUES (?, ?, ?, ?, ?, 1)",
            (sid, role, text, (NOW - timedelta(minutes=minutes_ago)).timestamp(), kind),
        )
    conn.commit()
    conn.close()


JOB_NOTICE = '[Cronjob "Mail sweep" output — scheduled job, not the user. Review it.]\n\n3 threads need a reply.'
REPORT = "Three threads need a reply today: the venue contract, the shelving quote and the school form."
SINCE = (NOW - timedelta(hours=24)).timestamp()


def test_a_report_nobody_answered_is_picked_up(tmp_path):
    db = tmp_path / "state.db"
    _chat(db, [
        ("user", JOB_NOTICE, 300, "internal_notification"),
        ("assistant", REPORT, 299, ""),
    ])
    found = session_scan.read_unanswered_reports(db, since_ts=SINCE)
    assert [(r.job, r.text) for r in found] == [("Mail sweep", REPORT)]


def test_a_reply_to_another_bot_or_a_voice_question_is_not_a_report(tmp_path):
    db = tmp_path / "state.db"
    _chat(db, [
        ("user", "Message from 🤖 otto (@otto): Own the shelving quote and tell me where it stands.", 300, "internal_notification"),
        ("assistant", "The shelving quote is still with Acme. I asked again this morning and will tell you.", 299, ""),
        ("user", "Can you put peroxide on the fake garland?", 200, "internal_notification"),
        ("assistant", "Yes, drugstore peroxide is usually fine on plastic garland, but test a small spot.", 199, ""),
    ])
    assert session_scan.read_unanswered_reports(db, since_ts=SINCE) == []


def test_a_notice_in_the_middle_of_a_job_turn_does_not_lose_the_report(tmp_path):
    db = tmp_path / "state.db"
    _chat(db, [
        ("user", JOB_NOTICE, 300, "internal_notification"),
        ("user", "[CONTEXT COMPACTION — REFERENCE ONLY] Earlier turns were compacted into the summary below.", 299, ""),
        ("user", "[IMPORTANT: Background process proc_1 completed normally (exit code 0).]", 298, "process_complete"),
        ("assistant", REPORT, 297, ""),
        # Another bot writes in afterwards: its answer is not news, and the report still stands.
        ("user", "Message from 🤖 otto (@otto): Anything on the venue?", 200, "internal_notification"),
        ("assistant", "Nothing new on the venue since the contract went out on Monday.", 199, ""),
    ])
    found = session_scan.read_unanswered_reports(db, since_ts=SINCE)
    assert [r.text for r in found] == [REPORT]


def test_a_reply_to_what_the_owner_typed_is_not_a_report(tmp_path):
    db = tmp_path / "state.db"
    _chat(db, [
        ("user", "What is on my plate for the venue?", 300, ""),
        ("assistant", "The venue contract is waiting on your signature and the deposit is due Friday.", 299, ""),
    ])
    assert session_scan.read_unanswered_reports(db, since_ts=SINCE) == []


def test_a_report_the_owner_answered_is_dropped(tmp_path):
    db = tmp_path / "state.db"
    _chat(db, [
        ("user", JOB_NOTICE, 300, "internal_notification"),
        ("assistant", REPORT, 299, ""),
        ("user", "Thanks, do the first one.", 200, ""),
        ("assistant", "Done. I drafted the reply to the venue for you to look over.", 199, ""),
    ])
    assert session_scan.read_unanswered_reports(db, since_ts=SINCE) == []


def test_silent_short_and_job_only_chats_are_not_reports(tmp_path):
    db = tmp_path / "state.db"
    _chat(db, [
        ("user", JOB_NOTICE, 300, "internal_notification"),
        ("assistant", "[SILENT]", 299, ""),
        ("user", JOB_NOTICE, 200, "internal_notification"),
        ("assistant", "All clear.", 199, ""),
    ])
    _chat(db, [("user", JOB_NOTICE, 100, ""), ("assistant", REPORT, 99, "")], source="cron", title="Mail sweep", sid="job_1")
    assert session_scan.read_unanswered_reports(db, since_ts=SINCE) == []


def test_only_the_newest_report_of_a_chat_and_only_inside_the_window(tmp_path):
    db = tmp_path / "state.db"
    older = "Yesterday's sweep: two invoices are waiting for your approval before Friday."
    _chat(db, [
        ("user", JOB_NOTICE, 60 * 30, "internal_notification"),
        ("assistant", "A report from before the window that should never come back up.", 60 * 30 - 1, ""),
        ("user", JOB_NOTICE, 600, "internal_notification"),
        ("assistant", older, 599, ""),
        ("user", JOB_NOTICE, 300, "internal_notification"),
        ("assistant", REPORT, 299, ""),
    ])
    assert [r.text for r in session_scan.read_unanswered_reports(db, since_ts=SINCE)] == [REPORT]


def _home_with_bots(tmp_path: Path, names) -> Path:
    home = tmp_path / "root"
    (home / "profiles").mkdir(parents=True)
    base._make_state_db(home / "state.db").close()
    for name in names:
        (home / "profiles" / name).mkdir()
        base._make_state_db(home / "profiles" / name / "state.db").close()
    (home / "profiles" / ".deleted").mkdir()
    (home / "profiles" / "empty").mkdir()
    return home


def test_main_bot_reads_every_other_bot_unless_told_otherwise(tmp_path):
    home = _home_with_bots(tmp_path, ["otto", "wren", "ivy"])
    assert packet.watched_bots({}, "default", home) == ["ivy", "otto", "wren"]
    # Names the user picked win, and never include the bot itself.
    assert packet.watched_bots({"watch_bots": ["wren", "default"]}, "default", home) == ["wren"]
    # Switched off, or a bot that is not the main one: only itself.
    assert packet.watched_bots({"watch_all_bots": False}, "default", home) == []
    assert packet.watched_bots({}, "otto", home) == []
    assert packet.watched_bots({"watch_bots": ["ivy"]}, "otto", home) == ["ivy"]
    assert packet.watched_bots({}, "default", None) == []


def test_morning_packet_carries_teammate_news_and_counts_who_was_read(tmp_path):
    home = _home_with_bots(tmp_path, ["ivy", "otto", "wren"])
    (home / "profiles" / "ivy" / "state.db").unlink()
    _chat(home / "profiles" / "ivy" / "state.db", [
        ("user", JOB_NOTICE, 300, "internal_notification"),
        ("assistant", REPORT + " token sk-ant-" + "api03-SECRETTOKEN123456789012345", 299, ""),
    ])
    tdb = tmp_path / "tasks.db"
    base._make_tasks_db(tdb).close()
    st = ProactiveStore(data_dir=tmp_path / "data", sync_hermes_config=False, state_db_path=home / "state.db")
    st.update_settings({"enabled": True})

    pkt = packet.build(st, slot="morning", home=home, tasks_db_path=tdb, now_utc=NOW)
    assert pkt.bots_read == ("ivy", "otto", "wren")
    assert [b.bot for b in pkt.other_bots] == ["ivy"] and pkt.other_bots[0].reports
    assert pkt.is_quiet() is False
    assert pkt.to_summary_dict()["counts"]["bots_read"] == 3

    text = pkt.render()
    assert "Teammate bots already read for you (3): ivy, otto, wren" in text
    assert "News from teammate bots" in text and "@ivy: reported after its own scheduled job, no reply from the user yet: [Mail sweep] " in text
    assert "venue contract" in text and "SECRETTOKEN" not in text

    ctx = packet.render_checkin_context(pkt, settings=st.get_settings(), deck_cards=True)
    assert "TEAMMATE BOTS" in ctx and "3 other bots" in ctx

    # Later looks only carry what is new since the last check-in.
    ck = st.open_checkin(slot="morning", local_date="2026-06-10", trigger="cron", session_id="s", turn_id="t",
                         packet_chars=0, packet_summary={}, now=NOW - timedelta(minutes=30))
    st.finish_checkin(ck["id"], outcome="said", tool_calls=0, blocked_calls=0, now=NOW - timedelta(minutes=20))
    later = packet.build(st, slot="midday", home=home, tasks_db_path=tdb, now_utc=NOW)
    assert later.bots_read == ("ivy", "otto", "wren") and later.other_bots == ()


def test_morning_rules_do_the_work_and_never_go_silent():
    morning = deck.checkin_instructions(slot="morning", bots_read=4, has_sources=True)
    assert "[SILENT]" not in morning
    assert "Nothing needs you today. I checked your mail and calendar, your chats and tasks and 4 other bots." in morning
    for must in ("DO THE WORK BEFORE YOU SPEAK", "AT MOST 3 items", "NEVER repeat back", "five kinds of thing", "TEAMMATE BOTS"):
        assert must in morning, must
    assert "0 to 3 cards" in morning and "go-ahead" in morning

    # No other bots and no connected apps: it only claims what it read.
    alone = deck.checkin_instructions(slot="morning", bots_read=0, has_sources=False, scout_tools=False)
    assert "I checked your chats and tasks.'" in alone and "TEAMMATE BOTS" not in alone and "mail" not in alone.split("IF NOTHING")[1]

    # The all-clear line can be switched off, and midday still stays silent when nothing is new.
    assert "[SILENT]" in deck.checkin_instructions(slot="morning", all_clear=False)
    midday = deck.checkin_instructions(slot="midday")
    assert "[SILENT]" in midday and "Nothing needs you" not in midday and "DO THE WORK BEFORE YOU SPEAK" in midday


def test_all_clear_line_is_recognised():
    assert deck.is_all_clear("Nothing needs you today. I checked your mail and calendar and 4 other bots.")
    assert deck.is_all_clear("  nothing needs you today.\n")
    assert not deck.is_all_clear("Good morning. Two things need you today.")
    assert not deck.is_all_clear("")
    assert not deck.is_all_clear("Nothing needs you today. " + "But here is a long story. " * 20)


def test_all_clear_is_recorded_and_keeps_queued_finds(tmp_path):
    ctx = base._FakeCtx(tmp_path / "data")
    db = tmp_path / "state.db"
    _chat(db, [("user", "Morning.", 600, "")])
    st = ProactiveStore(data_dir=tmp_path / "data", sync_hermes_config=False, state_db_path=db)
    st.update_settings({"enabled": True})
    import unittest.mock as mock

    with mock.patch.object(ProactiveStore, "resolve_state_db_path", lambda self: db):
        base.pkg.register(ctx)
        pre_llm = ctx.hooks["pre_llm_call"][0]
        post_llm = ctx.hooks["post_llm_call"][0]
        marker = base.turns.checkin_envelope("morning")
        res = pre_llm(user_message=marker, session_id="chat_1", turn_id="t1", platform="desktop")
        assert res is not None and "Nothing needs you today" in res["context"]
        post_llm(user_message=marker, session_id="chat_1", turn_id="t1",
                 assistant_response="Nothing needs you today. I checked your chats and tasks.")
        assert st.list_checkins(limit=1)[0]["outcome"] == "all_clear"

        # A real brief, or a deck call, is never mistaken for the all-clear. (0.8: a second scheduled
        # morning the same day is held by the once-a-day guard, so this one is "Check In Now".)
        manual = base.turns.checkin_envelope("manual")
        res = pre_llm(user_message=manual, session_id="chat_1", turn_id="t2", platform="desktop")
        post_llm(user_message=manual, session_id="chat_1", turn_id="t2",
                 assistant_response="Good morning. The venue contract needs your signature by Friday.")
        assert st.list_checkins(limit=1)[0]["outcome"] == "said"


def test_chat_reading_no_longer_repeats_the_chat_back(tmp_path):
    st = ProactiveStore(data_dir=tmp_path / "data", sync_hermes_config=False)
    st.update_settings({"enabled": True})
    out = sweep._new_scan_result()
    answer = {
        "open_loops": [{"kind": "waiting_on", "title": "Wait for the shelving quote", "owner": "external"}],
        "resolved_loop_ids": [],
        "offers": [
            {"category": "next_step", "title": "Check the shelving sizes", "summary": "Look up the three sizes that were discussed."},
            {"category": "follow_up", "title": "Compare the two venues", "summary": "Line up price and parking for both.", "urgent": False},
        ],
    }
    sweep._apply_scan_answer(st, answer, [], out, radar_on=True, trigger="idle_task", now_utc=NOW,
                             now_local=NOW, inbox=None, door=None)
    # The open item is kept; neither next step becomes a find.
    assert out["loops_captured"] == 1 and out["offers_created"] == [] and out["echoes_skipped"] == 2
    assert st.list_offers(limit=10) == []


def test_new_settings_default_on_and_can_be_switched_off(tmp_path):
    st = ProactiveStore(data_dir=tmp_path / "data", sync_hermes_config=False)
    cfg = st.get_settings()
    assert cfg["watch_all_bots"] is True and cfg["morning_all_clear"] is True
    cfg = st.update_settings({"watch_all_bots": 0, "morning_all_clear": False})
    assert cfg["watch_all_bots"] is False and cfg["morning_all_clear"] is False


def test_what_the_owner_told_a_teammate_drops_file_paths_and_one_word_answers():
    assert packet._said_line('MEDIA:"/Users/me/attachments/voice-memo-1.m4a" Voice memo transcript: Ask the '
                             'venue whether Saturday still works') == "Ask the venue whether Saturday still works"
    assert packet._said_line("Go") == "" and packet._said_line("Yeah") == ""
    long = packet._said_line("word " * 80)
    assert len(long) <= 140 and long.endswith("…")
