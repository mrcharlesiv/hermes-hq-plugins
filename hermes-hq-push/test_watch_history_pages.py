"""Read the real projection through ASGI against a temporary store."""
import json
import threading
import time
from persistence.conversation.messages import NewMessage
from test_watch_history import ALICE, BOB, PREFIX, chat, watch


def call(name, args=None, cid='example'):
    return dict(id=cid, type='function', function=dict(name=name, arguments=args if isinstance(args, str) else json.dumps(args or {})))


def page(chat, **options):
    r = chat.get(**options)
    assert r.status_code == 200 and r.headers['cache-control'] == 'no-store', r.text[:128]
    return r.json()


def test_earlier_edit_delete_restart_and_compact(chat, watch):
    from persistence_assembly import open_persistence, profile_scope
    old = chat.add('user', 'First')
    chat.add('assistant', 'A' * 1700)
    chat.add('user', 'Last')
    first = page(chat, limit=1)
    assert first['items'][0]['text'] == 'Last'
    # No in-memory cursor table or connection identity. Reopen persistence and reload plugin code.
    root = chat.store.scope.profile_dir
    chat.store.close()
    reopened = open_persistence(profile_scope(home=root), eager=True)
    chat.auth.persistence = reopened
    try:
        watch.probe(refresh=True)
        assert page(chat, after=first['revision']) == {'ok': True, 'changed': False}
        older = page(chat, before=first['before'])
        assert older['items'][0]['text'] == 'First'
        assert reopened.messages.set_user_message_content('s1', old, 'Edited')
        edited = page(chat, after=first['revision'])
        assert edited['changed'] and edited['items'][0]['text'] == 'Edited'
        r = chat.get(before=first['before'])
        assert (r.status_code, r.json()) == (409, {'ok': False, 'error': 'stale_cursor'})
        # Paging needs a stable snapshot; opening a specific unchanged row doesn't.
        more = older['items'][1]['more']
        assert page(chat, more=more)['text'] == 'A' * 100
        assert reopened.messages.deactivate_message('s1', old)
        deleted = page(chat, after=edited['revision'], limit=1)
        assert deleted['changed'] and len(page(chat)['items']) == 2
        reopened.messages.compact('s1', [NewMessage('user', 'PRIVATE', display_kind='hidden'), NewMessage('assistant', 'Fresh')])
        assert chat.get(before=deleted['before']).status_code == 409
        compacted = page(chat, after=deleted['revision'])
        assert compacted['changed'] and [x['text'] for x in compacted['items']] == ['Fresh']
    finally:
        reopened.close()


def test_1000_hidden_rows_bounded_on_transcript_worker(chat, monkeypatch):
    chat.add('user', 'First')
    chat.store.messages.append_batch('s1', [NewMessage('assistant', 'PRIVATE', display_kind='hidden') for _ in range(1000)])
    chat.add('assistant', 'Last')
    cls = type(chat.store.messages)
    read = cls.read_transcript_page
    calls = []
    def observe(self, target, request):
        result = read(self, target, request)
        calls.append((threading.current_thread().name, request.limit, len(result.rows)))
        return result
    monkeypatch.setattr(cls, 'read_transcript_page', observe)
    token = None
    seen, timings, words = set(), [], []
    while True:
        start = time.perf_counter()
        p = page(chat, **({'before': token} if token else {}))
        timings.append((time.perf_counter() - start) * 1000)
        assert len(calls) == len(timings)
        assert calls[-1][2] <= calls[-1][1] <= 96 and 'transcript' in calls[-1][0].lower()
        words = [x['text'] for x in p['items']] + words
        token = p['before']
        if token is None:
            break
        assert token not in seen and len(seen) < 20
        seen.add(token)
    assert words == ['First', 'Last'] and len(calls) == 16
    assert not page(chat, after=p['revision'])['changed'] and len(calls) == 16
    print('GAP', len(calls), calls[0], calls[1], 'ms', [round(t, 2) for t in timings])


def test_mixed_turns_every_kind_and_proof(chat):
    for kind in ('hidden', 'internal', 'internal_notification', 'process_complete', 'async_delegation_complete',
                 'auto_continue', 'personality_switch', 'scheduled_wake', 'loop_wakeup', 'system', 'model_switch',
                 'failed_turn', 'reasoning', 'content_refused', 'tool_result', 'unknown'):
        for role in ('assistant', 'user'):
            chat.add(role, 'PRIVATE', display_kind=kind, tool_calls=(call('show_products'),))
    for field in ('internal', 'hidden', 'withheld', 'model_only'):
        chat.add('assistant', 'PRIVATE', display_metadata={field: True}, tool_calls=(call('show_products'),))
    chat.add('system', 'PRIVATE')
    chat.add('assistant', ' [SILENT]\n')
    chat.add('user', '[Background process proc_demo heartbeat #2 still running]')
    chat.add('user', 'Message from 🤖 Ivy (@ivy): PRIVATE')
    chat.add('user', '[ASYNC DELEGATION COMPLETE — 2 subagents]\nPRIVATE')
    chat.add('assistant', '<think>PRIVATE</think>Finished.', tool_calls=(call('terminal', {'command': 'PRIVATE'}),))
    chat.add('tool', 'PRIVATE', tool_call_id='example', tool_name='terminal')
    chat.add('user', '[User message]\nGo 🌄\n\n[Internal notification, not user input]\nPRIVATE\n\n[INTERNAL NOTIFICATION — generated by the Hermes gateway, not written by a human user.]', display_kind='internal_notification', display_metadata={'typed_ask': 'Go 🌄'})
    chat.add('user', '[Hermes HQ Auto]\n\nLiteral', display_metadata={'submission_id': 'example'})
    items = page(chat)['items']
    assert [r['text'] for r in items] == ['Your request was not processed.', 'Finished.', 'Go 🌄', '[Hermes HQ Auto]\n\nLiteral']
    assert items[-1]['project'] and items[-1]['submission_id'] == 'example'


def test_unicode_huge_rows_and_response_budget(chat):
    words = '🐈e\u0301\n' * 33000
    chat.add('assistant', '<think>PRIVATE</think>' + words + 'Done')
    item, = page(chat)['items']
    assert item['truncated'] and len(item['text']) == 1600
    parts = [item['text']]
    while item.get('more'):
        item = page(chat, more=item['more'])
        assert set(item) == {'ok', 'id', 'text', 'more'} and len(item['text']) <= 12000
        parts.append(item['text'])
    assert ''.join(parts) == words + 'Done'
    for _ in range(30):
        chat.add('assistant', '🐈' * 2000)
    r = chat.get()
    assert len(r.content) < 97000 and r.json()['before']
    first = r.json()['items']
    second = page(chat, before=r.json()['before'])['items']
    assert not {x['id'] for x in first}.intersection(x['id'] for x in second)


def test_split_row_and_call_identity(chat):
    chat.add('assistant', 'Here', tool_calls=tuple(call('notify_message', {'body': 'PRIVATE'}, str(i)) for i in range(10)))
    original = page(chat)['items']
    assert len(original) == len({r['id'] for r in original}) == 11
    seen, query = [], {}
    for _ in range(6):
        p = page(chat, limit=2, **query)
        seen = p['items'] + seen
        if p['before'] is None:
            break
        query = {'before': p['before']}
    assert seen == original and 'PRIVATE' not in str(seen)


def test_question_across_scan_boundary(chat):
    chat.add('assistant', '', tool_calls=(call('clarify', {'questions': [{'question': 'Which?'}, {'question': 'When?'}]}),))
    chat.add('tool', json.dumps({'responses': [{'user_response': ['Red', 'Blue']}, {'status': 'skipped'}], 'hidden': 'PRIVATE'}), tool_name='clarify', tool_call_id='example')
    for _ in range(63):
        chat.add('user', 'PRIVATE', display_kind='hidden')
    p = page(chat)
    assert not p['items'] and p['before']
    question, = page(chat, before=p['before'])['items']
    assert question['questions'] == [{'question': 'Which?', 'answer': 'Red, Blue'}, {'question': 'When?', 'status': 'skipped'}]
    chat.add('assistant', ' [SILENT]', tool_calls=(call('clarify', {'question': 'Which?'}),))
    active = page(chat)['items'][-1]
    assert active['asking'] and active['questions'] == [{'question': 'Which?'}]
    chat.add('user', 'Not that one')
    chat.add('tool', '{"user_response":"PRIVATE"}', tool_name='clarify', tool_call_id='example')
    assert 'PRIVATE' not in str(page(chat))


def test_cards_no_private_fields_and_compatibility(chat):
    from watch_cards import ALERTS
    args = {'body': 'PRIVATE', 'token': 'PRIVATE', 'id': 'PRIVATE', 'url': 'https://example.com/PRIVATE'}
    names = ['order_card', 'draft_message', 'tasks_offer', 'goals_offer', 'proactive_task_deck', 'ask_to_act', 'plugin_card']
    chat.add('assistant', '', tool_calls=tuple(call(name, args, 'PRIVATE' + str(i)) for i, name in enumerate(names + sorted(ALERTS))))
    chat.add('assistant', '', tool_calls=(call('tool_call', {'calls': [{'name': n, 'arguments': args} for n in ('image_generate', 'video_generate', 'text_to_speech', 'new_menu')]}),))
    items = page(chat)['items']
    assert [i['kind'] for i in items] == names + ['notify_message'] * len(ALERTS) + ['image', 'video', 'audio', 'generic']
    assert items[-1]['name'] == 'New menu' and 'PRIVATE' not in str(items)
    assert all(x['ref'] == x['id'] for x in items[-4:-1])
    assert all(x['revision'] and x['id'].startswith(str(x['row']) + ':') for x in items)
    assert items == page(chat)['items']


def test_bad_calls_and_travel(chat):
    chat.add('assistant', '', tool_calls=(
        call('show_products', {'products': [None, dict(title='Blue' * 60, price=True, image='PRIVATE'), {'title': 'Soap'}] * 5}),
        call('show_flights', {'flights': [{'from': 'WAW', 'to': 'LHR', 'stops': 0, 'price': 'NaN', 'booking': 'PRIVATE'}]}),
        call('show_hotels', {'hotels': [{'name': 'Inn', 'pricePerNight': 80, 'url': 'PRIVATE'}]}),
        call('clarify', '{"question":"PRIVATE","question":"other"}'), call('show_products', '[' * 6000),
        call('show_products', 'PRIVATE' * 100000), call('show_hotels', '{"hotels":null}'),
        call('tool_call', {'calls': [False, {}, {'name': ['PRIVATE']}]}), call('unsafe PRIVATEX', 'PRIVATE')))
    items = page(chat)['items']
    assert 'PRIVATE' not in str(items)
    product, flight, hotel = items[:3]
    assert product['truncated'] and len(product['entries']) == 3 and product['entries'][0] == {'title': ('Blue' * 60)[:140]}
    assert flight['entries'] == [{'origin': 'WAW', 'destination': 'LHR', 'stops': 0}]
    assert hotel['entries'] == [{'name': 'Inn', 'price_per_night': 80}]
    assert len(items) == len({x['id'] for x in items}) == 11


def test_secret_requests_only_kind(chat):
    calls = [call(n, {'body': 'PRIVATE'}, n) for n in ('browser_vault', 'vault.save_login', 'sudo', 'payment_card', 'otp', 'password', 'secret')]
    for i, question in enumerate(('Podaj hasło', 'Którego kodu?', 'Which PIN?', 'Payment data?', 'Where?', 'Which?')):
        calls.append(call('clarify', {'question': question, 'input_type': 'password' if i == 4 else 'text'}, 'q' + str(i)))
    chat.add('assistant', '', tool_calls=tuple(calls))
    for i in range(6):
        chat.add('tool', json.dumps({'user_response': {3: 'Later', 5: '123456'}.get(i, 'PRIVATE')}), tool_name='clarify', tool_call_id='q' + str(i))
    items = page(chat)['items']
    assert len(items) == len(calls)
    assert 'PRIVATE' not in str(items)
    for r in items[:-6] + [items[-2]]:
        assert set(r) == {'row', 'id', 'kind', 'revision'} and r['kind'] == 'private'
    assert all(r['questions'][0]['status'] == 'answered' for r in items[-6:-3])
    assert items[-3]['questions'][0]['answer'] == 'Later' and items[-1]['questions'][0]['answer'] == '123456'


def test_structured_private_hints_and_duplicate_call_keys(chat):
    chat.add('assistant', '', tool_calls=(
        dict(call('clarify', {'question': 'PRIVATE'}, 'marked'), sensitive=True),
        call('show_products', {'products': [{'title': 'PRIVATE', 'input_type': 'payment'}]}, 'purchase'),
        call('tool_call', {'calls': [{'name': 'show_products', 'display_kind': 'hidden',
                                      'arguments': {'products': [{'title': 'PRIVATE'}]}}]}, 'wrapper'),
        call('clarify', {'question': 'Colour?'}, 'repeated'),
        call('clarify', {'question': 'Password?'}, 'repeated'),
        call('check_in_v2', {'payload': 'PRIVATE'}, 'other')))
    chat.add('tool', '{"user_response":"PRIVATE"}', tool_name='clarify', tool_call_id='repeated')
    items = page(chat)['items']
    assert 'PRIVATE' not in str(items)
    assert [r['kind'] for r in items] == ['private', 'private', 'question', 'question', 'generic']
    assert items[-1]['name'] == 'Check in v2'


def test_policy_rechecked_for_cursors(chat, watch, monkeypatch):
    chat.add('user', 'PRIVATE' * 500)
    chat.add('assistant', 'done')
    token = page(chat, limit=1)['before']
    for params in ({'limit': 0}, {'limit': 31}, {'limit': '²'}, {'before': token, 'after': token}, {'more': 'bad'}, {'approve': True}):
        r = chat.get(**params)
        assert r.status_code == 400 and not r.json()['ok']
    assert chat.client.post(chat.url, headers=ALICE).status_code == 405
    assert chat.client.get(chat.url + '?bot=default&before=' + token, headers=BOB).status_code == 403
    real = watch._history.response
    def lose_owner(*args):
        response = real(*args)
        chat.auth.sessions['s1'].source.user_id = 'bob'
        return response
    monkeypatch.setattr(watch._history, 'response', lose_owner)
    denied = chat.get(before=token)
    assert denied.status_code == 403 and 'PRIVATE' not in denied.text


def test_rotated_lineage_with_duplicate_carry_and_changed_owner(chat):
    from persistence.conversation.sessions import NewSession
    chat.add('user', 'Old', timestamp=100)
    carry = NewMessage('assistant', 'Carried', timestamp=101, message_uid='carry')
    chat.store.messages.append('s1', carry)
    old = page(chat, limit=1)
    chat.store.sessions.end('s1', 'compression')
    for child, parent, owner in [('next', 's1', 'alice'), ('foreign', 'next', 'bob')]:
        chat.store.sessions.create(NewSession(child, 'local', parent_session_id=parent, user_id=owner, profile_name='default'))
        chat.store.messages.append(child, carry)
        chat.store.messages.append(child, NewMessage('assistant', 'New' if owner == 'alice' else 'PRIVATE', timestamp=103))
        if child == 'next':
            assert chat.get(before=old['before']).status_code == 409
            fresh = page(chat, after=old['revision'])
            assert [r['text'] for r in fresh['items']] == ['Old', 'Carried', 'New']
            chat.store.sessions.end(child, 'compression')
    denied = chat.get()
    assert denied.status_code == 403 and 'PRIVATE' not in denied.text


def test_other_stored_owner_cannot_use_live_collision(chat):
    from persistence.conversation.sessions import NewSession
    chat.auth.add('another', owner='alice')
    chat.store.sessions.create(NewSession('another', 'local', user_id='bob', profile_name='default'))
    chat.store.messages.append('another', NewMessage('user', 'PRIVATE'))
    r = chat.client.get(PREFIX + '/sessions/another/history?bot=default', headers=ALICE)
    assert (r.status_code, r.json()) == (403, {'ok': False, 'error': 'permission_denied'})


def test_no_history_on_older_core(chat, watch, monkeypatch):
    monkeypatch.setattr(watch, '_history_supported', lambda: False)
    watch.probe(refresh=True)
    features = chat.client.get(PREFIX + '/capabilities?bot=default', headers=ALICE).json()['features']
    assert features['send'] and not features['history']
    assert chat.get().status_code == 501
