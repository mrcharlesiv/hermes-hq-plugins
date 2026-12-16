"""Refresh settings, profile upgrades and native-restore fallback (no real browser needed).

Run with the same uv dependencies as test_fleet.py: python -m unittest -q test_refresh_settings.
"""
import asyncio
import json
import os
import types
import unittest
from unittest.mock import patch, AsyncMock

import test_browser as tb
from test_fleet import Base, FakeChromeBase


class SettingsTests(Base):
    def setUp(self):
        super().setUp()
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_defaults(self):
        self.assertEqual(self.fleet.refresh_idle(), 1200)
        self.assertEqual(self.fleet.refresh_age(), 3600)
        self.assertFalse(self.fleet.keep_session_cookies())

    def test_parsing_at_use_time(self):
        for suffix, helper, default, scale in (
                ('REFRESH_IDLE_MINUTES', self.fleet.refresh_idle, 1200, 60),
                ('REFRESH_AGE_HOURS', self.fleet.refresh_age, 3600, 3600)):
            for raw in ('-1', 'NaN', 'garbage', ''):
                with self.subTest(suffix=suffix, raw=raw):
                    os.environ['HERMES_HQ_BROWSER_' + suffix] = raw
                    self.assertEqual(helper(), default)
            for raw in ('0', '0.5', '180', 'inf'):
                os.environ['HERMES_HQ_BROWSER_' + suffix] = raw
                self.assertEqual(helper(), float(raw) * scale)

    def test_alias_and_precedence(self):
        for suffix, helper, scale in (('REFRESH_IDLE_MINUTES', self.fleet.refresh_idle, 60),
                                      ('REFRESH_AGE_HOURS', self.fleet.refresh_age, 3600)):
            os.environ['DISPATCH_BROWSER_' + suffix] = '3'
            self.assertEqual(helper(), 3 * scale)
            os.environ['HERMES_HQ_BROWSER_' + suffix] = ' 2 '
            self.assertEqual(helper(), 2 * scale)

    def test_cookie_boolean_values(self):
        for raw in ('1', 'true', 'yes', 'on', ' TRUE ', 'Yes'):
            os.environ['HERMES_HQ_BROWSER_KEEP_SESSION_COOKIES'] = raw
            self.assertTrue(self.fleet.keep_session_cookies(), raw)
        for raw in ('0', 'false', 'no', 'off', 'invalid', '2'):
            os.environ['HERMES_HQ_BROWSER_KEEP_SESSION_COOKIES'] = raw
            self.assertFalse(self.fleet.keep_session_cookies(), raw)
        os.environ['HERMES_HQ_BROWSER_KEEP_SESSION_COOKIES'] = ''
        os.environ['DISPATCH_BROWSER_KEEP_SESSION_COOKIES'] = '0'
        self.assertFalse(self.fleet.keep_session_cookies())
        os.environ['HERMES_HQ_BROWSER_KEEP_SESSION_COOKIES'] = '1'
        self.assertTrue(self.fleet.keep_session_cookies())

    def test_effective_settings_logged_once_then_on_change(self):
        os.environ['HERMES_HQ_BROWSER_KEEP_SESSION_COOKIES'] = '1'
        supervisor = self.fleet.Supervisor(self.root, self.source)
        with patch.object(self.fleet.log, 'info') as info:
            supervisor.log_settings()
            supervisor.log_settings()
            self.assertEqual(info.call_count, 1)
            os.environ['HERMES_HQ_BROWSER_REFRESH_IDLE_MINUTES'] = '180'
            supervisor.log_settings()
            supervisor.log_settings()
            self.assertEqual(info.call_count, 2)
            args = info.call_args.args
            self.assertIn('refresh after 180 min idle / 1.0 h age; keep session cookies: on', args[0] % args[1:])
            os.environ['HERMES_HQ_BROWSER_KEEP_SESSION_COOKIES'] = '0'
            supervisor.log_settings()
            self.assertEqual(info.call_count, 3)

    def test_stale_uses_both_thresholds_and_zero_keeps_update_refresh(self):
        supervisor = self.fleet.Supervisor(self.root, self.source)
        idle = [1000]
        supervisor.idle_for = lambda _: idle[0]
        with patch('psutil.Process') as process, patch.object(self.fleet, 'installed_version', return_value='1'), \
                patch.object(self.fleet, 'running_version', return_value='1'):
            process.return_value.create_time.return_value = 1000
            os.environ['HERMES_HQ_BROWSER_REFRESH_IDLE_MINUTES'] = '180'
            os.environ['HERMES_HQ_BROWSER_REFRESH_AGE_HOURS'] = '4'
            self.assertFalse(supervisor.stale('bot', 1, 1, 100000))
            idle[0] = 10800
            self.assertFalse(supervisor.stale('bot', 1, 1, 15000))
            self.assertTrue(supervisor.stale('bot', 1, 1, 16000))
            os.environ['HERMES_HQ_BROWSER_REFRESH_IDLE_MINUTES'] = '0'
            self.assertFalse(supervisor.stale('bot', 1, 1, 100000))
            with patch.object(self.fleet, 'installed_version', return_value='2'):
                idle[0] = 0
                self.assertFalse(supervisor.stale('bot', 1, 1, 100000))
                idle[0] = 1200
                self.assertTrue(supervisor.stale('bot', 1, 1, 100000))

    def test_seed_new_existing_and_kill_switch(self):
        os.environ['HERMES_HQ_BROWSER_KEEP_SESSION_COOKIES'] = '1'
        folder = self.root / 'chrome-debug'
        path = folder / 'Default' / 'Preferences'
        self.fleet.seed(folder)
        self.assertEqual(json.loads(path.read_text()), self.fleet.SEEDED_PREFERENCES)
        existing = {'session': {'restore_on_startup': 4, 'startup_urls': ['https://example.test']},
                    'profile': {'custom': True}, 'unrelated': [1, 2]}
        path.write_text(json.dumps(existing))
        self.fleet.seed(folder)
        existing['session']['restore_on_startup'] = 1
        self.assertEqual(json.loads(path.read_text()), existing)
        stamp = path.stat().st_mtime_ns
        self.fleet.seed(folder)
        self.assertEqual(path.stat().st_mtime_ns, stamp)
        os.environ['HERMES_HQ_BROWSER_KEEP_SESSION_COOKIES'] = '0'
        self.fleet.seed(folder)
        existing['session']['restore_on_startup'] = 5
        self.assertEqual(json.loads(path.read_text()), existing)
        self.assertEqual(self.fleet.SEEDED_PREFERENCES['session']['restore_on_startup'], 1)
        other = self.root / 'new-off'
        self.fleet.seed(other)
        self.assertEqual(json.loads((other / 'Default' / 'Preferences').read_text())['session']['restore_on_startup'], 5)

    def test_invalid_preferences_not_destroyed(self):
        path = self.root / 'chrome-debug' / 'Default' / 'Preferences'
        path.parent.mkdir(parents=True)
        for raw in ('{bad', '[]'):
            path.write_text(raw)
            with self.assertRaises(ValueError):
                self.fleet.seed(path.parent.parent)
            self.assertEqual(path.read_text(), raw)

    def test_launch_flags_do_not_override_restore(self):
        args = self.fleet.launch_arguments('/fake/chrome', self.root, 12345)  # default: off, Chrome starts as before
        self.assertNotIn('--restore-last-session', args)
        self.assertIn('about:blank', args)
        os.environ['HERMES_HQ_BROWSER_KEEP_SESSION_COOKIES'] = '1'
        for window in ('hidden', 'normal'):
            args = self.fleet.launch_arguments('/fake/chrome', self.root, 12345, window)
            self.assertIn('--restore-last-session', args)
            self.assertFalse(any(not a.startswith('--') for a in args), args)
            self.assertNotIn('--no-startup-window', args)
            self.assertNotIn('--incognito', args)
            self.assertEqual('--headless=new' in args, window == 'hidden')
        os.environ['HERMES_HQ_BROWSER_KEEP_SESSION_COOKIES'] = '0'
        args = self.fleet.launch_arguments('/fake/chrome', self.root, 12345)
        self.assertNotIn('--restore-last-session', args)
        self.assertIn('about:blank', args)


class WiringTests(FakeChromeBase):
    def test_locked_refresh_recheck_uses_configured_idle_in_both_modes(self):
        for demand in (False, True):
            with self.subTest(on_demand=demand), patch.dict(os.environ, {
                    'HERMES_HQ_BROWSER_ON_DEMAND': '1' if demand else '0',
                    'HERMES_HQ_BROWSER_IDLE_MINUTES': '0',
                    'HERMES_HQ_BROWSER_REFRESH_IDLE_MINUTES': '1'}):
                self.supervisor.pass_once()
                if demand:
                    self.wake()
                self.fleet.update_state(self.root, 'jim', {'launched_at': 1})
                self.supervisor.idle_for = lambda _: 61
                with patch.object(self.supervisor, 'stale', return_value=True):
                    self.assertEqual(self.status(), 'sleeping' if demand else 'starting')

    def test_locked_recheck_respects_a_longer_quiet_time(self):
        self.supervisor.pass_once()
        self.fleet.update_state(self.root, 'jim', {'launched_at': 1})
        self.supervisor.idle_for = lambda _: 1300
        with patch.dict(os.environ, {'HERMES_HQ_BROWSER_REFRESH_IDLE_MINUTES': '180'}), \
                patch.object(self.supervisor, 'stale', return_value=True):
            before = len(self.launches)
            self.assertEqual(self.status(), 'ready')
            self.assertEqual(len(self.launches), before)


class RestoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tabs = tb.load('tabs')
        self.tracker = self.tabs.Tracker(None)
        self.key = 'http://127.0.0.1:12345'
        self.tracker.browser[self.key] = 'old'
        self.tracker.pages[self.key] = {'old-tab': 'https://example.test'}
        self.blank = [{'id': 'blank', 'type': 'page', 'url': 'about:blank'}]

    async def test_native_restored_pages_never_reopen(self):
        pages = [{'id': 'native', 'type': 'page', 'url': 'https://example.test'}]
        with patch.object(self.tabs, '_get') as get:
            self.assertEqual(await self.tracker._restoring(self.key, 'new', pages), (pages, []))
            get.assert_not_called()

    async def test_delayed_native_restore_suppresses_fallback(self):
        pages = [{'id': 'native', 'type': 'page', 'url': 'https://example.test'}]
        def get(url):
            return pages if url.endswith('/list') else {'webSocketDebuggerUrl': 'ws://localhost/devtools/browser/new'}
        with patch.object(self.tabs, '_get', side_effect=get), patch.object(self.tabs.asyncio, 'sleep', new=AsyncMock()):
            self.assertEqual(await self.tracker._restoring(self.key, 'new', self.blank), (pages, []))

    async def test_still_blank_falls_back_after_grace(self):
        def get(url):
            return self.blank if url.endswith('/list') else {'webSocketDebuggerUrl': 'ws://localhost/devtools/browser/new'}
        with patch.object(self.tabs, '_get', side_effect=get), patch.object(self.tabs, 'RESTORE_GRACE', .001):
            self.assertEqual(await self.tracker._restoring(self.key, 'new', self.blank),
                             (self.blank, ['https://example.test']))

    async def test_no_previous_tabs_does_not_wait_or_open_anything(self):
        self.tracker.pages[self.key] = {}
        with patch.object(self.tabs, '_get') as get:
            self.assertEqual(await self.tracker._restoring(self.key, 'new', self.blank), (self.blank, []))
            get.assert_not_called()

    async def test_last_moment_native_restore_does_not_create_duplicates(self):
        calls = []
        class Cdp:
            def __init__(self):
                self.listeners = []
                self.closed = asyncio.Event()
                self.closed.set()
            async def connect(self, endpoint):
                return self
            async def call(self, method, params):
                calls.append(method)
                if method == 'Target.getTargets':
                    return {'targetInfos': [{'type': 'page', 'url': 'https://example.test'}]}
                return {}
            async def close(self):
                pass
        self.tracker.cdp_module = types.SimpleNamespace(Cdp=Cdp, CdpError=RuntimeError)
        def get(url):
            return self.blank if url.endswith('/list') else {'webSocketDebuggerUrl': 'ws://localhost/devtools/browser/new'}
        with patch.object(self.tabs, '_get', side_effect=get), patch.object(self.tabs, 'RESTORE_GRACE', 0):
            await self.tracker._session(self.key)
        self.assertIn('Target.getTargets', calls)
        self.assertNotIn('Target.createTarget', calls)


if __name__ == '__main__':
    unittest.main()
