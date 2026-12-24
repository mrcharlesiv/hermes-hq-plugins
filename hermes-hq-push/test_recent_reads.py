"""Read receipts travel only inside an authenticated device's alert."""
import base64
import json
from unittest.mock import patch

import push


def phone(profile="*"):
    return push.Device("phone-0001", "sample", "sandbox", push.TOPIC, profile, {},
                       seal=base64.b64encode(bytes(range(32))).decode(), account="demo")


def opened(event, device):
    payload, collapse = event.for_device(device)
    assert set(payload) == {"aps", "seal"}
    assert len(json.dumps(payload).encode()) <= 4096
    return push.unseal(payload, push.seal_key(device.seal))["dispatch"], collapse


def test_read_survives_restart_and_replies_keep_one_banner_per_chat(tmp_path):
    device = phone()
    store = push.Store(tmp_path / "devices.db")
    store.upsert(device)
    deliveries = []

    class Sender:
        def send(self, recipient, event):
            deliveries.append(opened(event, recipient))

    def reply():
        dispatcher = push.Dispatcher(push.Store(tmp_path / "devices.db"), Sender)
        assert dispatcher.deliver(push.Push("turnDone", session="sample", profile="otto")) == 1
        return deliveries[-1]

    first, first_id = reply()
    reads = []
    push.set_viewing(tmp_path, "desktop-01", "sample", "otto", submit=reads.append)
    push.clear_viewing(tmp_path, "desktop-01")
    receipt, _ = opened(reads[0], device)
    later, later_id = reply()
    assert "reads" not in first
    assert first["sentUs"] <= receipt["readUs"] <= later["sentUs"]
    legacy = push.Push("turnDone", session="sample", profile="otto")
    assert first_id == later_id == legacy.for_device(device)[1]
    assert first_id != push.Push("turnDone", session="another", profile="otto").for_device(device)[1]
    device.seal = ""
    assert legacy.for_device(device)[1] == "turnDone:sample"
    assert later["reads"] == [{"session": "sample", "profile": "otto", "readUs": receipt["readUs"]}]
    assert "reads" not in reads[0].payload()["dispatch"]


def test_profile_scope_expiry_limit_and_plain_compatibility(tmp_path):
    store = push.Store(tmp_path / "devices.db")
    for i in range(20):
        store.note_alerted(str(i), "otto", now=100+i)
        push.set_viewing(tmp_path, "desktop-01", str(i), "otto", now=101+i, submit=lambda _: None)
    assert store.recent_reads("ivy", now=122) == []
    marks = store.recent_reads("*", now=122)
    assert len(marks) == 8 and marks[0]["session"] == "19"
    assert store.recent_reads("*", now=122+push.ALERTED_KEEP) == []
    event = push.Push("input", profile="otto", reads=marks)
    device = phone()
    assert opened(event, device)[0]["reads"] == marks
    device.seal = ""
    assert "reads" not in event.for_device(device)[0]["dispatch"]


def test_oversized_reads_never_displace_alert():
    marks = [{"profile": "otto", "session": "s" * 199 + str(i), "readUs": 15000000} for i in range(8)]
    event = push.Push("approval", request="demo", profile="otto", text="echo sample", token="a" * 1000, reads=marks)
    dispatch, _ = opened(event, phone())
    assert dispatch["token"] == event.token
    assert 0 < len(dispatch["reads"]) < len(marks)
    assert dispatch["reads"] == marks[:len(dispatch["reads"])]
    relay = push.Relay("https://example.com")
    device = phone()
    device.token = "a" * 128
    body = relay.body(device, event)
    assert len(json.dumps(body).encode()) < 4096
    assert len(body["payload"]["seal"]["box"]) <= 3072
    assert "reads" not in json.dumps(body)


def test_legacy_marker_migrates_and_keeps_old_writers_compatible(tmp_path):
    import sqlite3
    from contextlib import closing
    path = tmp_path / "devices.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("create table alerted (session text, profile text, at real, primary key (session, profile))")
        db.execute("insert into alerted values ('sample','otto',1)")
    store = push.Store(path)
    assert list(store.take_alerted_chat("sample", "otto", 2)) == [("sample", 0)]
    assert store.recent_reads("otto", 3) == [{"session": "sample", "profile": "otto", "readUs": 2000000}]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("insert or replace into alerted (session, profile, at) values ('sample','otto',3)")
    assert store.take_alerted("sample", "otto", 4)


def test_two_replies_and_reads_keep_independent_fences(tmp_path):
    store = push.Store(tmp_path / "devices.db")
    store.upsert(phone())
    replies, reads = [], []

    class Sender:
        def send(self, recipient, event):
            replies.append(opened(event, recipient)[0])

    dispatcher = push.Dispatcher(store, Sender)
    for row in (41, 52):
        reply = push.Push("turnDone", session="sample", profile="otto")
        reply.message_id = row
        assert dispatcher.deliver(reply) == 1
        push.set_viewing(tmp_path, "desktop-01", "sample", "otto", submit=reads.append)
        push.clear_viewing(tmp_path, "desktop-01")
    # The first receipt is delivered last, after another reply and another read.
    second, first = (opened(event, phone())[0] for event in reversed(reads))
    assert replies[0]["messageId"] == first["throughId"] == 41
    assert replies[1]["messageId"] == second["throughId"] == 52
    assert replies[0]["sentUs"] <= first["readUs"] < replies[1]["sentUs"] <= second["readUs"]
    assert replies[1]["reads"][0]["throughId"] == 41
    assert store.recent_reads("otto")[0]["throughId"] == 52


def test_late_report_does_not_consume_a_newer_alert(tmp_path):
    store = push.Store(tmp_path / "devices.db")
    store.note_alerted("sample", "otto", now=200)
    assert not store.take_alerted("sample", "otto", now=100)
    assert store.recent_reads("otto", now=201) == []
    assert store.take_alerted("sample", "otto", now=201)


def test_only_silent_reads_opt_out_of_apns_storage():
    sender = push.DirectAPNs.__new__(push.DirectAPNs)
    with patch.object(sender, "_post", return_value=("200", "", "")) as post:
        for kind, settled in [("read", True), ("approval", True), ("turnDone", False)]:
            sender.send(phone(), push.Push(kind, session="sample", settled=settled))
            assert ("apns-expiration: 0" in post.call_args.args[2]) == (kind == "read")


def test_lookup_failure_still_sends_alert(tmp_path):
    store = push.Store(tmp_path / "devices.db")
    store.upsert(phone())
    delivered = []

    class Sender:
        def send(self, recipient, event):
            delivered.append(opened(event, recipient)[0])

    with patch.object(store, "recent_reads", side_effect=OSError):
        assert push.Dispatcher(store, Sender).deliver(push.Push("task", request="sample")) == 1
    assert delivered == [{"kind": "task", "request": "sample", "account": "demo"}]
