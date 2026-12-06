"""Read-only unread membership, independent of the sidebar's recent-page window.

Use Hermes's listing projection (compression tips, local lineages, hidden/child
rules) and its computed unread flag, not an approximation over raw sessions.
Bulk scans skip message previews and system prompts. No migrations or writes.
"""
import importlib
import inspect
import threading
from collections import OrderedDict

MAX_PAGE = 200
RECENTS_EXCLUDE = 'acp,cron,kanban,oneshot,subagent,telegram,discord,slack,mattermost,matrix,signal,whatsapp,bluebubbles,photon,homeassistant,email,sms,webhook,api_server,weixin,wecom,qqbot,yuanbao,dingtalk,feishu'
_cache = OrderedDict()
_lock = threading.Lock()


def runtime():
    profiles = importlib.import_module('hermes_cli.web_routers.profiles')
    assembly = importlib.import_module('persistence_assembly')
    sessions = importlib.import_module('persistence.conversation.sessions')
    # Older stores cannot skip previews. Do not advertise a bulk scan on them.
    if 'include_preview' not in inspect.signature(sessions.SessionRepository.list_sessions).parameters:
        raise ImportError('bulk membership listing unavailable')
    return profiles, assembly, sessions


def supported():
    try:
        runtime()
        return True
    except (ImportError, AttributeError):
        return False


def _profile_rows(name, home, profiles, assembly, sessions, excluded):
    path = profiles._profile_state_db(home)
    if path is None:
        raise RuntimeError('profile store unavailable')
    if not path.exists():
        return []
    subagents, exclude = profiles.subagent_listing_scope(home, exclude_sources=list(excluded))
    key = (name, str(path), profiles._sidebar_db_fingerprint(path), tuple(exclude or ()), subagents)
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    # Unlike the browse-open helper, this reader never reconciles schema drift.
    with assembly.open_persistence_reader(path, check_drift=True) as store:
        store.ready()
        query = sessions.SessionQuery(exclude_sources=tuple(exclude or ()), min_message_count=1,
                                      include_pinned=True, order=sessions.SessionOrder.LAST_ACTIVE,
                                      include_subagents=subagents)
        entries = store.sessions.list_sessions(query, sessions.SessionWindow(limit=None),
                                               compact_rows=True, include_preview=False)
        rows = []
        seen = set()
        for entry in entries:
            row = entry.as_list_row()
            sid = row['id']
            # Pins survive the sidebar's page window, but not Archive or Hide.
            if (sid in seen or not row.get('unread') or row.get('hidden') or row.get('archived')
                    or sid.startswith('cron_') or row.get('source') == 'cron'):
                continue
            seen.add(sid)
            # No prompt/model config, user identity or transcript in this endpoint.
            keep = ('id', 'title', 'source', 'started_at', 'last_active', 'last_read_at',
                    'message_count', 'pinned', 'unread', 'cwd', '_lineage_root_id', '_lineage_ids')
            rows.append({**{k: row[k] for k in keep if k in row}, 'profile': name})
    with _lock:
        _cache[key] = rows
        while len(_cache) > 64:
            _cache.popitem(last=False)
    return rows


def unread_sessions(profile='all', offset=0, limit=MAX_PAGE, exclude_sources=RECENTS_EXCLUDE):
    profiles, assembly, sessions = runtime()
    targets = profiles._scoped_profile_targets('HQ unread sessions', profile)
    excluded = tuple(s.strip() for s in exclude_sources.split(',') if s.strip())
    rows = []
    for name, home in targets:
        rows.extend(_profile_rows(name, home, profiles, assembly, sessions, excluded))
    rows.sort(key=lambda r: (r.get('last_active') or r.get('started_at') or 0, r['profile'], r['id']), reverse=True)
    return {'count': len(rows), 'sessions': rows[offset:offset + limit], 'offset': offset,
            'limit': limit, 'has_more': offset + limit < len(rows)}
