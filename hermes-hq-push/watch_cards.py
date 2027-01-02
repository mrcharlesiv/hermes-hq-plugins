"""Read-only card views. Build new values, never remove keys from a model-supplied object."""
import hashlib
import json
import math
import re
import unicodedata
from collections import Counter
from urllib.parse import unquote, urlsplit


ALERTS = frozenset('''notify_message slack_notification notification_card alert_card notify_alert show_notification
                     email_notification calendar_alert event_notification github_notification incident_alert'''.split())
_LABELS = {'order_card': 'Order', 'draft_message': 'Draft', 'notify_message': 'Notification',
           'tasks_offer': 'Tasks', 'goals_offer': 'Goal', 'proactive_task_deck': 'Task deck',
           'ask_to_act': 'Decision', 'plugin_card': 'Card'}
_ORDINARY = frozenset('''terminal read_file write_file patch search_files web_search web_extract execute_code
                         delegate_task tasks_add tasks_update tasks_list tasks_next_prep tasks_ideas goals_list
                         goals_update goals_next_review device_request_result proactive_loop_resolve proactive_cli_read
                         proactive_not_this proactive_radar_alert gbrain_query gbrain_get_page gbrain_recall
                         gbrain_remember gbrain_put_page tool_describe hermes_tool_search skill_view skill_manage
                         skills_list browser_exec browser_cdp browser_dialog process_manage todo_list session_search
                         vision_analyze manage_connections react_to_message x_search'''.split())
_MEDIA = {'image_generate': 'image', 'video_generate': 'video', 'audio_generate': 'audio',
          'text_to_speech': 'audio', 'generate_audio': 'audio', 'audiogen:generate-audio': 'audio'}
# WatchAsked.asksSecret only classifies the question, never a card field or reply.
_ASKED_WORDS = frozenset('''code codes otp pin pins password passwords passcode passcodes passphrase
    secret secrets token tokens key keys cvc cvv ssn iban kod kodu kodowi kodem kodzie kody kodow kodom kodami kodach
    haslo hasla haslu haslem hasle hasel haslom haslami haslach pinu pinowi pinem pinie piny pinow pinami
    tokenu tokena tokenowi tokenem tokenie tokeny tokenow tokenami tokenach klucz klucza kluczowi kluczem kluczu
    klucze kluczy kluczom kluczami kluczach sekret sekretu sekretowi sekretem sekrecie sekrety sekretow sekretami
    sekretach'''.split())
_PRIVATE_NAME = re.compile(r'(?:passw|passcode|secret|sudo|vault|payment|credit.card|debit.card|card.number|'
                           r'(?:^|[_.:-])(?:otp|pin|cvc|cvv|token|code|2fa|mfa)(?:$|[_.:-]))', re.I)
_FIELDS = {
    'show_products': {'title': 140, 'store': 40, 'currency': 3, 'rating': 0, 'price': 0},
    'show_hotels': {'name': 140, 'neighborhood': 50, 'currency': 3, 'rating': 0, 'price_per_night': 0},
    'show_flights': {'origin': 8, 'destination': 8, 'depart_time': 24, 'arrive_time': 24, 'airline': 30,
                     'duration': 14, 'flight_number': 12, 'currency': 3, 'stops': 0, 'price': 0},
}
_ALIASES = {'name': ('title',), 'neighborhood': ('address',), 'price_per_night': ('pricePerNight', 'price'),
            'origin': ('from',), 'destination': ('to',), 'depart_time': ('departTime', 'depart'),
            'arrive_time': ('arriveTime', 'arrive'), 'flight_number': ('flightNumber',)}


def digest(value):
    return hashlib.sha256(json.dumps(value, separators=(',', ':'), sort_keys=True).encode()).hexdigest()[:24]


def _asks_secret(prompt):
    plain = unicodedata.normalize('NFD', prompt.lower().replace('ł', 'l').casefold())
    words = ''.join(c for c in plain if not unicodedata.combining(c))
    return not _ASKED_WORDS.isdisjoint(re.findall(r'[^\W_]+', words))


# Match on a folded copy, splice the original. Offsets in a normalized string
# are not original offsets (zero-width marks, decompositions, fullwidth text).
def _search_copy(text):
    if text.isascii():
        return text.lower(), range(len(text))
    chars, offsets = [], []
    for i, original in enumerate(text):
        if unicodedata.category(original) == 'Cf':
            continue
        for c in unicodedata.normalize('NFKD', original.casefold().replace('ł', 'l')):
            if not unicodedata.combining(c):
                chars.append('-' if c in '‐‑‒–—−' else c)
                offsets.append(i)
    return ''.join(chars), offsets


_NUMBER = re.compile(r'\d(?:[ \t-]*\d)*')
# EAN-13, order and international phone identifiers may also pass Luhn.
# Only rely on an explicit nearby label, never a guess based on digit length.
_IDENTIFIER = re.compile(r'\b(?:ean(?:-?13)?|gtin|sku|product|order|produkt[ua]?|zamowieni[ae]|'
                         r'tel\.?|telefon|phone|mobile|parcel|przesylk[ai])\b[ .#:=-]*'
                         r'(?:(?:number|no|id|nr|code|kod)\b[ .#:=-]*)?\+?$')
_CODE_WORD = (r'(?:otp|pin(?:-?u)?|cvc|cvv|passcode|code|kod(?:u|em)?(?:\s+(?:jednorazowy|weryfikacyjny|dostepu))?'
              r'|one[- ]time(?:\s+(?:password|passcode|code|pin))?)')
_CODE = re.compile(r'\b' + _CODE_WORD + r'\b\s*(?:(?:is|to|jest)\b\s*)?[:=#-]?\s*')
_CODE_VALUE = re.compile(r'[a-z0-9](?:-?[a-z0-9]){3,9}(?![a-z0-9]|-[a-z0-9])')
_SPLIT_DIGITS = re.compile(r'\d(?:[ \t-]*\d){3,9}(?![a-z0-9]|[ \t-]*\d)')
_PAIR = re.compile(r'([a-z0-9]{2,5})[ \t]+([a-z0-9]{2,5})\b')
_REVERSE = re.compile(r'\b(\d(?:[ \t-]*\d){3,9}|[a-z0-9](?:-?[a-z0-9]){3,9})\s+'
                      r'(?:is (?:your (?:[\w.-]+ ){0,3}|the )?|to (?:twoj (?:[\w.-]+ ){0,2})?)' + _CODE_WORD + r'\b')
_CVC = re.compile(r'\bcv[cv]2?\b\s*(?:(?:is|to|jest)\b\s*)?[:=#-]?\s*(\d{3,4})(?![a-z0-9])')
# Issued keys which say what they are, without a label beside them.
_KEY = re.compile(r'\b(?:sk-|gh[opusr]_|github_pat_|xox[abeprs]-|akia|aiza)(?=[a-z0-9_-]*\d)[a-z0-9_-]{16,}')
_DATE = re.compile(r'(?:\d{4}-\d{2}-\d{2}|\d{2}-\d{2}-\d{4})')
_ASSIGN = re.compile(r'\b(?:(?:password|passphrase|haslo|secret|sekret|token|api[ _-]?key|klucz api)\b'
                     r'\s*(?:[:=]|(?:is|to|jest)\b(?:\s*[:=])?)\s*|bearer\s+)')
_VALUE = re.compile(r'''[^\s,;<>"']+''')
_EMBED = re.compile(r'''\bdata:[^\s,:<>"']*,[^\s<>"']*''')
_THINK = re.compile(r'<(/?)(think(?:ing)?|analysis|reasoning)\b[^<>]*>')
_USERINFO = re.compile(r'https?://([^/\s?#@]+)@')
_QUERY = re.compile(r'[?&]([^=&#\s]{1,64})=([^&#\s]+)')


def _card_number(digits):
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, digit in enumerate(reversed(digits)):
        n = int(digit) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _spans(text):
    for m in _NUMBER.finditer(text):
        if (len(m[0]) >= 13 and _card_number(''.join(c for c in m[0] if c.isdecimal()))
                and not _IDENTIFIER.search(text[max(0, m.start()-48):m.start()])):
            yield m.span()
    for label in _CODE.finditer(text):
        if re.search(r'\b(?:postal|zip|product|order|area|dress)\s+$', text[max(0, label.start()-16):label.start()]):
            continue
        start = label.end()
        if text[start:start+1] in ('"', "'", '`'):
            start += 1
        # A pair of short groups may only be the prefix of a longer code.
        value = _SPLIT_DIGITS.match(text, start)
        if not value:
            pair = _PAIR.match(text, start)
            if pair and all(any(c.isdigit() for c in group) for group in pair.groups()):
                value = pair
            else:
                value = _CODE_VALUE.match(text, start)
        if value and any(c.isdigit() for c in value[0]) and not _DATE.fullmatch(value[0]):
            yield value.span()
    for m in _CVC.finditer(text):
        yield m.span(1)
    for m in _KEY.finditer(text):
        yield m.span()
    for match in _REVERSE.finditer(text):
        if any(c.isdigit() for c in match[1]) and not _DATE.fullmatch(match[1]):
            yield match.span(1)
    for label in _ASSIGN.finditer(text):
        if label.start() and label[0].endswith('=') and (query := _QUERY.match(text, label.start()-1)):
            # Query values end at the next & or #. In prose, an ampersand
            # may itself be part of a password.
            yield query.span(2)
            continue
        start = label.end()
        quote = text[start:start+1]
        if quote in ('"', "'", '`', '“', '„'):
            end = text.find({'“': '”', '„': '”'}.get(quote, quote), start+1)
            yield start+1, end if end >= 0 else len(text)
        elif value := _VALUE.match(text, start):
            yield start, start + len(value[0].rstrip('.)]}'))
    for m in _USERINFO.finditer(text):
        yield m.span(1)
    for m in _QUERY.finditer(text):
        if unquote(m[1]).lower() in ('access_token', 'key', 'token', 'api_key', 'password', 'secret'):
            yield m.span(2)
    for m in _EMBED.finditer(text):
        yield m.span()
    depth = 0
    for tag in _THINK.finditer(text):
        if not tag[1]:
            if not depth:
                start = tag.start()
            depth += 1
        elif depth:
            depth -= 1
            if not depth:
                yield start, tag.end()
        else:
            yield tag.span()
    if depth:
        yield start, len(text)


def _redact(text, flags):
    plain, offsets = _search_copy(text)
    end = 0
    pieces = []
    for a, b in sorted(_spans(plain)):
        if a >= b:
            continue
        left, right = offsets[a], offsets[b-1]+1
        if left >= end:
            pieces.extend((text[end:left], '•••'))
        end = max(end, right)
    if not pieces:
        return text
    flags['redacted'] = True
    return ''.join(pieces) + text[end:]


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate field')
    return obj


def _object(raw):
    if isinstance(raw, str) and len(raw) <= 262144:
        try:
            raw = json.loads(raw, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            return {}
    return raw if isinstance(raw, dict) else {}


def _text(value):
    return value.encode('utf-8', 'replace').decode().strip() if isinstance(value, str) else ''


def _cut(out, value, limit):
    if len(value) > limit:
        out['truncated'] = True
    return value[:limit]


def _list(obj, key):
    value = obj.get(key)
    return value if isinstance(value, list) else []


def _image(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 1024 or re.search(r'[\s\\\x00-\x1f\x7f]', value):
        return None
    try:
        uri = urlsplit(value)
        if (uri.scheme == 'https' and uri.hostname and uri.username is None and '%' not in uri.netloc
                and (uri.port is None or uri.port > 0)):
            return value
    except ValueError:
        pass
    return None


def _fields(flags, obj, schema, aliases=None):
    # Check the whole field *before* cutting it. Never stringify an object or
    # use a secondary alias to replace a present but redacted value.
    out = {}
    for key, cap in schema.items():
        names = (aliases or {}).get(key, (key,))
        value = next((obj[k] for k in names if k in obj), None)
        if cap:
            if not isinstance(value, str) or len(value) > 262144:
                continue
            words = _redact(_text(value), flags)
            if key not in ('body', 'note', 'text'):
                words = ' '.join(words.split())
            if words:
                out[key] = _cut(flags, words, cap)
        elif type(value) in (str, float, int):
            if isinstance(value, str) and not re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,8})?', value):
                continue
            try:
                number = float(value)
            except (ValueError, OverflowError):
                continue
            if not math.isfinite(number) or not 0 <= number < (100 if key == 'stops' else 10**12):
                continue
            if key in ('quantity', 'stops') and not number.is_integer():
                continue
            out[key] = int(number) if number.is_integer() else number
    return out


def _with_detail(view, card, flags, count=0, lead=''):
    if count > 1:
        view['count'] = count
    if lead:
        view['lead'] = _cut(view, lead, 80)
    if flags.get('redacted'):
        view['redacted'] = True
    if card:
        view['_detail'] = (card, bool(flags.get('truncated')))
    return view


def _entries(name, args):
    rows = _list(args, name[5:])
    view = dict(kind=name, entries=[])
    flags = {'truncated': len(rows) > 24}
    entries = []
    card = {'entries': entries}
    if name == 'show_flights':
        card.update(_fields(flags, args, {'trip': 120}))
    aliases = {key: (key, *alts) for key, alts in _ALIASES.items()}
    for row in rows[:24]:
        if not isinstance(row, dict) or _hidden(row):
            continue
        if _private(row):
            return {'kind': 'private'}
        entry = _fields(flags, row, _FIELDS[name], aliases)
        if len(view['entries']) < 3 and (entry.get('title') or entry.get('name') or
                                         (entry.get('origin') and entry.get('destination'))):
            view['entries'].append(entry.copy())
        if name == 'show_flights':
            legs = _list(row, 'segments')
            if len(legs) > 8:
                flags['truncated'] = True
            schema = {k: _FIELDS[name][k] for k in ('origin', 'destination', 'depart_time', 'arrive_time', 'flight_number')}
            segments = [_fields(flags, leg, schema, aliases) for leg in legs[:8]
                        if isinstance(leg, dict) and not _private(leg) and not _hidden(leg)]
            if segments:
                entry['segments'] = segments
        else:
            for url in [row.get('image'), *_list(row, 'images')[:8]]:
                if image := _image(url):
                    entry['image'] = image
                    break
        if entry:
            entries.append(entry)
    if flags['truncated'] or len(rows) > 3:
        view['truncated'] = True
    return _with_detail(view, card if entries else {}, flags, len(rows))


def _private(item, *, keys=True):
    """Never depend on English words alone when the producer supplies a type."""
    if not isinstance(item, dict):
        return False
    if any(item.get(k) for k in ('secret', 'sensitive', 'is_secret', 'is_sensitive', 'private', 'redacted')):
        return True
    if keys and any(isinstance(k, str) and _PRIVATE_NAME.search(k) for k in item):
        return True
    for k in ('input', 'type', 'kind', 'input_type', 'inputType', 'display_kind', 'action', 'mode'):
        value = _text(item.get(k))
        if value and (_PRIVATE_NAME.search(value) or _asks_secret(value)):
            return True
    return False


def _question(args, result):
    asked = args.get('questions', [args])
    if not isinstance(asked, list):
        return {'kind': 'generic', 'name': 'Question'}
    questions = []
    out = dict(kind='question', questions=questions)
    if result is None:
        out['asking'] = True
    reply = _object(result)
    if _private(args) or _private(reply):
        return {'kind': 'private'}
    responses = reply.get('responses', [reply] if 'user_response' in reply else [])
    if not isinstance(responses, list):
        responses = []
    if len(asked) > 8:
        out['truncated'] = True
    for i, item in enumerate(asked[:8]):
        if not isinstance(item, dict) or not (prompt := _text(item.get('question'))):
            continue
        if _private(item):
            return {'kind': 'private'}
        q = {'question': _cut(out, prompt, 360)}
        questions.append(q)
        if i >= len(responses) or not isinstance(responses[i], dict):
            continue
        row = responses[i]
        if _private(row):
            return {'kind': 'private'}
        status = row.get('status', 'answered')
        answer = row.get('user_response')
        if isinstance(answer, list):
            answer = ', '.join(answer) if all(isinstance(s, str) for s in answer) else ''
        answer = _text(answer)
        if status == 'answered' and answer:
            if _asks_secret(prompt):
                q['status'] = 'answered'
            else:
                q['answer'] = _cut(out, answer, 500)
        elif status == 'skipped':
            q['status'] = 'skipped'
        else:
            outcome = reply.get('outcome')
            q['status'] = ('timed_out' if outcome in ('timed_out', 'timeout') else
                           'cancelled' if outcome in ('cancelled', 'canceled') else 'unanswered')
    return out if questions else {'kind': 'generic', 'name': 'Question'}


# The canonical fields come from alerts.py. Older alert tools are read as
# MessageAlertCards does, with the canonical key taking precedence.
_ALERT_KEYS = {
    'app': ('app', 'platform', 'source', 'service', 'provider'),
    'from': ('from', 'sender', 'author', 'user', 'person', 'organizer', 'caller', 'customer'),
    'where': ('where', 'channel', 'place', 'room', 'conversation', 'repo', 'repository', 'project', 'location'),
    'when': ('when', 'time', 'timestamp', 'sent', 'date'),
    'body': ('body', 'preview', 'message_preview', 'actual_message', 'quote', 'excerpt', 'snippet', 'message',
             'text', 'content', 'description'),
    'note': ('note', 'bot_note', 'bot_message', 'bot_comment', 'commentary', 'context', 'bot_summary',
             'assistant_note', 'reason', 'notes', 'summary'),
}
_ALERT_APPS = {'slack_notification': 'Slack', 'email_notification': 'Email', 'calendar_alert': 'Calendar',
               'event_notification': 'Calendar', 'github_notification': 'GitHub', 'incident_alert': 'Incident'}


def _summary(view, args, source=''):
    kind = view['kind']
    flags = {}
    count = 0
    lead = ''
    if kind == 'notify_message':
        card = _fields(flags, args, {'app': 40, 'from': 100, 'where': 100, 'when': 60,
                                    'body': 4000, 'note': 1000}, _ALERT_KEYS)
        if source in _ALERT_APPS and not any(k in args for k in _ALERT_KEYS['app']):
            card['app'] = _ALERT_APPS[source]
        lead = ' · '.join(card[k] for k in ('app', 'from') if k in card)
    elif kind == 'draft_message':
        card = _fields(flags, args, {'channel': 40, 'recipient': 160, 'subject': 240, 'body': 8000},
                       {'channel': ('app',), 'recipient': ('to',)})
        lead = card.get('recipient')
    elif kind == 'order_card':
        card = _fields(flags, args, {'store': 80, 'total': 0, 'currency': 3, 'delivery': 120},
                       {'delivery': ('arrives',)})
        # A stored proposal is not evidence that an order was placed.
        card['state'] = 'review'
        rows = _list(args, 'items')
        count = len(rows)
        if count > 24:
            flags['truncated'] = True
        card['items'] = []
        for row in rows[:24]:
            if isinstance(row, dict) and not _private(row) and not _hidden(row):
                entry = _fields(flags, row, {'name': 140, 'quantity': 0, 'price': 0},
                                {'name': ('title',), 'quantity': ('qty',)})
                if 'qty' not in row:
                    entry['quantity'] = 1
                card['items'].append(entry)
        amount = ' '.join(str(card[k]) for k in ('total', 'currency') if k in card) if 'total' in card else ''
        lead = ' · '.join(filter(None, (card.get('store'), amount)))
    elif kind in ('tasks_offer', 'goals_offer', 'proactive_task_deck'):
        titles = {'tasks_offer': ('list',), 'goals_offer': ('title', 'name', 'summary'),
                  'proactive_task_deck': ('intro',)}
        card = _fields(flags, args, {'title': 160}, {'title': titles[kind]})
        lead = card.get('title')
        groups = ['milestones', 'tasks'] if kind == 'goals_offer' else ['tasks']
        items = []
        for key in groups:
            rows = _list(args, key)
            count += len(rows)
            for row in rows[:50-len(items)]:
                if not isinstance(row, dict) or _private(row) or _hidden(row):
                    continue
                entry = _fields(flags, row, {'title': 200, 'when': 60}, {'when': ('due', 'when')})
                if type(row.get('done')) is bool:
                    entry['done'] = row['done']
                if entry:
                    items.append(entry)
        # `move` carries only IDs. No chat-owner-scoped read API exists for the
        # shared board. Count the moves but don't reveal their IDs or invent titles.
        moves = len(_list(args, 'move')) if kind == 'tasks_offer' else 0
        count += moves
        if moves or count > 50:
            flags['truncated'] = True
            view['truncated'] = True
        if items or card:
            card['items'] = items
    elif kind == 'ask_to_act':
        card = _fields(flags, args, {'title': 160, 'text': 1000}, {'title': ('question',), 'text': ('then',)})
    elif kind in ('image', 'video', 'audio'):
        card = _fields(flags, args, {'name': 100, 'duration': 0})
        if '/' in card.get('name', '') or '\\' in card.get('name', ''):
            card.pop('name')
        card.setdefault('name', kind.title())
    else:
        # An unknown tool's text argument could be source code or a message.
        # Only a declared display object (or plugin_card itself) can opt in.
        declared = args if kind == 'plugin_card' else {}
        for key in ('display', 'card'):
            if key in args:
                declared = _object(args[key])
                break
        if _private(declared) or _hidden(declared):
            return view
        card = _fields(flags, declared, {'title': 160, 'text': 1000}, {'text': ('display_text', 'text')})
    return _with_detail(view, card, flags, count, lead)


def _view(name, raw, typed, result, call=None):
    if _PRIVATE_NAME.search(name):
        return {'kind': 'private'}
    source = name
    if name in ALERTS:
        name = 'notify_message'
    if name == 'plugin.card':
        name = 'plugin_card'
    if name in _LABELS or name in _MEDIA:
        view = {'kind': _MEDIA[name]} if name in _MEDIA else dict(kind=name, title=_LABELS[name])
        args = _object(raw)
        if _private(args, keys=False):
            return {'kind': 'private'}
        if _hidden(args) or _private(args):
            return view
        return _summary(view, args, source)
    if name in _FIELDS:
        args = _object(raw)
        if _hidden(args):
            return None
        return {'kind': 'private'} if _private(args) else _entries(name, args)
    if name == 'clarify':
        return _question(_object(raw), result)
    if name == 'tasks_update':
        args = _object(raw)
        if ('offer_done' in args or 'needs_you' in args or args.get('action') == 'offer_done'
                or args.get('status') == 'needs_you'):
            if _private(args) or _hidden(args):
                return {'kind': 'private'}
            note = args.get('offer_done') or args.get('status_note')
            tasks = [{'title': note, 'due': args.get('due')}] if isinstance(note, str) else []
            return _summary(dict(kind='tasks_offer', title='Tasks'), {'list': args.get('title'), 'tasks': tasks})
    if name in _ORDINARY and not typed:
        return None
    if not re.fullmatch('[a-zA-Z][a-zA-Z0-9_.:-]{0,47}', name) or re.search('[0-9]{3}', name):
        name = 'Card'
    view = dict(kind='generic', name=re.sub('[_.:-]+', ' ', name).strip().capitalize())
    args = _object(raw)
    if _hidden(args) or _private(args):
        return view
    declared = call if call and ('display' in call or 'card' in call) else args
    return _summary(view, declared)


def _record(row, key, view):
    # Call IDs can themselves be model input. Keep only a deterministic row-local handle.
    ident = f'{row}:{digest(key)[:16]}'
    if view['kind'] in ('image', 'audio', 'video'):
        view['ref'] = ident
    detail = view.pop('_detail', None)
    return dict(row=row, id=ident, **view), detail


def _hidden(call):
    return (any(call.get(k) for k in ('hidden', 'internal', 'withheld', 'model_only')) or
            call.get('display_kind') in ('hidden', 'internal', 'reasoning', 'system', 'internal_notification',
                                         'process_complete', 'async_delegation_complete'))


def records(row, results, scope):
    # Bind the handle to this caller/store/chat and the safe projection, not
    # the whole transcript or a raw argument (possibly a password).
    for item, detail in _calls(row, results):
        rev = digest([scope, item, detail])
        item['revision'] = rev
        if detail:
            item['detail'] = f"{item['row']}.{rev}"
        yield item, detail


def _calls(row, results):
    """One card per call, with same-turn clarify results supplied separately by id."""
    kind = row.get('display_kind')
    envelope = isinstance(kind, str) and kind.endswith('_card')
    if row.get('role') == 'user' and kind == 'plugin_card' and not row.get('_compressed_summary'):
        # Core persists plugin completion cards as notice-bearing user rows.
        # Neither the opaque model-facing content nor any user tool_calls are card fields.
        yield _record(row['id'], ['row'], _view(kind, row.get('display_metadata'), True, None))
        return
    if row.get('role') != 'assistant' or kind is not None and not envelope or row.get('_compressed_summary'):
        return
    calls = row.get('tool_calls') or []
    if not isinstance(calls, list):
        calls = [calls]
    ids = Counter(_text(c.get('id', c.get('tool_call_id'))) for c in calls if isinstance(c, dict))
    for index, value in enumerate(calls[:128]):
        call = value if isinstance(value, dict) else {}
        fn = call.get('function') if isinstance(call.get('function'), dict) else call
        if _hidden(call) or _hidden(fn):
            continue
        name = _text(fn.get('name') or call.get('name') or call.get('tool_name'))
        raw = fn.get('arguments', call.get('arguments', call.get('args', call.get('input'))))
        cid = _text(call.get('id', call.get('tool_call_id')))
        valid = cid and ids[cid] == 1 and len(cid) <= 256
        if _private(call) or _private(fn):
            yield _record(row['id'], cid if valid else index, {'kind': 'private'})
            continue
        typed = any(k in call for k in ('display_kind', 'card', 'display'))
        if name == 'tool_call':
            wrapper = _object(raw)
            if _hidden(wrapper):
                continue
            if _private(wrapper):
                yield _record(row['id'], cid if valid else index, {'kind': 'private'})
                continue
            inner = wrapper.get('calls')
            if isinstance(inner, list) and inner:
                for i, sub in enumerate(inner[:32]):
                    sub = sub if isinstance(sub, dict) else {}
                    if _hidden(sub):
                        continue
                    view = ({'kind': 'private'} if _private(sub) else
                            _view(_text(sub.get('name')), sub.get('arguments'), False, None, sub))
                    if view:
                        yield _record(row['id'], [cid if valid else index, i], view)
                if len(inner) > 32:
                    yield _record(row['id'], [index, 'more'], dict(kind='generic', name='More cards', truncated=True))
                continue
        view = _view(name, raw, typed, results.get(cid) if valid else None, call)
        if view:
            yield _record(row['id'], cid if valid else index, view)
    if len(calls) > 128:
        yield _record(row['id'], ['overflow'], dict(kind='generic', name='More cards', truncated=True))
    if envelope or 'card' in row or 'display' in row:
        declared = row.get('display_metadata') if envelope else row
        yield _record(row['id'], ['row'], _view(kind or 'plugin_card', declared, True, None))
