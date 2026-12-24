"""Alerts that ask a phone to read the chat they are about (``prefetch``, 0.9.109).

``content-available`` rides on reply, approval and question alerts, only to a device that registered ``prefetch``; a
relay that refuses it still delivers the alert. Standard library only (sealing checks skip without ``cryptography``).
``python3 -m unittest test_prefetch.py`` from the plugin folder, or pytest.
"""
import base64
import importlib.util
import json
import secrets
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("hermes_hq_push_core", HERE / "push.py")
push = importlib.util.module_from_spec(_spec)
sys.modules["hermes_hq_push_core"] = push  # dataclasses resolve annotations through it
_spec.loader.exec_module(push)

SESSION = "20261026_193600_abcdef"
TOKEN = "ab" * 32


def register(root, **extra):
    store = push.Store(root / "devices.db")
    device = push.registration("device-0001", TOKEN, "sandbox", push.TOPIC, account="ab" * 32, **extra)
    store.upsert(device)
    return store, device


def alert(kind="turnDone", **extra):
    return push.Push(kind, session=SESSION, profile="sam", sender="Sam", text="Invented note", **extra)


class Answer:
    headers: dict = {}

    def __init__(self, status):
        self.status_code, self.text = status, ""

    def json(self):
        return {}


class PrefetchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def relay(self, statuses):
        relay = push.Relay("https://relay.example.com", "invented")
        sent = []

        def post(body):
            sent.append(json.loads(json.dumps(body)))
            return Answer(statuses.pop(0) if statuses else 200)

        relay._post = post
        return relay, sent

    def body(self, device, item):
        return push.Relay("https://relay.example.com", "invented").body(device, item)["payload"]

    def test_only_a_device_that_asked_is_woken(self):
        store, asked = register(self.root, prefetch=True)
        self.assertTrue(store.devices()[0].prefetch)
        self.assertEqual(self.body(asked, alert())["aps"]["content-available"], 1)
        _, plain = register(self.root)  # an older app sends no field
        self.assertNotIn("content-available", self.body(plain, alert())["aps"])

    def test_which_alerts(self):
        _, device = register(self.root, prefetch=True)
        for kind in ("turnDone", "approval", "input"):
            self.assertIn("content-available", self.body(device, alert(kind))["aps"])
        self.assertNotIn("content-available", self.body(device, alert("task"))["aps"])
        self.assertIn("alert", self.body(device, alert())["aps"])

    def test_an_older_app_gets_the_alert_unchanged(self):
        _, plain = register(self.root)
        item = alert(message_id=41, written=5.0)
        self.assertEqual(plain.prefetch, False)
        self.assertEqual(self.body(plain, item), item.payload(plain.previews, plain.account))
        self.assertNotIn("row", self.body(plain, item)["dispatch"])

    def test_a_silent_tasks_update_keeps_its_wake(self):
        _, device = register(self.root, prefetch=True)
        relay, sent = self.relay([400])
        with self.assertRaises(push.DeliveryError):
            relay.send(device, push.Push("tasks.changed"))
        self.assertEqual(len(sent), 1)  # not resent with its wake taken off
        relay.no_wake = True
        relay.send(device, push.Push("tasks.changed"))
        self.assertEqual(sent[-1]["payload"]["aps"], {"content-available": 1})

    def test_a_refused_resend_is_one_visible_alert_at_most(self):
        _, device = register(self.root, prefetch=True)
        relay, sent = self.relay([400, 400])
        with self.assertRaises(push.DeliveryError):
            relay.send(device, alert())
        self.assertEqual(len(sent), 2)
        self.assertFalse(relay.no_wake)

    def test_sealed_alert_carries_it_inside_and_outside(self):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ImportError:
            self.skipTest("cryptography")
        key = secrets.token_bytes(32)
        _, device = register(self.root, prefetch=True, seal=base64.b64encode(key).decode())
        outer = self.body(device, alert(message_id=7, sent_us=1))
        self.assertEqual(outer["aps"]["content-available"], 1)
        self.assertEqual(outer["aps"]["mutable-content"], 1)
        raw = base64.b64decode(outer["seal"]["box"])
        inner = json.loads(AESGCM(key).decrypt(raw[:12], raw[12:], b"dispatch-push seal v1"))
        self.assertEqual(inner["aps"]["content-available"], 1)
        self.assertEqual(inner["dispatch"]["messageId"], 7)
        self.assertNotIn("row", inner["dispatch"])
        self.assertNotIn("Invented note", json.dumps(outer))

    def test_a_relay_that_refuses_it_still_delivers_the_alert(self):
        _, device = register(self.root, prefetch=True)
        relay, sent = self.relay([400, 200])
        relay.send(device, alert())
        self.assertIn("content-available", sent[0]["payload"]["aps"])
        self.assertNotIn("content-available", sent[1]["payload"]["aps"])
        relay.send(device, alert())  # and isn't asked again
        self.assertEqual(len(sent), 3)
        self.assertNotIn("content-available", sent[2]["payload"]["aps"])

    def test_silent_settle_is_unchanged(self):
        _, device = register(self.root, prefetch=True)
        relay, sent = self.relay([200])
        relay.no_wake = True
        relay.send(device, alert("approval", request="0123456789abcdef", settled=True))
        self.assertEqual(sent[0]["payload"]["aps"], {"content-available": 1})


if __name__ == "__main__":
    unittest.main()
