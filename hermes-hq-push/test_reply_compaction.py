"""Compaction copies are history, not new reply endings (hermes-hq-app#736)."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import push


class ReplyCompaction(unittest.TestCase):
    NOW = 1_800_000_000.0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "state.db"
        with self.db() as db:
            db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model_config TEXT, parent_session_id TEXT)")
            db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT,"
                       " content TEXT, finish_reason TEXT, tool_calls TEXT, timestamp REAL,"
                       " active INTEGER DEFAULT 1, compacted INTEGER DEFAULT 0)")
            db.execute("INSERT INTO sessions VALUES ('chat', 'desktop', NULL, NULL)")
        self.sent, self.ended = [], []
        self.health = Mock()
        self.monotonic = 100.0
        wall = patch.object(push.time, "time", return_value=self.NOW)
        self.wall = wall.start()
        self.addCleanup(wall.stop)
        self.watcher = push.ReplyWatcher(self.root, self.sent.append, sender=lambda p: p, health=self.health,
                                         clock=lambda: self.monotonic,
                                         turn_ended=lambda p, s: self.ended.append((p, s)))
        self.watcher.poll()

    def db(self):
        return sqlite3.connect(self.path)

    def reply(self, text="The old answer.", at=None, finish="stop", session="chat"):
        with self.db() as db:
            return db.execute("INSERT INTO messages (session_id, role, content, finish_reason, timestamp)"
                              " VALUES (?, 'assistant', ?, ?, ?)",
                              (session, text, finish, self.NOW if at is None else at)).lastrowid

    def reset_events(self):
        self.sent.clear()
        self.ended.clear()
        self.health.reset_mock()

    def test_compaction_reinserts_an_already_alerted_reply(self):
        original = self.reply()
        self.assertEqual(self.watcher.poll(), 1)
        self.assertEqual(self.sent[0].message_id, original)
        self.reset_events()
        with self.db() as db:
            db.execute("UPDATE messages SET active = 0, compacted = 0 WHERE id = ?", (original,))
        self.reply()
        self.assertEqual(self.watcher.poll(), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ended, [])
        self.health.record.assert_not_called()

    def test_old_copy_is_skipped_even_after_original_is_deleted(self):
        original = self.reply()
        self.assertEqual(self.watcher.poll(), 1)
        self.reset_events()
        self.wall.return_value = self.NOW + 1200
        with self.db() as db:
            db.execute("DELETE FROM messages WHERE id = ?", (original,))
        self.reply()
        self.assertEqual(self.watcher.poll(), 0)
        self.assertEqual(self.ended, [])
        self.health.record.assert_not_called()

    def test_new_reply_in_the_same_pass_still_alerts(self):
        self.reply()
        self.watcher.poll()
        self.reset_events()
        self.reply("A new answer.", at=self.NOW + 1)
        self.reply()  # a copied tail row after the fresh reply must not replace the alert text
        self.assertEqual(self.watcher.poll(), 1)
        self.assertEqual([p.text for p in self.sent], ["A new answer."])
        self.assertEqual(self.ended, [("default", "chat")])
        self.health.record.assert_called_once_with("replies:stop", count=1)

    def test_late_finish_reason_still_alerts_through_pending(self):
        row = self.reply(finish=None)
        self.assertEqual(self.watcher.poll(), 0)
        self.monotonic += self.watcher.RECHECK_S
        self.wall.return_value = self.NOW + self.watcher.RECHECK_S
        with self.db() as db:
            db.execute("UPDATE messages SET finish_reason = 'stop' WHERE id = ?", (row,))
        self.assertEqual(self.watcher.poll(), 1)
        self.assertEqual(self.ended, [("default", "chat")])
        self.assertNotIn(row, self.watcher.open[self.path])

    def test_pending_copy_does_not_end_the_live_turn(self):
        self.reply()
        self.watcher.poll()
        self.reset_events()
        row = self.reply(finish=None)
        self.watcher.poll()
        with self.db() as db:
            db.execute("UPDATE messages SET finish_reason = 'stop' WHERE id = ?", (row,))
        self.assertEqual(self.watcher.poll(), 0)
        self.assertEqual(self.ended, [])
        self.health.record.assert_not_called()

    def test_pending_reply_that_becomes_old_does_not_alert(self):
        row = self.reply(finish=None)
        self.watcher.poll()
        self.reset_events()
        self.wall.return_value = self.NOW + 1200
        with self.db() as db:
            db.execute("UPDATE messages SET finish_reason = 'stop' WHERE id = ?", (row,))
        self.assertEqual(self.watcher.poll(), 0)
        self.assertEqual(self.ended, [])

    def test_copy_into_a_compression_descendant_is_not_new(self):
        self.reply()
        self.watcher.poll()
        self.reset_events()
        with self.db() as db:
            db.execute("INSERT INTO sessions VALUES ('middle', 'desktop', NULL, 'chat')")
            db.execute("INSERT INTO sessions VALUES ('child', 'desktop', NULL, 'middle')")
        self.reply(session="child")
        self.assertEqual(self.watcher.poll(), 0)
        self.assertEqual(self.ended, [])
        self.health.record.assert_not_called()

    def test_same_content_with_a_new_timestamp_is_new(self):
        self.reply()
        self.watcher.poll()
        self.reply("Another answer.", at=self.NOW + 1)
        self.watcher.poll()
        self.reset_events()
        # Not a copy (its time is its own) and not a repeat of the chat's last alert (ReplyWatcher.REPEAT_S).
        self.reply(at=self.NOW + 2)
        self.assertEqual(self.watcher.poll(), 1)

    def test_same_content_and_timestamp_in_an_unrelated_session_is_new(self):
        self.reply()
        self.watcher.poll()
        self.reset_events()
        with self.db() as db:
            db.execute("INSERT INTO sessions VALUES ('other', 'desktop', NULL, NULL)")
        self.reply(session="other")
        self.assertEqual(self.watcher.poll(), 1)

    def test_missing_timestamp_column_keeps_legacy_behavior(self):
        with self.db() as db:
            db.execute("ALTER TABLE messages DROP COLUMN timestamp")
            db.execute("INSERT INTO messages (session_id, role, content, finish_reason)"
                       " VALUES ('chat', 'assistant', 'A legacy answer.', 'stop')")
        self.assertEqual(self.watcher.poll(), 1)

    def test_missing_parent_column_still_deduplicates_same_session(self):
        with self.db() as db:
            db.execute("ALTER TABLE sessions DROP COLUMN parent_session_id")
        self.test_compaction_reinserts_an_already_alerted_reply()


if __name__ == "__main__":
    unittest.main()
