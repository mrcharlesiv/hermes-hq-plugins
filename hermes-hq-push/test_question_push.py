"""Questions are routed by the local chat, not a possibly inherited viewer-turn context."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from test_job_asks import (BOT_CHAT, SESSION, _addon, adapter_class, app, ask, folder, gateway,
                           job_turn, logins, answer_later, typed_turn)
import push


@pytest.fixture
def early(gateway, logins):
    gateway.logins = logins
    return gateway


from contextlib import contextmanager
import threading


@contextmanager
def listening(logins, folder):
    server = logins._Server(str(logins.socket_path(folder)), logins._Handler)
    threading.Thread(target=server.serve_forever, name="test-question-listener", daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def question(addon, request="question-1"):
    addon.on_human_input_request(kind="clarify", request_id=request, prompt="Which environment?",
                                session_id=SESSION, session_key=BOT_CHAT, platform="cli")


def setup_addon(early, folder, monkeypatch):
    addon, sent = _addon(monkeypatch)
    monkeypatch.setattr(addon.push, "data_dir", lambda: folder)
    monkeypatch.setattr(addon, "gateway_logins", early.logins)
    monkeypatch.setattr(early.logins, "_serving", lambda: False)
    assert early.logins.install_job_asks(folder) == "already"
    return addon, sent


def test_non_producer_question_push_and_late_chat_card(early, folder, app, monkeypatch):
    addon, sent = setup_addon(early, folder, monkeypatch)
    with listening(addon.gateway_logins, folder), job_turn(monkeypatch), typed_turn(early.live):
        assert addon.pre_tool_call(tool_name="clarify", args={"question": "Which environment?"}) is None
        question(addon)
        qid, result = ask(early.adapter)
        assert result.success
        waiting, box = answer_later(qid)
        try:
            # The phone was disconnected when asked: opening later still receives the live card.
            app.open_chat()
            frame = app.frame("clarify")
            assert frame and frame["params"]["questions"][0]["qid"] == qid
            app.answer(frame, {"answers": {qid: "staging"}})
            waiting.join(10)
            assert box["value"] == "staging"
        finally:
            from tools import clarify_gateway
            clarify_gateway.resolve_gateway_clarify(qid, "staging")
            waiting.join(10)
    assert len(sent) == 1, "a non-producer local question must alert, just like approvals"
    item = sent[0]
    assert (item.kind, item.ask, item.session, item.session_key) == ("input", "clarify", SESSION, BOT_CHAT)
    assert item.payload()["dispatch"]["request"] == "question-1"
    assert "category" not in item.payload()["aps"], "questions open the chat, never approval action buttons"


@pytest.mark.parametrize("producer", [True, False])
@pytest.mark.parametrize("outcome", ["submitted", "timed_out", "cancelled"])
def test_question_one_request_and_matching_resolve(early, folder, monkeypatch, producer, outcome):
    addon, sent = setup_addon(early, folder, monkeypatch)
    addon._serves_app_sessions = lambda: True  # unified gateway must not take two notification paths
    with listening(addon.gateway_logins, folder), job_turn(monkeypatch):
        if producer:
            question(addon)
        else:
            with typed_turn(early.live):
                question(addon)
    assert len(sent) == 1
    addon.on_human_input_resolved(kind="clarify", request_id="question-1", outcome=outcome)
    addon.on_human_input_resolved(kind="clarify", request_id="question-1", outcome=outcome)
    updates = [item for item in sent[1:] if item is not None]
    assert len(updates) == 1
    assert updates[0].collapse_id == sent[0].collapse_id
    if outcome == "timed_out":  # its card can still be answered: test_unanswered_question.py
        assert updates[0].ask == push.STILL_OPEN and not updates[0].settled
        return
    assert updates[0].payload()["dispatch"]["settled"] is True
    assert updates[0].payload()["aps"] == {"content-available": 1}


@pytest.mark.parametrize("retry", [False, True])
def test_viewing_question_suppresses_banner_but_not_resolve(tmp_path, retry):
    store = push.Store(tmp_path / "devices.db")
    store.upsert(push.Device("owner-phone", "a" * 64, "production", push.TOPIC, "*", {}, True, "", account="owner"))
    captured = []
    dispatcher = push.Dispatcher(store, sender_factory=lambda: SimpleNamespace(
        send=lambda device, item: captured.append(item.for_device(device)[0])))
    push.set_viewing(tmp_path, "owner-desktop", SESSION, "otto")
    item = push.Push("input", session=SESSION, profile="otto", request="question-1", ask="clarify")
    assert dispatcher.deliver(item, only="owner-phone" if retry else "") == 0
    assert not captured
    assert dispatcher.deliver(push.Push("input", session=SESSION, profile="otto", request="question-1", settled=True)) == 1
    assert captured[0]["dispatch"]["settled"] is True


def test_phone_auto_viewer_question_uses_native_stream_and_reconnect_snapshot(early, folder, app, monkeypatch):
    """Auto changes api_text, not the admission's owner or viewer-input classification. No bridge is needed."""
    from gateway.session_operator import is_viewer_input
    from gateway.session_cli_turn import admit_cli_turn
    from gateway.session_events import SessionEvents
    from gateway.session_pending_controls import PendingControls
    from gateway.run_turn_runner import TurnRunner
    from tools import clarify_gateway

    addon, sent = setup_addon(early, folder, monkeypatch)
    early.adapter.policies[SESSION].source = "desktop"
    early.admission["payload"] = {"text": "Ask a question", **admit_cli_turn({"api_text": "[Auto] Ask a question"})}
    assert is_viewer_input({"request_id": "phone-auto-1", **early.admission})
    events = SessionEvents()
    controls = PendingControls(events)
    authority = early.adapter.authority
    authority.register_clarify = lambda sid, generation, entry, **kw: controls.register_clarify(sid, generation, entry, **kw)
    turn = SimpleNamespace(_ctx=SimpleNamespace(_status_adapter=early.adapter), _approval_owner=(authority, SESSION, 1))
    entry = clarify_gateway.register("native-auto-question", BOT_CHAT, "Which environment?", ["staging", "production"])
    try:
        with job_turn(monkeypatch), typed_turn(early.live):
            assert addon.pre_tool_call(tool_name="clarify", args={"question": entry.question}) is None
            question(addon)
            result = asyncio.run(TurnRunner._send_shared_clarify(turn, entry, chat_id=SESSION,
                question=entry.question, choices=entry.choices, clarify_id=entry.clarify_id, session_key=BOT_CHAT))
            assert result.success
        snapshot = controls.snapshot(SESSION, 1)
        assert len(snapshot) == 1 and snapshot[0]["prompt_id"] == entry.clarify_id
        assert snapshot[0]["kind"] == "clarify" and snapshot[0]["question"] == entry.question
        assert not app.frames_seen, "no duplicate legacy SRQ; the app reads canonical prompts on resume"
        assert controls.respond(SESSION, 1, entry.clarify_id, {"answer": "staging"}, kind="clarify")["status"] == "resolved"
        assert clarify_gateway.wait_for_response(entry.clarify_id, .1) == "staging"
        assert controls.snapshot(SESSION, 1) == ()
        addon.on_human_input_resolved(kind="clarify", request_id="question-1", outcome="answered")
        assert len(sent) == 2 and sent[0].kind == "input" and sent[1].settled
    finally:
        clarify_gateway.clear_session(BOT_CHAT)


def test_phone_auto_viewer_approval_keeps_native_card_and_single_push(early, folder, app, monkeypatch):
    from gateway.session_operator import is_viewer_input
    from gateway.session_events import SessionEvents
    from gateway.session_pending_controls import PendingControls
    from tools import approval
    try:
        from tools.approval_gateway_wait import _ApprovalEntry
    except ImportError:
        from approval.gateway_wait import _ApprovalEntry

    addon, sent = setup_addon(early, folder, monkeypatch)
    addon._serves_app_sessions = lambda: True
    early.adapter.policies[SESSION].source = "desktop"
    early.admission["payload"] = {"text": "Check status", "cli_turn_v1": {"api_text": "[Auto] Check status"}}
    assert is_viewer_input({"request_id": "phone-auto-2", **early.admission})
    data = {"command": "git status --short", "pattern_key": "status", "pattern_keys": ["status"]}
    entry = _ApprovalEntry(data)
    approval._gateway_queues[BOT_CHAT] = [entry]
    controls = PendingControls(SessionEvents())
    try:
        with job_turn(monkeypatch), typed_turn(early.live):
            controls.register(SESSION, BOT_CHAT, 1, entry.data)
            addon.pre_approval_request(**data, session_key=BOT_CHAT, session_id=SESSION, surface="gateway")
        snapshot = controls.snapshot(SESSION, 1)
        assert len(snapshot) == 1 and snapshot[0]["kind"] == "approval"
        assert snapshot[0]["prompt_id"] == entry.data["request_id"]
        assert len(sent) == 1 and sent[0].kind == "approval"
        assert not app.frames_seen, "no second legacy card alongside the canonical approval"
        assert controls.respond(SESSION, 1, entry.data["request_id"], {"choice": "deny"})["status"] == "resolved"
        assert controls.snapshot(SESSION, 1) == ()
    finally:
        approval._gateway_queues.pop(BOT_CHAT, None)


def test_hook_to_fake_apns_captures_request_and_settle(early, folder, monkeypatch):
    """Real hook, device filtering, APNs serialization/headers; only curl is replaced (no Apple traffic)."""
    import os
    from pathlib import Path
    addon, _ = setup_addon(early, folder, monkeypatch)
    early.admission["payload"] = {"text": "Ask a question", "cli_turn_v1": {"api_text": "[Auto] Ask a question"}}
    captured = []

    def fake_curl(argv, **kwargs):
        header_path = argv[argv.index("-H") + 1][1:]
        headers = [line for line in Path(header_path).read_text().splitlines() if line.startswith("apns-")]
        captured.append({"headers": headers, "payload": json.loads(kwargs["input"])})
        return SimpleNamespace(stdout="\n200", stderr="", returncode=0)

    apns = push.DirectAPNs("unused", "unused", "unused", runner=fake_curl)
    monkeypatch.setattr(apns, "_bearer", lambda: "fixture-no-credentials")
    store = push.Store(folder / "devices.db")
    store.upsert(push.Device("owner-phone", "a" * 64, "production", push.TOPIC, "*", {"input": True}, True, "", account="fixture-owner"))
    store.upsert(push.Device("muted-phone", "b" * 64, "production", push.TOPIC, "*", {"input": False}, True, ""))
    dispatcher = push.Dispatcher(store, sender_factory=lambda: apns)
    monkeypatch.setattr(addon, "_dispatcher_for", lambda: SimpleNamespace(
        submit=lambda item: dispatcher.deliver(item) if item else False))
    with job_turn(monkeypatch), typed_turn(early.live):
        question(addon)
        addon.on_human_input_resolved(kind="clarify", request_id="question-1", outcome="submitted")
    assert len(captured) == 2
    request, update = captured
    assert "apns-push-type: alert" in request["headers"]
    assert "apns-push-type: background" in update["headers"]
    assert "apns-collapse-id: question-1" in request["headers"] and "apns-collapse-id: question-1" in update["headers"]
    assert request["payload"]["dispatch"]["kind"] == "input"
    assert request["payload"]["dispatch"]["session"] == SESSION
    assert request["payload"]["dispatch"]["account"] == "fixture-owner"
    assert update["payload"]["dispatch"]["settled"] is True
    if os.environ.get("Q_QUESTION_PUSH_CAPTURE"):
        Path(os.environ["Q_QUESTION_PUSH_CAPTURE"]).write_text(json.dumps(captured, indent=2) + "\n")


def test_input_device_preferences_and_profile_scope(tmp_path):
    store = push.Store(tmp_path / "devices.db")
    for token, (name, profile, kinds) in zip("abc", [("owner-phone", "otto", {"input": True}),
                                 ("muted-phone", "otto", {"input": False}),
                                 ("other-profile", "other", {"input": True})]):
        store.upsert(push.Device(name, token * 64, "production", push.TOPIC, profile, kinds, True, ""))
    captured = []
    dispatcher = push.Dispatcher(store, sender_factory=lambda: SimpleNamespace(
        send=lambda device, item: captured.append(device.device_id)))
    assert dispatcher.deliver(push.Push("input", session=SESSION, profile="otto", request="question-1", ask="clarify")) == 1
    assert captured == ["owner-phone"]
