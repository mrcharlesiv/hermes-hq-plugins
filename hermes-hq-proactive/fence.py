"""Strict read-only tool fence for hermes-hq-proactive (0.6.0).

Pure logic (zero I/O, zero Hermes runtime imports) so every rule is fast, deterministic,
and exhaustively fuzz-testable.

Evaluation order (first match wins):
1. Per-turn tool-call and block budgets (prevents runaway tool loops).
2. Plugin's own tools (`proactive_task_deck` once per turn, `proactive_loop_resolve`,
   and opt-in `proactive_cli_read`). All other `proactive_*` tools are refused.
3. Hard-denied mutating / outward / shell / browser / memory tools (exact names).
4. Explicitly allowed read-only built-ins.
5. Composio family: discovery allowed, `COMPOSIO_MULTI_EXECUTE_TOOL` fails closed on
   empty/malformed `tools` or any non-read `tool_slug`; workbench/bash/connections blocked.
6. Native connectors (`connectors__<c>__<tool>`): require `read_like(tool)`.
7. Direct MCP servers (`mcp__<server>__<tool>` / `mcp_<server>_<tool>`): block shell,
   browser, desktop, or telephony servers; otherwise require `read_like(tool)`.
8. Default for any unrecognized tool: require `read_like(name)` (must contain at least
   one READ token and zero WRITE tokens — fail-closed by default).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

MAX_CALLS_DEFAULT = 10
MAX_META_CALLS_DEFAULT = 8
MAX_BLOCKED_DEFAULT = 3

# Read-only discovery/schema tools: allowed without spending the primary read-call budget
# (capped separately by `max_meta_calls` so tool discovery never starves real data reads).
META_DISCOVERY_TOOLS = frozenset({
    "tool_search",
    "tool_describe",
    "skills_list",
    "skill_view",
})


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str = ""
    budget_exceeded: bool = False
    is_meta: bool = False


@dataclass(frozen=True)
class FenceConfig:
    kind: str = "checkin"  # "checkin" | "radar" | "evening" | "nudge" ([proactivity-080] the 0.5 "brief" run is gone)
    cli_read: bool = False
    max_calls: int = MAX_CALLS_DEFAULT
    max_meta_calls: int = MAX_META_CALLS_DEFAULT
    max_blocked: int = MAX_BLOCKED_DEFAULT
    allow_deck: bool = True
    allow_resolve: bool = True
    allow_radar_alert: bool = False
    max_radar_alerts: int = 1
    deny_all: bool = False
    also_allowed: frozenset[str] = frozenset()
    not_allowed: frozenset[str] = frozenset()
    # Optional runtime lookup `(server, tool) -> Optional[bool]` from Hermes MCP readOnlyHint metadata.
    mcp_read_only_lookup: Optional[Callable[[str, str], Optional[bool]]] = None
    gbrain_enabled: bool = False


# Exact-name hard denies: shell, file mutation, messaging, cron mutation, browser control,
# memory writes (Hermes's memory tool has only add/patch/remove; memory is already in prompt),
# task/goal/kanban writes, and GET-fetchers that can trigger one-click links in email.
HARD_DENY_TOOLS = frozenset({
    "terminal",
    "execute_code",
    "process_manage",
    "write_file",
    "patch",
    "delegate_task",
    "message_agent",
    "send_message",
    "cronjob_manage",
    "schedule_cronjob",
    "manage_cronjob",
    "skill_manage",
    "memory",
    "browser_exec",
    "browser_cdp",
    "browser_dialog",
    "browser_vault",
    "browser_ask_user",
    "browser_click",
    "browser_type",
    "browser_navigate",
    "computer_use",
    "manage_connections",
    "clarify",
    "ask_to_act",
    "draft_message",
    "image_generate",
    "text_to_speech",
    "web_extract",
    "tasks_add",
    "tasks_update",
    "tasks_offer",
    "tasks_next_prep",
    "tasks_ideas",
    "goals_update",
    "goals_offer",
    "goals_next_review",
    "kanban_create",
    "kanban_complete",
    "kanban_comment",
    "honcho_conclude",
    "link_card_stage",
    "link_card_cleanup",
    "link_pay_token_fill",
    "desktop_preview",
    "drive_preview",
})

# Exact-name read-only built-ins (including deferred bridge discovery tools and device read tools).
HARD_ALLOW_TOOLS = frozenset({
    "read_file",
    "search_files",
    "session_search",
    "web_search",
    "vision_analyze",
    "skills_list",
    "skill_view",
    "kanban_show",
    "kanban_list",
    "tasks_list",
    "goals_list",
    "tool_search",
    "tool_describe",
    "honcho_search",
    "honcho_context",
})

COMPOSIO_DISCOVERY_ACTIONS = frozenset({
    "COMPOSIO_SEARCH_TOOLS",
    "COMPOSIO_GET_TOOL_SCHEMAS",
    "COMPOSIO_LIST_TOOLKITS",
    "COMPOSIO_CHECK_ACTIVE_CONNECTION",
})

COMPOSIO_BLOCKED_ACTIONS = frozenset({
    "COMPOSIO_REMOTE_WORKBENCH",
    "COMPOSIO_REMOTE_BASH_TOOL",
    "COMPOSIO_MANAGE_CONNECTIONS",
    "COMPOSIO_WAIT_FOR_CONNECTION",
    "COMPOSIO_INITIATE_CONNECTION",
})

# MCP servers that control screens, browsers, shells, or outbound phone/voice/messaging calls.
_BLOCKED_MCP_SERVER_RE = re.compile(
    r"(?:^|[_-])(cua|computer|desktop|browser|playwright|puppeteer|shell|terminal|exec|"
    r"filesystem[-_]?write|telephony|voicecall|dialer|phone|sms|imessage)(?:$|[_-])",
    re.I,
)

_MCP_DOUBLE_RE = re.compile(r"^mcp__([^_][^_]*?)__(.+)$", re.I)
_MCP_SINGLE_RE = re.compile(r"^mcp_([a-z0-9-]+)_(.+)$", re.I)
_CONNECTOR_RE = re.compile(r"^connectors__([^_][^_]*?)__(.+)$", re.I)
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SEP_SPLIT_RE = re.compile(r"[^a-zA-Z0-9]+")

READ_TOKENS = frozenset({
    "get", "list", "fetch", "search", "find", "query", "read", "retrieve", "view", "show",
    "describe", "lookup", "peek", "count", "stat", "stats", "status", "info", "inspect",
    "history", "events", "messages", "threads", "emails", "calendars", "channels", "files",
    "pages", "databases", "items", "records", "details", "summary", "profile", "me",
    "reminders", "metrics", "location", "recall", "backlinks", "graph", "timeline", "traverse",
})

WRITE_TOKENS = frozenset({
    "send", "post", "reply", "forward", "publish", "tweet", "create", "add", "insert",
    "append", "upsert", "update", "edit", "patch", "put", "set", "modify", "write",
    "replace", "delete", "remove", "trash", "archive", "unarchive", "move", "rename",
    "copy", "upload", "import", "export", "share", "invite", "assign", "grant", "revoke",
    "approve", "reject", "accept", "decline", "rsvp", "book", "buy", "purchase", "pay",
    "order", "checkout", "cancel", "close", "reopen", "merge", "push", "deploy", "run",
    "execute", "exec", "trigger", "start", "stop", "enable", "disable", "schedule",
    "mark", "star", "unstar", "label", "unlabel", "react", "pin", "unpin", "join", "leave",
    "subscribe", "unsubscribe", "watch", "unwatch", "lock", "unlock", "clear", "reset",
    "sync", "restore", "draft", "submit", "conclude", "manage", "offer", "complete",
    "comment", "block", "unblock", "link", "unlink", "attach", "detach", "toggle",
    "apply", "save", "store", "remember", "forget", "generate", "quick", "call", "dial",
    "charge", "refund", "transfer", "withdraw", "click", "type", "fill", "navigate",
    "install", "uninstall", "kill", "spawn", "fork", "commit",
})


def tokens(name: str) -> list[str]:
    """Split a tool/action identifier on separators and camelCase boundaries, lowercased."""
    if not name:
        return []
    parts: list[str] = []
    for chunk in _SEP_SPLIT_RE.split(str(name)):
        if not chunk:
            continue
        for piece in _CAMEL_SPLIT_RE.split(chunk):
            low = piece.strip().lower()
            if low:
                parts.append(low)
    return parts


def read_like(name: str) -> bool:
    """True iff *name* contains at least one explicit READ token and zero WRITE tokens."""
    toks = tokens(name)
    if not toks:
        return False
    tok_set = set(toks)
    if tok_set & WRITE_TOKENS:
        return False
    return bool(tok_set & READ_TOKENS)


def _normalize_composio_action(name: str) -> str:
    low = name.strip().lower()
    idx = low.rfind("composio_")
    if idx >= 0:
        return name.strip()[idx:].upper()
    m = _MCP_DOUBLE_RE.match(name.strip())
    if m and m.group(1).lower() == "composio":
        act = m.group(2).strip().upper()
        return act if act.startswith("COMPOSIO_") else f"COMPOSIO_{act}"
    m2 = _MCP_SINGLE_RE.match(name.strip())
    if m2 and m2.group(1).lower() == "composio":
        act = m2.group(2).strip().upper()
        return act if act.startswith("COMPOSIO_") else f"COMPOSIO_{act}"
    return name.strip().upper()


_MUTATING_HTTP_METHODS = frozenset({"post", "put", "patch", "delete"})


def _args_look_mutating(args: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Fail-closed check for argument-dependent writes on read-named tools."""
    if not isinstance(args, Mapping):
        return None
    for key in ("method", "http_method", "httpMethod"):
        val = str(args.get(key) or "").strip().lower()
        if val in _MUTATING_HTTP_METHODS:
            return f"mutating HTTP method '{val.upper()}'"
    for key in ("action", "operation", "op", "mode", "command"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            toks = tokens(val)
            if any(t in WRITE_TOKENS for t in toks):
                return f"mutating {key} '{val.strip()[:30]}'"
    return None


def _check_composio(name: str, args: Optional[Mapping[str, Any]], run: str) -> Verdict:
    action = _normalize_composio_action(name)
    if action in COMPOSIO_DISCOVERY_ACTIONS:
        return Verdict(True)
    if action in COMPOSIO_BLOCKED_ACTIONS:
        return Verdict(False, f"'{name}' is not allowed in {run}, which only reads.")
    if action == "COMPOSIO_MULTI_EXECUTE_TOOL":
        if not isinstance(args, Mapping):
            return Verdict(False, f"'{name}' requires a non-empty list of read-only tools in {run}.")
        raw_tools = args.get("tools")
        if not isinstance(raw_tools, list) or not raw_tools:
            return Verdict(False, f"'{name}' requires a non-empty list of read-only tools in {run}.")
        for item in raw_tools:
            if not isinstance(item, Mapping):
                return Verdict(False, f"Malformed tool entry in '{name}' blocked in {run}.")
            slug = str(item.get("tool_slug") or item.get("toolSlug") or "").strip()
            if not slug:
                return Verdict(False, f"Missing tool_slug in '{name}' blocked in {run}.")
            # Strip toolkit prefix (e.g. GMAIL_FETCH_EMAILS -> FETCH_EMAILS) so toolkit names
            # like SENDGRID or BOOKS don't false-positive on action tokens.
            action_part = slug.split("_", 1)[1] if "_" in slug else slug
            if not read_like(action_part):
                return Verdict(
                    False,
                    f"'{slug}' is not a read-only action and is blocked in {run}. "
                    "Offer it as a task card instead so Start runs it with the user's OK.",
                )
            inner_args = item.get("arguments")
            bad_arg = _args_look_mutating(inner_args if isinstance(inner_args, Mapping) else None)
            if bad_arg:
                return Verdict(False, f"'{slug}' with {bad_arg} is blocked in {run}, which only reads.")
        return Verdict(True)
    return Verdict(False, f"'{name}' is not allowed in {run}, which only reads.")


def _run_label(cfg: FenceConfig) -> str:
    if cfg.kind == "checkin":
        return "this Proactivity check-in"
    if cfg.kind == "evening":
        return "this Proactivity night-before look"
    if cfg.kind == "radar":
        return "this Proactivity live-radar check"
    if cfg.kind == "nudge":
        return "this Proactivity look-up"
    return "this Proactivity run"


def check(
    tool_name: str,
    args: Optional[Mapping[str, Any]] = None,
    cfg: Optional[FenceConfig] = None,
    *,
    calls: int = 0,
    meta_calls: int = 0,
    blocked: int = 0,
    deck_calls: int = 0,
    run_override: str = "",
) -> Verdict:
    """Evaluate whether *tool_name* with *args* may run inside a fenced Proactivity turn."""
    cfg = cfg or FenceConfig()
    run = run_override or _run_label(cfg)
    name = (tool_name or "").strip()
    if not name:
        return Verdict(False, f"A tool with no name is not allowed in {run}.")

    if cfg.deny_all:
        return Verdict(False, f"Tools are disabled in {run} (quiet hours, nothing changed, or daily limit reached). Reply SILENT.")

    low = name.lower()
    is_meta = low in META_DISCOVERY_TOOLS

    # 1. Per-turn call & block budgets (exempt final card/alert emission so the bot can still report;
    # discovery/meta tools have their own separate cap so describing a tool never starves live reads).
    if name not in ("proactive_task_deck", "proactive_radar_alert"):
        if is_meta:
            if cfg.max_meta_calls > 0 and meta_calls >= cfg.max_meta_calls:
                return Verdict(
                    False,
                    f"Discovery tool budget reached ({meta_calls}/{cfg.max_meta_calls}) in {run}. "
                    "Finish now with what you have.",
                    budget_exceeded=True,
                    is_meta=True,
                )
        elif cfg.max_calls > 0 and calls >= cfg.max_calls:
            return Verdict(
                False,
                f"Tool budget reached ({calls}/{cfg.max_calls}) in {run}. "
                "Finish now with what you have.",
                budget_exceeded=True,
            )
        if cfg.max_blocked > 0 and blocked >= cfg.max_blocked:
            return Verdict(
                False,
                f"Too many blocked tool attempts ({blocked}/{cfg.max_blocked}) in {run}. "
                "Finish now with what you have.",
                budget_exceeded=True,
            )

    # 2. Explicit per-config overrides and our own plugin tools.
    if name in cfg.not_allowed:
        return Verdict(False, f"'{name}' is not for {run}. Tell the user what you found instead.")

    # The packet's source switch also covers direct tool calls, including
    # connector aliases and a gbrain CLI request made during the check-in.
    if ("gbrain" in tokens(name) or
            (low == "proactive_cli_read" and str((args or {}).get("program", "")).strip().lower() == "gbrain")):
        if not cfg.gbrain_enabled:
            return Verdict(False, "GBrain is turned off for Proactivity.")
        if low != "proactive_cli_read" and not read_like(name):
            return Verdict(False, "Proactivity can only read GBrain.")

    if name.startswith("proactive_"):
        if name == "proactive_task_deck":
            if not cfg.allow_deck:
                return Verdict(False, f"'{name}' is not enabled in {run}.")
            if deck_calls >= 1:
                return Verdict(False, "proactive_task_deck was already shown in this check-in. Finish your reply now.", budget_exceeded=True)
            return Verdict(True)
        if name == "proactive_radar_alert":
            if not cfg.allow_radar_alert:
                return Verdict(False, f"'{name}' is only allowed during silent daytime or night-before looks.")
            if deck_calls >= max(1, int(cfg.max_radar_alerts)):
                return Verdict(False, "proactive_radar_alert was already sent in this run. Finish now.", budget_exceeded=True)
            return Verdict(True)
        if name == "proactive_loop_resolve":
            if cfg.allow_resolve:
                return Verdict(True)
            return Verdict(False, f"'{name}' is not allowed in {run}.")
        if name == "proactive_cli_read":
            if cfg.cli_read:
                return Verdict(True)
            return Verdict(False, f"'{name}' is turned off in settings.")
        if name in cfg.also_allowed:
            return Verdict(True)
        return Verdict(False, f"'{name}' is not for {run}.")

    if name in cfg.also_allowed:
        return Verdict(True, is_meta=is_meta)

    # 3. Hard-denied tools.
    if name in HARD_DENY_TOOLS or low in HARD_DENY_TOOLS:
        if low == "terminal":
            hint = (
                " Use proactive_cli_read for allowlisted read-only CLI queries, or offer the work as a task card."
                if cfg.cli_read
                else " Use read-only connected tools or offer it as a task card so Start runs it with the user's OK."
            )
            return Verdict(False, f"'terminal' is not allowed in {run}, which only reads.{hint}")
        if low == "memory":
            return Verdict(False, f"'memory' only writes (your memory is already in context) and is blocked in {run}.")
        return Verdict(
            False,
            f"'{name}' is not allowed in {run}, which only reads. "
            "Offer it as a task card instead so Start runs it with the user's OK.",
        )

    # 3b. todo_list reads when `todos` is omitted/None, but writes when `todos` is provided!
    if low == "todo_list":
        if isinstance(args, Mapping) and args.get("todos") is not None:
            return Verdict(False, f"'todo_list' with todos writes state and is blocked in {run}.")
        return Verdict(True)

    # 3c. Deferred-tool `tool_call` wrapper (if a fallback path ever forwards it un-unwrapped).
    if low == "tool_call":
        if not isinstance(args, Mapping):
            return Verdict(False, f"'tool_call' requires structured arguments in {run}.")
        inner_calls = args.get("calls")
        if isinstance(inner_calls, list) and inner_calls:
            for idx, entry in enumerate(inner_calls):
                if not isinstance(entry, Mapping):
                    return Verdict(False, f"Malformed entry {idx} in 'tool_call' blocked in {run}.")
                inner_name = str(entry.get("name") or "").strip()
                inner_args = entry.get("arguments")
                if not inner_name or inner_name.lower() == "tool_call":
                    return Verdict(False, f"Invalid inner tool name in 'tool_call' blocked in {run}.")
                sub = check(
                    inner_name,
                    inner_args if isinstance(inner_args, Mapping) else None,
                    cfg,
                    calls=calls,
                    meta_calls=meta_calls,
                    blocked=blocked,
                    deck_calls=deck_calls,
                    run_override=run,
                )
                if not sub.allowed:
                    return sub
            return Verdict(True)
        inner_name = str(args.get("name") or "").strip()
        if not inner_name or inner_name.lower() == "tool_call":
            return Verdict(False, f"'tool_call' missing inner tool name in {run}.")
        inner_args = args.get("arguments")
        return check(
            inner_name,
            inner_args if isinstance(inner_args, Mapping) else None,
            cfg,
            calls=calls,
            meta_calls=meta_calls,
            blocked=blocked,
            deck_calls=deck_calls,
            run_override=run,
        )

    # 4. Hard-allowed read-only built-ins.
    if name in HARD_ALLOW_TOOLS or low in HARD_ALLOW_TOOLS:
        return Verdict(True, is_meta=is_meta)

    # 5. Composio family (fail-closed inspection of inner tool slugs).
    if "composio" in low:
        return _check_composio(name, args, run)

    # 6. Native connectors: connectors__<connector>__<tool>.
    m_conn = _CONNECTOR_RE.match(name)
    if m_conn:
        bad_arg = _args_look_mutating(args)
        if bad_arg:
            return Verdict(False, f"'{name}' with {bad_arg} is blocked in {run}, which only reads.")
        if read_like(m_conn.group(2)):
            return Verdict(True)
        return Verdict(
            False,
            f"'{name}' is not a read-only connector action and is blocked in {run}. "
            "Offer it as a task card instead.",
        )

    # 7. Direct MCP servers: mcp__<server>__<tool> or mcp_<server>_<tool>.
    m_mcp = _MCP_DOUBLE_RE.match(name) or _MCP_SINGLE_RE.match(name)
    if m_mcp:
        server, action = m_mcp.group(1), m_mcp.group(2)
        if _BLOCKED_MCP_SERVER_RE.search(server):
            return Verdict(False, f"MCP server '{server}' is not allowed in {run}, which only reads.")
        bad_arg = _args_look_mutating(args)
        if bad_arg:
            return Verdict(False, f"'{name}' with {bad_arg} is blocked in {run}, which only reads.")
        if cfg.mcp_read_only_lookup is not None:
            try:
                ro_hint = cfg.mcp_read_only_lookup(server, action)
            except Exception:
                ro_hint = None
            if ro_hint is False:
                return Verdict(
                    False,
                    f"MCP tool '{name}' is not marked read-only and is blocked in {run}. "
                    "Offer it as a task card instead.",
                )
            if ro_hint is True:
                return Verdict(True)
        if read_like(action):
            return Verdict(True)
        return Verdict(
            False,
            f"'{name}' is not a read-only MCP action and is blocked in {run}. "
            "Offer it as a task card instead.",
        )

    # 8. Fail-closed default for any other tool: require explicit read token and zero write tokens.
    bad_arg = _args_look_mutating(args)
    if bad_arg:
        return Verdict(False, f"'{name}' with {bad_arg} is blocked in {run}, which only reads.")
    if read_like(name):
        return Verdict(True)
    return Verdict(
        False,
        f"'{name}' is not recognized as read-only and is blocked in {run}. "
        "Offer it as a task card instead so Start runs it with the user's OK.",
    )
