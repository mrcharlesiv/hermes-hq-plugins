"""Hermes HQ on an Apple Watch without its iPhone (#1149, phase 1): plain HTTP under
``/api/plugins/hermes-hq-push/watch/v1/``.

A watch on LTE can't open a WebSocket, and Hermes takes a typed message and sends a turn's events only over its socket
(``/api/ws``). These routes give the watch the same verbs over HTTP, in the gateway's own process, behind the dashboard's
own sign-in (cookie, bearer, Cloudflare Access): no new secret, no new login.

Phase 1 is the chat: ``capabilities``, ``bots`` and a bot's ``avatar``, sending a message (queued, or steered into the
running turn), a chat's ``state`` and its turn ``events`` (long-poll JSON, or SSE). Phase 2 (0.9.105) is the bot's
questions (``clarify``) and command approvals waiting in a chat: ``GET /watch/asks`` lists them and
``POST /watch/asks/{id}`` answers one through Hermes's own ``SessionAuthority.respond``, as the iPhone's
``clarify.respond`` / ``approval.respond`` do. Model and favourites come later; their flags are false.

Every chat verb goes through the ``SessionAuthority`` the socket uses (``gateway/session_authority.py``), as an actor
WITHOUT ``session:operator``: Hermes's own ``authorize`` then lets only the chat's owner in (``same_owner``), checks the
profile and restores a chat that isn't live. A send is Hermes's own durable admission, idempotent on the watch's
``client_id``. Events come from the chat's own event stream: an observer that only appends to a bounded queue (it runs
in the turn's thread under the stream's lock, so it never blocks), the cursor and replay are Hermes's (``since``).

Hermes's internals are not a public API. ``probe()`` checks, once per process, the signatures this module calls; a
feature whose check fails is off in ``capabilities`` and its routes answer 501 ``feature_unavailable``, and the watch
keeps the relay through the iPhone. Without a session authority in this process (``hermes dashboard`` alone, a plugin
host with ``plugins.isolation: host``, or another bot's profile, which Hermes serves from that profile's own plugin
host and forwards without ``?profile=``) the chat routes answer 503 ``authority_unavailable``.

The contract for the watch client: ``docs/watch-api.md``.

Never logged: message text, tokens, cookies.
"""
import asyncio
import dataclasses
import hashlib
import inspect
import json
import logging
import re
import sys
import threading
import time
import uuid
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

log = logging.getLogger("hermes-hq-push")

API_VERSION = 1
TEXT_MAX = 16_000            # characters of one message from the watch (dictation, a short reply)
BODY_MAX = 256 * 1024        # bytes of one request body
WAIT_MAX = 25.0              # seconds a long-poll may wait (under the usual 30 s proxy/CF idle limits)
QUEUE_MAX = 512              # frames one request may hold before it stops listening (the next one replays)
STREAMS_PER_CALLER = 2       # open polls/streams per signed-in person and chat; a third closes the oldest
STREAMS_PER_SESSION = 8      # open polls/streams per chat, everyone together
SSE_HEARTBEAT = 15.0
SSE_MAX_SECONDS = 300.0      # one SSE response's life; the watch reconnects with Last-Event-ID
BATCH_WINDOW = 0.25          # a long-poll that got a frame waits this long for more (fewer LTE round trips)
DONE_TEXT_MAX = 32_000       # characters of the final reply in ``turn.done``
AVATAR_MAX = 5 * 1024 * 1024
MEMO_TTL = 900.0             # seconds a send's answer is kept for an exact retry (a steer has no durable receipt)
MEMO_MAX = 512
SEND_TIMEOUT = 20.0          # seconds a send waits for Hermes's admission (it still commits after; retry the client_id)

PHASE_1 = ("send", "steer", "events_poll", "events_sse", "bots", "avatars")
PHASE_2 = ("approvals", "questions")
LATER = ("model", "reasoning", "favorites")
_CAPABILITIES = frozenset({"session:read", "session:submit", "session:control"})   # never session:operator
_CLIENT_ID = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,255}$")
_BOT_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CURSOR = re.compile(r"^([A-Za-z0-9]{1,64}):(\d{1,18})$")
_ORIGIN_KINDS = {"watch": "Apple Watch"}
# The same marks the app's MessageOrigin strips from a device name (#1158), so a name can't close the bracket.
_ORIGIN_FORBIDDEN = set("[]{}<>\"'\u201c\u201d\u2018\u2019")
_ORIGIN_GENERIC = {"apple watch", "iphone", "ipad", "mac"}   # the kind's own name and the app's generic ones
_AVATAR_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}   # Hermes's own asset types
_AVATAR_MAGIC = {"png": [(0, 8, b"\x89PNG\r\n\x1a\n")], "jpg": [(0, 3, b"\xff\xd8\xff")],
                 "webp": [(0, 4, b"RIFF"), (8, 12, b"WEBP")]}

_STATUS = {
    "unauthorized": 401, "permission_denied": 403, "profile_mismatch": 403, "not_found": 404,
    "profile_not_found": 404, "invalid_params": 400, "invalid_profile": 400, "profile_required": 400,
    "invalid_cursor": 400, "invalid_name": 400, "unsupported_media_type": 415, "text_too_long": 413,
    "body_too_large": 413, "runtime_draining": 409, "admission_conflict": 409, "stale_generation": 409,
    "too_many_streams": 429, "internal_error": 500, "feature_unavailable": 501, "authority_unavailable": 503,
    "storage_unavailable": 503, "runtime_retired": 503, "send_timeout": 504,
    # phase 2: a question or approval no longer waiting, or answered with something it doesn't take
    "ask_gone": 410, "already_answered": 409, "invalid_choice": 400, "wrong_kind": 400, "command_too_long": 422,
    "jobs_need_iphone": 422,
}

router = APIRouter(prefix="/watch/v1")


class WatchError(Exception):
    """A refusal with the contract's reason; the route answers ``{"ok": false, "error": reason}``."""

    def __init__(self, reason, status=None):
        super().__init__(reason)
        self.reason = reason
        self.status = status or _STATUS.get(reason, 409)

    def response(self):
        return JSONResponse({"ok": False, "error": self.reason}, status_code=self.status)


def _refusal(exc):
    """Hermes's ``RuntimeStoreError`` as a WatchError (its reason is a short code, never content)."""
    return WatchError(str(getattr(exc, "reason", "") or "refused"))


def _is_store_error(exc):
    # ``RuntimeStoreError`` (Hermes 0.23) was renamed ``AuthorityRefusal`` (``persistence.core.errors``) later; both
    # carry the short wire code in ``reason``.
    return type(exc).__name__ in ("RuntimeStoreError", "AuthorityRefusal") and hasattr(exc, "reason")


# ---------------------------------------------------------------------------------------------------------------------
# Which of Hermes's internals this Hermes has (checked once per process)
# ---------------------------------------------------------------------------------------------------------------------

_probe_lock = threading.Lock()
_probed = None


def _params(fn):
    return list(inspect.signature(fn).parameters)


def _kwonly(fn):
    return {name for name, p in inspect.signature(fn).parameters.items() if p.kind is p.KEYWORD_ONLY}


def _fields(cls):
    return [field.name for field in dataclasses.fields(cls)]


def _takes(cls, *names):
    """``cls`` is still built from ``names``, in this order, as positional arguments, and every field or argument
    Hermes added after them has a default. One of ``names`` gone, renamed or moved, or a new required one, fails."""
    fields = dataclasses.fields(cls)
    params = list(inspect.signature(cls).parameters.values())
    known, added = params[:len(names)], params[len(names):]
    return ([field.name for field in fields[:len(names)]] == list(names)
            and [p.name for p in known] == list(names)
            and all(p.kind is p.POSITIONAL_OR_KEYWORD for p in known)
            and all(p.default is not p.empty for p in added)
            and all(f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING
                    for f in fields[len(names):]))


def _checks():
    """{name: bool} for each internal this module calls. Each check imports lazily and never raises."""
    found = {}

    def check(name, test):
        try:
            found[name] = bool(test())
        except Exception:
            found[name] = False

    def context():
        from hermes_cli.web_server_sessions import _session_mutation_context
        return _params(_session_mutation_context)[:2] == ["request", "profile"]

    def contract():
        from gateway.session_contract import AdmissionReceipt, SessionActor, SessionHandle, SessionRef, Submission
        # ``Submission.interrupt_admission_id`` (17 Dec) stays unset: a watch's send never interrupts a turn.
        return (_takes(SessionActor, "subject", "profile_id", "capabilities", "transport_id")
                and _takes(SessionRef, "profile_id", "session_id")
                and _takes(Submission, "request_id", "ref", "payload", "intent")
                and {"admission_id", "sequence", "status", "execution_generation"} <= set(_fields(AdmissionReceipt))
                and {"execution_generation", "execution_state"} <= set(_fields(SessionHandle)))

    def authority():
        from gateway.session_authority import SessionAuthority
        return (_params(SessionAuthority.authorize)[:4] == ["self", "actor", "ref", "capability"]
                and _params(SessionAuthority.resolve)[:3] == ["self", "actor", "ref"]
                and inspect.iscoroutinefunction(SessionAuthority.resolve))

    def submit():
        from gateway.session_authority import SessionAuthority
        from gateway.session_cli_turn import admit_cli_turn  # noqa: F401 — the api_text field (origin line)
        return (_params(SessionAuthority.submit)[:3] == ["self", "actor", "request"]
                and inspect.iscoroutinefunction(SessionAuthority.submit))

    def steer():
        from gateway import session_busy_controls as busy
        return (_params(busy.correct)[:3] == ["connection", "ref", "params"] and "verb" in _kwonly(busy.correct)
                and inspect.iscoroutinefunction(busy.correct)
                and _params(busy.busy_config)[:3] == ["connection", "ref", "params"]
                and inspect.iscoroutinefunction(busy.busy_config))

    def events():
        from gateway.session_events import SessionEvents
        stream = SessionEvents()
        return (isinstance(stream.observers, set) and hasattr(stream.lock, "acquire")
                and isinstance(stream.execution, dict)
                and _params(SessionEvents.since)[:3] == ["self", "epoch", "sequence"]
                and _params(SessionEvents.watermark)[:1] == ["self"]
                and _params(SessionEvents.publish)[:3] == ["self", "session_id", "payload"]
                and _params(SessionEvents.progress_for)[:2] == ["self", "generation"])

    def profiles():
        from hermes_cli import profiles as p
        return all(callable(getattr(p, name, None)) for name in
                   ("list_profiles", "get_profile_dir", "validate_profile_name", "profile_exists"))

    def prompts():
        # Phase 2: the waiting questions and approvals (``PendingControls``, what ``attach`` snapshots) and the
        # socket's own answer (``SessionAuthority.respond``), reached as Hermes's ``/v1/runs`` answers them.
        from gateway.session_authority import SessionAuthority
        from gateway.session_contract import SubscriptionSnapshot
        from gateway.session_pending_controls import PendingControls
        return (_params(SessionAuthority.respond)[:6] == ["self", "actor", "ref", "generation", "prompt_id", "response"]
                and "kind" in _kwonly(SessionAuthority.respond)
                and inspect.iscoroutinefunction(SessionAuthority.respond)
                and _params(SessionAuthority.attach)[:3] == ["self", "actor", "ref"]
                and "history" in _kwonly(SessionAuthority.attach)
                and inspect.iscoroutinefunction(SessionAuthority.attach)
                and _params(SessionAuthority.detach)[:3] == ["self", "actor", "subscription_id"]
                and inspect.iscoroutinefunction(SessionAuthority.detach)
                and {"subscription_id", "prompts"} <= set(_fields(SubscriptionSnapshot))
                and _params(PendingControls.snapshot)[:3] == ["self", "session_id", "generation"])

    for name, test in (("context", context), ("contract", contract), ("authority", authority), ("submit", submit),
                       ("steer", steer), ("events", events), ("profiles", profiles), ("prompts", prompts)):
        check(name, test)
    return found


def probe(refresh=False):
    """``{"features": {...}, "checks": {...}}`` for this process's Hermes; computed once (``refresh`` for tests)."""
    global _probed
    with _probe_lock:
        if _probed is None or refresh:
            c = _checks()
            chat = c["context"] and c["contract"] and c["authority"]
            send = chat and c["submit"]
            events = chat and c["events"]
            features = {"send": send, "steer": send and c["steer"], "events_poll": events, "events_sse": events,
                        "bots": c["profiles"], "avatars": c["profiles"],
                        "approvals": chat and c["prompts"], "questions": chat and c["prompts"]}
            features.update({name: False for name in LATER})
            failed = sorted(name for name, ok in c.items() if not ok)
            if failed:
                log.warning("hermes-hq-push: watch API checks failed on this Hermes: %s", ", ".join(failed))
            _probed = {"features": features, "checks": c}
        return _probed


def _require(feature):
    if not probe()["features"].get(feature):
        raise WatchError("feature_unavailable")


def _plugin_version():
    core = sys.modules.get("hermes_hq_push_core")
    version = getattr(core, "PLUGIN_VERSION", None)
    if version:
        return str(version)
    try:
        for line in (Path(__file__).parent / "plugin.yaml").read_text(encoding="utf-8").splitlines():
            if line.startswith("version:"):
                return line.split(":", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return "unknown"


_hermes_version_memo = None


def _hermes_version():
    """Hermes's own version line (``v0.23.1``-style base and distance), computed once off the loop."""
    global _hermes_version_memo
    if _hermes_version_memo is None:
        version = "unknown"
        try:
            from hermes_cli.version_info import get_version_info
            version = str(get_version_info().display_version or "unknown")
        except Exception:
            try:
                from hermes_cli import __version__
                version = str(__version__)
            except Exception:
                pass
        _hermes_version_memo = version
    return _hermes_version_memo


# ---------------------------------------------------------------------------------------------------------------------
# Who is asking, and the chat's owner
# ---------------------------------------------------------------------------------------------------------------------

def _caller(request, profile, *, need_authority=True):
    """``(authority, http_actor)`` for a signed-in caller, through Hermes's own ``_session_mutation_context`` (the
    principal from the dashboard's cookie or bearer, a native grant, or the loopback token; the profile's own authority).

    ``need_authority=False`` (capabilities, bots, avatars): signed in is enough, ``authority`` may be None."""
    state = request.state
    if (getattr(state, "hosted_http_authenticated", None) is True
            and getattr(state, "native_http_principal", None) is None and getattr(state, "session", None) is None):
        # A secondary profile's own plugin host (or ``plugins.isolation: host``): Hermes judged the sign-in on its own
        # side and forwarded the request without ``profile`` (the host is that profile). There is no live authority in
        # this process.
        if need_authority:
            raise WatchError("authority_unavailable")
        return None, None
    if not isinstance(profile, str) or not profile.strip():
        raise WatchError("profile_required")
    try:
        from hermes_cli.web_server_sessions import _session_mutation_context
    except Exception:
        raise WatchError("authority_unavailable") from None
    try:
        authority, actor = _session_mutation_context(request, profile.strip())
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else ""
        if exc.status_code == 401:
            raise WatchError("unauthorized") from None
        if exc.status_code == 400:
            raise WatchError("invalid_profile") from None
        if exc.status_code == 404:
            raise WatchError("profile_not_found") from None
        if (not need_authority and exc.status_code in (403, 503)
                and getattr(request.state, "native_http_principal", None) is None):
            # Raised only after the caller was identified: signed in, just no authority for this profile here.
            _require_plugin_consent(profile.strip())
            return None, None
        if exc.status_code == 403:
            raise WatchError("profile_mismatch" if detail == "profile_mismatch" else "permission_denied") from None
        raise WatchError("authority_unavailable") from None
    if authority is None and need_authority:
        raise WatchError("authority_unavailable")
    _require_plugin_consent(profile.strip())
    return authority, actor


def _require_plugin_consent(profile):
    """Use core's target-profile discovery and consent gate, without forwarding to a plugin host.

    Authentication/profile binding is checked first by _session_mutation_context. In particular a
    native grant cannot use bot= to escape its profile. Missing consent never becomes a capability
    downgrade or a fallback to the launch profile.
    """
    from hermes_cli.web_server import _get_dashboard_plugins
    from hermes_cli.web_server_dashboard import _plugin_consent_withheld
    from hermes_cli.web_server_profiles import _config_profile_scope
    with _config_profile_scope(profile):
        plugin = next((p for p in _get_dashboard_plugins() if p.get("name") == "hermes-hq-push"),
                      {"name": "hermes-hq-push", "source": "user"})
        if _plugin_consent_withheld(plugin):
            raise WatchError("plugin_consent_withheld", 403)


def _actor(authority, http_actor):
    """The watch's own actor: the caller's identity, this profile, and no ``session:operator`` (so ``authorize`` lets
    only the chat's owner in, as on the socket)."""
    from gateway.session_contract import SessionActor
    return SessionActor(http_actor.subject, authority.profile_id, _CAPABILITIES, "hq-watch:" + uuid.uuid4().hex[:16])


def _session_id(sid):
    if not isinstance(sid, str) or not _SESSION_ID.match(sid):
        raise WatchError("invalid_params")
    return sid


def _chat_owner(authority, sid):
    """The id Hermes keeps a chat live under, for any id of the chat. A long chat Hermes compressed goes on in a new
    segment, and the iPhone's roster hands the watch that segment's id (the lineage tip, ``resolved_id``: the id its
    history opens). Hermes runs the chat's turns, events, questions and approvals under the chat's own id: a local
    chat's ``chat_id``, else the root of its compression lineage (gateway/run_turn_runner.py ``_approval_owner``), and its
    socket maps a tip the same way on resume (``resolve_local_target`` / ``messaging_owner_ref``). Without this,
    ``authorize`` on the tip refuses (``_ReceiptRefused``) and nothing waiting in the chat reaches the watch. Any other
    id is kept; ``authorize`` still checks the caller owns the chat it maps to."""
    try:
        row = authority.persistence.sessions.get(sid)
    except Exception:
        row = None
    chat_id = row.get("chat_id") if isinstance(row, dict) else getattr(row, "chat_id", None)
    if isinstance(chat_id, str) and chat_id.startswith("local-") and _SESSION_ID.match(chat_id):
        return chat_id
    try:
        owner = authority.logical_owner(sid)
    except Exception:
        return sid
    return owner if isinstance(owner, str) and _SESSION_ID.match(owner) else sid


async def _authorize(authority, actor, sid, capability):
    """Hermes's ``authorize`` (owner, profile, capability; restores a chat that isn't live) on the chat's own id
    (``_chat_owner``): the ref it returns is the one to use from here. The socket first commits a pending compression
    catch-up off the loop for a chat it hasn't restored; so does this."""
    from gateway.session_contract import SessionRef
    sid = _chat_owner(authority, sid)
    ref = SessionRef(authority.profile_id, sid)
    if not getattr(authority, "retiring", False) and sid not in getattr(authority, "sessions", {sid: None}):
        try:
            from gateway.session_local_adoption import adopt_before_restore
        except Exception:
            adopt_before_restore = None
        if adopt_before_restore is not None:
            try:
                await adopt_before_restore(authority, sid)
            except Exception as exc:
                if not _is_store_error(exc):
                    raise
    try:
        authority.authorize(actor, ref, capability)
        # Core only enforces same_owner for LOCAL; routed/history/API sessions are not
        # Watch Bot Chats and must not inherit that permissive branch.
        from gateway.config import Platform
        from gateway.owner_identity import same_owner
        source = getattr(authority.sessions.get(sid), "source", None)
        if (source is None or source.platform != Platform.LOCAL
                or not same_owner(source.user_id, actor.subject)):
            raise WatchError("permission_denied")
    except Exception as exc:
        if _is_store_error(exc):
            raise _refusal(exc) from None
        raise
    return ref


@asynccontextmanager
async def _owner_scope(authority):
    """The owning profile's runtime scope, as the socket's dispatch enters it (multi-profile gateways)."""
    try:
        from gateway.session_authorities import async_owner_scope
    except Exception:
        async_owner_scope = None
    if async_owner_scope is None:
        yield
        return
    async with async_owner_scope(authority):
        yield


def _route(fn):
    """A route's WatchError and Hermes refusal as the contract's JSON answer."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except WatchError as error:
            return error.response()
        except HTTPException:
            raise
        except Exception as exc:
            if _is_store_error(exc):
                return _refusal(exc).response()
            # Never the request's content: the route and the exception's type only.
            log.warning("hermes-hq-push: watch route %s failed: %s", fn.__name__, type(exc).__name__)
            return WatchError("internal_error").response()
    return wrapper


# ---------------------------------------------------------------------------------------------------------------------
# capabilities
# ---------------------------------------------------------------------------------------------------------------------

@router.get("/capabilities")
@_route
async def capabilities(request: Request, profile: str = "", bot: str = ""):
    """What this gateway offers the watch. The watch asks at launch and every few hours, and turns on only what has
    a true flag; a 404 here (an older plugin) or a false flag keeps the relay through the iPhone."""
    # Keep owner lookup in the gateway process, as /watch/asks does. Core forwards
    # ?profile= to an isolated plugin host without a session authority.
    authority, _ = _caller(request, bot or profile, need_authority=False)
    found = probe()["features"]
    live = authority is not None
    features = {name: bool(found.get(name)) and (live or name in ("bots", "avatars")) for name in PHASE_1 + PHASE_2}
    features.update({name: False for name in LATER})
    return {"ok": True, "api": API_VERSION, "plugin": _plugin_version(),
            "hermes": await asyncio.to_thread(_hermes_version),
            "authority": live, "features": features,
            "limits": {"text_max": TEXT_MAX, "wait_max": WAIT_MAX, "queue_max": QUEUE_MAX,
                       "streams_per_caller": STREAMS_PER_CALLER, "sse_max_seconds": SSE_MAX_SECONDS,
                       "sse_heartbeat": SSE_HEARTBEAT}}


# ---------------------------------------------------------------------------------------------------------------------
# bots and avatars
# ---------------------------------------------------------------------------------------------------------------------

_avatar_cache = {}   # path -> (size, mtime_ns, etag)
_avatar_cache_lock = threading.Lock()


def _avatar_file(profile_dir):
    """``(path, ext)`` of a bot's avatar inside its own ``assets`` folder, or None. A link pointing out of the bot's
    folder is not followed."""
    base = Path(profile_dir).resolve()
    for ext in _AVATAR_TYPES:
        candidate = base / "assets" / f"avatar.{ext}"
        try:
            if not candidate.is_file():
                continue
            real = candidate.resolve()
            real.relative_to(base)
        except (OSError, ValueError, RuntimeError):
            continue
        return real, ext
    return None


def _sniffed(blob, ext):
    return all(blob[start:end] == magic for start, end, magic in _AVATAR_MAGIC[ext])


def _avatar_etag(path, blob=None):
    """A strong ETag (content hash), cached per file while its size and mtime stay."""
    st = path.stat()
    with _avatar_cache_lock:
        hit = _avatar_cache.get(str(path))
        if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
            return hit[2]
    if blob is None:
        blob = path.read_bytes()
    etag = '"' + hashlib.sha256(blob).hexdigest()[:32] + '"'
    with _avatar_cache_lock:
        if len(_avatar_cache) > 256:
            _avatar_cache.clear()
        _avatar_cache[str(path)] = (st.st_size, st.st_mtime_ns, etag)
    return etag


def _bot_rows():
    from hermes_cli.profiles import list_profiles
    try:
        found = list_profiles(lazy_skill_count=True)   # the polled form (GET /api/profiles): never walks skills
    except TypeError:
        found = list_profiles()
    rows = []
    for info in found:
        name = str(getattr(info, "name", "") or "")
        if not name:
            continue
        row = {"name": name, "display_name": str(getattr(info, "display_name", "") or ""),
               "bot_title": str(getattr(info, "bot_title", "") or ""),
               "is_default": bool(getattr(info, "is_default", False)),
               "model": getattr(info, "model", None), "provider": getattr(info, "provider", None),
               "gateway_running": bool(getattr(info, "gateway_running", False)),
               "has_avatar": False, "avatar_etag": None}
        try:
            found = _avatar_file(getattr(info, "path"))
            if found is not None and found[0].stat().st_size <= AVATAR_MAX:
                row["has_avatar"], row["avatar_etag"] = True, _avatar_etag(found[0])
        except Exception:
            log.debug("hermes-hq-push: watch avatar check failed for a bot", exc_info=True)
        rows.append(row)
    return rows


@router.get("/bots")
@_route
async def bots(request: Request, profile: str = ""):
    """This Hermes's bots (profiles) for the watch's bot picker, each with ``has_avatar`` and its ``avatar_etag``."""
    _require("bots")
    _caller(request, profile, need_authority=False)
    return {"ok": True, "bots": await asyncio.to_thread(_bot_rows)}


def _read_avatar(name):
    """``(bytes, mime, etag)`` or None. The name is a profile name Hermes accepts; the file must be the bot's own
    avatar, a real image of its declared type, and not over AVATAR_MAX."""
    from hermes_cli import profiles
    try:
        profiles.validate_profile_name(name)
    except Exception:
        raise WatchError("invalid_name") from None
    if not profiles.profile_exists(name):
        return None
    found = _avatar_file(profiles.get_profile_dir(name))
    if found is None:
        return None
    path, ext = found
    if path.stat().st_size > AVATAR_MAX:
        return None
    blob = path.read_bytes()
    if not _sniffed(blob, ext):
        return None
    return blob, _AVATAR_TYPES[ext], _avatar_etag(path, blob)


@router.get("/bots/{name}/avatar")
@_route
async def bot_avatar(name: str, request: Request, profile: str = ""):
    """A bot's avatar image with a strong ``ETag``; ``If-None-Match`` answers 304."""
    _require("avatars")
    _caller(request, profile, need_authority=False)
    if not _BOT_NAME.match(name or ""):
        raise WatchError("invalid_name")
    found = await asyncio.to_thread(_read_avatar, name)
    if found is None:
        raise WatchError("not_found")
    blob, mime, etag = found
    headers = {"ETag": etag, "Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"}
    wanted = [tag.strip() for tag in request.headers.get("if-none-match", "").split(",")]
    if etag in wanted or "*" in wanted:
        return Response(status_code=304, headers=headers)
    return Response(content=blob, media_type=mime, headers=headers)


# ---------------------------------------------------------------------------------------------------------------------
# Sending a message
# ---------------------------------------------------------------------------------------------------------------------

_memo = OrderedDict()   # (subject, profile_id, session, client_id) -> (time, digest, answer)
_memo_lock = threading.Lock()


def _memo_get(key, digest):
    now = time.monotonic()
    with _memo_lock:
        for stale in [k for k, v in _memo.items() if now - v[0] > MEMO_TTL]:
            _memo.pop(stale, None)
        hit = _memo.get(key)
    if hit is None:
        return None
    if hit[1] != digest:
        raise WatchError("admission_conflict")   # the same client_id with another message
    return dict(hit[2])


def _memo_put(key, digest, answer):
    with _memo_lock:
        _memo[key] = (time.monotonic(), digest, dict(answer))
        _memo.move_to_end(key)
        while len(_memo) > MEMO_MAX:
            _memo.popitem(last=False)


def _clusters(text):
    """``text`` split into user-perceived characters, close enough to Swift's ``Character`` for a device name: a
    combining or spacing mark, a variation selector or an emoji skin tone joins the character before it, and two
    regional indicators make one flag. (Zero-width joiners never get here: they are format characters.)"""
    import unicodedata
    clusters, open_flag = [], False
    for ch in text:
        code = ord(ch)
        regional = 0x1F1E6 <= code <= 0x1F1FF
        extend = (unicodedata.category(ch) in ("Mn", "Mc", "Me") or 0xFE00 <= code <= 0xFE0F
                  or 0x1F3FB <= code <= 0x1F3FF or 0xE0100 <= code <= 0xE01EF)
        if clusters and (extend or (regional and open_flag)):
            clusters[-1] += ch
            open_flag = False if regional else open_flag
            continue
        clusters.append(ch)
        open_flag = regional
    return clusters


def _clean_origin_name(name):
    """MessageOrigin.clean (#1158): drop control, format, unassigned, line and paragraph separator characters and
    ``[]{}<>"'“”‘’``, collapse whitespace, keep the first 40 characters."""
    import unicodedata
    kept = "".join(ch for ch in name if ch not in _ORIGIN_FORBIDDEN
                   and unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Cn", "Zl", "Zp"))
    return "".join(_clusters(" ".join(kept.split()))[:40])


def _origin_name(name):
    """The device name exactly as the app's ``MessageOrigin.apiText`` writes it (#1158): cleaned when the origin is
    made and once more when the line is written; a generic name ("Apple Watch", "iPhone", "iPad", "Mac") or nothing
    left is no name. Checked against the app's own Swift (test_watch_api.py: ORIGIN_VECTORS)."""
    for _ in range(2):
        if not isinstance(name, str):
            return None
        name = _clean_origin_name(name)
        if not name or name.lower() in _ORIGIN_GENERIC:
            return None
    return name


def origin_line(origin):
    """The model-only attribution line the app adds (#1158): ``[Sent from HQ on Apple Watch “Name”]``."""
    kind = _ORIGIN_KINDS[origin["kind"]]
    name = _origin_name(origin.get("name"))
    return f"[Sent from HQ on {kind}" + (f" \u201c{name}\u201d" if name else "") + "]"


async def _json_body(request):
    if "application/json" not in request.headers.get("content-type", "").lower():
        # Also what keeps a cross-site HTML form from posting here: it cannot send JSON without a CORS preflight.
        raise WatchError("unsupported_media_type")
    raw = await request.body()
    if len(raw) > BODY_MAX:
        raise WatchError("body_too_large")
    try:
        body = json.loads(raw)
    except ValueError:
        raise WatchError("invalid_params") from None
    if not isinstance(body, dict):
        raise WatchError("invalid_params")
    return body


def _message_in(body):
    if set(body) - {"client_id", "text", "mode", "origin", "voice"}:
        raise WatchError("invalid_params")
    client_id, text, mode = body.get("client_id"), body.get("text"), body.get("mode", "queue")
    origin = body.get("origin", {"kind": "watch"})
    if not isinstance(client_id, str) or not _CLIENT_ID.match(client_id):
        raise WatchError("invalid_params")
    if not isinstance(text, str) or not text.strip():
        raise WatchError("invalid_params")
    if len(text) > TEXT_MAX:
        raise WatchError("text_too_long")
    if mode not in ("queue", "steer", "auto"):
        raise WatchError("invalid_params")
    if (not isinstance(origin, dict) or set(origin) - {"kind", "name"} or origin.get("kind") not in _ORIGIN_KINDS
            or not isinstance(origin.get("name", ""), (str, type(None)))):
        raise WatchError("invalid_params")
    if "voice" in body and type(body["voice"]) is not bool:
        raise WatchError("invalid_params")
    return client_id, text, mode, origin


def _cursor_now(authority, sid):
    live = authority.sessions.get(sid)
    if live is None:
        return None
    epoch, seq = live.event_stream.watermark()
    return f"{epoch}:{seq}"


def _admitted_before(authority, actor, sid, request_id):
    """Whether Hermes already holds this exact send as an admission (an LTE retry of a send that fell back to the
    queue). Optional: an older store without the lookup just answers False."""
    try:
        return authority.persistence.admissions.find(principal_id=actor.subject, session_id=sid,
                                                     request_id=request_id) is not None
    except Exception:
        return False


async def _steer(authority, actor, ref, text, mode):
    """Hermes's own ``session.steer`` (``correct``): the text joins the running turn after its current tool batch.
    Never interrupts. Like the app's own steer, the text goes as typed, without the origin line (a steer has no
    ``api_text``).

    A string (why) when it is queued instead: ``idle`` (no turn running), ``busy_mode`` (``auto`` while the chat's
    busy mode isn't ``steer``), ``no_open_tool``, ``not_delivered`` (Hermes's own refusal: another turn, a managed
    worker, the turn ended meanwhile).

    ``no_open_tool``: Hermes 0.23 hands a steer to the turn's next model call (after the open tool batch, or before
    the next request). A steer that arrives while the final answer streams has no next call: Hermes gives it back only
    to a classic CLI client, and an app chat's turn ends without it (seen on a real gateway: never sent to the model,
    never in the chat). So the watch steers only while a tool call is open, and otherwise queues: never lost."""
    from gateway import session_busy_controls as busy
    connection = SimpleNamespace(authority=authority, actor=actor)
    handle = await authority.resolve(actor, ref)
    if handle.execution_state != "running":
        return "idle"
    if mode == "auto":
        config = await busy.busy_config(connection, ref, {"session_id": ref.session_id, "key": "busy"})
        if (config or {}).get("value") != "steer":
            return "busy_mode"
    live = authority.sessions.get(ref.session_id)
    if live is None or not live.event_stream.progress_for(handle.execution_generation).get("tool"):
        return "no_open_tool"
    params = {"session_id": ref.session_id, "text": text, "execution_generation": handle.execution_generation}
    try:
        result = await busy.correct(connection, ref, params, verb="steer")
    except Exception as exc:
        if _is_store_error(exc) and exc.reason in ("stale_generation", "unsupported_control", "execution_not_ready"):
            return "not_delivered"
        raise
    if result.get("status") == "queued":
        return {"status": "steered", "execution_generation": handle.execution_generation}
    if result.get("status") == "rejected" and result.get("delivered") is False:
        return "not_delivered"   # Hermes's own "not delivered, send it as the next prompt"
    # A live agent's "rejected" may follow delivery (Hermes says so; the app reads it as unconfirmed too): never
    # send it a second time. The watch shows it as not confirmed.
    return {"status": "unconfirmed", "execution_generation": handle.execution_generation}


_inflight = {}   # memo key -> [asyncio.Lock, waiting]: one send per client_id at a time (all on the server's loop)


async def _bounded(coro):
    """``coro`` for at most SEND_TIMEOUT seconds. It is shielded: a slow store write still commits after the answer
    went out, and the watch's retry with the same ``client_id`` gets that same admission."""
    task = asyncio.ensure_future(coro)
    try:
        return await asyncio.wait_for(asyncio.shield(task), SEND_TIMEOUT)
    except asyncio.TimeoutError:
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        raise WatchError("send_timeout") from None


@router.post("/sessions/{sid}/messages", status_code=202)
@_route
async def send_message(sid: str, request: Request, profile: str = "", bot: str = ""):
    """Send the watch's message into a chat: ``queue`` (Hermes's durable FIFO, the default), ``steer`` (into the running
    turn, else queued) or ``auto`` (steer only when the chat's busy mode is ``steer``). Idempotent on ``client_id``."""
    _require("send")
    sid = _session_id(sid)
    client_id, text, mode, origin = _message_in(await _json_body(request))
    authority, http_actor = _caller(request, bot or profile)
    actor = _actor(authority, http_actor)
    request_id = "hq-watch:" + client_id
    digest = hashlib.sha256(json.dumps([text, mode, origin], sort_keys=True).encode()).hexdigest()
    memo_key = (actor.subject, authority.profile_id, sid, client_id)
    # Keyed by the loop too: an asyncio.Lock must never be shared across event loops (a waiter on another loop would
    # never wake). The gateway has one loop; across loops Hermes's own admission still makes a retry idempotent.
    inflight_key = (id(asyncio.get_running_loop()),) + memo_key
    entry = _inflight.setdefault(inflight_key, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0], _owner_scope(authority):
            ref = await _authorize(authority, actor, sid, "session:submit")
            sid = ref.session_id
            answer = _memo_get(memo_key, digest)
            if answer is not None:
                return JSONResponse(answer, status_code=202)
            cursor = _cursor_now(authority, sid)   # before the send: the turn's first frame comes after it
            from gateway.session_contract import Submission
            answer, reason = None, None
            if mode != "queue":
                if not probe()["features"].get("steer"):
                    reason = "steer_unavailable"
                elif _admitted_before(authority, actor, sid, request_id):
                    reason = "already_queued"   # a retry of a send that already fell back to the queue
                else:
                    steered = await _bounded(_steer(authority, actor, ref, text, mode))
                    if isinstance(steered, dict):
                        answer = {"ok": True, **steered, "cursor": cursor, "mode": mode}
                    else:
                        reason = steered
            if answer is None:
                payload = {"text": text, "api_text": text + "\n\n" + origin_line(origin)}
                receipt = await _bounded(authority.submit(actor, Submission(request_id, ref, payload, "queue")))
                answer = {"ok": True, "status": receipt.status, "admission_id": receipt.admission_id,
                          "sequence": receipt.sequence, "execution_generation": receipt.execution_generation,
                          "cursor": cursor, "mode": mode}
                if mode != "queue":
                    answer["fallback"], answer["fallback_reason"] = "queue", reason
            _memo_put(memo_key, digest, answer)
            return JSONResponse(answer, status_code=202)
    finally:
        entry[1] -= 1
        if entry[1] == 0 and _inflight.get(inflight_key) is entry:
            del _inflight[inflight_key]


# ---------------------------------------------------------------------------------------------------------------------
# A chat's state and its turn events
# ---------------------------------------------------------------------------------------------------------------------

@router.get("/sessions/{sid}/state")
@_route
async def session_state(sid: str, request: Request, profile: str = "", bot: str = ""):
    """Whether a turn runs, which one, its current tool, and the events cursor to poll from."""
    _require("events_poll")
    sid = _session_id(sid)
    authority, http_actor = _caller(request, bot or profile)
    actor = _actor(authority, http_actor)
    async with _owner_scope(authority):
        ref = await _authorize(authority, actor, sid, "session:read")
        handle = await authority.resolve(actor, ref)
    sid = ref.session_id
    stream = authority.sessions[sid].event_stream
    epoch, seq = stream.watermark()
    working = handle.execution_state == "running"
    stamp = dict(stream.execution or {})
    state = {"ok": True, "session_id": sid, "working": working, "execution_state": handle.execution_state,
             "execution_generation": handle.execution_generation, "cursor": f"{epoch}:{seq}"}
    if working:
        if stamp.get("execution_generation") == handle.execution_generation and stamp.get("admission_id"):
            state["admission_id"] = stamp["admission_id"]
        progress = stream.progress_for(handle.execution_generation)
        if progress.get("tool"):
            state["tool"] = str(progress["tool"])[:80]
        if progress.get("progress_at"):
            state["progress_at"] = progress["progress_at"]
    return state


def _text(value, limit):
    return value[:limit] if isinstance(value, str) else ""


def watch_event(params):
    """One of Hermes's event frames as the watch reads it, or None for a frame the watch doesn't show. Only what the
    watch needs: no tool arguments or results, bounded text."""
    kind = params.get("type")
    payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
    seq = params.get("seq")
    if kind == "message.start":
        return {"seq": seq, "type": "turn.started", "admission_id": params.get("admission_id"),
                "execution_generation": params.get("execution_generation")}
    if kind == "message.delta":
        if payload.get("text") is None:
            return {"seq": seq, "type": "segment"}   # Hermes's segment boundary (text before a tool line ends)
        return {"seq": seq, "type": "delta", "text": _text(payload.get("text"), TEXT_MAX)}
    if kind == "message.interim":
        return {"seq": seq, "type": "interim", "text": _text(payload.get("text"), TEXT_MAX)}
    if kind in ("tool.start", "tool.complete"):
        event = {"seq": seq, "type": "tool", "phase": "start" if kind == "tool.start" else "done",
                 "name": _text(payload.get("name") or "tool", 80), "tool_id": _text(payload.get("tool_id"), 120)}
        if kind == "tool.complete":
            event["is_error"] = bool(payload.get("is_error"))
        return event
    if kind == "status.update":
        return {"seq": seq, "type": "status", "kind": _text(payload.get("kind"), 40),
                "text": _text(payload.get("text"), 200)}
    if kind == "message.complete":
        # ``text`` is the whole reply when Hermes sends it; empty when the reply already went out as deltas (or a
        # queued message was cancelled: ``outcome`` says so).
        text = payload.get("text") if isinstance(payload.get("text"), str) else ""
        outcome = payload.get("outcome") if isinstance(payload.get("outcome"), str) else None
        status = payload.get("status") if isinstance(payload.get("status"), str) else None
        event = {"seq": seq, "type": "turn.done",
                 "admission_id": payload.get("admission_id") or params.get("admission_id"),
                 "status": _text(status or ("cancelled" if outcome == "cancelled" else "complete"), 20),
                 "text": text[:DONE_TEXT_MAX]}
        if outcome:
            event["outcome"] = _text(outcome, 20)
        if isinstance(payload.get("warning"), str) and payload["warning"]:
            event["warning"] = _text(payload["warning"], 300)
        if len(text) > DONE_TEXT_MAX:
            event["truncated"] = True
        surface = payload.get("error_surface")
        if isinstance(surface, dict):
            event["error"] = {key: _text(surface.get(key), 300) for key in ("reason", "title", "message", "layer")
                              if isinstance(surface.get(key), str)}
        return event
    if kind in ("approval.request", "approval.settled", "clarify.request", "clarify.settled"):
        # Phase 1 only says one is waiting (answer it on the phone); phase 2 answers it here.
        return {"seq": seq, "type": kind.replace("clarify.", "question."),
                "execution_generation": params.get("execution_generation")}
    if kind == "error":
        return {"seq": seq, "type": "error", "message": _text(payload.get("message"), 500)}
    return None


def coalesce(events):
    """Adjacent deltas as one (the last one's seq): fewer, larger events over LTE."""
    out = []
    for event in events:
        if event["type"] == "delta" and out and out[-1]["type"] == "delta":
            out[-1] = {**out[-1], "seq": event["seq"], "text": out[-1]["text"] + event["text"]}
        else:
            out.append(event)
    return out


class Bridge:
    """One request's listener on a chat's event stream.

    ``__call__`` is the stream observer: Hermes calls it in the publishing thread (a turn's worker) while it holds the
    stream's lock, so it only appends to a bounded deque and wakes the loop with ``call_soon_threadsafe``: O(1), never
    blocks, never raises. Past ``limit`` frames it stops listening (``overflowed``); the frames are still in Hermes's
    replay ring, so the next request resumes from its cursor, or learns it must reload (``gap``)."""

    def __init__(self, loop, limit=None):
        self._loop = loop
        self._limit = limit or QUEUE_MAX
        self._frames = deque()
        self._mutex = threading.Lock()
        self._wake = asyncio.Event()
        self.closed = False
        self.overflowed = False
        self.reason = None

    def __call__(self, frame):
        if self.closed:
            return
        params = frame.get("params") if isinstance(frame, dict) else None
        if not isinstance(params, dict):
            return
        with self._mutex:
            if len(self._frames) >= self._limit:
                self.overflowed = self.closed = True
                self.reason = self.reason or "overflow"
            else:
                self._frames.append(params)
        self._signal()

    def _signal(self):
        try:
            self._loop.call_soon_threadsafe(self._wake.set)
        except RuntimeError:   # the loop is closed: nobody is listening any more
            self.closed = True

    def close(self, reason):
        self.reason = self.reason or reason
        self.closed = True
        self._signal()

    def drain(self):
        self._wake.clear()
        with self._mutex:
            frames = list(self._frames)
            self._frames.clear()
        return frames

    async def wait(self, timeout):
        if timeout <= 0:
            return
        try:
            await asyncio.wait_for(self._wake.wait(), timeout)
        except asyncio.TimeoutError:
            pass


_streams = {}   # (profile_id, session) -> [(subject, Bridge, SessionEvents)]
_streams_lock = threading.Lock()


def open_streams(profile_id=None, sid=None):
    """How many polls/streams are listening (all, or one chat's); for tests and ``status``."""
    with _streams_lock:
        if profile_id is None:
            return sum(len(entries) for entries in _streams.values())
        return len(_streams.get((profile_id, sid), ()))


def _register(key, subject, bridge, stream):
    """Count a new listener: a caller's third on the same chat closes its oldest (a watch that lost its connection
    and reconnected), and a chat takes at most STREAMS_PER_SESSION."""
    superseded = []
    with _streams_lock:
        entries = _streams.get(key, [])
        mine = [entry for entry in entries if entry[0] == subject]
        if len(mine) < STREAMS_PER_CALLER and len(entries) >= STREAMS_PER_SESSION:
            raise WatchError("too_many_streams")
        while len(mine) >= STREAMS_PER_CALLER:   # replacing one's own oldest never grows the chat's count
            oldest = mine.pop(0)
            entries.remove(oldest)
            superseded.append(oldest)
        entries.append((subject, bridge, stream))
        _streams[key] = entries
    for _, old, old_stream in superseded:
        old.close("superseded")
        with old_stream.lock:
            old_stream.observers.discard(old)


def _unregister(key, bridge, stream):
    with stream.lock:
        stream.observers.discard(bridge)
    with _streams_lock:
        entries = _streams.get(key, [])
        entries[:] = [entry for entry in entries if entry[1] is not bridge]
        if not entries:
            _streams.pop(key, None)


def _parse_cursor(value):
    if value is None or value == "":
        return None
    match = _CURSOR.match(value)
    if not match:
        raise WatchError("invalid_cursor")
    return match.group(1), int(match.group(2))


def _attach(stream, bridge, cursor):
    """Replay after ``cursor`` and start listening in ONE hold of the stream's lock: every frame is either in the
    replay or arrives live, never both, never neither. ``(epoch, seq, replay, gap)``."""
    with stream.lock:
        if cursor is None:
            epoch, seq = stream.watermark()
            replay = []
        else:
            found = stream.since(*cursor)
            epoch, seq = found["epoch"], found["latest_seq"]
            if found["snapshot_required"]:
                return epoch, seq, [], True
            replay = found["events"]
            seq = cursor[1]
        stream.observers.add(bridge)
    return epoch, seq, replay, False


def _gap(epoch, seq):
    return {"seq": seq, "type": "gap", "snapshot_required": True, "cursor": f"{epoch}:{seq}"}


def _take(frames, epoch, seq):
    """Map raw frames after ``seq``: ``(events, seq, gap)``. A frame from another epoch (Hermes restarted the chat's
    sequence) is a gap: the watch reloads the chat."""
    events = []
    for params in frames:
        if params.get("replay_epoch") not in (None, epoch):
            return events, seq, True
        number = params.get("seq")
        if not isinstance(number, int) or number <= seq:
            continue
        seq = number
        event = watch_event(params)
        if event is not None:
            events.append(event)
    return events, seq, False


async def _listen(request, profile, sid):
    authority, http_actor = _caller(request, profile)
    actor = _actor(authority, http_actor)
    async with _owner_scope(authority):
        sid = (await _authorize(authority, actor, sid, "session:read")).session_id
    live = authority.sessions[sid]
    return authority, actor, live, sid


async def _poll(authority, actor, live, sid, cursor, wait):
    loop = asyncio.get_running_loop()
    stream = live.event_stream
    bridge = Bridge(loop)
    key = (authority.profile_id, sid)
    _register(key, actor.subject, bridge, stream)
    try:
        epoch, seq, replay, gap = _attach(stream, bridge, cursor)
        if gap:
            return {"ok": True, "events": [_gap(epoch, seq)], "cursor": f"{epoch}:{seq}", "snapshot_required": True}
        events, seq, gap = _take(replay, epoch, seq)
        deadline = loop.time() + wait
        while not events and not gap and not bridge.closed:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await bridge.wait(remaining)
            got, seq, gap = _take(bridge.drain(), epoch, seq)
            events += got
            if events and not gap and not any(e["type"] == "turn.done" for e in events):
                await bridge.wait(min(BATCH_WINDOW, max(0.0, deadline - loop.time())))
                more, seq, gap = _take(bridge.drain(), epoch, seq)
                events += more
        if not gap and authority.sessions.get(sid) is not live:
            gap = True   # the chat was replaced or retired: this stream ends here
        if gap:
            events.append(_gap(epoch, seq))
        answer = {"ok": True, "events": coalesce(events), "cursor": f"{epoch}:{seq}", "snapshot_required": gap}
        if bridge.reason == "superseded":
            answer["superseded"] = True
        return answer
    finally:
        _unregister(key, bridge, stream)


def _sse_frame(event, epoch):
    return (f"id: {epoch}:{event['seq']}\nevent: {event['type']}\n"
            f"data: {json.dumps(event, ensure_ascii=False, separators=(',', ':'))}\n\n")


async def sse_stream(request, authority, actor, live, sid, cursor):
    """Server-sent events for a watch with the app on screen: the same bridge, a ``: ping`` every SSE_HEARTBEAT
    seconds, and an end after SSE_MAX_SECONDS, a gap, an overflow or a newer stream of the same caller (the watch
    reconnects with ``Last-Event-ID``)."""
    loop = asyncio.get_running_loop()
    stream = live.event_stream
    bridge = Bridge(loop)
    key = (authority.profile_id, sid)
    _register(key, actor.subject, bridge, stream)
    try:
        epoch, seq, replay, gap = _attach(stream, bridge, cursor)
        yield f"retry: 3000\n: cursor {epoch}:{seq}\n\n"
        if gap:
            yield _sse_frame(_gap(epoch, seq), epoch)
            return
        events, seq, gap = _take(replay, epoch, seq)
        for event in coalesce(events):
            yield _sse_frame(event, epoch)
        if gap:
            yield _sse_frame(_gap(epoch, seq), epoch)
            return
        ends = loop.time() + SSE_MAX_SECONDS
        while loop.time() < ends:
            await bridge.wait(min(SSE_HEARTBEAT, ends - loop.time()))
            events, seq, gap = _take(bridge.drain(), epoch, seq)
            if events:
                for event in coalesce(events):
                    yield _sse_frame(event, epoch)
            else:
                yield ": ping\n\n"
            if not gap and authority.sessions.get(sid) is not live:
                gap = True
            if gap:
                yield _sse_frame(_gap(epoch, seq), epoch)
                return
            if bridge.closed:
                return   # overflow (resume from the last id replays the rest) or superseded
            if request is not None and await request.is_disconnected():
                return
    finally:
        _unregister(key, bridge, stream)


@router.get("/sessions/{sid}/events")
@_route
async def session_events(sid: str, request: Request, profile: str = "", after: str = "", wait: float = 20.0, bot: str = ""):
    """A chat's turn events after ``after`` (``epoch:seq`` from ``state``, ``messages`` or the last answer).

    JSON long-poll by default: waits up to ``wait`` seconds (at most WAIT_MAX) for the first event, then answers
    ``{events, cursor, snapshot_required}``. With ``Accept: text/event-stream``: SSE (``Last-Event-ID`` resumes)."""
    sse = "text/event-stream" in request.headers.get("accept", "").lower()
    _require("events_sse" if sse else "events_poll")
    sid = _session_id(sid)
    cursor = _parse_cursor(after or (request.headers.get("last-event-id", "") if sse else ""))
    if not isinstance(wait, (int, float)) or wait != wait:
        raise WatchError("invalid_params")
    wait = min(max(float(wait), 0.0), WAIT_MAX)
    authority, actor, live, sid = await _listen(request, bot or profile, sid)
    if sse:
        return StreamingResponse(sse_stream(request, authority, actor, live, sid, cursor),
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})
    return await _poll(authority, actor, live, sid, cursor, wait)


# ---------------------------------------------------------------------------------------------------------------------
# Phase 2: the bot's questions (clarify) and command approvals waiting in a chat
# ---------------------------------------------------------------------------------------------------------------------
#
# Hermes keeps every question and approval a turn waits on in the chat's ``PendingControls`` (``live.controls``,
# gateway/session_pending_controls.py): ``register`` / ``register_clarify`` put it there and publish
# ``approval.request`` / ``clarify.request`` to the chat's socket viewers; ``snapshot(session_id, generation)`` is what
# a viewer's ``attach`` reads back. The iPhone answers over its socket with ``approval.respond`` / ``clarify.respond``
# (gateway/session_controls.py), which is ``SessionAuthority.respond(actor, ref, generation, prompt_id, {choice|answer},
# kind=...)``: it lets in only a subscriber holding ``session:approve`` / ``session:respond``, then
# ``PendingControls.respond`` wakes the waiting agent thread (``resolve_gateway_approval`` with the exact request id, or
# ``resolve_gateway_clarify``) and publishes ``approval.settled`` / ``clarify.settled``, which takes the card off the
# iPhone. The watch's answer goes the same way, as Hermes's own ``/v1/runs`` answers one over HTTP
# (gateway/platforms/api_server_authority_runs.py ``respond_run``): attach without history, check the prompt is still
# there, ``respond``, detach. Listing reads the same ``snapshot`` without attaching (a poll every few seconds must not
# join and leave the chat).
#
# ``?bot=<profile>`` names the chat's bot. ``?profile=`` works too for the bot Hermes was started for, but Hermes
# forwards a plugin request with ``?profile=<another bot>`` to that bot's own plugin host, where no session authority
# runs; ``bot`` keeps the request in the gateway's own process, which serves every bot's chats
# (``_session_mutation_context`` picks that bot's authority, as for ``/api/sessions?profile=``).

ASK_TEXT_MAX = 16_000         # characters of an answer in the person's own words (Hermes takes 16384)
ASK_COMMAND_MAX = 8_000       # characters of a command the watch shows; a longer one may only be denied there
ASK_QUESTION_MAX = 4_000
ASK_CHOICE_MAX = 400
ASK_SUMMARY_MAX = 140
_ASK_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_APPROVAL_CHOICES = ("once", "session", "always", "deny")        # Hermes's own, in the order the watch offers them
_DECISIONS = {"approve": "once", "deny": "deny"}                   # the short form of ``choice``
_ASK_CAPABILITIES = frozenset({"session:read", "session:approve", "session:respond"})   # never submit, control, operator

asks_router = APIRouter(prefix="/watch")

_answered = OrderedDict()     # (subject, profile_id, sid, ask_id) -> (digest, answer, monotonic time)
_answered_lock = threading.Lock()


def _summary(text):
    first = next((line.strip() for line in str(text or "").splitlines() if line.strip()), "")
    first = " ".join(first.split())
    return first if len(first) <= ASK_SUMMARY_MAX else first[:ASK_SUMMARY_MAX - 1].rstrip() + "\u2026"


def ask_view(prompt):
    """One of Hermes's waiting prompts (``PendingControls.snapshot``) as the watch reads it, or None for one it doesn't
    show. Only what the card needs: the question and its choices; the command, why it needs approval and the choices
    Hermes offers for it. A command longer than ``ASK_COMMAND_MAX`` is cut and may only be denied from the watch."""
    if not isinstance(prompt, dict):
        return None
    ask_id, kind = prompt.get("prompt_id"), prompt.get("kind")
    if not isinstance(ask_id, str) or not _ASK_ID.match(ask_id):
        return None
    if kind == "clarify":
        choices = [_text(choice, ASK_CHOICE_MAX) for choice in prompt.get("choices") or []
                   if isinstance(choice, str) and choice.strip()]
        view = {"id": ask_id, "kind": "question", "question": _text(prompt.get("question"), ASK_QUESTION_MAX),
                "choices": choices, "multi_select": bool(prompt.get("multi_select")) and bool(choices),
                "allows_text": True}
    elif kind == "approval":
        offered = prompt.get("choices") or []
        command = prompt.get("command") if isinstance(prompt.get("command"), str) else ""
        description = prompt.get("description") if isinstance(prompt.get("description"), str) else ""
        whole = len(command) <= ASK_COMMAND_MAX
        choices = [choice for choice in _APPROVAL_CHOICES if choice in offered and (whole or choice == "deny")]
        if not choices:
            return None
        view = {"id": ask_id, "kind": "approval", "command": _text(command, ASK_COMMAND_MAX), "whole_command": whole,
                "description": _text(description, 1000), "summary": _summary(command or description),
                "choices": choices, "edit": "edit" in prompt}
        if isinstance(prompt.get("approval_kind"), str):   # Hermes's own word for a card that is not a command
            view["approval_kind"] = prompt["approval_kind"][:40]
        jobs = _job_names(prompt)
        if jobs:
            # A schedule card: allowing it means choosing which jobs to save (Hermes refuses an allow that names
            # none), and the watch has no such choice. It may only be denied there, like a command cut short.
            view["choices"] = [choice for choice in choices if choice == "deny"]
            view["jobs"] = jobs
            if not view["choices"]:
                return None
    else:
        return None
    timeout = prompt.get("timeout_s")
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
        view["timeout_s"] = timeout
    return view


def _job_names(prompt):
    """The jobs a schedule card lists (``PendingControls``: ``jobs`` = index, name, summary), names only; ``[]`` for
    every other prompt."""
    jobs = prompt.get("jobs") if isinstance(prompt, dict) else None
    if not isinstance(jobs, (list, tuple)):
        return []
    return [{"index": job.get("index"), "name": _text(job.get("name") if isinstance(job.get("name"), str) else "", 200)}
            for job in jobs[:50] if isinstance(job, dict)]


# A question asked in a turn the iPhone (or the Mac app) sent with ``clarify_batch`` does not wait in
# ``PendingControls``: Hermes sends the turn's whole clarify call, one question or several, as ONE server request
# ``clarify`` on the chat's stream (gateway/session_clarify_batch.py), answered per question with ``clarify.lock``
# (gateway/session_clarify_lock.py -> ``session_server_requests.lock_answer``). The watch reads such a request one
# question at a time, in order, as ordinary question rows (id ``<request id>:<question id>``), and its answer is that
# same lock under Hermes's own rule for who may settle a request (``may_settle``: the request went out on this
# authority's stream for this chat, the caller holds ``session:respond`` and is attached). The lock that answers the
# last question settles the request, and Hermes takes the card off every other screen.

def _open_requests(live, sid):
    try:
        from gateway.session_server_requests import open_requests
    except Exception:
        return []
    events = getattr(live, "event_stream", None)
    if events is None:
        return []
    try:
        return list(open_requests(events, sid))
    except Exception as exc:
        log.warning("hermes-hq-push: watch asks could not read open requests: %s", type(exc).__name__)
        return []


def _batch_questions(entry):
    """``(request id, [question dicts], {qid: locked answer})`` of one open clarify batch, or None."""
    if not isinstance(entry, dict) or entry.get("method") != "clarify":
        return None
    request_id, params = entry.get("id"), entry.get("params")
    questions = params.get("questions") if isinstance(params, dict) else None
    if not isinstance(request_id, str) or not isinstance(questions, list):
        return None
    questions = [q for q in questions if isinstance(q, dict) and isinstance(q.get("qid"), str) and q["qid"]]
    locked = params.get("answers") if isinstance(params.get("answers"), dict) else {}
    return (request_id, questions, locked) if questions else None


def batch_views(requests):
    """Open clarify batches as the watch reads them: for each, the first question nobody has answered yet."""
    views = []
    for entry in requests:
        batch = _batch_questions(entry)
        if batch is None:
            continue
        request_id, questions, locked = batch
        for index, question in enumerate(questions):
            if question["qid"] in locked:
                continue
            ask_id = f"{request_id}:{question['qid']}"
            if not _ASK_ID.match(ask_id):
                break
            choices = [_text(choice, ASK_CHOICE_MAX) for choice in question.get("choices") or []
                       if isinstance(choice, str) and choice.strip()]
            views.append({"id": ask_id, "kind": "question",
                          "question": _text(question.get("question"), ASK_QUESTION_MAX), "choices": choices,
                          "multi_select": bool(question.get("multi_select")) and bool(choices), "allows_text": True,
                          "batch": {"index": index + 1, "of": len(questions)}})
            break
    return views


def _answer_batch(authority, actor, live, sid, ask_id, answer):
    """Lock one answer of an open clarify batch. True: locked. None: no such question waits (any more)."""
    request_id, _, question_id = ask_id.partition(":")
    if not request_id.startswith("srq-") or not question_id:
        return None
    waiting = next((batch for batch in map(_batch_questions, _open_requests(live, sid))
                    if batch is not None and batch[0] == request_id), None)
    if waiting is None or question_id in waiting[2] or question_id not in [q["qid"] for q in waiting[1]]:
        return None
    from gateway.session_server_requests import lock_answer, may_settle
    try:
        remaining = lock_answer(request_id, question_id, answer,
                                session_ok=lambda session_id, events: may_settle(authority, actor, session_id, events))
    except ValueError:
        return None
    return None if remaining is None else True


def _ask_answer_in(body):
    """``("approval", {"choice": ...})`` or ``("clarify", {"answer": ...})`` from the watch's body: exactly one of
    ``choice`` (once, session, always, deny), ``decision`` (approve, deny) or ``answer`` (a choice's words or the
    person's own; ``""`` skips the question)."""
    if len(body) != 1 or not set(body) <= {"choice", "decision", "answer"}:
        raise WatchError("invalid_params")
    if "answer" in body:
        answer = body["answer"]
        if not isinstance(answer, str):
            raise WatchError("invalid_params")
        if len(answer) > ASK_TEXT_MAX:
            raise WatchError("text_too_long")
        return "clarify", {"answer": answer}
    choice = body.get("choice") if "choice" in body else _DECISIONS.get(body.get("decision"))
    if choice not in _APPROVAL_CHOICES:
        raise WatchError("invalid_choice")
    return "approval", {"choice": choice}


def _answered_get(key):
    with _answered_lock:
        found = _answered.get(key)
        if found is not None and time.monotonic() - found[2] > MEMO_TTL:
            del _answered[key]
            found = None
        return found


def _answered_put(key, digest, answer):
    with _answered_lock:
        _answered[key] = (digest, answer, time.monotonic())
        _answered.move_to_end(key)
        while len(_answered) > MEMO_MAX:
            _answered.popitem(last=False)


def _settled(key, digest):
    """The prompt is no longer waiting: this watch's own answer again (an exact retry), or 409/410."""
    found = _answered_get(key)
    if found is None:
        raise WatchError("ask_gone")
    if found[0] != digest:
        raise WatchError("already_answered")
    return {**found[1], "replayed": True}


async def _leave(authority, actor, snapshot):
    try:
        await authority.detach(actor, snapshot.subscription_id)
    except Exception as exc:   # the answer stands; a subscription left behind ends with the chat
        log.warning("hermes-hq-push: watch ask detach failed: %s", type(exc).__name__)


@asks_router.get("/asks")
@_route
async def asks(request: Request, session: str = "", bot: str = "", profile: str = ""):
    """The questions and approvals waiting in one chat: ``{"ok", "session_id", "working", "asks": [...]}``, an empty
    list when nothing waits (or no turn runs). Read-only: Hermes's own ``snapshot`` of the chat's waiting prompts."""
    _require("questions")
    sid = _session_id(session)
    authority, http_actor = _caller(request, bot or profile)
    actor = _actor(authority, http_actor)
    async with _owner_scope(authority):
        ref = await _authorize(authority, actor, sid, "session:read")
        sid = ref.session_id
        handle = await authority.resolve(actor, ref)
        working = handle.execution_state == "running"
        prompts = authority.sessions[sid].controls.snapshot(sid, handle.execution_generation) if working else ()
        batches = batch_views(_open_requests(authority.sessions[sid], sid)) if working else []
    return {"ok": True, "session_id": sid, "working": working,
            "asks": [view for view in map(ask_view, prompts) if view is not None] + batches}


@asks_router.post("/asks/{ask_id}")
@_route
async def answer_ask(ask_id: str, request: Request, session: str = "", bot: str = "", profile: str = ""):
    """Answer one waiting question or approval, as the iPhone's ``clarify.respond`` / ``approval.respond`` would.
    200 ``{"ok", "status": "resolved", "id", "kind"}``; an exact retry of an answer this watch gave answers the same
    with ``replayed``. 409 ``already_answered`` (answered meanwhile, or this watch answered it otherwise), 410
    ``ask_gone`` (answered elsewhere, timed out, or the turn ended)."""
    _require("approvals")
    sid = _session_id(session)
    if not isinstance(ask_id, str) or not _ASK_ID.match(ask_id):
        raise WatchError("invalid_params")
    kind, response = _ask_answer_in(await _json_body(request))
    authority, http_actor = _caller(request, bot or profile)
    from gateway.session_contract import SessionActor
    actor = SessionActor(http_actor.subject, authority.profile_id, _ASK_CAPABILITIES,
                         "hq-watch-ask:" + uuid.uuid4().hex[:16])
    key = (actor.subject, authority.profile_id, sid, ask_id)
    digest = hashlib.sha256(json.dumps([kind, response], sort_keys=True).encode()).hexdigest()
    async with _owner_scope(authority):
        ref = await _authorize(authority, actor, sid, "session:read")
        snapshot = await authority.attach(actor, ref, history=False)   # the prompts only, as /v1/runs does
        try:
            if ask_id.startswith("srq-"):
                # One question of a clarify batch (a turn sent with ``clarify_batch``): Hermes's own ``clarify.lock``.
                if kind != "clarify":
                    raise WatchError("wrong_kind")
                sid = ref.session_id
                if _answer_batch(authority, actor, authority.sessions.get(sid), sid, ask_id, response["answer"]) is None:
                    return _settled(key, digest)
                answer = {"ok": True, "status": "resolved", "id": ask_id, "kind": "question"}
                _answered_put(key, digest, answer)
                return answer
            prompt = next((p for p in snapshot.prompts if isinstance(p, dict) and p.get("prompt_id") == ask_id), None)
            if prompt is None:
                return _settled(key, digest)
            if prompt.get("kind") != kind:
                raise WatchError("wrong_kind")
            if kind == "approval":
                if response["choice"] not in (prompt.get("choices") or ()):
                    raise WatchError("invalid_choice")
                command = prompt.get("command") if isinstance(prompt.get("command"), str) else ""
                if response["choice"] != "deny" and len(command) > ASK_COMMAND_MAX:
                    raise WatchError("command_too_long")   # the watch never showed all of it
                if response["choice"] != "deny" and _job_names(prompt):
                    raise WatchError("jobs_need_iphone")   # which jobs to save is chosen on the iPhone
            try:
                result = await authority.respond(actor, ref, prompt.get("execution_generation"), ask_id, response,
                                                 kind=kind)
            except Exception as exc:
                if _is_store_error(exc) and getattr(exc, "reason", "") in ("stale_generation", "approval_not_pending"):
                    raise WatchError("ask_gone") from None   # the turn moved on while we looked
                raise
        finally:
            await _leave(authority, actor, snapshot)
    if not isinstance(result, dict) or result.get("status") != "resolved":
        raise WatchError("already_answered")
    answer = {"ok": True, "status": "resolved", "id": ask_id, "kind": "question" if kind == "clarify" else "approval"}
    _answered_put(key, digest, answer)
    return answer


# Phase 3 (model, reasoning, favorites) is not a route yet: its capability flags are false.
