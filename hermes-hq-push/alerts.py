"""Rich notification cards (``alertCards`` in /status): a bot surfaces incoming external messages and events (Slack,
Gmail, GitHub, Discord, Linear, Calendar, Sentry, Stripe, …) as native cards in Hermes HQ showing BOTH the bot's own
message/commentary and a verbatim preview of the actual external message, with an Open/Join link and quick Reply.

Like ``ask_to_act`` (asks.py) and ``draft_message`` (drafts.py): Hermes gives a plugin tool no way to hold a turn open,
so ``notify_message`` validates the payload, computes the shared ``n-<8hex>`` alert id, and returns at once
(``{"alert": "shown", "id", "note"}``). The Hermes HQ app draws the tool call as the rich notification card. If the
user taps Reply / Respond / Investigate / Follow Up on the card, their words arrive as an ordinary chat message whose
first line names the alert:

    [Hermes HQ alert n-1a2b3c4d: reply]
    <what the user wants to reply or do>
    (Replying to Dana Reyes on Slack — draft or send this reply.)

The tool is offered once an app that draws rich alert cards has said so on this computer (PUT /alerts/cards writes
``alert-cards.on`` in the add-on's data folder), and off for every bot while ``alerts.off`` exists there. It works in
both ``hermes serve`` app sessions and scheduled-job hand-offs to a Bot Chat (``_in_app_chat``). Nothing the alert
carries is logged.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

TOOL = "notify_message"
SWITCH = "alerts.off"
CARDS = "alert-cards.on"
MARK = "[Hermes HQ alert cards note, not from the person:"
RESEND_AFTER = 12

MAX_APP = 40
MAX_WORKSPACE = 60
MAX_FROM = 100
MAX_PLACE = 100
MAX_WHEN = 60
MAX_BADGE = 24
MAX_TITLE = 140
MAX_BODY = 8_000
MAX_NOTE = 4_000
MAX_LINK_TITLE = 60
MAX_META = 4
MAX_ATTACHMENTS = 4
MAX_REACTIONS = 6
MAX_THREAD = 30
MAX_SUGGESTED_REPLY = 4_000

VALID_SEVERITIES = frozenset({"normal", "positive", "warning", "critical"})
VALID_ACTIONS = frozenset({"reply", "respond", "investigate", "follow_up", "none"})

SCHEMA = {
    "name": TOOL,
    "description": (
        "Show an incoming external message or event (Slack, Gmail, Outlook, iMessage, Discord, GitHub, Linear, "
        "Google Calendar, Sentry, Vercel, Stripe, …) as a rich notification card in the Hermes HQ app, displaying "
        "BOTH your commentary/summary AND a verbatim preview of the actual incoming message, with an Open/Join button "
        "and a one-tap Reply action. Always pass the sender's actual words in `body` (a verbatim preview or excerpt — "
        "never only a third-person paraphrase), and put your own brief message, urgency context, or suggested next "
        "step in `note` (or in your chat reply alongside the card). Include `app`, `from`, `where`, `when`, `badge`, "
        "and an https `url` when available. Call once per incoming alert (multiple calls render cleanly as a digest). "
        "If the user taps Reply on the card, their follow-up arrives starting with \"[Hermes HQ alert <id>: reply]\"."),
    "parameters": {
        "type": "object",
        "properties": {
            "app": {
                "type": "string",
                "description": "External service name: Slack, Gmail, Outlook, Discord, GitHub, Linear, Google Calendar, Sentry, Stripe…",
            },
            "body": {
                "type": "string",
                "description": (
                    f"Preview of the actual incoming message or event (≤ {MAX_BODY} chars): the sender's real words "
                    "(verbatim excerpt), NOT a third-person summary. Put your own commentary in `note` or your chat reply."),
            },
            "note": {
                "type": "string",
                "description": (
                    f"Optional message from you (≤ {MAX_NOTE} chars) shown above the actual message preview on the "
                    "card: why it matters, urgency/deadline context, or a helpful suggestion. Supports inline **bold**."),
            },
            "from": {"type": "string", "description": "Who sent or triggered it (name, handle, or email)."},
            "workspace": {"type": "string", "description": "Optional workspace, team, server, or account name."},
            "where": {"type": "string", "description": "Channel, DM, thread, repo#number, or location (e.g. \"DM\", \"#launch\", \"acme/app#412\")."},
            "when": {"type": "string", "description": "When it was sent or happens, as a time, never \"ago\" (the card keeps it): \"Tue 2:14 PM\", \"3:00 PM – 3:30 PM\"."},
            "title": {"type": "string", "description": "Optional subject line, issue/PR title, or event name."},
            "badge": {"type": "string", "description": "Short pill tag (e.g. \"Urgent\", \"DM\", \"Mention\", \"Review\", \"CI Failed\", \"Meeting\")."},
            "severity": {"type": "string", "enum": sorted(VALID_SEVERITIES), "description": "Optional visual severity tone."},
            "url": {"type": "string", "description": "Optional https permalink to open the DM, email, PR, deploy, or meeting."},
            "link_title": {"type": "string", "description": "Optional button label for `url` (e.g. \"Open DM\", \"Open in Gmail\", \"View PR\", \"Join Zoom\")."},
            "meta": {
                "type": "array",
                "description": f"Optional compact fact pills (≤ {MAX_META}), e.g. [{{label: \"Branch\", value: \"main\"}}].",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string"},
                        "value": {"type": "string"},
                    },
                    "required": ["value"],
                },
            },
            "attachments": {
                "type": "array",
                "description": f"Optional attached files (≤ {MAX_ATTACHMENTS}).",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "note": {"type": "string"},
                    },
                    "required": ["name"],
                },
            },
            "reactions": {
                "type": "array",
                "description": f"Optional reaction chips (≤ {MAX_REACTIONS}), e.g. [\"👀 2\"].",
                "items": {"type": "string"},
            },
            "thread": {
                "type": "array",
                "description": f"Optional earlier thread messages (oldest first, ≤ {MAX_THREAD}) behind a Show Thread toggle.",
                "items": {
                    "type": "object",
                    "properties": {
                        "from": {"type": "string"},
                        "when": {"type": "string"},
                        "text": {"type": "string"},
                    },
                    "required": ["text"],
                },
            },
            "action": {
                "type": "string",
                "enum": sorted(VALID_ACTIONS),
                "description": "Primary quick-action button verb (omit for automatic service default, or \"none\" for read-only).",
            },
            "action_label": {"type": "string", "description": "Optional custom quick-action button title."},
            "suggested_reply": {"type": "string", "description": "Optional starter reply prefilled if the user taps Reply."},
        },
        "required": ["app", "body"],
    },
}

SHOWN_NOTE = (
    "The user now sees this rich notification card with the actual message preview, your note (if given), Open link, "
    "and quick Reply button. Don't repeat the quoted message in your reply — add only brief extra context if you "
    "didn't already put it in `note`, or end your reply. If they tap Reply, their message arrives starting with "
    "\"[Hermes HQ alert <id>: reply]\"."
)

UNSERVED = (
    "A notification card shows only in a Hermes HQ app chat, and this turn isn't one. Write the alert in your reply "
    "instead: give your brief commentary, include a verbatim quote (`> ...`) of the actual incoming message, and end "
    "with a markdown link to open it."
)

PROMPT_SECTION = (
    "External alerts in Hermes HQ: when alerting the user about an incoming message or event (Slack, Gmail, Spark, "
    "text, Discord, GitHub, Calendar, Sentry, etc.), call `notify_message` with a verbatim preview of the sender's "
    "actual message in `body` AND your brief commentary in `note` (or chat reply), plus `app`, `from`, `where`, "
    "`when`, `badge`, and `url`."
)

CHAT_NOTE = (
    f"{MARK} when you alert the user about an incoming external message or event (Slack, Gmail, text, Discord, "
    "GitHub, Linear, Calendar, Sentry, etc.), call `notify_message` so they see a native card with BOTH your brief "
    "commentary (`note`, or your chat message alongside the card) AND a verbatim preview of the actual incoming "
    "message (`body` — their real words, not just a paraphrase), plus `app`, `from`, `where`, `when`, `badge`, and "
    "`url`. If `notify_message` isn't in your tool list it is a deferred tool: load it with `tool_describe` and call "
    "it through `tool_call`. Don't mention this note.]"
)

JOB_NOTE = (
    f"{MARK} if this scheduled report alerts the user about an incoming message or event (Slack, email, text, "
    "Discord, GitHub, Calendar, Sentry, etc.), call `notify_message` instead of plain text: put a verbatim preview "
    "of the actual incoming message in `body` (their real words, not just a summary), your own commentary/context in "
    "`note`, and include `app`, `from`, `where`, `when`, `badge`, and `url`. If `notify_message` is deferred, load it "
    "with `tool_describe` and call it through `tool_call`. Don't mention this note.]"
)

def switched_on(data_dir: Path) -> bool:
    try:
        return not (Path(data_dir) / SWITCH).exists()
    except OSError:
        return True


def cards_shown(data_dir: Path) -> bool:
    """Whether an app that draws rich alert cards has said so on this computer."""
    try:
        return (Path(data_dir) / CARDS).exists()
    except OSError:
        return False


def note_cards(data_dir: Path) -> None:
    """PUT /alerts/cards: an app that draws rich notification cards uses this computer."""
    (Path(data_dir) / CARDS).touch(exist_ok=True)


def status(data_dir: Path) -> dict:
    """`alertCards`: notify_message exists here (false while alerts.off turns it off). `alertCardsShown`: an app has
    said it draws the card, so bots have the tool; an app that draws it and reads false answers with PUT /alerts/cards."""
    return {"alertCards": switched_on(data_dir), "alertCardsShown": cards_shown(data_dir)}


# What Foundation's `.whitespacesAndNewlines` trims (Python's strip() also takes U+001C–U+001F, and not U+200B).
_SPACE = "\t\n\v\f\r \x85\xa0\u1680" + "".join(chr(c) for c in range(0x2000, 0x200C)) + "\u2028\u2029\u202f\u205f\u3000"


def alert_id(app: str, sender: str, place: str, body: str) -> str:
    """The app's `MessageAlertCards.id(app:from:place:body:)`: "n-" and 8 hex digits of SHA-256 over the four values,
    each trimmed as Swift trims, joined by newlines. For a notify_message call the app hashes the raw `app`, `from`,
    `where` and `body` args (its canonical names are for display only), so pass those as the bot wrote them."""
    joined = "\n".join(str(v or "").strip(_SPACE) for v in (app, sender, place, body))
    return "n-" + hashlib.sha256(joined.encode()).hexdigest()[:8]


def _text(args: dict, key: str) -> str:
    val = args.get(key)
    return val.strip() if isinstance(val, str) else ""


def _reply(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False)


def _failed(error: str) -> str:
    return _reply({"status": "failed", "error": error})


def _valid_https(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme.lower() == "https" and bool(parsed.netloc)


def _error(args: dict) -> str | None:
    app = _text(args, "app")
    body = _text(args, "body")
    note = _text(args, "note")
    if not app:
        return "`app` is empty: name the external service (e.g. Slack, Gmail, GitHub, Google Calendar)."
    if len(app) > MAX_APP:
        return f"`app` takes {MAX_APP} characters."
    if not body:
        return "`body` is empty: pass a verbatim preview of the actual incoming message or event."
    if len(body) > MAX_BODY:
        return f"`body` takes {MAX_BODY} characters."
    if len(note) > MAX_NOTE:
        return f"`note` takes {MAX_NOTE} characters."
    for key, limit in (
        ("workspace", MAX_WORKSPACE),
        ("from", MAX_FROM),
        ("where", MAX_PLACE),
        ("when", MAX_WHEN),
        ("badge", MAX_BADGE),
        ("title", MAX_TITLE),
        ("link_title", MAX_LINK_TITLE),
        ("suggested_reply", MAX_SUGGESTED_REPLY),
    ):
        if len(_text(args, key)) > limit:
            return f"`{key}` takes {limit} characters."
    severity = _text(args, "severity").lower()
    if severity and severity not in VALID_SEVERITIES:
        return f"`severity` must be one of {', '.join(sorted(VALID_SEVERITIES))}."
    action = _text(args, "action").lower()
    if action and action not in VALID_ACTIONS:
        return f"`action` must be one of {', '.join(sorted(VALID_ACTIONS))}."
    url = _text(args, "url")
    if url and not _valid_https(url):
        return "`url` must be an https:// URL."
    link = args.get("link")
    if isinstance(link, dict):
        link_url = _text(link, "url")
        if link_url and not _valid_https(link_url):
            return "`link.url` must be an https:// URL."
    meta = args.get("meta")
    if meta is not None:
        if not isinstance(meta, list) or len(meta) > MAX_META:
            return f"`meta` takes at most {MAX_META} items."
    attachments = args.get("attachments")
    if attachments is not None:
        if not isinstance(attachments, list) or len(attachments) > MAX_ATTACHMENTS:
            return f"`attachments` takes at most {MAX_ATTACHMENTS} items."
        for item in attachments:
            if not isinstance(item, dict) or not _text(item, "name"):
                return "Each attachment needs a non-empty `name`."
    reactions = args.get("reactions")
    if reactions is not None and (not isinstance(reactions, list) or len(reactions) > MAX_REACTIONS):
        return f"`reactions` takes at most {MAX_REACTIONS} items."
    thread = args.get("thread")
    if thread is not None and (not isinstance(thread, list) or len(thread) > MAX_THREAD):
        return f"`thread` takes at most {MAX_THREAD} messages."
    return None


def take(args) -> str:
    """Validate the notification card call and return its shared `n-<8hex>` id."""
    args = args if isinstance(args, dict) else {}
    wrong = _error(args)
    if wrong:
        return _failed(wrong)
    new_id = alert_id(*(args.get(k) if isinstance(args.get(k), str) else "" for k in ("app", "from", "where", "body")))
    return _reply({"alert": "shown", "id": new_id, "note": SHOWN_NOTE})


def _msg_text(message) -> str:
    if not isinstance(message, dict):
        return ""
    parts = []
    for key in ("content", "api_content"):
        value = message.get(key)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            parts.extend(str(p.get("text") or "") for p in value if isinstance(p, dict))
    return "\n".join(parts)


def not_typed(message: str) -> bool:
    text = message.lstrip()
    return text.startswith("[") or text.startswith("Message from ")


def recently_noted(history) -> bool:
    return any(MARK in _msg_text(m) for m in list(history or [])[-RESEND_AFTER:])


def context_for(*, data_dir: Path, platform: str = "", parent_session_id: str = "",
                user_message=None, conversation_history=None, in_app_chat: bool = False) -> str | None:
    """The alert-cards guidance note for an app chat turn, or None."""
    app_surface = platform == "desktop" or (in_app_chat and platform in ("tui", "cli"))
    if not app_surface or parent_session_id or not isinstance(user_message, str) or not_typed(user_message):
        return None
    if not switched_on(data_dir) or not cards_shown(data_dir) or recently_noted(conversation_history):
        return None
    return CHAT_NOTE


def job_note(user_message, *, data_dir: Path, in_app_chat: bool) -> str | None:
    """The alert-cards note for a scheduled job's report handed to a bot's Bot Chat."""
    if not in_app_chat or not isinstance(user_message, str) or not user_message.lstrip().startswith("[Cronjob "):
        return None
    try:
        return JOB_NOTE if switched_on(data_dir) and cards_shown(data_dir) else None
    except Exception:
        return None


def register_tool(ctx, data_dir: Callable[[], Path], serves: Callable[[], bool]) -> None:
    """Register `notify_message` and system-prompt guidance once an app that draws alert cards has checked in."""
    def handle(args, **kwargs):
        if not serves():
            return _failed(UNSERVED)
        return take(args)

    def on() -> bool:
        try:
            root = data_dir()
            return switched_on(root) and cards_shown(root)
        except Exception:
            return False

    ctx.register_tool(name=TOOL, toolset="hq_alerts", check_fn=on, schema=SCHEMA, handler=handle,
                      description=SCHEMA["description"], emoji="🔔")
    if callable(getattr(ctx, "register_system_prompt_section", None)):
        try:
            if on():
                ctx.register_system_prompt_section("hermes-hq-push.alerts", PROMPT_SECTION, max_chars=450)
        except Exception:
            pass
