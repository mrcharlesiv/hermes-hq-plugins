"""A question nobody answered in time: its alert stays, quietly, because the card in the chat still takes an answer
(Answer Now). It goes once the chat is opened or written in, or the bot asks something new there. Approvals, passwords,
logins and codes, and questions that were answered or cancelled, are withdrawn as before.

Invented chats only. Run from the plugin folder, e.g.
``~/.hermes/hermes-agent/venv/bin/python -m pytest -q test_unanswered_question.py``.
"""
import base64
import importlib.util
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(1, os.environ.get("HERMES_AGENT") or str(Path.home() / ".hermes" / "hermes-agent"))
import push  # noqa: E402

QUESTION = "Move the dentist appointment to Thursday?"
LATE_ANSWER = ("[Hermes HQ question q-1a2b3c4d: answer]\nMy answer to the question you asked earlier, which went"
               f" unanswered:\n\nQ: {QUESTION}\nA: Yes")
KEY = base64.b64encode(bytes(range(32))).decode()
needs_crypto = pytest.mark.skipif(importlib.util.find_spec("cryptography") is None, reason="cryptography not installed")


class House:
    """The add-on's hooks, one gateway's devices and a stand-in for Apple: ``shown`` is what each phone's Notification
    Center holds, by collapse id."""

    def __init__(self, root, monkeypatch):
        self.root, self.now, self.refuse = root / "push", 1_800_000_000.0, {}
        self.root.mkdir()
        self.db = root / "home" / "profiles" / "otto" / "state.db"
        self.db.parent.mkdir(parents=True)
        with sqlite3.connect(self.db) as db:
            db.execute("create table sessions (id text primary key, source text, parent_session_id text,"
                       " end_reason text, title text, model_config text)")
            db.executemany("insert into sessions (id, source, parent_session_id, end_reason, title) values (?,?,?,?,?)", [
                ("chat", "desktop", None, "compression", "Appointments"), ("chat-2", "desktop", "chat", None, "Appointments"),
                ("other", "desktop", None, None, "Groceries"), ("member", "desktop", None, None, "Group: Trip · Hotels")])
        monkeypatch.setattr(push.Lineage, "path", lambda lineage, profile: root / "home" / "profiles" / profile / "state.db")
        monkeypatch.setattr(push.time, "time", lambda: self.now)
        self.store = push.Store(self.root / "devices.db")
        for name, token, kinds in [("phone-0001", "a", {}), ("tablet-001", "b", {}), ("muted-0001", "c", {"input": False})]:
            self.store.upsert(push.Device(name, token * 64, "production", push.TOPIC, "*", kinds))
        self.pushes, self.shown = [], {"phone-0001": {}, "tablet-001": {}, "muted-0001": {}}
        self.dispatcher = push.Dispatcher(self.store, sender_factory=lambda: self, clock=lambda: self.now)
        monkeypatch.setattr(self.dispatcher, "submit", lambda item: item and self.dispatcher.deliver(item))
        spec = importlib.util.spec_from_file_location("hermes_hq_push_unanswered", Path(__file__).with_name("__init__.py"),
                                                      submodule_search_locations=[str(Path(__file__).parent)])
        self.addon = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.addon)
        monkeypatch.setattr(self.addon, "push", push)
        monkeypatch.setattr(push, "data_dir", lambda: self.root)
        for name, value in {"_dispatcher_for": lambda: self.dispatcher, "_profile": lambda: "otto",
                            "_sender": lambda profile: "Otto", "_serves_app_sessions": lambda: True}.items():
            monkeypatch.setattr(self.addon, name, value)

    def send(self, device, item):  # the sender's side: Apple takes it, or refuses this kind of push
        if (why := self.refuse.get(item.ask or "withdrawal")):
            raise why
        payload = item.payload(device.previews)
        self.pushes.append((device.device_id, payload))
        if item.settled:  # the app looks the alert up by its request
            self.shown[device.device_id] = {key: value for key, value in self.shown[device.device_id].items()
                                            if value["dispatch"].get("request") != item.request}
        else:
            self.shown[device.device_id][item.collapse_id] = payload

    def ask(self, request="q1", kind="clarify", session="chat", prompt=QUESTION, **more):
        self.addon.on_human_input_request(kind=kind, request_id=request, session_id=session, platform="desktop",
                                          prompt=prompt, **more)

    def end(self, outcome, request="q1", kind="clarify", session="chat"):
        self.addon.on_human_input_resolved(kind=kind, request_id=request, session_id=session, platform="desktop",
                                           prompt=QUESTION, outcome=outcome)

    def unanswered(self, **more):
        self.ask(**more)
        self.end("timed_out", **{key: value for key, value in more.items() if key in ("request", "session")})

    def view(self, session="chat", device="mac-000001"):
        push.set_viewing(self.root, device, session, "otto", now=self.now, submit=self.dispatcher.submit)

    def write(self, text, session="chat"):
        self.addon.pre_llm_call(platform="desktop", session_id=session, user_message=text, turn_id="t1")

    def lines(self, device="phone-0001"):
        return [value["aps"]["alert"]["body"] for value in self.shown[device].values()]


@pytest.fixture
def house(tmp_path, monkeypatch):
    return House(tmp_path, monkeypatch)


OPEN = [f"Still open: {QUESTION}"]


def test_a_quiet_alert_takes_the_place_of_the_first(house):
    house.ask()
    assert house.lines() == [f"Asks: {QUESTION}"]
    first = house.shown["phone-0001"]["q1"]
    house.end("timed_out")
    assert house.lines() == house.lines("tablet-001") == OPEN, "one alert, not two"
    late = house.shown["phone-0001"]["q1"]
    assert late["aps"]["interruption-level"] == "passive" and "sound" not in late["aps"]
    assert late["aps"]["thread-id"] == "chat" and "category" not in late["aps"]
    assert late["dispatch"] == first["dispatch"], "a tap opens the same chat"
    assert first["aps"]["sound"] == "default" and first["aps"]["interruption-level"] == "active"
    house.end("timed_out")
    assert len([device for device, _ in house.pushes if device == "phone-0001"]) == 2, "said once"
    assert not [device for device, _ in house.pushes if device == "muted-0001"], "Input Needed is off there"


def test_a_question_that_ended_before_its_first_alert_went_out(house, monkeypatch):
    """With no app connected Hermes ends the wait at once: only the quiet alert goes out."""
    queued = []
    monkeypatch.setattr(house.dispatcher, "submit", queued.append)
    house.unanswered()
    for item in queued:
        house.dispatcher.deliver(item)
    assert house.lines() == house.lines("tablet-001") == OPEN
    assert len(house.pushes) == 2, "one for each phone"


@pytest.mark.parametrize("outcome", ["submitted", "cancelled", "undelivered", "error", ""])
def test_any_other_ending_withdraws_the_question_as_before(house, outcome):
    house.ask()
    house.end(outcome)
    assert house.lines() == []
    assert house.pushes[-1][1]["aps"] == {"content-available": 1}


@pytest.mark.parametrize("kind", [ask for ask in push.ASKS if ask != "clarify"])
def test_a_password_login_or_code_never_stays(house, kind):
    house.ask(kind=kind)
    assert len(house.lines()) == 1
    house.end("timed_out", kind=kind)
    assert house.lines() == []


def test_words_with_and_without_previews():
    copy = push.alert_copy.alert
    assert copy("input", "Otto", QUESTION, ask=push.STILL_OPEN) == {"title": "Otto", "body": f"Still open: {QUESTION}"}
    assert copy("input", "Otto", "", ask=push.STILL_OPEN)["body"] == "Has a question that\u2019s still open"
    assert copy("input", "Otto", QUESTION, False, ask=push.STILL_OPEN) == {"body": "Otto has a question that\u2019s still open"}
    assert copy("input", "", QUESTION, False, ask=push.STILL_OPEN) == {"body": "A question is still open"}
    token = "ghp_" + "Z9" * 18
    assert token not in copy("input", "Otto", f"Is {token} the right key?", ask=push.STILL_OPEN)["body"]


@needs_crypto
def test_sealed_it_is_quiet_outside_and_says_nothing_there(house):
    phone = push.Device("phone-0001", "a" * 64, "production", push.TOPIC, "*", {}, seal=KEY, account="d" * 64)
    asked = push.Push("input", session="chat", request="q1", profile="otto", sender="Otto", text=QUESTION, ask="clarify")
    first, place = asked.for_device(phone)
    late, same_place = push.replace(asked, ask=push.STILL_OPEN).for_device(phone)
    assert same_place == place
    assert first["aps"]["sound"] == "default" and first["aps"]["interruption-level"] == "active"
    # The extension opens the box and keeps the sound and level it finds outside.
    assert late["aps"] == {"alert": push.SEALED_ALERT, "mutable-content": 1, "interruption-level": "passive",
                           "relevance-score": 1.0}
    assert push.unseal(late, push.seal_key(KEY))["aps"]["alert"]["body"] == OPEN[0]


@pytest.mark.parametrize("session", ["chat", "chat-2"])  # chat-2: the chat's id after a compression
def test_opening_the_chat_on_any_device_takes_it_from_every_phone(house, session):
    house.unanswered()
    house.view("other")
    assert house.lines() == OPEN
    house.view(session)
    assert house.lines() == house.lines("tablet-001") == []
    sent = len(house.pushes)
    house.view(session)
    house.view(session, "tablet-001")
    assert len(house.pushes) == sent, "taken away once"


@pytest.mark.parametrize("text,gone", [("Thursday is fine", True), (LATE_ANSWER, True),
                                       ('[Cronjob "Morning report"] Two mails came in.', False),
                                       ("Message from Ivy: the report is ready", False)])
def test_writing_in_the_chat_takes_it_away_a_job_or_a_bot_does_not(house, text, gone):
    house.unanswered()
    house.write(text, session="other")
    assert house.lines() == OPEN
    house.write(text)
    assert house.lines() == house.lines("tablet-001") == ([] if gone else OPEN)


def test_a_new_question_takes_the_place_of_the_open_one(house):
    house.unanswered()
    house.ask("q2", prompt="Morning or afternoon?")
    assert house.lines() == ["Asks: Morning or afternoon?"]
    house.end("timed_out", "q2")
    assert house.lines() == ["Still open: Morning or afternoon?"]
    house.unanswered(request="q3", session="other", prompt="Oat milk?")
    assert sorted(house.lines()) == ["Still open: Morning or afternoon?", "Still open: Oat milk?"], "another chat's stays"


def test_the_reply_that_follows_leaves_it_there(house):
    house.unanswered()
    house.dispatcher.submit(push.Push("turnDone", session="chat", profile="otto", sender="Otto", text="I left it on Tuesday."))
    assert house.lines() == [*OPEN, "I left it on Tuesday."]
    assert {value["aps"]["thread-id"] for value in house.shown["phone-0001"].values()} == {"chat"}, "one stack"
    assert [value["aps"].get("sound") for value in house.shown["phone-0001"].values()] == [None, "default"]


def test_a_question_on_screen_is_withdrawn_as_before(house):
    house.ask()
    house.view()
    house.end("timed_out")
    assert house.lines() == []
    assert not house.store.question_open("q1")


def test_a_group_members_question_is_withdrawn_as_before(house):
    house.unanswered(session="member")  # a group's card has no Answer Now
    assert house.lines() == []
    assert not house.store.question_open("q1")


def test_one_that_could_not_be_noted_is_withdrawn(house, monkeypatch):
    house.ask()
    monkeypatch.setattr(house.store, "note_open_question", lambda item: 1 / 0)
    house.end("timed_out")
    assert house.lines() == []


def test_a_relay_that_refuses_the_quiet_one_gets_the_withdrawal(house):
    house.refuse[push.STILL_OPEN] = push.DeliveryError("400", "Relay 400")
    house.unanswered()
    assert house.lines() == house.lines("tablet-001") == []


def test_a_retry_after_the_chat_was_opened_puts_nothing_back(house):
    house.refuse[push.STILL_OPEN] = push.DeliveryError("503", "busy", transient=True)
    house.ask()
    house.end("timed_out")
    assert len(house.dispatcher.retries) == 2
    house.refuse.clear()
    house.store.take_open_questions("chat", "otto")  # opened: another process has sent the withdrawals
    house.shown["phone-0001"].clear()
    house.now += 5
    house.dispatcher.retry_due()
    assert house.lines() == []


def test_a_retry_while_the_chat_comes_on_screen_takes_it_from_every_phone(house, monkeypatch):
    house.ask()
    send = house.send

    def tablet_is_busy(device, item):
        if device.device_id == "tablet-001":
            raise push.DeliveryError("503", "busy", transient=True)
        send(device, item)

    monkeypatch.setattr(house, "send", tablet_is_busy)
    house.end("timed_out")
    monkeypatch.setattr(house, "send", send)
    assert (house.lines(), house.lines("tablet-001")) == (OPEN, [f"Asks: {QUESTION}"])
    house.now += 5
    house.store.set_viewing("mac-000001", "chat", "otto", house.now + 45, now=house.now)  # closed_questions comes next
    house.dispatcher.retry_due()
    assert house.lines() == house.lines("tablet-001") == []


def test_a_retry_that_gets_through_is_the_quiet_one(house):
    house.refuse[push.STILL_OPEN] = push.DeliveryError("503", "busy", transient=True)
    house.unanswered()
    house.refuse.clear()
    house.now += 5
    house.dispatcher.retry_due()
    assert house.lines() == house.lines("tablet-001") == OPEN


@pytest.mark.parametrize("answer,left", [(None, OPEN), ("Yes", [])])
def test_hermess_own_question_tool_ends_the_wait_with_that_word(house, monkeypatch, answer, left):
    """Hermes's clarify tool and its real wait, a tenth of a second long, with this add-on on its hooks."""
    tool = pytest.importorskip("tools.clarify_tool")
    lifecycle = pytest.importorskip("hermes_cli.lifecycle")
    delivery = pytest.importorskip("gateway.run_turn_runner_clarify_delivery")
    from approval import clarify_gateway
    from gateway import run_turn_runner
    monkeypatch.setattr(lifecycle, "invoke_hook", lambda name, **payload: getattr(house.addon, name)(
        **{**payload, "session_id": "chat", "platform": "desktop"}))
    monkeypatch.setattr(clarify_gateway, "get_clarify_timeout", lambda: 0.1)

    def one_card(question, choices, multi_select, rearm=True):
        clarify_gateway.register("card-1", "key", question, choices, multi_select, authority={})
        if answer:
            clarify_gateway.resolve_gateway_clarify("card-1", answer)
        return delivery._clarify_send_then_wait(SimpleNamespace(result=lambda timeout=None: SimpleNamespace(success=True)),
                                                clarify_id="card-1", session_key="key", clarify_mod=clarify_gateway)

    runner = SimpleNamespace(_ctx=SimpleNamespace(source=None), _ask_clarify_question=one_card)
    monkeypatch.setattr(run_turn_runner, "_finite_viewer_turn", lambda: False)
    monkeypatch.setattr("gateway.session_cli_turn.clarify_batch_turn", lambda turn: False)
    tool.clarify_tool([{"question": QUESTION}],
                      callback=lambda questions: run_turn_runner.TurnRunner._clarify_callback_sync(runner, questions))
    assert house.lines() == left
