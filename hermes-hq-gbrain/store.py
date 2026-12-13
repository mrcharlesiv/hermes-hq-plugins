"""Per-profile settings store and pure helpers for hermes-hq-gbrain (Beta 0.1.0).

Use Hermes's per-profile plugin settings, with the original gbrain-hq JSON
file as a fallback for older hosts and profiles.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

PLUGIN_ID = "hermes-hq-gbrain"
PLUGIN_VERSION = "0.1.0-beta.2"
PLUGIN_LABEL = "GBrain (Beta)"
_SETTINGS_LOCK = threading.Lock()

DEFAULTS: Dict[str, Any] = {
    "enabled": True,
    "allow_writes": False,
    "auto_recall": False,
    "gbrain_bin": "",
    "brain_dir": "",
    "max_results": 8,
}

_LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-]{36,}")
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")
_SAID_SECRET_RE = re.compile(
    r"\b(password|passcode|passwd|passphrase|api[_ ]?key|secret|token)(\s*(?:is\s*[:=]?|[:=])\s*)\S+",
    re.I,
)


def mask_secrets(text: str) -> str:
    """Redact obvious tokens, API keys, and passwords from snippets shown to models or UI."""
    if not text:
        return ""
    out = _SK_TOKEN_RE.sub("[hidden]", str(text))

    def _tok(match: re.Match[str]) -> str:
        val = match.group(0)
        looks_secret = bool(re.search(r"\d", val) and re.search(r"[A-Za-z]", val) and val.count("-") < 4)
        return "[hidden]" if looks_secret else val

    out = _LONG_TOKEN_RE.sub(_tok, out)
    out = _SAID_SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + "[hidden]", out)
    return out


def hermes_home() -> Path:
    # On a shared gateway HERMES_HOME is the launch profile. A request for a
    # different bot uses a context-local override, even in a FastAPI worker.
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        pass
    else:
        return Path(get_hermes_home())
    raw = os.environ.get("HERMES_HOME") or ""
    if raw.strip():
        return Path(raw).expanduser()
    return Path.home() / ".hermes"


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def _coerce_int(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _coerce_path_str(value: Any) -> str:
    s = str(value or "").strip()
    if any(ch in s for ch in ("\x00", "\n", "\r")):
        return ""
    return s[:400]


def normalize_settings(raw: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    src = raw if isinstance(raw, Mapping) else {}
    enabled = _coerce_bool(src.get("enabled"), DEFAULTS["enabled"])
    return {
        "enabled": enabled,
        "allow_writes": enabled and _coerce_bool(src.get("allow_writes"), DEFAULTS["allow_writes"]),
        "auto_recall": enabled and _coerce_bool(src.get("auto_recall"), DEFAULTS["auto_recall"]),
        "gbrain_bin": _coerce_path_str(src.get("gbrain_bin")),
        "brain_dir": _coerce_path_str(src.get("brain_dir")),
        "max_results": _coerce_int(src.get("max_results"), DEFAULTS["max_results"], 1, 30),
    }


class GBrainStore:
    """Profile-local permissions shared between Hermes and the HQ dashboard."""

    def __init__(self, base_dir: Optional[Path] = None) -> None:
        self._use_hermes_config = base_dir is None
        self.base_dir = Path(base_dir) if base_dir is not None else (hermes_home() / "gbrain-hq")
        self.settings_path = self.base_dir / "settings.json"

    def get_settings(self) -> Dict[str, Any]:
        data = {}
        try:
            if self.settings_path.is_file():
                data = json.loads(self.settings_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Invalid GBrain settings")
        except (OSError, ValueError):
            data = {"enabled": False}
        if self._use_hermes_config:
            try:
                from hermes_cli.config import load_config_readonly
            except ImportError:
                pass
            else:
                # Hermes's own plugin settings editor writes here. Honor its
                # changes even on profiles with an earlier HQ settings file.
                config = load_config_readonly() or {}
                entry = config
                for key in ("plugins", "entries", PLUGIN_ID):
                    entry = entry.get(key) if isinstance(entry, Mapping) else None
                settings = entry.get("settings", entry.get("config")) if isinstance(entry, Mapping) else None
                if isinstance(settings, Mapping):
                    data.update(settings)
        return normalize_settings(data)

    def update_settings(self, patch: Mapping[str, Any]) -> Dict[str, Any]:
        with _SETTINGS_LOCK:
            return self._update_settings(patch)

    def _update_settings(self, patch: Mapping[str, Any]) -> Dict[str, Any]:
        current = self.get_settings()
        for key in DEFAULTS:
            if key in patch and patch[key] is not None:
                current[key] = patch[key]
        cleaned = normalize_settings(current)
        if self._use_hermes_config:
            try:
                from hermes_cli.plugins_state import save_plugin_setting
            except ImportError:
                pass
            else:
                # Respect managed keys and the host's cross-process config lock.
                # Persist the off state before clearing any dependent grants.
                for key in DEFAULTS:
                    if key in patch or (not cleaned["enabled"] and key in ("allow_writes", "auto_recall")):
                        save_plugin_setting(PLUGIN_ID, (key,), cleaned[key])
                return self.get_settings()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".json", dir=str(self.base_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(cleaned, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(tmp, self.settings_path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return cleaned
