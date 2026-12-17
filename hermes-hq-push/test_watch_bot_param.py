"""Owner-scoped watch requests stay in the gateway via bot=, never a default authority fallback."""
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from test_watch_api import ALICE, PREFIX, Authority, _client, _load


@pytest.mark.parametrize("route", ["/capabilities", "/sessions/s1/messages", "/sessions/s1/state", "/sessions/s1/events"])
def test_bot_selects_owner_on_every_authority_route(monkeypatch, route):
    watch = _load("watch_bot_routes")
    owner = Authority()
    owner.add("s1")
    client, holder = _client(watch, monkeypatch, owner)
    query = "?bot=secondary&profile=default&wait=0"
    if route.endswith("/messages"):
        response = client.post(PREFIX + route + query, headers=ALICE,
                               json={"client_id": "watch-msg-bot1", "text": "hi"})
    else:
        response = client.get(PREFIX + route + query, headers=ALICE)
    assert response.status_code in (200, 202), response.text
    assert holder.seen == ["secondary"]


def test_real_context_bot_uses_secondary_registry_and_fails_closed(monkeypatch, tmp_path):
    from gateway.session_authorities import SessionAuthorities
    from hermes_cli import web_server, web_server_cron

    watch = _load("watch_bot_registry")
    default_home = tmp_path / "default"
    other_home = tmp_path / "secondary"
    default = SimpleNamespace(profile_id=str(default_home), db=SimpleNamespace(db_path=default_home / "state.db"))
    secondary = SimpleNamespace(profile_id=str(other_home), db=SimpleNamespace(db_path=other_home / "state.db"))
    registry = SessionAuthorities(default_home, multiplexed=True)
    registry.add(default_home, default)
    registry.add(other_home, secondary, name="secondary")
    runner = SimpleNamespace(session_authorities=registry, session_authority=default)
    homes = {"default": default_home, "secondary": other_home}

    def home(profile):
        if profile not in homes:
            raise HTTPException(404, "Profile does not exist")
        return profile, homes[profile]

    monkeypatch.setattr(web_server_cron, "_cron_profile_home", home)
    monkeypatch.setattr(web_server, "_has_valid_session_token", lambda request: True)
    app = FastAPI()
    app.state.session_authority = default
    app.state.gateway_runner = runner
    app.state.auth_required = False
    app.include_router(watch.router)
    seen = []
    original = watch._caller

    def caller(request, profile, **kwargs):
        result = original(request, profile, **kwargs)
        seen.append(result[0])
        return result

    monkeypatch.setattr(watch, "_caller", caller)
    client = TestClient(app)
    response = client.get("/watch/v1/capabilities?bot=secondary")
    assert response.status_code == 200 and response.json()["authority"] is True
    assert seen[-1] is secondary and seen[-1] is not default
    assert client.get("/watch/v1/capabilities?bot=missing").status_code == 404
    registry.remove(other_home)
    response = client.get("/watch/v1/capabilities?bot=secondary&profile=default")
    assert response.status_code == 200 and response.json()["authority"] is False
    assert not response.json()["features"]["approvals"]
    assert seen[-1] is None
    response = client.get("/watch/v1/sessions/s1/state?bot=secondary")
    assert response.status_code == 403
    assert response.json()["error"] == "profile_mismatch"


def test_hosted_bot_does_not_bypass_missing_authority():
    watch = _load("watch_bot_hosted")
    app = FastAPI()

    @app.middleware("http")
    async def hosted(request: Request, call_next):
        request.state.hosted_http_authenticated = True
        return await call_next(request)

    app.include_router(watch.router)
    client = TestClient(app)
    response = client.get("/watch/v1/capabilities?bot=secondary")
    assert response.json()["authority"] is False
    assert client.get("/watch/v1/sessions/s1/state?bot=secondary").status_code == 503


@pytest.mark.parametrize("query", ["bot=secondary", "bot=secondary&profile=default"])
def test_bot_still_requires_sign_in(monkeypatch, query):
    watch = _load("watch_bot_auth")
    client, _ = _client(watch, monkeypatch, Authority())
    assert client.get(PREFIX + "/capabilities?" + query).status_code == 401
