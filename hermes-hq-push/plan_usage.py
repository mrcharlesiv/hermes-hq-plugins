"""[plan-usage] Plan limits for logins whose provider won't answer a usage question.

Hermes fills the usage gauges by asking the provider ("how much of my plan is used?"). Some logins may chat but
may not ask: Claude's one-year ``claude setup-token`` gets 403 there, so its gauge stays empty for good. But every
Claude reply already says how full the plan is. This module notes that and fills the gauge from it.

``install()`` wraps these Hermes functions, once per process. Every wrapper falls back to Hermes's own result:

- ``ApiRequestHooksMixin._usage_summary_for_api_request_hook``: the Claude subscription plugin's reply carries a
  ``native_admission.rate_limit`` note;
- ``RateLimitCreditsMixin._capture_anthropic_response_headers``: the built-in Anthropic provider's replies carry
  ``anthropic-ratelimit-unified-*`` headers;
- ``agent.account_usage.fetch_account_usage``: keeps a reading that worked, or in a word why it failed;
- ``hermes_cli.inventory._apply_usage``: fills a row Hermes left empty, and says why when there is nothing to show
  (``usage_note`` on the provider row; clients that don't know it ignore it). ``usage_seen`` on the row holds the
  last dated reading per login when a bot has several.

A reading belongs to one login. It is filed under Hermes's own non-secret account id (a token fingerprint), so bots
that share a login share its reading, and another login never sees it. A login with no id is filed per bot. Hermes's
own live reading always wins. The files hold percentages and times, never a token or any chat text.
"""
import functools
import hashlib
import inspect
import json
import logging
import math
import os
import sys
import threading
import time
from datetime import datetime, timezone

log = logging.getLogger("hermes-hq-push")

MARK = "_hermes_hq_plan_usage"
CLAUDE_PLUGIN = "claude-subscription-directsdk-experimental"
CLAUDE = ("anthropic", CLAUDE_PLUGIN)
# As long as Hermes trusts its own reading as live (account_usage_cache.SNAPSHOT_STALE_AFTER_S).
LIVE_S = 15 * 60
# After that it is shown with its age, for a day. A window whose reset has passed is dropped at once.
KEEP_S = 24 * 3600
REWRITE_S = 30
# window name -> (label, scope), in the words Hermes uses for the same windows
WINDOWS = {
    "five_hour": ("Current session", "account"),
    "seven_day": ("Current week", "account"),
    "seven_day_opus": ("Opus week", "model"),
    "seven_day_sonnet": ("Sonnet week", "model"),
}
HEADERS = {"5h": "five_hour", "7d": "seven_day", "7d_opus": "seven_day_opus", "7d_sonnet": "seven_day_sonnet"}

_lock = threading.Lock()
_written = {}  # path -> (time, windows)
_data_dir = None  # push.data_dir, given to install()
_why = {}  # (home, provider) -> why the last read failed


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _get(value, key):
    return value.get(key) if isinstance(value, dict) else getattr(value, key, None)


def _window(name, fraction, reset, now):
    """One window as Hermes's ``usage.windows`` row, or None when it says nothing usable. ``fraction`` is 0..1."""
    used, at = _number(fraction), _number(reset)
    if used is None or used < 0:
        return None
    if at is not None and at > 1e11:
        at /= 1000
    if at is not None and (at <= now or at > now + 40 * 86400):
        return None
    label, scope = WINDOWS.get(name, ("Plan limit", "account"))
    return {"label": label, "used_percent": round(min(100.0, used * 100), 2), "scope": scope,
            "resets_at": datetime.fromtimestamp(at, timezone.utc).isoformat() if at is not None else None}


def from_headers(headers, now):
    lowered = {str(k).lower(): v for k, v in dict(headers or {}).items()}
    base = "anthropic-ratelimit-unified-"
    rows = [_window(name, lowered.get(f"{base}{key}-utilization"), lowered.get(f"{base}{key}-reset"), now)
            for key, name in HEADERS.items()]
    return [row for row in rows if row]


def from_summary(summary, now):
    """The Claude plugin's rate-limit note. ``hq_windows`` is what ``_widen`` added: each window with its own
    number. Without it the plugin gives the highest percentage only, which may not belong to the window it names,
    so that one gets the neutral label and no reset time."""
    windows = _get(summary, "hq_windows")
    rows = [_window(name, _get(w, "utilization"), _get(w, "resetsAt"), now)
            for name in WINDOWS if (w := _get(windows, name)) is not None]
    rows = [row for row in rows if row]
    if rows:
        return rows
    row = _window("", _get(summary, "utilization"), None, now)
    return [row] if row else []


# ---- which login ----

def _home():
    from hermes_constants import hermes_home_key
    return str(hermes_home_key())


def _token_id(provider, token):
    from agent.account_usage_cache import _token_identity
    return _token_identity(provider, token.strip())


def _current_id(provider):
    """Hermes's id for this bot's one login; None when it has no id; False when it can't tell which login."""
    from agent import account_usage_cache as cache
    found = cache._login_id(provider)
    return False if found == cache._AMBIGUOUS else found


def _reply_id(provider, token):
    """The login that just answered."""
    from agent.account_usage_cache import _identity_id_for
    from agent.credential_pool import PooledCredential
    from hermes_cli.auth import read_credential_pool

    used = _token_id(provider, token) if isinstance(token, str) and token.strip() else None
    if used and (provider == "anthropic" or token.strip().startswith("sk-ant-oat")):
        return used  # a chat can hold another login than the one the bot would pick now
    # The Claude plugin's key is a placeholder unless its logins are pooled. It names no login.
    current = _current_id(provider)
    if current is not False:
        return current
    rows = read_credential_pool().get(provider, [])
    known = {_identity_id_for(provider, PooledCredential.from_dict(provider, row)) for row in rows}
    return used if used in known else False


def _path(provider, identity):
    owner = identity or "home:" + _home()
    name = hashlib.sha256(f"{provider}\n{owner}".encode()).hexdigest()[:32]
    return _data_dir() / "plan-usage" / (name + ".json")


# ---- keep and read ----

def note(provider, identity, windows, now=None):
    if identity is False or not windows:
        return False
    now = time.time() if now is None else now
    path = _path(provider, identity)
    with _lock:
        at, before = _written.get(path, (0, None))
        if before == windows and 0 <= now - at < REWRITE_S:
            return False
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps({"at": now, "windows": windows}))
        os.chmod(temp, 0o600)
        os.replace(temp, path)
        _written[path] = (now, windows)
    return True


def reading(provider, identity, now=None):
    """``{"at", "windows"}`` for this login, without windows that have reset, or None."""
    if identity is False:
        return None
    now = time.time() if now is None else now
    try:
        data = json.loads(_path(provider, identity).read_text())
        at = float(data["at"])
        windows = [w for w in data["windows"]
                   if not w["resets_at"] or datetime.fromisoformat(w["resets_at"]).timestamp() > now]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not windows or not -60 <= now - at <= KEEP_S:
        return None
    return {"at": at, "windows": windows}


def _iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def fill(rows, context=None, now=None):
    """Fill the rows Hermes left without a reading. Changes *rows* in place."""
    now = time.time() if now is None else now
    route = getattr(context, "session_route", None)
    for row in rows:
        slug = str(row.get("slug") or "")
        if not slug or row.get("is_user_defined") or row.get("authenticated") is False or row.get("plan_usage"):
            continue
        try:
            if route is not None and _is_session_row(row, slug, route, context):
                _fill_session(row, slug, route, now)
            else:
                _fill_row(row, slug, now, context)
        except Exception:
            log.debug("hermes-hq-push: plan usage not filled for %s", slug, exc_info=True)
        if row.get("usage_note") or (row.get("usage") or {}).get("windows"):
            # Hermes 1.1 marks an empty row as still being read, for good when a login can never be read.
            row.pop("usage_pending", None)


def _is_session_row(row, slug, route, context):
    """Whether an open chat's own login decides this row. A chat without a reply has no login yet: that leaves only
    its own provider's row empty. A row that lists several logins names each one, so it is never the chat's."""
    if (row.get("usage") or {}).get("accounts"):
        return False
    return (route.provider or getattr(context, "current_provider", "") or slug) == slug


def _fill_session(row, slug, route, now):
    """An open chat's row is about that chat's own login, never the bot's. Hermes has no reader for the Claude plugin
    there and leaves its row empty. A chat whose login isn't known yet (no reply since it was opened) stays empty."""
    if slug not in CLAUDE or route.provider != slug or row.get("usage"):
        return
    if slug == "anthropic" and not route.proven():
        return
    seen = reading(slug, _reply_id(slug, route.credential), now)
    if seen:
        _show(row, slug, seen, now)
    else:
        _explain(row, slug)


def _show(row, slug, seen, now):
    if now - seen["at"] <= LIVE_S:
        row["usage"] = {"windows": seen["windows"]}
        return
    row["usage"] = {"windows": [], "last_known": {
        "windows": seen["windows"], "as_of": _iso(seen["at"]), "expires_at": _iso(seen["at"] + KEEP_S),
        "reason": "failed", "retry_at": _iso(now)}}
    row["usage_note"] = _why.get((_home(), slug)) or ("after_reply" if slug in CLAUDE else "failed")


def _elsewhere(slug, context):
    """Whether this built-in provider is sent to another address, whose plan Hermes doesn't read."""
    if slug == "anthropic" and getattr(context, "current_provider", "") == slug:
        from agent.anthropic_credentials import is_native_anthropic_host
        return not is_native_anthropic_host(context.current_base_url)
    if slug in ("openrouter", "openai-codex"):
        from agent.allowance.route import ambient_endpoint, endpoint_id
        try:
            return bool(endpoint_id(slug, ambient_endpoint(slug)))
        except Exception:
            return False  # not known, which is no reason to give
    return False


def _fill_row(row, slug, now, context=None):
    usage = row.get("usage") or {}
    if usage.get("on_demand"):
        return
    if not usage and _elsewhere(slug, context):
        row["usage_note"] = "unsupported"
        return
    # Another provider's empty row is usually filled by Hermes within a second. An app stops asking once it has a
    # dated reading, so such a row gets one only after a read is known to have failed.
    keep = slug in CLAUDE or (_home(), slug) in _why
    accounts = usage.get("accounts")
    if accounts:
        for account in accounts:
            if account.get("state") != "unknown" or account.get("windows"):
                continue
            seen = reading(slug, account.get("id") or False, now)
            if seen and not (keep and now - seen["at"] <= LIVE_S):
                # Hermes has no place for a dated reading of one of several logins. Updated apps read it here.
                row.setdefault("usage_seen", {})[account["id"]] = {
                    "windows": seen["windows"], "as_of": _iso(seen["at"]), "expires_at": _iso(seen["at"] + KEEP_S)}
            elif seen:
                full = [w for w in seen["windows"] if w["scope"] == "account" and w["used_percent"] >= 100]
                account.update(windows=seen["windows"], state="limited" if full else "ready")
                if full:
                    account["resets_at"] = max((w["resets_at"] for w in full if w["resets_at"]), default=None)
        if all(a.get("state") == "unknown" and not a.get("windows") for a in accounts):
            _explain(row, slug)
        return
    if usage.get("windows"):
        return
    if keep:
        seen = reading(slug, _current_id(slug), now)
        last = usage.get("last_known") or {}
        older = last.get("as_of") and datetime.fromisoformat(last["as_of"]).timestamp() >= (seen or {}).get("at", 0)
        if seen and not older:
            _show(row, slug, seen, now)
            return
    if not usage.get("last_known"):
        _explain(row, slug)


def _explain(row, slug):
    """Why there is no number: ``after_reply``, ``rejected``, ``throttled``, ``unreachable``, ``failed`` or
    ``unsupported``. Nothing while the first read is still on its way."""
    from agent.account_usage_cache import has_account_usage

    if not has_account_usage(slug):
        row["usage_note"] = "unsupported"
        return
    why = _why.get((_home(), slug))
    if why:
        row["usage_note"] = why


# ---- why a read failed ----

def _reason(slug, error):
    import httpx

    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        if code == 403 and slug == "anthropic":
            return "after_reply"  # this login may chat but may not ask
        return {401: "rejected", 403: "rejected", 429: "throttled"}.get(code, "failed")
    if isinstance(error, (httpx.RequestError, TimeoutError)):
        return "unreachable"
    return "failed"


def _outcome(slug, snapshot, error):
    if error is not None:
        return _reason(slug, error)
    if snapshot is None or getattr(snapshot, "windows", None):
        return None
    if getattr(snapshot, "details", None):
        return None  # a balance and no window is an answer
    said = str(getattr(snapshot, "unavailable_reason", "") or "")
    if said.startswith("Rate limited"):
        return "throttled"
    if slug == CLAUDE_PLUGIN:
        token = str(_current_id(slug) or "").startswith("fp:")
        return "after_reply" if token else "failed"
    if slug == "anthropic" and said:
        return "unsupported"  # an API key is billed by use, it has no plan
    return "failed" if said else None


# ---- wrappers ----

def _keep_read(slug, snapshot, asked):
    """A read that worked is kept too: Hermes forgets its own when it restarts."""
    if not getattr(snapshot, "windows", None):
        return
    from hermes_cli.model_picker_usage import wire_usage_windows

    key = asked.get("api_key")
    who = getattr(snapshot, "identity", None) or asked.get("identity_id")
    if not who and key:
        who = _token_id(slug, key) if isinstance(key, str) else False
    note(slug, who or (False if key else _current_id(slug)), wire_usage_windows(snapshot))


def _once(owner, name, make):
    original = getattr(owner, name, None)
    if not callable(original):
        return "absent"
    if getattr(original, MARK, False):
        return "already"
    wrapper = functools.wraps(original)(make(original))
    setattr(wrapper, MARK, True)
    setattr(owner, name, wrapper)
    return "installed"


def _quiet(work, *args):
    try:
        return work(*args)
    except Exception:
        log.debug("hermes-hq-push: plan usage not noted", exc_info=True)


def _widen():
    """The Claude plugin reduces each reply's note to its highest percentage. Keep every window beside it."""
    for name, module in list(sys.modules.items()):
        if not name.endswith("directsdk") or not callable(getattr(module, "_rate_limit_summary", None)):
            continue

        def make(original):
            def _rate_limit_summary(event):
                summary = original(event)
                info = _get(event, "rate_limit_info")
                windows = _get(info, "unifiedWindows")
                if isinstance(summary, dict) and isinstance(windows, dict):
                    summary["hq_windows"] = {k: {"utilization": v.get("utilization"), "resetsAt": v.get("resetsAt")}
                                             for k, v in windows.items() if k in WINDOWS and isinstance(v, dict)}
                return summary
            return _rate_limit_summary
        _once(module, "_rate_limit_summary", make)


def _from_reply(agent, response):
    if getattr(agent, "provider", "") != CLAUDE_PLUGIN:
        return
    _widen()
    summary = _get(_get(_get(response, "usage"), "native_admission"), "rate_limit")
    if summary is not None:
        windows = from_summary(summary, time.time())
        if windows:
            note(CLAUDE_PLUGIN, _reply_id(CLAUDE_PLUGIN, getattr(agent, "api_key", None)), windows)


def _from_response_headers(agent, response):
    from agent.anthropic_credentials import is_native_anthropic_host

    if getattr(agent, "provider", "") != "anthropic" or not is_native_anthropic_host(getattr(agent, "base_url", "")):
        return
    windows = from_headers(getattr(response, "headers", None), time.time())
    if windows:
        key = getattr(agent, "_anthropic_api_key", None) or getattr(agent, "api_key", None)
        note("anthropic", _reply_id("anthropic", key), windows)


def install(data_dir):
    """What happened to each wrapper, for the log. *data_dir* gives the add-on's shared folder."""
    global _data_dir
    _data_dir = data_dir
    done = {}

    def summary(original):
        def _usage_summary_for_api_request_hook(self, response):
            _quiet(_from_reply, self, response)
            return original(self, response)
        return _usage_summary_for_api_request_hook

    def headers(original):
        def _capture_anthropic_response_headers(self, http_response):
            _quiet(_from_response_headers, self, http_response)
            return original(self, http_response)
        return _capture_anthropic_response_headers

    def fetch(original):
        tells = "on_error" in inspect.signature(original).parameters  # older Hermes: no cause to be had

        def fetch_account_usage(provider, **kwargs):
            if not tells:
                return original(provider, **kwargs)
            errors, tell = [], kwargs.pop("on_error", None)

            def on_error(error):
                errors.append(error)
                if tell is not None:
                    tell(error)
            snapshot = original(provider, on_error=on_error, **kwargs)

            def remember():
                slug = str(provider or "").strip().lower()
                _keep_read(slug, snapshot, kwargs)
                key, why = (_home(), slug), _outcome(slug, snapshot, errors[-1] if errors else None)
                if why:
                    _why[key] = why
                else:
                    _why.pop(key, None)
            _quiet(remember)
            return snapshot
        return fetch_account_usage

    def apply(original):
        def _apply_usage(rows, *args, **kwargs):
            result = original(rows, *args, **kwargs)
            _quiet(fill, rows, kwargs.get("context") or (args[0] if args else None))
            return result
        return _apply_usage

    for module, owner, name, make in (
        ("agent.api_request_hooks", "ApiRequestHooksMixin", "_usage_summary_for_api_request_hook", summary),
        ("agent.rate_limit_credits", "RateLimitCreditsMixin", "_capture_anthropic_response_headers", headers),
        ("agent.account_usage", None, "fetch_account_usage", fetch),
        ("hermes_cli.inventory", None, "_apply_usage", apply),
    ):
        try:
            loaded = __import__(module, fromlist=["_"])
            done[name] = _once(getattr(loaded, owner) if owner else loaded, name, make)
        except Exception:
            done[name] = "absent"
    _quiet(_widen)
    return ", ".join(f"{name} {state}" for name, state in done.items())
