"""[viewing] 0.9.66: a reply written in a chat that is on a screen in front of its person alerts no device.

A tester: "With a bot conversation open in Hermes HQ on Mac, a reply from the bot also triggers a new-message push
notification on iPhone." Needs only Python: `python3 -m unittest test_viewing.py` from the plugin folder.
"""
import secrets
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import push  # noqa: E402


class FakeSender:
    def __init__(self):
        self.sent = []

    def send(self, device, item):
        self.sent.append((device.device_id, item.kind))


class FakeLineage:
    def __init__(self, ancestors):
        self.ancestors = ancestors

    def info(self, profile, session):
        return ("", frozenset(self.ancestors.get((profile, session), ())))


class Viewing(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = push.Store(self.root / "devices.db")
        self.sender = FakeSender()
        self.dispatcher = push.Dispatcher(self.store, sender_factory=lambda: self.sender)
        self.dispatcher.lineage = FakeLineage({})
        for name in ("phone-0001", "mac-00001"):
            self.store.upsert(push.Device(name, secrets.token_hex(32), "production", push.TOPIC, "*", {}, True, ""))

    def tearDown(self):
        self.dir.cleanup()

    def reply(self, session="chat-a", profile="otto"):
        return push.Push("turnDone", session=session, profile=profile, sender="Otto", text="Done.")

    def sent(self):
        return sorted(device for device, _ in self.sender.sent)

    def test_a_reply_in_the_chat_on_screen_alerts_nobody(self):
        push.set_viewing(self.root, "mac-00001", "chat-a", "otto")
        self.assertEqual(self.dispatcher.deliver(self.reply()), 0)
        self.assertEqual(self.sent(), [])

    def test_a_reply_in_another_chat_or_another_bots_alerts_as_before(self):
        push.set_viewing(self.root, "mac-00001", "chat-a", "otto")
        self.assertEqual(self.dispatcher.deliver(self.reply(session="chat-b")), 2)
        self.assertEqual(self.dispatcher.deliver(self.reply(profile="ivy")), 2)
        self.assertEqual(self.sent(), ["mac-00001", "mac-00001", "phone-0001", "phone-0001"])

    def test_nobody_looking_alerts_as_before(self):
        self.assertEqual(self.dispatcher.deliver(self.reply()), 2)

    def test_the_report_runs_out_by_itself(self):
        push.set_viewing(self.root, "mac-00001", "chat-a", "otto", ttl=45, now=1_000)
        self.assertEqual(self.store.viewed(1_044), [("mac-00001", "chat-a", "otto")])
        self.assertEqual(self.store.viewed(1_046), [])
        # The row above is long past by the real clock: the Mac went to sleep with the chat open.
        self.assertEqual(self.dispatcher.deliver(self.reply()), 2)

    def test_leaving_the_chat_brings_the_alerts_back(self):
        push.set_viewing(self.root, "mac-00001", "chat-a", "otto")
        push.clear_viewing(self.root, "mac-00001")
        self.assertEqual(self.dispatcher.deliver(self.reply()), 2)

    def test_a_device_shows_one_chat_at_a_time(self):
        push.set_viewing(self.root, "mac-00001", "chat-a", "otto")
        push.set_viewing(self.root, "mac-00001", "chat-b", "otto")
        self.assertEqual(self.dispatcher.deliver(self.reply(session="chat-a")), 2)
        self.assertEqual(self.dispatcher.deliver(self.reply(session="chat-b")), 0)

    def test_approvals_and_questions_still_alert_everywhere(self):
        push.set_viewing(self.root, "mac-00001", "chat-a", "otto")
        for kind in ("approval", "input"):
            self.sender.sent.clear()
            self.assertEqual(self.dispatcher.deliver(push.Push(kind, session="chat-a", profile="otto", request="r1")), 2, kind)

    def test_a_chat_that_changed_id_mid_turn_still_counts(self):
        push.set_viewing(self.root, "mac-00001", "chat-a", "otto")
        self.dispatcher.lineage = FakeLineage({("otto", "chat-a2"): {"chat-a"}})
        self.assertEqual(self.dispatcher.deliver(self.reply(session="chat-a2")), 0)

    def test_a_device_that_never_registered_for_alerts_can_report(self):
        push.set_viewing(self.root, "mac-quiet-1", "chat-a", "otto")
        self.assertEqual(self.dispatcher.deliver(self.reply()), 0)

    def test_how_long_a_report_may_live_is_bounded(self):
        self.assertEqual(push.set_viewing(self.root, "mac-00001", "chat-a", "otto", ttl=99_999)["ttl"], 120)
        self.assertEqual(push.set_viewing(self.root, "mac-00001", "chat-a", "otto", ttl=0)["ttl"], 5)

    def test_bad_reports_are_refused(self):
        for device, session, profile, ttl in (("x", "chat-a", "otto", 45), ("mac-00001", "", "otto", 45),
                                              ("mac-00001", "chat a", "otto", 45), ("mac-00001", "chat-a", "ot to", 45),
                                              ("mac-00001", "chat-a", "otto", "soon"), ("mac-00001", "chat-a", "otto", True)):
            with self.assertRaises(push.RouteError):
                push.set_viewing(self.root, device, session, profile, ttl)

    def test_forgetting_a_device_forgets_what_it_showed(self):
        push.set_viewing(self.root, "mac-00001", "chat-a", "otto")
        self.store.remove("mac-00001")
        self.assertEqual(self.dispatcher.deliver(self.reply()), 1)

    def test_status_says_so(self):
        status = push.status_body(self.root, None)
        self.assertTrue(status["viewing"])
        self.assertTrue(status["viewingAll"])
        self.assertTrue(status["viewingWs"])

    def test_wildcard_desktop_presence_quiets_all_reply_pushes(self):
        push.set_viewing(self.root, "win-00001", "*", "*")
        self.assertEqual(self.dispatcher.deliver(self.reply(session="chat-a", profile="otto")), 0)
        self.assertEqual(self.dispatcher.deliver(self.reply(session="chat-b", profile="ivy")), 0)
        self.assertEqual(self.sent(), [])

    def test_wildcard_desktop_presence_still_sends_approvals_and_inputs(self):
        push.set_viewing(self.root, "win-00001", "*", "*")
        for kind in ("approval", "input"):
            self.sender.sent.clear()
            self.assertEqual(self.dispatcher.deliver(push.Push(kind, session="chat-a", profile="otto", request="r1")), 2, kind)

    def test_desktop_presence_is_not_a_view_of_a_clarify_card(self):
        for profile in ("*", "otto"):
            push.set_viewing(self.root, "win-00001", "*", profile)
            question = push.Push("input", ask="clarify", session="chat-a", profile="otto", request="q1")
            self.assertEqual(self.dispatcher.deliver(question), 2)
            # Question marks in ordinary final replies do not change their delivery contract.
            reply = push.Push("turnDone", session="chat-a", profile="otto", text="Which one?")
            self.assertEqual(self.dispatcher.deliver(reply), 0)

    def test_only_a_live_chat_lease_can_silence_a_clarify_card_but_not_approval(self):
        question = push.Push("input", ask="clarify", session="chat-a", profile="otto", request="q1")
        approval = push.Push("approval", session="chat-a", profile="otto", request="a1")
        push.set_viewing(self.root, "mac-00001", "chat-a", "otto")
        self.assertEqual(self.dispatcher.deliver(question), 0)
        self.assertEqual(self.dispatcher.deliver(approval), 2)
        push.set_viewing(self.root, "mac-00001", "chat-a", "otto", ttl=45, now=1000)
        self.assertEqual(self.dispatcher.deliver(question), 2)

    def test_attached_responder_needs_a_viewing_check_not_a_second_card(self):
        import gateway_logins as logins
        from unittest.mock import patch
        key = "agent:otto:local:dm:chat-a"
        with patch.object(logins, "_adapter_for", return_value=object()), \
                patch.object(logins, "_viewer_via", return_value=(True, "")) as viewer:
            self.assertEqual(logins.clarify_delivery(self.root, key), "viewer")
            self.assertFalse(logins.would_forward_clarify(self.root, key))
            viewer.return_value = (None, "forwarded_peer")
            self.assertEqual(logins.clarify_delivery(self.root, key), "")

    def test_wildcard_profile_with_specific_session_is_refused(self):
        with self.assertRaises(push.RouteError):
            push.set_viewing(self.root, "win-00001", "chat-a", "*")

    def test_clearing_wildcard_presence_resumes_all_alerts(self):
        push.set_viewing(self.root, "win-00001", "*", "*")
        push.clear_viewing(self.root, "win-00001")
        self.assertEqual(self.dispatcher.deliver(self.reply(session="chat-b", profile="ivy")), 2)


class ReadClearsElsewhere(unittest.TestCase):
    """[read] App issue 784: a reply alert read on one device leaves the others' Notification Center."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = push.Store(self.root / "devices.db")
        self.sender = FakeSender()
        self.dispatcher = push.Dispatcher(self.store, sender_factory=lambda: self.sender)
        self.dispatcher.lineage = FakeLineage({})
        for name in ("phone-0001", "mac-00001", "ipad-0001"):
            self.store.upsert(push.Device(name, secrets.token_hex(32), "production", push.TOPIC, "*", {}, True, ""))
        self.reads = []

    def tearDown(self):
        self.dir.cleanup()

    def alert(self, session="chat-a", profile="otto"):
        return self.dispatcher.deliver(push.Push("turnDone", session=session, profile=profile, sender="Otto", text="Done."))

    def view(self, device, session="chat-a", profile="otto", now=None):
        push.set_viewing(self.root, device, session, profile, now=now, submit=self.reads.append)

    def test_opening_an_alerted_chat_tells_every_other_device(self):
        self.assertEqual(self.alert(), 3)
        self.view("mac-00001")
        self.assertEqual(len(self.reads), 1)
        read = self.reads[0]
        self.assertEqual((read.kind, read.session, read.profile, read.settled, read.skip),
                         ("read", "chat-a", "otto", True, "mac-00001"))
        self.sender.sent.clear()
        self.assertEqual(self.dispatcher.deliver(read), 2)
        self.assertEqual(sorted(d for d, _ in self.sender.sent), ["ipad-0001", "phone-0001"])
        payload = read.payload()
        self.assertEqual(payload["aps"], {"content-available": 1})
        self.assertEqual(payload["dispatch"]["kind"], "read")
        self.assertEqual(payload["dispatch"]["session"], "chat-a")

    def test_once_per_alert_not_per_heartbeat_or_device(self):
        self.alert()
        self.view("mac-00001")
        self.view("mac-00001")                   # the heartbeat while it stays on screen
        self.view("phone-0001")                  # read again on another device: nothing left to clear
        self.assertEqual(len(self.reads), 1)
        self.alert(session="chat-b")             # while the Mac shows chat-a, another chat's reply alerts
        self.view("mac-00001", session="chat-b")
        self.assertEqual([r.session for r in self.reads], ["chat-a", "chat-b"])

    def test_no_alert_sent_nothing_to_clear(self):
        self.view("mac-00001")
        self.view("mac-00001", session="chat-b")
        self.assertEqual(self.reads, [])
        push.set_viewing(self.root, "mac-00001", "chat-a", "otto", submit=self.reads.append)
        self.assertEqual(self.dispatcher.deliver(self.reply_while_viewed()), 0)
        self.view("phone-0001")
        self.assertEqual(self.reads, [], "a reply nobody was alerted for leaves nothing to clear")

    def reply_while_viewed(self):
        return push.Push("turnDone", session="chat-a", profile="otto", sender="Otto", text="Done.")

    def test_another_bots_chat_of_the_same_id_is_its_own(self):
        self.alert(profile="ivy")
        self.view("mac-00001", profile="otto")
        self.assertEqual(self.reads, [])
        self.view("mac-00001", profile="ivy")
        self.assertEqual(len(self.reads), 1)

    def test_old_marks_run_out(self):
        self.store.note_alerted("chat-a", "otto", now=1000.0)
        self.view("mac-00001", now=1000.0 + push.ALERTED_KEEP + 1)
        self.assertEqual(self.reads, [])

    def test_coming_back_after_leaving_counts_again(self):
        self.alert()
        self.view("phone-0001")
        push.clear_viewing(self.root, "phone-0001")   # the app went to the background
        self.alert()
        self.view("phone-0001")                        # back on the same chat
        self.assertEqual(len(self.reads), 2)

    def test_a_failing_read_push_never_fails_the_report(self):
        self.alert()
        def broken(_):
            raise RuntimeError("boom")
        self.assertEqual(push.set_viewing(self.root, "mac-00001", "chat-a", "otto", submit=broken)["ok"], True)


if __name__ == "__main__":
    unittest.main()