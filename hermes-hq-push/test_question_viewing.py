"""One native question, one alert per eligible device, until the request closes."""
import importlib.util
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import push  # noqa: E402


class QuestionViewing(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = 1000.0
        wall = patch.object(push.time, 'time', lambda: self.now)
        wall.start()
        self.addCleanup(wall.stop)
        self.store = push.Store(self.root / 'devices.db')
        for name, token, kinds in [('desktop-1', 'a', {}), ('phone-old', 'b', {'approval': True}),
                                    ('phone-off', 'c', {'input': False})]:
            self.store.upsert(push.Device(name, token * 64, 'production', push.TOPIC, '*', kinds))
        self.sent = []
        self.sender = SimpleNamespace(send=lambda device, item: self.sent.append((device.device_id, item.settled)))
        self.d = push.Dispatcher(self.store, sender_factory=lambda: self.sender, clock=lambda: self.now)
        self.d.lineage = SimpleNamespace(info=lambda profile, session: ('', {'previous'}))
        self.q = push.Push('input', ask='clarify', request='r1', profile='bot', session='chat')
        self.active = {}
        push.remember_input(self.active, self.q)

    def view(self, device='desktop-1', chat='chat', ttl=45, profile='bot'):
        push.set_viewing(self.root, device, chat, profile, ttl=ttl, now=self.now)

    def tick(self, seconds):
        self.now += seconds
        return self.d.retry_due()

    def close(self):
        return push.settled_input({'request_id': 'r1', 'outcome': 'answered'}, self.active)

    def test_expiry_delivers_once_without_a_second_hook(self):
        self.view()
        self.assertEqual(self.d.deliver(self.q), 0)
        self.assertEqual(self.tick(40), 0)
        self.assertEqual(self.tick(10), 2)
        self.assertEqual(self.tick(180), 0)
        self.assertCountEqual(self.sent, [('desktop-1', False), ('phone-old', False)])

    def test_renewal_union_and_leave_including_compression(self):
        self.view(chat='previous')
        self.assertEqual(self.d.deliver(self.q), 0)
        self.tick(35)
        self.view('phone-old', ttl=120)
        self.tick(80)
        self.view('phone-old', ttl=120)
        self.tick(80)
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.d.retries), 1)
        push.clear_viewing(self.root, 'phone-old')
        self.assertEqual(self.tick(5), 2)
        self.assertFalse(self.d.retries)

    def test_wildcard_or_other_profile_does_not_show_a_question(self):
        self.view(chat='*', profile='*')
        self.view('phone-old', profile='other')
        self.assertEqual(self.d.deliver(self.q), 2)
        self.assertEqual(self.d.deliver(push.Push('turnDone', profile='bot', session='chat', text='Which?')), 0)
        self.assertFalse(self.d.retries)

    def test_only_initial_untargeted_replies_and_open_questions_consult_viewing(self):
        with patch.object(self.d, 'being_read', return_value=False) as read:
            for kind in ('task', 'tasks.changed', 'approval', 'device', 'input'):
                self.d.deliver(push.Push(kind, session='chat', profile='bot'))
            self.d.deliver(replace(self.q, settled=True))
            reply = push.Push('turnDone', session='chat', profile='bot')
            self.d.deliver(reply, only='phone-old')
            self.d.deliver(replace(reply, to='phone-old'))
            read.assert_not_called()
            self.d.deliver(reply)
            self.d.deliver(replace(reply, kind='turnError'))
            self.d.deliver(self.q)
            self.d.deliver(self.q, attempt=1, only='phone-old')
            self.assertEqual([call.args[0].kind for call in read.call_args_list], ['turnDone', 'turnError', 'input', 'input'])

    def test_answer_before_worker_even_if_withdrawal_is_still_queued(self):
        queued = replace(self.q)  # per-device copies must share the cancellation
        update = self.close()
        self.assertEqual(self.d.deliver(queued), 0)
        self.assertEqual(self.d.deliver(update), 2)
        self.assertTrue(all(settled for _, settled in self.sent))
        self.assertIsNone(self.close())

    def test_resolution_during_fanout_stops_the_next_device(self):
        def send(device, item):
            self.sent.append(device.device_id)
            self.close()
        self.sender.send = send
        self.assertEqual(self.d.deliver(self.q), 1)
        self.assertEqual(len(self.sent), 1)

    def test_deferred_request_cannot_beat_its_queued_settle(self):
        self.view()
        self.d.deliver(self.q)
        update = self.close()
        self.assertEqual(self.tick(60), 0)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.d.deliver(update), 2)
        self.assertFalse(self.d.retries)

    def test_same_id_other_profile_settle_does_not_drop_the_deferred_question(self):
        self.view()
        self.d.deliver(self.q)
        self.d.deliver(push.Push('input', settled=True, profile='other', session='chat', request='r1'))
        self.assertEqual(self.tick(60), 2)

    def test_retry_stays_device_specific_and_keeps_attempt(self):
        def send(device, item):
            if device.device_id == 'phone-old':
                raise push.DeliveryError('503', 'temporary', transient=True)
            self.sent.append((device.device_id, item.settled))
        with patch.object(self.sender, 'send', send):
            self.assertEqual(self.d.deliver(self.q), 1)
        self.view()
        self.assertEqual(self.tick(5), 0)
        self.assertEqual(len(self.d.retries), 1)
        self.assertEqual(self.d.retries[0][3:5], (1, 'phone-old'))
        self.assertEqual(self.tick(45), 1)
        self.assertEqual(self.sent, [('desktop-1', False), ('phone-old', False)])

    def test_evicted_request_cannot_fire_after_its_resolution_was_forgotten(self):
        self.view()
        self.d.deliver(self.q)
        push.remember_input(self.active, push.Push('input', request='r2'), limit=1)
        self.assertIsNone(self.close())
        self.assertEqual(self.tick(60), 0)
        self.assertFalse(self.d.retries)

    def test_resolve_before_slow_request_hook_finishes(self):
        active = {}
        self.assertIsNone(push.settled_input({'kind': 'clarify', 'request_id': 'r1'}, active))
        push.remember_input(active, replace(self.q))
        self.assertIsNone(push.settled_input({'kind': 'clarify', 'request_id': 'r1'}, active))

    def test_duplicate_request_before_and_after_settlement(self):
        self.assertFalse(push.remember_input(self.active, replace(self.q)))
        self.assertIs(self.active['r1'], self.q)
        self.close()
        self.assertFalse(push.remember_input(self.active, replace(self.q)))
        self.assertIsNone(self.close())


class AttachedViewer(unittest.TestCase):
    def test_cli_hook_alerts_once_without_forwarding_or_promoting_unknown_policy(self):
        spec = importlib.util.spec_from_file_location('test_attached_plugin', HERE / '__init__.py')
        addon = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(addon)
        sent = []
        addon._dispatcher_for = lambda: SimpleNamespace(submit=lambda item: item and sent.append(item))
        addon._profile = lambda: 'bot'
        addon._sender = lambda profile: 'Bot'
        logins = addon.gateway_logins
        payload = dict(kind='clarify', request_id='q1', session_key='agent:bot:local:dm:chat',
                       platform='cli', session_id='chat')
        with patch.object(addon.push, 'data_dir', return_value=HERE), \
                patch.object(logins, '_viewer_can', return_value=True) as viewer, \
                patch.object(logins, 'bridge_kinds', return_value=frozenset({'clarify'})):
            for serving in (False, True):
                addon._serves_app_sessions = lambda: serving
                addon.on_human_input_request(**payload)
            self.assertFalse(logins.would_forward_clarify(HERE, payload['session_key']))
            addon.on_human_input_resolved(**payload)
            addon.on_human_input_request(**payload)
            viewer.return_value = None  # room, forwarded peer or unreadable viewer state
            addon.on_human_input_request(**{**payload, 'request_id': 'q2'})
            self.assertEqual([(i.request, i.settled) for i in sent], [('q1', False), ('q1', True)])
