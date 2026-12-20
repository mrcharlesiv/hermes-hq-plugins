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
import ast
import functools
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing

log = logging.getLogger("hermes-hq-push")

TOOLS = ("terminal", "execute_code")
# Only associate output with a creation command. A list or a task's body may also
# contain the ids of cards that another chat created in the very same second.
_MAKES_CARDS = re.compile(
    r"(?:^|[;&|(\n])\s*(?:[\w./~-]+/)?hermes\s+(?:(?:-p|--profile)[ =]\S+\s+)?"
    r"kanban\s+(?:--board[ =]['\"]?([\w-]+)['\"]?\s+)?(create|swarm)(?=\s|$)"
)
_CARD_ID = re.compile(r"\bt_[0-9a-f]{8,32}\b")
_CREATED = re.compile(rf"^Created ({_CARD_ID.pattern})\s+\(\w+, assignee=[^)\n]*\)$", re.M)
_SWARM = re.compile(
    r"^Swarm root: (t_\w+)\nWorkers: (t_\w+(?:, t_\w+)*)\n"
    r"Verifier: (t_\w+)\nSynthesizer: (t_\w+)$", re.M
)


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
    if not all(callable(getattr(kb, name, None)) for name in ("get_current_board", "kanban_db_path", "write_txn")) \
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
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            row = conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone()
        return session_id if row else None
    except Exception:
        return None


def subscribe(conn, task_id: str, *, swarm_root: bool = False) -> bool:
    """Subscribe the calling chat to ``task_id`` with the tool's own code path. False when this Hermes has none."""
    try:
        from tools.kanban_tools import _maybe_auto_subscribe
    except Exception:
        return False
    try:
        # Hermes starts a new subscription at the newest event. A short task can
        # already have finished while the shell was returning its output. Preserve
        # only that final event, never an existing subscriber's delivery history
        # or the swarm root's automatic completion at construction.
        pending = None
        if not swarm_root:
            pending = conn.execute(
                """SELECT e.id FROM task_events e JOIN tasks t ON t.id=e.task_id
                   WHERE e.task_id=? AND ((t.status='done' AND e.kind='completed')
                                      OR (t.status='blocked' AND e.kind='blocked'))
                     AND NOT EXISTS (SELECT 1 FROM kanban_notify_subs s WHERE s.task_id=t.id)
                   ORDER BY e.id DESC LIMIT 1""", (task_id,)).fetchone()
        if not _maybe_auto_subscribe(conn, task_id):
            return False
        if pending:
            from hermes_cli import kanban_db_notify as kbn
            subs = kbn.list_notify_subs(conn, task_id)
            if len(subs) == 1:
                sub = subs[0]
                kbn.rewind_notify_cursor(conn, task_id=task_id, platform=sub["platform"], chat_id=sub["chat_id"],
                                         thread_id=sub["thread_id"], claimed_cursor=pending[0], old_cursor=pending[0] - 1)
        return True
    except Exception:
        log.debug("hermes-hq-push: CLI card not subscribed", exc_info=True)
        return False


def _commands(tool_name, args):
    """Recognize literal CLI calls, including print(terminal(...)) in execute_code."""
    if tool_name not in TOOLS or not isinstance(args, dict):
        return
    if tool_name == "terminal":
        yield args.get("command") or ""
        return
    code = args.get("code") or ""
    if "kanban" not in code:
        return
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
        if name not in ("terminal", "run", "check_output", "system", "Popen"):
            continue
        arg = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "command"), None)
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            yield arg.value
        elif isinstance(arg, (ast.Tuple, ast.List)) and all(isinstance(x, ast.Constant) for x in arg.elts):
            yield " ".join(str(x.value) for x in arg.elts)


def _output(result) -> str:
    """Unwrap the actual terminal/execute_code result, never error text or other metadata."""
    if isinstance(result, (bytes, bytearray)):
        result = result.decode("utf-8", "replace")
    if isinstance(result, str):
        try:
            decoded = json.loads(result)
        except ValueError:
            return result
        if not isinstance(decoded, dict) or "output" not in decoded:
            return result
        result = decoded
    if not isinstance(result, dict) or result.get("error") or result.get("exit_code", 0) != 0:
        return ""
    if result.get("status") not in (None, "success", "ok"):
        return ""
    out = result.get("output")
    return out if isinstance(out, str) else ""


def _created_ids(output: str, action: str) -> list[str]:
    """Read the CLI's creation receipts. Never search arbitrary JSON values for task ids."""
    output = output.strip().replace("\r\n", "\n")
    if output.startswith("{'output':") and len(output) < 65536:
        # execute_code's print(terminal(...)) prints the Python dictionary representation.
        try:
            output = _output(ast.literal_eval(output)).strip()
        except (SyntaxError, ValueError, RecursionError):
            return []
    if output.startswith("{"):
        try:
            data = json.loads(output)
        except ValueError:
            return []
        if action == "create" and {"id", "title", "status", "created_at"} <= data.keys():
            return [data["id"]]
        if action == "swarm" and isinstance(data.get("worker_ids"), list):
            return [data.get("root_id"), *data["worker_ids"], data.get("verifier_id"), data.get("synthesizer_id")]
        return []
    if action == "create":
        return _CREATED.findall(output)
    ids = []
    for root, workers, verifier, synthesizer in _SWARM.findall(output):
        ids.extend([root, *workers.split(", "), verifier, synthesizer])
    return ids


def _origin(conn, session_id):
    """Return the persisted owner and whether a worker's parent handles delivery."""
    creator = os.environ.get("HERMES_KANBAN_TASK", "").strip()
    if creator:
        try:
            from tools.kanban_tools import _is_dispatcher_owned_worker
        except ImportError:
            owned = True
        else:
            owned = _is_dispatcher_owned_worker()
        if owned:
            row = conn.execute("SELECT session_id FROM tasks WHERE id=?", (creator,)).fetchone()
            return (row[0] if row else None), True
    try:
        from agent.subagents.background import _current_origin_session_id
    except ImportError:
        origin = None
    else:
        origin = _current_origin_session_id()
    return stored(origin) or stored(session_id), False


def stamp(tool_name: str, args, result, session_id: str, duration_ms: int = 0, now: float | None = None) -> list[str]:
    """Give the cards this call's command made the chat that ran it. Returns the ids stamped."""
    calls = [m.groups() for cmd in _commands(tool_name, args) for m in _MAKES_CARDS.finditer(cmd)]
    if len(set(calls)) != 1:
        # No creation or ambiguous output from different boards or commands.
        return []
    board, action = calls[0]
    ids = _created_ids(_output(result), action)
    if not ids or not all(isinstance(t, str) and _CARD_ID.fullmatch(t) for t in ids):
        return []
    if action == "create" and len(ids) > len(calls):
        return []
    found = _kanban()
    if found is None or native():
        return []
    kb, kbc = found
    slug = board or kb.get_current_board()
    path = kb.kanban_db_path(board=slug)
    if not path.is_file() or path.is_symlink():
        return []
    end = time.time() if now is None else now
    # Board timestamps are whole seconds. Allow one second for hook dispatch.
    since = int(end - max(int(duration_ms or 0), 0) / 1000) - 1
    stamped = []
    with kbc.connect_closing(board=slug) as conn:
        chat, worker = _origin(conn, session_id)
        if worker and not chat:
            return []
        for task_id in dict.fromkeys(ids):
            if chat:
                # Only the writer that won the claim may subscribe this chat.
                with kb.write_txn(conn):
                    changed = conn.execute(
                        "UPDATE tasks SET session_id=? WHERE id=? AND session_id IS NULL AND created_at BETWEEN ? AND ?",
                        (chat, task_id, since, int(end))).rowcount
                if not changed:
                    continue
                stamped.append(task_id)
            elif not conn.execute(
                "SELECT 1 FROM tasks WHERE id=? AND session_id IS NULL AND created_at BETWEEN ? AND ?",
                (task_id, since, int(end))).fetchone():
                continue
            if not worker:
                subscribe(conn, task_id, swarm_root=action == "swarm" and task_id == ids[0])
            notify = getattr(kb, "notify_task_updated", None)
            if chat and callable(notify):
                notify(conn, task_id, ["session_id"], board=slug)
    return stamped


def post_tool_call(tool_name="", args=None, result=None, session_id="", duration_ms=0, status=None, **_kwargs):
    """The hook: never raises, never slows a tool that made no card (a regex on the command first)."""
    try:
        if status not in (None, "ok", "success"):
            return
        made = stamp(tool_name, args, result, str(session_id or ""), duration_ms)
        if made:
            log.info("hermes-hq-push: %d CLI card(s) linked to their chat", len(made))
    except Exception:
        log.debug("hermes-hq-push: CLI cards not linked to their chat", exc_info=True)
