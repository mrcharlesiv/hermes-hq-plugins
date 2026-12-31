"""Stripe Link wallet setup for Hermes HQ's Passwords & Cards page.

Runs on Hermes's computer and exposes a thin, token-blind HTTP API under
``/api/plugins/hermes-hq-push/vault/link``:

  GET    .../vault/link               status (cli/plugin/mcp/auth + brand/last4 cards only)
  POST   .../vault/link/connect       start install/configure/device-login job -> {job, state}
  GET    .../vault/link/connect/<id>  installing -> configuring -> authorize(url, phrase) -> done | failed
  POST   .../vault/link/add-card      {ok, url} (validated https://*.link.com manage/add-card URL)
  DELETE .../vault/link               disconnect (link-cli auth logout)

Security invariants:
- Access tokens, refresh tokens, credential paths, and raw card numbers NEVER appear in any
  response or log line.
- Every URL returned to the app is strictly validated as ``https://link.com`` or
  ``https://*.link.com``.
- Subprocesses always run with explicit argv lists (never ``shell=True``) and a PATH that works
  under launchd's minimal environment.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger("hermes-hq-push.link_wallet")

MANAGE_URL = "https://app.link.com/settings/payment-methods"
_JOB_TTL_S = 15 * 60
_MAX_JOBS = 32
_AUTH_POLL_TIMEOUT_S = 300.0
_AUTH_POLL_INTERVAL_S = 2.0


class LinkWalletError(Exception):
    def __init__(self, detail: str, *, code: str = "failed", status_code: int = 400):
        super().__init__(detail)
        self.detail = detail
        self.code = code
        self.status_code = status_code


@dataclass
class _ConnectJob:
    id: str
    state: str = "installing"  # installing | configuring | authorize | done | failed
    verification_url: str = ""
    phrase: str = ""
    cards: list[dict[str, Any]] = field(default_factory=list)
    detail: str = ""
    code: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    cancelled: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"job": self.id, "state": self.state}
        if self.state == "authorize":
            out["verification_url"] = self.verification_url
            out["phrase"] = self.phrase
        elif self.state == "done":
            out["cards"] = list(self.cards)
            out["manage_url"] = MANAGE_URL
        elif self.state == "failed":
            out["detail"] = self.detail or "Could not connect Link."
            out["code"] = self.code or "failed"
        return out


_LOCK = threading.Lock()
_JOBS: dict[str, _ConnectJob] = {}


def status() -> dict[str, Any]:
    """Capability flag reported by hermes-hq-push's /status endpoint."""
    return {"linkWallet": True}


def _hermes_home(data_dir: Path | None = None) -> Path:
    if data_dir is not None:
        for p in (data_dir, *data_dir.parents):
            if (p / "config.yaml").is_file():
                return p
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home)
    return Path.home() / ".hermes"


def _search_path(home: Path | None = None) -> str:
    h = home or _hermes_home()
    parts: list[str] = [str(Path.home() / ".local/bin")]
    tools_dir = h / "tools"
    if tools_dir.is_dir():
        for bin_dir in sorted(tools_dir.glob("node-*/bin"), reverse=True):
            parts.append(str(bin_dir))
    for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if extra not in parts:
            parts.append(extra)
    if env_path := os.environ.get("PATH", ""):
        parts.append(env_path)
    return os.pathsep.join(parts)


def _find_bin(name: str, home: Path | None = None) -> str | None:
    if name == "link-cli":
        override = os.environ.get("LINK_CLI_BIN", "").strip()
        if override:
            return override
    return shutil.which(name, path=_search_path(home))


def _validate_link_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        return ""
    if host == "link.com" or host.endswith(".link.com"):
        return raw
    return ""


def _run_cmd(argv: list[str], *, home: Path | None = None, timeout: float = 30.0) -> tuple[int, str, str]:
    env = {**os.environ, "PATH": _search_path(home), "NO_UPDATE_NOTIFIER": "1"}
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError:
        return 127, "", f"{argv[0]} not found"
    except subprocess.TimeoutExpired:
        return 124, "", "command timed out"


def _parse_json_first(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    if isinstance(parsed, list):
        parsed = parsed[0] if parsed else {}
    return parsed if isinstance(parsed, dict) else {}


def _sanitize_cards(raw_stdout: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(raw_stdout or "[]")
    except (ValueError, TypeError):
        return []
    rows = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
    cards: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip()
        details = item.get("card_details") if isinstance(item.get("card_details"), dict) else {}
        brand = str(details.get("brand") or "").strip().lower()
        last4 = str(details.get("last4") or "").strip()
        if not cid or not last4:
            continue
        cards.append({
            "id": cid,
            "brand": brand or "card",
            "last4": last4[-4:],
            "is_default": bool(item.get("is_default")),
        })
    cards.sort(key=lambda c: (not c["is_default"], c["brand"], c["last4"]))
    return cards


def _read_config(home: Path) -> dict[str, Any]:
    cfg_path = home / "config.yaml"
    if not cfg_path.is_file():
        return {}
    try:
        import yaml  # type: ignore[import-untyped]
        data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        try:
            from ruamel.yaml import YAML  # type: ignore[import-untyped]
            data = YAML().load(cfg_path.read_text(encoding="utf-8"))
            return dict(data) if isinstance(data, dict) else {}
        except Exception:
            return {}


def _config_flags(home: Path) -> tuple[bool, bool]:
    """Return ``(plugin_enabled, mcp_configured)`` from config.yaml."""
    cfg = _read_config(home)
    plugins = cfg.get("plugins") if isinstance(cfg.get("plugins"), dict) else {}
    enabled_list = plugins.get("enabled") if isinstance(plugins.get("enabled"), list) else []
    plugin_enabled = "link-card-fill" in [str(x) for x in enabled_list]
    mcp_servers = cfg.get("mcp_servers") if isinstance(cfg.get("mcp_servers"), dict) else {}
    link_mcp = mcp_servers.get("link-cli") if isinstance(mcp_servers.get("link-cli"), dict) else None
    mcp_configured = bool(link_mcp and link_mcp.get("enabled", True) is not False and link_mcp.get("command"))
    return plugin_enabled, mcp_configured


def _cli_js_path(cli_bin: str) -> str | None:
    """Resolve the underlying @stripe/link-cli/dist/cli.js path so launchd can run it with absolute node."""
    try:
        resolved = Path(cli_bin).resolve()
        if resolved.suffix == ".js" and resolved.is_file():
            return str(resolved)
    except OSError:
        pass
    candidate = Path.home() / ".local/lib/node_modules/@stripe/link-cli/dist/cli.js"
    return str(candidate) if candidate.is_file() else None


def _ensure_config(home: Path, cli_bin: str) -> None:
    """Ensure mcp_servers.link-cli (using absolute node) and plugins.enabled link-card-fill are configured."""
    cfg_path = home / "config.yaml"
    if not cfg_path.is_file():
        return
    node_bin = _find_bin("node", home)
    cli_js = _cli_js_path(cli_bin)
    try:
        from ruamel.yaml import YAML  # type: ignore[import-untyped]
        y = YAML()
        y.preserve_quotes = True
        data = y.load(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        changed = False
        mcp = data.get("mcp_servers")
        if mcp is None:
            mcp = {}
            data["mcp_servers"] = mcp
        if isinstance(mcp, dict):
            desired = (
                {"command": node_bin, "args": [cli_js, "--mcp"], "enabled": True}
                if node_bin and cli_js
                else {"command": cli_bin, "args": ["--mcp"], "enabled": True}
            )
            cur = mcp.get("link-cli")
            if not isinstance(cur, dict) or cur.get("command") != desired["command"] or cur.get("enabled") is False:
                mcp["link-cli"] = desired
                changed = True
        if (home / "plugins/link-card-fill/plugin.yaml").is_file():
            plugins = data.get("plugins")
            if plugins is None:
                plugins = {}
                data["plugins"] = plugins
            if isinstance(plugins, dict):
                enabled = plugins.get("enabled")
                if isinstance(enabled, list) and "link-card-fill" not in [str(x) for x in enabled]:
                    enabled.append("link-card-fill")
                    changed = True
        if changed:
            tmp = cfg_path.with_suffix(".yaml.tmp-link")
            with tmp.open("w", encoding="utf-8") as fh:
                y.dump(data, fh)
            os.replace(tmp, cfg_path)
    except Exception:
        log.debug("link_wallet: could not update config.yaml", exc_info=True)


def _fetch_auth_and_cards(cli_bin: str, home: Path) -> tuple[bool, list[dict[str, Any]]]:
    rc, out, _err = _run_cmd([cli_bin, "auth", "status", "--format", "json"], home=home, timeout=15.0)
    if rc != 0:
        return False, []
    info = _parse_json_first(out)
    if not bool(info.get("authenticated")):
        return False, []
    rc_pm, out_pm, _ = _run_cmd([cli_bin, "payment-methods", "list", "--format", "json"], home=home, timeout=15.0)
    cards = _sanitize_cards(out_pm) if rc_pm == 0 else []
    return True, cards


def state(data_dir: Path | None = None) -> dict[str, Any]:
    """Read current Link wallet readiness and connected card summaries (brand + last4 only)."""
    home = _hermes_home(data_dir)
    cli_bin = _find_bin("link-cli", home)
    plugin_enabled, mcp_configured = _config_flags(home)
    cli_version = ""
    authenticated = False
    cards: list[dict[str, Any]] = []
    if cli_bin:
        rc_v, out_v, _ = _run_cmd([cli_bin, "--version"], home=home, timeout=10.0)
        if rc_v == 0:
            for line in out_v.splitlines():
                line = line.strip()
                if line and line[0].isdigit():
                    cli_version = line
                    break
        authenticated, cards = _fetch_auth_and_cards(cli_bin, home)
    return {
        "supported": True,
        "cli_installed": bool(cli_bin),
        "cli_version": cli_version,
        "plugin_enabled": plugin_enabled,
        "mcp_configured": mcp_configured,
        "authenticated": authenticated,
        "cards": cards,
        "manage_url": MANAGE_URL,
        "can_install": bool(cli_bin or _find_bin("npm", home)),
    }


def _purge_old_jobs_locked() -> None:
    now = time.time()
    stale = [
        jid for jid, j in _JOBS.items()
        if j.state in ("done", "failed") and (now - j.updated_at) > _JOB_TTL_S
    ]
    for jid in stale:
        _JOBS.pop(jid, None)
    while len(_JOBS) >= _MAX_JOBS:
        oldest = min(_JOBS.values(), key=lambda j: j.created_at)
        _JOBS.pop(oldest.id, None)


def _update_job(job_obj: _ConnectJob, **fields: Any) -> None:
    with _LOCK:
        for k, v in fields.items():
            setattr(job_obj, k, v)
        job_obj.updated_at = time.time()


def _run_connect_job(job_obj: _ConnectJob, home: Path, client_name: str) -> None:
    try:
        cli_bin = _find_bin("link-cli", home)
        if not cli_bin:
            _update_job(job_obj, state="installing")
            npm_bin = _find_bin("npm", home)
            if not npm_bin:
                _update_job(
                    job_obj,
                    state="failed",
                    code="no_npm",
                    detail="Node.js / npm is not installed on Hermes's computer. Install Node.js, then try again.",
                )
                return
            prefix = str(Path.home() / ".local")
            rc, _out, err = _run_cmd(
                [npm_bin, "install", "-g", "--prefix", prefix, "@stripe/link-cli@latest"],
                home=home,
                timeout=180.0,
            )
            if rc != 0:
                _update_job(
                    job_obj,
                    state="failed",
                    code="install_failed",
                    detail=f"Could not install @stripe/link-cli: {(err or 'npm install failed').strip()[-200:]}",
                )
                return
            cli_bin = _find_bin("link-cli", home)
            if not cli_bin:
                _update_job(
                    job_obj,
                    state="failed",
                    code="install_missing",
                    detail="@stripe/link-cli installed but link-cli was not found on PATH.",
                )
                return

        if job_obj.cancelled:
            return

        _update_job(job_obj, state="configuring")
        _ensure_config(home, cli_bin)

        authed, cards = _fetch_auth_and_cards(cli_bin, home)
        if authed:
            _update_job(job_obj, state="done", cards=cards)
            return

        rc_login, out_login, err_login = _run_cmd(
            [
                cli_bin, "auth", "login",
                "--client-name", client_name or "Hermes Agent",
                "--no-financial-insights",
                "--format", "json",
            ],
            home=home,
            timeout=30.0,
        )
        if rc_login != 0:
            _update_job(
                job_obj,
                state="failed",
                code="login_failed",
                detail=(err_login or out_login or "Could not start Link login.").strip()[-240:],
            )
            return

        login_data = _parse_json_first(out_login)
        url = _validate_link_url(str(login_data.get("verification_url") or ""))
        phrase = str(login_data.get("phrase") or "").strip()
        if not url or not phrase:
            _update_job(
                job_obj,
                state="failed",
                code="bad_login_response",
                detail="Link CLI did not return a valid approval URL and confirmation phrase.",
            )
            return

        _update_job(job_obj, state="authorize", verification_url=url, phrase=phrase)

        deadline = time.monotonic() + _AUTH_POLL_TIMEOUT_S
        while time.monotonic() < deadline and not job_obj.cancelled:
            time.sleep(_AUTH_POLL_INTERVAL_S)
            if job_obj.cancelled:
                return
            rc_st, out_st, _ = _run_cmd([cli_bin, "auth", "status", "--format", "json"], home=home, timeout=15.0)
            if rc_st != 0:
                continue
            st = _parse_json_first(out_st)
            if bool(st.get("authenticated")):
                _, final_cards = _fetch_auth_and_cards(cli_bin, home)
                _update_job(job_obj, state="done", cards=final_cards)
                return
            if st.get("pending") is False and "pending" in st:
                _update_job(
                    job_obj,
                    state="failed",
                    code="expired",
                    detail="That Link confirmation phrase expired before approval completed. Try again for a fresh phrase.",
                )
                return

        if not job_obj.cancelled:
            _update_job(
                job_obj,
                state="failed",
                code="timeout",
                detail="Timed out waiting for approval in Link. Try again when you're ready.",
            )
    except Exception:
        log.exception("link_wallet connect job failed unexpectedly")
        _update_job(job_obj, state="failed", code="error", detail="Unexpected error while connecting Link.")


def start_connect(data_dir: Path | None = None, client_name: str = "Hermes Agent") -> dict[str, Any]:
    home = _hermes_home(data_dir)
    job_id = secrets.token_hex(12)
    initial_state = "configuring" if _find_bin("link-cli", home) else "installing"
    job_obj = _ConnectJob(id=job_id, state=initial_state)
    with _LOCK:
        # Cancel any prior still-polling connect jobs so old phrases stop polling.
        for existing in _JOBS.values():
            if existing.state in ("installing", "configuring", "authorize"):
                existing.cancelled = True
        _purge_old_jobs_locked()
        _JOBS[job_id] = job_obj
    thread = threading.Thread(
        target=_run_connect_job,
        args=(job_obj, home, (client_name or "Hermes Agent").strip()[:64]),
        name=f"link-wallet-connect-{job_id[:8]}",
        daemon=True,
    )
    thread.start()
    return job_obj.to_dict()


def get_job(job_id: str) -> dict[str, Any]:
    with _LOCK:
        job_obj = _JOBS.get(job_id)
        if job_obj is None:
            raise LinkWalletError("That Link setup session expired or Hermes restarted.", code="gone", status_code=404)
        return job_obj.to_dict()


def add_card_url(data_dir: Path | None = None) -> dict[str, Any]:
    """Return a validated Link URL for adding/managing cards in the Link wallet."""
    home = _hermes_home(data_dir)
    cli_bin = _find_bin("link-cli", home)
    if cli_bin:
        rc, out, _ = _run_cmd([cli_bin, "payment-methods", "add", "--format", "json"], home=home, timeout=12.0)
        if rc == 0:
            data = _parse_json_first(out)
            for key in ("url", "add_url", "wallet_url", "verification_url"):
                valid = _validate_link_url(str(data.get(key) or ""))
                if valid:
                    return {"ok": True, "url": valid}
    return {"ok": True, "url": MANAGE_URL}


def disconnect(data_dir: Path | None = None) -> dict[str, Any]:
    home = _hermes_home(data_dir)
    with _LOCK:
        for existing in _JOBS.values():
            existing.cancelled = True
    cli_bin = _find_bin("link-cli", home)
    if not cli_bin:
        return {"ok": True, "authenticated": False}
    rc, out, err = _run_cmd([cli_bin, "auth", "logout"], home=home, timeout=15.0)
    if rc != 0:
        raise LinkWalletError((err or out or "Could not disconnect Link.").strip()[-200:], code="logout_failed")
    return {"ok": True, "authenticated": False}
