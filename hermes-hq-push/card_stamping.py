"""A Kanban card a chat makes with ``hermes kanban create`` or ``swarm`` belongs to that chat (0.9.105).

Hermes keeps the chat a card came from in ``tasks.session_id`` and fills it only for the ``kanban_create`` tool. The
CLI leaves it empty, and bots make most of their cards with the CLI (``--body-file`` for a long body), so the app's
Cards strip never showed them in the chat that made them. ``hermes kanban`` is a built-in command: it loads no add-on,
and making a card fires no hook, so nothing can wrap it in its own process. The chat's own process does see the
command, though: ``post_tool_call`` for ``terminal`` and ``execute_code`` carries the chat's session id, the command and
its output. ``stamp`` takes the card ids the command printed (``Created t_…``, a swarm's lines, ``--json``) and gives
each one the chat, but only a card on a board on this computer that was made during this call and still has no chat.
The chat is picked by the tool's own rule: the card that is making it (``$HERMES_KANBAN_TASK``), else this chat when it
is a session stored in this profile's state.db. A card that already has a chat (made by the tool, given
``--session-id``, or stamped by a Hermes that does it itself) is never touched.

The same call also makes the card report back (0.9.106): the tool subscribes the chat to its card's finish and block
events (``kanban_create`` -> ``_maybe_auto_subscribe``), and the CLI never did, so a CLI card finished in silence. The hook
calls that same function while the chat's context is bound (so platform, topic, profile and delivery mode come out exactly
as for a tool card, and ``kanban.auto_subscribe_on_create`` is honoured). A card whose chat came from the card making it
(a worker's child) is not subscribed: it inherits its creator's subscriptions and the parent reports.

When Hermes's ``kanban create`` already takes ``--session-id`` (fixed upstream, or patched on this computer), Hermes
stamps its own cards and this steps aside ("not needed"). Without Kanban, or on a reworked Hermes, it does nothing
("absent"). ``mode()`` says which for /status (``chatCardStamping``): "native", "plugin" or "none".
"""
import functools
import logging
import os
import re
import sqlite3
import time

log = logging.getLogger("hermes-hq-push")

TOOLS = ("terminal", "execute_code")
# The command made cards: ``hermes kanban [--board b] create …`` or ``… swarm …`` (also inside execute_code's code).
_MAKES_CARDS = re.compile(r"\bkanban\b.{0,200}?\b(?:create|swarm)\b", re.S)
_CARD_ID = re.compile(r"\bt_[0-9a-f]{8,32}\b")
# Clock and rounding between the CLI's created_at (whole seconds) and this hook.
SLACK_SECONDS = 5


@functools.lru_cache(maxsize=1)
def native() -> bool:
    """Hermes stamps CLI cards itself: its ``kanban create`` takes ``--session-id``."""
    try:
        import argparse
        from hermes_cli import kanban_parser

        root = argparse.ArgumentParser(add_help=False)
        kanban = kanban_parser.build_parser(root.add_subparsers())
        for action in kanban._actions:
            create = (getattr(action, "choices", None) or {}).get("create") if isinstance(
                action, argparse._SubParsersAction) else None
            if create is not None:
                return "--session-id" in create._option_string_actions
    except Exception:
        log.debug("hermes-hq-push: kanban parser not readable", exc_info=True)
    return False


def _kanban():
    """Hermes's Kanban modules, or None when this Hermes has none we can use."""
    try:
        import hermes_cli.kanban_db as kb
        import hermes_cli.kanban_db_connect as kbc
    except Exception:
        return None
    if not all(callable(getattr(kb, name, None)) for name in ("list_boards", "write_txn")) \
            or not callable(getattr(kbc, "connect_closing", None)):
        return None
    return kb, kbc


def mode() -> str:
    """"native" (Hermes stamps CLI cards), "plugin" (this does) or "none"."""
    if _kanban() is None:
        return "none"
    if native():
        return "native"
    try:
        from hermes_cli.plugins import VALID_HOOKS
        if "post_tool_call" not in VALID_HOOKS:
            return "none"
    except Exception:
        pass
    return "plugin"


def stored(session_id: str) -> str | None:
    """``session_id`` when it is a session in this profile's state.db (the tool's ``_persisted_session_id``)."""
    session_id = (session_id or "").strip()
    if not session_id:
        return None
    try:
        from tools.kanban_tools import _persisted_session_id
    except Exception:
        _persisted_session_id = None
    if callable(_persisted_session_id):
        return _persisted_session_id(session_id)
    try:   # an older Hermes: read state.db directly
        from hermes_constants import get_hermes_home
        db = get_hermes_home() / "state.db"
        if not db.exists():
            return None
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            row = conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone()
        return session_id if row else None
    except Exception:
        return None


def subscribe(conn, task_id: str) -> bool:
    """Subscribe the calling chat to ``task_id`` with the tool's own code path. False when this Hermes has none."""
    try:
        from tools.kanban_tools import _maybe_auto_subscribe
    except Exception:
        return False
    try:
        return bool(_maybe_auto_subscribe(conn, task_id))
    except Exception:
        log.debug("hermes-hq-push: CLI card not subscribed", exc_info=True)
        return False


def _command(args) -> str:
    if not isinstance(args, dict):
        return ""
    return str(args.get("command") or args.get("code") or "")


def _text(result) -> str:
    if isinstance(result, (bytes, bytearray)):
        return result.decode("utf-8", "replace")
    return result if isinstance(result, str) else str(result or "")


def stamp(tool_name: str, args, result, session_id: str, duration_ms: int = 0, now: float | None = None) -> list[str]:
    """Give the cards this call's command made the chat that ran it. Returns the ids stamped."""
    if tool_name not in TOOLS or not _MAKES_CARDS.search(_command(args)):
        return []
    ids = list(dict.fromkeys(_CARD_ID.findall(_text(result))))
    if not ids:
        return []
    found = _kanban()
    if found is None or native():
        return []
    kb, kbc = found
    since = (time.time() if now is None else now) - max(int(duration_ms or 0), 0) / 1000 - SLACK_SECONDS
    chat = None   # resolved once, only when a card needs it
    reports_itself = False
    stamped = []
    marks = ",".join("?" * len(ids))
    for board in kb.list_boards(include_archived=False):
        slug = board.get("slug") if isinstance(board, dict) else None
        if not slug:
            continue
        with kbc.connect_closing(board=slug) as conn:
            rows = conn.execute(
                f"SELECT id FROM tasks WHERE id IN ({marks}) AND session_id IS NULL AND created_at >= ?",
                (*ids, int(since)),
            ).fetchall()
            if not rows:
                continue
            if chat is None:
                creator = _creator_chat(conn)
                chat = creator or stored(session_id) or ""
                reports_itself = bool(creator)   # a worker's child: the parent reports
            for row in rows:
                task_id = row[0]
                if chat:
                    with kb.write_txn(conn):
                        changed = conn.execute(
                            "UPDATE tasks SET session_id=? WHERE id=? AND session_id IS NULL", (chat, task_id)).rowcount
                    if changed:
                        stamped.append(task_id)
                        notify = getattr(kb, "notify_task_updated", None)
                        if callable(notify):
                            notify(conn, task_id, ["session_id"], board=slug)
                if not reports_itself:
                    subscribe(conn, task_id)
    return stamped


def _creator_chat(conn) -> str | None:
    """A worker making cards: the chat its own card came from (Hermes's ``creator_task_id`` rule)."""
    creator = os.environ.get("HERMES_KANBAN_TASK", "").strip()
    if not creator:
        return None
    row = conn.execute("SELECT session_id FROM tasks WHERE id=?", (creator,)).fetchone()
    return row[0] if row and row[0] else None


def post_tool_call(tool_name="", args=None, result=None, session_id="", duration_ms=0, **_kwargs):
    """The hook: never raises, never slows a tool that made no card (a regex on the command first)."""
    try:
        made = stamp(tool_name, args, result, str(session_id or ""), duration_ms)
        if made:
            log.info("hermes-hq-push: %d CLI card(s) linked to their chat", len(made))
    except Exception:
        log.debug("hermes-hq-push: CLI cards not linked to their chat", exc_info=True)
