"""Ready is a hand-off for the person now, not a bot finishing a check run."""
import importlib.util
import sys
import time
import types
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("tasks_ready_instructions", Path(__file__).with_name("tasks.py"))
tasks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tasks)


@pytest.mark.parametrize("instruction", [
    tasks.PREP_JOB_PROMPT,
    tasks.OWNER_CHAT_RULE,
    tasks.OWN_RULE,
    tasks.PREP_RULE,
    tasks.UPDATE_SCHEMA["description"],
    tasks.NEXT_PREP_SCHEMA["description"],
])
def test_ready_instructions_distinguish_person_handoff_from_bot_wait(instruction):
    assert "something for the person to look at now" in instruction
    assert "own later check or an external event" in instruction
    assert "open" in instruction and "next_check" in instruction
    assert "when your part is done, set ready" not in instruction
    assert "when your part is done;" not in instruction


def test_update_parameter_help_explains_statuses_and_preserves_real_handoffs():
    props = tasks.UPDATE_SCHEMA["parameters"]["properties"]
    assert props["status"]["enum"] == ["open", "working", "ready", "needs_you", "done"]
    assert "ready: something for the person to look at now" in props["status"]["description"]
    assert "open: work remains" in props["status"]["description"]
    assert "working: actively" in props["status"]["description"]
    assert "needs_you: a decision, approval or action" in props["status"]["description"]
    assert "set status open, not ready" in props["next_check"]["description"]
    assert "real hand-off for them now" in props["next_check"]["description"]


def test_documented_wait_stays_open_but_ready_can_also_have_a_future_check(tmp_path):
    now = 1_700_000_000.0
    store = tasks.Store(tmp_path / "tasks.db", clock=lambda: now)
    task = store.create({"title": "Watch for a reply", "who": "bot", "bot": "otto"},
                        created_by="otto", source={})
    later = time.strftime("%Y-%m-%dT%H:%M", time.localtime(now + 86400))
    waiting = store.update_bot(task["id"], "otto", status="open", next_check=later)
    assert waiting["status"] == "open" and waiting["next_check"].startswith(later)
    # No server-side heuristic: a draft to read now can legitimately have a later recheck,
    # even with no choices. The instructions distinguish this from a bot-only wait.
    ready = store.update_bot(task["id"], "otto", status="ready", next_check=later,
                             status_note="A follow-up draft is ready to read")
    assert ready["status"] == "ready" and ready["next_check"].startswith(later)
    assert ready["choices"] == []


@pytest.mark.parametrize("old_prompt", ["old task check instruction", tasks.PREP_JOB_PROMPT])
def test_existing_check_job_refreshes_instruction_without_rescheduling(monkeypatch, old_prompt):
    at = 1_700_000_000.0
    when = time.strftime("%Y-%m-%dT%H:%M", time.localtime(at))
    job = {"id": "check-fixture", "prompt": old_prompt, "enabled": True,
           "schedule": {"run_at": time.strftime("%Y-%m-%dT%H:%M:00%z", time.localtime(at)),
                        "display": f"once at {when.replace('T', ' ')}"}}
    updates = []
    cron = types.ModuleType("cron")
    cron.jobs = types.SimpleNamespace(update_job=lambda job_id, patch: updates.append((job_id, patch)))
    monkeypatch.setitem(sys.modules, "cron", cron)
    monkeypatch.setattr(tasks, "own_job", lambda *args: job)
    tasks.ensure_check_job(at, object(), "otto")
    expected = [] if old_prompt == tasks.PREP_JOB_PROMPT else [
        ("check-fixture", {"prompt": tasks.PREP_JOB_PROMPT})]
    assert updates == expected
