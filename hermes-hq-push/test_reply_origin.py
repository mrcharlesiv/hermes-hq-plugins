"""Reply alerts follow the app the chat was last typed in (``hermes_hq.reply_alerts: app``).

A turn's prompt is recorded by Hermes in ``session_admissions`` with the client that sent it
(``payload_json.surface_v1.client.name``: ``hermes-hq-ios``, ``hermes-hq-mac``, ``hermes-desktop``...), and the user
row it becomes carries that admission's id (``messages.platform_message_id``). With the setting on, a reply alerts only
when the last typed turn of its chat came from Hermes HQ; a turn nobody typed (a scheduled job, a background result)
follows the last typed one. Anything the plugin can't place still alerts. Run from the plugin folder:
``~/.hermes/hermes-agent/venv/bin/python -m pytest -q test_reply_origin.py``.
"""
import json
import sqlite3

import pytest

import push

HQ_IOS, HQ_MAC, DESKTOP = "hermes-hq-ios", "hermes-hq-mac", "hermes-desktop"


def make_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("create table if not exists sessions (id text primary key, source text, model_config text, title text)")
        db.execute("create table if not exists messages (id integer primary key, session_id text, role text,"
                   " content text, finish_reason text, tool_calls text, platform_message_id text,"
                   " display_metadata text)")
        db.execute("create table if not exists session_admissions (seq integer primary key autoincrement,"
                   " admission_id text unique, request_id text, target_session_id text, payload_json text)")
        db.execute("insert or ignore into sessions (id, source) values ('chat', 'local')")
        db.execute("insert or ignore into sessions (id, source) values ('other', 'local')")


class Chat:
    """A fake profile state.db written turn by turn, as the gateway does."""

    def __init__(self, tmp_path, mode="app"):
        self.path = tmp_path / "hermes" / "state.db"
        make_db(self.path)
        self.n = 0
        self.sent = []
        self.watcher = push.ReplyWatcher(tmp_path / "hermes", self.sent.append, sender=lambda p: p,
                                         reply_alerts=lambda: mode)
        self.watcher.poll()

    def typed(self, text, client, session="chat", link="id", stored=None):
        """A prompt typed in `client` (None: a machine turn's admission with no client)."""
        self.n += 1
        admission, request = f"adm{self.n}", f"req{self.n}"
        payload = {"text": text}
        if client:
            payload["surface_v1"] = {"client": {"kind": "x", "name": client, "version": "1"}}
        with sqlite3.connect(self.path) as db:
            db.execute("insert into session_admissions (admission_id, request_id, target_session_id, payload_json)"
                       " values (?, ?, ?, ?)", (admission, request, session, json.dumps(payload)))
            pmid = admission if link == "id" else None
            meta = json.dumps({"submission_id": request}) if link == "request" else None
            db.execute("insert into messages (session_id, role, content, platform_message_id, display_metadata)"
                       " values (?, 'user', ?, ?, ?)", (session, stored if stored is not None else text, pmid, meta))

    def unrecorded(self, text, session="chat"):
        """A user row with no admission at all (an older surface)."""
        with sqlite3.connect(self.path) as db:
            db.execute("insert into messages (session_id, role, content) values (?, 'user', ?)", (session, text))

    def reply(self, text, session="chat"):
        with sqlite3.connect(self.path) as db:
            db.execute("insert into messages (session_id, role, content, finish_reason) values (?, 'assistant', ?, 'stop')",
                       (session, text))
        before = len(self.sent)
        self.watcher.poll()
        return [p.text for p in self.sent[before:]]


def test_a_reply_to_the_app_alerts(tmp_path):
    chat = Chat(tmp_path)
    chat.typed("Status?", HQ_IOS)
    assert chat.reply("All good.") == ["All good."]


def test_a_reply_to_the_desktop_does_not(tmp_path):
    chat = Chat(tmp_path)
    chat.typed("Status?", DESKTOP)
    assert chat.reply("All good.") == []


def test_the_mac_app_counts_as_the_app(tmp_path):
    chat = Chat(tmp_path)
    chat.typed("Status?", HQ_MAC)
    assert chat.reply("All good.") == ["All good."]


def test_desktop_then_app_alerts_from_the_switch(tmp_path):
    chat = Chat(tmp_path)
    chat.typed("Start here", DESKTOP)
    assert chat.reply("Started.") == []
    chat.typed("Now from my phone", HQ_IOS)
    assert chat.reply("Carrying on.") == ["Carrying on."]


def test_app_then_desktop_goes_quiet_from_the_switch(tmp_path):
    chat = Chat(tmp_path)
    chat.typed("Start here", HQ_IOS)
    assert chat.reply("Started.") == ["Started."]
    chat.typed("Back at my desk", DESKTOP)
    assert chat.reply("Carrying on.") == []
    chat.typed("And more", DESKTOP)
    assert chat.reply("Still going.") == []


@pytest.mark.parametrize("last, alerts", [(HQ_IOS, True), (DESKTOP, False)])
def test_a_machine_turn_follows_the_last_typed_app(tmp_path, last, alerts):
    chat = Chat(tmp_path)
    chat.typed("Watch this job", last)
    chat.reply("Watching.")
    chat.typed('[Cronjob "check" output — scheduled job, not the user.] all fine', None)
    assert chat.reply("The job is fine.") == (["The job is fine."] if alerts else [])


def test_a_background_result_without_an_admission_follows_too(tmp_path):
    chat = Chat(tmp_path)
    chat.typed("Run the build", DESKTOP)
    chat.reply("Started it.")
    chat.unrecorded("[IMPORTANT: Background process proc_1 completed (exit code 0).]")
    assert chat.reply("Build passed.") == []


def test_a_request_id_link_is_followed(tmp_path):
    chat = Chat(tmp_path)
    chat.typed("Status?", DESKTOP, link="request")
    assert chat.reply("All good.") == []


def test_a_text_match_is_the_last_resort(tmp_path):
    chat = Chat(tmp_path)
    chat.typed("What is this?", DESKTOP, link=None, stored="What is this?\n@image:/tmp/x.png")
    assert chat.reply("A cat.") == []


def test_a_prefix_that_is_not_the_whole_line_does_not_match(tmp_path):
    chat = Chat(tmp_path)
    chat.typed("ok", DESKTOP, link=None, stored="okay, try the other one")
    assert chat.reply("Trying.") == ["Trying."]  # unplaced: alerts as before


def test_an_unplaced_typed_turn_still_alerts(tmp_path):
    chat = Chat(tmp_path)
    chat.typed("Earlier", DESKTOP)
    chat.reply("Noted.")
    chat.unrecorded("Typed somewhere Hermes kept no record of")
    assert chat.reply("Answer.") == ["Answer."]


def test_a_chat_never_typed_in_still_alerts(tmp_path):
    chat = Chat(tmp_path)
    chat.typed('[Cronjob "x" output — scheduled job, not the user.]', None)
    assert chat.reply("Report.") == ["Report."]


def test_other_chats_do_not_lend_their_app(tmp_path):
    chat = Chat(tmp_path)
    chat.typed("Phone chat", HQ_IOS, session="other")
    chat.reply("Hi.", session="other")
    chat.typed("Desk chat", DESKTOP)
    assert chat.reply("Hello.") == []


def test_off_by_default_every_reply_alerts(tmp_path):
    chat = Chat(tmp_path, mode="all")
    chat.typed("Status?", DESKTOP)
    assert chat.reply("All good.") == ["All good."]


def test_a_database_without_admissions_alerts_as_before(tmp_path):
    path = tmp_path / "hermes" / "state.db"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as db:
        db.execute("create table sessions (id text primary key, source text, model_config text)")
        db.execute("create table messages (id integer primary key, session_id text, role text, content text,"
                   " finish_reason text, tool_calls text)")
        db.execute("insert into sessions (id, source) values ('chat', 'desktop')")
    sent = []
    watcher = push.ReplyWatcher(tmp_path / "hermes", sent.append, sender=lambda p: p, reply_alerts=lambda: "app")
    watcher.poll()
    with sqlite3.connect(path) as db:
        db.execute("insert into messages (session_id, role, content) values ('chat', 'user', 'hi')")
        db.execute("insert into messages (session_id, role, content, finish_reason) values ('chat', 'assistant', 'yo', 'stop')")
    watcher.poll()
    assert [p.text for p in sent] == ["yo"]


@pytest.mark.parametrize("raw, mode", [("app", "app"), ("APP", "app"), (" app ", "app"), ("all", "all"),
                                       ("", "all"), (None, "all"), ("nonsense", "all")])
def test_the_setting_reads_safely(raw, mode):
    assert push.reply_alerts_mode(raw) == mode
