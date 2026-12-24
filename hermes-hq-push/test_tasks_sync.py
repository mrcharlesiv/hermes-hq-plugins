"""One revision-based, cross-process background invalidation for all Tasks writes."""
import json
import sqlite3
import concurrent.futures

import pytest
from test_tasks import tasks, push, store, me


def test_any_committed_change_uses_one_revision_lane(tmp_path):
    s = store(tmp_path)
    now, sent = [100.0], []
    sync = push.TasksSync(s.path, sent.append, clock=lambda: now[0])
    assert not sync.tick()
    now[0] += 3
    assert sync.tick()  # initial catch-up after install/restart
    for fields in ({"title": "Demo task"}, {"due": "2027-01-01"},
                   {"steps": [{"title": "Demo step", "who": "me", "done": True}]},
                   {"status": "done"}, {"status": "open"}):
        if "title" in fields:
            task = s.create(me(**fields), created_by="you", source={"kind": "app"})
        else:
            task = s.update_route(task["id"], task["rev"], fields, by="you")
        assert not sync.tick()
        now[0] += 3
        assert sync.tick()
    s.delete(task["id"])
    assert not sync.tick()
    now[0] += 3
    assert sync.tick()
    assert len(sent) == 7
    assert all(item.kind == "tasks.changed" and not item.text and not item.request for item in sent)


def test_ten_steps_coalesce_across_instances_and_restart(tmp_path):
    s = store(tmp_path)
    now, sent = [100.0], []
    first = push.TasksSync(s.path, sent.append, clock=lambda: now[0])
    second = push.TasksSync(s.path, sent.append, clock=lambda: now[0])
    assert not first.tick()
    for i in range(10):
        s.create(me(title=f"Demo {i}"), created_by="otto", source={"kind": "chat"})
        now[0] += .2
        assert not second.tick()
    now[0] = 103
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda worker: worker.tick(), [first, second]))
    assert sorted(answers) == [False, True]
    assert len(sent) == 1
    assert not push.TasksSync(s.path, sent.append, clock=lambda: now[0]).tick()


def test_rollback_and_failed_enqueue_do_not_consume_revision(tmp_path):
    s = store(tmp_path)
    now, sent = [100.0], []
    sync = push.TasksSync(s.path, sent.append, clock=lambda: now[0])
    sync.tick()
    now[0] += 3
    sync.tick()
    with sqlite3.connect(s.path) as db:
        db.execute("update meta set value='100' where key='rev'")
        db.rollback()
    assert not sync.tick()
    s.create(me(), created_by="you", source={"kind": "app"})
    sync.tick()
    now[0] += 3
    def fail(_):
        raise RuntimeError("queue unavailable")
    with pytest.raises(RuntimeError):
        push.TasksSync(s.path, fail, clock=lambda: now[0]).tick()
    assert sync.tick()
    assert len(sent) == 2


def test_missing_store_is_not_created(tmp_path):
    path = tmp_path / "absent.db"
    assert not push.TasksSync(path, lambda _: None).tick()
    assert not path.exists()


def test_silent_payload_and_all_registered_profiles(tmp_path):
    db = push.Store(tmp_path / "devices.db")
    for i, profile in enumerate(("*", "otto", "ivy")):
        db.upsert(push.Device(f"device-{i:04}", f"{i:064x}", "production", push.TOPIC,
                              profile, {"task": False, "tasks.changed": False}, account=f"account-{i}"))
    sent = []
    class Sender:
        def send(self, device, item):
            sent.append(item.payload(account=device.account))
    dispatcher = push.Dispatcher(db, sender_factory=Sender)
    item = push.Push("tasks.changed")
    assert item.background
    assert dispatcher.deliver(item) == 3
    for i, payload in enumerate(sent):
        assert payload["aps"] == {"content-available": 1}
        assert set(payload["dispatch"]) == {"kind", "account"}
    assert {p["dispatch"]["account"] for p in sent} == {"account-0", "account-1", "account-2"}


def test_direct_apns_background_priority_and_type(tmp_path, monkeypatch):
    # Exercise the real sender's headers without an APNs connection.
    sender = object.__new__(push.DirectAPNs)
    captured = []
    sender._post = lambda *args: (captured.append(args) or ("200", "", ""))
    device = push.Device("demo-device", "ab" * 32, "production", push.TOPIC, "*", {})
    sender.send(device, push.Push("tasks.changed"))
    assert "apns-push-type: background" in captured[0][2]
    assert "apns-priority: 5" in captured[0][2]
    assert captured[0][3]["aps"] == {"content-available": 1}


def test_sealed_and_relay_sync_never_gains_an_alert():
    import base64
    device = push.Device("demo-device", "ab" * 32, "production", push.TOPIC, "ivy", {},
                         seal=base64.b64encode(b"s" * 32).decode(), account="demo-account")
    item = push.Push("tasks.changed")
    payload, collapse = item.for_device(device)
    assert payload["aps"] == {"content-available": 1}
    assert "seal" in payload and "dispatch" not in payload
    relay = object.__new__(push.Relay)
    body = relay.body(device, item)
    assert body["pushType"] == "background"
    assert body["payload"]["aps"] == {"content-available": 1}
    assert body["collapseId"] == collapse


def test_full_queue_does_not_consume_pending_invalidation(tmp_path):
    s = store(tmp_path)
    now = [100.0]
    full = push.TasksSync(s.path, lambda _: False, clock=lambda: now[0])
    full.tick()
    now[0] += 3
    assert not full.tick()
    sent = []
    assert push.TasksSync(s.path, sent.append, clock=lambda: now[0]).tick()
    assert len(sent) == 1


def test_a_device_that_asked_for_tasks_is_woken_once_per_change(tmp_path):
    db = push.Store(tmp_path / "devices.db")
    for name, token, profile, kinds in (("asks-0001", "11" * 32, "*", {"tasks": True}),
                                        ("plain-0001", "22" * 32, "*", {}),
                                        ("asks-otto1", "33" * 32, "otto", {"tasks": True})):
        db.upsert(push.registration(name, token, "production", push.TOPIC, profile, kinds))
    got = []
    class Sender:
        def send(self, device, item):
            got.append((device.device_id, item.kind))
    dispatcher = push.Dispatcher(db, sender_factory=Sender)
    dispatcher.deliver(push.Push("tasks.changed"))
    dispatcher.deliver(push.Push("tasks", request="tasks", settled=True))
    # A device of one bot never gets TasksWatcher's push, so it keeps the "tasks.changed" one.
    assert sorted(got) == [("asks-0001", "tasks"), ("asks-otto1", "tasks.changed"), ("plain-0001", "tasks.changed")]
