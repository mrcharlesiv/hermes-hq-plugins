"""Clarify context: real core staging/inline callback, no network or user state."""
import importlib.util
import inspect
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, os.environ.get("HERMES_AGENT_SOURCE", str(Path.home() / ".hermes/hermes-agent")))
from agent.transports.types import NormalizedResponse, build_tool_call
from agent import turn_tool_round
from agent.inline_tool_executors import INLINE_TOOL_EXECUTORS, InlineToolContext
from tools.registry import registry
import tools.clarify_tool as core


def load(name):
    spec = importlib.util.spec_from_file_location(name + "_965", Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


context = load("clarify_context")
guard = load("show_first")
ASK = {"questions": [{"question": "Which?", "choices": ["A", "B"]}]}
TEXT = '  **Findings**\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\nMEDIA:/tmp/chart.png\nMEDIA:"/tmp/two words.pdf"\n![remote](https://example.com/image.jpg)\n'


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    guard._turns.clear()
    monkeypatch.setattr(context, "_enabled", lambda: True)
    yield
    guard._turns.clear()


def response(text=TEXT, old=None):
    args = dict(ASK)
    if text is not None:
        args["context"] = text
    return NormalizedResponse(old, [build_tool_call("c1", "clarify", args)], "tool_calls", reasoning="PRIVATE REASONING")


def agent(events):
    return NS(quiet_mode=True, verbose_logging=False, log_prefix="", session_id="s", valid_tool_names={"clarify"},
              _build_assistant_message=lambda m, reason: {"role": "assistant", "content": m.content,
                  "tool_calls": [{"id": c.id, "function": {"name": c.name, "arguments": c.arguments}} for c in m.tool_calls]},
              _cap_delegate_task_calls=lambda calls: calls, _deduplicate_tool_calls=lambda calls: calls,
              _uniquify_tool_call_ids=lambda *a, **k: None,
              _has_content_after_think_block=lambda t: bool(t), _has_stream_consumers=lambda: False,
              _should_emit_quiet_tool_messages=lambda: False,
              _interim_assistant_visible_text=lambda row: row.get("content") or "",
              stream_delta_callback=None, clarify_callback=lambda qs: events.append(("card", qs)) or
                  {"outcome": "submitted", "answers": {"q0": "A"}})


def stage(message, events=None):
    return context._stage(turn_tool_round.stage_tool_call_message, agent(events or []),
                          assistant_message=message, finish_reason="tool_calls", messages=[])


@pytest.mark.parametrize("text", [TEXT, "A", "MEDIA:/tmp/chart.png"])
def test_context_becomes_normal_assistant_content_and_guard_passes(text):
    row, duplicate = stage(response(text))
    assert row["role"] == "assistant" and row["content"] == text
    assert "PRIVATE REASONING" not in row["content"]
    assert not duplicate
    guard.check("terminal", {}, "s")
    assert guard.check("clarify", {**ASK, "context": text}, "s") is None


@pytest.mark.parametrize("text", [None, "", " \n\t "])
def test_blank_context_leaves_content_and_old_guard_unchanged(text):
    message = response(text)
    row, _ = stage(message)
    assert row["content"] is None
    verdict = guard.check("clarify", {**ASK, "context": text}, "s")
    assert verdict["action"] == "block" and "Context not shown yet" in verdict["message"]


def test_real_core_persists_and_emits_before_inline_card(monkeypatch):
    events = []
    a = agent(events)
    message = response()
    original = turn_tool_round.stage_tool_call_message
    monkeypatch.setattr(turn_tool_round, "stage_tool_call_message", lambda agent, **kw: context._stage(original, agent, **kw))
    monkeypatch.setattr(turn_tool_round, "validate_tool_calls", lambda *a, **kw: NS(action="fallthrough", mixed_invalid_batch=False))
    from agent import prepared_compaction
    monkeypatch.setattr(prepared_compaction, "maybe_prepare", lambda *a, **kw: None)
    a._flush_messages_to_session_db = lambda messages, history: events.append(("persist", messages[-1]["content"])) or True
    a._emit_interim_assistant_message = lambda row: events.append(("message.interim", row["content"]))

    class Done(Exception):
        pass

    def execute(message, messages, task_id, count):
        args = json.loads(message.tool_calls[0].arguments)
        assert guard.check("clarify", args, "s") is None
        result = INLINE_TOOL_EXECUTORS["clarify"](a, args, InlineToolContext("s", "c1"))
        assert json.loads(result)["responses"][0]["user_response"] == "A"
        raise Done

    a._execute_tool_calls = execute
    newer = {}
    if "turn_compaction_guard" in inspect.signature(turn_tool_round.run_tool_round).parameters:
        newer["turn_compaction_guard"] = NS(paused=True, observe_tool_rows=lambda rows: None)
    with pytest.raises(Done):
        turn_tool_round.run_tool_round(a, assistant_message=message, finish_reason="tool_calls", messages=[],
            conversation_history=[], api_call_count=1, effective_task_id="s", user_message="help", system_message={},
            active_system_prompt="", compression_attempts=0, max_compression_attempts=1, final_response="",
            failed=False, _turn_exit_reason="", truncated_tool_call_retries=0, current_turn_user_idx=0, **newer)
    assert [kind for kind, _ in events] == ["persist", "message.interim", "card"]
    assert events[0][1] == events[1][1] == TEXT


def test_a_first_miss_accepts_explicit_context_but_no_context_second_miss_blocks():
    assert guard.check("clarify", ASK, "s")["action"] == "block"
    assert guard.check("clarify", {**ASK, "context": TEXT}, "s") is None
    guard.note_turn("other")
    assert guard.check("clarify", ASK, "other")["action"] == "block"
    assert "Still no visible context" in guard.check("clarify", ASK, "other")["message"]
    assert guard.check("clarify", {**ASK, "context": TEXT}, "other") is None


@pytest.mark.parametrize("blocked_by", ["skip", "explain"])
def test_context_never_overrides_explanation_only_turn(blocked_by):
    if blocked_by == "skip":
        guard.note_clarify_result("s", {"outcome": "cancelled"})
    elif blocked_by == "explain":
        guard.note_turn("s", "Explain both options")
    else:
        guard.check("clarify", ASK, "s")
        guard.check("clarify", ASK, "s")
    assert guard.check("clarify", {**ASK, "context": TEXT}, "s")["action"] == "block"


def test_media_context_clears_unseen_picture(tmp_path):
    path = tmp_path / "mock.png"
    path.write_bytes(b"png")
    guard.check("vision_analyze", {"image_url": str(path)}, "s")
    assert guard.check("clarify", {**ASK, "context": f"MEDIA:{path}"}, "s") is None


def test_context_not_repeated_in_gateway_card():
    guard.note_text("s", "A previous visible explanation, long enough to count as context.")
    assert guard.check("clarify", {**ASK, "context": TEXT}, "s") is None
    assert guard.take_gateway_context("s") == ""


def test_existing_content_and_multiple_calls_preserve_order_without_duplication():
    message = response("First context", "Already visible")
    message.tool_calls += [build_tool_call("c2", "clarify", {**ASK, "context": "Second context"})]
    row, _ = stage(message)
    assert row["content"] == "Already visible\n\nFirst context\n\nSecond context"
    row2, _ = stage(message)
    assert row2["content"] == row["content"]


def test_codex_commentary_keeps_context_visible():
    message = response()
    a = agent([])
    a._build_assistant_message = lambda m, r: {"role": "assistant", "content": m.content,
        "codex_message_items": [{"type": "message", "phase": "commentary", "content": [{"type": "output_text", "text": "Earlier"}]}]}
    a._extract_codex_interim_visible_parts = lambda row: [
        part["text"] for item in row.get("codex_message_items", []) if item.get("phase") == "commentary"
        for part in item["content"] if part.get("type") == "output_text"]
    row, _ = context._stage(turn_tool_round.stage_tool_call_message, a, assistant_message=message,
                             finish_reason="tool_calls", messages=[])
    assert row["codex_message_items"][-1]["content"][0]["text"] == TEXT
    assert row["content"] == "Earlier\n\n" + TEXT
    assert "\n\n".join(a._extract_codex_interim_visible_parts(row)) == row["content"]


def test_disabled_profile_does_not_transform_response(monkeypatch):
    monkeypatch.setattr(context, "_enabled", lambda: False)
    row, _ = stage(response())
    assert row["content"] is None


def test_schema_registration_preserves_callback_validation_and_requires_consent(monkeypatch):
    captured = {}
    entry = NS(handler=None)
    class Ctx:
        def register_tool(self, **kw):
            captured.update(kw)
            entry.handler = kw["handler"]
            return object()
    monkeypatch.setattr(registry, "get_entry", lambda *a, **k: entry)
    monkeypatch.setattr(context, "_install_stage", lambda: None)
    assert context.register(Ctx())
    schema = captured["schema"]
    assert captured["override"] is True
    assert schema["parameters"]["required"] == ["questions"]
    assert schema["parameters"]["properties"]["context"]["type"] == "string"
    assert "used tools earlier" in schema["description"] and "thinking/reasoning" in schema["description"]
    assert "context" not in core.CLARIFY_SCHEMA["parameters"]["properties"]
    assert entry.self_checked_args == frozenset({"questions"})
    events = []
    result = captured["handler"](ASK, callback=agent(events).clarify_callback)
    assert json.loads(result)["outcome"] == "submitted" and events[0][0] == "card"
    assert "error" in json.loads(captured["handler"]({}, callback=agent(events).clarify_callback))
    assert "error" in json.loads(captured["handler"]({**ASK, "context": TEXT}, callback=agent(events).clarify_callback))


def test_real_plugin_context_registration_and_unload(monkeypatch):
    from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest
    real = load("clarify_context")
    monkeypatch.setattr(real, "_install_stage", lambda: None)
    manager = PluginManager(scope_key=registry.current_scope_key())
    ctx = PluginContext(PluginManifest(name="hq_context_test", key="hq_context_test"), manager)
    monkeypatch.setattr(ctx, "_tool_override_allowed", lambda name: True)
    previous = registry.get_entry("clarify")
    try:
        assert real.register(ctx)
        entry = registry.get_entry("clarify")
        assert entry is not previous and real._enabled()
        assert entry.self_checked_args == frozenset({"questions"})
    finally:
        for registration in list(reversed(manager._registration_order)):
            registration.dispose()
    assert registry.get_entry("clarify") is previous
    assert not real._enabled()


def test_gateway_forward_keeps_context_out_of_question_and_preserves_media(monkeypatch, tmp_path):
    gateway = load("gateway_logins")
    from tools import clarify_gateway
    captured = []
    monkeypatch.setattr(gateway, "_serving", lambda: False)
    monkeypatch.setattr(gateway, "_viewer_via", lambda *a: (False, ""))
    monkeypatch.setattr(gateway, "_take_note", lambda key: ({"session_id": "s", "home": str(tmp_path)}, {"clarify"}))
    monkeypatch.setattr(clarify_gateway, "get_pending", lambda qid: NS(multi_select=False))
    monkeypatch.setattr(gateway.threading, "Thread", lambda **kw: NS(start=lambda: captured.append(kw["args"])))
    guard.check("clarify", {**ASK, "context": TEXT}, "s")
    gateway.set_context_reader(guard.take_gateway_context, guard.take_gateway_message)
    assert gateway._forward_clarify(NS(_unanswerable_clarify=lambda chat: True), tmp_path, "s", "Which?",
                                    ["A", "B"], "c1", "agent:main:local:dm:s")
    assert captured[0][2]["context"] == TEXT
    assert captured[0][2]["question"] == "Which?"
    assert guard.take_gateway_message("s") == ""


@pytest.mark.parametrize("text, delivered", [(TEXT, True), (TEXT, False), ("", True), (" \n", True)])
def test_gateway_copy_emits_normal_message_before_card(monkeypatch, tmp_path, text, delivered):
    gateway = load("gateway_logins")
    import types
    package = types.ModuleType("tui_gateway")
    events = []
    def emit(kind, sid, payload):
        events.append((kind, payload))
        return delivered
    def send(kind, sid, payload, **kw):
        events.append((kind, payload))
        return {"answers": {"c1": "A"}, "outcome": "submitted"}
    package.server = NS(_emit=emit)
    package.server_requests = NS(send=send)
    monkeypatch.setitem(sys.modules, "tui_gateway", package)
    monkeypatch.setattr(gateway, "_wait_for_chat", lambda *a: "rt-s")
    result = gateway.show_clarify({"session_id": "s", "home": str(tmp_path), "timeout": 10,
        "params": {"clarify_id": "c1", "question": "Which?", "choices": ["A", "B"], "context": text}})
    if text.strip():
        assert events[0] == ("message.interim", {"text": text, "already_streamed": False})
        assert [e[0] for e in events] == (["message.interim", "clarify"] if delivered else ["message.interim"])
    else:
        assert [e[0] for e in events] == ["clarify"]
    assert result["outcome"] == ("undelivered" if text.strip() and not delivered else "submitted")


def test_changed_core_staging_api_keeps_original_tool(monkeypatch):
    monkeypatch.setattr(turn_tool_round, "stage_tool_call_message", lambda unexpected: None)
    calls = []
    assert context.register(NS(register_tool=lambda **kw: calls.append(kw))) is False
    assert calls == []


def test_denied_override_warns_once_and_leaves_stage_alone(monkeypatch, caplog):
    class Denied:
        def register_tool(self, **kwargs):
            raise PermissionError("operator opt-in needed")
    monkeypatch.setattr(context, "_warned", False)
    before = turn_tool_round.stage_tool_call_message
    assert context.register(Denied()) is False
    assert context.register(Denied()) is False
    assert turn_tool_round.stage_tool_call_message is before
    assert caplog.text.count("clarify context unavailable") == 1


@pytest.mark.parametrize("offered", [True, False])
def test_a_refusal_says_which_rule_held_the_card(offered):
    guard.set_context_arg(offered)
    try:
        guard.note_turn("n", user_message="[IMPORTANT: Background process p completed]", conversation_history=[])
        guard.check("terminal", {}, "n")
        no_text = guard.check("clarify", ASK, "n")["message"]
        guard.note_turn("t", user_message="Pick a runner", conversation_history=[])
        guard.note_text("t", "Option A keeps the shared queue; option B starts a dedicated worker.")
        guard.check("terminal", {}, "t")
        tools = guard.check("clarify", ASK, "t")["message"]
    finally:
        guard.set_context_arg(False)
    assert no_text.startswith("Context not shown yet. No visible text in this turn yet")
    assert tools.startswith("Context not shown yet. You ran tools after your last explanation")
    for message in (no_text, tools):
        assert ("`context`" in message) is offered

# Upstream guard/registration contracts, exercised through the transcript adapter.
import subprocess
from copy import deepcopy
show_first = guard
clarify_context = context
CORE = deepcopy(core.CLARIFY_SCHEMA)
CONTEXT = "Found two runners: A is shared and free, B is dedicated and faster. I recommend B."
_CANCELLED = json.dumps({"outcome": "cancelled"})
NO_TEXT = "No visible text in this turn yet"
TOOLS = "You ran tools after your last explanation"

class Ctx:
    def __init__(self, allowed):
        self.allowed, self.calls = allowed, []

    def register_tool(self, **kwargs):
        if kwargs.get("override") and not self.allowed:
            raise PermissionError("allow_tool_override is required")
        self.calls.append(kwargs)
        return object()


@pytest.fixture
def core_registry(monkeypatch):
    monkeypatch.setattr(context, "_install_stage", lambda: None)
    return NS(check_fn=core.check_clarify_requirements)


def _register(ctx):
    offered = clarify_context.register(ctx)
    show_first.set_context_arg(offered)
    return offered


@pytest.fixture(autouse=True)
def _upstream_clean(monkeypatch):
    show_first.set_context_arg(False)
    monkeypatch.setattr(context, "_warned", False)
    yield
    show_first.set_context_arg(False)


def _ask(**extra):
    return {"questions": [{"question": "A or B?", "choices": ["A", "B"]}], **extra}


def test_the_override_adds_only_an_optional_context_string(core_registry):
    ctx = Ctx(allowed=True)
    assert _register(ctx) is True
    (call,) = ctx.calls
    assert call["name"] == "clarify" and call["override"] is True and call["toolset"] == "clarify"
    params = call["schema"]["parameters"]
    assert params["properties"]["context"]["type"] == "string"
    assert params["properties"]["questions"] == CORE["parameters"]["properties"]["questions"]
    assert params["required"] == ["questions"], "context stays optional"
    assert "context" not in CORE["parameters"]["properties"], "core's own schema is never mutated"
    assert call["schema"]["description"].startswith(CORE["description"]) and "context" in call["schema"]["description"]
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
        "offered = clarify_context.register(ctx)\n"
        "show_first.set_context_arg(offered)\n"
        "assert offered is True\n"
        "assert 'context' in calls[0]['schema']['parameters']['properties']\n"
        "assert show_first._context_arg is True\n", encoding="utf-8")
    agent = os.environ.get("HERMES_AGENT", os.path.expanduser("~/.hermes/hermes-agent"))
    done = subprocess.run([sys.executable, str(script), agent, str(Path(__file__).parent)],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr


def test_without_consent_clarify_is_left_alone_and_it_is_logged_once(core_registry, caplog):
    ctx = Ctx(allowed=False)
    with caplog.at_level("WARNING", logger="hermes-hq-push"):
        assert _register(ctx) is False
        assert _register(ctx) is False
    assert ctx.calls == [] and show_first._context_arg is False
    warnings = [r for r in caplog.records if "allow_tool_override" in r.getMessage()]
    assert len(warnings) == 1


def test_the_handler_runs_core_clarify_and_ignores_context(monkeypatch, core_registry):
    # Unlike upstream, a direct registry call must not pretend it delivered context.
    ctx = Ctx(allowed=True)
    assert _register(ctx)
    handler = ctx.calls[0]["handler"]
    events = []
    assert json.loads(handler(ASK, callback=agent(events).clarify_callback))["outcome"] == "submitted"
    events.clear()
    result = json.loads(handler({**ASK, "context": "x"}, callback=agent(events).clarify_callback))
    assert "error" in result and events == []



def test_context_in_the_call_counts_as_shown_when_offered():
    show_first.set_context_arg(True)
    show_first.note_turn("s", user_message="[IMPORTANT: Background process p completed]", conversation_history=[])
    show_first.check("terminal", {"command": "ls"}, "s")
    assert show_first.check("clarify", _ask(context=CONTEXT), "s") is None
    assert show_first.take_gateway_message("s") == CONTEXT
    assert show_first.take_gateway_message("s") == "", "handed over once"


def test_a_blank_context_does_not_count():
    show_first.set_context_arg(True)
    show_first.note_turn("s")
    verdict = show_first.check("clarify", _ask(context="   "), "s")
    assert verdict and verdict["action"] == "block"


def test_a_context_nobody_offered_does_not_count(monkeypatch):
    # Offering is gated by the real plugin hook, not a second schema flag in the guard.
    plugin = load("__init__")
    monkeypatch.setattr(plugin, "show_first", guard)
    monkeypatch.setattr(plugin, "clarify_context", context)
    monkeypatch.setattr(context, "_enabled", lambda: False)
    show_first.note_turn("s")
    verdict = plugin._show_first("clarify", _ask(context=CONTEXT), {"session_id": "s"})
    assert verdict and verdict["action"] == "block" and show_first.take_gateway_message("s") == ""



def test_context_on_the_second_try_gets_the_card_through():
    show_first.set_context_arg(True)
    show_first.note_turn("s", user_message="Have a look at this", conversation_history=[])
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    assert show_first.check("clarify", _ask(context=CONTEXT), "s") is None
    assert show_first.take_gateway_message("s") == CONTEXT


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
