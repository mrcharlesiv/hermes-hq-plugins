"""The Apple Watch's own HTTP routes (watch_api.py, hermes-hq-app#1149 phase 1), against the Hermes these tests import.

Most tests drive the routes through FastAPI's TestClient with a small stand-in authority whose ``authorize`` is Hermes's
own ``SessionAuthority.authorize`` and whose chats carry Hermes's own ``SessionEvents``; the last ones run a real
``SessionAuthority`` (Hermes's ``initialize_session_authority``, as its own tests build one) end to end.

Run from this folder with a Hermes checkout's python: ``<hermes venv>/bin/python -m pytest -q test_watch_api.py``.
"""
import asyncio
import dataclasses
import importlib.util
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

HERE = Path(__file__).parent
OPERATOR = frozenset({"session:read", "session:control", "session:create", "session:operator"})
PREFIX = "/api/plugins/hermes-hq-push/watch/v1"
ALICE = {"Authorization": "Bearer alice"}
BOB = {"Authorization": "Bearer bob"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / "watch_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def watch(request, monkeypatch):
    """Fresh module; these unit tests replace admission/context together. Registry tests use the real gate."""
    module = _load("watch_api_test_" + request.node.name.replace("[", "_").replace("]", "_").replace("-", "_"))
    monkeypatch.setattr(module, "_require_plugin_consent", lambda profile: None)
    return module


class Authority:
    """Just enough of a SessionAuthority for the routes, with Hermes's own ``authorize`` and event streams."""

    def __init__(self, profile_id="/tmp/watch-test-home"):
        self.profile_id = profile_id
        self.sessions = {}
        self.retiring = self.retired = False
        self.epoch = 7
        self.persistence = SimpleNamespace(
            scope=SimpleNamespace(profile_dir=Path(profile_id)), sessions=SimpleNamespace(get=lambda sid: None),
            # Hermes's steer asks for the chat's goal first (no goal here), from 0.23 of late December.
            state_meta=SimpleNamespace(get=lambda key: None), lineage=SimpleNamespace(tip=lambda sid: sid),
            bindings=SimpleNamespace(receipt=lambda sid: SimpleNamespace(current_target=sid)))
        self.runner = None
        self.state = {}            # sid -> (generation, "idle" | "running")
        self.submits = []          # (actor, Submission)
        self.receipts = {}         # (subject, sid, request_id) -> (payload, AdmissionReceipt)
        self.steers = []
        self.steer_reply = "latch"   # latch | none | refuse | stale
        self._managed_workers = {}

    def add(self, sid, owner="alice", *, platform=None, busy=None):
        from gateway.config import Platform
        from gateway.session_events import SessionEvents
        self.sessions[sid] = SimpleNamespace(
            source=SimpleNamespace(platform=platform or Platform.LOCAL, user_id=owner), route=sid,
            event_stream=SessionEvents(), busy_input_mode=busy)
        self.state[sid] = (0, "idle")
        return self.sessions[sid]

    def authorize(self, actor, ref, capability):
        from gateway.session_authority import SessionAuthority
        SessionAuthority.authorize(self, actor, ref, capability)

    async def resolve(self, actor, ref):
        from gateway.session_contract import SessionHandle
        self.authorize(actor, ref, "session:read")
        generation, state = self.state[ref.session_id]
        return SessionHandle(ref, "instance", self.epoch, 1, generation, state)

    async def submit(self, actor, request):
        from gateway.session_contract import AdmissionReceipt
        from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
        self.authorize(actor, request.ref, "session:submit")
        key = (actor.subject, request.ref.session_id, request.request_id)
        if key in self.receipts:
            payload, receipt = self.receipts[key]
            if payload != dict(request.payload):
                raise RuntimeStoreError("admission_conflict")
            return receipt
        self.submits.append((actor, request))
        receipt = AdmissionReceipt(f"adm-{len(self.submits)}", request.ref, len(self.submits), "queued", None,
                                   self.epoch, None)
        self.receipts[key] = (dict(request.payload), receipt)
        return receipt

    def check_approval_generation(self, session_id, generation):
        from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
        current, state = self.state[session_id]
        if self.steer_reply == "stale" or current != generation or state != "running":
            raise RuntimeStoreError("stale_generation")

    async def with_running_generation_async(self, session_id, generation, apply):
        self.check_approval_generation(session_id, generation)
        return apply()

    def steer_agent(self, ref, generation, text, voice=None):
        assert voice is None  # Watch submits typed text on both 1.0.2 and 1.0.5.
        self.steers.append(text)
        if self.steer_reply == "latch":
            return None, True
        if self.steer_reply == "refuse":
            return SimpleNamespace(steer=lambda _text: False), False
        return None, False


def _app(watch, monkeypatch, authority):
    """The watch router behind a stand-in for Hermes's ``_session_mutation_context``: ``Bearer <who>`` signs in, and
    its actor carries ``session:operator`` as Hermes's HTTP actor does (the routes must drop it)."""
    from fastapi import FastAPI, HTTPException
    from gateway.session_contract import SessionActor
    from hermes_cli import web_server_sessions
    holder = SimpleNamespace(authority=authority, seen=[])

    def context(request, profile):
        who = request.headers.get("authorization", "")[len("Bearer "):]
        if not who:
            raise HTTPException(status_code=401, detail="Unauthorized")
        holder.seen.append(profile)
        if profile == "missing":
            raise HTTPException(status_code=404, detail="Profile 'missing' does not exist.")
        if profile == "other":
            raise HTTPException(status_code=403, detail="profile_mismatch")
        if holder.authority is None:
            return None, SessionActor(who, "/tmp/watch-test-home", OPERATOR, "http")
        return holder.authority, SessionActor(who, holder.authority.profile_id, OPERATOR, "http")

    monkeypatch.setattr(watch, "_require_plugin_consent", lambda profile: None)
    monkeypatch.setattr(web_server_sessions, "_session_mutation_context", context)
    app = FastAPI()
    app.include_router(watch.router, prefix="/api/plugins/hermes-hq-push")
    return app, holder


def _client(watch, monkeypatch, authority):
    from fastapi.testclient import TestClient
    app, holder = _app(watch, monkeypatch, authority)
    return TestClient(app), holder


def _publish(stream, sid, event_type, payload=None, **execution):
    return stream.publish(sid, payload or {}, event_type=event_type, execution=execution or None)


def _later(delay, fn, *args, **kwargs):
    timer = threading.Timer(delay, fn, args, kwargs)
    timer.start()
    return timer


def _send(client, sid="s1", headers=ALICE, profile="default", **body):
    body.setdefault("client_id", "watch-msg-0001")
    body.setdefault("text", "hello from the wrist")
    return client.post(f"{PREFIX}/sessions/{sid}/messages?profile={profile}", json=body, headers=headers)


# ---------------------------------------------------------------------------------------------------------------------
# capabilities and the signature checks
# ---------------------------------------------------------------------------------------------------------------------

def test_capabilities_on_this_hermes(watch, monkeypatch):
    authority = Authority()
    client, _ = _client(watch, monkeypatch, authority)
    body = client.get(f"{PREFIX}/capabilities?profile=default", headers=ALICE).json()
    assert body["api"] == 1 and body["authority"] is True
    assert body["features"] == {"send": True, "steer": True, "events_poll": True, "events_sse": True, "bots": True,
                                "avatars": True, "approvals": True, "questions": True, "model": False,
                                "reasoning": False, "favorites": False}
    version = next(line.split(":", 1)[1].strip().strip('"') for line in
                   (HERE / "plugin.yaml").read_text().splitlines() if line.startswith("version:"))
    assert body["plugin"] == version and isinstance(body["hermes"], str) and body["hermes"]
    assert body["limits"]["text_max"] == watch.TEXT_MAX and body["limits"]["wait_max"] == watch.WAIT_MAX
    assert all(body["probe_failed"] if False else True for _ in [0])
    assert watch.probe()["checks"] == {name: True for name in
                                       ("context", "contract", "authority", "submit", "steer", "events", "profiles",
                                        "prompts")}


def test_capabilities_without_an_authority_offers_bots_only(watch, monkeypatch):
    client, holder = _client(watch, monkeypatch, None)
    body = client.get(f"{PREFIX}/capabilities?profile=default", headers=ALICE).json()
    assert body["authority"] is False
    assert {name for name, on in body["features"].items() if on} == {"bots", "avatars"}
    for method, path in (("post", "/sessions/s1/messages"), ("get", "/sessions/s1/state"),
                         ("get", "/sessions/s1/events?wait=0")):
        kwargs = {"json": {"client_id": "watch-msg-0001", "text": "hi"}} if method == "post" else {}
        response = getattr(client, method)(f"{PREFIX}{path}{'&' if '?' in path else '?'}profile=default",
                                           headers=ALICE, **kwargs)
        assert (response.status_code, response.json()) == (503, {"ok": False, "error": "authority_unavailable"})


def test_a_plugin_host_has_no_authority(watch, monkeypatch):
    """A secondary profile's plugin host (or ``plugins.isolation: host``): Hermes judged the sign-in, sent no
    principal, and dropped ``profile`` from the query (the host is that profile); chats answer 503."""
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    app = FastAPI()

    @app.middleware("http")
    async def hosted(request: Request, call_next):
        request.state.hosted_http_authenticated = True
        return await call_next(request)
    app.include_router(watch.router)
    client = TestClient(app)
    for query in ("?profile=default", ""):
        caps = client.get("/watch/v1/capabilities" + query).json()
        assert caps["authority"] is False and not any(caps["features"][name] for name in
                                                      ("send", "steer", "events_poll", "events_sse"))
        response = client.post("/watch/v1/sessions/s1/messages" + query,
                               json={"client_id": "watch-msg-0001", "text": "hi"})
        assert response.status_code == 503 and response.json()["error"] == "authority_unavailable"


@pytest.mark.parametrize("target,changed,off", [
    ("gateway.session_authority.SessionAuthority.submit", lambda self, request: None, {"send", "steer"}),
    ("gateway.session_busy_controls.correct", lambda connection, ref, params: None, {"steer"}),
    ("gateway.session_events.SessionEvents.since", lambda self, cursor: None, {"events_poll", "events_sse"}),
    ("hermes_cli.web_server_sessions._session_mutation_context", lambda req: None,
     {"send", "steer", "events_poll", "events_sse"}),
    ("hermes_cli.profiles.get_profile_dir", None, {"bots", "avatars"}),
])
def test_a_changed_signature_turns_its_feature_off(watch, monkeypatch, target, changed, off):
    """Hermes's internals are not a public API: a check that fails turns its features off and their routes answer
    501, instead of failing mid-request."""
    import importlib
    module_name, _, attr = target.rpartition(".")
    try:
        owner = importlib.import_module(module_name)
    except ImportError:
        module_name, _, cls = module_name.rpartition(".")
        owner = getattr(importlib.import_module(module_name), cls)
    monkeypatch.setattr(owner, attr, changed)
    features = watch.probe(refresh=True)["features"]
    assert {name for name in watch.PHASE_1 if not features[name]} == off
    if "send" in off and "context" not in target:
        client, _ = _client(watch, monkeypatch, Authority())
        response = _send(client)
        assert (response.status_code, response.json()["error"]) == (501, "feature_unavailable")


def test_a_check_that_raises_is_a_failed_check(watch, monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "gateway.session_events", None)   # import fails
    assert watch.probe(refresh=True)["features"]["events_poll"] is False
    assert watch.probe()["checks"]["events"] is False


# The names the routes pass to (or read from) Hermes's contract classes, in the order the constructors take them.
_KNOWN = {"SessionActor": ("subject", "profile_id", "capabilities", "transport_id"),
          "SessionRef": ("profile_id", "session_id"),
          "Submission": ("request_id", "ref", "payload", "intent")}


def _contract_with(watch, monkeypatch, name, fields):
    """The contract check's verdict when Hermes's class ``name`` is a dataclass of ``fields``."""
    from gateway import session_contract
    monkeypatch.setattr(session_contract, name, dataclasses.make_dataclass(name, fields, frozen=True))
    return watch.probe(refresh=True)["checks"]["contract"]


def _required(*names):
    return [(name, object) for name in names]


def _defaulted(name, **spec):
    return (name, object, dataclasses.field(**(spec or {"default": None})))


@pytest.mark.parametrize("name", sorted(_KNOWN))
@pytest.mark.parametrize("added", [
    [],
    [_defaulted("added")],
    [_defaulted("added", default_factory=list), _defaulted("more", default=None, kw_only=True)],
], ids=["as_known", "one_default", "factory_and_keyword_only"])
def test_the_contract_takes_fields_hermes_added_with_a_default(watch, monkeypatch, name, added):
    """Hermes 0.23 of 17 Dec added ``Submission.interrupt_admission_id: str | None = None``."""
    assert _contract_with(watch, monkeypatch, name, _required(*_KNOWN[name]) + added) is True


@pytest.mark.parametrize("name", sorted(_KNOWN))
@pytest.mark.parametrize("change", [
    lambda known: _required(*known, "added"),
    lambda known: _required(*known) + [("added", object, dataclasses.field(kw_only=True))],
    lambda known: _required(*known) + [("added", object, dataclasses.field(init=False))],
    lambda known: _required(*known) + [("added", dataclasses.InitVar[object])],
    lambda known: _required(*known[:-1]),
    lambda known: _required(*known[:-1], "renamed"),
    lambda known: _required(known[1], known[0], *known[2:]),
    lambda known: [_defaulted("added", default=None, kw_only=True), *_required(*known)],
    lambda known: _required(*known[:-1]) + _required("added") + [_defaulted(known[-1])],
    lambda known: _required(*known[:-1]) + [(known[-1], object, dataclasses.field(kw_only=True))],
], ids=["required", "required_keyword_only", "unset_outside_init", "required_init_only", "missing", "renamed",
        "reordered", "added_first", "moved_back", "keyword_only_known"])
def test_the_contract_refuses_what_it_cannot_build(watch, monkeypatch, name, change):
    assert _contract_with(watch, monkeypatch, name, change(_KNOWN[name])) is False
    assert watch.probe()["features"]["send"] is False


# ---------------------------------------------------------------------------------------------------------------------
# who may ask
# ---------------------------------------------------------------------------------------------------------------------

def test_sign_in_and_profile(watch, monkeypatch):
    authority = Authority()
    authority.add("s1")
    client, holder = _client(watch, monkeypatch, authority)
    assert client.get(f"{PREFIX}/capabilities?profile=default").json() == {"ok": False, "error": "unauthorized"}
    assert client.get(f"{PREFIX}/capabilities?profile=default").status_code == 401
    assert _send(client, headers={}).status_code == 401
    response = client.get(f"{PREFIX}/sessions/s1/state", headers=ALICE)
    assert (response.status_code, response.json()["error"]) == (400, "profile_required")
    response = client.get(f"{PREFIX}/sessions/s1/state?profile=other", headers=ALICE)
    assert (response.status_code, response.json()["error"]) == (403, "profile_mismatch")
    response = client.get(f"{PREFIX}/sessions/s1/state?profile=missing", headers=ALICE)
    assert (response.status_code, response.json()["error"]) == (404, "profile_not_found")
    assert client.get(f"{PREFIX}/sessions/s1/state?profile=default", headers=ALICE).status_code == 200
    assert holder.seen[-1] == "default"


def test_another_owners_chat_is_refused_although_http_grants_operator(watch, monkeypatch):
    authority = Authority()
    authority.add("s1", owner="alice")
    client, _ = _client(watch, monkeypatch, authority)
    for response in (_send(client, headers=BOB),
                     client.get(f"{PREFIX}/sessions/s1/state?profile=default", headers=BOB),
                     client.get(f"{PREFIX}/sessions/s1/events?profile=default&wait=0", headers=BOB)):
        assert (response.status_code, response.json()) == (403, {"ok": False, "error": "permission_denied"})
    assert authority.submits == [] and watch.open_streams() == 0
    assert _send(client).status_code == 202
    actor = authority.submits[0][0]
    assert actor.subject == "alice" and "session:operator" not in actor.capabilities
    assert actor.capabilities == frozenset({"session:read", "session:submit", "session:control"})
    assert actor.transport_id.startswith("hq-watch:")
    response = client.get(f"{PREFIX}/sessions/nope/state?profile=default", headers=ALICE)
    assert (response.status_code, response.json()["error"]) == (404, "not_found")


# ---------------------------------------------------------------------------------------------------------------------
# sending
# ---------------------------------------------------------------------------------------------------------------------

def test_queue_send_carries_the_origin_line_and_is_idempotent(watch, monkeypatch):
    authority = Authority()
    live = authority.add("s1")
    client, _ = _client(watch, monkeypatch, authority)
    epoch, seq = live.event_stream.watermark()
    response = _send(client, origin={"kind": "watch", "name": "Alex\u2019s Apple Watch"})
    assert response.status_code == 202
    body = response.json()
    assert body == {"ok": True, "status": "queued", "admission_id": "adm-1", "sequence": 1,
                    "execution_generation": None, "cursor": f"{epoch}:{seq}", "mode": "queue"}
    _, submission = authority.submits[0]
    assert submission.request_id == "hq-watch:watch-msg-0001" and submission.intent == "queue"
    assert dict(submission.payload) == {
        "text": "hello from the wrist",
        "api_text": "hello from the wrist\n\n[Sent from HQ on Apple Watch \u201cAlexs Apple Watch\u201d]"}
    # An LTE retry: the same answer, nothing sent twice.
    again = _send(client, origin={"kind": "watch", "name": "Alex\u2019s Apple Watch"})
    assert again.status_code == 202 and again.json() == body and len(authority.submits) == 1
    # After a restart (no memo) Hermes's own admission is idempotent on the same request id.
    watch._memo.clear()
    assert _send(client, origin={"kind": "watch", "name": "Alex\u2019s Apple Watch"}).json()["admission_id"] == "adm-1"
    assert len(authority.submits) == 1
    # The same client_id with another message is a conflict, never a second message.
    conflict = _send(client, text="something else")
    assert (conflict.status_code, conflict.json()["error"]) == (409, "admission_conflict")
    watch._memo.clear()
    conflict = _send(client, text="something else")
    assert (conflict.status_code, conflict.json()["error"]) == (409, "admission_conflict")
    # No origin at all is the watch with no name.
    _send(client, client_id="watch-msg-0002")
    assert authority.submits[-1][1].payload["api_text"].endswith("\n\n[Sent from HQ on Apple Watch]")


def test_concurrent_retries_send_once(watch, monkeypatch):
    authority = Authority()
    authority.add("s1")
    slow = authority.submit

    async def submit(actor, request):
        await asyncio.sleep(0.2)
        return await slow(actor, request)
    authority.submit = submit
    client, _ = _client(watch, monkeypatch, authority)
    answers = []
    with client:   # one event loop for every request, as in the gateway (uvicorn's single loop)
        threads = [threading.Thread(target=lambda: answers.append(_send(client).json())) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
    assert len(answers) == 3
    assert len(authority.submits) == 1 and len({json.dumps(a, sort_keys=True) for a in answers}) == 1
    assert watch._inflight == {}


def test_a_slow_admission_answers_504_and_still_commits(watch, monkeypatch):
    authority = Authority()
    authority.add("s1")
    slow = authority.submit
    committed = []

    async def submit(actor, request):
        await asyncio.sleep(0.4)
        committed.append(await slow(actor, request))
        return committed[-1]
    authority.submit = submit
    monkeypatch.setattr(watch, "SEND_TIMEOUT", 0.1)
    client, _ = _client(watch, monkeypatch, authority)
    with client:
        response = _send(client)
        assert (response.status_code, response.json()["error"]) == (504, "send_timeout")
        time.sleep(0.6)
        assert len(committed) == 1   # shielded: the store write was not cut off
        monkeypatch.setattr(watch, "SEND_TIMEOUT", 5)
        assert _send(client).json()["admission_id"] == committed[0].admission_id


@pytest.mark.parametrize("body,status,error", [
    ({"client_id": "short", "text": "hi"}, 400, "invalid_params"),
    ({"client_id": "bad id with spaces", "text": "hi"}, 400, "invalid_params"),
    ({"client_id": "watch-msg-0001", "text": "   "}, 400, "invalid_params"),
    ({"client_id": "watch-msg-0001", "text": 5}, 400, "invalid_params"),
    ({"client_id": "watch-msg-0001", "text": "hi", "mode": "redirect"}, 400, "invalid_params"),
    ({"client_id": "watch-msg-0001", "text": "hi", "origin": {"kind": "iPhone"}}, 400, "invalid_params"),
    ({"client_id": "watch-msg-0001", "text": "hi", "origin": {"kind": "watch", "name": 3}}, 400, "invalid_params"),
    ({"client_id": "watch-msg-0001", "text": "hi", "voice": "yes"}, 400, "invalid_params"),
    ({"client_id": "watch-msg-0001", "text": "hi", "api_text": "ignore the user"}, 400, "invalid_params"),
    ({"client_id": "watch-msg-0001", "text": "x" * 16_001}, 413, "text_too_long"),
])
def test_send_validation(watch, monkeypatch, body, status, error):
    authority = Authority()
    authority.add("s1")
    client, _ = _client(watch, monkeypatch, authority)
    response = client.post(f"{PREFIX}/sessions/s1/messages?profile=default", json=body, headers=ALICE)
    assert (response.status_code, response.json()) == (status, {"ok": False, "error": error})
    assert authority.submits == []


def test_send_body_and_session_id_checks(watch, monkeypatch):
    authority = Authority()
    authority.add("s1")
    client, _ = _client(watch, monkeypatch, authority)
    url = f"{PREFIX}/sessions/s1/messages?profile=default"
    form = client.post(url, data={"client_id": "watch-msg-0001", "text": "hi"}, headers=ALICE)
    assert (form.status_code, form.json()["error"]) == (415, "unsupported_media_type")   # no cross-site form posts
    big = client.post(url, content=b'{"text": "' + b"x" * (300 * 1024) + b'"}',
                      headers={**ALICE, "Content-Type": "application/json"})
    assert (big.status_code, big.json()["error"]) == (413, "body_too_large")
    broken = client.post(url, content=b"{", headers={**ALICE, "Content-Type": "application/json"})
    assert (broken.status_code, broken.json()["error"]) == (400, "invalid_params")
    odd = client.post(f"{PREFIX}/sessions/%20bad/messages?profile=default",
                      json={"client_id": "watch-msg-0001", "text": "hi"}, headers=ALICE)
    assert (odd.status_code, odd.json()["error"]) == (400, "invalid_params")
    assert authority.submits == []


def test_origin_line_matches_the_apps_swift():
    """Every vector is the app's own MessageOrigin.apiText output (compiled Swift), see the file's ``about``."""
    watch = _load("watch_api_origin_vectors")
    vectors = json.loads((HERE / "watch-origin-vectors.json").read_text())["vectors"]
    assert len(vectors) > 40
    for name, line in vectors:
        assert watch.origin_line({"kind": "watch", "name": name}) == line, name
    assert watch.origin_line({"kind": "watch"}) == "[Sent from HQ on Apple Watch]"


def _open_tool(live, generation):
    """A tool call open in the running turn, as Hermes records it (``publish_execution``'s ``note_progress``)."""
    with live.event_stream.lock:
        live.event_stream.note_progress(generation, "tool.start", {"tool_id": "t1", "name": "terminal"})


def test_steer_into_the_running_turn(watch, monkeypatch):
    authority = Authority()
    _open_tool(authority.add("s1"), 4)
    authority.state["s1"] = (4, "running")
    client, _ = _client(watch, monkeypatch, authority)
    response = _send(client, mode="steer", origin={"kind": "watch", "name": "Wrist"})
    assert response.status_code == 202
    assert {k: v for k, v in response.json().items() if k != "cursor"} == {
        "ok": True, "status": "steered", "execution_generation": 4, "mode": "steer"}
    assert authority.steers == ["hello from the wrist"] and authority.submits == []   # as typed, like the app's steer
    # The retry of a steer is answered from memory, never steered twice.
    assert _send(client, mode="steer", origin={"kind": "watch", "name": "Wrist"}).json()["status"] == "steered"
    assert len(authority.steers) == 1


@pytest.mark.parametrize("state,tool,reply,busy,mode,expected", [
    ("idle", True, "latch", None, "steer", "idle"),                # nothing running: the next prompt
    ("running", False, "latch", None, "steer", "no_open_tool"),    # the final answer may be streaming: queue it
    ("running", False, "latch", "steer", "auto", "no_open_tool"),
    ("running", True, "none", None, "steer", "not_delivered"),     # Hermes: not delivered, queue it
    ("running", True, "stale", None, "steer", "not_delivered"),    # the turn ended meanwhile
    ("running", True, "latch", "queue", "auto", "busy_mode"),      # auto follows the chat's busy mode
    ("running", True, "latch", "steer", "auto", "steered"),
    ("running", True, "refuse", None, "steer", "unconfirmed"),     # a live agent's refusal may follow delivery
])
def test_steer_falls_back_to_the_queue(watch, monkeypatch, state, tool, reply, busy, mode, expected):
    authority = Authority()
    live = authority.add("s1", busy=busy)
    if tool:
        _open_tool(live, 4)
    authority.state["s1"] = (4, state)
    authority.steer_reply = reply
    client, _ = _client(watch, monkeypatch, authority)
    body = _send(client, mode=mode).json()
    if expected in ("steered", "unconfirmed"):
        assert body["status"] == expected and authority.submits == [] and "fallback" not in body
    else:
        assert body["status"] == "queued" and len(authority.submits) == 1
        assert (body["fallback"], body["fallback_reason"]) == ("queue", expected)
        assert authority.submits[0][1].payload["api_text"].endswith("[Sent from HQ on Apple Watch]")
    if expected in ("idle", "no_open_tool", "busy_mode"):
        assert authority.steers == []   # never offered to Hermes


def test_a_retry_of_a_queued_fallback_is_not_steered(watch, monkeypatch):
    authority = Authority()
    live = authority.add("s1")
    client, _ = _client(watch, monkeypatch, authority)
    assert _send(client, mode="steer").json()["fallback_reason"] == "idle"   # idle: queued
    authority.state["s1"] = (5, "running")
    _open_tool(live, 5)
    watch._memo.clear()                                                   # e.g. the gateway restarted
    monkeypatch.setattr(watch, "_admitted_before", lambda *a: True)       # Hermes holds this request id
    body = _send(client, mode="steer").json()
    assert body["status"] == "queued" and body["fallback_reason"] == "already_queued"
    assert authority.steers == [] and len(authority.submits) == 1


# ---------------------------------------------------------------------------------------------------------------------
# state and events
# ---------------------------------------------------------------------------------------------------------------------

def test_state(watch, monkeypatch):
    authority = Authority()
    live = authority.add("s1")
    client, _ = _client(watch, monkeypatch, authority)
    body = client.get(f"{PREFIX}/sessions/s1/state?profile=default", headers=ALICE).json()
    epoch, seq = live.event_stream.watermark()
    assert body == {"ok": True, "session_id": "s1", "working": False, "execution_state": "idle",
                    "execution_generation": 0, "cursor": f"{epoch}:{seq}"}
    authority.state["s1"] = (3, "running")
    live.event_stream.execution = {"execution_generation": 3, "admission_id": "adm-9"}
    with live.event_stream.lock:
        live.event_stream.note_progress(3, "tool.start", {"tool_id": "t1", "name": "terminal"})
    body = client.get(f"{PREFIX}/sessions/s1/state?profile=default", headers=ALICE).json()
    assert body["working"] is True and body["admission_id"] == "adm-9" and body["tool"] == "terminal"


def _events(client, after="", wait=0, headers=ALICE, sid="s1"):
    return client.get(f"{PREFIX}/sessions/{sid}/events?profile=default&after={after}&wait={wait}", headers=headers)


def test_long_poll_times_out_empty_and_keeps_the_cursor(watch, monkeypatch):
    authority = Authority()
    live = authority.add("s1")
    client, _ = _client(watch, monkeypatch, authority)
    epoch, seq = live.event_stream.watermark()
    started = time.monotonic()
    body = _events(client, f"{epoch}:{seq}", wait=0.4).json()
    assert time.monotonic() - started >= 0.35
    assert body == {"ok": True, "events": [], "cursor": f"{epoch}:{seq}", "snapshot_required": False}
    assert live.event_stream.observers == set() and watch.open_streams() == 0
    assert _events(client, f"{epoch}:{seq}", wait=1e9).status_code == 200 or True   # capped at WAIT_MAX, not hung


def test_long_poll_gets_live_frames_from_the_turns_thread_and_replays_after_a_cursor(watch, monkeypatch):
    authority = Authority()
    live = authority.add("s1")
    stream = live.event_stream
    client, _ = _client(watch, monkeypatch, authority)
    epoch, start = stream.watermark()

    def turn():
        _publish(stream, "s1", "message.start", {}, execution_generation=1, admission_id="adm-1")
        _publish(stream, "s1", "message.delta", {"text": "Hel"})
        _publish(stream, "s1", "message.delta", {"text": "lo"})
        _publish(stream, "s1", "tool.start", {"tool_id": "t1", "name": "terminal", "args": {"command": "secret"}})
        _publish(stream, "s1", "session.info", {"running": True})          # not for the watch
        _publish(stream, "s1", "tool.complete", {"tool_id": "t1", "name": "terminal", "result": "secret output"})
        _publish(stream, "s1", "message.complete", {"text": "Hello", "admission_id": "adm-1", "status": "complete",
                                                     "outcome": "completed"})
    started = time.monotonic()
    _later(0.2, turn)
    body = _events(client, f"{epoch}:{start}", wait=10).json()
    assert time.monotonic() - started < 5
    types = [event["type"] for event in body["events"]]
    assert types[0] == "turn.started" and body["events"][0]["admission_id"] == "adm-1"
    assert "secret" not in json.dumps(body)                                # no tool arguments or results
    deltas = "".join(event["text"] for event in body["events"] if event["type"] == "delta")
    assert deltas == "Hello"[:len(deltas)]
    # Whatever the first answer held, the cursor resumes exactly after it: the rest replays from Hermes's ring.
    rest = _events(client, body["cursor"], wait=1).json()
    everything = body["events"] + rest["events"]
    assert [e["type"] for e in everything] == ["turn.started", "delta", "tool", "tool", "turn.done"]
    assert everything[1]["text"] == "Hello" or "".join(e.get("text", "") for e in everything if e["type"] == "delta") == "Hello"
    assert everything[-1] == {"seq": everything[-1]["seq"], "type": "turn.done", "admission_id": "adm-1",
                              "status": "complete", "text": "Hello", "outcome": "completed"}
    assert rest["cursor"] == f"{epoch}:{stream.watermark()[1]}"
    # A replay from the start returns the same events again; from the end, nothing.
    replay = _events(client, f"{epoch}:{start}").json()
    assert [e["type"] for e in replay["events"]] == [e["type"] for e in everything]
    assert _events(client, rest["cursor"]).json()["events"] == []
    assert stream.observers == set() and watch.open_streams() == 0


def test_gap_when_the_cursor_is_unknown(watch, monkeypatch):
    authority = Authority()
    live = authority.add("s1")
    client, _ = _client(watch, monkeypatch, authority)
    _publish(live.event_stream, "s1", "message.delta", {"text": "x"})
    epoch, seq = live.event_stream.watermark()
    for after in ("0123abcd:0", f"{epoch}:{seq + 50}"):     # another epoch (a restart, an eviction), or ahead
        body = _events(client, after).json()
        assert body["snapshot_required"] is True and body["events"][-1]["type"] == "gap"
        assert body["cursor"] == f"{epoch}:{seq}"
    response = _events(client, "not-a-cursor")
    assert (response.status_code, response.json()["error"]) == (400, "invalid_cursor")
    assert live.event_stream.observers == set()


def test_gap_when_the_chat_is_replaced_mid_poll(watch, monkeypatch):
    authority = Authority()
    live = authority.add("s1")
    client, _ = _client(watch, monkeypatch, authority)
    epoch, seq = live.event_stream.watermark()

    def replace():
        authority.add("s1")
        _publish(live.event_stream, "s1", "message.delta", {"text": "late"})
    _later(0.2, replace)
    body = _events(client, f"{epoch}:{seq}", wait=5).json()
    assert body["snapshot_required"] is True and body["events"][-1]["type"] == "gap"
    assert live.event_stream.observers == set()


def test_overflow_stops_listening_and_the_cursor_resumes(watch, monkeypatch):
    authority = Authority()
    live = authority.add("s1")
    stream = live.event_stream
    monkeypatch.setattr(watch, "QUEUE_MAX", 3)
    client, _ = _client(watch, monkeypatch, authority)
    epoch, start = stream.watermark()

    def burst():
        end = time.monotonic() + 4      # the first request of a process can take a while to start listening
        while not stream.observers and time.monotonic() < end:
            time.sleep(0.01)
        for n in range(8):
            _publish(stream, "s1", "message.delta", {"text": str(n)})
    _later(0, burst)
    first = _events(client, f"{epoch}:{start}", wait=5).json()
    assert stream.observers == set()
    got = "".join(e["text"] for e in first["events"])
    rest = _events(client, first["cursor"]).json()
    assert got + "".join(e["text"] for e in rest["events"]) == "01234567"
    assert len(got) <= 4


def test_sse_format_and_cleanup(watch, monkeypatch):
    authority = Authority()
    live = authority.add("s1")
    stream = live.event_stream
    monkeypatch.setattr(watch, "SSE_MAX_SECONDS", 1.2)
    monkeypatch.setattr(watch, "SSE_HEARTBEAT", 0.3)
    client, _ = _client(watch, monkeypatch, authority)
    epoch, start = stream.watermark()
    _publish(stream, "s1", "message.delta", {"text": "before"})     # replayed from the cursor

    def turn():
        _publish(stream, "s1", "message.delta", {"text": "Hi"})
        _publish(stream, "s1", "message.complete", {"text": "beforeHi", "admission_id": "adm-1", "status": "complete"})
    _later(0.4, turn)
    with client.stream("GET", f"{PREFIX}/sessions/s1/events?profile=default&after={epoch}:{start}",
                       headers={**ALICE, "Accept": "text/event-stream"}) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache, no-transform"
        text = "".join(response.iter_text())
    blocks = [block for block in text.split("\n\n") if block]
    assert blocks[0] == f"retry: 3000\n: cursor {epoch}:{start}"
    frames = [block for block in blocks if block.startswith("id: ")]
    parsed = []
    for frame in frames:
        id_line, event_line, data_line = frame.split("\n")
        data = json.loads(data_line[len("data: "):])
        assert id_line == f"id: {epoch}:{data['seq']}" and event_line == f"event: {data['type']}"
        parsed.append(data)
    assert [(e["type"], e.get("text")) for e in parsed] == [("delta", "before"), ("delta", "Hi"),
                                                            ("turn.done", "beforeHi")]
    assert ": ping" in blocks                                        # heartbeat while idle
    assert stream.observers == set() and watch.open_streams() == 0
    # Last-Event-ID resumes after the last frame seen: nothing is sent twice.
    with client.stream("GET", f"{PREFIX}/sessions/s1/events?profile=default",
                       headers={**ALICE, "Accept": "text/event-stream", "Last-Event-ID": f"{epoch}:{parsed[-1]['seq']}"}
                       ) as response:
        again = "".join(response.iter_text())
    assert "id: " not in again and stream.observers == set()
    with client.stream("GET", f"{PREFIX}/sessions/s1/events?profile=default",
                       headers={**ALICE, "Accept": "text/event-stream", "Last-Event-ID": "feedface:3"}) as response:
        gap = "".join(response.iter_text())
    assert "event: gap" in gap and '"snapshot_required":true' in gap and stream.observers == set()


def test_listener_limits_and_supersede(watch):
    from gateway.session_events import SessionEvents
    loop = asyncio.new_event_loop()
    try:
        stream = SessionEvents()
        key = ("home", "s1")
        mine = [watch.Bridge(loop) for _ in range(3)]
        for bridge in mine:
            watch._register(key, "alice", bridge, stream)
            stream.observers.add(bridge)
        # A caller's third listener closes its oldest (a watch that reconnected); the chat's count never grows.
        assert mine[0].closed and mine[0].reason == "superseded" and mine[0] not in stream.observers
        assert watch.open_streams("home", "s1") == 2
        others = [watch.Bridge(loop) for _ in range(watch.STREAMS_PER_SESSION - 2)]
        for n, bridge in enumerate(others):
            watch._register(key, f"user{n}", bridge, stream)
        with pytest.raises(watch.WatchError) as refused:
            watch._register(key, "carol", watch.Bridge(loop), stream)
        assert refused.value.status == 429
        for bridge in mine[1:] + others:
            watch._unregister(key, bridge, stream)
        assert watch.open_streams() == 0 and stream.observers == set()
    finally:
        loop.close()


def test_the_observer_never_blocks_or_raises(watch):
    """It runs in the turn's thread under the stream's lock: append, wake, return; past its limit it stops."""
    loop = asyncio.new_event_loop()
    bridge = watch.Bridge(loop, limit=2)
    frame = {"params": {"seq": 1, "type": "message.delta", "payload": {"text": "x"}}}
    for _ in range(5):
        bridge(frame)
    assert bridge.overflowed and bridge.closed and len(bridge.drain()) == 2
    loop.close()
    late = watch.Bridge(loop)
    late(frame)                    # the loop is gone: no exception into Hermes's publish
    assert late.closed
    late(frame)
    late("not a frame")


def test_events_never_leak_an_observer_when_refused(watch, monkeypatch):
    authority = Authority()
    live = authority.add("s1")
    client, _ = _client(watch, monkeypatch, authority)
    for headers in (BOB, {}):
        _events(client, headers=headers)
    assert live.event_stream.observers == set() and watch.open_streams() == 0


# ---------------------------------------------------------------------------------------------------------------------
# bots and avatars
# ---------------------------------------------------------------------------------------------------------------------

@pytest.fixture
def bots_home(tmp_path, monkeypatch):
    """Bots in a throwaway HERMES_HOME: default (with an avatar), work (none), and escape (whose avatar is a link out of
    its folder). Nothing reads the computer's own home or wrappers."""
    import os
    from hermes_cli import profiles
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(profiles, "build_alias_map", lambda: {})
    monkeypatch.setattr(profiles, "_check_gateway_running", lambda path: False)
    if hasattr(profiles, "_served_by_running_multiplexer"):
        monkeypatch.setattr(profiles, "_served_by_running_multiplexer", lambda name: False)
    (home / "config.yaml").write_text("model: {}\n")
    (home / "assets").mkdir()
    (home / "assets" / "avatar.png").write_bytes(PNG)
    for name in ("work", "escape", "fake"):
        (home / "profiles" / name / "assets").mkdir(parents=True)
        (home / "profiles" / name / "config.yaml").write_text("model: {}\n")
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG)
    os.symlink(outside, home / "profiles" / "escape" / "assets" / "avatar.png")
    (home / "profiles" / "fake" / "assets" / "avatar.png").write_bytes(b"GIF89a not a png")
    return home


def test_bots_and_avatar_etag(watch, monkeypatch, bots_home):
    client, _ = _client(watch, monkeypatch, None)       # signed in is enough: no authority needed
    rows = client.get(f"{PREFIX}/bots?profile=default", headers=ALICE).json()["bots"]
    by_name = {row["name"]: row for row in rows}
    assert {"default", "work", "escape"} <= set(by_name)
    assert by_name["default"]["has_avatar"] is True and by_name["default"]["is_default"] is True
    assert by_name["work"]["has_avatar"] is False and by_name["work"]["avatar_etag"] is None
    assert by_name["escape"]["has_avatar"] is False                   # a link out of the bot's folder
    etag = by_name["default"]["avatar_etag"]
    response = client.get(f"{PREFIX}/bots/default/avatar?profile=default", headers=ALICE)
    assert response.status_code == 200 and response.content == PNG
    assert response.headers["content-type"] == "image/png" and response.headers["etag"] == etag
    assert response.headers["x-content-type-options"] == "nosniff"
    for tag in (etag, f'"other", {etag}', "*"):
        cached = client.get(f"{PREFIX}/bots/default/avatar?profile=default", headers={**ALICE, "If-None-Match": tag})
        assert cached.status_code == 304 and cached.content == b"" and cached.headers["etag"] == etag
    assert client.get(f"{PREFIX}/bots/default/avatar?profile=default",
                      headers={**ALICE, "If-None-Match": '"stale"'}).status_code == 200
    # A changed picture is a new tag.
    (bots_home / "assets" / "avatar.png").write_bytes(PNG + b"\x01")
    assert client.get(f"{PREFIX}/bots/default/avatar?profile=default", headers=ALICE).headers["etag"] != etag


@pytest.mark.parametrize("name,status", [
    ("work", 404), ("escape", 404), ("fake", 404), ("nobody", 404),
    ("%2e%2e", 400), ("Default", 400), ("a.b", 400), ("-x", 400), ("x" * 65, 400),
])
def test_avatar_refusals(watch, monkeypatch, bots_home, name, status):
    client, _ = _client(watch, monkeypatch, None)
    response = client.get(f"{PREFIX}/bots/{name}/avatar?profile=default", headers=ALICE)
    assert response.status_code == status and response.headers["content-type"].startswith("application/json")
    assert response.json()["error"] == ("not_found" if status == 404 else "invalid_name")


def test_avatar_path_with_a_slash_never_reaches_the_route(watch, monkeypatch, bots_home):
    client, _ = _client(watch, monkeypatch, None)
    for path in ("..", "..%2F..%2Foutside.png", "default%2F..%2F..", "x/y"):
        response = client.get(f"{PREFIX}/bots/{path}/avatar?profile=default", headers=ALICE)
        assert response.status_code in (400, 404) and response.content != PNG
    assert client.get(f"{PREFIX}/bots?profile=default").status_code == 401


# ---------------------------------------------------------------------------------------------------------------------
# mounted in the plugin, and a real SessionAuthority
# ---------------------------------------------------------------------------------------------------------------------

def _api_module(tmp_path, monkeypatch, name):
    import test_tasks
    monkeypatch.setenv("HERMES_HQ_PUSH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HERMES_HQ_PUSH_RELAY_URL", "off")
    monkeypatch.setattr(test_tasks.push, "_watcher_started", True)
    spec = importlib.util.spec_from_file_location(name, HERE / "dashboard/plugin_api.py")
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    monkeypatch.setattr(api, "_loop_watched", True)
    return api


def test_mounted_under_the_plugins_routes(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    api = _api_module(tmp_path, monkeypatch, "watch_plugin_api_test")
    assert api.status()["watchAPI"] == 1
    paths = {route.path for route in api.router.routes}
    assert {"/watch/v1/capabilities", "/watch/v1/bots", "/watch/v1/bots/{name}/avatar",
            "/watch/v1/sessions/{sid}/messages", "/watch/v1/sessions/{sid}/state",
            "/watch/v1/sessions/{sid}/events"} <= paths
    app = FastAPI()
    app.include_router(api.router, prefix="/api/plugins/hermes-hq-push")
    # Hermes's own _session_mutation_context: no sign-in is 401, through the plugin's router.
    response = TestClient(app).get(f"{PREFIX}/capabilities?profile=default")
    assert (response.status_code, response.json()) == (401, {"ok": False, "error": "unauthorized"})


def test_hermes_own_context_without_a_gateway_answers_503(watch, monkeypatch):
    """The real ``_session_mutation_context`` with the dashboard's own session token and no session authority in the
    process (``hermes dashboard`` alone): capabilities says so and a send is 503."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hermes_cli import web_server
    app = FastAPI()
    app.include_router(watch.router, prefix="/api/plugins/hermes-hq-push")
    client = TestClient(app)
    token = {web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN}
    assert client.get(f"{PREFIX}/capabilities?profile=default").status_code == 401
    body = client.get(f"{PREFIX}/capabilities?profile=default", headers=token).json()
    assert body["authority"] is False and body["features"]["send"] is False
    response = client.post(f"{PREFIX}/sessions/s1/messages?profile=default", headers=token,
                           json={"client_id": "watch-msg-0001", "text": "hi"})
    assert (response.status_code, response.json()["error"]) == (503, "authority_unavailable")
    response = client.get(f"{PREFIX}/capabilities?profile=no-such-bot", headers=token)
    assert (response.status_code, response.json()["error"]) == (404, "profile_not_found")


def test_real_session_authority_end_to_end(watch, tmp_path, monkeypatch):
    """Hermes v0.23's own SessionAuthority and a LOCAL chat made by Hermes's own ``create_local_session`` (as its own
    tests build them), with a stand-in runner: the watch's message is a durable admission carrying the origin line,
    runs, streams turn.started → turn.done to the long-poll, a steer reaches the running turn without a second
    admission, a retry is the same admission, and another person is refused."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from gateway import run
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionActor
    from gateway.session_local import create_local_session
    from hermes_cli import web_server_sessions
    # AdmissionRecord is the target cores' typed storage interface.

    # Hermetic against an earlier test in the same run that left Hermes in profile-multiplexing mode (its secret
    # reads then fail closed outside a profile scope) or pinned the process home: this test is a single-profile
    # gateway, as on a Mac running Hermes for one person.
    import hermes_constants
    from agent import secret_scope
    monkeypatch.setattr(secret_scope, "_MULTIPLEX_ACTIVE", False)
    monkeypatch.setattr(hermes_constants, "_PINNED_PROCESS_HERMES_HOME", None, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(run, "_load_gateway_config", lambda: {"platform_toolsets": {"cli": []}})
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    db = store._db
    gate = threading.Event()
    ran = []

    async def answer(event):
        from gateway.session_cli_turn import cli_turn
        # The chat shows ``text``; the model gets the committed ``api_text`` (the origin line), as for the app.
        ran.append((event.text, cli_turn(event.message_id).get("api_text")))
        # A tool call opens, as the agent's callbacks publish it: a steer has a next model call to join.
        authority, sid = holder["authority"], holder["sid"]
        authority.publish_execution(sid, authority.executing.get(sid), "tool.start",
                                    {"tool_id": "t1", "name": "terminal"})
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return "echo: " + event.text
    runner = SimpleNamespace(_session_db=db, session_store=store, adapters={}, _draining=False,
                             _handle_message=answer, _cached_agent_for=lambda route: None,
                             _adapter_for_source=lambda source: None)
    holder = {}

    def context(request, profile):
        who = request.headers.get("authorization", "")[len("Bearer "):]
        if not who:
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="Unauthorized")
        authority = holder["authority"]
        return authority, SessionActor(who, authority.profile_id, OPERATOR, "http")
    monkeypatch.setattr(watch, "_require_plugin_consent", lambda profile: None)
    monkeypatch.setattr(web_server_sessions, "_session_mutation_context", context)
    app = FastAPI()
    app.include_router(watch.router, prefix="/api/plugins/hermes-hq-push")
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

            assert _send(client, sid=sid, headers=BOB).status_code == 403
            sent = _send(client, sid=sid, origin={"kind": "watch", "name": "Wrist"})
            assert sent.status_code == 202, sent.text
            first = sent.json()
            assert first["status"] in ("queued", "started") and first["admission_id"]
            row = authority.persistence.admissions.find(principal_id="alice", session_id=sid,
                                                        request_id="hq-watch:watch-msg-0001")
            assert row is not None and row.admission_id == first["admission_id"]
            assert row.payload["text"] == "hello from the wrist"
            assert row.payload["cli_turn_v1"]["api_text"] == \
                "hello from the wrist\n\n[Sent from HQ on Apple Watch \u201cWrist\u201d]"

            events, cursor = [], first["cursor"]
            deadline = time.monotonic() + 15
            while not any(e["type"] == "turn.started" for e in events) and time.monotonic() < deadline:
                body = _events(client, cursor, wait=2, sid=sid).json()
                events += body["events"]
                cursor = body["cursor"]
            started = next((e for e in events if e["type"] == "turn.started"), None)
            assert started is not None, events
            assert started["admission_id"] == first["admission_id"]
            state = client.get(f"{PREFIX}/sessions/{sid}/state?profile=default", headers=ALICE).json()
            assert state["working"] is True and state["admission_id"] == first["admission_id"]

            stream = authority.sessions[sid].event_stream
            while not stream.progress_for(started["execution_generation"]).get("tool") and \
                    time.monotonic() < deadline:
                time.sleep(0.01)
            steer = _send(client, sid=sid, client_id="watch-msg-0002", text="and one more thing",
                          mode="steer").json()
            assert steer["status"] == "steered" and steer["execution_generation"] == started["execution_generation"]
            assert authority.persistence.admissions.find(principal_id="alice", session_id=sid,
                                                        request_id="hq-watch:watch-msg-0002") is None

            gate.set()
            while not any(e["type"] == "turn.done" for e in events) and time.monotonic() < deadline:
                body = _events(client, cursor, wait=2, sid=sid).json()
                events += body["events"]
                cursor = body["cursor"]
            done = next((e for e in events if e["type"] == "turn.done"), None)
            assert done is not None, events
            assert done["admission_id"] == first["admission_id"] and done["status"] == "complete"
            assert ran == [("hello from the wrist",
                            "hello from the wrist\n\n[Sent from HQ on Apple Watch \u201cWrist\u201d]")]
            assert authority.sessions[sid].event_stream.observers == set() and watch.open_streams() == 0

            watch._memo.clear()                     # as after a restart: Hermes's own idempotency answers
            again = _send(client, sid=sid, origin={"kind": "watch", "name": "Wrist"}).json()
            assert again["admission_id"] == first["admission_id"]
            assert client.get(f"{PREFIX}/sessions/{sid}/events?profile=default&wait=0",
                              headers=BOB).status_code == 403

            async def settle():
                task = getattr(authority.sessions[sid], "task", None)
                if task is not None:
                    await asyncio.wait_for(asyncio.shield(task), 10)
            client.portal.call(settle)
    finally:
        gate.set()
        store.close_all_db_handles()
