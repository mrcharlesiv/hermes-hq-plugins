"""A reply that couldn't finish: one alert per chat for the devices that asked for kind "turnError", with the app's own
words and never the reason; a Lock Screen card that ends Failed instead of Done; and silence for a turn the person
stopped, a restart, or an app that never asked.

Invented chats and errors only. Run from the plugin folder, e.g.
``~/.hermes/hermes-agent/venv/bin/python -m pytest -q test_failed_reply.py`` (HERMES_AGENT names another checkout).
"""
import base64
import importlib.util
import json
import os
import secrets
import sqlite3
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import push  # noqa: E402

NOW = 1_800_000_000.0
NOTICE = "Your request was not processed. Send it again if you still want me to carry it out."
WHY = {"error": "HTTP 429: demo-plan limit reached for ivy@example.com", "error_surface": {"code": "rate_limit"}}
ANSWER = "The second hotel is closer to the station and has breakfast."
TODAYS_APP = {"turnDone": True, "approval": True, "outside": False, "input": True}
needs_crypto = pytest.mark.skipif(importlib.util.find_spec("cryptography") is None, reason="cryptography not installed")


class Chats:
    """One bot's state.db in Hermes's shape, and the watcher that reads it."""

    def __init__(self, root, columns=", display_kind TEXT, display_metadata TEXT"):
        self.root, self.path = root, root / "profiles" / "otto" / "state.db"
        self.path.parent.mkdir(parents=True)
        with self.db() as db:
            db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model_config TEXT,"
                       " parent_session_id TEXT, end_reason TEXT, title TEXT)")
            db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT,"
                       f" finish_reason TEXT, tool_calls TEXT, timestamp REAL, message_uid TEXT{columns})")
            db.execute("INSERT INTO sessions (id, source) VALUES ('chat', 'tui')")
        self.sent, self.cards, self.at = [], [], NOW
        self.watcher = self.watch()

    def db(self):
        return sqlite3.connect(self.path)

    def watch(self):
        watcher = push.ReplyWatcher(self.root, self.sent.append, sender=lambda p: "Otto", clock=lambda: 100.0,
                                    turn_ended=lambda p, s: self.cards.append((s, "done")))
        watcher.turn_failed = lambda p, s: self.cards.append((s, "failed"))
        watcher.poll()
        return watcher

    def row(self, role, text, session="chat", **values):
        self.at += 0.5  # two failures say the same words, never at the same moment
        values = {"session_id": session, "role": role, "content": text, "timestamp": self.at,
                  "message_uid": secrets.token_hex(8), **values}
        with self.db() as db:
            return db.execute(f"INSERT INTO messages ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                              tuple(values.values())).lastrowid

    def failure(self, session="chat", why=WHY, **values):
        why = json.dumps(why) if isinstance(why, dict) else why
        return self.row("assistant", NOTICE, session, display_kind="failed_turn", display_metadata=why, **values)

    def reply(self, text=ANSWER, session="chat", **values):
        return self.row("assistant", text, session, finish_reason="stop", **values)

    def poll(self):
        """What this pass alerted, as (kind, chat)."""
        self.sent.clear()
        self.cards.clear()
        self.watcher.poll()
        return [(item.kind, item.session) for item in self.sent]


@pytest.fixture(autouse=True)
def wall(monkeypatch):
    monkeypatch.setattr(push.time, "time", lambda: NOW)


@pytest.fixture
def chats(tmp_path):
    return Chats(tmp_path / "hermes")


# ---------------------------------------------------------------------------
# Which rows alert
# ---------------------------------------------------------------------------

def test_a_reply_that_fails_alerts_once(chats):
    chats.row("user", "Compare the two hotels")
    row_id = chats.failure()
    assert chats.poll() == [("turnError", "chat")]
    assert (chats.sent[0].profile, chats.sent[0].sender, chats.sent[0].message_id) == ("otto", "Otto", row_id)
    assert chats.cards == [("chat", "failed")]
    assert chats.poll() == [] and chats.cards == []
    chats.watcher = chats.watch()  # the server restarted: nothing from before it alerts again
    assert chats.poll() == []


def test_the_reason_never_leaves_the_computer(chats):
    chats.failure()
    chats.poll()
    for previews in (True, False):
        sent = json.dumps(chats.sent[0].payload(previews))
        assert "429" not in sent and "demo-plan" not in sent and "example.com" not in sent and NOTICE not in sent


@pytest.mark.parametrize("why", [None, "", "{}", "[]", "not json", {"error": "", "error_surface": None}])
def test_a_turn_the_person_stopped_or_a_restart_cut_off_stays_silent(chats, why):
    chats.failure(why=why)
    assert chats.poll() == [] and chats.cards == []


def test_only_the_chats_that_get_reply_alerts(chats):
    with chats.db() as db:
        db.executemany("INSERT INTO sessions (id, source, model_config) VALUES (?, ?, ?)",
                       [("job", "cron", None), ("helper", "subagent", None), ("tg", "telegram", None),
                        ("delegate", "tui", json.dumps({"_delegate_from": "chat"}))])
    for session in ("job", "helper", "delegate", "tg"):
        chats.failure(session)
    assert chats.poll() == [("turnError", "tg")]
    assert chats.sent[0].outside == "telegram"  # only for a device that asked for Outside Chats too


def test_a_turn_another_bot_asked_for_stays_silent(chats):
    chats.row("user", "[Message from agent 'juno'] Status of the cleanup item, please.")
    chats.failure()
    assert chats.poll() == []


def test_a_copy_written_by_compaction_is_not_a_new_failure(chats):
    chats.failure(message_uid="uid-a")
    assert chats.poll() == [("turnError", "chat")]
    chats.failure(message_uid="uid-a")
    assert chats.poll() == [] and chats.cards == []


def test_a_failure_and_a_reply_in_the_same_pass(chats):
    chats.failure()
    chats.reply()  # the retry worked: only the reply is news
    assert chats.poll() == [("turnDone", "chat")] and chats.cards == [("chat", "done")]
    chats.reply("The first one has a pool.")
    chats.failure()  # the next message in line failed at once: an app that never asked for failures still hears the reply
    assert chats.poll() == [("turnDone", "chat"), ("turnError", "chat")] and chats.cards == [("chat", "failed")]


def test_the_same_answer_after_a_failure_is_news(chats):
    chats.reply()
    assert chats.poll() == [("turnDone", "chat")]
    chats.failure()
    assert chats.poll() == [("turnError", "chat")]
    chats.reply()  # word for word the reply before it, which alone would count as a repeat
    assert chats.poll() == [("turnDone", "chat")]


def test_an_older_hermes_without_the_notice_alerts_replies_as_before(tmp_path):
    chats = Chats(tmp_path / "old", columns="")
    chats.reply()
    assert chats.poll() == [("turnDone", "chat")]


def test_hermes_marks_a_failure_and_not_a_stop(chats, monkeypatch):
    """Hermes's own closer decides what the row holds; the watcher reads the row it made."""
    monkeypatch.syspath_prepend(os.environ.get("HERMES_AGENT", os.path.expanduser("~/.hermes/hermes-agent")))
    loop = pytest.importorskip("agent.conversation_loop")
    store = types.SimpleNamespace(latest_conversation_role=lambda session: "user")

    def flush(messages):
        why = messages[-1].get("display_metadata")
        chats.row("assistant", messages[-1]["content"], display_kind=messages[-1]["display_kind"],
                  display_metadata=json.dumps(why) if why else None)

    agent = types.SimpleNamespace(_session_db=store, session_id="chat", provider="demo", model="demo",
                                  _flush_messages_to_session_db=flush)
    turn = {"completed": False, "messages": [{"role": "user", "content": "Compare the two hotels"}]}
    loop._close_durable_failed_turn(agent, {**turn, "interrupted": True, "messages": list(turn["messages"])})
    assert chats.poll() == []
    loop._close_durable_failed_turn(agent, {**turn, "failed": True, "failure_reason": "rate_limit",
                                            "error": WHY["error"], "messages": list(turn["messages"])})
    assert chats.poll() == [("turnError", "chat")]


# ---------------------------------------------------------------------------
# The words, and one alert per chat
# ---------------------------------------------------------------------------

def test_the_apps_own_words():
    alert = push.alert_copy.alert
    assert alert("turnError", "Otto", "why") == {"title": "Otto", "body": "Couldn’t finish this reply"}
    assert alert("turnError", "") == {"title": "Reply failed", "body": "Couldn’t finish this reply"}
    assert alert("turnError", "Otto", "why", previews=False) == {"body": "Otto couldn’t finish a reply"}
    assert alert("turnError", "", previews=False) == {"body": "A reply couldn’t finish"}


@needs_crypto
def test_a_failure_and_the_reply_after_it_are_one_alert():
    failed, reply = (push.Push(kind, session="chat", profile="otto") for kind in ("turnError", "turnDone"))
    for seal in ("", base64.b64encode(bytes(range(32))).decode()):
        device = push.Device("phone-0001", "t", "production", push.TOPIC, "*", {}, True, seal)
        assert failed.for_device(device)[1] == reply.for_device(device)[1]
        assert failed.for_device(device)[1] != push.Push("turnError", session="other").for_device(device)[1]


# ---------------------------------------------------------------------------
# Who gets it
# ---------------------------------------------------------------------------

class Phones:
    """A dispatcher and its devices; ``down`` makes the next send to a device fail for a moment."""

    def __init__(self, root, **devices):
        self.root, self.store, self.clock = root, push.Store(root / "devices.db"), 1000.0
        self.sent, self.down = [], set()
        for name, kinds in devices.items():
            self.store.upsert(push.registration(f"{name}-000001", secrets.token_hex(32), "production", push.TOPIC, "*", kinds))
        self.dispatcher = push.Dispatcher(self.store, sender_factory=lambda: self, clock=lambda: self.clock)
        self.dispatcher.lineage = types.SimpleNamespace(info=lambda profile, session: ("", frozenset()))

    def send(self, device, item):
        name = device.device_id.split("-")[0]
        if name in self.down:
            self.down.remove(name)
            raise push.DeliveryError("503", "Relay 503", transient=True)
        self.sent.append((name, item.kind))

    def deliver(self, kind, session="chat"):
        self.sent.clear()
        self.dispatcher.deliver(push.Push(kind, session=session, profile="otto", message_id=7))
        return sorted(self.sent)

    def later(self, seconds):
        self.sent.clear()
        self.clock += seconds
        self.dispatcher.retry_due()
        return sorted(self.sent)


def test_only_devices_that_asked_get_it(tmp_path):
    phones = Phones(tmp_path, today=TODAYS_APP, bare={}, off={**TODAYS_APP, "turnError": False},
                    phone={**TODAYS_APP, "turnError": True}, pad={**TODAYS_APP, "turnError": True})
    assert phones.deliver("turnError") == [("pad", "turnError"), ("phone", "turnError")]
    assert len(phones.deliver("turnDone")) == 5  # replies as before
    assert "turnError" in push.status_body(tmp_path, None)["kinds"]  # how an app knows it may ask


def test_a_chat_on_screen_or_a_person_at_the_desktop_keeps_it_quiet(tmp_path):
    phones = Phones(tmp_path, phone={"turnError": True})
    push.set_viewing(tmp_path, "desktop-01", "chat", "otto")
    assert phones.deliver("turnError") == []
    assert phones.deliver("turnError", session="other") == [("phone", "turnError")]
    push.set_viewing(tmp_path, "desktop-01", "*", "*")
    assert phones.deliver("turnError", session="other") == []


def test_reading_it_on_one_device_clears_it_from_the_others(tmp_path):
    phones = Phones(tmp_path, phone={"turnError": True}, pad={"turnError": True})
    phones.deliver("turnError")
    told = []
    push.set_viewing(tmp_path, "pad-000001", "chat", "otto", submit=told.append)
    assert [(item.kind, item.session, item.skip, item.through_id) for item in told] == [("read", "chat", "pad-000001", 7)]


def test_a_burst_guard_never_holds_back_the_reply_after_a_failure(tmp_path, monkeypatch):
    phones = Phones(tmp_path, phone={"turnError": True})
    monkeypatch.setattr(phones.dispatcher, "_run", lambda: None)
    for kind in ("turnError", "turnError", "turnDone", "turnDone"):
        phones.dispatcher.submit(push.Push(kind, session="chat", profile="otto"))
    queued = [phones.dispatcher.queue.get_nowait()[2].kind for _ in range(phones.dispatcher.queue.qsize())]
    assert queued == ["turnError", "turnDone"]


def test_a_failure_sent_late_never_covers_the_reply_after_it(tmp_path):
    phones = Phones(tmp_path, phone={"turnError": True}, pad={"turnError": True})
    phones.down = {"phone"}
    assert phones.deliver("turnError") == [("pad", "turnError")]
    phones.down = {"phone"}
    phones.deliver("turnError", session="other")
    assert phones.deliver("turnDone") == [("pad", "turnDone"), ("phone", "turnDone")]
    assert phones.later(3) == [("phone", "turnError")] and phones.later(300) == []  # the other chat's only


def test_a_reply_still_to_be_sent_survives_a_failure(tmp_path):
    phones = Phones(tmp_path, today=TODAYS_APP)
    phones.down = {"today"}
    assert phones.deliver("turnDone") == []
    assert phones.deliver("turnError") == []  # not asked for
    assert phones.later(3) == [("today", "turnDone")]


def test_a_failure_too_old_to_matter_is_dropped(tmp_path):
    phones = Phones(tmp_path, phone={"turnError": True})
    phones.down = {"phone"}
    phones.deliver("turnError")
    assert phones.later(push.REPLY_MAX_AGE + 1) == []


# ---------------------------------------------------------------------------
# The Lock Screen card
# ---------------------------------------------------------------------------

@pytest.fixture
def card(tmp_path):
    """A card for "chat" on one phone: end it, and read the phases it was sent."""
    store = push.Store(tmp_path / "devices.db")
    store.upsert(push.Device("phone-0001", "ab" * 32, "production", push.TOPIC, "*", {}, True, ""))
    store.put_live(push.LiveRow("phone-0001", "card-1", "cd" * 80, "otto", "chat", 800_000_000.0,
                                push.live_steps.Trail("searching the web", [], 1), NOW))
    clock, sent, failing = [NOW], [], []

    def send_live(device, token, payload, priority, expires=None):
        if failing:
            raise failing.pop()
        sent.append((payload["aps"]["event"], payload["aps"]["content-state"]["phase"], priority))

    feed = push.LiveFeed(lambda: store, sender_factory=lambda: types.SimpleNamespace(send_live=send_live),
                         clock=lambda: clock[0], lineage=push.Lineage(lambda: tmp_path / "hermes"))
    return types.SimpleNamespace(feed=feed, clock=clock, sent=sent, failing=failing)


@pytest.mark.parametrize("how, phase", [({"failed": True}, "failed"), ({}, "done")])
def test_the_card_and_its_second_copy_say_how_the_turn_ended(card, how, phase):
    card.feed.on_end("chat", "otto", **how)
    card.clock[0] += push.LIVE_END_AGAIN_S
    card.feed.flush()
    assert card.sent == [("end", phase, 10), ("end", phase, 5)]


def test_an_end_tried_again_still_says_failed(card):
    card.failing.append(push.DeliveryError("503", "Relay 503", transient=True))
    card.feed.on_end("chat", "otto", failed=True)
    card.clock[0] += push.RETRY_DELAYS[0]
    card.feed.flush()
    assert card.sent == [("end", "failed", 10)]


def test_the_servers_watcher_ends_the_card_as_failed(tmp_path, monkeypatch):
    """Where no hook ran in the turn's own process (a bot without this add-on), the watcher tells the feed."""
    ended, made = [], {}
    monkeypatch.setattr(push, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(push, "_watcher_started", False)
    monkeypatch.setattr(push, "LiveFeed", lambda *a, **kw: types.SimpleNamespace(
        ended=lambda session, profile, failed=False: ended.append((session, profile, failed))))
    monkeypatch.setattr(push, "ReplyWatcher", lambda *a, **kw: made.update(kw) or types.SimpleNamespace(run=lambda: None))
    monkeypatch.setattr(push, "TasksWatcher", lambda *a: types.SimpleNamespace(run=lambda: None))
    assert push.start_reply_watcher(tmp_path)
    made["turn_failed"]("otto", "chat")
    made["turn_ended"]("otto", "chat")
    assert ended == [("chat", "otto", True), ("chat", "otto", False)]
