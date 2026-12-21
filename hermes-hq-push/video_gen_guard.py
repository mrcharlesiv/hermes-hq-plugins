"""Stops ``video_generate`` from forcing a full plugin unload/reload on every turn.

Hermes's ``tools/video_generation_tool.py::_resolve_active_provider()`` runs on every
``_build_dynamic_video_schema()`` call (every tool-list build) and calls
``_ensure_plugins_discovered(force=True)`` whenever ``video_gen_registry.get_active_provider()``
returns ``None`` — including when no ``video_gen.provider`` is configured (0 or 2+ available
backends) or when a configured provider is unregistered. In long-lived gateways that unloads and
re-imports every plugin on every turn, stalling the event loop and repeatedly re-wiring adapters.

Until upstream Hermes fixes this, ``install()`` replaces
``tools.video_generation_tool._resolve_active_provider`` once per process so forced rediscovery
runs only when a live ``PluginManager`` has already discovered once and its plugin tree/config
changed since the last sweep (``manager.tree_changed()``), serialized behind a lock and skipped
inside plugin load workers. When Hermes already gates rediscovery (or removes ``force=True``),
``install()`` leaves Hermes untouched (``"not needed"``).
"""
import importlib
import inspect
import logging
import threading

log = logging.getLogger("hermes-hq-push")

MARK = "_hermes_hq_video_gen_guard"
_refresh_lock = threading.Lock()


def _in_load_worker() -> bool:
    try:
        from hermes_cli.plugins_loader import in_plugin_load_worker
        return bool(in_plugin_load_worker())
    except Exception:
        return False


def _should_refresh(manager) -> bool:
    return (
        manager is not None
        and getattr(manager, "_discovered", False)
        and getattr(manager, "tree_signature", None) is not None
        and callable(getattr(manager, "tree_changed", None))
        and not _in_load_worker()
        and bool(manager.tree_changed())
    )


def _needs_patch(source: str) -> bool:
    """True when Hermes's ``_resolve_active_provider`` still unconditionally calls ``force=True`` on a miss."""
    if "force=True" not in source:
        return False
    if any(token in source for token in ("tree_changed", "_should_refresh", "list_providers")):
        return False
    return "if provider is None:" in source


def install() -> str:
    """Wrap ``tools.video_generation_tool._resolve_active_provider`` once per process.

    Returns ``"installed"``, ``"already"``, ``"not needed"`` (Hermes already fixed it), or
    ``"absent"`` (no video_generation_tool or unexpected shape).
    """
    try:
        vgt = importlib.import_module("tools.video_generation_tool")
    except Exception:
        return "absent"
    original = getattr(vgt, "_resolve_active_provider", None)
    if not callable(original):
        return "absent"
    if getattr(original, MARK, False):
        return "already"
    try:
        source = inspect.getsource(original)
    except (OSError, TypeError):
        return "absent"
    if not _needs_patch(source):
        return "not needed"
    if not callable(getattr(vgt, "_discovered_registry", None)):
        return "absent"

    def _resolve_active_provider():
        try:
            discovered = vgt._discovered_registry()
            registry_mod, ensure_discovered = discovered[0], discovered[1]
            manager = discovered[2] if len(discovered) > 2 else ensure_discovered()
            provider = registry_mod.get_active_provider()
            if provider is None and _should_refresh(manager):
                with _refresh_lock:
                    provider = registry_mod.get_active_provider()
                    if provider is None and _should_refresh(manager):
                        ensure_discovered(force=True)
                        provider = registry_mod.get_active_provider()
            return provider
        except Exception as exc:
            log.debug("hermes-hq-push: video_gen provider resolution failed: %s", exc)
            return None

    setattr(_resolve_active_provider, MARK, True)
    _resolve_active_provider.__wrapped__ = original
    _resolve_active_provider.__doc__ = original.__doc__
    vgt._resolve_active_provider = _resolve_active_provider
    return "installed"
