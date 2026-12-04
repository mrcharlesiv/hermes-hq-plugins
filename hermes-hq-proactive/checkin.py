"""Scheduled Chief-of-Staff check-ins delivered directly to Bot Chat in ONE turn (0.6.0).

Replaces 0.3–0.5's agent-mode cron job (`brief_job.py`), which ran tools in an isolated cron
session and relayed only text into Bot Chat (losing `proactive_task_deck` cards and triggering
an unfenced second LLM turn).

Now each enabled check-in slot (`morning`, optional `midday`) is a `no_agent=True` script cron
job (`deliver="bot-chat"`, `catch_up=True`, `grace_minutes=180`):
1. At the scheduled local time, Hermes executes `<home>/scripts/hermes-hq-proactive-checkin.sh`
   (0 LLM tokens) which prints `Check-in`.
2. Hermes delivers `[Cronjob "Proactivity" output — ...]\n\nCheck-in` into Bot Chat through its
   durable delivery queue (handling gateway-down deferral and busy-chat FIFO queueing).
3. `pre_llm_call` recognizes the check-in marker, opens the persistent read-only fence, builds
   the pre-fetched Chief-of-Staff packet, and injects ephemeral instructions via `{"context": ...}`.
4. Everything runs in ONE fenced Bot Chat turn, so `proactive_task_deck` cards render natively.
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

try:
    from . import policy, turns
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
    turns = _load("hermes_hq_proactive_turns", "turns.py")

logger = logging.getLogger("hermes-hq-proactive")

SCRIPT_NAME = "hermes-hq-proactive-checkin.sh"
SCRIPT_HEADER_1 = "#!/usr/bin/env bash"
SCRIPT_HEADER_2 = "# hermes-hq-proactive: prints the check-in trigger line. Do not edit."
SCRIPT_BODY = f"{SCRIPT_HEADER_1}\n{SCRIPT_HEADER_2}\necho 'Check-in'\n"

JOB_MARK = "[hermes-hq-proactive:checkin]"
LEGACY_JOB_MARK = "[hermes-hq-proactive:brief]"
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
SILENT = "[SILENT]"

_RUN_ID = re.compile(r"^cron_(.+)_\d{8}_\d{6}$")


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


def install_script(home: Optional[Path]) -> Optional[Path]:
    """Atomically install `<home>/scripts/hermes-hq-proactive-checkin.sh` (0755) if missing/changed."""
    if home is None:
        return None
    scripts_dir = Path(home) / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    target = scripts_dir / SCRIPT_NAME
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == SCRIPT_BODY:
            os.chmod(target, 0o755)
            return target
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".hq-proactive-", dir=str(scripts_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(SCRIPT_BODY)
        os.chmod(tmp_name, 0o755)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def remove_script(home: Optional[Path]) -> bool:
    """Remove our trigger script only if it still carries our exact two-line header."""
    if home is None:
        return False
    target = Path(home) / "scripts" / SCRIPT_NAME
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

    morning_on = bool(settings.get("morning_checkin", settings.get("daily_brief_enabled", True)))
    checkin_time = str(settings.get("checkin_time") or "").strip()
    if checkin_time:
        m_h, _ = policy.parse_hhmm(checkin_time, (8, 0))
    else:
        m_h = max(0, min(23, int(settings.get("brief_hour", 8))))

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
    """Daily night-before lookahead schedule (runs every evening, including Sunday before Monday)."""
    return schedule_for(str(settings.get("evening_time") or "20:30"), "daily")


def _slot_wanted(settings: Mapping[str, Any], slot: str) -> bool:
    if not settings.get("enabled"):
        return False
    if str(settings.get("autonomy_mode") or "prep").lower() == "observe":
        return False
    if slot == "morning":
        return bool(settings.get("morning_checkin", settings.get("daily_brief_enabled", True)))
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
        return schedule_for(str(settings.get("midday_time") or "13:00"), "weekdays")
    checkin_time = str(settings.get("checkin_time") or "").strip()
    if not checkin_time:
        hour = max(0, min(23, int(settings.get("brief_hour", 8))))
        checkin_time = f"{hour:02d}:00"
    days = str(settings.get("checkin_days") or "daily")
    return schedule_for(checkin_time, days)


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
        if slot not in ("radar", "evening") and job.get("script") == SCRIPT_NAME and job.get("name") == want_name:
            store.set_meta(meta_key, str(job["id"]))
            return job
        if slot == "morning" and (LEGACY_JOB_MARK in prompt or prompt.strip() == JOB_MARK):
            store.set_meta(meta_key, str(job["id"]))
            return job
    return None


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


def _create_no_agent_job(cron_jobs: Any, *, name: str, expr: str, mark: str) -> Tuple[Dict[str, Any], bool]:
    fields: Dict[str, Any] = dict(
        prompt=mark,
        schedule=expr,
        name=name,
        deliver="bot-chat",
        no_agent=True,
        script=SCRIPT_NAME,
        catch_up=True,
        grace_minutes=180,
    )
    if getattr(cron_jobs, "__name__", "") != "cron.jobs":
        # Test stand-in schedule: fall back cleanly if the fake only accepts the basic kwargs.
        try:
            return cron_jobs.create_job(**fields), True
        except TypeError:
            return cron_jobs.create_job(prompt=mark, schedule=expr, name=name, deliver="bot-chat"), True
    try:
        from cron.scheduler import create_job_with_scheduler_registration as create
    except Exception:
        job = cron_jobs.create_job(**fields)
        return job, _register_with_scheduler(cron_jobs, job)
    try:
        return create(**fields), True
    except Exception as exc:
        saved = getattr(exc, "job", None) or (exc.args[0] if exc.args and isinstance(exc.args[0], dict) else None)
        if isinstance(saved, dict) and saved.get("id"):
            # Job persisted, but trigger registration failed — report degraded so next reconcile retries!
            return saved, False
        raise


def _update_or_recreate(cron_jobs: Any, job: Dict[str, Any], *, name: str, expr: str, mark: str) -> Tuple[Dict[str, Any], bool]:
    updates: Dict[str, Any] = {}
    if (job.get("schedule") or {}).get("expr") != expr:
        updates["schedule"] = expr
    if job.get("name") != name:
        updates["name"] = name
    if job.get("prompt") != mark:
        updates["prompt"] = mark
    if job.get("deliver") != "bot-chat":
        updates["deliver"] = "bot-chat"
    if not job.get("no_agent", False):
        updates["no_agent"] = True
    if job.get("script") != SCRIPT_NAME:
        updates["script"] = SCRIPT_NAME
    if not job.get("catch_up", False):
        updates["catch_up"] = True
    if int(job.get("grace_minutes") or 0) != 180:
        updates["grace_minutes"] = 180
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
        # Invariants may reject flipping an older agent-mode job to no_agent in place: remove & recreate once.
        logger.debug("hermes-hq-proactive: migrating check-in job %s via recreate", job.get("id"), exc_info=True)
        try:
            cron_jobs.remove_job(job["id"])
        except Exception:
            pass
        return _create_no_agent_job(cron_jobs, name=name, expr=expr, mark=mark)


def _create_radar_job(cron_jobs: Any, *, name: str, expr: str, prompt: str) -> Tuple[Dict[str, Any], bool]:
    """Create the silent background daytime live-radar cron job (`deliver='local'`, `no_agent=False`)."""
    fields: Dict[str, Any] = dict(
        prompt=prompt,
        schedule=expr,
        name=name,
        deliver="local",
        no_agent=False,
        catch_up=False,
    )
    if getattr(cron_jobs, "__name__", "") != "cron.jobs":
        try:
            return cron_jobs.create_job(**fields), True
        except TypeError:
            return cron_jobs.create_job(prompt=prompt, schedule=expr, name=name, deliver="local"), True
    try:
        from cron.scheduler import create_job_with_scheduler_registration as create
    except Exception:
        job = cron_jobs.create_job(**fields)
        return job, _register_with_scheduler(cron_jobs, job)
    try:
        return create(**fields), True
    except Exception as exc:
        saved = getattr(exc, "job", None) or (exc.args[0] if exc.args and isinstance(exc.args[0], dict) else None)
        if isinstance(saved, dict) and saved.get("id"):
            return saved, False
        raise


def _update_or_recreate_radar(
    cron_jobs: Any, job: Dict[str, Any], *, name: str, expr: str, prompt: str
) -> Tuple[Dict[str, Any], bool]:
    updates: Dict[str, Any] = {}
    if (job.get("schedule") or {}).get("expr") != expr:
        updates["schedule"] = expr
    if job.get("name") != name:
        updates["name"] = name
    if job.get("prompt") != prompt:
        updates["prompt"] = prompt
    if job.get("deliver") != "local":
        updates["deliver"] = "local"
    if job.get("no_agent", False):
        updates["no_agent"] = False
    if job.get("script"):
        updates["script"] = None
    if job.get("catch_up", False):
        updates["catch_up"] = False
    if not job.get("enabled", True):
        updates.update(enabled=True, state="scheduled")
    if not updates:
        return job, _register_with_scheduler(cron_jobs, job)
    try:
        updated = cron_jobs.update_job(job["id"], updates)
        result = updated if isinstance(updated, dict) else job
        return result, _register_with_scheduler(cron_jobs, result)
    except Exception:
        logger.debug("hermes-hq-proactive: migrating radar job %s via recreate", job.get("id"), exc_info=True)
        try:
            cron_jobs.remove_job(job["id"])
        except Exception:
            pass
        return _create_radar_job(cron_jobs, name=name, expr=expr, prompt=prompt)


def reconcile(store: Any, *, cron_jobs: Any = None, home: Optional[Path] = None) -> Dict[str, str]:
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
                return _reconcile_inner(store, cron_jobs, home=effective_home)
    except Exception:
        logger.debug("hermes-hq-proactive: check-in jobs not reconciled", exc_info=True)
        return {"morning": "unavailable", "midday": "unavailable", "evening": "unavailable", "radar": "unavailable"}


def _reconcile_inner(store: Any, cron_jobs: Any, *, home: Optional[Path]) -> Dict[str, str]:
    settings = store.get_settings()
    want_morning = _slot_wanted(settings, "morning")
    want_midday = _slot_wanted(settings, "midday")
    want_evening = _slot_wanted(settings, "evening")
    want_radar = _slot_wanted(settings, "radar")
    if want_morning or want_midday:
        install_script(home)
    else:
        remove_script(home)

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
            expr = _slot_schedule(settings, slot)
            name = SLOTS[slot]
            mark = _slot_mark(slot)
            if slot in ("radar", "evening"):
                if job is None:
                    job, reg_ok = _create_radar_job(cron_jobs, name=name, expr=expr, prompt=mark)
                    store.set_meta(meta_key, str(job["id"]))
                    logger.info("hermes-hq-proactive: %s look job created (%s)", slot, expr)
                else:
                    migrated, reg_ok = _update_or_recreate_radar(cron_jobs, job, name=name, expr=expr, prompt=mark)
                    if migrated.get("id") and str(migrated["id"]) != str(job.get("id")):
                        store.set_meta(meta_key, str(migrated["id"]))
            else:
                if job is None:
                    job, reg_ok = _create_no_agent_job(cron_jobs, name=name, expr=expr, mark=mark)
                    store.set_meta(meta_key, str(job["id"]))
                    logger.info("hermes-hq-proactive: %s check-in job created (%s)", slot, expr)
                else:
                    migrated, reg_ok = _update_or_recreate(cron_jobs, job, name=name, expr=expr, mark=mark)
                    if migrated.get("id") and str(migrated["id"]) != str(job.get("id")):
                        store.set_meta(meta_key, str(migrated["id"]))
            states[slot] = "on" if reg_ok else "degraded"

    if store.get_meta(META_JOB_STATE) != states["morning"]:
        store.set_meta(META_JOB_STATE, states["morning"])
    if store.get_meta(META_MIDDAY_STATE) != states["midday"]:
        store.set_meta(META_MIDDAY_STATE, states["midday"])
    if store.get_meta(META_EVENING_STATE) != states["evening"]:
        store.set_meta(META_EVENING_STATE, states["evening"])
    if store.get_meta(META_RADAR_STATE) != states["radar"]:
        store.set_meta(META_RADAR_STATE, states["radar"])
    return states


def run_job_id(session_id: str = "", execution: Any = None) -> str:
    """The scheduled job a turn belongs to, or ''."""
    job_id = str(getattr(execution, "job_id", "") or "").strip()
    if job_id:
        return job_id
    match = _RUN_ID.match(str(session_id or ""))
    return match.group(1) if match else ""


def is_brief_run(store: Any, *, session_id: str = "", execution: Any = None) -> bool:
    """True only if a legacy agent-mode brief job is still running before migration."""
    job_id = run_job_id(session_id, execution)
    if not job_id:
        return False
    return job_id in {store.get_meta(META_JOB_ID["morning"]) or "", store.get_meta(META_JOB_ID["midday"]) or ""}
