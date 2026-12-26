"""Scheduled Chief-of-Staff check-ins delivered directly to Bot Chat in ONE turn (0.6.0).

Replaces 0.3–0.5's agent-mode "brief" cron job, which ran tools in an isolated cron session and
relayed only text into Bot Chat (losing `proactive_task_deck` cards and triggering an unfenced
second LLM turn). [proactivity-080] Such a job is converted (or removed) once by `reconcile`, and
then the brief code is gone; `is_legacy_brief_prompt` keeps a straggler silent and tool-less.

Now each enabled check-in slot (`morning`, optional `midday`) is a `no_agent=True` script cron
job (`deliver="bot-chat"`, `catch_up=True`, `grace_minutes=180`):
1. At the scheduled local time, Hermes executes `<home>/scripts/hermes-hq-proactive-checkin.sh`
   (0 LLM tokens) which prints `Check-in`.
2. Hermes delivers `[Cronjob "Proactivity" output — ...]\n\nCheck-in` into Bot Chat through its
   durable delivery queue (handling gateway-down deferral and busy-chat FIFO queueing).
3. `pre_llm_call` recognizes the check-in marker, opens the persistent read-only fence, builds
   the pre-fetched Chief-of-Staff packet, and injects ephemeral instructions via `{"context": ...}`.
4. Everything runs in ONE fenced Bot Chat turn, so `proactive_task_deck` cards render natively.

[proactivity-080] Each script is also a gate. The plugin writes ``skip <epoch>`` to a small file
in its data folder while a run should not happen (Proactivity is paused, the morning check-in
already ran today, or the night-before heads-up has nothing early tomorrow to look at), and the
script then prints nothing: Hermes posts nothing and starts no model. A missing, unreadable or
expired gate always lets the run go ahead, and the in-chat checks still apply.
"""
from __future__ import annotations

import logging
import os
import re
import shlex
import tempfile
from contextlib import contextmanager
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

try:
    from . import clock, policy, turns
except ImportError:  # pragma: no cover - loaded via spec_from_file_location
    import importlib.util
    import sys

    def _load(mod_name: str, filename: str):
        existing = sys.modules.get(mod_name)
        if existing is not None:
            return existing
        spec = importlib.util.spec_from_file_location(mod_name, Path(__file__).with_name(filename))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod

    policy = _load("hermes_hq_proactive_policy", "policy.py")
    clock = _load("hermes_hq_proactive_clock", "clock.py")
    turns = _load("hermes_hq_proactive_turns", "turns.py")

logger = logging.getLogger("hermes-hq-proactive")

SCRIPT_NAME = "hermes-hq-proactive-checkin.sh"            # morning (name kept so older jobs migrate in place)
MIDDAY_SCRIPT_NAME = "hermes-hq-proactive-midday.sh"       # [proactivity-080] its own gate
EVENING_SCRIPT_NAME = "hermes-hq-proactive-evening.sh"     # [proactivity-080] night-before gate
SCRIPT_HEADER_1 = "#!/usr/bin/env bash"
SCRIPT_HEADER_2 = "# hermes-hq-proactive: prints the check-in trigger line. Do not edit."
SCRIPT_BODY = f"{SCRIPT_HEADER_1}\n{SCRIPT_HEADER_2}\necho 'Check-in'\n"   # the body with no gate
SLOT_SCRIPTS: Dict[str, str] = {"morning": SCRIPT_NAME, "midday": MIDDAY_SCRIPT_NAME, "evening": EVENING_SCRIPT_NAME}
GATE_FILES: Dict[str, str] = {"morning": "gate-morning", "midday": "gate-midday", "evening": "gate-evening"}
_SCRIPT_LINE: Dict[str, str] = {"morning": "Check-in", "midday": "Check-in", "evening": "Night-before heads-up"}
EVENING_GATE_FRESH = timedelta(hours=2)      # a "nothing early tomorrow" answer older than this is not trusted
EVENING_GATE_SLACK = timedelta(minutes=45)   # a late-firing run still counts as tonight's

JOB_MARK = "[hermes-hq-proactive:checkin]"
LEGACY_JOB_MARK = "[hermes-hq-proactive:brief]"   # 0.3–0.5's agent-mode brief job
RADAR_MARK = turns.RADAR_MARK
EVENING_MARK = turns.EVENING_MARK
SLOTS: Dict[str, str] = {
    "morning": turns.CHECKIN_JOB_MORNING,
    "midday": turns.CHECKIN_JOB_MIDDAY,
    "evening": turns.EVENING_JOB_NAME,
    "radar": turns.RADAR_JOB_NAME,
}
META_JOB_ID: Dict[str, str] = {
    "morning": "brief_job_id",      # reuses 0.5 key so existing job migrates cleanly in place
    "midday": "midday_job_id",
    "evening": "evening_job_id",
    "radar": "radar_job_id",
}
META_JOB_STATE = "brief_job_state"
META_MIDDAY_STATE = "midday_job_state"
META_EVENING_STATE = "evening_job_state"
META_RADAR_STATE = "radar_job_state"
META_MORNING_SINCE = "morning_schedule_since"   # [proactivity-080]
META_MORNING_DONE = "morning_done_until"        # [proactivity-080] once-a-day guard
META_MISSED = "missed_checkin"                  # [proactivity-080]
META_LEGACY_DONE = "legacy_brief_migrated"      # [proactivity-080] set once no 0.3–0.5 brief job is left
SILENT = "[SILENT]"


def said_nothing(reply: str) -> bool:
    """Hermes shows none of these to the user, however the model dressed them up: ``[silent]``, ``**[SILENT]**.``"""
    return re.sub(r"[\s`*_.!\[\]]", "", reply or "").upper() in ("", "SILENT", "NOREPLY")

_LEGACY_PROMPT_RE = re.compile(r"(?:^|\n)\s*" + re.escape(JOB_MARK) + r"\s*(?:$|\n)")


def _cron_jobs():
    from cron import jobs as cron_jobs

    return cron_jobs


def bot_home() -> Optional[Path]:
    """The Hermes home of the active bot, or None when unavailable."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        return None


@contextmanager
def _cron_home(home: Optional[Path]) -> Iterator[None]:
    if home is None:
        yield
        return
    cron_jobs = _cron_jobs()
    token = None
    try:
        from hermes_constants import get_hermes_home, set_hermes_home_override

        if Path(get_hermes_home()).resolve() != Path(home).resolve():
            token = set_hermes_home_override(str(home))
    except Exception:
        token = None
    try:
        with cron_jobs.use_cron_store(home):
            yield
    finally:
        if token is not None:
            from hermes_constants import reset_hermes_home_override

            reset_hermes_home_override(token)


def script_body(slot: str = "morning", gate: Optional[Path] = None) -> str:
    """The trigger script for *slot*. With a *gate* file it prints nothing while the plugin says to skip."""
    line = _SCRIPT_LINE.get(slot, "Check-in")
    if gate is None:
        return f"{SCRIPT_HEADER_1}\n{SCRIPT_HEADER_2}\necho '{line}'\n"
    return (
        f"{SCRIPT_HEADER_1}\n{SCRIPT_HEADER_2}\n"
        "# Prints nothing while the plugin's gate file says skip (paused, already ran today, or nothing to\n"
        "# look at), so Hermes posts nothing and starts no model. Anything else lets the run go ahead.\n"
        f"gate={shlex.quote(Path(gate).as_posix())}\n"
        'if [ -r "$gate" ]; then\n'
        '  read -r word until < "$gate" || true\n'
        '  case "$until" in\n'
        "    ''|*[!0-9]*) ;;\n"
        '    *) if [ "$word" = "skip" ] && [ "$(date +%s)" -lt "$until" ]; then exit 0; fi ;;\n'
        "  esac\n"
        "fi\n"
        f"echo '{line}'\n"
    )


def gate_path(store: Any, slot: str) -> Optional[Path]:
    """Where *slot*'s gate file lives (the plugin's data folder), or None for a store without one."""
    data_dir = getattr(store, "data_dir", None)
    if data_dir is None or slot not in GATE_FILES:
        return None
    return Path(data_dir) / GATE_FILES[slot]


def install_script(home: Optional[Path], *, slot: str = "morning", gate: Optional[Path] = None) -> Optional[Path]:
    """Atomically install *slot*'s script under `<home>/scripts/` (0755) if missing/changed."""
    if home is None:
        return None
    scripts_dir = Path(home) / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    target = scripts_dir / SLOT_SCRIPTS.get(slot, SCRIPT_NAME)
    body = script_body(slot, gate)
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == body:
            os.chmod(target, 0o755)
            return target
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".hq-proactive-", dir=str(scripts_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(tmp_name, 0o755)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def remove_script(home: Optional[Path], *, slot: str = "morning") -> bool:
    """Remove *slot*'s trigger script only if it still carries our exact two-line header."""
    if home is None:
        return False
    target = Path(home) / "scripts" / SLOT_SCRIPTS.get(slot, SCRIPT_NAME)
    if not target.is_file():
        return False
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    if len(lines) >= 2 and lines[0] == SCRIPT_HEADER_1 and lines[1] == SCRIPT_HEADER_2:
        try:
            target.unlink()
            return True
        except OSError:
            return False
    return False


def schedule_for(hhmm: str, days: str = "daily") -> str:
    """Turn `'HH:MM'` + `'daily'|'weekdays'` into a 5-field cron expression."""
    hh, mm = policy.parse_hhmm(str(hhmm or "08:00"), (8, 0))
    dow = "1-5" if str(days or "daily").strip().lower() == "weekdays" else "*"
    return f"{mm} {hh} * * {dow}"


def radar_schedule(settings: Mapping[str, Any]) -> str:
    """Compute a waking-hours 5-field cron expression for silent daytime live radar."""
    try:
        interval = int(settings.get("live_radar_hours") or 0)
    except (TypeError, ValueError):
        interval = 0
    if interval not in (2, 3, 4):
        interval = 3

    qs_h, _ = policy.parse_hhmm(str(settings.get("quiet_start") or "22:00"), (22, 0))
    qe_h, qe_m = policy.parse_hhmm(str(settings.get("quiet_end") or "08:00"), (8, 0))
    wake_h = (qe_h + (1 if qe_m > 0 else 0)) % 24
    if qs_h == qe_h:
        waking = list(range(8, 22))
    elif wake_h < qs_h:
        waking = list(range(wake_h, qs_h))
    else:
        waking = [h for h in range(24) if h >= wake_h or h < qs_h]
    if not waking:
        waking = list(range(9, 21))

    morning_on = bool(settings.get("morning_checkin", True))
    m_h, _ = policy.parse_hhmm(str(settings.get("checkin_time") or "08:00"), (8, 0))

    midday_on = bool(settings.get("midday_checkin", False))
    mid_h, _ = policy.parse_hhmm(str(settings.get("midday_time") or "13:00"), (13, 0))

    waking_set = set(waking)
    # Start one interval after morning check-in when morning is on, else at first waking hour.
    start_h = (m_h + interval) % 24 if morning_on else waking[0]
    hours: list[int] = []
    if start_h in waking_set:
        idx = waking.index(start_h)
        hours = waking[idx::interval]
    else:
        # Walk waking hours in order, keeping entries spaced by `interval` and not colliding with morning.
        for h in waking:
            if morning_on and h == m_h:
                continue
            if not hours or (h - hours[-1]) % 24 >= interval:
                hours.append(h)

    if morning_on:
        hours = [h for h in hours if h != m_h]
    if midday_on:
        filtered = [h for h in hours if abs(h - mid_h) > 1]
        if filtered:
            hours = filtered
    if bool(settings.get("evening_lookahead", False)):
        ev_h, _ = policy.parse_hhmm(str(settings.get("evening_time") or "20:30"), (20, 30))
        filtered_ev = [h for h in hours if h != ev_h]
        if filtered_ev:
            hours = filtered_ev

    if not hours:
        fallback = [h for h in waking if not (morning_on and h == m_h)] or waking
        hours = [fallback[len(fallback) // 2]]

    hours = sorted(set(hours))
    dow = "1-5" if str(settings.get("checkin_days") or "daily").strip().lower() == "weekdays" else "*"
    return f"0 {','.join(str(h) for h in hours)} * * {dow}"


def evening_schedule(settings: Mapping[str, Any]) -> str:
    """Night-before heads-up schedule: every evening, or [proactivity-080] with "Active days" set to
    weekdays only on the evenings before one (Sunday to Thursday)."""
    hh, mm = policy.parse_hhmm(str(settings.get("evening_time") or "20:30"), (20, 30))
    dow = "0-4" if str(settings.get("checkin_days") or "daily").strip().lower() == "weekdays" else "*"
    return f"{mm} {hh} * * {dow}"


def _slot_wanted(settings: Mapping[str, Any], slot: str) -> bool:
    if not settings.get("enabled"):
        return False
    if str(settings.get("autonomy_mode") or "prep").lower() == "observe":
        return False
    # [proactivity-080] "Only on the Proactivity page" means nothing is posted in chat, so no
    # check-in or heads-up job runs (like "Keep Track Only"); the hourly scan keeps the page current.
    if str(settings.get("finds_go_to") or "chat").strip().lower() == "page":
        return False
    if slot == "morning":
        return bool(settings.get("morning_checkin", True))
    if slot == "midday":
        return bool(settings.get("midday_checkin", False))
    if slot == "evening":
        return bool(settings.get("evening_lookahead", True))
    if slot == "radar":
        try:
            hours = int(settings.get("live_radar_hours") or 0)
        except (TypeError, ValueError):
            hours = 0
        return hours in (2, 3, 4) and bool(settings.get("scout_tools_enabled", True))
    return False


def _slot_schedule(settings: Mapping[str, Any], slot: str) -> str:
    if slot == "radar":
        return radar_schedule(settings)
    if slot == "evening":
        return evening_schedule(settings)
    if slot == "midday":
        # [proactivity-080] One "Active days" rule for every check-in (midday was weekdays only).
        return schedule_for(str(settings.get("midday_time") or "13:00"), str(settings.get("checkin_days") or "daily"))
    return schedule_for(str(settings.get("checkin_time") or "08:00"), str(settings.get("checkin_days") or "daily"))


def _slot_mark(slot: str) -> str:
    if slot == "radar":
        return turns.radar_prompt()
    if slot == "evening":
        return turns.evening_prompt()
    return f"{JOB_MARK}:{slot}"


def _find_slot_job(cron_jobs: Any, store: Any, slot: str) -> Optional[Dict[str, Any]]:
    meta_key = META_JOB_ID[slot]
    job_id = store.get_meta(meta_key)
    if job_id:
        job = cron_jobs.get_job(job_id)
        if job is not None:
            return job
    want_mark = RADAR_MARK if slot == "radar" else (EVENING_MARK if slot == "evening" else _slot_mark(slot))
    want_name = SLOTS[slot]
    for job in cron_jobs.list_jobs(include_disabled=True):
        prompt = str(job.get("prompt") or "")
        if want_mark in prompt:
            store.set_meta(meta_key, str(job["id"]))
            return job
        if slot not in ("radar", "evening") and job.get("script") in (SCRIPT_NAME, MIDDAY_SCRIPT_NAME) and job.get("name") == want_name:
            store.set_meta(meta_key, str(job["id"]))
            return job
        if slot == "morning" and not store.get_meta(META_LEGACY_DONE) and is_legacy_brief_prompt(prompt):
            # A 0.3–0.5 brief job becomes the morning check-in in place (see _retire_legacy_jobs).
            store.set_meta(meta_key, str(job["id"]))
            return job
    return None


def is_legacy_brief_prompt(text: str) -> bool:
    """[proactivity-080] The prompt of a 0.3–0.5 agent-mode brief job (its own mark, or the bare
    check-in mark it used before slots had names)."""
    body = str(text or "")
    return LEGACY_JOB_MARK in body or bool(_LEGACY_PROMPT_RE.search(body))


def _retire_legacy_jobs(cron_jobs: Any, store: Any) -> None:
    """[proactivity-080] One-time: remove any 0.3–0.5 brief job the morning slot did not take over
    (a second copy, or one left while the morning check-in is off), then remember it is done."""
    keep = str(store.get_meta(META_JOB_ID["morning"]) or "")
    for job in list(cron_jobs.list_jobs(include_disabled=True)):
        if str(job.get("id")) == keep or not is_legacy_brief_prompt(str(job.get("prompt") or "")):
            continue
        cron_jobs.remove_job(job["id"])
        logger.info("hermes-hq-proactive: removed an old brief job (%s)", job.get("id"))
    store.set_meta(META_LEGACY_DONE, "1")


@contextmanager
def _reconcile_lock(store: Any) -> Iterator[None]:
    """Cross-process exclusive lock so concurrent reconciles never create duplicate slot jobs."""
    data_dir = getattr(store, "data_dir", None)
    if fcntl is None or data_dir is None:
        yield
        return
    lock_dir = Path(data_dir)
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / ".checkin.lock"
    fh = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def _register_with_scheduler(cron_jobs: Any, job: Dict[str, Any]) -> bool:
    """Verify/refresh trigger registration with Hermes's active cron scheduler provider."""
    if getattr(cron_jobs, "__name__", "") != "cron.jobs":
        return True
    try:
        from cron.scheduler_provider import resolve_cron_scheduler

        resolve_cron_scheduler().register_job(job)
        return True
    except Exception:
        logger.warning("hermes-hq-proactive: failed to register cron trigger for job %s", job.get("id"), exc_info=True)
        return False


# [proactivity-080] What each slot's job must look like, one table instead of two create/update
# pairs. Every slot keeps its own cron job. Check-ins are script jobs that post in Bot Chat (no
# model starts the turn); the heads-ups are quiet agent jobs (the night-before one with a gate script).
_CHECKIN_JOB = dict(deliver="bot-chat", no_agent=True, catch_up=True, grace_minutes=180)
_LOOK_JOB = dict(deliver="local", no_agent=False, catch_up=False)


def _job_fields(settings: Mapping[str, Any], slot: str, *, home: Optional[Path]) -> Dict[str, Any]:
    fields: Dict[str, Any] = dict(prompt=_slot_mark(slot), schedule=_slot_schedule(settings, slot), name=SLOTS[slot])
    if slot in ("radar", "evening"):
        fields.update(_LOOK_JOB, script=EVENING_SCRIPT_NAME if (slot == "evening" and home is not None) else None)
    else:
        fields.update(_CHECKIN_JOB, script=SLOT_SCRIPTS[slot])
    return fields


def _create_job(cron_jobs: Any, fields: Mapping[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Create one job from *fields*: ``(job, registered_with_the_scheduler)``."""
    create_fields = {k: v for k, v in fields.items() if v is not None}
    if getattr(cron_jobs, "__name__", "") != "cron.jobs":
        # Test stand-in schedule: fall back cleanly if the fake only accepts the basic kwargs.
        try:
            return cron_jobs.create_job(**create_fields), True
        except TypeError:
            return cron_jobs.create_job(
                prompt=fields["prompt"], schedule=fields["schedule"], name=fields["name"], deliver=fields["deliver"]
            ), True
    try:
        from cron.scheduler import create_job_with_scheduler_registration as create
    except Exception:
        job = cron_jobs.create_job(**create_fields)
        return job, _register_with_scheduler(cron_jobs, job)
    try:
        return create(**create_fields), True
    except Exception as exc:
        saved = getattr(exc, "job", None) or (exc.args[0] if exc.args and isinstance(exc.args[0], dict) else None)
        if isinstance(saved, dict) and saved.get("id"):
            # Job persisted, but trigger registration failed — report degraded so next reconcile retries!
            return saved, False
        raise


def _job_has(job: Mapping[str, Any], key: str) -> Any:
    """A job's current value for one of the *fields* keys, read the way Hermes stores it."""
    if key == "schedule":
        return (job.get("schedule") or {}).get("expr")
    if key == "grace_minutes":
        return int(job.get("grace_minutes") or 0)
    if key == "script":
        return job.get("script") or None
    if key in ("no_agent", "catch_up"):
        return bool(job.get(key, False))
    return job.get(key)


def _ensure_job(cron_jobs: Any, job: Optional[Dict[str, Any]], fields: Mapping[str, Any]) -> Tuple[Dict[str, Any], bool]:
    """Create a slot's job from *fields*, or bring the existing *job* in line with them (re-enabling it)."""
    if job is None:
        return _create_job(cron_jobs, fields)
    updates = {key: want for key, want in fields.items() if _job_has(job, key) != want}
    if not job.get("enabled", True):
        updates.update(enabled=True, state="scheduled")
    if not updates:
        # Even when fields already match, ensure the scheduler trigger is registered.
        return job, _register_with_scheduler(cron_jobs, job)
    try:
        updated = cron_jobs.update_job(job["id"], updates)
        result = updated if isinstance(updated, dict) else job
        return result, _register_with_scheduler(cron_jobs, result)
    except Exception:
        # Invariants may reject flipping an older job's mode in place: remove & recreate once.
        logger.debug("hermes-hq-proactive: migrating job %s via recreate", job.get("id"), exc_info=True)
        try:
            cron_jobs.remove_job(job["id"])
        except Exception:
            pass
        return _create_job(cron_jobs, fields)


def reconcile(
    store: Any,
    *,
    cron_jobs: Any = None,
    home: Optional[Path] = None,
    early_tomorrow: Optional[Callable[[datetime], bool]] = None,
) -> Dict[str, str]:
    """Reconcile `morning`/`midday` check-in jobs, silent `evening` night-before look, and optional `radar` job."""
    try:
        cron_jobs = cron_jobs or _cron_jobs()
    except Exception:
        store.set_meta(META_JOB_STATE, "unavailable")
        store.set_meta(META_MIDDAY_STATE, "unavailable")
        store.set_meta(META_EVENING_STATE, "unavailable")
        store.set_meta(META_RADAR_STATE, "unavailable")
        return {"morning": "unavailable", "midday": "unavailable", "evening": "unavailable", "radar": "unavailable"}

    effective_home = home
    if effective_home is None and getattr(cron_jobs, "__name__", "") == "cron.jobs":
        effective_home = bot_home()

    try:
        with _reconcile_lock(store):
            with _cron_home(effective_home):
                states = _reconcile_inner(store, cron_jobs, home=effective_home)
    except Exception:
        logger.debug("hermes-hq-proactive: check-in jobs not reconciled", exc_info=True)
        return {"morning": "unavailable", "midday": "unavailable", "evening": "unavailable", "radar": "unavailable"}
    try:
        refresh_gates(store, early_tomorrow=early_tomorrow)
    except Exception:
        logger.debug("hermes-hq-proactive: gates not refreshed", exc_info=True)
    return states


def _reconcile_inner(store: Any, cron_jobs: Any, *, home: Optional[Path]) -> Dict[str, str]:
    settings = store.get_settings()
    want_morning = _slot_wanted(settings, "morning")
    want_midday = _slot_wanted(settings, "midday")
    want_evening = _slot_wanted(settings, "evening")
    want_radar = _slot_wanted(settings, "radar")
    for script_slot, want_script in (("morning", want_morning), ("midday", want_midday), ("evening", want_evening)):
        if want_script:
            install_script(home, slot=script_slot, gate=gate_path(store, script_slot))
        else:
            remove_script(home, slot=script_slot)

    states: Dict[str, str] = {}
    for slot, want in (("morning", want_morning), ("midday", want_midday), ("evening", want_evening), ("radar", want_radar)):
        meta_key = META_JOB_ID[slot]
        job = _find_slot_job(cron_jobs, store, slot)
        if not want:
            if job is not None:
                cron_jobs.remove_job(job["id"])
            if store.get_meta(meta_key):
                store.set_meta(meta_key, "")
            states[slot] = "off"
        else:
            fields = _job_fields(settings, slot, home=home)
            if slot == "morning" and (
                job is None or _job_has(job, "schedule") != fields["schedule"] or not job.get("enabled", True)
            ):
                # [proactivity-080] Since when this morning time is in force (a missed check-in is only
                # one the schedule really asked for).
                store.set_meta(META_MORNING_SINCE, policy.iso_utc())
            ensured, reg_ok = _ensure_job(cron_jobs, job, fields)
            if ensured.get("id") and (job is None or str(ensured["id"]) != str(job.get("id"))):
                store.set_meta(meta_key, str(ensured["id"]))
            if job is None:
                logger.info("hermes-hq-proactive: %s job created (%s)", slot, fields["schedule"])
            states[slot] = "on" if reg_ok else "degraded"

    if not store.get_meta(META_LEGACY_DONE):
        _retire_legacy_jobs(cron_jobs, store)

    if store.get_meta(META_JOB_STATE) != states["morning"]:
        store.set_meta(META_JOB_STATE, states["morning"])
    if store.get_meta(META_MIDDAY_STATE) != states["midday"]:
        store.set_meta(META_MIDDAY_STATE, states["midday"])
    if store.get_meta(META_EVENING_STATE) != states["evening"]:
        store.set_meta(META_EVENING_STATE, states["evening"])
    if store.get_meta(META_RADAR_STATE) != states["radar"]:
        store.set_meta(META_RADAR_STATE, states["radar"])
    if not want_morning:
        if store.get_meta(META_MORNING_SINCE):
            store.set_meta(META_MORNING_SINCE, "")
        if store.get_meta(META_MISSED):
            store.set_meta(META_MISSED, "")
    return states


# ── Gates (0.8.0) ─────────────────────────────────────────────────────────────

def write_gate(store: Any, slot: str, skip_until: Optional[datetime]) -> Optional[str]:
    """Write *slot*'s gate: ``skip <epoch>`` until *skip_until*, else ``wake 0``. Returns the line."""
    path = gate_path(store, slot)
    if path is None:
        return None
    now = policy.utc_now()
    if skip_until is not None and skip_until > now:
        line = f"skip {int(skip_until.timestamp())}"
    else:
        line = "wake 0"
    try:
        if path.is_file() and path.read_text(encoding="utf-8").strip() == line:
            return line
    except OSError:
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".gate-", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(line + "\n")
        os.replace(tmp_name, path)
    except OSError:
        logger.debug("hermes-hq-proactive: gate %s not written", slot, exc_info=True)
        return None
    return line


def _pause_end(settings: Mapping[str, Any], now: datetime) -> Optional[datetime]:
    until = policy.parse_iso(str(settings.get("paused_until") or ""))
    return until if (until is not None and until > now) else None


def next_evening_run(settings: Mapping[str, Any], now_local: datetime) -> Optional[datetime]:
    """The night-before heads-up this gate decides about (local, aware): tonight's, unless it is
    more than a little past, then the next evening the schedule runs."""
    hh, mm = policy.parse_hhmm(str(settings.get("evening_time") or "20:30"), (20, 30))
    weekdays = str(settings.get("checkin_days") or "daily").strip().lower() == "weekdays"
    tz = now_local.tzinfo
    for offset in range(8):
        day = (now_local + timedelta(days=offset)).date()
        # Evenings before an active day: Sunday (6) to Thursday (3) when weekdays only.
        if weekdays and day.weekday() in (4, 5):
            continue
        at = datetime.combine(day, dt_time(hh, mm), tzinfo=tz)
        if at + EVENING_GATE_SLACK > now_local:
            return at
    return None


def evening_skip_until(
    settings: Mapping[str, Any],
    *,
    now_utc: datetime,
    early_tomorrow: Optional[Callable[[datetime], bool]] = None,
) -> Optional[datetime]:
    """[proactivity-080] Until when the night-before heads-up may be skipped with no model turn, or None.

    It is skipped when quiet hours cover its time, or when there is no pre-fetch (the read-only CLI is
    off) and nothing local is early tomorrow. That second answer is only trusted for two hours, so a
    gate the hourly scan has not refreshed lets the run go ahead."""
    now_local = clock.to_local(now_utc)
    run = next_evening_run(settings, now_local)
    if run is None:
        return None
    run_end = (run + EVENING_GATE_SLACK).astimezone(timezone.utc)
    if policy.is_quiet_hours(run, str(settings.get("quiet_start") or "22:00"), str(settings.get("quiet_end") or "08:00")):
        return run_end
    if settings.get("cli_read_enabled", False) or early_tomorrow is None:
        return None
    try:
        if early_tomorrow(run):
            return None
    except Exception:
        return None
    return min(run_end, now_utc + EVENING_GATE_FRESH)


def refresh_gates(
    store: Any,
    *,
    settings: Optional[Mapping[str, Any]] = None,
    now_utc: Optional[datetime] = None,
    early_tomorrow: Optional[Callable[[datetime], bool]] = None,
) -> Dict[str, Optional[str]]:
    """Rewrite every gate from the settings and what is known now. Cheap; safe to call often."""
    cfg = settings if settings is not None else store.get_settings()
    now = now_utc or policy.utc_now()
    pause = _pause_end(cfg, now)
    done = policy.parse_iso(str(store.get_meta(META_MORNING_DONE) or ""))
    morning = max([t for t in (pause, done) if t is not None and t > now], default=None)
    evening = evening_skip_until(cfg, now_utc=now, early_tomorrow=early_tomorrow)
    if pause is not None:
        evening = max(pause, evening) if evening is not None else pause
    return {
        "morning": write_gate(store, "morning", morning),
        "midday": write_gate(store, "midday", pause),
        "evening": write_gate(store, "evening", evening),
    }


def mark_morning_done(store: Any, *, now_utc: Optional[datetime] = None) -> None:
    """[proactivity-080] The morning check-in ran: no second one today, even if its time moves later."""
    now = now_utc or policy.utc_now()
    until = clock.next_midnight(clock.to_local(now)).astimezone(timezone.utc)
    store.set_meta(META_MORNING_DONE, policy.iso_utc(until))
    if store.get_meta(META_MISSED):
        store.set_meta(META_MISSED, "")
    try:
        refresh_gates(store, now_utc=now)
    except Exception:
        logger.debug("hermes-hq-proactive: morning gate not refreshed", exc_info=True)


def morning_ran_today(store: Any, *, local_date: str, exclude_id: str = "") -> bool:
    """True when a morning check-in already ran (or is running) on *local_date*. Ones that never
    finished (timed out or failed) do not count, so the one retry still works."""
    for row in store.list_checkins(limit=60):
        if row.get("slot") != "morning" or row.get("local_date") != local_date:
            continue
        if exclude_id and row.get("id") == exclude_id:
            continue
        if str(row.get("outcome") or "") not in ("timed_out", "failed"):
            return True
    return False
