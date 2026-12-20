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
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    # A runner inside a Kanban worker or helper would otherwise fence or redirect every board write.
    for name in ("HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_KANBAN_DB", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(name, raising=False)
    REAL_NATIVE.cache_clear()
    monkeypatch.setattr(card_stamping, "native", lambda: False)
    from gateway import session_context as sc
    # set_session_vars marks the whole process as a gateway. Restore that flag
    # and the unbound context so later CLI tests still see their own environment.
    monkeypatch.setattr(sc, "_session_context_engaged", False, raising=False)
    from hermes_state import SessionDB
    db = SessionDB(db_path=hermes / "state.db")
    db.create_session(CHAT, source="desktop")
    db.close()
    kb.init_db()
    yield hermes
    sc.reset_session_vars()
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


def _subs(task_id: str, board: str | None = None):
    from hermes_cli import kanban_db_notify as kbn
    with kbc.connect_closing(board=board) as conn:
        return kbn.list_notify_subs(conn, task_id)


@pytest.fixture
def bound_chat():
    """A chat's context as the gateway binds it for a turn: a Telegram topic served by the ``workout`` profile."""
    from gateway import session_context as sc
    tokens = sc.set_session_vars(platform="telegram", chat_id="-100123", chat_type="group", thread_id="9",
                                 profile="workout", session_id=CHAT)
    yield
    sc.clear_session_vars(tokens)


def test_a_cli_card_reports_back_to_the_chat_that_made_it(bound_chat):
    """The tool subscribes the chat to its card (kanban_create -> _maybe_auto_subscribe); the CLI never did."""
    out = _cli("create 'Report back' --assignee otto")
    (task_id,) = _ids(out)
    assert _subs(task_id) == []   # stock Hermes: the CLI subscribes nobody
    assert _terminal("hermes kanban create 'Report back' --assignee otto", out) == [task_id]
    (sub,) = _subs(task_id)
    assert (sub["platform"], sub["chat_id"], sub["thread_id"]) == ("telegram", "-100123", "9")
    assert sub["notifier_profile"] == "workout" and sub["delivery_mode"] == "notify+wake"


def test_the_subscription_is_the_tools_own(bound_chat):
    """Same row as a kanban_create card from the same chat (platform, chat, topic, profile, mode, metadata)."""
    from tools import kanban_tools
    with kbc.connect_closing() as conn:
        by_tool = kb.create_task(conn, title="By the tool", assignee="otto", session_id=CHAT)
        assert kanban_tools._maybe_auto_subscribe(conn, by_tool) is True
    out = _cli("create 'By the CLI' --assignee otto")
    (by_cli,) = _ids(out)
    _terminal("hermes kanban create 'By the CLI' --assignee otto", out)
    key = ("platform", "chat_id", "thread_id", "chat_type", "notifier_profile", "delivery_mode", "delivery_metadata")
    assert [{k: s[k] for k in key} for s in _subs(by_cli)] == [{k: s[k] for k in key} for s in _subs(by_tool)]


def test_every_card_of_a_swarm_reports_back(bound_chat):
    out = _cli("swarm 'Ship it' --worker otto:Research --verifier wren --synthesizer juno")
    ids = list(dict.fromkeys(_ids(out)))
    _terminal("hermes kanban swarm 'Ship it' --worker otto:Research --verifier wren --synthesizer juno", out)
    assert all(len(_subs(t)) == 1 for t in ids)


def test_a_worker_child_is_not_subscribed(bound_chat, monkeypatch):
    """A card made while working on a card inherits its creator's subscriptions: the parent reports."""
    with kbc.connect_closing() as conn:
        parent = kb.create_task(conn, title="Parent", assignee="otto", session_id=CHAT)
        child = kb.create_task(conn, title="Child", assignee="ivy")
    monkeypatch.setenv("HERMES_KANBAN_TASK", parent)
    _terminal("hermes kanban create 'Child' --assignee ivy", f"Created {child}  (ready, assignee=ivy)")
    assert _subs(child) == []


def test_no_chat_context_means_no_subscription():
    """A cron or script has no channel to report to (the tool's rule): the card is stamped, nobody subscribed."""
    out = _cli("create 'No channel' --assignee otto")
    (task_id,) = _ids(out)
    assert _terminal("hermes kanban create 'No channel'", out) == [task_id]
    assert _subs(task_id) == []


def test_a_chat_that_was_never_stored_still_reports_back(bound_chat):
    """Like the tool: the subscription does not wait for the chat to be in state.db."""
    out = _cli("create 'Unsaved chat' --assignee otto")
    (task_id,) = _ids(out)
    assert _terminal("hermes kanban create 'Unsaved chat'", out, session_id="local-not-stored") == []
    assert _session(task_id) is None and len(_subs(task_id)) == 1


def test_auto_subscribe_switch_is_honoured(bound_chat, monkeypatch):
    from tools import kanban_tools
    monkeypatch.setattr(kanban_tools, "cfg_get", lambda *a, **k: False)
    out = _cli("create 'Switched off' --assignee otto")
    (task_id,) = _ids(out)
    _terminal("hermes kanban create 'Switched off'", out)
    assert _subs(task_id) == []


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


def test_listing_a_concurrent_card_does_not_subscribe_the_wrong_chat(bound_chat):
    (other,) = _ids(_cli("create 'Unrelated' --assignee ivy"))
    out = _cli("create 'This chat' --assignee otto")
    (ours,) = _ids(out)
    listing = _cli("list")
    assert other in listing
    assert _terminal("hermes kanban create 'This chat' --assignee otto && hermes kanban list",
                     out + "\n" + listing) == [ours]
    assert _session(other) is None and _subs(other) == []
    assert len(_subs(ours)) == 1


def test_json_body_is_not_a_creation_receipt(bound_chat):
    (other,) = _ids(_cli("create 'Not ours' --assignee ivy"))
    cmd = f"create 'New task' --body 'Depends on {other}' --assignee otto --json"
    out = _cli(cmd)
    assert _terminal("hermes kanban " + cmd, out) == [json.loads(out)["id"]]
    assert _session(other) is None and _subs(other) == []


def test_json_swarm_and_named_board_do_not_open_unrelated_boards(bound_chat, monkeypatch):
    kb.create_board("print")
    cmd = "--board print swarm 'Publish' --worker otto:Draft --verifier ivy --synthesizer wren --json"
    out = _cli(cmd)
    data = json.loads(out)
    ids = [data["root_id"], *data["worker_ids"], data["verifier_id"], data["synthesizer_id"]]
    opened = []
    connect = kbc.connect_closing

    def track(*args, **kw):
        opened.append(kw.get("board"))
        return connect(*args, **kw)

    monkeypatch.setattr(kbc, "connect_closing", track)
    assert _terminal("hermes kanban " + cmd, out) == ids
    assert opened == ["print"]
    assert all(_session(t, "print") == CHAT and len(_subs(t, "print")) == 1 for t in ids)


def test_execute_code_printing_a_terminal_dictionary(bound_chat):
    cmd = "create 'Page' --assignee otto"
    out = _cli(cmd)
    (task_id,) = _ids(out)
    code = "print(terminal(%r))" % ("hermes kanban " + cmd)
    result = json.dumps({"status": "success", "output": repr({"output": out, "exit_code": 0}) + "\n"})
    card_stamping.post_tool_call(tool_name="execute_code", args={"code": code}, result=result,
                                 status="ok", session_id=CHAT, duration_ms=1000)
    assert _session(task_id) == CHAT and len(_subs(task_id)) == 1


def test_failed_or_unrelated_commands_never_claim_a_card(bound_chat):
    out = _cli("create 'Another chat' --assignee ivy")
    (task_id,) = _ids(out)
    args = {"command": "hermes kanban create x"}
    card_stamping.post_tool_call(tool_name="terminal", args=args, result=out, session_id=CHAT, status="cancelled")
    assert not card_stamping.stamp("terminal", args, {"output": out, "exit_code": 1}, CHAT)
    assert not _terminal("echo 'hermes kanban create x'", out)
    assert not _terminal("hermes kanban list | grep create", out)
    assert not _terminal("hermes kanban --board missing create x", out)
    assert not kb.kanban_db_path(board="missing").exists()
    assert not _terminal("hermes kanban create x", f"See {task_id}")
    assert _session(task_id) is None and _subs(task_id) == []


def test_a_second_claim_does_not_subscribe_a_second_chat(bound_chat):
    out = _cli("create 'First chat' --assignee ivy")
    (task_id,) = _ids(out)
    with kbc.connect_closing() as conn:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET session_id=? WHERE id=?", ("other", task_id))
    assert not _terminal("hermes kanban create 'First chat' --assignee ivy", out)
    assert _session(task_id) == "other" and _subs(task_id) == []


def test_a_worker_with_no_parent_chat_does_not_subscribe_its_own_channel(bound_chat, monkeypatch):
    (parent,) = _ids(_cli("create 'Parent' --assignee otto"))
    out = _cli("create 'Child' --assignee ivy")
    (child,) = _ids(out)
    monkeypatch.setenv("HERMES_KANBAN_TASK", parent)
    assert not _terminal("hermes kanban create 'Child' --assignee ivy", out)
    assert _session(child) is None and _subs(child) == []


def test_api_chat_uses_the_request_origin_instead_of_a_transient_session():
    from gateway import session_context as sc
    tokens = sc.set_session_vars(platform="api_server", chat_id=CHAT, session_id="transient", profile="default")
    try:
        out = _cli("create 'API' --assignee otto")
        (task_id,) = _ids(out)
        assert _terminal("hermes kanban create 'API' --assignee otto", out, session_id="transient") == [task_id]
        assert _session(task_id) == CHAT
        (sub,) = _subs(task_id)
        assert (sub["platform"], sub["chat_id"], sub["delivery_mode"]) == ("api_server", CHAT, "notify+wake")
    finally:
        sc.clear_session_vars(tokens)


@pytest.mark.parametrize("kind", ["tool", "create", "swarm"])
@pytest.mark.parametrize("event", ["done", "blocked"])
def test_desktop_receives_results_once_in_the_originating_chat(kind, event):
    from gateway import session_context as sc
    from tools import kanban_tools
    from tui_gateway.server import _collect_kanban_notifications
    tokens = sc.set_session_vars(session_key=CHAT, session_id=CHAT, profile="default", source="desktop")
    try:
        if kind == "tool":
            response = json.loads(kanban_tools._handle_create({"title": "Draft", "assignee": "otto"}))
            task_id = response["task_id"]
        else:
            cmd = ("create 'Draft' --assignee otto" if kind == "create" else
                   "swarm 'Publish' --worker otto:Draft --verifier ivy --synthesizer wren")
            out = _cli(cmd)
            task_id = _ids(out)[0 if kind == "create" else 1]
            assert task_id in _terminal("hermes kanban " + cmd, out)
            assert not _terminal("hermes kanban " + cmd, out)
        assert _session(task_id) == CHAT
        assert _collect_kanban_notifications({"session_key": CHAT}) == []
        with kbc.connect_closing() as conn:
            if event == "done":
                assert kb.complete_task(conn, task_id, summary="Draft ready")
            else:
                assert kb.block_task(conn, task_id, reason="Choose a cover")
        assert _collect_kanban_notifications({"session_key": "unrelated"}) == []
        messages = _collect_kanban_notifications({"session_key": CHAT})
        assert len(messages) == 1 and task_id in messages[0] and event in messages[0]
        assert ("Draft ready" if event == "done" else "Choose a cover") in messages[0]
        assert _collect_kanban_notifications({"session_key": CHAT}) == []
    finally:
        sc.clear_session_vars(tokens)


@pytest.mark.parametrize("event", ["done", "blocked"])
def test_a_result_before_the_terminal_returns_is_delivered_once(event):
    from gateway import session_context as sc
    from tui_gateway.server import _collect_kanban_notifications
    tokens = sc.set_session_vars(session_key=CHAT, session_id=CHAT, profile="default", source="desktop")
    try:
        out = _cli("create 'Quick' --assignee otto")
        (task_id,) = _ids(out)
        with kbc.connect_closing() as conn:
            if event == "done":
                assert kb.complete_task(conn, task_id, summary="Ready")
            else:
                assert kb.block_task(conn, task_id, reason="Pick one")
        assert _terminal("hermes kanban create 'Quick' --assignee otto", out) == [task_id]
        messages = _collect_kanban_notifications({"session_key": CHAT})
        assert len(messages) == 1 and task_id in messages[0] and event in messages[0]
        assert _collect_kanban_notifications({"session_key": CHAT}) == []
    finally:
        sc.clear_session_vars(tokens)
