# Unread sessions

`GET /api/plugins/hermes-hq-push/status` advertises `sessionUnread: true` when the
running Hermes exposes its preview-free session listing and read-only reader.
No version bump or app version comparison is needed.

`GET /api/plugins/hermes-hq-push/sessions/unread?profile=all&offset=0&limit=200`
uses the gateway's normal authenticated plugin route mount. It accepts:

- `profile`: `all` or one served profile; enumeration respects launch-profile isolation.
- `offset`: nonnegative unread-row offset, default 0.
- `limit`: 1–200, default 200.
- `exclude_sources`: the sidebar recents source exclusions (defaults match HQ).

The answer is `{count, sessions, offset, limit, has_more}`. `count` is the exact
all-history count, not the page length. Each row has `id`, `profile`, `unread`,
`last_active` and the available compact list metadata (`title`, `source`,
`started_at`, `last_read_at`, `message_count`, `pinned`, `cwd`, lineage ids).
Rows sort by last activity descending, then profile and id descending. Clients
follow unread offsets until `has_more` is false; a capped page is not a capped total.

Hermes's own listing supplies the read rule and conversation projection:
`last_read_at IS NOT NULL` and projected activity greater than that watermark.
NULL is read; 0 means explicitly marked unread. Compression tips count once,
superseded local segments and ordinary children stay out. Hidden, archived,
`cron_` and cron-source sessions stay out; a pin does not override those rules.
Bot Chats and background-run visibility are further filtered by the app's normal
row rules, just as on its recent page.

This is read-only: `open_persistence_reader(check_drift=True)` never initializes,
migrates, repairs or marks a session. A failed profile read returns 503, not an
incomplete successful count. An unsupported runtime returns 501. No message
previews, prompts, model configs or user identity are returned. The bulk metadata
scan uses `include_preview=False` and `compact_rows=True`; per-profile results are
bounded-cache entries keyed by the gateway's DB/WAL fingerprint and source scope,
so unchanged badge refreshes do not scan again. Changed stores require a metadata
scan; the gateway currently has no native unread predicate.

Fixture tests use an external Hermes checkout on `PYTHONPATH` and disposable
profile DBs: `python -m pytest hermes-hq-push/test_session_unread.py`.
