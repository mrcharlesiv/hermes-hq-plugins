"""Tests for video_gen_guard.py (hermes-hq-push 0.9.108).

Verifies the runtime guard against both synthetic Hermes shapes and the real Hermes checkout
(``HERMES_AGENT``, defaulting to ``~/.hermes/hermes-agent``).
"""
import importlib.util
import os
import sys
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
HERMES = os.environ.get("HERMES_AGENT", os.path.expanduser("~/.hermes/hermes-agent"))
if HERMES not in sys.path:
    sys.path.insert(0, HERMES)


def _fresh_guard():
    spec = importlib.util.spec_from_file_location("video_gen_guard_under_test", HERE / "video_gen_guard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_needs_patch_detection():
    guard = _fresh_guard()

    unpatched = """
def _resolve_active_provider():
    try:
        registry_mod, ensure_discovered = _discovered_registry()
        provider = registry_mod.get_active_provider()
        if provider is None:
            ensure_discovered(force=True)
            provider = registry_mod.get_active_provider()
        return provider
    except Exception:
        return None
"""
    assert guard._needs_patch(unpatched) is True

    fixed_tree_changed = """
def _resolve_active_provider():
    registry_mod, ensure_discovered, manager = _discovered_registry()
    provider = registry_mod.get_active_provider()
    if provider is None and manager.tree_changed():
        ensure_discovered(force=True)
        provider = registry_mod.get_active_provider()
    return provider
"""
    assert guard._needs_patch(fixed_tree_changed) is False

    fixed_list_providers = """
def _resolve_active_provider():
    registry_mod, ensure_discovered = _discovered_registry()
    provider = registry_mod.get_active_provider()
    if provider is None and not registry_mod.list_providers():
        ensure_discovered(force=True)
        provider = registry_mod.get_active_provider()
    return provider
"""
    assert guard._needs_patch(fixed_list_providers) is False

    fixed_no_force = """
def _resolve_active_provider():
    registry_mod, _ = _discovered_registry()
    return registry_mod.get_active_provider()
"""
    assert guard._needs_patch(fixed_no_force) is False


def test_install_steps_aside_when_upstream_already_fixed(monkeypatch):
    guard = _fresh_guard()

    def already_fixed():
        return None

    fake_vgt = types.ModuleType("tools.video_generation_tool")
    fake_vgt._resolve_active_provider = already_fixed
    monkeypatch.setitem(sys.modules, "tools.video_generation_tool", fake_vgt)

    assert guard.install() == "not needed"
    assert fake_vgt._resolve_active_provider is already_fixed


def test_install_stops_reload_loop_on_real_hermes_and_allows_single_refresh_on_tree_change(tmp_path, monkeypatch):
    """Against the real Hermes checkout: stops repeated PluginManager.unload() on schema builds."""
    vgt = pytest.importorskip("tools.video_generation_tool")
    plugins_mod = pytest.importorskip("hermes_cli.plugins")
    video_gen_registry = pytest.importorskip("agent.video_gen_registry")
    yaml = pytest.importorskip("hermes_yaml")

    guard = _fresh_guard()
    original = vgt._resolve_active_provider
    # Unwrap if an earlier test in the same pytest process already installed the guard.
    raw = getattr(original, "__wrapped__", original)
    monkeypatch.setattr(vgt, "_resolve_active_provider", raw)

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"plugins": {"enabled": []}}), encoding="utf-8")
    empty_bundled = tmp_path / "bundled"
    empty_bundled.mkdir()
    monkeypatch.setattr(plugins_mod, "get_bundled_plugins_dir", lambda: empty_bundled)

    video_gen_registry._reset_for_tests()
    plugins_mod._reset_plugin_managers_for_tests()
    try:
        # Install the guard (or verify it steps aside if this Hermes checkout already has the upstream fix).
        first = guard.install()
        assert first in ("installed", "not needed")
        if first == "installed":
            assert guard.install() == "already"

        unload_calls = 0
        orig_unload = plugins_mod.PluginManager.unload

        def counting_unload(self, *args, **kwargs):
            nonlocal unload_calls
            unload_calls += 1
            return orig_unload(self, *args, **kwargs)

        monkeypatch.setattr(plugins_mod.PluginManager, "unload", counting_unload)

        # Repeated dynamic schema builds with no configured video provider must not unload/reload plugins.
        for _ in range(5):
            schema = vgt._build_dynamic_video_schema()
            assert sorted(schema["parameters"]["properties"]) == ["prompt"]
        assert unload_calls == 0

        # Editing plugins.enabled triggers at most one refresh, then stays quiet.
        (tmp_path / "config.yaml").write_text(
            yaml.safe_dump({"plugins": {"enabled": ["nonexistent-video-plugin"]}}),
            encoding="utf-8",
        )
        for _ in range(5):
            schema = vgt._build_dynamic_video_schema()
            assert sorted(schema["parameters"]["properties"]) == ["prompt"]
        assert unload_calls == 1
    finally:
        plugins_mod._reset_plugin_managers_for_tests()
        video_gen_registry._reset_for_tests()


def test_guarded_resolver_on_older_hermes_without_tree_changed(monkeypatch):
    """On older Hermes builds whose PluginManager lacks tree_changed(), never force-reload on a miss."""
    guard = _fresh_guard()
    calls = []

    class OldManager:
        _discovered = True

    def ensure(force=False):
        calls.append(force)
        return OldManager()

    class Registry:
        @staticmethod
        def get_active_provider():
            return None

    fake_vgt = types.ModuleType("tools.video_generation_tool")
    fake_vgt._discovered_registry = lambda: (Registry, ensure)

    def unpatched():
        registry_mod, ensure_discovered = fake_vgt._discovered_registry()
        provider = registry_mod.get_active_provider()
        if provider is None:
            ensure_discovered(force=True)
            provider = registry_mod.get_active_provider()
        return provider

    fake_vgt._resolve_active_provider = unpatched
    monkeypatch.setitem(sys.modules, "tools.video_generation_tool", fake_vgt)

    assert guard.install() == "installed"
    assert guard.install() == "already"

    for _ in range(5):
        assert fake_vgt._resolve_active_provider() is None
    assert [c for c in calls if c] == []


def test_guarded_resolver_skips_refresh_inside_plugin_load_worker(monkeypatch):
    """Re-entrant schema builds from a plugin load worker never call force=True."""
    guard = _fresh_guard()
    calls = []

    class ChangedManager:
        _discovered = True
        tree_signature = ("sig-0",)

        @staticmethod
        def tree_changed():
            return True

    def ensure(force=False):
        calls.append(force)
        return ChangedManager()

    class Registry:
        @staticmethod
        def get_active_provider():
            return None

    fake_vgt = types.ModuleType("tools.video_generation_tool")
    fake_vgt._discovered_registry = lambda: (Registry, ensure)

    def unpatched():
        registry_mod, ensure_discovered = fake_vgt._discovered_registry()
        provider = registry_mod.get_active_provider()
        if provider is None:
            ensure_discovered(force=True)
            provider = registry_mod.get_active_provider()
        return provider

    fake_vgt._resolve_active_provider = unpatched
    monkeypatch.setitem(sys.modules, "tools.video_generation_tool", fake_vgt)
    monkeypatch.setattr(guard, "_in_load_worker", lambda: True)

    assert guard.install() == "installed"
    assert fake_vgt._resolve_active_provider() is None
    assert [c for c in calls if c] == []
