"""The watch's cards for what plugin 0dbf200 did not carry (hermes-hq-app#1149, watch cards v1):

- a question asked in a turn the iPhone sent with ``clarify_batch`` (Hermes's ONE ``clarify`` server request per clarify
  call, ``gateway/session_clarify_batch.py``), read one question at a time and answered with Hermes's own
  ``clarify.lock`` rule;
- a schedule card (an approval that lists ``jobs``), which the watch may only deny.

The batch here is Hermes's own: ``session_server_requests.ask_viewer_result`` waiting on the chat's own stream with a
viewer attached, exactly as ``ask_clarify_batch`` calls it. Invented data only.

Run from this folder with a Hermes checkout's python: ``<hermes venv>/bin/python -m pytest -q test_watch_asks_cards.py``.
"""
import threading
import time

import pytest

pytest.importorskip("fastapi")

from test_watch_api import ALICE, BOB  # noqa: E402
from test_watch_asks import (AskAuthority, _answer, _client, _list, ask_approval, ask_question,  # noqa: E402,F401
                             _clean_waiters, watch)

QUESTIONS = [
    {"qid": "q0", "question": "Which trail should I plan?", "choices": ["The shorter loop", "The ridge path"],
     "multi_select": False},
    {"qid": "q1", "question": "Which days could you walk?", "choices": ["Friday", "Saturday", "Sunday"],
     "multi_select": True},
    {"qid": "q2", "question": "Anything the group should bring?", "multi_select": False},
]


def assert_batch_answer(result, answers):
    """Assert the pinned core's declared API, including both outcomes on the newer core."""
    from typing import get_origin, get_type_hints
    from gateway.session_server_requests import ask_viewer_result
    payload = {"answers": answers, "outcome": "submitted"}
    # The older dict-returning API has no return annotation.
    if get_origin(get_type_hints(ask_viewer_result).get("return")) is tuple:
        assert result == (payload, "answered")
    else:
        assert result == payload


class Viewer:
    """The iPhone's socket as the chat's stream sees it: it gets the request frame and the cancel that closes the card."""
    closed = False

    def __init__(self):
        self.frames = []

    def write(self, frame, **_):
        self.frames.append(frame)
        return True


class Batch:
    """One clarify call of a turn sent with ``clarify_batch``, waiting the way Hermes's turn thread waits."""

    def __init__(self, live, sid, questions=QUESTIONS, timeout=20):
        from gateway.session_server_requests import ask_viewer_result
        self.viewer = Viewer()
        live.event_stream.fanout.attach(self.viewer)
        self.result = "waiting"

        def run():
            self.result = ask_viewer_result(live.event_stream, sid, "clarify", {"questions": questions},
                                            timeout=timeout, qids=[q["qid"] for q in questions])
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        deadline = time.time() + 5
        while time.time() < deadline and not self.request_id:
            time.sleep(0.01)
        assert self.request_id, "the clarify request never went out"

    @property
    def request_id(self):
        return next((f["id"] for f in self.viewer.frames if isinstance(f, dict) and f.get("method") == "clarify"), "")

    def done(self):
        self.thread.join(5)
        assert not self.thread.is_alive()
        return self.result


@pytest.fixture(autouse=True)
def _no_open_requests():
    yield
    from gateway import session_server_requests
    with session_server_requests._lock:
        pending = list(session_server_requests._open.values())
        session_server_requests._open.clear()
    for entry in pending:
        entry.event.set()


def test_a_phone_typed_question_is_listed_one_at_a_time(watch, monkeypatch):
    authority = AskAuthority()
    live = authority.add("s1")
    batch = Batch(live, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    body = _list(client).json()
    assert body["asks"] == [{"id": batch.request_id + ":q0", "kind": "question", "question": "Which trail should I plan?",
                             "choices": ["The shorter loop", "The ridge path"], "multi_select": False,
                             "allows_text": True, "batch": {"index": 1, "of": 3}}]
    assert authority.attached == []            # a poll never joins the chat


def test_the_batch_is_answered_question_by_question_and_the_turn_gets_every_answer(watch, monkeypatch):
    authority = AskAuthority()
    live = authority.add("s1")
    batch = Batch(live, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    rid = batch.request_id
    first = _answer(client, rid + ":q0", {"answer": "The ridge path"})
    assert first.status_code == 200 and first.json() == {"ok": True, "status": "resolved", "id": rid + ":q0",
                                                         "kind": "question"}
    assert batch.result == "waiting"           # two questions are still open
    [second] = _list(client).json()["asks"]
    assert (second["id"], second["multi_select"], second["batch"]) == (rid + ":q1", True, {"index": 2, "of": 3})
    assert _answer(client, rid + ":q1", {"answer": '["Friday","Sunday"]'}).status_code == 200
    [third] = _list(client).json()["asks"]
    assert (third["id"], third["choices"], third["batch"]) == (rid + ":q2", [], {"index": 3, "of": 3})
    assert _answer(client, rid + ":q2", {"answer": "Water and a map"}).status_code == 200
    assert_batch_answer(batch.done(), {"q0": "The ridge path", "q1": '["Friday","Sunday"]',
                                       "q2": "Water and a map"})
    assert _list(client).json()["asks"] == []
    # every watch answer left the chat again
    assert len(authority.detached) == len(authority.attached) == 3 and live.subscribers == {}


def test_a_batch_question_is_answered_once(watch, monkeypatch):
    authority = AskAuthority()
    live = authority.add("s1")
    batch = Batch(live, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    rid = batch.request_id
    assert _answer(client, rid + ":q0", {"answer": "The ridge path"}).status_code == 200
    again = _answer(client, rid + ":q0", {"answer": "The ridge path"})     # the same answer again: the same reply
    assert again.status_code == 200 and again.json()["replayed"] is True
    other = _answer(client, rid + ":q0", {"answer": "The shorter loop"})   # another answer: refused, the lock stands
    assert (other.status_code, other.json()["error"]) == (409, "already_answered")
    from gateway.session_server_requests import open_requests
    [entry] = open_requests(live.event_stream, "s1")
    assert entry["params"]["answers"] == {"q0": "The ridge path"}


def test_what_a_batch_question_does_not_take(watch, monkeypatch):
    authority = AskAuthority()
    live = authority.add("s1")
    batch = Batch(live, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    rid = batch.request_id
    wrong = _answer(client, rid + ":q0", {"choice": "once"})
    assert (wrong.status_code, wrong.json()["error"]) == (400, "wrong_kind")
    unknown = _answer(client, rid + ":q9", {"answer": "x"})
    assert (unknown.status_code, unknown.json()["error"]) == (410, "ask_gone")
    gone = _answer(client, "srq-000000000000:q0", {"answer": "x"})
    assert (gone.status_code, gone.json()["error"]) == (410, "ask_gone")
    stranger = _answer(client, rid + ":q0", {"answer": "x"}, headers=BOB)
    assert stranger.status_code in (403, 404, 409)
    from gateway.session_server_requests import open_requests
    [entry] = open_requests(live.event_stream, "s1")
    assert "answers" not in entry["params"] and batch.result == "waiting"


def test_another_chats_batch_is_never_answered_through_this_chat(watch, monkeypatch):
    authority = AskAuthority()
    live = authority.add("s1")
    other = authority.add("s2")
    batch = Batch(other, "s2")
    client, _ = _client(watch, monkeypatch, authority)
    assert _list(client).json()["asks"] == []                              # s1 has nothing waiting
    crossed = _answer(client, batch.request_id + ":q0", {"answer": "The ridge path"})   # ?session=s1
    assert (crossed.status_code, crossed.json()["error"]) == (410, "ask_gone")
    assert batch.result == "waiting" and live.subscribers == {}


def test_answered_on_the_iphone_meanwhile(watch, monkeypatch):
    authority = AskAuthority()
    live = authority.add("s1")
    batch = Batch(live, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    rid = batch.request_id
    from gateway.session_server_requests import resolve
    assert resolve({"id": rid, "result": {"answers": {"q0": "The shorter loop", "q1": '["Saturday"]', "q2": ""}}})
    assert_batch_answer(batch.done(), {"q0": "The shorter loop", "q1": '["Saturday"]', "q2": ""})
    late = _answer(client, rid + ":q0", {"answer": "The ridge path"})
    assert (late.status_code, late.json()["error"]) == (410, "ask_gone")
    assert _list(client).json()["asks"] == []


def test_a_question_and_a_batch_wait_side_by_side(watch, monkeypatch):
    authority = AskAuthority()
    live = authority.add("s1")
    question = ask_question(authority, "s1")
    batch = Batch(live, "s1", questions=QUESTIONS[2:])
    client, _ = _client(watch, monkeypatch, authority)
    rows = _list(client).json()["asks"]
    assert [row["id"] for row in rows] == [question.clarify_id, batch.request_id + ":q2"]
    assert "batch" not in rows[0] and rows[1]["batch"] == {"index": 1, "of": 1}
    assert _answer(client, batch.request_id + ":q2", {"answer": "A map"}).status_code == 200
    assert_batch_answer(batch.done(), {"q2": "A map"})
    assert [row["id"] for row in _list(client).json()["asks"]] == [question.clarify_id]


def _jobs():
    return [{"index": 1, "name": "Trail weather", "summary": "Saturdays at 07:00"},
            {"index": 2, "name": "Pack list", "summary": "Fridays at 18:00"}]


def test_a_schedule_card_may_only_be_denied_from_the_watch(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_approval(authority, "s1", command="Save 2 scheduled jobs", description="schedule jobs", jobs=_jobs(),
                         kind="schedule")
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client).json()["asks"]
    assert view["choices"] == ["deny"] and view["approval_kind"] == "schedule"
    assert view["jobs"] == [{"index": 1, "name": "Trail weather"}, {"index": 2, "name": "Pack list"}]
    allow = _answer(client, entry.data["request_id"], {"choice": "once"})
    assert (allow.status_code, allow.json()["error"]) == (422, "jobs_need_iphone")
    assert not entry.event.is_set()
    assert _answer(client, entry.data["request_id"], {"choice": "deny"}).status_code == 200
    assert entry.event.is_set() and entry.result == "deny"


def test_an_ordinary_approval_lists_no_jobs(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    ask_approval(authority, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client).json()["asks"]
    assert "jobs" not in view and "approval_kind" not in view and view["choices"][0] == "once"


def test_a_card_for_one_job_keeps_its_allow(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_approval(authority, "s1", command='<cronjob_manage> (schedule "Trail weather")',
                         description="Schedule Trail weather", kind="schedule", allow_session=False)
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client).json()["asks"]
    assert view["approval_kind"] == "schedule" and "jobs" not in view and "once" in view["choices"]
    assert _answer(client, entry.data["request_id"], {"choice": "once"}).status_code == 200
    assert entry.event.is_set() and entry.result == "once"
