"""Thread lifecycle and reload-safety tests for hermes-hq-push (0.9.107).

Verifies that repeated plugin reloads (both with and without ``ctx.on_unload``) and multi-profile
loads in one process never leak ``hermes-hq-restart-guard``, ``hermes-hq-push-live``, or
``hermes-hq-push`` daemon threads.
"""
import importlib.util
import sys
import threading
import time
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _threads_named(name: str, *, exclude: set[int] = frozenset()) -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == name and t.is_alive() and t.ident not in exclude]


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _reset_process_state():
    guard = _load("_test_guard_reset", "restart_guard.py")
    guard.stop(timeout=2.0)
    sys.__dict__.pop("_hermes_hq_restart_guard_state", None)
    rt = sys.__dict__.pop("_hermes_hq_push_runtime", None)
    if isinstance(rt, dict):
        for bucket in ("live_feeds", "dispatchers"):
            for worker in list(rt.get(bucket, {}).values()):
                close = getattr(worker, "close", None)
                if callable(close):
                    close(timeout=2.0)
    for thread in _threads_named("hermes-hq-push-task-events"):
        thread._events_stop.set()
        thread.join(2.0)


@pytest.fixture(autouse=True)
def _clean_threads():
    _reset_process_state()
    yield
    _reset_process_state()


def test_restart_guard_reloads_without_unload_keep_one_thread(tmp_path, monkeypatch):
    """Even without ``on_unload``, re-importing restart_guard across reloads spawns at most 1 thread."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(time, "sleep", lambda *_a: None)

    for idx in range(6):
        mod = _load(f"_test_guard_reload_{idx}", "restart_guard.py")
        monkeypatch.setattr(mod, "INTERVAL", 60)
        monkeypatch.setattr(mod.Sweeper, "sweep", lambda self: [])
        mod.start(tmp_path, tmp_path / "data")

    live = _threads_named("hermes-hq-restart-guard")
    assert len(live) == 1

    # Stopping unconditionally exits the single guard thread cleanly.
    assert mod.stop(timeout=2.0) is True
    assert _wait_until(lambda: len(_threads_named("hermes-hq-restart-guard")) == 0)


def test_restart_guard_owner_refcount_and_unload(tmp_path, monkeypatch):
    """Multi-profile owners share one guard thread; stopping the last owner exits it, and reload restarts cleanly."""
    monkeypatch.setattr(sys, "platform", "darwin")
    g1 = _load("_test_guard_owner_1", "restart_guard.py")
    g2 = _load("_test_guard_owner_2", "restart_guard.py")
    for mod in (g1, g2):
        monkeypatch.setattr(mod, "INTERVAL", 60)
        monkeypatch.setattr(mod.Sweeper, "sweep", lambda self: [])

    o1, o2 = object(), object()
    release1 = g1.start(tmp_path, tmp_path / "data", owner=o1)
    release2 = g2.start(tmp_path, tmp_path / "data", owner=o2)
    assert len(_threads_named("hermes-hq-restart-guard")) == 1

    # Unloading one profile keeps the guard alive while another profile still owns it.
    assert release1() is False
    assert len(_threads_named("hermes-hq-restart-guard")) == 1

    # Unloading an unknown owner is a no-op.
    assert g2.stop(object()) is False
    assert len(_threads_named("hermes-hq-restart-guard")) == 1

    # Unloading the last profile stops the thread cleanly.
    assert release2() is True
    assert _wait_until(lambda: len(_threads_named("hermes-hq-restart-guard")) == 0)

    # A subsequent reload starts a fresh guard thread even immediately after non-blocking stop.
    o3 = object()
    g3 = _load("_test_guard_owner_3", "restart_guard.py")
    monkeypatch.setattr(g3, "INTERVAL", 60)
    monkeypatch.setattr(g3.Sweeper, "sweep", lambda self: [])
    g3.start(tmp_path, tmp_path / "data", owner=o3)
    assert len(_threads_named("hermes-hq-restart-guard")) == 1
    assert g3.stop(o3, timeout=2.0) is True
    assert _wait_until(lambda: len(_threads_named("hermes-hq-restart-guard")) == 0)


def test_live_feed_close_exits_thread_cleanly(tmp_path):
    push = _load("_test_push_live_close", "push.py")
    live = push.LiveFeed(lambda: push.Store(tmp_path / "devices.db"), sender_factory=lambda: None)
    live.step("terminal", {"command": "echo ok"}, "s-1", "otto")
    assert _wait_until(lambda: live.thread is not None and live.thread.is_alive())

    live.close(timeout=2.0)
    assert not live.thread.is_alive()

    # Post-close items do not respawn the thread.
    live.step("terminal", {"command": "echo after"}, "s-1", "otto")
    assert not live.thread.is_alive()


def test_dispatcher_close_exits_thread_cleanly(tmp_path):
    push = _load("_test_push_disp_close", "push.py")
    dispatcher = push.Dispatcher(push.Store(tmp_path / "devices.db"), sender_factory=lambda: None)
    dispatcher.submit(push.Push(kind="approval", profile="otto", session="s-1", request="req-1", text="ls"))
    assert _wait_until(lambda: dispatcher.thread is not None and dispatcher.thread.is_alive())

    dispatcher.close(timeout=2.0)
    assert not dispatcher.thread.is_alive()

    # Post-close submissions do not respawn the thread.
    dispatcher.submit(push.Push(kind="approval", profile="otto", session="s-1", request="req-2", text="pwd"))
    assert not dispatcher.thread.is_alive()


def _load_plugin_fresh(tag: str, tmp_path: Path, monkeypatch):
    plugin = _load(f"_test_hq_push_pkg_{tag}", "__init__.py")
    monkeypatch.setattr(plugin.push, "data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(plugin.push, "sender_from_env", lambda: None)
    monkeypatch.setattr(plugin.restart_guard, "INTERVAL", 60)
    monkeypatch.setattr(plugin.restart_guard.Sweeper, "sweep", lambda self: [])
    # Keep side-effect installers out of the test process; exercise the real thread-spawning paths.
    for stub in (
        "_device_tools", "_tasks_tools", "_draft_tool", "_shopping_tools", "_travel_tools",
        "_ask_tool", "_alert_tool", "_dashboard_skill", "_task_page_skill", "_goal_page_skill",
        "_html_page_skill", "_job_names_note", "_desktop_theme", "_video_gen_guard", "_own_chats", "_page_previews",
        "_short_titles", "_desktop_forward", "_gateway_logins", "_onepassword_allow",
        "_serve_warmup", "_tasks_prep_job",
    ):
        monkeypatch.setattr(plugin, stub, lambda *a, **kw: None)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    plugin.push.Store(tmp_path / "data" / "devices.db")
    return plugin


def test_plugin_reloads_with_on_unload_leak_zero_threads(tmp_path, monkeypatch):
    """Simulates repeated forced plugin reloads (unload -> re-import -> register -> activity)."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(
        sys.modules,
        "hermes_constants",
        types.SimpleNamespace(get_default_hermes_root=lambda: tmp_path),
    )
    baseline = {t.ident for t in threading.enumerate()}

    for cycle in range(5):
        plugin = _load_plugin_fresh(f"unload_{cycle}", tmp_path, monkeypatch)
        unloaders = []
        ctx = types.SimpleNamespace(
            register_hook=lambda name, fn: None,
            on_unload=lambda cb: unloaders.append(cb),
        )
        plugin.register(ctx)
        assert len(unloaders) == 1

        # Trigger both LiveFeed and Dispatcher daemon threads during the load cycle.
        plugin._live().step("terminal", {"command": "ls"}, f"s-{cycle}", "otto")
        plugin._dispatcher_for().submit(
            plugin.push.Push(kind="approval", profile="otto", session=f"s-{cycle}", request=f"r-{cycle}", text="ls")
        )

        assert _wait_until(lambda: len(_threads_named("hermes-hq-restart-guard", exclude=baseline)) == 1)
        assert _wait_until(lambda: len(_threads_named("hermes-hq-push-live", exclude=baseline)) == 1)
        assert _wait_until(lambda: len(_threads_named("hermes-hq-push", exclude=baseline)) == 1)
        assert len(_threads_named("hermes-hq-push-task-events", exclude=baseline)) == 1

        for cb in reversed(unloaders):
            cb()

        assert _wait_until(lambda: len(_threads_named("hermes-hq-restart-guard", exclude=baseline)) == 0)
        assert _wait_until(lambda: len(_threads_named("hermes-hq-push-live", exclude=baseline)) == 0)
        assert _wait_until(lambda: len(_threads_named("hermes-hq-push", exclude=baseline)) == 0)
        assert _wait_until(lambda: len(_threads_named("hermes-hq-push-task-events", exclude=baseline)) == 0)


def test_plugin_reloads_without_on_unload_cap_threads_at_one(tmp_path, monkeypatch):
    """Simulates repeated reloads on older Hermes (no ``ctx.on_unload``) or multi-profile loads."""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(
        sys.modules,
        "hermes_constants",
        types.SimpleNamespace(get_default_hermes_root=lambda: tmp_path),
    )
    baseline = {t.ident for t in threading.enumerate()}

    for cycle in range(5):
        plugin = _load_plugin_fresh(f"legacy_{cycle}", tmp_path, monkeypatch)
        ctx = types.SimpleNamespace(register_hook=lambda name, fn: None)
        plugin.register(ctx)
        plugin._live().step("terminal", {"command": "ls"}, f"s-{cycle}", "otto")
        plugin._dispatcher_for().submit(
            plugin.push.Push(kind="approval", profile="otto", session=f"s-{cycle}", request=f"r-{cycle}", text="ls")
        )

    assert _wait_until(lambda: len(_threads_named("hermes-hq-restart-guard", exclude=baseline)) == 1)
    assert _wait_until(lambda: len(_threads_named("hermes-hq-push-live", exclude=baseline)) == 1)
    assert _wait_until(lambda: len(_threads_named("hermes-hq-push", exclude=baseline)) == 1)
    assert len(_threads_named("hermes-hq-push-task-events", exclude=baseline)) == 1
