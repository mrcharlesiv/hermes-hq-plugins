"""The watch's questions and approvals (watch_api.py, hermes-hq-app#1149): ``GET /watch/asks`` and
``POST /watch/asks/{id}``, against the Hermes these tests import.

The stand-in authority carries Hermes's own pieces wherever the answer happens: ``SessionAuthority.authorize`` and
``SessionAuthority.respond`` (the socket's ``approval.respond`` / ``clarify.respond``), the chat's ``PendingControls``
on Hermes's own ``SessionEvents``, and Hermes's own approval queue and clarify waiters, so an answer here wakes a real
waiter. The last test runs a real ``SessionAuthority`` end to end.

Run from this folder with a Hermes checkout's python: ``<hermes venv>/bin/python -m pytest -q test_watch_asks.py``.
"""
import asyncio
import importlib
import inspect
import sys
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

from test_watch_api import ALICE, BOB, HERE, OPERATOR, PREFIX, Authority, _api_module, _load  # noqa: E402

ASKS = "/api/plugins/hermes-hq-push/watch/asks"
QUERY = "session=s1&bot=default"


@pytest.fixture
def watch(request, monkeypatch):
    module = _load("watch_asks_test_" + request.node.name.replace("[", "_").replace("]", "_").replace("-", "_"))
    monkeypatch.setattr(module, "_require_plugin_consent", lambda profile: None)
    return module


def _controls_class():
    from gateway.session_pending_controls import PendingControls
    return PendingControls


def _gate():
    """Hermes's approval queue module, whichever this Hermes calls it (``approval.gate`` or ``tools.approval``): the
    one ``PendingControls`` resolves through."""
    controls = sys.modules[_controls_class().__module__]
    return importlib.import_module(controls.resolve_gateway_approval.__module__)


def _clarify():
    for name in ("approval.clarify_gateway", "tools.clarify_gateway"):
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    raise ImportError("clarify_gateway")


@pytest.fixture(autouse=True)
def _clean_waiters():
    yield
    gate = _gate()
    with gate._lock:
        gate._gateway_queues.clear()
    clarify = _clarify()
    with clarify._lock:
        clarify._entries.clear()
        clarify._session_index.clear()


class AskAuthority(Authority):
    """The chat stand-in, plus the prompts: Hermes's own ``PendingControls`` per chat and Hermes's own ``respond``."""

    def __init__(self):
        super().__init__()
        self.executing = {}
        self.attached = []
        self.detached = []
        self.respond_error = None

    def add(self, sid, owner="alice", *, generation=3, running=True, **kwargs):
        live = super().add(sid, owner, **kwargs)
        live.controls = _controls_class()(live.event_stream)
        live.subscribers = {}
        self.state[sid] = (generation, "running" if running else "idle")
        if running:
            self.executing[sid] = generation
        return live

    async def respond(self, actor, ref, generation, prompt_id, response, *, kind="approval"):
        from gateway.session_authority import SessionAuthority
        if self.respond_error is not None:
            raise self.respond_error
        return await SessionAuthority.respond(self, actor, ref, generation, prompt_id, response, kind=kind)

    async def with_running_generation_async(self, session_id, generation, apply):
        from gateway.session_authority import SessionAuthority
        return await SessionAuthority.with_running_generation_async(self, session_id, generation, apply)

    async def attach(self, actor, ref, *, history=True, replay_from=None):
        self.authorize(actor, ref, "session:read")
        live = self.sessions[ref.session_id]
        subscription = uuid.uuid4().hex
        live.subscribers[subscription] = actor
        self.attached.append((actor, history))
        generation, state = self.state[ref.session_id]
        prompts = live.controls.snapshot(ref.session_id, generation if state == "running" else None)
        return SimpleNamespace(subscription_id=subscription, prompts=prompts)

    async def detach(self, actor, subscription_id, *, end_reason=None, orphaned=False):
        for live in self.sessions.values():
            if live.subscribers.get(subscription_id) == actor:
                del live.subscribers[subscription_id]
                self.detached.append(subscription_id)
                return
        raise AssertionError("detach of an unknown subscription")


def ask_approval(authority, sid, command="rm -rf ./build", description="recursive delete", **extra):
    """A command approval waiting as Hermes's gateway wait leaves it: in the approval queue under the chat's route,
    and in the chat's ``PendingControls``."""
    gate = _gate()
    live = authority.sessions[sid]
    data = {"request_id": uuid.uuid4().hex, "command": command, "description": description, **extra}
    entry = SimpleNamespace(data=dict(data), event=threading.Event(), result=None, reason=None, cancelled=None,
                            expired=False, observers=[], settle=None, authority={}, card_deny_only=False,
                            acknowledged=False)
    with gate._lock:
        gate._gateway_queues.setdefault(live.route, []).append(entry)
    live.controls.register(sid, live.route, authority.state[sid][0], data)
    return entry


def ask_question(authority, sid, question="Which trail should I plan for?",
                 choices=("The shorter loop", "The ridge path"), multi_select=False):
    clarify = _clarify()
    live = authority.sessions[sid]
    kwargs = {"authority": {}} if "authority" in inspect.signature(clarify.register).parameters else {}
    entry = clarify.register("c-" + uuid.uuid4().hex[:12], live.route, question, list(choices) or None,
                             multi_select, **kwargs)
    live.controls.register_clarify(sid, authority.state[sid][0], entry)
    return entry


def _client(watch, monkeypatch, authority):
    """The watch's routes behind a stand-in for Hermes's ``_session_mutation_context`` (``Bearer <who>`` signs in)."""
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    from gateway.session_contract import SessionActor
    from hermes_cli import web_server_sessions
    holder = SimpleNamespace(authority=authority, seen=[])

    def context(request, profile):
        who = request.headers.get("authorization", "")[len("Bearer "):]
        if not who:
            raise HTTPException(status_code=401, detail="Unauthorized")
        holder.seen.append(profile)
        if profile == "other":
            raise HTTPException(status_code=403, detail="profile_mismatch")
        if holder.authority is None:
            return None, SessionActor(who, "/tmp/watch-test-home", OPERATOR, "http")
        return holder.authority, SessionActor(who, holder.authority.profile_id, OPERATOR, "http")

    monkeypatch.setattr(web_server_sessions, "_session_mutation_context", context)
    app = FastAPI()
    app.include_router(watch.router, prefix="/api/plugins/hermes-hq-push")
    app.include_router(watch.asks_router, prefix="/api/plugins/hermes-hq-push")
    return TestClient(app), holder


def _list(client, query=QUERY, headers=ALICE):
    return client.get(f"{ASKS}?{query}", headers=headers)


def _answer(client, ask_id, body, query=QUERY, headers=ALICE):
    return client.post(f"{ASKS}/{ask_id}?{query}", json=body, headers=headers)


def _event_types(live):
    """The event types the chat's socket viewers got, oldest first (``*.settled`` takes the card off the iPhone)."""
    epoch, _ = live.event_stream.watermark()
    return [frame.get("type") for frame in live.event_stream.since(epoch, 0)["events"]]


# ---------------------------------------------------------------------------------------------------------------------
# listing
# ---------------------------------------------------------------------------------------------------------------------

def test_capabilities_offer_questions_and_approvals(watch, monkeypatch):
    authority = AskAuthority()
    client, holder = _client(watch, monkeypatch, authority)
    features = client.get(f"{PREFIX}/capabilities?profile=default", headers=ALICE).json()["features"]
    assert features["approvals"] is True and features["questions"] is True
    assert watch.probe()["checks"]["prompts"] is True
    holder.authority = None
    features = client.get(f"{PREFIX}/capabilities?profile=default", headers=ALICE).json()["features"]
    assert features["approvals"] is False and features["questions"] is False


def test_nothing_waits(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    authority.add("s2", running=False)
    client, _ = _client(watch, monkeypatch, authority)
    assert _list(client).json() == {"ok": True, "session_id": "s1", "working": True, "asks": []}
    assert _list(client, "session=s2&bot=default").json() == {"ok": True, "session_id": "s2", "working": False,
                                                              "asks": []}
    assert authority.attached == []          # a poll reads Hermes's snapshot; it never joins the chat


def test_lists_a_question_and_an_approval(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    question = ask_question(authority, "s1", choices=("The shorter loop", "The ridge path", "  "))
    approval = ask_approval(authority, "s1", command="cd /tmp/demo\nrm -rf ./build", description="recursive delete",
                            allow_permanent=False)
    client, _ = _client(watch, monkeypatch, authority)
    body = _list(client).json()
    assert body["ok"] is True and body["working"] is True
    assert body["asks"] == [
        {"id": question.clarify_id, "kind": "question", "question": "Which trail should I plan for?",
         "choices": ["The shorter loop", "The ridge path"], "multi_select": False, "allows_text": True},
        {"id": approval.data["request_id"], "kind": "approval", "command": "cd /tmp/demo\nrm -rf ./build",
         "whole_command": True, "description": "recursive delete", "summary": "cd /tmp/demo",
         "choices": ["once", "session", "deny"], "edit": False},
    ]
    # ?profile= still names the launch bot's chat.
    assert _list(client, "session=s1&profile=default").json()["asks"] == body["asks"]


def test_an_edit_approval_offers_only_deny(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_approval(authority, "s1", command="write notes.md", description="edit a file",
                         edit={"path": "notes.md", "diff": "+ one line"})
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client).json()["asks"]
    assert view["choices"] == ["deny"] and view["edit"] is True and "diff" not in str(view)
    assert view["whole_command"] is False
    response = _answer(client, entry.data["request_id"], {"choice": "session"})
    assert (response.status_code, response.json()["error"]) == (422, "edit_needs_iphone")
    assert not entry.event.is_set()


def test_a_long_command_may_only_be_denied_from_the_watch(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_approval(authority, "s1", command="echo " + "x" * watch.ASK_COMMAND_MAX)
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client).json()["asks"]
    assert view["choices"] == ["deny"] and view["whole_command"] is False
    assert len(view["command"]) == watch.ASK_COMMAND_MAX and len(view["summary"]) <= watch.ASK_SUMMARY_MAX
    response = _answer(client, entry.data["request_id"], {"choice": "once"})
    assert (response.status_code, response.json()["error"]) == (422, "command_too_long")
    assert not entry.event.is_set()
    assert _answer(client, entry.data["request_id"], {"decision": "deny"}).status_code == 200
    assert entry.event.is_set() and entry.result == "deny"


def test_a_long_description_may_only_be_denied_from_the_watch(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_approval(authority, "s1", command="make deploy", description="x" * (watch.ASK_DESCRIPTION_MAX + 1))
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client).json()["asks"]
    assert view["choices"] == ["deny"] and view["whole_command"] is False
    assert len(view["description"]) == watch.ASK_DESCRIPTION_MAX and view["command"] == "make deploy"
    response = _answer(client, entry.data["request_id"], {"choice": "once"})
    assert (response.status_code, response.json()["error"]) == (422, "command_too_long")
    assert not entry.event.is_set()
    assert _answer(client, entry.data["request_id"], {"decision": "deny"}).status_code == 200
    assert entry.result == "deny"


def test_a_description_at_the_limit_is_shown_whole(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    ask_approval(authority, "s1", description="x" * 1000)
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client).json()["asks"]
    assert view["whole_command"] is True and "once" in view["choices"]


# ---------------------------------------------------------------------------------------------------------------------
# answering
# ---------------------------------------------------------------------------------------------------------------------


def test_an_answer_wakes_the_question_and_takes_the_card_off(watch, monkeypatch):
    authority = AskAuthority()
    live = authority.add("s1")
    entry = ask_question(authority, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    response = _answer(client, entry.clarify_id, {"answer": "The ridge path"})
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "status": "resolved", "id": entry.clarify_id, "kind": "question"}
    assert entry.event.is_set() and entry.response == "The ridge path"
    # Hermes published the settle the iPhone's card listens for, and the watch's subscription is gone again.
    assert _event_types(live)[-2:] == ["clarify.request", "clarify.settled"]
    assert live.subscribers == {} and len(authority.attached) == 1 and authority.detached
    actor, history = authority.attached[0]
    assert history is False and actor.subject == "alice"
    assert actor.capabilities == frozenset({"session:read", "session:approve", "session:respond"})
    assert _list(client).json()["asks"] == []


def test_approve_once_resolves_that_request_only(watch, monkeypatch):
    authority = AskAuthority()
    live = authority.add("s1")
    first = ask_approval(authority, "s1", command="ls ./build")
    second = ask_approval(authority, "s1", command="rm -rf ./build")
    client, _ = _client(watch, monkeypatch, authority)
    response = _answer(client, second.data["request_id"], {"choice": "once"})
    assert response.json() == {"ok": True, "status": "resolved", "id": second.data["request_id"], "kind": "approval"}
    assert second.event.is_set() and second.result == "once"
    assert not first.event.is_set()
    assert [view["id"] for view in _list(client).json()["asks"]] == [first.data["request_id"]]
    assert _event_types(live) == ["approval.request", "approval.request", "approval.settled"]
    assert _answer(client, first.data["request_id"], {"decision": "deny"}).status_code == 200
    assert first.result == "deny" and _list(client).json()["asks"] == []


@pytest.mark.parametrize("choice", ["session", "always"])
def test_the_wider_choices_go_through(watch, monkeypatch, choice):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_approval(authority, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    assert _answer(client, entry.data["request_id"], {"choice": choice}).status_code == 200
    assert entry.result == choice


def test_an_empty_answer_skips_the_question(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_question(authority, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    assert _answer(client, entry.clarify_id, {"answer": ""}).status_code == 200
    assert entry.event.is_set() and entry.response in ("", getattr(_clarify(), "SKIPPED", ""))


def test_a_retry_is_the_same_answer_and_a_late_one_is_refused(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_question(authority, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    first = _answer(client, entry.clarify_id, {"answer": "The shorter loop"}).json()
    again = _answer(client, entry.clarify_id, {"answer": "The shorter loop"})
    assert again.status_code == 200 and again.json() == {**first, "replayed": True}
    other = _answer(client, entry.clarify_id, {"answer": "The ridge path"})
    assert (other.status_code, other.json()) == (409, {"ok": False, "error": "already_answered"})
    assert entry.response == "The shorter loop"
    gone = _answer(client, "c-never-asked", {"answer": "x"})
    assert (gone.status_code, gone.json()) == (410, {"ok": False, "error": "ask_gone"})


def test_answered_on_the_iphone_first(watch, monkeypatch):
    """The iPhone answered (its own ``approval.respond``) before the watch's tap arrived: the watch hears 410 and the
    request keeps the iPhone's answer."""
    from gateway.session_authority import SessionAuthority
    from gateway.session_contract import SessionActor, SessionRef
    authority = AskAuthority()
    live = authority.add("s1")
    entry = ask_approval(authority, "s1")
    phone = SessionActor("alice", authority.profile_id, frozenset({"session:read", "session:approve"}), "phone")
    live.subscribers["phone-sub"] = phone
    asyncio.run(SessionAuthority.respond(authority, phone, SessionRef(authority.profile_id, "s1"), 3,
                                         entry.data["request_id"], {"choice": "deny"}))
    client, _ = _client(watch, monkeypatch, authority)
    response = _answer(client, entry.data["request_id"], {"choice": "once"})
    assert (response.status_code, response.json()["error"]) == (410, "ask_gone")
    assert entry.result == "deny" and live.subscribers == {"phone-sub": phone}


def test_the_turn_moved_on_while_the_watch_looked(watch, monkeypatch):
    authority = AskAuthority()
    live = authority.add("s1")
    entry = ask_question(authority, "s1")
    authority.respond_error = type(_refusal_class())("stale_generation")
    client, _ = _client(watch, monkeypatch, authority)
    response = _answer(client, entry.clarify_id, {"answer": "The shorter loop"})
    assert (response.status_code, response.json()["error"]) == (410, "ask_gone")
    assert live.subscribers == {} and not entry.event.is_set()


def _refusal_class():
    """Hermes's own refusal class (``RuntimeStoreError``, later ``AuthorityRefusal``): an instance to take the type of."""
    try:
        from persistence.core.errors import AuthorityRefusal
        return AuthorityRefusal("x")
    except ImportError:
        from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
        return RuntimeStoreError("x")


def test_what_a_prompt_does_not_take(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1")
    question = ask_question(authority, "s1")
    approval = ask_approval(authority, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    cases = [
        (question.clarify_id, {"choice": "once"}, 400, "wrong_kind"),
        (approval.data["request_id"], {"answer": "yes"}, 400, "wrong_kind"),
        (approval.data["request_id"], {"choice": "sometimes"}, 400, "invalid_choice"),
        (approval.data["request_id"], {"decision": "maybe"}, 400, "invalid_choice"),
        (approval.data["request_id"], {"choice": "once", "answer": "x"}, 400, "invalid_params"),
        (approval.data["request_id"], {}, 400, "invalid_params"),
        (question.clarify_id, {"answer": 3}, 400, "invalid_params"),
        (question.clarify_id, {"answer": "x" * (watch.ASK_TEXT_MAX + 1)}, 413, "text_too_long"),
        ("bad id!", {"answer": "x"}, 400, "invalid_params"),
    ]
    for ask_id, body, status, error in cases:
        response = _answer(client, ask_id, body)
        assert (response.status_code, response.json()) == (status, {"ok": False, "error": error}), (ask_id, body)
    response = client.post(f"{ASKS}/{question.clarify_id}?{QUERY}", content=b"answer=x", headers={
        **ALICE, "content-type": "application/x-www-form-urlencoded"})
    assert (response.status_code, response.json()["error"]) == (415, "unsupported_media_type")
    assert not question.event.is_set() and not approval.event.is_set()
    response = client.get(f"{ASKS}?session=..%2F..&bot=default", headers=ALICE)
    assert (response.status_code, response.json()["error"]) == (400, "invalid_params")


# ---------------------------------------------------------------------------------------------------------------------
# who may ask
# ---------------------------------------------------------------------------------------------------------------------

def test_only_the_chats_owner(watch, monkeypatch):
    authority = AskAuthority()
    authority.add("s1", owner="alice")
    entry = ask_approval(authority, "s1")
    client, holder = _client(watch, monkeypatch, authority)
    for response in (_list(client, headers=BOB), _answer(client, entry.data["request_id"], {"choice": "once"},
                                                         headers=BOB)):
        assert (response.status_code, response.json()) == (403, {"ok": False, "error": "permission_denied"})
    assert not entry.event.is_set() and authority.sessions["s1"].subscribers == {}
    for response in (_list(client, headers={}), _answer(client, entry.data["request_id"], {"choice": "once"},
                                                        headers={})):
        assert (response.status_code, response.json()) == (401, {"ok": False, "error": "unauthorized"})
    response = _list(client, "session=s1&bot=other")
    assert (response.status_code, response.json()["error"]) == (403, "profile_mismatch")
    response = _list(client, "session=s1")
    assert (response.status_code, response.json()["error"]) == (400, "profile_required")
    assert holder.seen == ["default", "default", "other"]
    holder.authority = None
    response = _list(client)
    assert (response.status_code, response.json()["error"]) == (503, "authority_unavailable")


def test_bot_keeps_another_bots_chat_in_this_process(watch, monkeypatch):
    """``?bot=`` is the chat's profile, handed to Hermes's ``_session_mutation_context`` as ``?profile=`` would be;
    the query has no ``profile`` for Hermes's router to send to that bot's own plugin host."""
    authority = AskAuthority()
    authority.add("s1")
    ask_question(authority, "s1")
    client, holder = _client(watch, monkeypatch, authority)
    assert len(_list(client, "session=s1&bot=herald").json()["asks"]) == 1
    assert holder.seen == ["herald"]


def test_a_changed_signature_turns_the_asks_off(watch, monkeypatch):
    from gateway.session_authority import SessionAuthority

    async def respond(self, actor, ref, prompt_id, response):
        return None
    monkeypatch.setattr(SessionAuthority, "respond", respond)
    features = watch.probe(refresh=True)["features"]
    assert features["approvals"] is False and features["questions"] is False and features["send"] is True
    authority = AskAuthority()
    authority.add("s1")
    client, _ = _client(watch, monkeypatch, authority)
    for response in (_list(client), _answer(client, "c-1", {"answer": "x"})):
        assert (response.status_code, response.json()["error"]) == (501, "feature_unavailable")


def test_mounted_with_the_plugin(tmp_path, monkeypatch):
    api = _api_module(tmp_path, monkeypatch, "watch_asks_plugin_api_test")
    paths = {route.path for route in api.router.routes}
    assert {"/watch/asks", "/watch/asks/{ask_id}"} <= paths
    assert api.status()["watchAsks"] is True
    version = next(line.split(":", 1)[1].strip().strip('"') for line in
                   (HERE / "plugin.yaml").read_text().splitlines() if line.startswith("version:"))
    assert tuple(int(part) for part in version.split(".")) >= (0, 9, 105)


# ---------------------------------------------------------------------------------------------------------------------
# notification lifecycle shared with the watch
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("outcome", ["submitted", "timed_out"])
def test_watch_polls_and_answers_do_not_duplicate_or_hide_question_alerts(watch, tmp_path, monkeypatch, outcome):
    """HTTP reads never announce or dismiss a question. The producer's one lifecycle
    hook owns the push, also when a watch answers its real PendingControls waiter."""
    from test_unanswered_question import House, QUESTION, OPEN

    house = House(tmp_path, monkeypatch)
    authority = AskAuthority()
    authority.add("chat")
    entry = ask_question(authority, "chat", question=QUESTION)
    query = "session=chat&bot=default"
    client, _ = _client(watch, monkeypatch, authority)
    house.ask(request=entry.clarify_id)
    for _ in range(2):
        assert _list(client, query).json()["asks"][0]["id"] == entry.clarify_id
    assert len(house.pushes) == 2  # one announcement per subscribed phone

    if outcome == "submitted":
        first = _answer(client, entry.clarify_id, {"answer": "Thursday"}, query)
        retry = _answer(client, entry.clarify_id, {"answer": "Thursday"}, query)
        assert first.status_code == retry.status_code == 200
        assert retry.json()["replayed"] is True
        assert entry.event.is_set() and entry.response == "Thursday"
    else:
        entry.event.set()  # the producer's wait ended without an answer
    house.end(outcome, request=entry.clarify_id)
    house.end(outcome, request=entry.clarify_id)
    assert len(house.pushes) == 4  # one update per phone, despite retries
    assert house.lines() == ([] if outcome == "submitted" else OPEN)
    assert _list(client, query).json()["asks"] == []
    if outcome == "timed_out":
        gone = _answer(client, entry.clarify_id, {"answer": "Thursday"}, query)
        assert (gone.status_code, gone.json()["error"]) == (410, "ask_gone")
        assert house.lines() == OPEN  # stale HTTP answer must not dismiss Answer Now
        house.ask("next", prompt="Morning or afternoon?")
        assert house.lines() == ["Asks: Morning or afternoon?"]
        assert not house.store.question_open(entry.clarify_id)


# ---------------------------------------------------------------------------------------------------------------------
# a real SessionAuthority
# ---------------------------------------------------------------------------------------------------------------------

def test_real_session_authority_end_to_end(watch, tmp_path, monkeypatch):
    """A turn on Hermes's own ``SessionAuthority`` asks a question, then a command approval, and waits on Hermes's own
    waiters; the watch lists each, answers it, and the turn goes on with the answers."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session
    from hermes_cli import web_server_sessions
    import hermes_constants
    from agent import secret_scope
    monkeypatch.setattr(secret_scope, "_MULTIPLEX_ACTIVE", False)
    monkeypatch.setattr(hermes_constants, "_PINNED_PROCESS_HERMES_HOME", None, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(run, "_load_gateway_config", lambda: {"platform_toolsets": {"cli": []}})
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    holder, got = {}, {}
    clarify, gate = _clarify(), _gate()

    async def turn(event):
        authority, sid = holder["authority"], holder["sid"]
        generation = authority.executing.get(sid)
        live = authority.sessions[sid]
        kwargs = {"authority": {}} if "authority" in inspect.signature(clarify.register).parameters else {}
        entry = clarify.register("c-e2e-1", live.route, "Which trail?", ["Short", "Long"], False, **kwargs)
        authority.register_clarify(sid, generation, entry)
        got["answer"] = await asyncio.to_thread(clarify.wait_for_response, "c-e2e-1", 15)
        data = {"request_id": "req-e2e-1", "command": "make build", "description": "runs the build"}
        approval = SimpleNamespace(data=dict(data), event=threading.Event(), result=None, reason=None,
                                   cancelled=None, expired=False, observers=[], settle=None, authority={},
                                   card_deny_only=False, acknowledged=False)
        with gate._lock:
            gate._gateway_queues.setdefault(live.route, []).append(approval)
        authority.register_approval(sid, generation, live.route, data)
        await asyncio.to_thread(approval.event.wait, 15)
        got["choice"] = approval.result
        return "done"

    runner = SimpleNamespace(_session_db=store._db, session_store=store, adapters={}, _draining=False,
                             _handle_message=turn, _cached_agent_for=lambda route: None,
                             _adapter_for_source=lambda source: None)

    def context(request, profile):
        who = request.headers.get("authorization", "")[len("Bearer "):]
        if not who:
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="Unauthorized")
        authority = holder["authority"]
        return authority, SessionActor(who, authority.profile_id, OPERATOR, "http")
    monkeypatch.setattr(web_server_sessions, "_session_mutation_context", context)
    app = FastAPI()
    app.include_router(watch.router, prefix="/api/plugins/hermes-hq-push")
    app.include_router(watch.asks_router, prefix="/api/plugins/hermes-hq-push")
    try:
        with TestClient(app) as client:
            async def build():
                authority = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id="owner")
                maker = SessionActor("alice", authority.profile_id, frozenset({"session:create", "session:read"}),
                                     "fixture")
                ref = create_local_session(authority, maker, {"request_id": "make-chat", "source": "tui",
                                                              "cwd": str(tmp_path), "model": "m", "toolsets": []})
                return authority, ref.session_id
            authority, sid = client.portal.call(build)
            holder["authority"], holder["sid"] = authority, sid
            query = f"session={sid}&bot=default"
            assert _list(client, query).json()["asks"] == []
            missing = _list(client, "session=nope&bot=default")
            assert (missing.status_code, missing.json()["error"]) == (404, "not_found")
            sent = client.post(f"{PREFIX}/sessions/{sid}/messages?profile=default", headers=ALICE,
                               json={"client_id": "watch-msg-0001", "text": "plan a walk"})
            assert sent.status_code == 202, sent.text

            def waiting(kind):
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    body = _list(client, query).json()
                    found = [view for view in body.get("asks", []) if view["kind"] == kind]
                    if found:
                        return found
                    time.sleep(0.05)
                raise AssertionError(f"no {kind} waited")

            [question] = waiting("question")
            assert question == {"id": "c-e2e-1", "kind": "question", "question": "Which trail?",
                                "choices": ["Short", "Long"], "multi_select": False, "allows_text": True,
                                **({"timeout_s": question["timeout_s"]} if "timeout_s" in question else {})}
            assert _list(client, query, headers=BOB).status_code == 403
            assert _answer(client, "c-e2e-1", {"answer": "Long"}, query, headers=BOB).status_code == 403
            answered = _answer(client, "c-e2e-1", {"answer": "Long"}, query)
            assert answered.status_code == 200, answered.text
            [approval] = waiting("approval")
            assert approval["id"] == "req-e2e-1" and approval["command"] == "make build"
            assert approval["choices"][0] == "once" and approval["choices"][-1] == "deny"
            decided = _answer(client, "req-e2e-1", {"decision": "approve"}, query)
            assert decided.status_code == 200, decided.text
            deadline = time.monotonic() + 15
            while "choice" not in got and time.monotonic() < deadline:
                time.sleep(0.05)
            assert got == {"answer": "Long", "choice": "once"}
            assert authority.sessions[sid].subscribers == {}

            async def settle():
                task = getattr(authority.sessions[sid], "task", None)
                if task is not None:
                    await asyncio.wait_for(asyncio.shield(task), 10)
            client.portal.call(settle)
            assert _list(client, query).json()["asks"] == []
    finally:
        for entry in list(getattr(gate, "_gateway_queues", {}).values()):
            for waiter in entry:
                waiter.event.set()
        store.close_all_db_handles()


def test_a_compressed_chat_by_the_id_the_iphone_hands_the_watch(watch, tmp_path, monkeypatch):
    """A long Bot Chat Hermes compressed goes on in a new segment. The iPhone's bot list hands the watch that segment's id
    (the lineage tip, ``resolved_id``: the id its history opens), while Hermes runs the chat's turns and keeps its
    questions under the chat's first id. Asked by the tip, the watch still lists the question and answers it, and the
    chat's state reads; before, Hermes's ``authorize`` refused the tip and every poll was a 500 the watch drops."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session
    from hermes_cli import web_server_sessions
    import hermes_constants
    from agent import secret_scope
    monkeypatch.setattr(secret_scope, "_MULTIPLEX_ACTIVE", False)
    monkeypatch.setattr(hermes_constants, "_PINNED_PROCESS_HERMES_HOME", None, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(run, "_load_gateway_config", lambda: {"platform_toolsets": {"cli": []}})
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    holder, got = {}, {}
    clarify = _clarify()

    async def turn(event):
        authority, sid = holder["authority"], holder["sid"]
        live = authority.sessions[sid]
        kwargs = {"authority": {}} if "authority" in inspect.signature(clarify.register).parameters else {}
        entry = clarify.register("c-tip-1", live.route, "Which trail?", ["Short", "Long"], False, **kwargs)
        authority.register_clarify(sid, authority.executing.get(sid), entry)
        got["answer"] = await asyncio.to_thread(clarify.wait_for_response, "c-tip-1", 15)
        return "done"

    runner = SimpleNamespace(_session_db=store._db, session_store=store, adapters={}, _draining=False,
                             _handle_message=turn, _cached_agent_for=lambda route: None,
                             _adapter_for_source=lambda source: None)

    def context(request, profile):
        authority = holder["authority"]
        return authority, SessionActor(request.headers.get("authorization", "")[len("Bearer "):],
                                       authority.profile_id, OPERATOR, "http")
    monkeypatch.setattr(web_server_sessions, "_session_mutation_context", context)
    app = FastAPI()
    app.include_router(watch.router, prefix="/api/plugins/hermes-hq-push")
    app.include_router(watch.asks_router, prefix="/api/plugins/hermes-hq-push")
    try:
        with TestClient(app) as client:
            async def build():
                authority = await initialize_session_authority(runner, profile_id=str(tmp_path), instance_id="owner")
                maker = SessionActor("alice", authority.profile_id, frozenset({"session:create", "session:read"}),
                                     "fixture")
                ref = create_local_session(authority, maker, {"request_id": "make-chat", "source": "tui",
                                                              "cwd": str(tmp_path), "model": "m", "toolsets": []})
                live = authority.sessions[ref.session_id]
                history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "answer"}]
                for parent, child in ((ref.session_id, "segment-1"), ("segment-1", "segment-2")):
                    store._record_gateway_session_peer(parent, live.route, live.source)
                    from persistence.conversation.lineage import CompressionChild
                    from persistence.conversation.messages import NewMessage
                    persistence = authority.persistence
                    assert persistence.coordination.try_acquire_compression_lock(session_id=parent, holder="fixture")
                    try:
                        persistence.lineage.publish_compression_child(
                            parent, CompressionChild(session_id=child, source=persistence.sessions.get(parent).source),
                            [NewMessage(role=m["role"], content=m["content"]) for m in history],
                            compression_lock_holder="fixture")
                    finally:
                        persistence.coordination.release_compression_lock(session_id=parent, holder="fixture")
                    store._record_gateway_session_peer(child, live.route, live.source)
                return authority, ref.session_id
            authority, sid = client.portal.call(build)
            holder["authority"], holder["sid"] = authority, sid
            tip = authority.persistence.lineage.tip(sid)
            assert tip == "segment-2" and tip != sid
            by_tip = f"session={tip}&bot=default"
            assert _list(client, by_tip).json()["asks"] == []
            sent = client.post(f"{PREFIX}/sessions/{sid}/messages?profile=default", headers=ALICE,
                               json={"client_id": "watch-msg-0001", "text": "plan a walk"})
            assert sent.status_code == 202, sent.text
            deadline, found = time.monotonic() + 15, []
            while not found and time.monotonic() < deadline:
                listed = _list(client, by_tip)
                assert listed.status_code == 200, listed.text
                found = listed.json()["asks"]
                time.sleep(0.05)
            assert [ask["id"] for ask in found] == ["c-tip-1"] and listed.json()["working"] is True
            state = client.get(f"{PREFIX}/sessions/{tip}/state?profile=default", headers=ALICE)
            assert state.status_code == 200 and state.json()["working"] is True, state.text
            answered = _answer(client, "c-tip-1", {"answer": "Long"}, by_tip)
            assert answered.status_code == 200, answered.text
            deadline = time.monotonic() + 15
            while "answer" not in got and time.monotonic() < deadline:
                time.sleep(0.05)
            assert got == {"answer": "Long"}

            async def settle():
                task = getattr(authority.sessions[sid], "task", None)
                if task is not None:
                    await asyncio.wait_for(asyncio.shield(task), 10)
            client.portal.call(settle)
    finally:
        store.close_all_db_handles()
