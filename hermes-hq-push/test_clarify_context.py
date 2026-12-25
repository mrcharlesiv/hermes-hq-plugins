"""clarify ``context`` (0.9.109): an optional string added to Hermes's clarify through the public plugin API only, with
the operator's consent; the show-first guard, its two refusals and the card sent to the app. Run from the plugin folder:
``python -m pytest -q test_clarify_context.py``."""
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


show_first = _load("show_first_ctx_under_test", "show_first.py")
clarify_context = _load("clarify_context_under_test", "clarify_context.py")

CORE = {"name": "clarify", "description": "Ask the user.", "parameters": {
    "type": "object", "properties": {"questions": {"type": "array"}}, "required": ["questions"]}}
_CANCELLED = json.dumps({"questions": [], "responses": [{"qid": "q0", "status": "unanswered"}],
                         "outcome": "cancelled"})
CONTEXT = "Found two runners: A is shared and free, B is dedicated and faster. I recommend B."


def _ask(**extra):
    return {"questions": [{"question": "A or B?", "choices": ["A", "B"]}], **extra}


@pytest.fixture(autouse=True)
def _clean():
    show_first._turns.clear()
    show_first.set_context_arg(False)
    clarify_context._warned = False
    yield
    show_first._turns.clear()
    show_first.set_context_arg(False)


# --- registration: public API only, gated on consent

class Ctx:
    def __init__(self, allowed):
        self.allowed, self.calls = allowed, []

    def register_tool(self, **kwargs):
        if kwargs.get("override") and not self.allowed:
            raise PermissionError("Plugin 'hermes-hq-push' cannot override built-in tool 'clarify'. Set "
                                  "plugins.entries.hermes-hq-push.allow_tool_override: true")
        self.calls.append(kwargs)
        return object()


@pytest.fixture
def core_registry(monkeypatch):
    import sys
    import types
    entry = SimpleNamespace(schema=CORE, toolset="clarify", check_fn=lambda: True, is_async=False,
                            description="Ask the user.", emoji="?")
    registry = SimpleNamespace(get_entry=lambda name, **kw: entry if name == "clarify" else None)
    module = types.ModuleType("tools.registry")
    module.registry = registry
    monkeypatch.setitem(sys.modules, "tools.registry", module)
    monkeypatch.setitem(sys.modules, "tools.clarify_tool", types.ModuleType("tools.clarify_tool"))
    return entry


def test_the_override_adds_only_an_optional_context_string(core_registry):
    ctx = Ctx(allowed=True)
    assert clarify_context.register(ctx, show_first) is True
    (call,) = ctx.calls
    assert call["name"] == "clarify" and call["override"] is True and call["toolset"] == "clarify"
    params = call["schema"]["parameters"]
    assert params["properties"]["context"]["type"] == "string"
    assert params["properties"]["questions"] == CORE["parameters"]["properties"]["questions"]
    assert params["required"] == ["questions"], "context stays optional"
    assert "context" not in CORE["parameters"]["properties"], "core's own schema is never mutated"
    assert call["schema"]["description"].startswith("Ask the user.") and "`context`" in call["schema"]["description"]
    assert call["check_fn"] is core_registry.check_fn
    assert show_first._context_arg is True


def test_context_is_offered_when_the_plugin_loads_before_hermes_own_tools(tmp_path):
    """A fresh process with Hermes's real registry, where nothing has imported clarify yet."""
    script = tmp_path / "early.py"
    script.write_text(
        "import importlib.util, sys\n"
        "from types import SimpleNamespace\n"
        "agent, plugin = sys.argv[1:]\n"
        "sys.path[:0] = [agent, plugin]\n"
        "from tools.registry import registry\n"
        "assert registry.get_entry('clarify') is None, 'clarify is already registered: this test proves nothing'\n"
        "import clarify_context, show_first\n"
        "calls = []\n"
        "ctx = SimpleNamespace(register_tool=lambda **kw: calls.append(kw) or object())\n"
        "assert clarify_context.register(ctx, show_first) is True\n"
        "assert 'context' in calls[0]['schema']['parameters']['properties']\n"
        "assert show_first._context_arg is True\n", encoding="utf-8")
    agent = os.environ.get("HERMES_AGENT", os.path.expanduser("~/.hermes/hermes-agent"))
    done = subprocess.run([sys.executable, str(script), agent, str(Path(__file__).parent)],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr


def test_without_consent_clarify_is_left_alone_and_it_is_logged_once(core_registry, caplog):
    ctx = Ctx(allowed=False)
    with caplog.at_level("WARNING", logger="hermes-hq-push"):
        assert clarify_context.register(ctx, show_first) is False
        assert clarify_context.register(ctx, show_first) is False
    assert ctx.calls == [] and show_first._context_arg is False
    warnings = [r for r in caplog.records if "allow_tool_override" in r.getMessage()]
    assert len(warnings) == 1


def test_the_handler_runs_core_clarify_and_ignores_context(monkeypatch):
    import sys
    import types
    seen = {}
    module = types.ModuleType("tools.clarify_tool")
    module.clarify_tool = lambda questions, callback=None: seen.update(q=questions, cb=callback) or "ok"
    monkeypatch.setitem(sys.modules, "tools.clarify_tool", module)
    assert clarify_context._handler({"questions": [1], "context": "x"}, callback="CB") == "ok"
    assert seen == {"q": [1], "cb": "CB"}


# --- the guard: context counts as shown; skip / explain-first still win

def test_context_in_the_call_counts_as_shown_when_offered():
    show_first.set_context_arg(True)
    show_first.note_turn("s", user_message="[IMPORTANT: Background process p completed]", conversation_history=[])
    show_first.check("terminal", {"command": "ls"}, "s")
    assert show_first.check("clarify", _ask(context=CONTEXT), "s") is None
    assert show_first.take_clarify_context("s") == CONTEXT
    assert show_first.take_clarify_context("s") == "", "handed over once"


def test_a_blank_context_does_not_count():
    show_first.set_context_arg(True)
    show_first.note_turn("s")
    verdict = show_first.check("clarify", _ask(context="   "), "s")
    assert verdict and verdict["action"] == "block"


def test_a_context_nobody_offered_does_not_count():
    show_first.note_turn("s")
    verdict = show_first.check("clarify", _ask(context=CONTEXT), "s")
    assert verdict and verdict["action"] == "block" and show_first.take_clarify_context("s") == ""


def test_context_on_the_second_try_gets_the_card_through():
    show_first.set_context_arg(True)
    show_first.note_turn("s", user_message="Have a look at this", conversation_history=[])
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    assert show_first.check("clarify", _ask(context=CONTEXT), "s") is None
    assert show_first.take_clarify_context("s") == CONTEXT


def test_context_does_not_reopen_a_turn_after_skip_or_explain():
    show_first.set_context_arg(True)
    show_first.note_turn("s")
    show_first.note_clarify_result("s", _CANCELLED)
    verdict = show_first.check("clarify", _ask(context=CONTEXT), "s")
    assert verdict and verdict["action"] == "block" and verdict["message"].startswith("Do not open a clarify card")


def test_context_satisfies_explain_first_on_a_later_turn():
    show_first.set_context_arg(True)
    show_first._turns["s"] = show_first._new_state(needs_explanation=True)
    assert show_first.check("clarify", _ask(context=CONTEXT), "s") is None


# --- #844: each refusal names its rule and the fix

NO_TEXT = "No visible text in this turn yet"
TOOLS = "You ran tools after your last explanation"


def _no_text_turn():
    show_first.note_turn("s", user_message="[IMPORTANT: Background process p completed]", conversation_history=[
        {"role": "assistant", "content": "Earlier I explained both options and recommend the first one."}])
    show_first.check("terminal", {"command": "ls"}, "s")


def _tools_after_text_turn():
    show_first.note_turn("s", user_message="Pick a runner", conversation_history=[])
    show_first.note_text("s", "Option A keeps the shared queue with zero setup; Option B starts a dedicated worker.")
    show_first.check("terminal", {"command": "ls"}, "s")


def test_no_text_this_turn_refusal_says_so_and_points_to_context():
    show_first.set_context_arg(True)
    _no_text_turn()
    message = show_first.check("clarify", _ask(), "s")["message"]
    assert message.startswith("Context not shown yet. " + NO_TEXT)
    assert "earlier turn doesn't count" in message and "notification" in message
    assert "clarify's `context` argument" in message and "call clarify again" in message
    assert TOOLS not in message


def test_tools_since_explanation_refusal_says_so_and_points_to_context():
    show_first.set_context_arg(True)
    _tools_after_text_turn()
    message = show_first.check("clarify", _ask(), "s")["message"]
    assert message.startswith("Context not shown yet. " + TOOLS)
    assert "`context`" in message and "call clarify again" in message
    assert NO_TEXT not in message


def test_without_the_context_argument_both_refusals_ask_for_a_plain_message():
    _no_text_turn()
    no_text = show_first.check("clarify", _ask(), "s")["message"]
    show_first._turns.clear()
    _tools_after_text_turn()
    tools = show_first.check("clarify", _ask(), "s")["message"]
    assert no_text.startswith("Context not shown yet. " + NO_TEXT) and tools.startswith("Context not shown yet. " + TOOLS)
    for message in (no_text, tools):
        assert "`context`" not in message and "plain-text message in chat first" in message


def test_the_other_blocks_are_unchanged():
    show_first.set_context_arg(True)
    show_first.note_turn("s")
    show_first.note_clarify_result("s", _CANCELLED)
    assert show_first.check("clarify", _ask(), "s")["message"].startswith("Do not open a clarify card in this turn.")
    show_first._turns["t"] = show_first._new_state(needs_explanation=True)
    assert show_first.check("clarify", _ask(), "t")["message"].startswith("Explanation needed first.")
