"""Bounded ordinary history. Imported by file (the dashboard plugin isn't a package)."""
import importlib.util
import inspect
import re
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import JSONResponse


def _load(name):
    spec = importlib.util.spec_from_file_location('hermes_hq_' + name, Path(__file__).with_name(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


projection = _load('watch_projection')
cards = _load('watch_cards')
SCAN = 64
OVERLAP = 32
PREVIEW = 1600
CHUNK = 12000
PAGE_BYTES = 96000
_REV = r'[0-9a-f]{24}'
_BEFORE = re.compile(rf'({_REV})\.b([0-9]{{1,10}})\.([0-9]{{1,5}})')
_MORE = re.compile(rf'({_REV})\.m([1-9][0-9]{{0,18}})\.([0-9]{{1,10}})')
_CARD = re.compile(rf'([1-9][0-9]{{0,18}})\.({_REV})')


def supported():
    from hermes_cli.web_routers import sessions
    from persistence.conversation.messages import MessageRepository, TranscriptRead, TranscriptView
    inspect.signature(sessions._with_db).bind('bot', None, read_only=True)
    inspect.signature(sessions._history_session_id).bind(None, 'sid', 'bot')
    inspect.signature(sessions._project_for_display).bind([], home=None, inline_images=False)
    inspect.signature(MessageRepository.conversation_revision).bind(None, 'sid', include_lineage=True, view=TranscriptView.ACTIVE)
    inspect.signature(MessageRepository.read_transcript_page).bind(None, 'sid', _request(0, 1))
    inspect.signature(MessageRepository.read_display_message).bind(None, 'sid', 1, include_lineage=True)
    return inspect.iscoroutinefunction(sessions._on_transcript_pool) and callable(MessageRepository.read_snapshot)


def _request(offset, count):
    from persistence.conversation.messages import TranscriptRead, TranscriptView
    # Preserve the active transcript view, including compression lineage.
    return TranscriptRead(view=TranscriptView.ACTIVE, latest=True, limit=count, offset=offset,
                          include_lineage=True, omit_tool_outputs=True)


def params(query, error):
    if len(query.multi_items()) != len(query) or set(query) - {'bot', 'profile', 'limit', 'before', 'after', 'more', 'card'}:
        raise error('invalid_params')
    limit = query.get('limit', '30')
    if not re.fullmatch('[1-9][0-9]?', limit) or int(limit) > 30:
        raise error('invalid_params')
    if sum(k in query for k in ('before', 'after', 'more', 'card')) > 1:
        raise error('invalid_params')
    for key, pattern in [('after', _REV), ('before', _BEFORE), ('more', _MORE)]:
        if key in query and not re.fullmatch(pattern, query[key]):
            raise error('invalid_cursor')
    return (int(limit), query.get('after'), _BEFORE.fullmatch(query.get('before', '')),
            _MORE.fullmatch(query.get('more', '')), query.get('card'))


def _read(authority, bot, sid, subject, options, error):
    from gateway.owner_identity import same_owner
    from hermes_cli.web_routers.sessions import _history_session_id, _with_db
    from persistence.conversation.messages import TranscriptView
    from persistence.core.conventions import RowVisibility
    _, after, before, more, card = options
    expected = authority.persistence
    home = expected.scope.profile_dir
    instance = expected.state_meta.get('store_instance_id')
    original = expected.sessions.get(sid)
    if not original or not instance:
        raise error('storage_unavailable')
    _, expected_target = _history_session_id(expected, sid, bot)

    def read(store):
        if store.scope.profile_dir != home or store.state_meta.get('store_instance_id') != instance:
            raise error('profile_mismatch')
        with store.messages.read_snapshot() as check:
            _, target = _history_session_id(store, sid, bot)
            if target != expected_target or store.sessions.get(sid).started_at != original.started_at:
                raise error('profile_mismatch')
            state = store.messages.conversation_revision(target, include_lineage=True, view=TranscriptView.ACTIVE)
            for segment in state.lineage_ids:
                record = store.sessions.get(segment)
                if not record or record.profile_name not in (None, bot) or record.archived:
                    raise error('profile_mismatch')
                if record.user_id and not same_owner(record.user_id, subject):
                    raise error('permission_denied')
            scope = cards.digest(['watch-history-3', instance, bot, sid, subject, original.started_at])
            revision = cards.digest([scope, target, state.as_tuple()])
            if before and before[1] != revision:
                raise error('stale_cursor', 409)
            offset = int(before[2]) if before else 0
            if before and offset >= state.active_count:
                raise error('invalid_cursor')
            page = None
            overlap = min(OVERLAP, offset) if before else 0
            if card is not None or more:
                # Direct lookup avoids offset drift even after thousands of appends.
                # Core's DISPLAY includes archived rows; require ACTIVE as on the page.
                token = _CARD.fullmatch(card) if card is not None else more
                if not token:
                    raise error('not_found', 404)
                row_id = int(token[1] if card is not None else token[2])
                if row_id >= 2**63:
                    raise error('invalid_cursor')
                page = store.messages.read_display_message(target, row_id, include_lineage=True)
                if not page or page.visibility is not RowVisibility.ACTIVE or page.session_id not in state.lineage_ids:
                    raise error('stale' if card is not None else 'stale_cursor', 409)
            elif after != revision:
                page = store.messages.read_transcript_page(target, _request(offset-overlap, SCAN+overlap))
            if not check():
                return None
            return revision, page, offset, overlap, home, scope

    def consistent_read(store):
        # Read-only SQLite handles can have no pinned reader. A write anywhere
        # in that store then breaks consistency. Retry only single-row requests,
        # from the ownership checks down, never serving a torn read or looping.
        for _ in range(3 if card is not None or more else 1):
            value = read(store)
            if value is not None:
                return value
        raise error('storage_unavailable')
    return _with_db(bot, consistent_read, read_only=True)


def _display(rows, home):
    """Keep the physical visibility gate, even when core unwraps a hidden carrier.

    Never send calls into core's label builder. Its typed_ask fallback can replace a
    whole mixed queue with its first line. Keep that proof for the complete-frame
    parser instead. Only text parts enter core, never model-facing images or results.
    """
    from hermes_cli.web_routers.sessions import _project_for_display
    source = {}
    inputs = []
    for row in rows:
        if row.get('role') not in ('assistant', 'user') or projection.suppressed(row):
            continue
        meta = projection.metadata(row)
        content = row.get('content')
        if isinstance(content, list):
            content = [p for p in content if isinstance(p, dict) and p.get('type', 'text') == 'text'
                       and isinstance(p.get('text'), str)]
        elif not isinstance(content, str):
            content = ''
        source[row['id']] = row
        inputs.append(dict(row, content=content, tool_calls=None,
                           display_metadata={k: v for k, v in meta.items() if k != 'typed_ask'}))
    shown = {}
    for item in _project_for_display(inputs, home=home, inline_images=False):
        raw = source[item['id']]
        if projection.suppressed(item) or raw.get('display_kind') and raw['display_kind'] != item.get('display_kind'):
            continue
        if item.get('display_kind') == 'hidden':
            continue
        result = dict(item, tool_calls=raw.get('tool_calls'), display_metadata=raw.get('display_metadata'))
        if isinstance(raw.get('content'), list) and 'display_content' not in result:
            result['content'] = raw['content']
        shown[item['id']] = result
    return shown


def _items(row, results, scope):
    if not ('card' in row or 'display' in row):
        text, pending = projection.words(row)
        if text:
            ident = row['id']
            item = dict(row=ident, id=str(ident), kind=row['role'], text=text[:PREVIEW])
            if row['role'] == 'user':
                item.update(projection.submissions(row))
                if pending:
                    item['project'] = True
            if len(text) > PREVIEW:
                rev = cards.digest([scope, ident, row['role'], text, pending])
                item.update(truncated=True, more=f'{rev}.m{ident}.{PREVIEW}')
            yield item
    for item, _ in cards.records(row, results, scope):
        yield item


def _single(raw, home, scope, more, card, error):
    row = _display([raw], home).get(raw['id'])
    if card is not None:
        if row:
            for item, detail in cards.records(row, {}, scope):
                if not detail and card == f"{item['row']}.{item['revision']}":
                    raise error('not_found', 404)
                if item.get('detail') == card and detail:
                    result = dict(ok=True, id=item['id'], revision=item['revision'], kind=item['kind'],
                                  card=detail[0], truncated=detail[1])
                    if item.get('redacted'):
                        result['redacted'] = True
                    return result
        raise error('stale', 409)
    if not row or 'card' in row or 'display' in row:
        raise error('stale_cursor', 409)
    text, pending = projection.words(row)
    if not text or cards.digest([scope, row['id'], row['role'], text, pending]) != more[1]:
        raise error('stale_cursor', 409)
    start = int(more[3])
    if not PREVIEW <= start < len(text) or (start-PREVIEW) % CHUNK:
        raise error('invalid_cursor')
    end = start + CHUNK
    token = f'{more[1]}.m{row["id"]}.{end}' if end < len(text) else None
    return dict(ok=True, id=str(row['id']), text=text[start:end], more=token)


def _page(sid, options, revision, page, offset, overlap, home, scope, error):
    limit, _, before, more, card = options
    if page is None:
        return {'ok': True, 'changed': False}
    if more or card is not None:
        return _single(page.as_wire_row(), home, scope, more, card, error)
    rows = [r.as_wire_row() for r in reversed(page.rows)]
    shown = _display(rows[overlap:], home)

    # Results follow their call. Walk back from newest and forget them at every
    # turn boundary, including hidden turns. Never join on question text.
    results = {}
    items = []
    budget = PAGE_BYTES
    skip = int(before[3]) if before else 0
    def finish(cursor):
        return dict(ok=True, changed=True, session_id=sid, revision=revision, items=items[::-1], before=cursor)
    for index, raw in enumerate(rows):
        pos = offset + index - overlap
        if raw['role'] == 'tool':
            cid = raw.get('tool_call_id')
            if (isinstance(cid, str) and cid and raw.get('tool_name') in ('clarify', None, '')
                    and not raw.get('display_kind') and not projection.suppressed(raw)):
                results[cid] = raw.get('content') if cid not in results else None
            continue
        row = shown.get(raw['id'])
        if row and index >= overlap:
            group = list(_items(row, results, scope))
            if skip > len(group):
                raise error('invalid_cursor')
            for n, item in enumerate(reversed(group)):
                if n < skip:
                    continue
                size = len(JSONResponse(item).body) + 1
                if len(items) == limit or size > budget:
                    return finish(f'{revision}.b{pos}.{n}')
                items.append(item)
                budget -= size
            skip = 0
        results.clear()
    return finish(f'{revision}.b{offset+len(rows)-overlap}.0' if page.has_more else None)


def response(authority, bot, sid, subject, options, error):
    try:
        result = _read(authority, bot, sid, subject, options, error)
    except HTTPException as exc:
        reason = {403: 'permission_denied', 404: 'not_found'}.get(exc.status_code, 'storage_unavailable')
        raise error(reason) from None
    payload = _page(sid, options, *result, error)
    return JSONResponse(payload, headers={'Cache-Control': 'no-store'})
