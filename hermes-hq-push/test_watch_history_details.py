"""Tap card fixtures. All reads pass through the signed-in route and a real disposable store."""
import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from test_watch_history import ALICE, BOB, PREFIX, chat, watch
from test_watch_history_pages import call, page


CASES = json.loads(Path(__file__).with_name('watch-detail-vectors.json').read_text())


def add(chat, name, args):
    chat.add('assistant', '', tool_calls=(call(name, args),))
    return page(chat)['items'][-1]


def open_card(chat, item):
    data = page(chat, card=item['detail'])
    assert set(data) - {'redacted'} == {'ok', 'id', 'revision', 'kind', 'card', 'truncated'} and data['ok']
    assert data.get('redacted') == item.get('redacted')
    assert all(data[k] == item[k] for k in ('id', 'revision', 'kind'))
    assert 'PRIVATE' not in str(data)
    return data


@pytest.mark.parametrize('name,args,expected', CASES, ids=[v[0] for v in CASES])
def test_shared_details(chat, name, args, expected):
    item = add(chat, name, args)
    assert 'PRIVATE' not in str(item) and 'body' not in item and 'note' not in item
    assert 'Lunch' not in str(item) and 'noon' not in str(item)
    leads = {'order_card': 'Trail · 90 USD', 'draft_message': 'Ivy', 'notify_message': 'Slack · Otto',
             'tasks_offer': 'Trip', 'goals_offer': 'Hike', 'proactive_task_deck': 'This morning'}
    assert item.get('lead') == leads.get(item['kind'])
    if name == 'show_products':
        assert item['count'] == 4 and len(item['entries']) == 3 and 'image' not in str(item)
    data = open_card(chat, item)
    assert not data['truncated'] and data['card'] == expected


def test_all_alert_aliases_and_nested_calls(chat):
    names = ('notify_message slack_notification notification_card alert_card notify_alert show_notification '
             'email_notification calendar_alert event_notification github_notification incident_alert').split()
    args = dict(platform='Mail', sender='Ivy', channel='Trip', time='Now', preview='Ready', commentary='Go')
    chat.add('assistant', '', tool_calls=(call('tool_call', {'calls': [dict(name=n, arguments=args) for n in names]}),))
    items = page(chat)['items']
    assert len(items) == len(names) == len(set(i['detail'] for i in items))
    for item in items:
        assert item['lead'] == 'Mail · Ivy' and item['kind'] == 'notify_message' and 'Ready' not in str(item)
        assert open_card(chat, item)['card'] == {'app': 'Mail', 'from': 'Ivy', 'where': 'Trip',
                                                 'when': 'Now', 'body': 'Ready', 'note': 'Go'}


def test_one_active_row_survives_new_turns_rotation_and_not_compaction(chat, monkeypatch):
    item = add(chat, 'draft_message', {'app': 'Mail', 'body': 'Still here'})
    text = '🌸' * 1700
    chat.add('assistant', text)
    more = page(chat)['items'][-1]['more']
    chat.store.messages.append_batch('s1', [NewMessage('user', 'New') for _ in range(1000)])
    read = type(chat.store.messages).read_display_message
    reads = []
    def spy(self, *args, **kwargs):
        reads.append(threading.current_thread().name)
        return read(self, *args, **kwargs)
    monkeypatch.setattr(type(chat.store.messages), 'read_display_message', spy)
    assert open_card(chat, item)['card']['body'] == 'Still here'
    assert page(chat, more=more)['text'] == text[1600:]
    assert len(reads) == 2 and all('transcript' in t.lower() for t in reads)
    chat.store.sessions.end('s1', 'compression')
    chat.store.sessions.create(NewSession('child', 'local', parent_session_id='s1', user_id='alice', profile_name='default'))
    chat.store.messages.append('child', NewMessage('assistant', 'Continued'))
    assert open_card(chat, item)['card']['body'] == 'Still here'
    assert page(chat, more=more)['text'] == text[1600:]
    fresh = NewMessage('assistant', '', tool_calls=(call('draft_message', {'body': 'Fresh'}),))
    chat.store.messages.append('child', fresh)
    prior = page(chat)['items'][-1]
    chat.store.messages.compact('child', [fresh])
    assert chat.get(card=prior['detail']).status_code == 409
    assert open_card(chat, page(chat)['items'][-1])['card']['body'] == 'Fresh'


def test_append_during_detail_read(chat, monkeypatch):
    item = add(chat, 'draft_message', {'app': 'Mail', 'body': 'Opening'})
    cls = type(chat.store.messages)
    read = cls.read_display_message
    writes = []
    def race(self, *args, **kwargs):
        value = read(self, *args, **kwargs)
        # Commit through the separate authority handle while the reader still
        # holds its snapshot. A newer unrelated row cannot spoil a tap.
        if not writes:
            writes.append(chat.add('assistant', 'A new reply'))
        return value
    monkeypatch.setattr(cls, 'read_display_message', race)
    assert open_card(chat, item)['card']['body'] == 'Opening'
    assert writes == [page(chat)['items'][-1]['row']]


def test_never_serve_a_torn_read(chat, monkeypatch):
    item = add(chat, 'draft_message', {'app': 'Mail', 'body': 'Opening'})
    cls = type(chat.store.messages)
    read = cls.read_display_message
    writes = []
    def race(self, *args, **kwargs):
        value = read(self, *args, **kwargs)
        writes.append(chat.add('assistant', 'A new reply'))
        return value
    monkeypatch.setattr(cls, 'read_display_message', race)
    r = chat.get(card=item['detail'])
    assert (r.status_code, r.json()) == (503, {'ok': False, 'error': 'storage_unavailable'})
    assert len(writes) == 3


def test_changed_detail_below_preview_and_deletion(chat):
    products = [dict(title=f'Option {i}') for i in range(6)]
    original = add(chat, 'show_products', {'products': products})
    rev = page(chat)['revision']
    products[-1]['title'] = 'Replacement'
    # The fixture has no public edit-tool-call API. Exercise an in-place edit in its disposable DB.
    with closing(sqlite3.connect(chat.store.scope.profile_dir / 'state.db')) as db, db:
        data = json.dumps([call('show_products', {'products': products})])
        assert db.execute('UPDATE messages SET tool_calls=? WHERE id=?', (data, original['row'])).rowcount == 1
    updated = page(chat, after=rev)['items'][0]
    assert original['id'] == updated['id'] and original['entries'] == updated['entries']
    assert original['revision'] != updated['revision'] and updated['detail'] != original['detail']
    assert open_card(chat, updated)['card']['entries'][-1]['title'] == 'Replacement'
    assert chat.store.messages.deactivate_message('s1', original['row'])
    for item in (original, updated):
        r = chat.get(card=item['detail'])
        assert (r.status_code, r.json()) == (409, {'ok': False, 'error': 'stale'})


def test_stale_before_deletion_and_edited_long_text(chat):
    item = add(chat, 'draft_message', {'to': 'Ivy', 'body': 'First'})
    ident = chat.add('user', 'A' * 1700)
    more = page(chat)['items'][-1]['more']
    assert chat.store.messages.set_user_message_content('s1', ident, 'A' * 1699 + 'B')
    assert chat.get(more=more).status_code == 409
    with closing(sqlite3.connect(chat.store.scope.profile_dir / 'state.db')) as db, db:
        data = json.dumps([call('draft_message', {'to': 'Ivy', 'body': 'Second'})])
        db.execute('UPDATE messages SET tool_calls=? WHERE id=?', (data, item['row']))
    r = chat.get(card=item['detail'])
    assert (r.status_code, r.json()) == (409, {'ok': False, 'error': 'stale'})
    assert open_card(chat, page(chat)['items'][0])['card']['body'] == 'Second'


def test_card_policy_and_foreign_session(chat, watch, monkeypatch):
    item = add(chat, 'notify_message', {'body': 'First'})
    params = dict(bot='default', card=item['detail'])
    for headers, code in (({}, 401), (BOB, 403)):
        r = chat.client.get(chat.url, params=params, headers=headers)
        assert r.status_code == code and 'First' not in r.text
    chat.auth.add('another', owner='alice')
    chat.store.sessions.create(NewSession('another', 'local', user_id='alice', profile_name='default'))
    denied = chat.client.get(PREFIX + '/sessions/another/history', params=params, headers=ALICE)
    assert denied.status_code == 409 and 'First' not in denied.text
    for other in ('before', 'after', 'more'):
        assert chat.get(**params, **{other: 'wrong'}).status_code == 400
    real = watch._history.response
    def lose_owner(*args):
        result = real(*args)
        chat.auth.sessions['s1'].source.user_id = 'bob'
        return result
    monkeypatch.setattr(watch._history, 'response', lose_owner)
    denied = chat.get(**params)
    assert denied.status_code == 403 and 'First' not in denied.text


def test_consent_rechecked_after_card_read(chat, watch, monkeypatch):
    item = add(chat, 'notify_message', {'body': 'First'})
    real = watch._history.response
    def lose_consent(*args):
        result = real(*args)
        def deny(bot):
            raise watch.WatchError('plugin_consent_withheld', 403)
        monkeypatch.setattr(watch, '_require_plugin_consent', deny)
        return result
    monkeypatch.setattr(watch._history, 'response', lose_consent)
    denied = chat.get(card=item['detail'])
    assert denied.status_code == 403 and denied.json()['error'] == 'plugin_consent_withheld' and 'First' not in denied.text


def test_not_found_and_no_private_details(chat):
    for name in ('browser_vault', 'payment_card', 'password', 'otp', 'clarify', 'future_tool'):
        item = add(chat, name, {'body': 'PRIVATE', 'text': 'PRIVATE', 'question': 'Password?'})
        assert 'detail' not in item and 'PRIVATE' not in str(item)
        r = chat.get(card=item['id'])
        assert (r.status_code, r.json()) == (404, {'ok': False, 'error': 'not_found'})
        assert chat.get(card=f"{item['row']}.{item['revision']}").status_code == 404
    assert add(chat, 'draft_message', {'input_type': 'password', 'body': 'PRIVATE'})['kind'] == 'private'


@pytest.mark.parametrize('bad,safe', [('Password: PRIVATE', 'Password: •••'), ('Use kod: 1234', 'Use kod: •••'),
        ('Your PIN: 4431', 'Your PIN: •••'), ('OTP 123 456', 'OTP •••'), ('Płatność jutro', 'Płatność jutro'),
        ('4111 1111 1111 1111', '•••'), ('4111‑1111‑1111‑1111', '•••'), ('123456', '123456'),
        ('Visa ending 4242', 'Visa ending 4242'), ('Bearer PRIVATE', 'Bearer •••'), ('One-time 5E8J', 'One-time •••'),
        ('x' * 8200 + ' token: PRIVATE', 'x' * 8200 + ' token: •••'), ('Pa\u200bssword: PRIVATE', 'Pa\u200bssword: •••')])
def test_secret_value_removed_not_the_field(chat, bad, safe):
    alert = add(chat, 'notify_message', {'from': bad, 'app': 'Mail', 'body': bad, 'note': 'Safe', 'preview': 'PRIVATE'})
    assert alert['lead'] == ('Mail · ' + safe)[:80]
    assert alert.get('redacted', False) == (bad != safe)
    assert open_card(chat, alert)['card'] == {'app': 'Mail', 'note': 'Safe', 'from': safe[:100], 'body': safe[:4000]}
    draft = add(chat, 'draft_message', {'to': 'Ivy', 'subject': bad, 'body': bad})
    assert draft['lead'] == 'Ivy' and open_card(chat, draft)['card'] == {'recipient': 'Ivy', 'subject': safe[:240], 'body': safe[:8000]}


def test_images_only_https_without_identity(chat):
    bad = ['http://example.com/a', 'file:///a', 'data:image/png;base64,abc', '//example.com/a',
           'https://name:word@example.com/a', 'https://@example.com', 'https://me%40example.com',
           'https://example.com\\@other.example.com', 'https://[bad', 'https:///bad', 'https://example.com/\nabc',
           'https://example.com/' + 'a' * 1024]
    for kind in ('products', 'hotels'):
        rows = [dict(title='Lamp', image=u) for u in bad] + [dict(title='Trail', images=['https://example.com/good'])]
        entries = open_card(chat, add(chat, 'show_' + kind, {kind: rows}))['card']['entries']
        assert [x.get('image') for x in entries] == [None] * len(bad) + ['https://example.com/good']


def test_field_counts_unicode_and_malformed_calls(chat):
    words = '🌄e\u0301' * 3000
    for name, body_cap in [('draft_message', 8000), ('notify_message', 4000)]:
        item = add(chat, name, {'from': words, 'to': words, 'body': words, 'note': words})
        detail = open_card(chat, item)
        assert item['lead'] == words[:80] and detail['card']['body'] == words[:body_cap] and detail['truncated']
        if name == 'notify_message':
            assert detail['card']['note'] == words[:1000]
    for kind, key, cap in [('show_products', 'products', 24), ('show_hotels', 'hotels', 24), ('show_flights', 'flights', 24),
                            ('tasks_offer', 'tasks', 50), ('proactive_task_deck', 'tasks', 50), ('goals_offer', 'milestones', 50),
                            ('order_card', 'items', 24)]:
        row = dict(title='🌄' * 201, done=True, origin='WAW', destination='LHR', price=True, qty=2)
        item = add(chat, kind, {key: [row] * 51})
        d = open_card(chat, item)
        assert d['truncated'] and item['count'] == 51
        entries = d['card'].get('entries', d['card'].get('items'))
        assert len(entries) == cap and 'price' not in entries[0]
        if cap == 50:
            assert entries[0] == {'title': '🌄' * 200, 'done': True}
    for bad in ('{"body":"PRIVATE","body":"other"}', '[' * 6000, 'PRIVATE' * 100000,
                {'body': ['PRIVATE'], 'to': {'text': 'PRIVATE'}}, {'body': 'PRIVATE', 'internal': True}):
        assert 'detail' not in add(chat, 'draft_message', bad)


def test_explicit_display_only_and_captions(chat):
    chat.add('assistant', 'PRIVATE', display_kind='plugin_card', display_metadata={'display_text': 'Cloudy', 'payload': 'PRIVATE'})
    item = page(chat)['items'][-1]
    assert open_card(chat, item)['card'] == {'text': 'Cloudy'}
    chat.add('assistant', 'PRIVATE', display_kind='failed_turn', display_metadata={'error': 'PRIVATE'})
    chat.add('assistant', 'Operation interrupted: waiting for model response (4.7s elapsed).')
    chat.add('user', 'Operation interrupted: literal')
    items = page(chat)['items']
    assert 'PRIVATE' not in str(items)
    assert [i['text'] for i in items[1:]] == ['Your request was not processed.', 'Stopped', 'Operation interrupted: literal']
    chat.add('user', 'PRIVATE', display_kind='plugin_card', display_metadata={
        'presentation': 'notice', 'display_text': 'Rain', 'plugin_card': {'card_id': 'example', 'plugin_id': 'weather'}},
        tool_calls=(call('draft_message', {'body': 'PRIVATE'}),))
    items = page(chat)['items']
    assert len(items) == 5 and open_card(chat, items[-1])['card'] == {'text': 'Rain'}


def test_summary_from_declared_display_only(chat):
    raw = call('new_map', {'title': 'PRIVATE', 'text': 'PRIVATE'})
    raw['display'] = {'title': 'Trail', 'text': 'Turn right', 'action': 'PRIVATE'}
    chat.add('assistant', '', tool_calls=(raw,))
    item = page(chat)['items'][0]
    assert open_card(chat, item)['card'] == {'title': 'Trail', 'text': 'Turn right'}
    item = add(chat, 'show_map', {'display': {'hidden': True, 'text': 'PRIVATE'}})
    assert 'detail' not in item and item['name'] == 'Show map'
    item = add(chat, 'notify_message', {'app': 'Mail', 'body': 'See https://example.com/trip for the map.'})
    assert open_card(chat, item)['card']['body'] == 'See https://example.com/trip for the map.'
    item = add(chat, 'incident_alert', {'author': 'Ivy', 'summary': 'Look into this', 'quote': 'New crash'})
    assert item['lead'] == 'Incident · Ivy' and open_card(chat, item)['card']['note'] == 'Look into this'


def test_id_only_references_are_not_display_fields(chat):
    item = add(chat, 'tasks_offer', {'list': 'Work', 'move': ['PRIVATE1', 'PRIVATE2']})
    assert item['count'] == 2 and item['truncated']
    detail = open_card(chat, item)
    assert detail['truncated'] and detail['card'] == {'title': 'Work', 'items': []}
    item = add(chat, 'goals_offer', {'kind': 'plan', 'goal': 'PRIVATE', 'name': 'Hike', 'tasks': [{'title': 'Pack'}]})
    assert open_card(chat, item)['card'] == {'title': 'Hike', 'items': [{'title': 'Pack'}]}
    item = add(chat, 'tasks_update', {'id': 'PRIVATE', 'status': 'needs_you', 'status_note': 'Choose a route'})
    assert open_card(chat, item)['card']['items'] == [{'title': 'Choose a route'}]
    for kind in ('tasks_offer', 'goals_offer', 'proactive_task_deck'):
        item = add(chat, kind, {'id': 'PRIVATE'})
        assert 'detail' not in item and 'PRIVATE' not in str(item)


def test_explicit_private_request_and_bad_urls_in_words(chat):
    for body in ('See https://name:word@example.com', 'https://example.com/?%74oken=PRIVATE',
                 'https://example.com/?access_token=PRIVATE', 'http://example.com/?key=PRIVATE',
                 'OTP: 82291', 'code 123456'):
        item = add(chat, 'draft_message', {'to': 'Ivy', 'body': body})
        assert item['redacted'] and '•••' in open_card(chat, item)['card']['body']
    item = add(chat, 'show_products', {'products': [{'title': 'Example', 'store': 'password: PRIVATE', 'price': 9}]})
    assert item['entries'] == [{'title': 'Example', 'store': 'password: •••', 'price': 9}]
    assert open_card(chat, item)['card']['entries'] == item['entries']
    item = add(chat, 'show_hotels', {'hotels': [{'name': 'Park Inn', 'hidden': True}, {'name': 'Trail'}]})
    assert item['entries'] == [{'name': 'Trail'}]
    assert open_card(chat, item)['card']['entries'] == item['entries']
