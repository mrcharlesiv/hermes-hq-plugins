"""[viewing] A reply read live on one device alerts no device, even when its alert would go out after that screen
moved on.

An owner, 2026-12: a bot's chat open on the iPhone, the reply read as it streamed in, and a moment later the same
reply buzzed anyway. The reply's row is found a few seconds after the turn ends (ReplyWatcher polls), and the app
takes its viewing report back the moment the chat leaves the screen (ViewingBeat: back, lock, another app). The
check only asked "is the chat on a screen now?", so the person who read the last words and put the phone away got
the alert for them. It now also asks "was the chat on a screen when the reply was written?".

The rule: if the chat is being read on any device, no device alerts for its reply, whatever the others report.
Needs only Python: `python3 -m unittest test_viewing_read_live.py` from the plugin folder.
"""
import secrets
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import push  # noqa: E402


class FakeSender:
    def __init__(self):
        self.sent = []

    def send(self, device, item):
        self.sent.append(device.device_id)


class FakeLineage:
    def __init__(self, ancestors):
        self.ancestors = ancestors

    def info(self, profile, session):
        return ("", frozenset(self.ancestors.get((profile, session), ())))


class ReadLive(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.store = push.Store(self.root / "devices.db")
        self.sender = FakeSender()
        self.dispatcher = push.Dispatcher(self.store, sender_factory=lambda: self.sender)
        self.dispatcher.lineage = FakeLineage({})
        for name in ("phone-0001", "mac-00001", "ipad-0001"):
            self.store.upsert(push.Device(name, secrets.token_hex(32), "production", push.TOPIC, "*", {}, True, ""))
        self.now = time.time()   # the Dispatcher reads the real clock: every time here is a few seconds before it

    def reply(self, written, session="chat-a", profile="otto"):
        item = push.Push("turnDone", session=session, profile=profile, sender="Otto", text="Done.")
        item.written = written   # set, not passed: the same test fails (an alert) rather than errors on older code
        return item

    def view(self, device, at, session="chat-a", profile="otto", ttl=45):
        push.set_viewing(self.root, device, session, profile, ttl=ttl, now=self.now + at, submit=lambda _: None)

    def leave(self, device, at):
        with patch.object(push.time, "time", return_value=self.now + at):   # DELETE /viewing/<device> at that time
            push.clear_viewing(self.root, device)

    def test_read_live_then_put_away_alerts_nobody(self):
        self.view("phone-0001", -30)
        written = self.now - 5            # the reply streamed in on the phone and was stored
        self.leave("phone-0001", -3)      # read, then locked: the report is taken back before the alert goes out
        self.assertEqual(self.dispatcher.deliver(self.reply(written)), 0)
        self.assertEqual(self.sender.sent, [])

    def test_left_before_the_reply_alerts_as_before(self):
        self.view("phone-0001", -60)
        self.leave("phone-0001", -40)     # put away long before the reply came
        self.assertEqual(self.dispatcher.deliver(self.reply(self.now - 5)), 3)

    def test_a_report_that_ran_out_counts_for_what_came_while_it_stood(self):
        self.view("phone-0001", -55, ttl=45)   # stood until now-10, then the phone slept without a word
        self.assertEqual(self.dispatcher.deliver(self.reply(self.now - 12)), 0)
        self.assertEqual(self.dispatcher.deliver(self.reply(self.now - 4)), 3)

    def test_switching_to_another_chat_counts_for_the_one_left(self):
        self.view("phone-0001", -40)
        self.view("phone-0001", -10, session="chat-b")   # read chat-a's reply, then opened chat-b
        self.assertEqual(self.dispatcher.deliver(self.reply(self.now - 12)), 0)
        self.assertEqual(self.dispatcher.deliver(self.reply(self.now - 1)), 3)   # written once chat-a was gone

    def test_the_turn_is_stored_a_moment_after_its_words_came_in(self):
        self.view("phone-0001", -30)
        self.leave("phone-0001", -6)      # the stream ended, the owner left; Hermes stored the turn 3 s later
        self.assertEqual(self.dispatcher.deliver(self.reply(self.now - 3)), 0)
        self.assertEqual(self.dispatcher.deliver(self.reply(self.now - 0.5)), 3)   # 5.5 s after: came in once gone

    def test_any_device_reading_wins_over_the_others(self):
        self.view("phone-0001", -10)                    # the owner reads it here
        self.view("mac-00001", -10, session="chat-b")   # an idle Mac shows another chat
        self.view("ipad-0001", -40)
        self.leave("ipad-0001", -30)                    # an iPad went to the background earlier
        self.assertEqual(self.dispatcher.deliver(self.reply(self.now - 2)), 0)
        self.assertEqual(self.sender.sent, [])

    def test_another_bots_chat_of_the_same_id_is_its_own(self):
        self.view("phone-0001", -30)
        self.leave("phone-0001", -3)
        self.assertEqual(self.dispatcher.deliver(self.reply(self.now - 5, profile="ivy")), 3)

    def test_a_chat_that_changed_id_counts_for_its_new_id(self):
        self.dispatcher.lineage = FakeLineage({("otto", "chat-a2"): {"chat-a"}})
        self.view("phone-0001", -30)
        self.leave("phone-0001", -3)
        self.assertEqual(self.dispatcher.deliver(self.reply(self.now - 5, session="chat-a2")), 0)

    def test_a_reply_without_its_time_only_asks_about_now(self):
        self.view("phone-0001", -30)
        self.leave("phone-0001", -3)
        self.assertEqual(self.dispatcher.deliver(self.reply(0.0)), 3)

    def test_what_was_shown_is_kept_only_for_a_while(self):
        self.view("phone-0001", -30)
        self.leave("phone-0001", -3)
        self.assertEqual(self.store.shown_since(self.now - 5), [("phone-0001", "chat-a", "otto")])
        self.store.viewed(self.now + push.SHOWN_KEEP)
        self.assertEqual(self.store.shown_since(0), [])

    def test_forgetting_a_device_forgets_what_it_showed(self):
        self.view("phone-0001", -30)
        self.leave("phone-0001", -3)
        self.store.remove("phone-0001")
        self.assertEqual(self.store.shown_since(0), [])

    def test_approvals_still_alert_everywhere(self):
        self.view("phone-0001", -30)
        self.leave("phone-0001", -3)
        approval = push.Push("approval", session="chat-a", profile="otto", request="r1", text="rm -rf build")
        approval.written = self.now - 5
        self.assertEqual(self.dispatcher.deliver(approval), 3)


class WatcherStamps(unittest.TestCase):
    """The reply alert carries when its row was written (the burst's last reply), for the check above."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        with closing_db(self.root / "state.db") as db:
            db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model_config TEXT, parent_session_id TEXT)")
            db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
                       " content TEXT, finish_reason TEXT, tool_calls TEXT, timestamp REAL,"
                       " active INTEGER DEFAULT 1, compacted INTEGER DEFAULT 0)")
            db.execute("INSERT INTO sessions VALUES ('chat', 'desktop', NULL, NULL)")
        self.sent = []
        self.watcher = push.ReplyWatcher(self.root, self.sent.append, sender=lambda p: p, health=Mock())
        self.watcher.poll()

    def reply(self, text, at):
        with closing_db(self.root / "state.db") as db:
            db.execute("INSERT INTO messages (session_id, role, content, finish_reason, timestamp)"
                       " VALUES ('chat', 'assistant', ?, 'stop', ?)", (text, at))

    def test_the_alert_carries_its_rows_time(self):
        now = time.time()
        self.reply("First.", now - 3)
        self.reply("Then this.", now - 1)
        self.assertEqual(self.watcher.poll(), 1)
        self.assertEqual(self.sent[0].text, "Then this.")
        self.assertEqual(getattr(self.sent[0], "written", None), now - 1)


class closing_db:
    def __init__(self, path):
        self.db = sqlite3.connect(path)

    def __enter__(self):
        return self.db

    def __exit__(self, *exc):
        self.db.commit()
        self.db.close()


if __name__ == "__main__":
    unittest.main()
