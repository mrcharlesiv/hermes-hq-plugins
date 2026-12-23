"""[915] A task ticked done (in the app on any device, or by its bot) takes its alert out of every device's
Notification Center: one silent settle push, `dispatch.request` = the task's id. Needs only Python:
`python3 -m unittest test_task_settle.py` from the plugin folder.
"""
import json
import secrets
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import push  # noqa: E402
import test_tasks  # noqa: E402
from test_tasks import FakeCtx, store  # noqa: E402
tasks = test_tasks.tasks  # the same module object test_tasks built its Store from


class FakeSender:
    def __init__(self):
        self.sent = []

    def send(self, device, item):
        self.sent.append((device.device_id, item))


class FakeLineage:
    def info(self, profile, session):
        return ("", frozenset())


class SettlePush(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.store = push.Store(self.root / "devices.db")
        self.sender = FakeSender()
        self.dispatcher = push.Dispatcher(self.store, sender_factory=lambda: self.sender)
        self.dispatcher.lineage = FakeLineage()
        for name in ("phone-0001", "mac-00001"):
            self.store.upsert(push.Device(name, secrets.token_hex(32), "production", push.TOPIC, "*", {}, True, ""))

    def tearDown(self):
        self.dir.cleanup()

    def test_settle_reaches_every_device_including_the_one_it_was_ticked_on(self):
        sent = []
        self.assertTrue(push.settle_task(self.root, "t-123", "otto", submit=sent.append))
        self.assertEqual(len(sent), 1)
        item = sent[0]
        self.assertEqual((item.kind, item.request, item.profile, item.settled, item.skip), ("task", "t-123", "otto", True, ""))
        self.assertEqual(self.dispatcher.deliver(item), 2)

    def test_payload_is_silent_and_names_the_task(self):
        payload = push.Push("task", request="t-123", profile="otto", settled=True).payload()
        self.assertEqual(payload["aps"], {"content-available": 1})
        self.assertEqual((payload["dispatch"]["request"], payload["dispatch"]["settled"], payload["dispatch"]["kind"]),
                         ("t-123", True, "task"))
        self.assertNotIn("alert", payload["aps"])

    def test_no_task_id_sends_nothing(self):
        sent = []
        self.assertFalse(push.settle_task(self.root, "", "otto", submit=sent.append))
        self.assertEqual(sent, [])

    def test_a_failing_submit_never_raises(self):
        def boom(_):
            raise RuntimeError("down")
        self.assertFalse(push.settle_task(self.root, "t-1", "otto", submit=boom))


def test_done_by_the_bot_settles_once_and_never_alerts(tmp_path):
    s = store(tmp_path)
    ctx = FakeCtx()
    notified, settled = [], []
    tasks.register_tools(ctx, lambda: s, lambda: "otto", lambda task, prof: notified.append(task["status"]),
                         None, lambda task, prof: settled.append((task["id"], task["status"], prof)))
    added = json.loads(ctx.tools["tasks_add"]({"title": "Find a vet appointment", "who": "bot"}))
    ctx.tools["tasks_update"]({"id": added["id"], "status": "ready"})
    ctx.tools["tasks_update"]({"id": added["id"], "status": "done"})
    ctx.tools["tasks_update"]({"id": added["id"], "status_note": "Booked"})  # still done: nothing again
    assert notified == ["ready"]
    assert settled == [(added["id"], "done", "otto")]


def test_without_a_settle_hook_nothing_changes(tmp_path):
    s = store(tmp_path)
    ctx = FakeCtx()
    notified = []
    tasks.register_tools(ctx, lambda: s, lambda: "otto", lambda task, prof: notified.append(task["status"]))
    added = json.loads(ctx.tools["tasks_add"]({"title": "Find a vet appointment", "who": "bot"}))
    out = json.loads(ctx.tools["tasks_update"]({"id": added["id"], "status": "done"}))
    assert (out["status"], notified) == ("done", [])

if __name__ == "__main__":
    unittest.main()


def test_ticking_done_in_the_app_settles_once(tmp_path, monkeypatch):
    import importlib.util
    pytest = __import__("pytest")
    pytest.importorskip("fastapi")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    monkeypatch.setenv("HERMES_HQ_PUSH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HERMES_HQ_PUSH_RELAY_URL", "off")
    push._watcher_started = True  # no reply watcher in a test
    spec = importlib.util.spec_from_file_location("hermes_hq_push_api_settle_under_test",
                                                  Path(__file__).resolve().parent / "dashboard" / "plugin_api.py")
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    settled = []
    monkeypatch.setattr(api.push, "settle_task", lambda root, task_id, profile, submit=None: settled.append(task_id))
    app = FastAPI()
    app.include_router(api.router, prefix="/api/plugins/hermes-hq-push")
    client = TestClient(app)
    base = "/api/plugins/hermes-hq-push"
    task = client.post(f"{base}/tasks", json={"title": "Call the vet", "who": "me"}).json()
    renamed = client.patch(f"{base}/tasks/{task['id']}", json={"rev": task["rev"], "title": "Call the vet today"}).json()
    assert settled == []  # not done: nothing
    done = client.patch(f"{base}/tasks/{task['id']}", json={"rev": renamed["rev"], "status": "done"}).json()
    assert done["status"] == "done" and settled == [task["id"]]
    client.patch(f"{base}/tasks/{task['id']}", json={"rev": done["rev"], "status": "done"})  # already done
    assert settled == [task["id"]]
