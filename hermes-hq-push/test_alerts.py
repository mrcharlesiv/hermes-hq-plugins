"""Rich notification cards (alerts.py): the tool, the card switch, shared alert id, and chat/job notes."""
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).parent

if "hermes_hq_alerts" in sys.modules:
    alerts = sys.modules["hermes_hq_alerts"]
else:
    _spec = importlib.util.spec_from_file_location("hermes_hq_alerts", HERE / "alerts.py")
    alerts = importlib.util.module_from_spec(_spec)
    sys.modules["hermes_hq_alerts"] = alerts
    _spec.loader.exec_module(alerts)

ARGS = {
    "app": "Slack",
    "workspace": "Acme",
    "from": "Dana Reyes",
    "where": "DM",
    "when": "2:14 PM",
    "badge": "Urgent",
    "note": "Dana needs the staging webhook token before the **3:30pm partner demo**.",
    "body": "Hey — do you have that staging webhook token handy? Need it before the 3:30 demo.",
    "url": "https://acme.slack.com/archives/D0123DANA/p1700000000123456",
    "link_title": "Open DM",
}


class Ctx:
    def __init__(self):
        self.tools = {}
        self.sections = {}

    def register_tool(self, **kwargs):
        self.tools[kwargs["name"]] = kwargs

    def register_system_prompt_section(self, name, text, max_chars=None):
        self.sections[name] = (text, max_chars)


def registered(tmp_path, serves=True):
    ctx = Ctx()
    alerts.register_tool(ctx, lambda: tmp_path, lambda: serves)
    return ctx.tools["notify_message"], ctx


def test_returns_shown_with_shared_id(tmp_path):
    tool, _ = registered(tmp_path)
    out = json.loads(tool["handler"](dict(ARGS)))
    assert out["alert"] == "shown"
    expected = "n-" + hashlib.sha256(
        "Slack\nDana Reyes\nDM\nHey — do you have that staging webhook token handy? Need it before the 3:30 demo.".encode()
    ).hexdigest()[:8]
    assert out["id"] == expected
    assert "actual message preview" in out["note"]


# The vectors the app's alert tests hold too (MessageAlertCards.parse of a notify_message call): both sides hash the
# raw `app`, `from`, `where` and `body` args, each trimmed as Foundation trims, never the app's canonical names.
SHARED_VECTORS = [
    ({"app": " Slack ", "from": "Dana Reyes", "where": "#launch\n", "body": "  Can you review the deck by 3? \u00a0\n"},
     "n-e0bd3aba"),
    ({"app": "slack", "from": "Dana Reyes", "where": "#launch", "body": "Can you review the deck by 3?"}, "n-3c9fba1f"),
    ({"app": "Slack", "from": "Dana Reyes", "where": "#launch", "body": "\u200bCan you review the deck by 3?\u001f"},
     "n-a9c41aba"),
]


def test_the_id_matches_the_apps_vectors():
    for args, expected in SHARED_VECTORS:
        assert json.loads(alerts.take(dict(args)))["id"] == expected, args
    assert SHARED_VECTORS[0][1] == "n-" + hashlib.sha256(
        b"Slack\nDana Reyes\n#launch\nCan you review the deck by 3?").hexdigest()[:8]
    # Swift trims U+200B and keeps U+001F; Python's own strip() does the opposite.
    assert SHARED_VECTORS[2][1] == "n-" + hashlib.sha256(
        "Slack\nDana Reyes\n#launch\nCan you review the deck by 3?\u001f".encode()).hexdigest()[:8]


def test_when_is_taught_as_a_time_not_ago():
    when = alerts.SCHEMA["parameters"]["properties"]["when"]["description"]
    assert "never \"ago\"" in when and "5m ago" not in when


def test_only_after_an_app_says_it_draws_the_card(tmp_path):
    tool, _ = registered(tmp_path)
    assert tool["check_fn"]() is False
    assert alerts.status(tmp_path) == {"alertCards": True, "alertCardsShown": False}
    alerts.note_cards(tmp_path)
    assert tool["check_fn"]() is True
    assert alerts.status(tmp_path) == {"alertCards": True, "alertCardsShown": True}
    (tmp_path / alerts.SWITCH).touch()
    assert tool["check_fn"]() is False
    assert alerts.status(tmp_path)["alertCards"] is False


def test_system_prompt_section_registered_when_enabled(tmp_path):
    alerts.note_cards(tmp_path)
    _, ctx = registered(tmp_path)
    assert "hermes-hq-push.alerts" in ctx.sections
    text, max_chars = ctx.sections["hermes-hq-push.alerts"]
    assert "`notify_message`" in text and "`body`" in text and "`note`" in text
    assert max_chars is not None and len(text) <= max_chars
    assert len(alerts.PROMPT_SECTION) <= 400


def test_unserved_surface_is_told_to_quote_actual_message(tmp_path):
    tool, _ = registered(tmp_path, serves=False)
    out = json.loads(tool["handler"](dict(ARGS)))
    assert out["status"] == "failed"
    assert "verbatim quote" in out["error"]


def test_validation_errors():
    def err(**changes):
        payload = dict(ARGS, **changes)
        return json.loads(alerts.take(payload)).get("error", "")

    assert "`app` is empty" in err(app=" ")
    assert "`body` is empty" in err(body="")
    assert "https://" in err(url="http://example.com")
    assert "https://" in err(url="javascript:alert(1)")
    assert "`severity`" in err(severity="panic")
    assert "`action`" in err(action="delete_all")
    assert "`attachments`" in err(attachments=[{"name": f"f{i}"} for i in range(5)])
    assert "non-empty `name`" in err(attachments=[{"note": "missing"}])
    assert "`meta`" in err(meta=[{"value": str(i)} for i in range(5)])
    assert json.loads(alerts.take({"app": "Slack", "body": "Ping"}))["alert"] == "shown"


def test_chat_and_job_notes(tmp_path):
    assert alerts.context_for(data_dir=tmp_path, platform="desktop", user_message="anything urgent?") is None
    assert alerts.job_note('[Cronjob "Urgent check" output]', data_dir=tmp_path, in_app_chat=True) is None

    alerts.note_cards(tmp_path)
    chat = alerts.context_for(data_dir=tmp_path, platform="desktop", user_message="anything urgent?")
    assert chat and "`notify_message`" in chat and "verbatim preview" in chat
    # Not repeated while still recent
    sent = {"role": "user", "content": "hi", "api_content": "hi\n\n" + chat}
    assert alerts.context_for(data_dir=tmp_path, platform="desktop", user_message="next",
                              conversation_history=[sent]) is None
    # Ignored on non-app platforms and non-typed messages
    assert alerts.context_for(data_dir=tmp_path, platform="telegram", user_message="hi") is None
    assert alerts.context_for(data_dir=tmp_path, platform="desktop", user_message="[Cronjob x]") is None

    job = alerts.job_note('[Cronjob "Urgent check" output]', data_dir=tmp_path, in_app_chat=True)
    assert job and "`notify_message`" in job and "verbatim preview" in job
    assert alerts.job_note('[Cronjob "Urgent check" output]', data_dir=tmp_path, in_app_chat=False) is None
    assert alerts.job_note("plain message", data_dir=tmp_path, in_app_chat=True) is None


def test_init_and_api_wire_alerts():
    init_src = (HERE / "__init__.py").read_text()
    api_src = (HERE / "dashboard" / "plugin_api.py").read_text()
    assert "alerts.register_tool(" in init_src
    assert "alerts.job_note(" in init_src
    assert "alerts.context_for(" in init_src
    assert '@router.put("/alerts/cards")' in api_src
    assert "alerts.status(push.data_dir())" in api_src


def test_pre_llm_call_attaches_job_notes_in_served_and_gateway_bot_chats(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("hermes_hq_push_alerts_init_t", HERE / "__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)

    monkeypatch.setattr(plugin.push, "data_dir", lambda: tmp_path)
    plugin.alerts.note_cards(tmp_path)
    plugin.asks.note_cards(tmp_path)
    report = '[Cronjob "Urgent check" output — scheduled job, not the user.]\n\nDana asked about the demo.'

    # Works in unified/served Bot Chat turns (`_serves_app_sessions() == True`) as well as gateway/worker desktop turns.
    monkeypatch.setattr(plugin, "_serves_app_sessions", lambda: True)
    monkeypatch.setattr(plugin, "_in_app_chat", lambda: True)
    res_served = plugin.pre_llm_call(platform="desktop", parent_session_id="", user_message=report, session_id="s1")
    assert res_served and "`notify_message`" in res_served["context"] and "`ask_to_act`" in res_served["context"]

    monkeypatch.setattr(plugin, "_serves_app_sessions", lambda: False)
    monkeypatch.setattr(plugin, "_in_app_chat", lambda: False)
    res_desktop = plugin.pre_llm_call(platform="desktop", parent_session_id="", user_message=report, session_id="s1")
    assert res_desktop and "`notify_message`" in res_desktop["context"] and "`ask_to_act`" in res_desktop["context"]

    # Never leaks into Telegram chats or subagent turns.
    assert plugin.pre_llm_call(platform="telegram", parent_session_id="", user_message=report, session_id="s1") is None
    assert plugin.pre_llm_call(platform="desktop", parent_session_id="parent-1", user_message=report, session_id="s1") is None


def test_in_app_chat_distinguishes_bot_chat_telegram_and_cron_runs(monkeypatch):
    import types

    spec = importlib.util.spec_from_file_location("hermes_hq_push_in_app_t", HERE / "__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)

    state = {"key": "", "env": {}}
    fake_sc = types.ModuleType("gateway.session_context")
    fake_sc.bound_session_key = lambda: state["key"]
    fake_sc.get_session_env = lambda name, default="": state["env"].get(name, default)
    fake_gw = types.ModuleType("gateway")
    fake_gw.session_context = fake_sc
    monkeypatch.setitem(sys.modules, "gateway", fake_gw)
    monkeypatch.setitem(sys.modules, "gateway.session_context", fake_sc)
    monkeypatch.setattr(plugin, "_serves_app_sessions", lambda: False)
    monkeypatch.setattr(plugin.gateway_logins, "turn", lambda: None)

    # Local Bot Chat route succeeds even when gateway_logins.turn() returns None.
    state["key"] = "agent:otto:local:dm:20261208_100000_abcdef"
    state["env"] = {}
    assert plugin._in_app_chat() is True

    # Messaging-platform routes are always rejected even if _serves_app_sessions() were True.
    monkeypatch.setattr(plugin, "_serves_app_sessions", lambda: True)
    state["key"] = "agent:otto:telegram:dm:12345"
    assert plugin._in_app_chat() is False

    # Background cron runs are always rejected.
    state["key"] = "agent:otto:local:dm:20261208_100000_abcdef"
    state["env"] = {"HERMES_CRON_SESSION": "1"}
    assert plugin._in_app_chat() is False

    # Desktop session source without a gateway route key succeeds.
    monkeypatch.setattr(plugin, "_serves_app_sessions", lambda: False)
    state["key"] = ""
    state["env"] = {"HERMES_SESSION_SOURCE": "desktop"}
    assert plugin._in_app_chat() is True


def test_in_app_chat_allows_only_pure_inbox_cron_runs(monkeypatch, tmp_path):
    import contextvars
    import types

    spec = importlib.util.spec_from_file_location("hermes_hq_push_inbox_cron_t", HERE / "__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)

    state = {"key": "", "env": {}, "jobs": {}, "targets": {}, "skipped": {}}
    run_key_var = contextvars.ContextVar("mcp_cost_run_key", default="")

    fake_sc = types.ModuleType("gateway.session_context")
    fake_sc.bound_session_key = lambda: state["key"]
    fake_sc.get_session_env = lambda name, default="": state["env"].get(name, default)
    fake_gw = types.ModuleType("gateway")
    fake_gw.session_context = fake_sc

    fake_policy = types.ModuleType("tools.mcp.policy")
    fake_policy._run_key = run_key_var
    fake_mcp = types.ModuleType("tools.mcp")
    fake_mcp.policy = fake_policy
    fake_tools = types.ModuleType("tools")
    fake_tools.mcp = fake_mcp

    fake_jobs = types.ModuleType("cron.jobs")
    fake_jobs.get_job = lambda jid: state["jobs"].get(jid)

    def fake_resolve(job, *, for_failure=False, skipped=None):
        jid = job["id"]
        if skipped is not None:
            skipped.extend(state["skipped"].get(jid, []))
        return list(state["targets"].get(jid, []))

    fake_delivery = types.ModuleType("cron.scheduler_delivery")
    fake_delivery._resolve_delivery_targets = fake_resolve
    fake_cron = types.ModuleType("cron")
    fake_cron.jobs = fake_jobs
    fake_cron.scheduler_delivery = fake_delivery

    for mod_name, mod in (
        ("gateway", fake_gw),
        ("gateway.session_context", fake_sc),
        ("tools", fake_tools),
        ("tools.mcp", fake_mcp),
        ("tools.mcp.policy", fake_policy),
        ("cron", fake_cron),
        ("cron.jobs", fake_jobs),
        ("cron.scheduler_delivery", fake_delivery),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod)
    monkeypatch.setattr(plugin, "_serves_app_sessions", lambda: False)
    monkeypatch.setattr(plugin.gateway_logins, "turn", lambda: None)

    # 1. Pure deliver="inbox" cron run -> allowed, and ask_to_act handler returns waiting card.
    state["jobs"]["job-inbox"] = {"id": "job-inbox", "deliver": "inbox"}
    state["targets"]["job-inbox"] = [{"platform": "inbox", "chat_id": "", "thread_id": None}]
    state["env"] = {"HERMES_CRON_SESSION": "1", "HERMES_CRON_AUTO_DELIVER_PLATFORM": "inbox"}
    tok = run_key_var.set("cron:job-inbox:exec-1")
    try:
        assert plugin._in_app_chat() is True
        ctx = Ctx()
        plugin.asks.register_tool(ctx, lambda: tmp_path, plugin._in_app_chat)
        res = json.loads(ctx.tools["ask_to_act"]["handler"]({
            "question": "Tea or coffee?",
            "then": "I will log your choice.",
            "choices": ["Tea", "Coffee"],
        }))
        assert res["ask"] == "waiting" and res["id"].startswith("a-")
    finally:
        run_key_var.reset(tok)

    # 2. Multi-target deliver="inbox,telegram:123" cron run -> blocked even though targets[0] is inbox.
    state["jobs"]["job-multi"] = {"id": "job-multi", "deliver": "inbox,telegram:123"}
    state["targets"]["job-multi"] = [
        {"platform": "inbox", "chat_id": "", "thread_id": None},
        {"platform": "telegram", "chat_id": "123", "thread_id": None},
    ]
    state["env"] = {"HERMES_CRON_SESSION": "1", "HERMES_CRON_AUTO_DELIVER_PLATFORM": "inbox"}
    tok = run_key_var.set("cron:job-multi:exec-2")
    try:
        assert plugin._in_app_chat() is False
        ctx = Ctx()
        plugin.asks.register_tool(ctx, lambda: tmp_path, plugin._in_app_chat)
        res = json.loads(ctx.tools["ask_to_act"]["handler"]({
            "question": "Tea or coffee?",
            "then": "I will log your choice.",
            "choices": ["Tea", "Coffee"],
        }))
        assert res["status"] == "failed"
    finally:
        run_key_var.reset(tok)

    # 3. Inbox + skipped secondary target (e.g. unloaded platform) -> fails closed.
    state["jobs"]["job-skipped"] = {"id": "job-skipped", "deliver": "inbox,slack:C1"}
    state["targets"]["job-skipped"] = [{"platform": "inbox", "chat_id": "", "thread_id": None}]
    state["skipped"]["job-skipped"] = ["slack plugin not loaded"]
    tok = run_key_var.set("cron:job-skipped:exec-3")
    try:
        assert plugin._in_app_chat() is False
    finally:
        run_key_var.reset(tok)

    # 4. Normal non-inbox cron run -> blocked.
    state["env"] = {"HERMES_CRON_SESSION": "1", "HERMES_CRON_AUTO_DELIVER_PLATFORM": "telegram"}
    tok = run_key_var.set("cron:job-inbox:exec-4")
    try:
        assert plugin._in_app_chat() is False
    finally:
        run_key_var.reset(tok)

    # 5. Colon inside job_id still resolves cleanly; missing run_key or unknown job fails closed.
    state["jobs"]["daily:poll"] = {"id": "daily:poll", "deliver": "inbox"}
    state["targets"]["daily:poll"] = [{"platform": "inbox", "chat_id": "", "thread_id": None}]
    state["env"] = {"HERMES_CRON_SESSION": "1", "HERMES_CRON_AUTO_DELIVER_PLATFORM": "inbox"}
    tok = run_key_var.set("cron:daily:poll:exec-5")
    try:
        assert plugin._in_app_chat() is True
    finally:
        run_key_var.reset(tok)

    assert plugin._in_app_chat() is False
    tok = run_key_var.set("cron:missing-job:exec-6")
    try:
        assert plugin._in_app_chat() is False
    finally:
        run_key_var.reset(tok)
