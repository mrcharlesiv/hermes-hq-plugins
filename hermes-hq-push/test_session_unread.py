"""Fixture-DB tests against Hermes's actual listing implementation.

Run with PYTHONPATH pointing at a read-only Hermes source checkout.
"""
import importlib.util
import sqlite3
from pathlib import Path

import pytest

pytest.importorskip('persistence_assembly', reason='requires a Hermes checkout on PYTHONPATH')

spec = importlib.util.spec_from_file_location('unread_test', Path(__file__).with_name('session_unread.py'))
unread = importlib.util.module_from_spec(spec)
spec.loader.exec_module(unread)


@pytest.fixture
def homes(tmp_path, monkeypatch):
    profiles, assembly, sessions = unread.runtime()
    targets = []
    for name in ('default', 'ivy'):
        home = tmp_path / name
        home.mkdir()
        store = assembly.open_persistence(assembly.profile_scope(home=home))
        store.ready()
        store.close()
        targets.append((name, home))
    monkeypatch.setattr(profiles, '_profile_targets', lambda _: targets)
    unread._cache.clear()
    return dict(targets)


def add(home, sid, *, source='desktop', active=100, read=0, hidden=0, archived=0, pinned=0, parent=None, end=None):
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('INSERT INTO sessions (id,source,started_at,last_read_at,message_count,hidden,archived,pinned,parent_session_id,end_reason) VALUES (?,?,?,?,2,?,?,?,?,?)',
                   (sid, source, active, read, hidden, archived, pinned, parent, end))
    db.close()


def test_old_unread_not_limited_to_recent_page_and_no_writes(homes):
    for i in range(60):
        add(homes['default'], f'recent-{i}', active=1000+i, read=None)
    add(homes['default'], 'old', active=10)
    add(homes['ivy'], 'other', active=20)
    before = {name: (home / 'state.db').read_bytes() for name, home in homes.items()}
    result = unread.unread_sessions()
    assert result['count'] == 2
    assert [r['id'] for r in result['sessions']] == ['other', 'old']
    assert all(r['unread'] for r in result['sessions'])
    assert unread.unread_sessions('default')['count'] == 1
    assert unread.unread_sessions('../nope')['count'] == 0
    assert before == {name: (home / 'state.db').read_bytes() for name, home in homes.items()}


def test_visibility_watermarks_and_pins(homes):
    home = homes['default']
    add(home, 'visible', pinned=1)
    add(home, 'hidden', hidden=1, pinned=1)
    add(home, 'archived', archived=1, pinned=1)
    add(home, 'cron_old', pinned=1)
    add(home, 'cron', source='cron')
    add(home, 'outside', source='telegram')
    add(home, 'child', parent='visible')
    add(home, 'read', read=100)
    add(home, 'never-tracked', read=None)
    assert [r['id'] for r in unread.unread_sessions()['sessions']] == ['visible']
    with sqlite3.connect(home / 'state.db') as db:
        db.execute("UPDATE sessions SET last_read_at=200 WHERE id='visible'")
    assert unread.unread_sessions()['count'] == 0


def test_compression_is_one_conversation(homes):
    home = homes['default']
    add(home, 'root', active=10, end='compression')
    add(home, 'tip', active=20, parent='root')
    result = unread.unread_sessions()
    assert result['count'] == 1
    assert result['sessions'][0]['id'] == 'tip'


def test_capped_page_exact_total_and_read_invalidates_cache(homes):
    home = homes['default']
    for i in range(205):
        add(home, f'chat-{i:03d}', active=100+i)
    first = unread.unread_sessions()
    assert first['count'] == 205 and len(first['sessions']) == 200 and first['has_more']
    last = unread.unread_sessions(offset=200)
    assert len(last['sessions']) == 5 and not last['has_more']
    assert len({r['id'] for r in first['sessions'] + last['sessions']}) == 205
    with sqlite3.connect(home / 'state.db') as db:
        db.execute("DELETE FROM sessions WHERE id='chat-000'")
    assert unread.unread_sessions()['count'] == 204


def test_http_capability_auth_and_page_validation(homes, tmp_path, monkeypatch):
    from fastapi import Depends, FastAPI, Header, HTTPException
    from fastapi.testclient import TestClient
    from test_session_pr_status import _api_module
    api = _api_module(tmp_path, monkeypatch, 'unread_route_test')
    monkeypatch.setattr(api.session_unread, 'runtime', unread.runtime)
    assert api.status()['sessionUnread'] is True

    def auth(authorization: str = Header(default='')):
        if authorization != 'Bearer fixture':
            raise HTTPException(401)
    app = FastAPI()
    app.include_router(api.router, prefix='/api/plugins/hermes-hq-push', dependencies=[Depends(auth)])
    client = TestClient(app)
    path = '/api/plugins/hermes-hq-push/sessions/unread'
    assert client.get(path).status_code == 401
    headers = {'Authorization': 'Bearer fixture'}
    add(homes['default'], 'old')
    response = client.get(path, headers=headers)
    assert response.status_code == 200 and response.json()['count'] == 1
    assert client.get(path + '?limit=201', headers=headers).status_code == 422
    assert client.get(path + '?offset=-1', headers=headers).status_code == 422
    monkeypatch.setattr(api.session_unread, 'supported', lambda: False)
    assert api.status()['sessionUnread'] is False
    assert client.get(path, headers=headers).status_code == 501


def test_unreadable_store_is_not_zero(homes):
    (homes['ivy'] / 'state.db').write_bytes(b'broken fixture database')
    with pytest.raises(Exception):
        unread.unread_sessions()
