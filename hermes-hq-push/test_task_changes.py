"""[tasks] Any change to the shared list reaches every device: a silent push to the ones that asked, a plugin event to the
connected apps. Needs only Python: `python3 -m unittest test_task_changes.py` from the plugin folder.
"""
import secrets
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import push  # noqa: E402
import test_tasks  # noqa: E402
tasks = test_tasks.tasks


class TaskChanges(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.devices = push.Store(self.root / "devices.db")
        self.now, self.sent, self.told = 100.0, [], 0
        self.watcher = push.TasksWatcher(self.root / "tasks.db", self.devices, self.sent.append, tell=self.tell,
                                         clock=lambda: self.now)

    def tearDown(self):
        self.dir.cleanup()

    def tell(self):
        self.told += 1

    def device(self, name, kinds):
        self.devices.upsert(push.registration(name, secrets.token_hex(32), "production", push.TOPIC, "*", kinds))

    def after(self, seconds):
        self.now += seconds
        return self.watcher.poll()

    def test_every_kind_of_change_sends_one_quiet_push(self):
        self.device("phone-0001", {"tasks": True})
        self.watcher.poll()  # no list yet
        store = tasks.Store(self.root / "tasks.db")
        made = store.create({"title": "Water the plants"}, "you", {"kind": "app"})
        self.assertFalse(self.after(1))
        self.assertEqual(self.told, 1)  # connected apps hear at once
        self.assertTrue(self.after(2))
        self.assertFalse(self.after(60))
        for change in (lambda: store.update_route(made["id"], store.get(made["id"])["rev"], {"due": "2027-01-04T09:00:00+00:00"}),
                       lambda: store.update_route(made["id"], store.get(made["id"])["rev"], {"status": "done"}),
                       lambda: store.delete(made["id"])):
            before = len(self.sent)
            change()
            self.after(60), self.after(2)
            self.assertEqual(len(self.sent), before + 1)
        item = self.sent[-1]
        self.assertEqual((item.kind, item.settled), ("tasks", True))
        payload = item.payload()
        self.assertEqual(payload, {"aps": {"content-available": 1},
                                   "dispatch": {"kind": "tasks", "request": "tasks", "settled": True}})

    def test_a_list_from_before_it_started_is_no_change(self):
        self.device("phone-0001", {"tasks": True})
        tasks.Store(self.root / "tasks.db").create({"title": "Old"}, "you", {"kind": "app"})
        self.watcher.poll()
        self.assertFalse(self.after(60))
        self.assertEqual((self.sent, self.told), ([], 0))

    def test_a_busy_list_is_told_once_and_its_last_change_still_counts(self):
        self.device("phone-0001", {"tasks": True})
        store = tasks.Store(self.root / "tasks.db")
        self.watcher.poll()
        for n in range(5):
            store.create({"title": f"Task {n}"}, "you", {"kind": "app"})
            self.after(0.5)
        self.assertEqual(self.sent, [])
        self.assertTrue(self.after(2))
        store.create({"title": "Late"}, "you", {"kind": "app"})
        self.after(1)
        self.assertFalse(self.after(5))
        self.assertTrue(self.after(push.TasksWatcher.GAP_S))
        self.assertEqual(len(self.sent), 2)

    def test_only_a_device_that_asked_is_woken(self):
        self.device("old-phone-1", {"turnDone": True})
        store = tasks.Store(self.root / "tasks.db")
        self.watcher.poll()
        store.create({"title": "One"}, "you", {"kind": "app"})
        self.after(1), self.after(5)
        self.assertEqual(self.sent, [])
        self.device("new-phone-1", {"turnDone": True, "tasks": True})
        store.create({"title": "Two"}, "you", {"kind": "app"})
        self.after(1), self.after(5)
        self.assertEqual(len(self.sent), 1)
        got = []
        sender = types.SimpleNamespace(send=lambda device, item: got.append(device.device_id))
        self.assertEqual(push.Dispatcher(self.devices, sender_factory=lambda: sender).deliver(self.sent[0]), 1)
        self.assertEqual(got, ["new-phone-1"])

    def test_it_leaves_a_waiting_reply_alert_alone(self):
        self.device("phone-0001", {"tasks": True})
        sender = types.SimpleNamespace(send=lambda device, item: None)
        dispatcher = push.Dispatcher(self.devices, sender_factory=lambda: sender)
        dispatcher.retries = [(0, 1, 0, 1, "phone-0001", push.Push("turnDone", session="s-1", profile="otto"))]
        dispatcher.deliver(push.Push("tasks", request="tasks", settled=True))
        self.assertEqual(len(dispatcher.retries), 1)

    def test_an_older_hermes_without_plugin_events_is_fine(self):
        server = {"tui_gateway.server": types.SimpleNamespace()}
        with mock.patch.dict(sys.modules, {**server, "hermes_cli": None, "hermes_cli.plugin_events": None}):
            push.tell_apps_tasks_changed()
        calls = []
        fake = types.SimpleNamespace(broadcast_plugin_event=lambda *args: calls.append(args))
        with mock.patch.dict(sys.modules, {"hermes_cli": types.SimpleNamespace(), "hermes_cli.plugin_events": fake}):
            sys.modules.pop("tui_gateway.server", None)
            push.tell_apps_tasks_changed()
            self.assertEqual(calls, [])  # a process without the apps' server has no app to tell
            sys.modules.update(server)
            push.tell_apps_tasks_changed()
        self.assertEqual(calls, [("hermes-hq-push", "tasks.changed")])

    def test_every_process_tells_its_own_apps(self):
        told = threading.Event()
        with mock.patch.object(push, "data_dir", return_value=self.root), \
                mock.patch.object(push, "tell_apps_tasks_changed", told.set):
            store = tasks.Store(self.root / "tasks.db")
            push.stop_task_events()  # one another test file started
            self.assertTrue(push.start_task_events())
            self.addCleanup(push.stop_task_events)
            self.assertFalse(push.start_task_events())  # one per process
            time.sleep(0.3)
            store.create({"title": "Water the plants"}, "you", {"kind": "app"})
            self.assertTrue(told.wait(5))
            push.stop_task_events()
            self.assertTrue(push.start_task_events())  # a reload gets a fresh one at once
            push.stop_task_events()

    def test_status_says_so(self):
        self.assertIs(push.status_body(self.root, None)["taskChanges"], True)


if __name__ == "__main__":
    unittest.main()
