# Watch API (v1): the Apple Watch without its iPhone

Plain HTTP routes for the Hermes HQ watch app when its iPhone is away (the watch on its own LTE or Wi-Fi), so it can
pick a bot, send into a chat and follow the reply. Phase 1 of hermes-hq-app#1149, from plugin version 0.9.104. The code
is `watch_api.py`; its tests are `test_watch_api.py`.

The routes run inside the Hermes process that owns the chats (`hermes gateway run`, or `hermes serve` with its
gateway) and use that process's own session authority, the same one the app's socket uses. There is no new secret and
no new login: a request signs in the way any dashboard request does (the dashboard's cookie or bearer, a native grant,
Cloudflare Access, or the loopback session token in `X-Hermes-Session-Token`).

## Basics

- Base path: `/api/plugins/hermes-hq-push/watch/v1`.
- Authority-dependent routes (`capabilities`, session `messages`, `state`, `events`) take `?bot=<bot>`.
  This selects the bot's own authority in the gateway process, exactly as `/watch/asks` does. Do not send `profile=`:
  Hermes forwards secondary-profile plugin requests to an isolated host without session authority.
  Legacy `profile=` remains accepted; when both are supplied, `bot` wins inside the plugin (but core can still forward
  a request containing `profile`, so clients must omit it). Unknown/unserved bots never borrow the launch authority.
  Without either selector the answer is 400 `profile_required`.
- Older plugins can ignore `bot` and return `profile_required`, or reject the parameter. Clients treat that as unknown,
  not `authority: false`: keep the iPhone relay and independent `/watch/asks?bot=` discovery, without negative caching.
  A successful capabilities body that omits `authority` is also unknown, not an explicit denial.
- Answers are JSON. A refusal is `{"ok": false, "error": "<reason>"}` with the status in the table below. Hermes's own
  sign-in refusal is `401 {"detail": "Unauthorized"}`, and Hermes's own profile router can answer
  `404 {"detail": "Plugin not found"}` (the plugin is not enabled in that profile) or
  `404 {"detail": "Profile '<name>' does not exist."}`.
- Only the chat's owner gets in. The watch acts as the signed-in person without operator rights, so Hermes's own
  `authorize` admits only that person's own chats (403 `permission_denied` for anyone else's).
- Message text, tokens and cookies are never logged.

## Start-up: `GET /capabilities`

Ask at launch and every few hours. Turn a feature on only when its flag is `true`. A 404 here (an older plugin) or a
`false` flag means: keep relaying through the iPhone.

```json
{"ok": true, "api": 1, "plugin": "0.9.119", "hermes": "1.0.6", "authority": true,
 "features": {"send": true, "steer": true, "events_poll": true, "events_sse": true,
              "approvals": false, "questions": false, "model": false, "reasoning": false, "favorites": false},
 "limits": {"text_max": 16000, "wait_max": 25.0, "queue_max": 512, "streams_per_caller": 2,
            "sse_max_seconds": 300.0, "sse_heartbeat": 15.0}}
```

- `authority` is `false` when no session authority runs in this process: `hermes dashboard` without a gateway, a plugin
  host with `plugins.isolation: host`, or another bot's profile that Hermes serves from its own plugin host. Then
  `send`, `steer`, `events_poll` and `events_sse` are `false`, and those routes answer 503 `authority_unavailable`.
  No feature is offered without authority.
- A flag is also `false` when this Hermes's internals don't match what the plugin checked at start (Hermes's internals
  aren't a public API). Its routes then answer 501 `feature_unavailable`. This includes the consent helpers: if
  consent cannot be checked, both the status probe and capabilities turn every feature off.
- `approvals` and `questions` (0.9.105) are `true` where a session authority runs and this Hermes answers prompts the
  way the plugin checked; their routes are below, outside `/watch/v1`. `model`, `reasoning` and `favorites` are always
  `false`; their routes don't exist yet.

The watch receives its bots and pictures from the iPhone. The unused `/bots` and `/bots/{name}/avatar` routes were
removed in 0.9.118.

## Sending: `POST /sessions/{sid}/messages`

`Content-Type: application/json` is required (otherwise 415); parameters such as `charset=utf-8` are accepted. The body is at most 256 KiB:

```json
{"client_id": "watch-7f3c0a8e-0001", "text": "On my way", "mode": "queue",
 "origin": {"kind": "watch", "name": "Running Watch"}}
```

- `client_id` (required): 8 to 128 characters from `A-Za-z0-9._:-`. Make one per message the person sends and reuse it
  for every retry of that message. The send is idempotent on it (for the same person, bot and chat).
- `text` (required): not blank, at most 16,000 characters (413 `text_too_long`).
- `mode`: `queue` (default), `steer` or `auto`.
  - `queue`: Hermes's own durable queue. The message runs as the chat's next turn, or now if the chat is idle.
  - `steer`: into the running reply, when it can safely get there. Otherwise it is queued (see `fallback_reason`).
  - `auto`: steer only when the chat's own busy mode is `steer` (as the app does). Otherwise it is queued.
- `origin` (default `{"kind": "watch"}`): only `kind: "watch"` exists. `name` is the device's name, or null. A queued
  message reaches the model with the app's own attribution line, `[Sent from HQ on Apple Watch “Name”]` (without the
  name when it is generic, like "Apple Watch", or empty once cleaned). The chat itself shows only `text`. The cleaning
  matches the app's `MessageOrigin` byte for byte (`watch-origin-vectors.json`). A steer goes in as typed, without the
  line, as the app's own steer does.
- `voice` (optional bool): accepted, not used in v1.
- Any other field is 400 `invalid_params`.

The answer is 202. When queued:

```json
{"ok": true, "status": "queued", "admission_id": "5ba612b9...", "sequence": 4, "execution_generation": null,
 "cursor": "ff2ff7b7...:0", "mode": "auto", "fallback": "queue", "fallback_reason": "idle"}
```

`status` is Hermes's own (`queued`, or `started` when it began at once). `fallback` and `fallback_reason` appear only
when `mode` wasn't `queue` and the message was queued instead:

| `fallback_reason` | Why it was queued |
|---|---|
| `idle` | No turn was running: the message is the next turn. |
| `busy_mode` | `auto`, and the chat's busy mode isn't `steer`. |
| `no_open_tool` | A turn runs but has no tool call open. Hermes 0.23 hands a steer to the turn's next model call. While the final answer streams there is no next call, and an app chat's turn would end without the steer. So it is queued, never lost. |
| `not_delivered` | Hermes refused the steer (another turn, the turn ended meanwhile, a worker that can't take one). |
| `already_queued` | A retry of a send that already fell back to the queue: Hermes holds it, and it is never steered as well. |
| `steer_unavailable` | This Hermes has no steer the plugin can use (`features.steer` is false). |

When steered:

```json
{"ok": true, "status": "steered", "execution_generation": 5, "cursor": "ff2ff7b7...:76", "mode": "steer"}
```

`status: "unconfirmed"` means Hermes's agent refused the steer after it may already have reached the turn. It is not
sent again. Show it as "not confirmed" and let the person resend it.

Retries:

- The same `client_id` with the same text, mode and origin returns the same answer from memory for 15 minutes. A
  queued message's retry after that, or after a gateway restart, gets the same `admission_id` back, because Hermes
  keeps the admission. Its `status` is whatever Hermes says now.
- The same `client_id` with different content is 409 `admission_conflict`.
- 504 `send_timeout`: the shared operation exceeded the HTTP wait (20 s). It continues on the same event loop;
  a retry with the same `client_id` awaits it instead of starting another steer or queue fallback. A request
  disconnect also leaves that operation intact. Different chats and client IDs proceed independently.
- Concurrent sends with one `client_id` share one operation, keyed by person, profile and canonical chat.
  At most 512 operations may be pending. Each has a 15-minute lifetime; if still unresolved it is cancelled and
  remembered as 504 `send_timeout` for the normal memo window, never automatically dispatched again within that window.
  Steer deduplication is process-local and bounded: it does not survive restart or expiry of that memo.

`cursor` is the chat's event cursor taken just before the send: poll `events` from it to see this message's turn
start.

## A chat's state: `GET /sessions/{sid}/state`

```json
{"ok": true, "session_id": "local-6c32...", "working": true, "execution_state": "running",
 "execution_generation": 5, "cursor": "ff2ff7b7...:76",
 "admission_id": "ada33501...", "tool": "terminal", "progress_at": 1797120642.62}
```

`admission_id`, `tool` (the newest open tool call) and `progress_at` (time of the turn's last frame, in Unix seconds)
appear only while a turn runs. Use `cursor` to start polling. A chat that doesn't exist (or isn't yours) is 404 or
403. A chat Hermes has to reopen first is reopened as the socket would reopen it.

## Following a reply: `GET /sessions/{sid}/events`

Query: `after=<cursor>` (from `state`, a send's answer, or the last poll), and `wait=<seconds>` (default 20, clamped to
0–25). Without `after`, the request starts from now.

### Long-poll (default)

```json
{"ok": true, "events": [...], "cursor": "ff2ff7b7...:91", "snapshot_required": false}
```

The request answers as soon as there is at least one event, after waiting another 0.25 s for more. With nothing new,
it answers after `wait` with `events: []`. Always poll again from the returned `cursor`. Answers never repeat or skip a
frame: the replay after `after` and the live events are taken together. `"superseded": true` means a newer poll or
stream from you took this one's place (see the limits below).

### SSE

Send `Accept: text/event-stream`. The response starts with `retry: 3000` and a `: cursor <epoch:seq>` comment. Each
event is sent as:

```
id: <epoch>:<seq>
event: <type>
data: {"seq": 82, "type": "delta", "text": "..."}
```

A `: ping` comment comes every 15 s while nothing happens. A stream ends after 300 s, after a gap, after its queue
overflows, or when a newer stream of yours replaces it. Reconnect with `Last-Event-ID` (or `after=`) and the rest is
replayed.

### Event types

| `type` | Fields | Meaning |
|---|---|---|
| `turn.started` | `admission_id`, `execution_generation` | A turn began (its `admission_id` matches your send's). |
| `delta` | `text` | Reply text as it streams. Adjacent deltas are joined into one, carrying the last one's `seq`. |
| `segment` | | The text before a tool line ends here: start a new bubble. |
| `interim` | `text` | Interim text Hermes shows during a turn. |
| `tool` | `phase` (`start`/`done`), `name`, `tool_id`, and `is_error` on `done` | A tool call. No arguments or results are sent. |
| `status` | `kind`, `text` | Hermes's status line. |
| `turn.done` | `admission_id`, `status`, `text`, and optionally `outcome`, `warning`, `truncated`, `error` {`reason`,`title`,`message`,`layer`} | The turn ended. `text` is the whole reply when Hermes sends it, empty when it already went out as deltas (at most 32,000 characters; `truncated: true` beyond that). `status` is `complete`, `cancelled` and so on. |
| `approval.request` / `approval.settled` / `question.request` / `question.settled` | `execution_generation` | An approval or a question is waiting or was answered. Read and answer it with `/watch/asks` (below). |
| `error` | `message` | Hermes reported an error. |
| `gap` | `snapshot_required: true`, `cursor` | The watch missed frames: the cursor is from another epoch (for example Hermes restarted), too old, or the chat was replaced. Reload the chat (its messages and `state`), then poll from this `cursor`. |

Cursors are `<epoch>:<seq>`. The epoch changes when Hermes restarts a chat's sequence, which includes every gateway
restart. A malformed cursor is 400 `invalid_cursor`; an unknown or old one answers a `gap`.

### Limits

- Each person can have 2 open polls or streams per chat. A third closes that person's oldest (answered with
  `superseded`), which helps a watch that reconnects.
- A chat can have 8 open polls or streams in total. Past that, 429 `too_many_streams`.
  SSE checks capacity before returning its response, but reserves only when its generator starts.
  Concurrent openings can race after the precheck; the losing stream then closes after headers.
  Reserving in the route alone would leak if the response is abandoned before iteration: generator
  `finally` and response background callbacks do not guarantee cleanup on that path. No hard pre-header
  reservation guarantee is made here.
- One request holds at most 512 frames. Past that it stops listening and answers what it has (the stream ends), and
  the next request replays the rest from Hermes.
- Listening never slows a turn down. The listener only appends to its own bounded queue, and a closed request stops
  listening at once.

## Questions and approvals: `GET /watch/asks` and `POST /watch/asks/{id}` (0.9.105)

The bot's questions (`clarify`) and command approvals a chat waits on, answered from the watch. Base path
`/api/plugins/hermes-hq-push/watch` (no `/v1`). Both take `?session=<chat id>` and `?bot=<profile>`:

- `bot` names the chat's bot. Use it rather than `profile`: Hermes sends a plugin request whose `?profile=` is another
  bot to that bot's own plugin host, where no session authority runs. `bot` keeps the request in the gateway's own
  process, which runs every bot's chats. `?profile=` still works for the bot Hermes was started for.
- Sign-in, ownership and refusals are as for `/watch/v1`: the dashboard's own sign-in, and only the chat's owner.

`GET /watch/asks?session=<sid>&bot=<profile>` reads Hermes's own list of what the running turn waits on (the same list
an iPhone gets when it opens the chat). It never joins the chat, so polling it every few seconds is fine. Nothing
waiting, or no turn running, is an empty list.

```json
{"ok": true, "session_id": "<sid>", "working": true, "asks": [
  {"id": "c-1a2b3c", "kind": "question", "question": "Which trail should I plan for?",
   "choices": ["The shorter loop", "The ridge path"], "multi_select": false, "allows_text": true, "timeout_s": 600},
  {"id": "9f8e7d", "kind": "approval", "command": "rm -rf ./build", "whole_command": true,
   "description": "recursive delete", "summary": "rm -rf ./build", "choices": ["once", "session", "always", "deny"],
   "edit": false}]}
```

- A question's `choices` may be empty (an open question). `allows_text` is always `true`: the person may answer in
  their own words. With `multi_select`, send the picked choices as a JSON array in the string
  (`"[\"Friday\",\"Sunday\"]"`), as the iPhone does: Hermes reads any other text as one typed answer.
- A question asked in a turn the iPhone or the Mac sent (`clarify_batch`) waits as one request for the whole
  clarify call, one question or several. It is listed one question at a time, in order, with the id
  `<request id>:<question id>` and `"batch": {"index": 1, "of": 3}`. Answer it like any question: the answer is
  Hermes's own `clarify.lock` under its own rule for who may settle (`may_settle`). The next question is listed after
  it, and the answer to the last one settles the request, so the card goes from the iPhone and the Mac too
  (`request.cancel`). A question somebody already answered is 410 `ask_gone`.
- A card that is not a command carries Hermes's own `approval_kind` (`schedule`, `schedule_edit`...). A schedule card
  that lists several jobs carries `jobs` (`[{"index", "name"}]`) and its `choices` is only `["deny"]`: allowing it
  means choosing which jobs to save, which the watch cannot show. Allowing it anyway is 422 `jobs_need_iphone`.
- An approval's `choices` are the ones Hermes offers for it, restricted to what the API sends whole.
  A file edit (`edit: true`) is always `whole_command: false` and deny-only: the diff is not sent.
  Any allow (`once`, `session`, `always`, or `decision: approve`) is 422 `edit_needs_iphone`, including a direct
  POST without a prior listing. The current and previous watch clients additionally make edits review-only;
  this API change does not enable a Deny button in those clients.
- Missing, non-string, empty or blank commands are not listed; answering one is 422 `invalid_command`.
- `summary` is the command's first line, at most 140 characters, for a card's title.
- A command longer than 8,000 characters or a description longer than 1,000 characters is cut; `whole_command` is
  `false`, and `choices` is only `["deny"]`: the
  watch never approves something it couldn't show.
- `timeout_s`, when there, is how long Hermes waits in all before it gives up on the prompt.

`POST /watch/asks/{id}?session=<sid>&bot=<profile>` with a JSON body of exactly one of:

| Body | For | Meaning |
|---|---|---|
| `{"answer": "<text>"}` | a question | A choice's words, or the person's own (at most 16,000 characters). `""` skips the question. |
| `{"choice": "once" \| "session" \| "always" \| "deny"}` | an approval | One of the approval's `choices`. |
| `{"decision": "approve" \| "deny"}` | an approval | Short for `once` / `deny`. |

It answers exactly as the iPhone's `clarify.respond` / `approval.respond` do: through Hermes's own
`SessionAuthority.respond` as a subscriber of the chat that may answer but not send, steer or stop. Hermes wakes the
waiting turn and publishes `approval.settled` / `clarify.settled`, so the card goes from the iPhone too.

- 200 `{"ok": true, "status": "resolved", "id": "<id>", "kind": "question" | "approval"}`.
- The same answer again (a retry after a lost reply) is 200 with `"replayed": true` for 15 minutes.
- 409 `already_answered`: the watch answered it otherwise just before.
- 410 `ask_gone`: it isn't waiting any more (answered on the iPhone, timed out, or the turn ended). Drop the card.
- 400 `wrong_kind` (an `answer` for an approval or a `choice` for a question), `invalid_choice` (not one Hermes
  offers), `invalid_params`; 413 `text_too_long`; 422 `command_too_long` (approving a cut command).
- A plugin older than 0.9.105 answers 404 (no such route): show no cards, as before.

## Errors

| Status | `error` |
|---|---|
| 400 | `invalid_params`, `invalid_profile`, `profile_required`, `invalid_cursor`, `wrong_kind`, `invalid_choice` |
| 401 | `unauthorized` (also Hermes's own `{"detail": "Unauthorized"}`) |
| 403 | `permission_denied` (another person's chat), `profile_mismatch` |
| 404 | `not_found`, `profile_not_found` |
| 409 | `admission_conflict`, `stale_generation`, `runtime_draining`, `already_answered`, and other refusals Hermes's store names |
| 410 | `ask_gone` |
| 413 | `text_too_long`, `body_too_large` |
| 415 | `unsupported_media_type` |
| 422 | `command_too_long`, `edit_needs_iphone`, `invalid_command`, `jobs_need_iphone` |
| 429 | `too_many_streams` |
| 500 | `internal_error` (logged with the route and the exception type only) |
| 501 | `feature_unavailable` |
| 503 | `authority_unavailable`, `storage_unavailable`, `runtime_retired` |
| 504 | `send_timeout` |

## Where it works, and where it doesn't

- **The bot Hermes was started for** (the launch profile, usually `default`): everything in v1.
- **Another served bot on the same Hermes (1.0.2/1.0.5):** use `?bot=<bot>` on capabilities, send,
  state, events and asks. The gateway selects that bot's own authority, requires the target profile's
  plugin consent (403 `plugin_consent_withheld` if disabled/not enabled). Names are literal, including `current`;
  on an older core without literal-name scoping, that alias (any letter case) is refused as `feature_unavailable`.
  The API accepts only owned LOCAL
  Bot Chat sessions (`same_owner`, never operator access to arbitrary routed sessions). Unknown or
  unserved bots never fall back to the launch authority. `?profile=<bot>` still forwards to an isolated
  plugin host without authority and is not an alternative for chat routes.
- **`hermes dashboard` alone** (no gateway in that process): `authority: false`, so keep relaying through the iPhone.
