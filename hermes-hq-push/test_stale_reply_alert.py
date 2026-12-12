"""A reply alert never repeats a reply the person already got: a context compaction that writes the chat's last reply
again (same message, fresh row id, and a fresh timestamp or rewritten text), or a background turn whose reply is the
same text as the alert before it. Plus one metadata-only log line per alert sent or skipped.

Invented chats and texts only. Needs Python and the plugin folder: `python3 -m pytest test_stale_reply_alert.py`.
"""
import hashlib
import logging
import secrets
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import push  # noqa: E402

ANSWER = "The build passed on the second try; the flaky test is now skipped on CI."


class StaleReply(unittest.TestCase):
    """Hermes's own shape (v0.23+): every row has a message_uid that each compaction copy keeps."""
    NOW = 1_800_000_000.0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "state.db"
        with self.db() as db:
            db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model_config TEXT,"
                       " parent_session_id TEXT, end_reason TEXT, title TEXT)")
            db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
                       " content TEXT, finish_reason TEXT, tool_calls TEXT, timestamp REAL, message_uid TEXT,"
                       " active INTEGER DEFAULT 1, compacted INTEGER DEFAULT 0)")
            db.execute("INSERT INTO sessions (id, source) VALUES ('chat', 'tui')")
        self.sent = []
        self.monotonic = 100.0
        wall = patch.object(push.time, "time", return_value=self.NOW)
        self.wall = wall.start()
        self.addCleanup(wall.stop)
        self.watcher = push.ReplyWatcher(self.root, self.sent.append, sender=lambda p: p, health=Mock(),
                                         clock=lambda: self.monotonic)
        self.watcher.poll()

    def db(self):
        return sqlite3.connect(self.path)

    def row(self, role, text, at, uid=None, finish=None, session="chat"):
        with self.db() as db:
            return db.execute("INSERT INTO messages (session_id, role, content, finish_reason, timestamp, message_uid)"
                              " VALUES (?, ?, ?, ?, ?, ?)",
                              (session, role, text, finish, at, uid or secrets.token_hex(8))).lastrowid

    def reply(self, text=ANSWER, at=None, uid=None, session="chat"):
        return self.row("assistant", text, self.NOW if at is None else at, uid, "stop", session)

    def later(self, seconds):
        self.wall.return_value = self.NOW + seconds
        self.monotonic += seconds

    def alerted_and_read(self):
        """Reply A went out and the person read it."""
        self.row("user", "Is the build green?", self.NOW - 30)
        original = self.reply(uid="uid-a")
        self.assertEqual(self.watcher.poll(), 1)
        self.sent.clear()
        return original

    def compact(self, original, **copy):
        """In-place compaction: the old rows step aside, the summary and the kept tail are written again."""
        with self.db() as db:
            db.execute("UPDATE messages SET active = 0, compacted = 1 WHERE session_id = 'chat'")
            db.execute("UPDATE messages SET compacted = 0 WHERE id = ?", (original,))
        self.row("user", "[CONTEXT SUMMARY]: earlier work on the build.", self.NOW + 300)
        self.reply(**{"uid": "uid-a", **copy})

    # Case 1: a background turn, compacted mid-turn, then an alert with the previous reply.

    def test_compaction_copy_with_a_fresh_timestamp_is_not_new(self):
        original = self.alerted_and_read()
        self.later(300)
        self.row("user", "[ASYNC DELEGATION BATCH COMPLETE] 1 task finished.", self.NOW + 290)
        # A kept-tail dict without its timestamp is stamped at the commit (Hermes _insert_message_rows).
        self.compact(original, at=self.NOW + 300)
        self.assertEqual(self.watcher.poll(), 0)
        self.assertEqual(self.sent, [])

    def test_compaction_copy_with_rewritten_text_is_not_new(self):
        original = self.alerted_and_read()
        self.later(300)
        self.compact(original, text="Summary of earlier work.\n\n" + ANSWER, at=self.NOW + 300)
        self.assertEqual(self.watcher.poll(), 0)

    def test_compaction_copy_into_a_compression_child_is_not_new(self):
        self.alerted_and_read()
        self.later(300)
        with self.db() as db:
            db.execute("UPDATE sessions SET end_reason = 'compression' WHERE id = 'chat'")
            db.execute("INSERT INTO sessions (id, source, parent_session_id) VALUES ('child', 'tui', 'chat')")
        self.reply(uid="uid-a", at=self.NOW + 300, session="child")
        self.assertEqual(self.watcher.poll(), 0)

    def test_background_turn_that_says_the_previous_reply_again_is_not_new(self):
        self.alerted_and_read()
        self.later(300)
        self.row("user", "[ASYNC DELEGATION BATCH COMPLETE] 1 task finished.", self.NOW + 290)
        self.reply(at=self.NOW + 300)  # the same words, a new message
        self.assertEqual(self.watcher.poll(), 0)
        self.assertEqual(self.sent, [])

    def test_repeat_in_a_compression_child_is_not_new(self):
        self.alerted_and_read()
        self.later(300)
        with self.db() as db:
            db.execute("UPDATE sessions SET end_reason = 'compression' WHERE id = 'chat'")
            db.execute("INSERT INTO sessions (id, source, parent_session_id) VALUES ('child', 'tui', 'chat')")
        self.reply(at=self.NOW + 300, session="child")
        self.assertEqual(self.watcher.poll(), 0)

    def test_background_turn_ending_silent_alerts_nothing(self):
        self.alerted_and_read()
        self.later(300)
        self.row("user", "[ASYNC DELEGATION BATCH COMPLETE] 1 task finished.", self.NOW + 290)
        self.reply("[SILENT]", at=self.NOW + 300)
        self.assertEqual(self.watcher.poll(), 0)

    # What still alerts.

    def test_a_new_reply_after_a_compaction_still_alerts(self):
        original = self.alerted_and_read()
        self.later(300)
        self.compact(original, at=self.NOW + 300)
        self.reply("The deploy is done too.", at=self.NOW + 301)
        self.assertEqual(self.watcher.poll(), 1)
        self.assertEqual([p.text for p in self.sent], ["The deploy is done too."])

    def test_the_same_words_after_another_alert_still_alert(self):
        self.alerted_and_read()
        self.later(60)
        self.reply("Something else.", at=self.NOW + 60)
        self.assertEqual(self.watcher.poll(), 1)
        self.later(60)
        self.reply(at=self.NOW + 120)
        self.assertEqual(self.watcher.poll(), 1)
        self.assertEqual([p.text for p in self.sent], ["Something else.", ANSWER])

    def test_a_short_answer_said_again_still_alerts(self):
        self.row("user", "Deploy it.", self.NOW - 30)
        self.reply("Done.")
        self.assertEqual(self.watcher.poll(), 1)
        self.later(120)
        self.row("user", "Deploy it again.", self.NOW + 110)
        self.reply("Done.", at=self.NOW + 120)
        self.assertEqual(self.watcher.poll(), 1)

    def test_the_same_words_much_later_alert_again(self):
        self.alerted_and_read()
        self.later(push.ReplyWatcher.REPEAT_S + 1)
        self.reply(at=self.NOW + push.ReplyWatcher.REPEAT_S + 1)
        self.assertEqual(self.watcher.poll(), 1)

    def test_the_same_words_in_another_chat_alert(self):
        self.alerted_and_read()
        with self.db() as db:
            db.execute("INSERT INTO sessions (id, source) VALUES ('other', 'tui')")
        self.reply(at=self.NOW + 1, session="other")
        self.assertEqual(self.watcher.poll(), 1)

    def test_a_uid_shared_with_an_unrelated_chat_alerts(self):
        self.alerted_and_read()
        with self.db() as db:
            db.execute("INSERT INTO sessions (id, source) VALUES ('other', 'tui')")
        self.reply("A different answer.", uid="uid-a", at=self.NOW + 1, session="other")
        self.assertEqual(self.watcher.poll(), 1)


class AlertLog(unittest.TestCase):
    """One INFO line per alert sent or skipped: what kind, which chat (a hash), how long, and why not. No words."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = push.Store(self.root / "devices.db")
        self.sent = []
        sender = Mock()
        sender.send.side_effect = lambda device, item: self.sent.append(device.device_id)
        self.dispatcher = push.Dispatcher(self.store, sender_factory=lambda: sender)
        self.store.upsert(push.Device("phone-0001", secrets.token_hex(32), "production", push.TOPIC, "*", {}, True, ""))

    def reply(self):
        return push.Push("turnDone", session="chat-a", profile="otto", sender="Otto", text=ANSWER)

    def lines(self, call):
        with self.assertLogs(push.NAME, level="INFO") as logs:
            call()
        return [line for line in logs.output if " alert " in line]

    def test_a_sent_alert_logs_one_line_without_its_words(self):
        lines = self.lines(lambda: self.dispatcher.deliver(self.reply()))
        self.assertEqual(len(lines), 1)
        chat = hashlib.sha256(b"chat-a").hexdigest()[:12]
        self.assertIn("alert sent", lines[0])
        self.assertIn("kind=turnDone", lines[0])
        self.assertIn(f"chat={chat}", lines[0])
        self.assertIn(f"len={len(ANSWER)}", lines[0])
        self.assertIn("devices=1", lines[0])
        for private in ("chat-a", "Otto", "otto", "build", ANSWER):
            self.assertNotIn(private, lines[0])

    def test_an_alert_kept_quiet_for_the_chat_on_screen_logs_why(self):
        push.set_viewing(self.root, "phone-0001", "chat-a", "otto")
        self.dispatcher.lineage = Mock(info=lambda profile, session: ("", frozenset()))
        lines = self.lines(lambda: self.dispatcher.deliver(self.reply()))
        self.assertEqual(len(lines), 1)
        self.assertIn("alert skipped", lines[0])
        self.assertIn("reason=viewing", lines[0])
        self.assertEqual(self.sent, [])

    def test_a_repeat_the_watcher_drops_logs_why(self):
        case = StaleReply("test_background_turn_that_says_the_previous_reply_again_is_not_new")
        case.setUp()
        try:
            case.alerted_and_read()
            case.later(300)
            case.reply(at=case.NOW + 300)
            lines = self.lines(case.watcher.poll)
        finally:
            case.doCleanups()
        self.assertEqual(len(lines), 1)
        self.assertIn("alert skipped", lines[0])
        self.assertIn("reason=repeat", lines[0])
        self.assertNotIn(ANSWER, lines[0])


if __name__ == "__main__":
    logging.basicConfig()
    unittest.main()
