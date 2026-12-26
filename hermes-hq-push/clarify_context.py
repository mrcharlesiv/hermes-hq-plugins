"""Optional ``context`` on clarify, through the public plugin API only.

``register`` re-registers Hermes's own ``clarify`` with ``PluginContext.register_tool(override=True)`` — the schema
Hermes serves, plus one optional string, ``context``. The operator must allow it
(``plugins.entries.hermes-hq-push.allow_tool_override: true``); without that Hermes refuses the override, this logs
once, and clarify stays exactly as Hermes ships it (show_first.py then points bots to a plain message).

Hermes dispatches clarify inline (``agent/inline_tool_executors.py``): it calls ``tools.clarify_tool.clarify_tool`` with
``questions`` and its own callback and ignores every other argument, so ``context`` is carried, not acted on, by core.
The handler below does the same for a call that reaches the registry. Nothing here touches Hermes's internals, and
no message is added to the transcript: the person's app reads ``context`` from the call (show_first.py counts it as
shown; gateway_logins.py sends it with the card). See README, "Context on clarify".
"""
from __future__ import annotations

from copy import deepcopy
import logging

log = logging.getLogger("hermes-hq-push")
_warned = False

HINT = (
    " Optional `context`: your explanation for the person (what you found, the options and your recommendation), "
    "shown above the question card in the Hermes HQ app. After using tools earlier in this turn, put it here: the "
    "person never sees your thinking/reasoning. Keep the questions themselves short."
)
CONTEXT_SCHEMA = {
    "type": "string",
    "description": "Short plain-text explanation for the person, shown above the card (Hermes HQ app). Optional.",
}


def _handler(args, **kwargs):
    from tools.clarify_tool import clarify_tool
    return clarify_tool((args or {}).get("questions"), callback=kwargs.get("callback"))


def schema_with_context(core: dict) -> dict:
    """Hermes's clarify schema (never mutated) plus the optional ``context`` string."""
    schema = deepcopy(core)
    schema["description"] = str(schema.get("description") or "") + HINT
    params = schema.setdefault("parameters", {"type": "object", "properties": {}})
    params.setdefault("properties", {})["context"] = dict(CONTEXT_SCHEMA)
    return schema


def register(ctx, show_first) -> bool:
    """True when clarify now offers ``context``; ``show_first`` is told either way."""
    global _warned
    offered = False
    try:
        from tools.registry import registry
        import tools.clarify_tool  # noqa: F401  plugins can load before Hermes registers its own tools
        entry = registry.get_entry("clarify")
        if entry is None or not isinstance(entry.schema, dict):
            raise LookupError("Hermes's clarify tool is not registered")
        handle = ctx.register_tool(
            name="clarify", toolset=entry.toolset, schema=schema_with_context(entry.schema), handler=_handler,
            check_fn=entry.check_fn, is_async=entry.is_async, description=entry.description, emoji=entry.emoji,
            override=True)
        offered = handle is not None
    except Exception as exc:   # no operator consent (PluginToolOverrideError), or an older Hermes: keep clarify as is
        if not _warned:
            _warned = True
            log.warning("hermes-hq-push: clarify keeps Hermes's own schema (no `context` argument): %s. To add it, "
                        "set plugins.entries.hermes-hq-push.allow_tool_override: true in config.yaml.", exc)
    show_first.set_context_arg(offered)
    return offered
