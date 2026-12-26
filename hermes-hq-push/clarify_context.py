"""Clarify context through the ordinary assistant transcript, not notification.show.

Hermes 7c3dac90 dispatches clarify inline (ignoring a registry override's handler).
The opt-in override extends its schema; a small, profile-gated staging adapter
moves context onto the NEW, unpersisted assistant row. Core then persists and
publishes it before tool.start/clarify, using its normal media/unread/push paths.
No past messages or cached prompts are changed. post_message is deliberately not
used: for local chats it emits a sticky notice, not an assistant message.
"""
from __future__ import annotations

from copy import deepcopy
from functools import wraps
import json
import logging
import threading

log = logging.getLogger("hermes-hq-push")
_MARK = "_hq_clarify_context"
_lock = threading.Lock()
_warned = False
HINT = (
    "Optional context is posted as a normal assistant message immediately before the question card, "
    "with normal Markdown, MEDIA:/path attachments, remote images and file previews. "
    "If you used tools earlier in this turn, prefer putting your findings, options and recommendation "
    "in context: the person never sees your thinking/reasoning. Do not repeat it in your reply."
)


def context(args) -> str:
    value = args.get("context") if isinstance(args, dict) else None
    return value if isinstance(value, str) and value.strip() else ""


def _get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _contexts(message) -> list[str]:
    found = []
    for call in _get(message, "tool_calls", None) or []:
        function = _get(call, "function", {})
        if _get(function, "name") != "clarify":
            continue
        args = _get(function, "arguments", {})
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (TypeError, ValueError):
                continue
        text = context(args)
        if text and text not in found:
            found.append(text)
    return found


def _enabled() -> bool:
    from tools.registry import registry
    entry = registry.get_entry("clarify")
    return bool(entry and getattr(entry.handler, _MARK, False))


def _stage(original, agent, *, assistant_message, finish_reason, messages):
    texts = _contexts(assistant_message) if _enabled() else []
    if not texts:
        return original(agent, assistant_message=assistant_message, finish_reason=finish_reason, messages=messages)
    # Only the response currently being staged; it has not entered history/the DB.
    old = assistant_message.content
    if old is not None and not isinstance(old, str):
        raise TypeError("clarify context requires normalized assistant content")
    additions = [text for text in texts if not old or text not in old]
    assistant_message.content = "\n\n".join(([old] if old else []) + additions)
    row, duplicate = original(agent, assistant_message=assistant_message, finish_reason=finish_reason, messages=messages)
    # Codex commentary sidecars take precedence over content for interim delivery.
    # Add a normal commentary item, preserving native items and their signatures.
    # Keep content equal to the full visible commentary so history hydration does
    # not render context twice (commentary plus the canonical content fallback).
    if additions and row.get("codex_message_items"):
        extractor = getattr(agent, "_extract_codex_interim_visible_parts", None)
        earlier = extractor(row) if callable(extractor) else []
        extra = ([old] if old and old not in "\n\n".join(earlier) else []) + additions
        row["codex_message_items"] = list(row["codex_message_items"]) + [
            {"type": "message", "role": "assistant", "phase": "commentary",
             "content": [{"type": "output_text", "text": text}]}
            for text in extra
        ]
        if earlier:
            row["content"] = assistant_message.content = "\n\n".join(earlier + extra)
    return row, duplicate


def _install_stage() -> None:
    from agent import turn_tool_round
    with _lock:
        original = turn_tool_round.stage_tool_call_message
        if getattr(original, _MARK, False):
            return

        @wraps(original)
        def stage(agent, *, assistant_message, finish_reason, messages):
            return _stage(original, agent, assistant_message=assistant_message,
                          finish_reason=finish_reason, messages=messages)

        setattr(stage, _MARK, True)
        turn_tool_round.stage_tool_call_message = stage


def register(ctx) -> bool:
    """No opt-in/older Hermes: warn once and leave clarify and the guard unchanged."""
    global _warned
    try:
        # Import before registry access: plugins can load before Hermes registers its own tools.
        from tools.clarify_tool import CLARIFY_SCHEMA, check_clarify_requirements, clarify_tool
        from tools.registry import registry, tool_error
        schema = deepcopy(CLARIFY_SCHEMA)
        schema["description"] += " " + HINT
        schema["parameters"]["properties"]["context"] = {"type": "string", "description": HINT}

        def handle(args, **kwargs):
            # The normal agent route is inline. Do not pretend a direct registry
            # call showed context when it did not pass through assistant staging.
            if context(args):
                return tool_error("Call clarify with context directly in your assistant turn, not inside execute_code; "
                                  "its context must be delivered through the assistant transcript before the card.")
            callback = kwargs.get("callback")
            if callback is None:
                from tools.mcp.elicitation import current_form_asker
                callback = current_form_asker()
            return clarify_tool(args.get("questions"), callback=callback)

        setattr(handle, _MARK, True)
        # Import/check the adapter before changing registration. Registration itself
        # enforces the operator's allow_tool_override consent; never bypass it.
        from agent import turn_tool_round
        from inspect import signature
        if list(signature(turn_tool_round.stage_tool_call_message).parameters) != [
                "agent", "assistant_message", "finish_reason", "messages"]:
            raise RuntimeError("unsupported assistant staging API")
        registration = ctx.register_tool(name="clarify", toolset="clarify", schema=schema, handler=handle,
                                         check_fn=check_clarify_requirements, emoji="❓", override=True)
        if registration is None:
            return False
        # PluginContext does not expose self_checked_args; preserve core's
        # handler-owned questions validation on this scoped, lifecycle-owned entry.
        entry = registry.get_entry("clarify")
        if entry is not None and entry.handler is handle:
            entry.self_checked_args = frozenset({"questions"})
        _install_stage()
        return True
    except Exception:
        if not _warned:
            log.warning("hermes-hq-push: clarify context unavailable; existing behavior retained. "
                        "Enable plugins.entries.hermes-hq-push.allow_tool_override for context.", exc_info=True)
            _warned = True
        return False
