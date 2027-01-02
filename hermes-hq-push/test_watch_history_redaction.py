"""Value-only redaction is separate from WatchAsked's exact answer privacy rule."""
import json
from pathlib import Path

import pytest
import watch_cards as cards
from test_watch_history import chat, watch
from test_watch_history_pages import call, page


CASES = json.loads(Path(__file__).with_name('watch-redaction-vectors.json').read_text())


@pytest.mark.parametrize('key,raw,want', [(key, *row) for key in ('body', 'title') for row in CASES[key]])
def test_display_words(key, raw, want):
    flags = {}
    result = cards._fields(flags, {key: raw}, {key: 4000 if key == 'body' else 140})
    assert result == {key: want}
    assert flags == ({'redacted': True} if raw != want else {})


@pytest.mark.parametrize('url', CASES['image'])
def test_image_addresses_are_not_text(url):
    assert cards._image(url) == url
    assert cards._image('https://example.com/'.ljust(1024, 'x'))
    assert not cards._image('https://example.com/'.ljust(1025, 'x'))


@pytest.mark.parametrize('prompt,secret', CASES['ask'])
def test_watch_asked_question_words(prompt, secret):
    args = {'question': prompt}
    assert cards._question(args, None) == dict(kind='question', asking=True, questions=[dict(question=prompt)])
    result = cards._question(args, {'user_response': '123456'})
    expected = {'status': 'answered'} if secret else {'answer': '123456'}
    assert result == dict(kind='question', questions=[{'question': prompt, **expected}])


def test_exact_english_polish_vocabulary():
    assert set(CASES['secretWords']) == cards._ASKED_WORDS
    for word in CASES['secretWords']:
        assert cards._asks_secret('Wpisz: ' + word.upper() + '?')
        assert not cards._asks_secret('A' + word + '2')


def test_question_privacy_per_item_before_clip(chat):
    questions = ['Which card?', 'What is your PIN?', 'Kiedy?', 'What is the code?', 'x' * 361 + ' hasło?']
    chat.add('assistant', '', tool_calls=(call('clarify', {'questions': [{'question': q} for q in questions]}),))
    results = [{'user_response': 'Auth token bug'}, {'user_response': 'PRIVATE'}, {'user_response': '2027'},
               {'status': 'skipped'}, {'user_response': 'PRIVATE'}]
    chat.add('tool', json.dumps({'responses': results}), tool_call_id='example', tool_name='clarify')
    item, = page(chat)['items']
    assert item['truncated'] and item['questions'] == [
        {'question': questions[0], 'answer': 'Auth token bug'}, {'question': questions[1], 'status': 'answered'},
        {'question': questions[2], 'answer': '2027'}, {'question': questions[3], 'status': 'skipped'},
        {'question': questions[4][:360], 'status': 'answered'}]
    assert 'PRIVATE' not in str(item)


def test_value_at_each_cut_and_sensitive_lead(chat):
    for key, limit in [('title', 140), ('name', 100), ('body', 4000), ('note', 1000), ('text', 1000)]:
        prefix = '🌸' * (limit - 10) + ' code: '
        flags = {}
        obj = cards._fields(flags, {key: prefix + '４８２-９１３ after'}, {key: limit})
        assert obj[key] == prefix + '•••' and flags == {'truncated': True, 'redacted': True}
    prefix = 'M' * 70 + ' code: '
    chat.add('assistant', '', tool_calls=(call('draft_message', {'app': 'Mail', 'to': prefix + '482913 after',
        'body': 'x' * 7990 + ' token: abcdefghijkl tail'}),))
    item, = page(chat)['items']
    assert item['lead'] == prefix + '•••' and item['redacted']
    d = page(chat, card=item['detail'])
    assert d['redacted'] and d['truncated'] and d['card']['recipient'] == prefix + '••• after'
    assert 'abc' not in d['card']['body'] and '482' not in str(d['card'])


def test_safe_github_alert_and_parcel(chat):
    for name, body in [('github_notification', 'Auth page is broken again. Token refresh fails in CI. Please review the code.'),
                       ('notify_message', 'Paczka czeka. Adres: Łódź, kod pocztowy 90-001.')]:
        chat.add('assistant', '', tool_calls=(call(name, {'from': 'Ivy', 'body': body}),))
        item = page(chat)['items'][-1]
        detail = page(chat, card=item['detail'])
        assert detail['card']['body'] == body and 'redacted' not in detail
        assert body not in str(item) and 'redacted' not in item


def test_secret_does_not_change_revision_or_handle(chat):
    first = {'role': 'assistant', 'id': 42, 'tool_calls': [call('notify_message', {'body': 'OTP: 123 456'})]}
    second = {**first, 'tool_calls': [call('notify_message', {'body': 'OTP: 876 543'})]}
    assert list(cards.records(first, {}, 'fixture')) == list(cards.records(second, {}, 'fixture'))
