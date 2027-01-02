"""Synthetic long-request contract; legacy clients retain the original deny-only limits."""
import pytest
from test_watch_asks import (watch, AskAuthority, ask_approval, ask_question, _client, _list, _answer, ASKS, QUERY, ALICE, BOB)


def detail(client, view, headers=ALICE):
    return client.get(f"{ASKS}/{view['id']}?{QUERY}&revision={view['revision']}", headers=headers)


@pytest.mark.parametrize('size', [999, 1000, 1001, 1800])
@pytest.mark.parametrize('unit', ['x', '😀', 'e\u0301'])
def test_description_whole_and_bound(watch, monkeypatch, size, unit):
    authority = AskAuthority(); authority.add('s1')
    description = (unit * size)[:size]
    entry = ask_approval(authority, 's1', command='<cronjob_manage> (schedule "Trail weather")',
                         description=description, kind='schedule')
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client, QUERY + '&review=true').json()['asks']
    assert view['lengths']['description'] == size
    assert view['complete']['description'] == (size <= 1000)
    response = detail(client, view)
    assert response.status_code == 200
    whole = response.json()['ask']
    assert whole['approval_kind'] == 'schedule'
    assert whole['description'] == description and whole['complete']['description']
    assert whole['revision'] == view['revision'] and whole['execution_generation'] == 3
    assert whole['whole_command'] and 'once' in whole['choices']
    answered = _answer(client, view['id'], {'choice': 'once'}, QUERY + '&revision=' + view['revision'])
    assert answered.status_code == 200 and entry.result == 'once'


def test_long_command_and_legacy_safety(watch, monkeypatch):
    authority = AskAuthority(); authority.add('s1')
    entry = ask_approval(authority, 's1', command='x' * 8001)
    client, _ = _client(watch, monkeypatch, authority)
    [legacy] = _list(client).json()['asks']
    assert not legacy['whole_command'] and legacy['choices'] == ['deny']
    assert _answer(client, legacy['id'], {'choice': 'once'}).status_code == 422
    [view] = _list(client, QUERY + '&review=true').json()['asks']
    whole = detail(client, view).json()['ask']
    assert len(whole['command']) == 8001 and whole['complete']['command']
    assert _answer(client, view['id'], {'choice': 'once'}, QUERY + '&revision=' + view['revision']).status_code == 200
    assert entry.result == 'once'


def test_long_question_and_long_choices(watch, monkeypatch):
    authority = AskAuthority(); authority.add('s1')
    entry = ask_question(authority, 's1', question='q' * 4001, choices=['a' * 401, 'b'])
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client, QUERY + '&review=true').json()['asks']
    assert view['complete'] == {'question': False, 'choices': [False, True]}
    whole = detail(client, view).json()['ask']
    assert whole['question'] == 'q' * 4001 and whole['choices'][0] == 'a' * 401
    assert whole['complete'] == {'question': True, 'choices': [True, True]}
    assert _answer(client, view['id'], {'answer': 'a' * 401}, QUERY + '&revision=' + view['revision']).status_code == 200
    assert entry.response == 'a' * 401


def test_changed_request_rejects_old_read_and_decision(watch, monkeypatch):
    authority = AskAuthority(); live = authority.add('s1')
    ask_approval(authority, 's1', description='x' * 1800)
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client, QUERY + '&review=true').json()['asks']
    original = live.controls.snapshot
    monkeypatch.setattr(live.controls, 'snapshot', lambda *args: tuple({**p, 'description': 'changed'} for p in original(*args)))
    assert detail(client, view).status_code == 409
    assert _answer(client, view['id'], {'choice': 'once'}, QUERY + '&revision=' + view['revision']).status_code == 409


def test_details_owner_consent_and_revision_required(watch, monkeypatch):
    authority = AskAuthority(); authority.add('s1')
    entry = ask_approval(authority, 's1')
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client, QUERY + '&review=true').json()['asks']
    assert detail(client, view, BOB).status_code == 403
    assert detail(client, view, {}).status_code == 401
    assert client.get(f"{ASKS}/{view['id']}?{QUERY}", headers=ALICE).status_code == 400
    def no_consent(_): raise watch.WatchError('plugin_consent_withheld', 403)
    monkeypatch.setattr(watch, '_require_plugin_consent', no_consent)
    assert detail(client, view).status_code == 403
    assert not entry.event.is_set()


def test_generous_ceiling_still_denies(watch, monkeypatch):
    authority = AskAuthority(); authority.add('s1')
    entry = ask_approval(authority, 's1', description='x' * (watch.ASK_REVIEW_MAX + 1))
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client, QUERY + '&review=true').json()['asks']
    whole = detail(client, view).json()['ask']
    assert not whole['whole_command'] and not whole['complete']['description']
    assert whole['choices'] == ['deny']
    assert _answer(client, view['id'], {'choice': 'once'}, QUERY + '&revision=' + view['revision']).status_code == 422
    assert _answer(client, view['id'], {'choice': 'deny'}, QUERY + '&revision=' + view['revision']).status_code == 200
    assert entry.result == 'deny'


def test_repeat_is_receipt_only_and_other_request_stays(watch, monkeypatch):
    authority = AskAuthority(); authority.add('s1')
    first = ask_approval(authority, 's1', description='x' * 1800)
    second = ask_approval(authority, 's1')
    client, _ = _client(watch, monkeypatch, authority)
    view = _list(client, QUERY + '&review=true').json()['asks'][0]
    query = QUERY + '&revision=' + view['revision']
    assert _answer(client, view['id'], {'choice': 'once'}, query).status_code == 200
    repeated = _answer(client, view['id'], {'choice': 'once'}, query)
    assert repeated.status_code == 200 and repeated.json()['replayed']
    assert first.event.is_set() and not second.event.is_set()


def test_a_long_offered_answer_is_not_a_long_custom_answer(watch, monkeypatch):
    authority = AskAuthority(); authority.add('s1')
    entry = ask_question(authority, 's1', choices=['a' * 16001, 'Short'])
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client, QUERY + '&review=true').json()['asks']
    query = QUERY + '&revision=' + view['revision']
    assert _answer(client, view['id'], {'answer': 'b' * 16001}, query).status_code == 413
    assert not entry.event.is_set()
    assert _answer(client, view['id'], {'answer': 'a' * 16001}, query).status_code == 200
    assert entry.response == 'a' * 16001


def test_native_file_diff_does_not_become_a_long_text_allow(watch, monkeypatch):
    authority = AskAuthority(); authority.add('s1')
    entry = ask_approval(authority, 's1', description='x' * 1800,
                         file_diff={'path': 'notes.md', 'diff': '+ synthetic line'})
    client, _ = _client(watch, monkeypatch, authority)
    [view] = _list(client, QUERY + '&review=true').json()['asks']
    whole = detail(client, view).json()['ask']
    assert whole['edit'] and whole['choices'] == ['deny'] and not whole['whole_command']
    assert 'synthetic line' not in str(whole)
    assert _answer(client, view['id'], {'choice': 'once'}, QUERY + '&revision=' + view['revision']).status_code == 422
    assert not entry.event.is_set()


def test_records_shared_schedule_contract(watch, monkeypatch):
    import hashlib
    import json
    import os
    from pathlib import Path
    authority = AskAuthority(); authority.add('s1')
    start = 'Schedule "Trail weather" (every day at 07:00): Check the trail weather and bus times, then write a short note.\n'
    text = (start + 'Use public forecasts. Name any warnings and give a simple packing suggestion.\n' * 30)[:1800]
    ask_approval(authority, 's1', request_id='long-schedule-fixture',
                 command='<cronjob_manage> (schedule "Trail weather")', description=text, kind='schedule')
    client, _ = _client(watch, monkeypatch, authority)
    listed = _list(client, QUERY + '&review=true')
    [view] = listed.json()['asks']
    full = detail(client, view)
    assert full.status_code == 200 and len(full.json()['ask']['description']) == 1800
    answered = _answer(client, view['id'], {'choice': 'once'}, QUERY + '&revision=' + view['revision'])
    assert answered.status_code == 200
    from fastapi.responses import JSONResponse
    recorded = json.loads((Path(__file__).parent / 'fixtures' / 'watch-long' / 'WatchLongContract.json').read_text())
    # The source hash identifies the original producer, not a response field.
    # Preserve the recorded HTTP bodies byte for byte on the public implementation.
    for name, response in [('list', listed), ('detail', full), ('answer', answered)]:
        assert response.content == JSONResponse(recorded[name]).body
        exchange = recorded['exchanges'][name]
        assert response.status_code == exchange['status']
        assert response.request.method == exchange['method']
        assert response.request.url.path == exchange['route']
        assert response.request.url.query.decode() == exchange['query']
        assert response.request.content.decode() == exchange['request_body']
    if capture := os.environ.get('WATCH_LONG_CAPTURE_DIR'):
        out = Path(capture); out.mkdir(parents=True, exist_ok=True)
        exchanges = {}
        for name, response in [('list', listed), ('detail', full), ('answer', answered)]:
            exchanges[name] = {'method': response.request.method, 'route': response.request.url.path,
                               'query': response.request.url.query.decode(), 'status': response.status_code,
                               'principal': 'owner', 'request_body': response.request.content.decode()}
        archive = {'format': 1, 'producer': 'watch_api.py, in-process FastAPI',
                   'source_sha256': hashlib.sha256(Path(watch.__file__).read_bytes()).hexdigest(),
                   'exchanges': exchanges,
                   'session': 's1', 'list': listed.json(), 'detail': full.json(), 'answer': answered.json()}
        (out / 'WatchLongContract.json').write_text(json.dumps(archive, ensure_ascii=False, indent=2) + '\n')
