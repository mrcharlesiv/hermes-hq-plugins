"""Grok Live on Hermes 1.0+ (0.9.103): ``tools.xai_http`` is gone and Hermes runs Grok Voice itself, so the add-on's
``/voice/grok-live`` routes are retired with an answer the app understands (``use_core_route``) instead of the old
``unsupported_hermes``. Nothing here needs ``tools.xai_http`` or any xAI call; ``python3.12 -m pytest -q
test_grok_live_core.py`` from the plugin folder (conftest.py pins HERMES_HOME to a throwaway folder).
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

HERE = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("grok_live_core_under_test", HERE / "grok_live.py")
grok_live = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(grok_live)

BASE = "/api/plugins/hermes-hq-push"


@pytest.fixture
def core_present(monkeypatch):
    """A Hermes 1.0 that carries ``speech.voice.live_engines``, without importing the real voice stack."""
    monkeypatch.setitem(sys.modules, grok_live.CORE_MODULE, types.ModuleType(grok_live.CORE_MODULE))


@pytest.fixture
def core_absent(monkeypatch):
    monkeypatch.delitem(sys.modules, grok_live.CORE_MODULE, raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **kw: None)


def test_core_route_is_seen_when_the_module_is_loaded(core_present):
    assert grok_live.core_route_present() is True


def test_core_route_is_seen_by_lookup_without_importing_it(monkeypatch):
    monkeypatch.delitem(sys.modules, grok_live.CORE_MODULE, raising=False)
    looked_up = []

    def find_spec(name, *args, **kwargs):
        looked_up.append(name)
        return object()

    monkeypatch.setattr(importlib.util, "find_spec", find_spec)
    assert grok_live.core_route_present() is True
    assert looked_up == [grok_live.CORE_MODULE]
    assert grok_live.CORE_MODULE not in sys.modules  # looked up, never imported


def test_core_route_is_absent_on_an_older_hermes(core_absent):
    assert grok_live.core_route_present() is False


def test_core_route_lookup_never_raises(monkeypatch):
    monkeypatch.delitem(sys.modules, grok_live.CORE_MODULE, raising=False)

    def broken(name, *args, **kwargs):
        raise ModuleNotFoundError("No module named 'speech'")

    monkeypatch.setattr(importlib.util, "find_spec", broken)
    assert grok_live.core_route_present() is False


def test_status_on_hermes_1_says_use_the_core_route_without_touching_hermes(core_present, monkeypatch):
    # No profile scope, no config read, no tools.xai_http: the answer needs no Hermes internals at all.
    monkeypatch.setattr(grok_live, "_scope", lambda profile: pytest.fail("the retired route must not open a scope"))
    assert grok_live.status("any-bot") == {
        "ok": True, "available": False, "auth": None, "model": grok_live.DEFAULT_MODEL,
        "voice": grok_live.DEFAULT_VOICE, "reason": "use_core_route",
        "core_route": "/api/audio/voice-live", "engine": "grok-live"}


def test_status_reason_is_a_stable_word_the_app_matches():
    assert grok_live.USE_CORE_ROUTE == "use_core_route"
    assert grok_live.core_route_answer()["reason"] == "use_core_route"


def test_mint_on_hermes_1_is_gone_and_names_the_core_route(core_present, monkeypatch):
    monkeypatch.setattr(grok_live, "_scope", lambda profile: pytest.fail("the retired route must not open a scope"))
    monkeypatch.setattr(grok_live, "_post_client_secret", lambda *a, **kw: pytest.fail("nothing is minted here"))
    with pytest.raises(grok_live.GrokLiveError) as error:
        grok_live.mint_session("any-bot")
    assert error.value.status_code == 410 and error.value.detail == "use_core_route"


def test_older_hermes_without_xai_http_still_says_unsupported(core_absent, monkeypatch):
    # Unchanged for a Hermes that has neither the core route nor tools.xai_http: the add-on loads and answers.
    import contextlib
    monkeypatch.setattr(grok_live, "_scope", lambda profile: contextlib.nullcontext())
    monkeypatch.setattr(grok_live, "_config_section", lambda: {})
    monkeypatch.setitem(sys.modules, "tools.xai_http", None)
    result = grok_live.status("old")
    assert result["available"] is False and result["reason"] == "unsupported_hermes"
    with pytest.raises(grok_live.GrokLiveError) as error:
        grok_live.mint_session("old")
    assert error.value.status_code == 503 and error.value.detail == "no_credentials"


def test_module_imports_without_any_hermes_module():
    # The add-on must load on every Hermes: no top-level import of tools.xai_http or the core engines.
    source = (HERE / "grok_live.py").read_text()
    top_level = [line for line in source.splitlines() if line.startswith(("import ", "from "))]
    assert top_level == ["import logging"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    monkeypatch.setenv("HERMES_HQ_PUSH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HERMES_HQ_PUSH_RELAY_URL", "off")
    core = sys.modules.get("hermes_hq_push_core")
    if core is None:
        spec = importlib.util.spec_from_file_location("hermes_hq_push_core", HERE / "push.py")
        core = importlib.util.module_from_spec(spec)
        sys.modules["hermes_hq_push_core"] = core
        spec.loader.exec_module(core)
    core._watcher_started = True  # no reply watcher in a test
    spec = importlib.util.spec_from_file_location("hermes_hq_push_api_grok_core_under_test",
                                                   HERE / "dashboard" / "plugin_api.py")
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    # The route module holds its own copy of grok_live: retire it through that copy.
    monkeypatch.setattr(api.grok_live, "core_route_present", lambda: True)
    app = FastAPI()
    app.include_router(api.router, prefix=BASE)
    return TestClient(app)


def test_route_status_on_hermes_1_is_200_use_core_route(client):
    resp = client.get(f"{BASE}/voice/grok-live/status", params={"profile": "any-bot"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["available"] is False
    assert body["reason"] == "use_core_route" and body["core_route"] == "/api/audio/voice-live"


def test_route_session_on_hermes_1_is_410_with_the_same_word(client):
    resp = client.post(f"{BASE}/voice/grok-live/session", params={"profile": "any-bot"}, json={})
    assert resp.status_code == 410
    assert resp.json() == {"ok": False, "detail": "use_core_route"}
