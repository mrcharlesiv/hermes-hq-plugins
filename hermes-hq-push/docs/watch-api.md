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
- Authority-dependent routes (`capabilities`, session `history`, `messages`, `state`, `events`) take `?bot=<bot>`.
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
- Target consent uses literal profile names (including `current`) and that profile's discovered metadata. On a
  secondary-profile cache miss it uses core's rate-limited rescan, preserving install-directory aliases and disable
  policy. If metadata is still missing, chat routes refuse with 501 `feature_unavailable`; capabilities offer nothing.
- Message text, tokens and cookies are never logged.

## Start-up: `GET /capabilities`

Ask at launch and every few hours. Turn a feature on only when its flag is `true`. A 404 here (an older plugin) or a
`false` flag means: keep relaying through the iPhone.

```json
{"ok": true, "api": 1, "plugin": "0.9.125", "hermes": "1.0.6", "authority": true,
 "features": {"send": true, "steer": false, "events_poll": true, "events_sse": true, "history": true,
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

## Reading a chat: `GET /sessions/{sid}/history?bot=default&limit=30`

This uses the dashboard's existing sign-in. Use it only with `features.history: true`.
Otherwise keep using the existing core messages route. A permission error is not a reason to try another route.
History checks the selected bot's consent and the signed-in person's ownership of the local chat on every read,
including refreshes and long messages. This GET cannot submit, answer, approve, or grant access to anything.

Ask once, without a separate last-row probe. `limit` is 1–30 **visible items**, default 30. A reply can be shorter
when it hits the scan or byte limit. Example:

```json
{"ok":true,"session_id":"local-demo","revision":"0123456789abcdef01234567","changed":true,
 "items":[{"row":1,"id":"1","kind":"user","text":"Ready?"},
          {"row":2,"id":"2","kind":"assistant","text":"Yes."}],"before":null}
```

Keep the order given (oldest first). Store the revision with the gateway, account, bot and canonical chat.
Treat every cursor as an opaque string. Use at most one of these parameters, always with the same bot and chat:

* `before` gets the next older page. Prepend it. Follow the returned `before` even on an empty page until you have
  enough to show or `before` is null. A read scans at most 64 new transcript rows, plus up to 32 newer rows to pair
  a question with its answer. The item budget is 96,000 uncompressed JSON bytes, excluding the page envelope.
* `after` takes the last **revision**, not a row ID. An unchanged chat returns just `{"ok":true,"changed":false}`.
  Otherwise replace the entire cached history with the newest page and get older pages again as needed. This also
  removes words that were edited, hidden or deleted below the newest page. Hidden writes can invalidate the revision too.
* `more` reads the next part of one long message. Append `text` in `{"ok":true,"id":"2","text":"last part","more":null}`;
  repeat with the new `more` until null. The first 1,600 Unicode scalars are in the page; later parts are up to 12,000.
  New messages do not interrupt this read. A changed or removed message, or an older page from a different snapshot,
  gives 409 `stale_cursor`. Restart at the latest page. Bad parameters or cursors give 400 `invalid_params` or
  `invalid_cursor`. Errors use the usual `ok:false,error`.
* `card` opens one card. Pass its `detail` string, not its ID. See below.

Every item has an integer `row`, a string `id` and `kind`. A row can give both words and several cards. Use the ID,
not the text, to tell them apart. `user` and `assistant` have `text` and, when cut, `truncated:true` and `more`.
A user item may include `submission_id` and/or `submission_ids` for exact outbox matches. Never strip final words
again. If `project:true`, the server lacked proof for a possible wrapper. Keep the literal words unless the watch
has matching local evidence (such as an exact Auto receipt or the first user row of a known thread). Reassemble
all parts before checking. The fictional `watch-history-vectors.json` gives input rows and expected words.

All other items have their own `revision`. They are summaries, not live controls. `truncated:true` on a card means
some display fields or entries were cut; there is no way here to request the underlying call or result.

* `question` has up to eight `questions` with `question` (360 characters) and, when settled, `answer` (500) or
  `status` (`answered`, `skipped`, `timed_out`, `cancelled`, `unanswered`). For an ordinary question, the watch's
  `WatchAsked` list checks the whole question, never the answer. A match keeps the question but replaces a supplied
  answer with `status:answered` (“Answered.”). Other questions in the same card keep their own answers. A typed
  private request still has no words. `asking:true` means no paired result was found,
  not that a live prompt exists. Only a matching stored clarify result can supply an answer.
* `show_products`, `show_flights`, `show_hotels` have `entries` (up to three). Products: `title`, `store`, `rating`,
  `price`, `currency`. Flights: `origin`, `destination`, `depart_time`, `arrive_time`, `airline`, `duration`,
  `flight_number`, `stops`, `price`, `currency`. Hotels: `name`, `neighborhood`, `rating`, `price_per_night`,
  `currency`. Prices, ratings and stops are numbers. No purchase links or images are fetched.
* `order_card`, `draft_message`, `notify_message` (including alert aliases), `tasks_offer`, `goals_offer`,
  `proactive_task_deck`, `ask_to_act` and `plugin_card` have a short `title`.
* `image`, `video` and `audio` have a `ref` to the stored call, not a file, URL or media permission. Unknown cards
  have `kind:generic` and a readable `name`. `private` has no content: never show credentials, codes or payment data.

Tool output, call arguments, raw metadata, reasoning, system and hidden rows, silent replies, background and
teammate notices stay out of the reply. A proved human part of a mixed queue still appears. No extra listener,
subscription, database migration or cache is required.
Stored failures and stops show a short caption, not the provider error or a list of tools.

### Opening one card

Look for `lead` (one line, at most 80 characters), `count` (total before clipping, when greater than one) and
`detail` (an opaque string). These are optional. The lead can name the store and total, the app and sender, the
recipient, or the list or goal. It never includes a message preview. No `detail`? Use just the summary. If present,
wait until the person taps. Then ask once, for example `GET /sessions/local-demo/history?bot=default&card=…`:

```json
{"ok":true,"id":"7:example","revision":"example","kind":"draft_message",
 "card":{"channel":"Mail","recipient":"Ivy","subject":"Lunch","body":"See you at noon."},"truncated":false}
```

Match `id`, `kind` and the **item's** `revision`, not the page revision. New messages do not invalidate this
read. The server looks up one active row in the authorized chat, checks the same display rules again and matches
the call and its display fields. A changed or removed card gives 409 `stale`: refresh the chat. A request without
a card handle gives 404 `not_found`. A handle grants no permission. Never send, buy, accept or approve from history.
Reuse a result only for the same gateway, sign-in, bot, chat, ID and revision. Keep drafts and alerts in memory
only: no logs, snapshots, Handoff or chat-list previews. Responses are `no-store`.

`card` fields are optional. Limits below count Unicode scalars. `truncated` in the reply refers to the detail,
not the page. The plugin checks each whole display field before clipping it. Recognized values become `•••`;
other words stay. The page item and the detail reply then carry `redacted:true`. For example, “Your code is
482913” becomes “Your code is •••”, but “Please review the code” stays as written. The same applies in Polish.

This covers 13–19 digit card numbers that pass Luhn, codes with a digit beside a code label, password and token
assignments, Bearer values, data URLs and thinking blocks. A postal code, product ID or order number is not a
credential. The plugin checks image links separately: HTTPS with a host, no user information, up to 1,024 characters.
Numbers and words in the image path or query are not message text. `watch-redaction-vectors.json` gives the examples
and the exact question vocabulary. Keep these rules separate from private tool types.

* Products, hotels and flights: `entries` as above, up to 24. Products and hotels can add `image`, an HTTPS URL
  without user information (up to 1,024). The watch loads it, not the plugin. Flights can add `trip` on the card
  for dates, and up to eight `segments` per flight with `origin`, `destination`, `depart_time`, `arrive_time`
  and `flight_number`. The page still shows three entries at most.
* Orders: `state:review` means a proposal, not proof of purchase. `store`, `total`, `currency`, `delivery`,
  up to 24 `items` with `name`, `quantity`, `price`. No address, payment method, approval link or checkout URL.
* Alerts: `app`, `from`, `where`, `when`, `body` (4,000) and `note` (1,000). Drafts: `channel`, `recipient`,
  `subject` and `body` (8,000). No thread, copies or reply actions.
* Task, goal and deck offers: `title`, up to 50 `items` with `title`, `when` and Boolean `done` when known.
  Milestones come before tasks. These describe the offer, not the board today. A reference alone cannot authorize
  a lookup in a shared task list. Moves supplied only as IDs count toward the total but have no words and set
  `truncated`. Decks carry the titles directly. IDs and automation instructions are never shown.
* Generated media: `name` and optional numeric `duration` in seconds from the call. No prompts, paths or previews.
* Decisions: question as `title` and what happens next as `text`, never choices or grants. Plugin and unknown
  cards: `title` and `text` only when declared for display. Otherwise keep the name. Private items never open.

`watch-detail-vectors.json` gives fictional tool names, stored arguments and expected `card` objects, in that order.

## Sending: `POST /sessions/{sid}/messages`

`Content-Type: application/json` is required (otherwise 415); parameters such as `charset=utf-8` are accepted. The body is at most 256 KiB:

```json
{"client_id": "watch-7f3c0a8e-0001", "text": "On my way", "mode": "queue",
 "origin": {"kind": "watch", "name": "Running Watch"}}
```

- `client_id` (required): 8 to 128 characters from `A-Za-z0-9._:-`. Make one per message the person sends and reuse it
  for every retry of that message. The send is idempotent on it (for the same person, bot and chat).
- `text` (required): not blank, at most 16,000 characters (413 `text_too_long`).
- `mode`: `queue` (default), `steer` or `auto`. Every mode uses Hermes's own durable queue: the message runs
  as the chat's next turn, or now if the chat is idle. `steer` and `auto` are compatibility spellings only;
  the response includes `fallback: "queue"` and `fallback_reason: "steer_unavailable"`. `features.steer` is always false.
- `origin` (default `{"kind": "watch"}`): only `kind: "watch"` exists. `name` is the device's name, or null. A queued
  message reaches the model with the app's own attribution line, `[Sent from HQ on Apple Watch “Name”]` (without the
  name when it is generic, like "Apple Watch", or empty once cleaned). The chat itself shows only `text`. The cleaning
  matches the app's `MessageOrigin` byte for byte (`watch-origin-vectors.json`).
- `voice` (optional bool): accepted, not used in v1.
- Any other field is 400 `invalid_params`.

The answer is 202. When queued:

```json
{"ok": true, "status": "queued", "admission_id": "5ba612b9...", "sequence": 4, "execution_generation": null,
 "cursor": "ff2ff7b7...:0", "mode": "auto", "fallback": "queue", "fallback_reason": "steer_unavailable"}
```

`status` is Hermes's own (`queued` or `started`; a retry can also be `unknown` or `terminal`). Success means
admitted, not executed: a non-empty `admission_id` must name the durable submission. A pre-admission cancellation
(`terminal` / `cancelled` with an empty ID) answers 409 `send_cancelled`, not success. The watch treats this typed
4xx as not sent, rather than retrying or relaying it through the iPhone. An invalid receipt answers 500 `internal_error`.

Retries:

- Hermes owns deduplication: `request_id: hq-watch:<client_id>`, scoped to the same person, bot and canonical chat.
  The same ID and payload returns the same admission, including after a restart; its status and cursor may change.
  There is no plugin send memo or in-flight registry.
- The same `client_id` with different durable content is 409 `admission_conflict`, as core returns it. The original
  `mode` is echoed but is not part of the durable payload: changing only between accepted modes cannot create a send.
- Submission starts inside the HTTP request's owner scope after authorization and a fresh consent check. Owner
  preparation and authorization are not detached. There is no direct steer or later queue fallback.
- 504 `send_timeout`: at most 20 seconds waiting for the individual shielded core submit. Only that already-started
  operation can finish after HTTP timeout/cancellation. A slow store commit can still succeed; retry the same ID.
  A `TimeoutError` raised by the store also answers 504 and stays retryable, with no remembered timeout.
- Concurrent retries each call core submit, which serializes and deduplicates admission. Different IDs/chats are independent.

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
  A connector approval carrying an `effect` is also `whole_command: false` and deny-only: recipients/account are not
  sent by this API. Any allow, including a direct POST or `decision: approve`, is 422 `effect_needs_iphone`.
  The rule tests presence of `effect` or `edit`, not whether its value is truthy. Review these on the iPhone.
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

## Full request review (additive, unreleased)

The legacy listing and unversioned POST above are unchanged. Today's watch therefore remains conservative with this plugin; the new watch also retains those conservative rules against plugin 0.9.124.

`GET /watch/asks?session=<sid>&bot=<profile>&review=true` adds, per request:

- `revision`: an opaque 64-character revision binding the prompt id, execution generation, all decision-bearing text, choices, kind, jobs, edit and effect. A timeout countdown does not change it.
- `execution_generation`: the owning turn generation.
- `lengths`: full Unicode-scalar counts for `command` and `description`, or `question` and each entry in `choices`.
- `complete`: corresponding booleans (an array for `choices`), including at exact legacy boundaries. A client must use these flags, not guess from lengths.
- `reviewable`: whether all readable text of this one request fits the review ceiling.

The list keeps its original previews and deny-only decisions. To read the rest, use `GET /watch/asks/{id}?session=<sid>&bot=<profile>&revision=<revision>`. It returns `{ok, session_id, ask}`; `ask` has the same metadata and full literal text and offered decisions. It reads no other request and does not subscribe. The same sign-in, plugin-consent and LOCAL owner checks apply. A replacement, changed content or generation is 409 `stale_generation`, and a settled request is 410 `ask_gone`. The client must discard a late result after its local owner, request incarnation, foreground state or selection changed.

A decision on this wire is the original one-field JSON body with `&revision=<revision>` on POST. The server rechecks the revision against the pending prompt, never guesses a generation, and accepts allows only if this API can show the entire request. Repeated exact answers replay only the receipt, never the action. The client must not automatically repeat a decision whose answer was lost.

The ceiling is **1,048,576 Unicode scalars total per request**, counting the command, description, question and choices. It is intentionally much higher than an ordinary scheduling prompt; Hermes has no single model-independent maximum prompt size, so this is not advertised as exceeding every possible model context. Only one selected request's full text travels over LTE, not every request on each list poll. Above the ceiling the endpoint retains bounded previews, explicit incomplete flags and deny-only approvals; answering a question or allowing an approval is 422 `command_too_long`. File edits and connector effects remain deny-only, and cards listing jobs still require the existing unsupported selection contract. A single `schedule` request without a jobs array is allowed normally.

Own words keep their 16,000-scalar limit. A revision-bound exact offered choice or JSON array of offered multi-select choices can exceed that limit up to the review ceiling; this POST alone accepts an 8 MiB JSON body so escaped Unicode choices fit. It does not widen ordinary messages or legacy answers. Hermes may still impose its own refusal, which is returned, never translated into success.

## Errors

| Status | `error` |
|---|---|
| 400 | `invalid_params`, `invalid_profile`, `profile_required`, `invalid_cursor`, `wrong_kind`, `invalid_choice` |
| 401 | `unauthorized` (also Hermes's own `{"detail": "Unauthorized"}`) |
| 403 | `permission_denied` (another person's chat), `profile_mismatch` |
| 404 | `not_found`, `profile_not_found` |
| 409 | `send_cancelled`, `admission_conflict`, `stale_generation`, `runtime_draining`, `already_answered`, and other refusals Hermes's store names |
| 410 | `ask_gone` |
| 413 | `text_too_long`, `body_too_large` |
| 415 | `unsupported_media_type` |
| 422 | `command_too_long`, `edit_needs_iphone`, `effect_needs_iphone`, `invalid_command`, `jobs_need_iphone` |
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
