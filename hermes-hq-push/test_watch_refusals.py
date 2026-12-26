"""Exact-profile consent, incomplete approvals and retry safety regressions."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from test_watch_api import Authority, _load
from test_watch_bot_param import rig, call
from test_watch_asks import (watch, _clean_waiters, AskAuthority, ask_approval,
                             _client, _list, _answer)


@pytest.mark.parametrize("target_allows", [False, True])
@pytest.mark.parametrize("native", [False, True])
def test_literal_current_consent_uses_real_scope(rig, target_allows, native):
    rig.homes["current"] = rig.homes["secondary"]
    rig.registry.remove(rig.homes["secondary"])
    rig.registry.add(rig.homes["current"], rig.secondary, name="current")
    for name, allows in (("default", not target_allows), ("current", target_allows)):
        (rig.homes[name] / "config.yaml").write_text(
            "plugins:\n  enabled: " + ("[hermes-hq-push]" if allows else "[]") + "\n")
    if native:
        rig.native.value = {"subject": rig.subject, "profile_id": rig.secondary.profile_id,
                            "instance_id": "native"}
    response = call(rig, "/watch/v1/sessions/s1/state", bot="current")
    assert response.status_code == (200 if target_allows else 403), response.text
    if not target_allows:
        assert response.json()["error"] == "plugin_consent_withheld"


@pytest.mark.parametrize("alias", ["current", "CURRENT", "Current"])
def test_legacy_scope_refuses_current_alias(monkeypatch, alias):
    from contextlib import contextmanager
    from hermes_cli import web_server_profiles
    module = _load("watch_legacy_scope")
    entered = []

    @contextmanager
    def legacy(profile):
        entered.append(profile)
        yield

    monkeypatch.setattr(web_server_profiles, "_config_profile_scope", legacy)
    with pytest.raises(module.WatchError) as error:
        module._require_plugin_consent(alias)
    assert error.value.reason == "feature_unavailable"
    assert entered == []


@pytest.mark.parametrize("body", [{"choice": "once"}, {"choice": "session"},
                                  {"choice": "always"}, {"decision": "approve"}])
def test_unshown_edit_is_deny_only_at_read_and_write(watch, monkeypatch, body):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_approval(authority, "s1", command="write notes.md",
                         edit={"path": "notes.md", "diff": "+ a line"})
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client).json()["asks"]
    assert view["whole_command"] is False
    assert view["choices"] == ["deny"] and view["edit"] is True
    response = _answer(client, entry.data["request_id"], body)
    assert (response.status_code, response.json()["error"]) == (422, "edit_needs_iphone")
    assert not entry.event.is_set()
    assert _answer(client, entry.data["request_id"], {"choice": "deny"}).status_code == 200
    assert entry.result == "deny"


@pytest.mark.parametrize("command", [None, 42, "", "   "])
def test_malformed_command_is_not_a_whole_approval(watch, monkeypatch, command):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_approval(authority, "s1")
    client, _ = _client(watch, monkeypatch, authority)
    original_attach = authority.attach

    async def attach(*args, **kwargs):
        snapshot = await original_attach(*args, **kwargs)
        for prompt in snapshot.prompts:
            if command is None:
                prompt.pop("command", None)
            else:
                prompt["command"] = command
        return snapshot

    monkeypatch.setattr(authority, "attach", attach)
    prompt = {"prompt_id": entry.data["request_id"], "kind": "approval", "choices": ["once", "deny"]}
    if command is not None:
        prompt["command"] = command
    assert watch.ask_view(prompt) is None
    response = _answer(client, entry.data["request_id"], {"choice": "once"})
    assert (response.status_code, response.json()["error"]) == (422, "invalid_command")
    assert not entry.event.is_set()


@pytest.mark.parametrize("retry_after_completion", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_timed_out_steer_retry_awaits_same_operation(monkeypatch, retry_after_completion, fallback):
    module = _load("watch_inflight_retry")
    authority = Authority()
    authority.add("s1")
    authority.add("s2")
    monkeypatch.setattr(module, "_require", lambda feature: None)
    monkeypatch.setattr(module, "probe", lambda: {"features": {"steer": True}})
    monkeypatch.setattr(module, "_caller", lambda *a: (authority, SimpleNamespace(subject="alice")))
    monkeypatch.setattr(module, "SEND_TIMEOUT", 0.01)

    async def scenario():
        gate = asyncio.Event()
        started = []

        async def steer(owner, actor, ref, text, mode):
            started.append((ref.session_id, text))
            if text == "slow":
                await gate.wait()
                if fallback:
                    return "idle"
            return {"status": "steered", "execution_generation": 1}

        monkeypatch.setattr(module, "_steer", steer)

        async def send(text="slow", sid="s1", client_id="retry-watch-1"):
            body = json.dumps({"client_id": client_id, "text": text, "mode": "steer"}).encode()
            async def receive():
                return {"type": "http.request", "body": body}
            request = Request({"type": "http", "headers": [(b"content-type", b"application/json")]}, receive)
            return await module.send_message(sid, request, profile="default")

        first = await send()
        assert first.status_code == 504
        if retry_after_completion:
            gate.set()
            await asyncio.gather(*(entry[1] for entry in module._inflight.values()))
        retry = asyncio.create_task(send())
        await asyncio.sleep(0)
        assert (await send("other", client_id="retry-watch-2")).status_code == 202
        assert (await send("other-chat", sid="s2")).status_code == 202
        conflict = await send("changed")
        assert conflict.status_code == 409
        gate.set()
        result = await retry
        assert result.status_code == 202
        assert json.loads(result.body)["status"] == ("queued" if fallback else "steered")
        assert len(authority.submits) == int(fallback)
        assert (await send()).body == result.body
        assert started.count(("s1", "slow")) == 1
        assert not module._inflight

    asyncio.run(scenario())


@pytest.mark.parametrize("expiry", [False, True])
def test_send_operation_survives_http_cancel_and_has_bounded_life(monkeypatch, expiry):
    module = _load("watch_inflight_lifetime")
    authority = Authority()
    authority.add("s1")
    monkeypatch.setattr(module, "_require", lambda feature: None)
    monkeypatch.setattr(module, "probe", lambda: {"features": {"steer": True}})
    monkeypatch.setattr(module, "_caller", lambda *a: (authority, SimpleNamespace(subject="alice")))
    monkeypatch.setattr(module, "MEMO_TTL", 0.1 if expiry else 900)

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        deliveries = []

        async def steer(*args):
            deliveries.append("attempt")
            entered.set()
            await release.wait()
            return {"status": "steered", "execution_generation": 1}

        monkeypatch.setattr(module, "_steer", steer)

        async def send():
            async def receive():
                return {"type": "http.request", "body": json.dumps(
                    {"client_id": "cancel-watch-1", "text": "hi", "mode": "steer"}).encode()}
            request = Request({"type": "http", "headers": [(b"content-type", b"application/json")]}, receive)
            return await module.send_message("s1", request, profile="default")

        request = asyncio.create_task(send())
        await entered.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        if not expiry:
            release.set()
        result = await send()
        if expiry:
            assert result.status_code == 504
            assert json.loads(result.body) == {"ok": False, "error": "send_timeout"}
        else:
            assert json.loads(result.body)["status"] == "steered"
        assert (await send()).body == result.body
        assert deliveries == ["attempt"]
        assert module._inflight == {}

    asyncio.run(scenario())


def test_a_queued_send_can_be_retried_after_the_store_timed_out(monkeypatch):
    """Hermes admits one request_id once, so a retry asks it again instead of repeating a remembered timeout."""
    module = _load("watch_queue_retry")
    authority = Authority()
    authority.add("s1")
    monkeypatch.setattr(module, "_require", lambda feature: None)
    monkeypatch.setattr(module, "_caller", lambda *a: (authority, SimpleNamespace(subject="alice")))
    submit, tries = authority.submit, []

    async def slow_once(actor, submission):
        tries.append(submission.request_id)
        if len(tries) == 1:
            raise TimeoutError
        return await submit(actor, submission)

    monkeypatch.setattr(authority, "submit", slow_once)

    async def send():
        async def receive():
            return {"type": "http.request", "body": json.dumps({"client_id": "queue-watch-1", "text": "hi"}).encode()}
        request = Request({"type": "http", "headers": [(b"content-type", b"application/json")]}, receive)
        return await module.send_message("s1", request, profile="default")

    async def scenario():
        first = await send()
        assert (first.status_code, json.loads(first.body)["error"]) == (504, "send_timeout")
        second = await send()
        assert second.status_code == 202 and json.loads(second.body)["ok"] is True
        assert tries == ["hq-watch:queue-watch-1"] * 2 and not module._inflight

    asyncio.run(scenario())
