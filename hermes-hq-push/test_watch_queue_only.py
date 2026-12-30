"""Queue-only sends, request-bound dispatch and unseen connector effects."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from test_watch_api import Authority, _load, _open_tool, _client as chat_client, _send
from test_watch_bot_param import rig, call
from test_watch_asks import watch, _clean_waiters, AskAuthority, ask_approval, _client, _list, _answer


@pytest.mark.parametrize("mode", ["steer", "auto"])
def test_compatibility_modes_queue_once_with_open_tool(watch, monkeypatch, mode):
    authority = Authority()
    _open_tool(authority.add("s1", busy="steer"), 4)
    authority.state["s1"] = (4, "running")
    client, _ = chat_client(watch, monkeypatch, authority)
    first = _send(client, mode=mode)
    assert first.status_code == 202, first.text
    body = first.json()
    assert body["status"] == "queued" and body["admission_id"]
    assert (body["fallback"], body["fallback_reason"]) == ("queue", "steer_unavailable")
    assert _send(client, mode=mode).json()["admission_id"] == body["admission_id"]
    assert len(authority.submits) == 1 and not authority.steers
    assert authority.submits[0][1].intent == "queue"
    assert authority.submits[0][1].request_id == "hq-watch:watch-msg-0001"


def _request(mode="queue"):
    async def receive():
        return {"type": "http.request", "body": json.dumps(
            {"client_id": "watch-queue-only", "text": "hi", "mode": mode}).encode()}
    return Request({"type": "http", "headers": [(b"content-type", b"application/json")]}, receive)


@pytest.mark.parametrize("cancel", [False, True])
def test_only_the_started_submit_survives_the_request(monkeypatch, cancel):
    module = _load("watch_queue_lifetime")
    authority = Authority()
    authority.add("s1")
    monkeypatch.setattr(module, "_require", lambda feature: None)
    monkeypatch.setattr(module, "_require_plugin_consent", lambda profile: None)
    monkeypatch.setattr(module, "_caller", lambda *a: (authority, SimpleNamespace(subject="alice")))
    monkeypatch.setattr(module, "SEND_TIMEOUT", 0.01)

    async def scenario():
        scope_entries, submits = [], []
        entered, release = asyncio.Event(), asyncio.Event()
        original = authority.submit
        in_scope = []

        @asynccontextmanager
        async def scope(owner):
            scope_entries.append(owner)
            in_scope.append(True)
            try:
                yield
            finally:
                in_scope.pop()

        async def submit(actor, submission):
            assert in_scope  # dispatch starts inside the request's owner scope
            submits.append(submission)
            entered.set()
            await release.wait()
            return await original(actor, submission)

        monkeypatch.setattr(module, "_owner_scope", scope)
        monkeypatch.setattr(authority, "submit", submit)
        baseline = asyncio.all_tasks()
        request = asyncio.create_task(module.send_message("s1", _request(), profile="default"))
        await entered.wait()
        if cancel:
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        else:
            response = await request
            assert response.status_code == 504
        pending = asyncio.all_tasks() - baseline
        assert len(pending) == 1
        [survivor] = pending
        assert survivor.get_coro().__qualname__ == submit.__qualname__
        assert len(scope_entries) == len(submits) == 1
        release.set()
        await survivor
        await asyncio.sleep(0)
        assert not (asyncio.all_tasks() - baseline)
        retry = await module.send_message("s1", _request(), profile="default")
        assert retry.status_code == 202 and len(authority.submits) == 1

    asyncio.run(scenario())


def test_empty_id_cancel_tombstone_is_not_sent(watch, monkeypatch):
    from gateway.session_input_cancel import _tombstone_receipt
    authority = Authority()
    authority.add("s1")

    async def submit(actor, submission):
        return _tombstone_receipt(authority, submission.ref)

    monkeypatch.setattr(authority, "submit", submit)
    client, _ = chat_client(watch, monkeypatch, authority)
    response = _send(client)
    assert (response.status_code, response.json()) == (409, {"ok": False, "error": "send_cancelled"})
    assert not authority.submits


@pytest.mark.parametrize("body", [{"choice": "once"}, {"choice": "session"},
                                  {"choice": "always"}, {"decision": "approve"}])
def test_registered_effect_approval_is_deny_only(watch, monkeypatch, body):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_approval(authority, "s1", command="connectors__mail__SEND_MESSAGE",
                         effect={"kind": "mail", "account": "sample-account", "recipients": ["sample-recipient"]})
    prompt = authority.sessions["s1"].controls.snapshot("s1", 3)[0]
    assert "effect" in prompt  # real core registration, not a fabricated projected prompt
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client).json()["asks"]
    assert view["whole_command"] is False and view["choices"] == ["deny"]
    assert "effect" not in view
    response = _answer(client, entry.data["request_id"], body)
    assert (response.status_code, response.json()["error"]) == (422, "effect_needs_iphone")
    assert not entry.event.is_set()
    assert _answer(client, entry.data["request_id"], {"choice": "deny"}).status_code == 200
    assert entry.result == "deny"


@pytest.mark.parametrize("effect", [None, {}, ""])
def test_effect_key_presence_not_truthiness(watch, effect):
    view = watch.ask_view({"prompt_id": "effect-key", "kind": "approval", "command": "send",
                           "choices": ["once", "deny"], "effect": effect})
    assert view["whole_command"] is False and view["choices"] == ["deny"]


@pytest.mark.parametrize("effect", [None, {}, ""])
def test_effect_key_blocks_direct_allow_at_answer_time(watch, monkeypatch, effect):
    authority = AskAuthority()
    authority.add("s1")
    entry = ask_approval(authority, "s1", command="send")
    original_attach = authority.attach

    async def attach(*args, **kwargs):
        snapshot = await original_attach(*args, **kwargs)
        snapshot.prompts[0]["effect"] = effect
        return snapshot

    monkeypatch.setattr(authority, "attach", attach)
    client, _ = _client(watch, monkeypatch, authority)
    response = _answer(client, entry.data["request_id"], {"decision": "approve"})
    assert (response.status_code, response.json()["error"]) == (422, "effect_needs_iphone")
    assert not entry.event.is_set()


def test_consent_withdrawn_during_authorization_cannot_start_submit(rig, monkeypatch):
    original = rig.watch._authorize

    async def authorize(*args):
        ref = await original(*args)
        (rig.homes["secondary"] / "config.yaml").write_text("plugins:\n  enabled: []\n")
        return ref

    monkeypatch.setattr(rig.watch, "_authorize", authorize)
    response = call(rig, "/watch/v1/sessions/s1/messages")
    assert (response.status_code, response.json()["error"]) == (403, "plugin_consent_withheld")
    assert rig.secondary.submits == []


def _discovery(rig, monkeypatch):
    from hermes_cli import web_server, web_server_plugin_profiles as profiles
    # Restore the real core getter; the registry fixture normally supplies metadata.
    getter = profiles.profile_dashboard_plugins
    monkeypatch.setattr(profiles, "_profile_plugins", {})
    monkeypatch.setattr(profiles, "_profile_rescans", {})
    monkeypatch.setattr(profiles, "_unknown_plugins", {})
    monkeypatch.setattr(web_server, "_get_dashboard_plugins", lambda: getter(profiles.secondary_profile_home()))
    root = rig.homes["secondary"] / "plugins" / "watch-alias"
    (root / "dashboard").mkdir(parents=True)
    (root / "plugin.yaml").write_text("name: hermes-hq-push\nversion: 0.0.1\n")
    (root / "dashboard" / "manifest.json").write_text(json.dumps({"name": "hermes-hq-push", "title": "Watch"}))
    return profiles, root


def test_uncached_enabled_secondary_discovers_its_plugin(rig, monkeypatch):
    profiles, root = _discovery(rig, monkeypatch)
    assert not profiles._profile_plugins
    response = call(rig, "/watch/v1/sessions/s1/state")
    assert response.status_code == 200, response.text
    assert profiles._profile_plugins


@pytest.mark.parametrize("installed", [False, True])
def test_metadata_miss_rescans_secondary_or_refuses(rig, monkeypatch, installed):
    from hermes_cli import web_server
    profiles, root = _discovery(rig, monkeypatch)
    monkeypatch.setattr(web_server, "_get_dashboard_plugins", lambda: [])  # stale cached list
    if not installed:
        (root / "dashboard" / "manifest.json").unlink()
    else:
        (rig.homes["secondary"] / "config.yaml").write_text(
            "plugins:\n  enabled: [hermes-hq-push]\n  disabled: [watch-alias]\n")
    response = call(rig, "/watch/v1/sessions/s1/state")
    assert (response.status_code, response.json()["error"]) == (
        (403, "plugin_consent_withheld") if installed else (501, "feature_unavailable"))
    assert profiles._profile_plugins  # core's real rescan ran
