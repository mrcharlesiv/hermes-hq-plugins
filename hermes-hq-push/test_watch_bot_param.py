"""bot= stays in the gateway, with target consent, LOCAL ownership and no ambient fallback.

Uses the target core's real HTTP context, SessionAuthorities registry, owner comparison and
SessionEvents; only gateway execution and plugin discovery metadata are stand-ins.
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from test_watch_api import Authority, _load, _publish


@pytest.fixture
def rig(monkeypatch, tmp_path):
    import hermes_constants
    from agent import secret_scope
    from gateway.owner_identity import host_owner_subject
    from gateway.session_authorities import SessionAuthorities
    from hermes_cli import web_server, web_server_cron, web_server_profiles

    watch = _load("watch_bot_registry")
    default_home = tmp_path / "default"
    other_home = default_home / "profiles" / "secondary"
    homes = {"default": default_home, "secondary": other_home}
    for home in homes.values():
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("plugins:\n  enabled: [hermes-hq-push]\n")
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.setattr(hermes_constants, "_PINNED_PROCESS_HERMES_HOME", None, raising=False)
    monkeypatch.setattr(secret_scope, "_MULTIPLEX_ACTIVE", False)
    default, secondary = Authority(str(default_home)), Authority(str(other_home))
    subject = host_owner_subject()
    for owner in (default, secondary):
        owner.add("s1", owner=subject)
        owner.state["s1"] = (0, "idle")
    registry = SessionAuthorities(default_home, multiplexed=True)
    registry.add(default_home, default)
    registry.add(other_home, secondary, name="secondary")
    runner = SimpleNamespace(session_authorities=registry, session_authority=default)

    def home(profile):
        if profile not in homes:
            raise HTTPException(404, "Profile does not exist")
        return profile, homes[profile]

    monkeypatch.setattr(web_server_cron, "_cron_profile_home", home)
    monkeypatch.setattr(web_server_profiles, "_resolve_profile_dir", lambda profile: home(profile)[1])
    monkeypatch.setattr(web_server, "_has_valid_session_token", lambda request: request.headers.get("authorization") == "Bearer owner")
    monkeypatch.setattr(web_server, "_get_dashboard_plugins", lambda: [
        {"name": "hermes-hq-push", "source": "user", "_owned": {"hermes-hq-push"},
         "_spellings": {"hermes-hq-push", "hq-alias"}}])
    app = FastAPI()
    app.state.session_authority = default
    app.state.gateway_runner = runner
    app.state.auth_required = False
    native = SimpleNamespace(value=None)

    @app.middleware("http")
    async def principal(request: Request, call_next):
        if native.value is not None:
            request.state.native_http_principal = native.value
        return await call_next(request)

    app.include_router(watch.router)
    app.include_router(watch.asks_router)
    yield SimpleNamespace(watch=watch, client=TestClient(app), default=default, secondary=secondary,
                          registry=registry, homes=homes, subject=subject, native=native,
                          headers={"Authorization": "Bearer owner"})


def call(rig, route, bot="secondary", **kwargs):
    query = "?bot=" + bot + "&profile=default&wait=0"
    if route.endswith("/events"):
        query += "&after=" + rig.secondary.sessions["s1"].event_stream.watermark()[0] + ":0"
    if route.endswith("/messages"):
        return rig.client.post(route + query, headers=rig.headers,
                               json={"client_id": "watch-msg-bot1", "text": "hi"}, **kwargs)
    return rig.client.get(route + query, headers=rig.headers, **kwargs)


ROUTES = ["/watch/v1/capabilities", "/watch/v1/sessions/s1/messages",
          "/watch/v1/sessions/s1/state", "/watch/v1/sessions/s1/events"]


@pytest.mark.parametrize("route", ROUTES)
def test_owner_routing_collisions_and_submission(rig, route):
    rig.default.state["s1"] = (9, "running")
    for owner, text in ((rig.default, "default-only"), (rig.secondary, "secondary-only")):
        _publish(owner.sessions["s1"].event_stream, "s1", "message.delta", {"text": text})
    response = call(rig, route)
    assert response.status_code in (200, 202), response.text
    if route.endswith("/messages"):
        assert len(rig.secondary.submits) == 1 and rig.default.submits == []
        actor, submission = rig.secondary.submits[0]
        assert submission.ref.profile_id == rig.secondary.profile_id
        assert actor.subject == rig.subject and "session:operator" not in actor.capabilities
    elif route.endswith("/state"):
        assert response.json()["working"] is False
    elif route.endswith("/events"):
        assert "secondary-only" in response.text and "default-only" not in response.text


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("policy", ["disabled", "not-enabled", "alias-disabled"])
def test_target_profile_consent_is_required_and_never_falls_back(rig, route, policy):
    config = {"disabled": "plugins:\n  enabled: [hermes-hq-push]\n  disabled: [hermes-hq-push]\n",
              "not-enabled": "plugins:\n  enabled: []\n",
              "alias-disabled": "plugins:\n  enabled: [hermes-hq-push]\n  disabled: [hq-alias]\n"}[policy]
    (rig.homes["secondary"] / "config.yaml").write_text(config)
    response = call(rig, route)
    assert (response.status_code, response.json()["error"]) == (403, "plugin_consent_withheld")
    assert rig.default.submits == rig.secondary.submits == []
    assert call(rig, "/watch/v1/capabilities", bot="default").status_code == 200


@pytest.mark.parametrize("route", ROUTES[1:])
@pytest.mark.parametrize("source", ["wrong-owner", "telegram", "no-source"])
def test_only_owned_local_chat_sessions_are_allowed(rig, route, source):
    from gateway.config import Platform
    live = rig.secondary.sessions["s1"]
    if source == "wrong-owner":
        live.source.user_id = "uid:99999999"
    elif source == "telegram":
        live.source.platform = Platform.TELEGRAM
    else:
        live.source = None
    response = call(rig, route)
    assert (response.status_code, response.json()["error"]) == (403, "permission_denied")
    assert rig.default.submits == rig.secondary.submits == []
    assert live.event_stream.observers == set()


@pytest.mark.parametrize("route", ROUTES)
def test_native_grant_cannot_select_another_profile(rig, route):
    rig.native.value = {"subject": rig.subject, "profile_id": rig.default.profile_id, "instance_id": "native"}
    response = call(rig, route)
    assert (response.status_code, response.json()["error"]) == (403, "profile_mismatch")
    assert rig.default.submits == rig.secondary.submits == []


def test_registry_miss_uses_real_persistence_shape_without_default_fallback(rig):
    assert call(rig, "/watch/v1/capabilities", bot="missing").status_code == 404
    rig.registry.remove(rig.homes["secondary"])
    response = call(rig, "/watch/v1/capabilities")
    assert response.status_code == 200 and response.json()["authority"] is False
    assert not response.json()["features"]["approvals"]
    assert call(rig, "/watch/v1/sessions/s1/state").json()["error"] == "profile_mismatch"
    assert rig.default.submits == []


def test_history_uses_the_selected_bot_store_and_its_consent(rig, monkeypatch):
    from hermes_cli import web_server_sessions
    from persistence_assembly import open_persistence, profile_scope
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    monkeypatch.setattr(web_server_sessions, '_session_db_path_for_profile', lambda p: rig.homes[p] / 'state.db')
    path = '/watch/v1/sessions/s1/history?bot=secondary&profile=default'
    stores = []
    try:
        for profile in ('default', 'secondary'):
            store = open_persistence(profile_scope(home=rig.homes[profile]), eager=True)
            stores.append(store)
            getattr(rig, profile).persistence = store
            store.sessions.create(NewSession('s1', 'local', user_id=rig.subject, profile_name=profile))
            store.messages.append('s1', NewMessage('user', profile + '-only'))
            # Even identical rows, IDs, actors and calls cannot share a detail handle across bots.
            card = dict(id='same', function=dict(name='draft_message', arguments={'body': 'Same words'}))
            store.messages.append('s1', NewMessage('assistant', '', tool_calls=(card,)))
        response = rig.client.get(path, headers=rig.headers)
        detail = response.json()['items'][-1]['detail']
        assert rig.client.get(path + '&card=' + detail, headers=rig.headers).json()['card']['body'] == 'Same words'
        foreign = rig.client.get(path.replace('secondary', 'default') + '&card=' + detail, headers=rig.headers)
        assert foreign.status_code == 409 and 'Same words' not in foreign.text
        assert response.status_code == 200 and 'secondary-only' in response.text and 'default-only' not in response.text, response.text
        rig.native.value = {'subject': rig.subject, 'profile_id': rig.default.profile_id, 'instance_id': 'native'}
        assert rig.client.get(path, headers=rig.headers).status_code == 403
        rig.native.value = None
        (rig.homes['secondary'] / 'config.yaml').write_text('plugins:\n  disabled: [hermes-hq-push]\n')
        assert rig.client.get(path, headers=rig.headers).json()['error'] == 'plugin_consent_withheld'
    finally:
        for store in stores:
            store.close()


def test_sign_in_precedes_consent(rig):
    rig.headers = {}
    (rig.homes["secondary"] / "config.yaml").write_text("plugins:\n  disabled: [hermes-hq-push]\n")
    assert call(rig, "/watch/v1/capabilities").status_code == 401


@pytest.mark.parametrize("method,path", [("get", "/watch/asks"), ("post", "/watch/asks/question-1")])
@pytest.mark.parametrize("refusal", ["disabled", "wrong-owner", "telegram"])
def test_ask_reads_and_answers_obey_the_same_consent_and_local_owner_policy(rig, method, path, refusal):
    from gateway.config import Platform
    if refusal == "disabled":
        (rig.homes["secondary"] / "config.yaml").write_text("plugins:\n  disabled: [hermes-hq-push]\n")
        expected = "plugin_consent_withheld"
    else:
        live = rig.secondary.sessions["s1"]
        if refusal == "wrong-owner":
            live.source.user_id = "uid:99999999"
        else:
            live.source.platform = Platform.TELEGRAM
        expected = "permission_denied"
    kwargs = {"json": {"answer": "Ridge"}} if method == "post" else {}
    response = getattr(rig.client, method)(path + "?bot=secondary&session=s1", headers=rig.headers, **kwargs)
    assert (response.status_code, response.json()["error"]) == (403, expected)
    assert rig.default.submits == rig.secondary.submits == []


def test_hosted_bot_does_not_bypass_missing_authority():
    watch = _load("watch_bot_hosted")
    app = FastAPI()

    @app.middleware("http")
    async def hosted(request: Request, call_next):
        request.state.hosted_http_authenticated = True
        return await call_next(request)

    app.include_router(watch.router)
    client = TestClient(app)
    assert client.get("/watch/v1/capabilities?bot=secondary").json()["authority"] is False
    assert client.get("/watch/v1/sessions/s1/state?bot=secondary").status_code == 503
