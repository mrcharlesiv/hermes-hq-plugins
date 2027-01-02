"""Dashboard credentials and a temporary core store, without a network listener."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_watch_api import ALICE, BOB, PREFIX, Authority, _client, watch
from persistence.conversation.messages import NewMessage


@pytest.fixture
def chat(tmp_path, monkeypatch, watch):
    import hermes_constants
    from hermes_cli import web_server_sessions
    from persistence_assembly import open_persistence, profile_scope
    from persistence.conversation.sessions import NewSession
    monkeypatch.setattr(hermes_constants, '_PINNED_PROCESS_HERMES_HOME', None, raising=False)
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(web_server_sessions, '_session_db_path_for_profile', lambda profile: tmp_path / 'state.db')
    store = open_persistence(profile_scope(home=tmp_path), eager=True)
    auth = Authority(str(tmp_path.resolve()))
    auth.persistence = store
    auth.add('s1')
    client, _ = _client(watch, monkeypatch, auth)
    url = PREFIX + '/sessions/s1/history'

    def get(**params):
        return client.get(url, params={'bot': 'default', **params}, headers=ALICE)

    def add(role, content, **fields):
        return store.messages.append('s1', NewMessage(role, content, **fields))

    try:
        store.sessions.create(NewSession('s1', 'local', profile_name='default', user_id='alice'))
        with client:
            yield SimpleNamespace(get=get, add=add, store=store, auth=auth, url=url, client=client)
    finally:
        store.close()


def test_owned_snapshot(chat, watch, monkeypatch):
    chat.add('user', 'Where?', api_content='PRIVATE')
    chat.add('tool', 'PRIVATE')
    chat.add('assistant', 'Here.', reasoning='PRIVATE')
    result = chat.get()
    assert result.status_code == 200, result.text
    assert 'PRIVATE' not in result.text
    assert [r['text'] for r in result.json()['items']] == ['Where?', 'Here.']
    assert chat.get(after=result.json()['revision']).json() == {'ok': True, 'changed': False}
    for status, headers in [(401, {}), (403, BOB)]:
        denied = chat.client.get(chat.url + '?bot=default', headers=headers)
        assert denied.status_code == status and not denied.json()['ok']
    assert chat.get(bot='other').status_code == 403
    def deny(bot):
        raise watch.WatchError('plugin_consent_withheld', 403)
    monkeypatch.setattr(watch, '_require_plugin_consent', deny)
    assert chat.get().status_code == 403


VECTORS = json.loads(Path(__file__).with_name('watch-history-vectors.json').read_text())


def test_provenance_after_storage_and_core_display(chat):
    expected = {}
    for case in VECTORS:
        row = dict(case['row'])
        row.pop('id')
        if 'display_content' in row:  # derived core value, never a stored column
            continue
        ident = chat.add(**row)
        # The direct Swift projection keeps a quoted system line. REST first assigns
        # hidden to the reserved [System: namespace. Never undo that stronger gate.
        if case['text'] is not None and case['name'] != 'system quotation is not a switch':
            expected[ident] = case['text']
    query, actual = {}, {}
    for _ in range(3):
        p = chat.get(**query).json()
        for item in p['items']:
            assert item['row'] not in actual
            actual[item['row']] = item['text']
        if not p['before']:
            break
        query = {'before': p['before']}
    assert actual == expected


@pytest.mark.parametrize('case', VECTORS, ids=lambda case: case['name'])
def test_shared_vectors(case):
    from watch_projection import words
    assert words(case['row'])[0] == case['text']
