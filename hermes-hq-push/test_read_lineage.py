"""Read receipts use the alert's segment id, not the segment currently on screen."""
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

import push


@pytest.fixture
def chat(tmp_path, monkeypatch):
    root = tmp_path / "push"
    root.mkdir()
    home = tmp_path / "home"
    path = home / "profiles" / "demo" / "state.db"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("create table sessions (id text primary key, source text, parent_session_id text, end_reason text)")
        db.executemany("insert into sessions values (?, ?, ?, ?)", [
            ("segment-0", "desktop", None, "compression"),
            ("segment-1", "desktop", "segment-0", "compression"),
            ("segment-2", "desktop", "segment-1", "compression"),
            ("segment-3", "desktop", "segment-2", None),
            ("unrelated", "desktop", None, None),
            ("branch-base", "desktop", None, None),
            ("branch", "desktop", "branch-base", None),
            ("helper", "subagent", "branch-base", None),
        ])
    # Exercise the real read-only Lineage against fictional state, never the owner's home.
    monkeypatch.setattr(push.Lineage, "path", lambda self, profile: home / "profiles" / profile / "state.db")
    return root, push.Store(root / "devices.db"), path


def report(root, session, reads, profile="demo"):
    return push.set_viewing(root, "desktop-01", session, profile, submit=reads.append)


@pytest.mark.parametrize("alerted,viewed", [
    ("segment-1", "segment-0"),
    ("segment-0", "segment-1"),
    ("segment-3", "segment-0"),
    ("segment-0", "segment-3"),
])
def test_read_clears_the_alerted_segment_in_either_direction(chat, alerted, viewed):
    root, store, _ = chat
    store.note_alerted(alerted, "demo")
    reads = []
    assert report(root, viewed, reads)["ok"]
    assert [(p.kind, p.session, p.profile, p.settled, p.skip) for p in reads] == [
        ("read", alerted, "demo", True, "desktop-01")]
    assert reads[0].payload()["dispatch"]["session"] == alerted
    assert store.recent_reads("demo") == [{"session": alerted, "profile": "demo", "readUs": reads[0].read_us}]
    assert not store.take_alerted(alerted, "demo")


def test_every_mark_in_the_lineage_clears_and_heartbeat_does_not_resend(chat):
    root, store, _ = chat
    segments = {f"segment-{i}" for i in range(4)}
    for session in segments:
        store.note_alerted(session, "demo")
    reads = []
    report(root, "segment-1", reads)
    assert {p.session for p in reads} == segments
    assert len(reads) == len(segments)
    report(root, "segment-1", reads)
    assert len(reads) == len(segments)
    assert all(not store.take_alerted(s, "demo") for s in segments)


@pytest.mark.parametrize("alerted,viewed", [
    ("branch", "branch-base"), ("branch-base", "branch"),
    ("helper", "branch-base"), ("branch-base", "helper"),
    ("unrelated", "segment-0"),
])
def test_non_compression_relationships_do_not_clear(chat, alerted, viewed):
    root, store, _ = chat
    store.note_alerted(alerted, "demo")
    reads = []
    assert report(root, viewed, reads)["ok"]
    assert reads == []
    assert store.take_alerted(alerted, "demo")


def test_other_profile_marks_remain(chat):
    root, store, _ = chat
    store.note_alerted("segment-1", "other")
    reads = []
    with patch.object(push.Lineage, "info") as info:
        report(root, "segment-0", reads)
        info.assert_not_called()
    assert reads == []
    assert store.take_alerted("segment-1", "other")


@pytest.mark.parametrize("unavailable", ["missing", "locked"])
def test_unavailable_state_keeps_report_and_exact_clear_working(chat, unavailable):
    root, store, path = chat
    reads = []
    store.note_alerted("segment-0", "demo")
    store.note_alerted("segment-1", "demo")
    with closing(sqlite3.connect(path)) as lock:
        if unavailable == "missing":
            path.unlink()
        else:
            lock.execute("begin exclusive")
        assert report(root, "segment-0", reads)["ok"]
        assert [p.session for p in reads] == ["segment-0"]
        assert store.take_alerted("segment-1", "demo")
        assert store.viewed(0) == [("desktop-01", "segment-0", "demo")]
    if unavailable == "missing":
        assert not path.exists(), "a read check must never create state.db"


def test_exact_match_and_empty_reports_never_read_state(chat):
    root, store, _ = chat
    reads = []
    with patch.object(push.Lineage, "info") as info:
        store.note_alerted("segment-0", "demo")
        report(root, "segment-0", reads)
        assert [p.session for p in reads] == ["segment-0"]
        report(root, "unrelated", reads)
        info.assert_not_called()
    assert len(reads) == 1


def test_heartbeat_does_not_read_lineage_or_consume_a_later_mark(chat):
    root, store, _ = chat
    reads = []
    report(root, "segment-0", reads)
    store.note_alerted("segment-1", "demo")
    with patch.object(push.Lineage, "info") as info:
        report(root, "segment-0", reads)
        info.assert_not_called()
    assert reads == []
    assert store.take_alerted("segment-1", "demo")


@pytest.mark.parametrize("alerted,viewed", [("segment-8", "segment-0"), ("segment-0", "segment-8")])
def test_read_lineage_is_not_limited_to_the_live_activity_four_hops(chat, alerted, viewed):
    root, store, path = chat
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("update sessions set end_reason = 'compression' where id = 'segment-3'")
        db.executemany("insert into sessions values (?, ?, ?, ?)", [
            (f"segment-{i}", "desktop", f"segment-{i-1}", "compression" if i < 8 else None)
            for i in range(4, 9)])
    store.note_alerted(alerted, "demo")
    reads = []
    report(root, viewed, reads)
    assert [p.session for p in reads] == [alerted]


@pytest.mark.parametrize("alerted,viewed", [("compressed-helper", "segment-0"), ("segment-0", "compressed-helper")])
def test_a_helper_is_not_the_chat_even_if_its_parent_was_compressed(chat, alerted, viewed):
    root, store, path = chat
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("insert into sessions values ('compressed-helper', 'subagent', 'segment-0', NULL)")
    store.note_alerted(alerted, "demo")
    reads = []
    report(root, viewed, reads)
    assert reads == []
    assert store.take_alerted(alerted, "demo")


def test_expired_lineage_mark_is_not_cleared(chat):
    root, store, _ = chat
    store.note_alerted("segment-1", "demo", now=1)
    reads = []
    report(root, "segment-0", reads)
    assert reads == []


def test_transient_read_delivery_is_retried_after_mark_consumption(chat):
    root, store, _ = chat
    store.upsert(push.Device("phone-0001", "a" * 64, "production", push.TOPIC, "*", {}))
    store.note_alerted("segment-0", "demo")
    reads = []
    report(root, "segment-0", reads)
    calls = []

    class Sender:
        def send(self, device, item):
            calls.append((device.device_id, item.session, item.settled))
            if len(calls) == 1:
                raise push.DeliveryError("offline", "Fictional network outage", transient=True)

    clock = [100.0]
    dispatcher = push.Dispatcher(store, sender_factory=Sender, clock=lambda: clock[0])
    assert not store.take_alerted("segment-0", "demo")
    assert dispatcher.deliver(reads[0]) == 0
    assert len(dispatcher.retries) == 1
    clock[0] += push.RETRY_DELAYS[0]
    assert dispatcher.retry_due() == 1
    assert calls == [("phone-0001", "segment-0", True)] * 2
    assert dispatcher.retries == []
