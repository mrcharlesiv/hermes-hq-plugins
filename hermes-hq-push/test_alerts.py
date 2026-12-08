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
    text, _ = ctx.sections["hermes-hq-push.alerts"]
    assert "`notify_message`" in text and "`body`" in text and "`note`" in text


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
