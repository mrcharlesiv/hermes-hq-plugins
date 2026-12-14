"""card_stamping against the real Hermes (Kanban DB, the CLI's own output, state.db): run with Hermes's own python from
the plugin folder, e.g. ``~/.hermes/hermes-agent/venv/bin/python -m pytest -q test_card_stamping.py`` (HERMES_AGENT
names another checkout). Boards live in a throwaway HERMES_KANBAN_HOME."""
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.environ.get("HERMES_AGENT", os.path.expanduser("~/.hermes/hermes-agent")))

from hermes_cli import kanban as kc  # noqa: E402
from hermes_cli import kanban_db as kb  # noqa: E402
from hermes_cli import kanban_db_connect as kbc  # noqa: E402

_spec = importlib.util.spec_from_file_location("card_stamping_under_test", Path(__file__).with_name("card_stamping.py"))
card_stamping = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(card_stamping)
REAL_NATIVE = card_stamping.native

CHAT = "local-0123456789abcdef"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """A Hermes home with one stored chat, boards in their own folder, and Hermes's own parser (no --session-id)."""
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path / "kanban-root"))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    # A runner inside a Kanban worker or helper would otherwise fence or redirect every board write.
    for name in ("HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_KANBAN_DB", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(name, raising=False)
    REAL_NATIVE.cache_clear()
    monkeypatch.setattr(card_stamping, "native", lambda: False)
    from hermes_state import SessionDB
    db = SessionDB(db_path=hermes / "state.db")
    db.create_session(CHAT, source="desktop")
    db.close()
    kb.init_db()
    yield hermes
    REAL_NATIVE.cache_clear()


def _cli(rest: str) -> str:
    """What ``hermes kanban <rest>`` prints in a chat's terminal (Hermes's own entry for the CLI and /kanban)."""
    return kc.run_slash(rest)


def _session(task_id: str, board: str | None = None):
    with kbc.connect_closing(board=board) as conn:
        return kb.get_task(conn, task_id).session_id


def _terminal(command: str, output: str, **kw):
    """The post_tool_call the chat's process fires for its terminal call, as Hermes shapes it."""
    result = json.dumps({"output": output, "exit_code": 0, "error": None})
    return card_stamping.stamp("terminal", {"command": command}, result, kw.pop("session_id", CHAT),
                               kw.pop("duration_ms", 1200), **kw)


def _ids(text: str) -> list[str]:
    return card_stamping._CARD_ID.findall(text)


def test_stock_hermes_cli_leaves_the_chat_empty():
    """The gap this closes, so the test notices the day Hermes stamps CLI cards itself."""
    out = _cli("create 'Draft the page' --assignee otto")
    assert _session(_ids(out)[0]) is None


def test_a_card_the_cli_made_gets_the_chat_that_ran_it():
    command = "hermes kanban create 'Draft the page' --assignee otto"
    out = _cli("create 'Draft the page' --assignee otto")
    (task_id,) = _ids(out)
    assert _terminal(command, out) == [task_id]
    assert _session(task_id) == CHAT


def test_json_output_and_a_named_board():
    kb.create_board("site") if hasattr(kb, "create_board") else _cli("boards create site")
    out = _cli("--board site create 'Fix the footer' --assignee wren --json")
    task_id = json.loads(out)["id"]
    assert _terminal("hermes kanban --board site create 'Fix the footer' --assignee wren --json", out) == [task_id]
    assert _session(task_id, board="site") == CHAT


def test_every_card_of_a_swarm():
    out = _cli("swarm 'Ship it' --worker otto:Research --worker ivy:Draft --verifier wren --synthesizer juno")
    ids = _ids(out)
    assert len(ids) >= 4
    stamped = _terminal("hermes kanban swarm 'Ship it' --worker otto:Research --worker ivy:Draft --verifier wren --synthesizer juno", out)
    assert sorted(stamped) == sorted(set(ids))
    assert {_session(t) for t in ids} == {CHAT}


def test_execute_code_running_the_cli():
    out = _cli("create 'From code' --assignee otto")
    (task_id,) = _ids(out)
    code = "from hermes_tools import terminal\nprint(terminal(%r))" % "hermes kanban create 'From code' --assignee otto"
    assert card_stamping.stamp("execute_code", {"code": code}, out, CHAT, 900) == [task_id]


def test_a_card_that_has_a_chat_is_never_touched():
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="By the tool", assignee="otto", session_id="local-other")
    assert _terminal("hermes kanban create x", f"Created {task_id}  (ready, assignee=otto)") == []
    assert _session(task_id) == "local-other"


def test_an_old_card_in_the_output_is_left_alone():
    """``kanban create … && kanban list`` prints older cards too: only cards made during this call are stamped."""
    with kbc.connect_closing() as conn:
        old = kb.create_task(conn, title="Made by the board", assignee="otto")
        conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (int(time.time()) - 3600, old))
        conn.commit()
    out = _cli("create 'New one' --assignee otto")
    (new,) = _ids(out)
    assert _terminal("hermes kanban create 'New one' --assignee otto && hermes kanban list",
                     out + f"\n{old}  ready  otto  Made by the board") == [new]
    assert _session(old) is None


def test_commands_that_make_no_card_are_ignored():
    out = _cli("create 'Listed' --assignee otto")
    (task_id,) = _ids(out)
    assert _terminal("hermes kanban list", out) == []
    assert card_stamping.stamp("read_file", {"path": "x"}, out, CHAT, 10) == []
    assert _session(task_id) is None


def test_a_chat_that_was_never_stored_stamps_nothing():
    """The tool's rule: only a session in this profile's state.db (Hermes's _persisted_session_id)."""
    out = _cli("create 'Unsaved chat' --assignee otto")
    (task_id,) = _ids(out)
    assert _terminal("hermes kanban create 'Unsaved chat'", out, session_id="local-not-stored") == []
    assert _session(task_id) is None


def test_a_worker_gives_its_cards_its_own_cards_chat(monkeypatch):
    """Hermes's creator rule: a card made while working on a card belongs to that card's chat, not the worker's own
    session. (Stock Hermes already copies it when the CLI knows its creator; this covers a card made without it.)"""
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="Parent", assignee="otto", session_id=CHAT)
        child = kb.create_task(conn, title="Child", assignee="ivy")
    monkeypatch.setenv("HERMES_KANBAN_TASK", parent)
    out = f"Created {child}  (ready, assignee=ivy)"
    assert _terminal("hermes kanban create 'Child' --assignee ivy", out, session_id="local-worker-own") == [child]
    assert _session(child) == CHAT


def test_steps_aside_when_hermes_stamps_cli_cards(monkeypatch):
    monkeypatch.setattr(card_stamping, "native", lambda: True)
    out = _cli("create 'Native' --assignee otto")
    assert _terminal("hermes kanban create 'Native'", out) == []
    assert card_stamping.mode() == "native"


def test_native_reads_hermes_parser(monkeypatch):
    """Stock Hermes: no --session-id on kanban create. A Hermes that has it (the upstream fix) reads as native."""
    import argparse
    from hermes_cli import kanban_parser

    monkeypatch.setattr(card_stamping, "native", REAL_NATIVE)
    REAL_NATIVE.cache_clear()
    if REAL_NATIVE():   # a Hermes that already stamps CLI cards (the upstream fix, or a local patch)
        assert card_stamping.mode() == "native"
        return
    assert card_stamping.mode() == "plugin"

    build = kanban_parser.build_parser

    def with_flag(sub):
        parser = build(sub)
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction) and "create" in action.choices:
                action.choices["create"].add_argument("--session-id", dest="session_id")
        return parser
    monkeypatch.setattr(kanban_parser, "build_parser", with_flag)
    REAL_NATIVE.cache_clear()
    assert REAL_NATIVE() is True and card_stamping.mode() == "native"
    REAL_NATIVE.cache_clear()


def test_no_kanban_means_none(monkeypatch):
    monkeypatch.setattr(card_stamping, "_kanban", lambda: None)
    assert card_stamping.mode() == "none"
    assert _terminal("hermes kanban create x", "Created t_0123abcd  (ready)") == []


def test_the_hook_never_raises(monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("db gone")
    monkeypatch.setattr(card_stamping, "stamp", broken)
    card_stamping.post_tool_call(tool_name="terminal", args={"command": "hermes kanban create x"}, result="", session_id=CHAT)


def test_registered_on_post_tool_call():
    source = Path(__file__).with_name("__init__.py").read_text()
    assert 'ctx.register_hook("post_tool_call", card_stamping.post_tool_call)' in source
