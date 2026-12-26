"""A plugin reload with this add-on's own workers: no second thread, and nothing that was queued is lost.

``test_reload_threads.py`` covers the restart guard, the Live Activity feed and the Dispatcher's thread. This file
covers what a reload must also keep right: the task-sync worker (one per process, stopped by ``ctx.on_unload``),
the pushes a Dispatcher had taken but not sent when it was stopped (queued, being retried, or a question held while
its chat is on screen), the alerts still open (so an answer after the reload withdraws the alert sent before it),
the read-push Dispatcher shared by every copy of ``push.py``, and the watch API, which has no worker at all.
Everything here is invented; the stand-in for Apple only records what it is handed.
"""
import functools
import importlib.util
import sqlite3
import sys
import threading
import time
import types
from pathlib import Path
from unittest.mock import patch

import pytest

HERE = Path(__file__).resolve().parent
PUSH_THREAD, TASKS_THREAD = "hermes-hq-push", "hq-tasks-sync"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _threads(name: str, baseline=frozenset()) -> list:
    return [t for t in threading.enumerate() if t.name == name and t.is_alive() and t.ident not in baseline]


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _reset():
    """Stop and forget whatever a test left process-wide."""
    for name in ("_hermes_hq_push_runtime", "_hermes_hq_push_shared"):
        state = sys.__dict__.pop(name, None)
        if not isinstance(state, dict):
            continue
        for bucket in ("live_feeds", "dispatchers", "task_syncs"):
            for worker in list((state.get(bucket) or {}).values()):
                close = getattr(worker, "close", None)
                if callable(close):
                    close(timeout=2.0)
    guard = sys.__dict__.pop("_hermes_hq_restart_guard_state", None)
    if isinstance(guard, dict) and guard.get("stop") is not None:
        guard["stop"].set()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("HERMES_HQ_PUSH_RELAY_URL", "off")  # nothing here may reach a relay or Apple
    _reset()
    yield
    _reset()


class Apple:
    """Records what it is handed. ``hold`` makes the first send wait until the test lets it through; a request id in
    ``busy`` is refused once, as Apple does when it is briefly out of reach."""

    def __init__(self):
        self.sent, self.busy = [], set()
        self.hold = False
        self.entered, self.release = threading.Event(), threading.Event()
        self.error = Exception

    def send(self, device, item):
        if self.hold:
            self.hold = False
            self.entered.set()
            assert self.release.wait(5)
        if item.request in self.busy:
            self.busy.discard(item.request)
            raise self.error("503", "invented outage", True)
        self.sent.append((item.kind, item.request or item.session, item.settled))


def _plugin(tag: str, root: Path, monkeypatch, apple: Apple, clock=None):
    """A fresh copy of the add-on, as a reload makes one: new modules, the same data folder and the same phone."""
    plugin = _load(f"_test_hq_push_reload_{tag}", "__init__.py")
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(plugin.push, "data_dir", lambda: data)
    monkeypatch.setattr(plugin, "_profile", lambda: "otto")
    monkeypatch.setattr(plugin, "_sender", lambda profile: "Otto")
    monkeypatch.setattr(plugin.push, "RETRY_DELAYS", (1.5, 1.5, 1.5))
    monkeypatch.setattr(plugin.restart_guard, "INTERVAL", 60)
    monkeypatch.setattr(plugin.restart_guard.Sweeper, "sweep", lambda self: [])
    made = functools.partial(plugin.push.Dispatcher, sender_factory=lambda: apple,
                             **({"clock": clock} if clock else {}))
    monkeypatch.setattr(plugin.push, "Dispatcher", made)
    apple.error = plugin.push.DeliveryError
    for stub in ("_device_tools", "_tasks_tools", "_draft_tool", "_shopping_tools", "_travel_tools", "_ask_tool",
                 "_alert_tool", "_dashboard_skill", "_task_page_skill", "_goal_page_skill", "_html_page_skill",
                 "_job_names_note", "_desktop_theme", "_video_gen_guard", "_own_chats", "_page_previews",
                 "_short_titles", "_desktop_forward", "_gateway_logins", "_onepassword_allow", "_serve_warmup",
                 "_tasks_prep_job"):
        monkeypatch.setattr(plugin, stub, lambda *a, **kw: None)
    monkeypatch.setattr(plugin.clarify_context, "register", lambda ctx: None)
    store = plugin.push.Store(data / "devices.db")
    store.upsert(plugin.push.Device("phone-0001", "a" * 64, "production", plugin.push.TOPIC, "*", {}))
    unloaders = []
    plugin.register(types.SimpleNamespace(register_hook=lambda name, fn: None, on_unload=unloaders.append))
    assert len(unloaders) == 1
    return plugin, unloaders[0]


@pytest.fixture
def hermes(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "hermes_constants", types.SimpleNamespace(get_default_hermes_root=lambda: tmp_path))
    return tmp_path


def test_a_reload_sends_what_the_stopped_dispatcher_had_not(hermes, monkeypatch):
    baseline = {t.ident for t in threading.enumerate()}
    apple = Apple()
    first, unload = _plugin("queued_a", hermes, monkeypatch, apple)
    Push = first.push.Push
    old = first._dispatcher_for()

    apple.busy.add("r0")  # refused once: it waits in the retries
    old.submit(Push("approval", profile="otto", session="s-0", request="r0", text="ls"))
    assert _wait_until(lambda: len(old.retries) == 1)
    apple.hold = True     # the next one is being sent when the reload comes
    old.submit(Push("approval", profile="otto", session="s-1", request="r1", text="pwd"))
    assert apple.entered.wait(5)
    old.submit(Push("turnDone", profile="otto", session="s-2", text="Invented reply"))
    old.submit(Push("input", profile="otto", session="s-3", request="q3", ask="clarify", text="Which one?"))
    assert len(_threads(PUSH_THREAD, baseline)) == 1

    unload()
    assert old.submit(Push("approval", profile="otto", session="s-4", request="r4", text="id")) is True  # a late hook
    apple.release.set()
    assert _wait_until(lambda: not _threads(PUSH_THREAD, baseline)), "the stopped Dispatcher's thread is gone"
    assert apple.sent == [("approval", "r1", False)], "the one being sent is finished; the rest was not dropped"
    assert first.push.backlog_waiting(hermes / "data" / "devices.db")

    second, unload_second = _plugin("queued_b", hermes, monkeypatch, apple)
    assert second.push is not first.push
    expected = {("approval", "r0", False), ("approval", "r1", False), ("turnDone", "s-2", False),
                ("input", "q3", False), ("approval", "r4", False)}
    assert _wait_until(lambda: set(apple.sent) == expected), apple.sent
    assert len(apple.sent) == len(expected), "each exactly once"
    assert len(_threads(PUSH_THREAD, baseline)) == 1, "one delivery thread, not two"
    assert second._dispatcher_for() is not old and not second.push.backlog_waiting(hermes / "data" / "devices.db")
    unload_second()
    assert _wait_until(lambda: not _threads(PUSH_THREAD, baseline))


def test_reloads_keep_one_tasks_sync_thread_and_unload_stops_it(hermes, monkeypatch):
    baseline = {t.ident for t in threading.enumerate()}
    apple = Apple()
    for cycle in range(4):
        plugin, unload = _plugin(f"tasks_{cycle}", hermes, monkeypatch, apple)
        again, unload_again = _plugin(f"tasks_{cycle}_profile", hermes, monkeypatch, apple)  # a second profile
        assert len(_threads(TASKS_THREAD, baseline)) == 1
        unload()
        assert len(_threads(TASKS_THREAD, baseline)) == 1, "another profile still has the plugin loaded"
        unload_again()
        assert _wait_until(lambda: not _threads(TASKS_THREAD, baseline))
        assert not sys.__dict__["_hermes_hq_push_shared"]["task_syncs"]


def test_reloads_without_on_unload_keep_one_tasks_sync_thread(hermes, monkeypatch):
    baseline = {t.ident for t in threading.enumerate()}
    for cycle in range(4):
        plugin = _load(f"_test_hq_push_reload_legacy_{cycle}", "push.py")
        plugin.watch_tasks(hermes / "data", submit=lambda item: True)
    assert len(_threads(TASKS_THREAD, baseline)) == 1
    assert plugin.stop_tasks(timeout=2.0) == 1 and not _threads(TASKS_THREAD, baseline)


def test_an_unload_leaves_another_folders_tasks_sync_alone(hermes, monkeypatch, tmp_path_factory):
    """A worker another copy of the plugin started for another data folder is not this unload's to stop."""
    baseline = {t.ident for t in threading.enumerate()}
    other = _load("_test_hq_push_reload_other_folder", "push.py")
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    other.watch_tasks(elsewhere, submit=lambda item: True)
    plugin, unload = _plugin("other_folder", hermes, monkeypatch, Apple())
    assert len(_threads(TASKS_THREAD, baseline)) == 2
    unload()
    assert _wait_until(lambda: len(_threads(TASKS_THREAD, baseline)) == 1)
    time.sleep(0.2)
    assert len(_threads(TASKS_THREAD, baseline)) == 1, "the other folder's worker is still running"
    assert other.stop_tasks(elsewhere, timeout=2.0) == 1


def test_a_task_change_made_during_a_reload_is_sent_once_after_it(hermes, monkeypatch):
    baseline = {t.ident for t in threading.enumerate()}
    apple = Apple()
    first, unload = _plugin("pending_a", hermes, monkeypatch, apple)
    unload()
    assert _wait_until(lambda: not _threads(TASKS_THREAD, baseline))
    path = hermes / "data" / "tasks.db"
    with sqlite3.connect(path) as db:  # a revision nobody has pushed yet, its burst window already over
        db.execute("create table meta (key text primary key, value text not null)")
        db.executemany("insert into meta values (?, ?)", [("rev", "4"), ("push_rev", "3"), ("push_due", "1")])
    second, unload_second = _plugin("pending_b", hermes, monkeypatch, apple)
    assert _wait_until(lambda: ("tasks.changed", "", False) in apple.sent)
    time.sleep(1.3)  # one more pass of the worker
    assert apple.sent.count(("tasks.changed", "", False)) == 1
    with sqlite3.connect(path) as db:
        assert dict(db.execute("select key, value from meta"))["push_rev"] == "4"
    assert len(_threads(TASKS_THREAD, baseline)) == 1
    unload_second()


def _ask(plugin, **extra):
    payload = dict(kind="clarify", request_id="q1", session_key="agent:otto:local:dm:chat-a", platform="cli",
                   session_id="chat-a", prompt="Which one?", **extra)
    logins = plugin.gateway_logins
    return payload, (patch.object(logins, "_adapter_for", return_value=object()),
                     patch.object(logins, "_viewer_via", return_value=(True, "")),
                     patch.object(logins, "bridge_kinds", return_value=frozenset({"clarify"})))


def _held_question_over_a_reload(hermes, monkeypatch):
    """A question asked while its chat is on screen (so its alert is held), then a reload."""
    now = [1000.0]
    apple = Apple()
    baseline = {t.ident for t in threading.enumerate()}
    first, unload = _plugin("question_a", hermes, monkeypatch, apple, clock=lambda: now[0])
    first.push.set_viewing(hermes / "data", "mac-00001", "chat-a", "otto")
    payload, patches = _ask(first)
    with patches[0], patches[1], patches[2]:
        first.on_human_input_request(**payload)
    old = first._dispatcher_for()
    assert _wait_until(lambda: len(old.retries) == 1) and not apple.sent, "held while the chat is on screen"
    unload()
    assert _wait_until(lambda: not _threads(PUSH_THREAD, baseline)
                       and first.push.backlog_waiting(hermes / "data" / "devices.db"))
    second, unload_second = _plugin("question_b", hermes, monkeypatch, apple, clock=lambda: now[0])
    new = second._dispatcher_for()
    assert _wait_until(lambda: len(new.retries) == 1), "the held question went to the next Dispatcher"
    return second, new, apple, now, payload, unload_second


def _pass_time(plugin, dispatcher, now, apple):
    """The chat leaves the screen and the hold runs out; one more push makes the delivery thread look again."""
    plugin.push.clear_viewing(plugin.push.data_dir(), "mac-00001")
    now[0] += 30
    dispatcher.submit(plugin.push.Push("approval", profile="otto", session="s-9", request="r9", text="ls"))
    assert _wait_until(lambda: ("approval", "r9", False) in apple.sent and not dispatcher.retries)


def test_a_question_held_before_a_reload_alerts_once_after_it(hermes, monkeypatch):
    second, new, apple, now, payload, unload = _held_question_over_a_reload(hermes, monkeypatch)
    _pass_time(second, new, now, apple)
    assert apple.sent.count(("input", "q1", False)) == 1, apple.sent
    unload()


def test_a_question_answered_after_a_reload_never_alerts_and_is_withdrawn(hermes, monkeypatch):
    second, new, apple, now, payload, unload = _held_question_over_a_reload(hermes, monkeypatch)
    second.on_human_input_resolved(**payload)  # answered in the app, by the copy of the plugin loaded after the reload
    _pass_time(second, new, now, apple)
    assert ("input", "q1", False) not in apple.sent, "answered: its held alert must not go out"
    assert apple.sent.count(("input", "q1", True)) == 1, "and what the reload carried over lets it be withdrawn"
    unload()


def test_an_approval_asked_before_a_reload_is_withdrawn_after_it(hermes, monkeypatch):
    apple = Apple()
    first, unload = _plugin("approval_a", hermes, monkeypatch, apple)
    item = first.push.Push("approval", profile="otto", session="s-1", request="r1", text="ls")
    first.push.remember_approval(first._sent_approvals, {"command": "ls", "session_key": "k"}, item)
    unload()
    second, unload_second = _plugin("approval_b", hermes, monkeypatch, apple)
    settled = second.push.settled_push({"command": "ls", "session_key": "k"}, second._sent_approvals)
    assert settled is not None and settled.request == "r1" and settled.settled
    unload_second()


def test_every_copy_of_push_shares_the_read_dispatcher(hermes, monkeypatch):
    """The dashboard's read pushes go through ``_readers``: one Dispatcher per data folder however often push.py is
    loaded, so it needs no tear-down (and gets none: a route keeps using it after the plugin unloads)."""
    baseline = {t.ident for t in threading.enumerate()}
    root = hermes / "data"
    root.mkdir()
    readers, modules = [], []
    for cycle in range(3):
        module = _load(f"_test_hq_push_reload_reader_{cycle}", "push.py")
        modules.append(module)
        store = module.Store(root / "devices.db")
        store.upsert(module.Device("phone-0001", "a" * 64, "production", module.TOPIC, "*", {}))
        store.note_alerted("chat-a", "otto")
        module.set_viewing(root, f"mac-0000{cycle}", "chat-a", "otto")
        readers.append(module._readers[str(root)])
    try:
        assert modules[0]._readers is modules[2]._readers
        assert readers[0] is readers[1] is readers[2]
        assert len(_threads(PUSH_THREAD, baseline)) <= 1
    finally:
        modules[0]._readers.pop(str(root)).close(timeout=2.0)


def test_the_watch_api_has_no_worker_thread_to_tear_down():
    """Polls/streams are request-bound; only a bounded send task can outlive its HTTP wait."""
    import ast
    source = (HERE / "watch_api.py").read_text()
    for worker in ("threading.Thread(", "threading.Timer(", "call_later(", "run_in_executor("):
        assert worker not in source, worker
    tasks = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Attribute) and node.func.attr == "create_task"]
    assert len(tasks) == 1
    assert isinstance(tasks[0].args[0], ast.Call) and tasks[0].args[0].func.id == "_finish_send"
    assert "asyncio.timeout(MEMO_TTL)" in source
    assert "len(_inflight) >= MEMO_MAX" in source
