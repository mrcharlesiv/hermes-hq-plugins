"""Tests for plan_usage.py against the real Hermes checkout (HERMES_AGENT, else ~/.hermes/hermes-agent)."""
import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
HERMES = os.environ.get("HERMES_AGENT", os.path.expanduser("~/.hermes/hermes-agent"))
for folder in (HERMES, str(HERE)):
    if folder not in sys.path:
        sys.path.insert(0, folder)

import plan_usage as pu  # noqa: E402

PLUGIN = pu.CLAUDE_PLUGIN
TOKEN = "sk-ant-oat01-made-up-token"
OTHER = "sk-ant-oat01-another-made-up-token"


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(pu, "_data_dir", lambda: tmp_path / "data")
    # Hermes also looks for the computer's own Claude Code login (keychain or ~/.claude). No test may see it.
    from agent import anthropic_credentials
    monkeypatch.setattr(anthropic_credentials, "read_claude_code_credentials", lambda *a, **k: None)
    pu._written.clear()
    pu._why.clear()
    return home


def pool(home, provider, *tokens):
    rows = [{"id": f"row{i}", "label": f"login {i}", "auth_type": "oauth", "priority": i,
             "source": "manual:claude_setup_token", "access_token": token} for i, token in enumerate(tokens)]
    (home / "auth.json").write_text(json.dumps({"version": 1, "providers": {}, "credential_pool": {provider: rows}}))


def week(used=0.11, ahead=3 * 86400):
    return {"seven_day": {"utilization": used, "resetsAt": int(time.time()) + ahead}}


def row(slug=PLUGIN, **more):
    return {"slug": slug, "name": slug, "authenticated": True, **more}


def test_headers_of_a_real_reply():
    now = 1798140000
    rows = pu.from_headers({
        "Anthropic-Ratelimit-Unified-7d-Utilization": "0.11", "anthropic-ratelimit-unified-7d-reset": "1798509600",
        "anthropic-ratelimit-unified-5h-utilization": "0.4", "anthropic-ratelimit-unified-5h-reset": "1798150000",
        "anthropic-ratelimit-unified-overage-utilization": "0.0"}, now)
    assert [(r["label"], r["used_percent"]) for r in rows] == [("Current session", 40.0), ("Current week", 11.0)]
    assert rows[1]["resets_at"] == "2026-12-29T02:00:00+00:00"


@pytest.mark.parametrize("bad", ["", "nan", "inf", None, True, "-1"])
def test_a_broken_number_is_no_reading(bad):
    assert pu.from_headers({"anthropic-ratelimit-unified-7d-utilization": bad}, 0) == []


def test_the_highest_percentage_alone_gets_no_window_name():
    now = time.time()
    rows = pu.from_summary({"window": "seven_day", "resets_at": now + 100, "utilization": 0.8}, now)
    assert rows == [{"label": "Plan limit", "used_percent": 80.0, "scope": "account", "resets_at": None}]


def test_a_token_login_shows_what_its_last_reply_said(fresh):
    pool(fresh, PLUGIN, TOKEN)
    pu.note(PLUGIN, pu._reply_id(PLUGIN, TOKEN), pu.from_summary({"hq_windows": week()}, time.time()))
    rows = [row()]
    pu.fill(rows)
    assert rows[0]["usage"]["windows"][0]["used_percent"] == 11.0


def test_another_login_never_sees_it(fresh):
    pool(fresh, PLUGIN, TOKEN)
    pu.note(PLUGIN, pu._reply_id(PLUGIN, TOKEN), pu.from_summary({"hq_windows": week()}, time.time()))
    pool(fresh, PLUGIN, OTHER)
    rows = [row()]
    pu.fill(rows)
    assert "usage" not in rows[0]


def test_two_logins_keep_their_own_numbers(fresh):
    from agent.account_usage_cache import _token_identity
    pool(fresh, PLUGIN, TOKEN, OTHER)
    pu.note(PLUGIN, pu._reply_id(PLUGIN, OTHER), pu.from_summary({"hq_windows": week(0.7)}, time.time()))
    ids = [_token_identity(PLUGIN, t) for t in (TOKEN, OTHER)]
    rows = [row(usage={"accounts": [{"id": i, "label": "", "windows": [], "state": "unknown", "resets_at": None}
                                    for i in ids]})]
    pu.fill(rows)
    first, second = rows[0]["usage"]["accounts"]
    assert first["state"] == "unknown" and not first["windows"]
    assert second["state"] == "ready" and second["windows"][0]["used_percent"] == 70.0


def test_one_of_two_logins_with_an_older_reading_gets_it_dated(fresh):
    pool(fresh, PLUGIN, TOKEN, OTHER)
    now = time.time()
    ids = [pu._reply_id(PLUGIN, t) for t in (TOKEN, OTHER)]
    pu.note(PLUGIN, ids[0], pu.from_summary({"hq_windows": week(0.4)}, now), now=now - 3600)
    rows = [row(usage={"accounts": [{"id": i, "label": "", "windows": [], "state": "unknown", "resets_at": None}
                                    for i in ids]})]
    pu.fill(rows, now=now)
    assert all(a["state"] == "unknown" and not a["windows"] for a in rows[0]["usage"]["accounts"])
    assert list(rows[0]["usage_seen"]) == [ids[0]]
    assert rows[0]["usage_seen"][ids[0]]["windows"][0]["used_percent"] == 40.0


def test_a_reply_that_names_no_login_is_dropped_when_there_are_several(fresh):
    pool(fresh, PLUGIN, TOKEN, OTHER)
    assert pu._reply_id(PLUGIN, "placeholder") is False
    assert pu.note(PLUGIN, False, [{"x": 1}]) is False


def test_a_chat_on_another_login_is_noted_under_that_login(fresh):
    pool(fresh, PLUGIN, TOKEN)
    assert pu._reply_id(PLUGIN, OTHER) != pu._reply_id(PLUGIN, TOKEN) == pu._current_id(PLUGIN)
    assert pu._reply_id(PLUGIN, "placeholder") == pu._current_id(PLUGIN)


def test_an_older_reading_is_dated_then_dropped(fresh):
    pool(fresh, PLUGIN, TOKEN)
    now = time.time()
    who = pu._reply_id(PLUGIN, TOKEN)
    pu.note(PLUGIN, who, pu.from_summary({"hq_windows": week()}, now), now=now - 3600)
    rows = [row()]
    pu.fill(rows, now=now)
    assert rows[0]["usage"]["windows"] == [] and rows[0]["usage_note"] == "after_reply"
    assert rows[0]["usage"]["last_known"]["windows"][0]["used_percent"] == 11.0
    rows = [row()]
    pu.fill(rows, now=now + pu.KEEP_S)
    assert "usage" not in rows[0]


def test_a_window_that_reset_is_gone(fresh):
    pool(fresh, PLUGIN, TOKEN)
    now = time.time()
    pu.note(PLUGIN, pu._reply_id(PLUGIN, TOKEN), pu.from_summary({"hq_windows": week(ahead=60)}, now))
    rows = [row()]
    pu.fill(rows, now=now + 120)
    assert "usage" not in rows[0]


def test_hermes_own_reading_wins(fresh):
    pool(fresh, PLUGIN, TOKEN)
    pu.note(PLUGIN, pu._reply_id(PLUGIN, TOKEN), pu.from_summary({"hq_windows": week()}, time.time()))
    own = {"windows": [{"label": "Current week", "used_percent": 12.0, "resets_at": None, "scope": "account"}]}
    rows = [row(usage=own)]
    pu.fill(rows)
    assert rows[0]["usage"] is own


def route(provider, key, url="https://api.anthropic.com"):
    from agent.allowance.route import SessionUsageRoute
    return types.SimpleNamespace(session_route=SessionUsageRoute.capture(provider, url, key))


@pytest.mark.parametrize("slug", [PLUGIN, "anthropic"])
def test_an_open_chat_shows_its_own_login_only(fresh, slug):
    pool(fresh, slug, TOKEN)
    pu.note(slug, pu._reply_id(slug, TOKEN), pu.from_summary({"hq_windows": week()}, time.time()))
    rows = [row(slug)]
    pu.fill(rows, route(slug, TOKEN))
    assert rows[0]["usage"]["windows"][0]["used_percent"] == 11.0
    rows = [row(slug)]
    pu.fill(rows, route(slug, OTHER))
    assert "usage" not in rows[0]
    rows = [row(slug)]
    pu.fill(rows, route("", ""))  # opened, no reply yet: its login isn't known
    assert "usage" not in rows[0]


def test_an_open_chat_on_another_address_shows_no_plan(fresh):
    pool(fresh, "anthropic", TOKEN)
    pu.note("anthropic", pu._reply_id("anthropic", TOKEN), pu.from_summary({"hq_windows": week()}, time.time()))
    rows = [row("anthropic")]
    pu.fill(rows, route("anthropic", TOKEN, "https://proxy.example.com"))
    assert "usage" not in rows[0]


def test_a_chat_without_a_reply_hides_only_its_own_provider(fresh):
    pu.note(PLUGIN, None, pu.from_summary({"hq_windows": week()}, time.time()))
    context = route("", "")
    for current, shown in ((PLUGIN, False), ("openai-codex", True)):
        context.current_provider = current
        rows = [row()]
        pu.fill(rows, context)
        assert bool(rows[0].get("usage")) is shown


def test_an_open_chat_keeps_the_list_of_several_logins(fresh):
    pu.note(PLUGIN, "fp:a", pu.from_summary({"hq_windows": week()}, time.time()))
    rows = [row(usage={"accounts": [{"id": "fp:a", "state": "unknown", "windows": []}]})]
    pu.fill(rows, route(PLUGIN, "sk-ant-oat01-a"))
    assert rows[0]["usage"]["accounts"][0]["state"] == "ready"


def test_a_row_with_an_answer_is_no_longer_being_read(fresh, monkeypatch):
    pool(fresh, "anthropic", TOKEN)
    rows = [row("anthropic", usage_pending=True)]
    pu.fill(rows)
    assert rows[0]["usage_pending"] is True  # nothing known yet, so Hermes's word stands
    monkeypatch.setitem(pu._why, (pu._home(), "anthropic"), "after_reply")
    pu.fill(rows)
    assert rows[0]["usage_note"] == "after_reply" and "usage_pending" not in rows[0]
    pu.note("anthropic", pu._current_id("anthropic"), pu.from_summary({"hq_windows": week()}, time.time()))
    rows = [row("anthropic", usage_pending=True)]
    pu.fill(rows)
    assert rows[0]["usage"]["windows"] and "usage_pending" not in rows[0]


def test_a_provider_sent_to_another_address_says_so(fresh):
    rows = [row("anthropic")]
    pu.fill(rows, types.SimpleNamespace(session_route=None, current_provider="anthropic",
                                        current_base_url="https://proxy.example.com"))
    assert rows[0]["usage_note"] == "unsupported"


def test_a_route_that_cannot_be_read_is_no_reason(fresh, monkeypatch):
    from agent.allowance import route as routes

    def broken(provider):
        raise ValueError
    monkeypatch.setattr(routes, "ambient_endpoint", broken)
    assert pu._elsewhere("openrouter", None) is False
    monkeypatch.setattr(routes, "ambient_endpoint", lambda provider: "https://proxy.example.com/v1")
    assert pu._elsewhere("openrouter", None) is True


def test_an_api_key_has_no_plan(fresh):
    from types import SimpleNamespace as N
    said = "Anthropic account limits are only available for OAuth-backed Claude accounts."
    assert pu._outcome("anthropic", N(windows=(), details=(), unavailable_reason=said), None) == "unsupported"


def test_nothing_secret_is_written(fresh, tmp_path):
    pool(fresh, PLUGIN, TOKEN)
    pu.note(PLUGIN, pu._reply_id(PLUGIN, TOKEN), pu.from_summary({"hq_windows": week()}, time.time()))
    files = list((tmp_path / "data").rglob("*.json"))
    assert len(files) == 1 and "sk-ant" not in files[0].read_text() + files[0].name
    assert files[0].stat().st_mode & 0o077 == 0


def test_reasons(fresh):
    import httpx

    def http(code):
        request = httpx.Request("GET", "https://example.com")
        return httpx.HTTPStatusError("x", request=request, response=httpx.Response(code, request=request))
    assert pu._reason("openrouter", http(401)) == "rejected"
    assert pu._reason("anthropic", http(403)) == "after_reply"
    assert pu._reason("openai-codex", httpx.ConnectTimeout("x")) == "unreachable"
    assert pu._reason("openai-codex", http(504)) == "failed"
    pu._why[(pu._home(), "openrouter")] = "rejected"
    rows = [row("openrouter"), row("zai"), row("openai-codex")]
    pu.fill(rows)
    assert [r.get("usage_note") for r in rows] == ["rejected", "unsupported", None]


@pytest.fixture(autouse=True, params=[False, True], ids=["one bot", "many bots in one gateway"])
def scoped(request, fresh, monkeypatch):
    """How Hermes runs a bot: alone, or as one of several in a gateway, where a key can only be read in its scope."""
    from agent import secret_scope
    monkeypatch.setattr(secret_scope, "_MULTIPLEX_ACTIVE", request.param)
    token = secret_scope.set_secret_scope({}, profile_home=str(fresh))
    yield
    secret_scope.reset_secret_scope(token)


def test_installed_in_hermes_end_to_end(fresh, monkeypatch):
    """The real Hermes functions, wrapped: a reply is noted, the empty row filled, a failed read explained."""
    import httpx
    from agent import account_usage, account_usage_cache, api_request_hooks, rate_limit_credits
    from hermes_cli import inventory

    # Other tests load the whole add-on, whose own copy of this module may already be in place.
    for owner, name in ((api_request_hooks.ApiRequestHooksMixin, "_usage_summary_for_api_request_hook"),
                        (rate_limit_credits.RateLimitCreditsMixin, "_capture_anthropic_response_headers"),
                        (account_usage, "fetch_account_usage"), (inventory, "_apply_usage")):
        now = getattr(owner, name)
        monkeypatch.setattr(owner, name, now.__wrapped__ if getattr(now, pu.MARK, False) else now)
    said = pu.install(pu._data_dir)
    assert "absent" not in said, said
    assert pu.install(pu._data_dir).count("already") == 4
    pool(fresh, PLUGIN, TOKEN)

    class Agent(api_request_hooks.ApiRequestHooksMixin, rate_limit_credits.RateLimitCreditsMixin):
        provider, api_mode, api_key = PLUGIN, "chat_completions", TOKEN
        base_url = ""

        def _capture_rate_limits(self, response): ...
        def _capture_credits(self, response): ...

    note = types.SimpleNamespace(window="seven_day", utilization=0.2, hq_windows=week(0.2))
    usage = types.SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2,
                                  native_admission=types.SimpleNamespace(rate_limit=note))
    assert Agent()._usage_summary_for_api_request_hook(types.SimpleNamespace(usage=usage))["total_tokens"] == 2
    monkeypatch.setattr(account_usage_cache, "refresh_account_usage_async", lambda wanted: [])
    rows = [row()]
    inventory._apply_usage(rows)
    assert rows[0]["usage"]["windows"][0]["used_percent"] == 20.0

    pool(fresh, "anthropic", TOKEN)
    agent = Agent()
    agent.provider = "anthropic"
    agent._capture_anthropic_response_headers(types.SimpleNamespace(headers={
        "anthropic-ratelimit-unified-7d-utilization": "0.3",
        "anthropic-ratelimit-unified-7d-reset": str(int(time.time()) + 9999)}))
    rows = [row("anthropic")]
    inventory._apply_usage(rows)
    assert rows[0]["usage"]["windows"][0]["used_percent"] == 30.0

    def refused(*a, **k):
        request = httpx.Request("GET", "https://example.com")
        raise httpx.HTTPStatusError("x", request=request, response=httpx.Response(401, request=request))
    monkeypatch.setitem(account_usage._USAGE_FETCHERS, "openrouter", refused)
    heard = []
    assert account_usage.fetch_account_usage("openrouter", on_error=heard.append) is None
    assert len(heard) == 1
    assert pu._why[(pu._home(), "openrouter")] == "rejected"


def test_every_window_is_kept_from_the_claude_plugin(monkeypatch):
    plugin = types.ModuleType("made_up.directsdk")
    plugin._rate_limit_summary = lambda event: {"window": "seven_day", "utilization": 0.9}
    monkeypatch.setitem(sys.modules, "made_up.directsdk", plugin)
    pu._widen()
    soon = int(time.time()) + 500
    summary = plugin._rate_limit_summary({"rate_limit_info": {"unifiedWindows": {
        "five_hour": {"utilization": 0.9, "resetsAt": soon}, "seven_day": {"utilization": 0.1, "resetsAt": soon}}}})
    assert [w["used_percent"] for w in pu.from_summary(summary, time.time())] == [90.0, 10.0]


def test_a_read_that_worked_outlives_a_restart_but_never_hides_a_new_read(fresh):
    from datetime import datetime, timedelta, timezone

    from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
    pool(fresh, "openai-codex", "made-up-codex-token")
    reset = datetime.now(timezone.utc) + timedelta(days=2)
    pu._keep_read("openai-codex", AccountUsageSnapshot(
        provider="openai-codex", source="x", fetched_at=datetime.now(timezone.utc),
        windows=(AccountUsageWindow("Weekly", 11.0, reset),)), {})
    later = time.time() + 7200
    rows = [row("openai-codex")]
    pu.fill(rows, now=later)
    assert "usage" not in rows[0]  # Hermes is still asking
    pu._why[(pu._home(), "openai-codex")] = "unreachable"
    pu.fill(rows, now=later)
    assert rows[0]["usage"]["last_known"]["windows"][0]["used_percent"] == 11.0
    assert rows[0]["usage_note"] == "unreachable"
