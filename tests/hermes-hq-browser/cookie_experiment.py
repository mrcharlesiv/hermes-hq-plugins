"""Manual real-Chrome probe, using only throwaway profiles and a loopback HTTP server.

uv run --no-project --with websockets --with psutil python tests/hermes-hq-browser/cookie_experiment.py

If macOS refuses Keychain access over SSH, rerun with --mock-keychain to isolate session-restore semantics.
That TEST-ONLY switch must never be added to production Chrome flags.
"""
import argparse
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import urllib.request

import websockets


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def get(port, endpoint):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f'http://127.0.0.1:{port}/json/{endpoint}', timeout=2) as response:
        return json.load(response)


async def call(port, method, params=None, page=False):
    # /json/list can start with an extension background page. Never use list[0].
    target = next(t for t in get(port, 'list') if t.get('type') == 'page') if page else get(port, 'version')
    async with websockets.connect(target['webSocketDebuggerUrl'], proxy=None) as ws:
        await ws.send(json.dumps({'id': 1, 'method': method, 'params': params or {}}))
        while True:
            reply = json.loads(await ws.recv())
            if reply.get('id') == 1:
                if 'error' in reply:
                    raise RuntimeError(reply)
                return reply.get('result', {})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mock-keychain', action='store_true')
    args = parser.parse_args()
    spec = importlib.util.spec_from_file_location('cookie_probe_fleet', Path(__file__).resolve().parents[2] / 'hermes-hq-browser/fleet.py')
    fleet = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fleet)
    binary = fleet.chrome_binary()
    if not binary:
        raise SystemExit('No Chrome or Chromium available')
    base = Path('/private/tmp/q-cookie-test')
    base.mkdir()  # refuse to overwrite any existing folder
    server = None
    children = []
    results = []
    try:
        (base / 'index.html').write_text('<!doctype html><title>Session cookie test</title>Generic local test')
        http_port = free_port()
        server = subprocess.Popen([sys.executable, '-m', 'http.server', str(http_port), '--bind', '127.0.0.1',
                                   '--directory', str(base)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        url = f'http://127.0.0.1:{http_port}/index.html'
        for mode in ('off', 'preference-only', 'on'):
            os.environ['HERMES_HQ_BROWSER_KEEP_SESSION_COOKIES'] = '0' if mode == 'off' else '1'
            folder = base / mode / 'chrome-debug'
            fleet.seed(folder)
            port = free_port()
            flags = fleet.launch_arguments(binary, folder, port)
            if mode == 'preference-only':
                flags.remove('--restore-last-session')
            if args.mock_keychain:
                flags.append('--use-mock-keychain')
            def launch():
                with open(base / f'{mode}.log', 'ab') as errors:
                    child = subprocess.Popen([binary, *flags], stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=errors)
                children.append((child, folder, port))
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    try:
                        if any(t.get('type') == 'page' for t in get(port, 'list')):
                            time.sleep(2)
                            return child
                    except Exception:
                        pass
                    time.sleep(.1)
                raise RuntimeError('Chrome startup timed out')
            child = launch()
            asyncio.run(call(port, 'Page.navigate', {'url': url}, page=True))
            time.sleep(1)
            for name, extra in (('session_probe', {}), ('persistent_control', {'expires': time.time() + 3600})):
                result = asyncio.run(call(port, 'Network.setCookie', {'name': name, 'value': 'generic-test', 'url': url, **extra}, page=True))
                assert result.get('success'), result
            before = asyncio.run(call(port, 'Network.getAllCookies', page=True))['cookies']
            assert {c['name'] for c in before} == {'session_probe', 'persistent_control'}, before
            assert next(c for c in before if c['name'] == 'session_probe')['session']
            fleet.end_politely(port, child.pid, str(folder))
            child.wait(timeout=10)
            child = launch()
            time.sleep(2)
            after = asyncio.run(call(port, 'Network.getAllCookies', page=True))['cookies']
            pages = [t['url'] for t in get(port, 'list') if t.get('type') == 'page']
            errors = (base / f'{mode}.log').read_text(errors='replace')
            results.append({'mode': mode, 'session_before': True,
                            'session_after': any(c['name'] == 'session_probe' for c in after),
                            'persistent_control_after': any(c['name'] == 'persistent_control' for c in after),
                            'restored_local_tabs': pages.count(url), 'pages': pages,
                            'keychain_unavailable': 'Keychain lookup failed' in errors})
            fleet.end_politely(port, child.pid, str(folder))
            child.wait(timeout=10)
        print(json.dumps({'chrome': fleet.installed_version(), 'headless': True,
                          'mock_keychain': args.mock_keychain, 'results': results}, indent=2))
    finally:
        for child, folder, port in children:
            if child.poll() is None:
                fleet.end_politely(port, child.pid, str(folder))
                child.wait(timeout=10)
        if server:
            server.terminate()
            server.wait(timeout=5)
        shutil.rmtree(base)
        print('Throwaway profiles removed:', not base.exists())


if __name__ == '__main__':
    main()
