# hermes-hq-proactive (Beta)

> **Beta, off by default.** While it is off, nothing is added to your chats, the bot has none of its tools, nothing is written, and no checks run.

A [Hermes](https://github.com/NousResearch/hermes-agent) plugin that keeps track of what is left open in your chats with a bot and has the bot speak up about it: it looks the thing up and messages you with what it found. It has its own **Proactivity (Beta)** page in Hermes Desktop and in the Hermes HQ app (iPhone and Mac).

It only reads and tells you. Nothing is sent to anyone else, booked, paid, posted or deleted without you.

## What it does

- **Keeps track of what is left open.** Things you say you will do ("I'll send the lease back by Friday"), things you are waiting on ("still waiting on the quote"), and things the bot says it will come back to ("I'll check again on Friday"). These are kept apart from your task list.
- **Closes them when they get done.** The hourly check reads what is new in your chats and marks an item done when the chat shows it was. You can also close, snooze, edit, drop or reopen one on the page.
- **Speaks up** when something is due, past its date, or has had no news for a few days, and when your chats show a next step the bot could take. The find is handed to the bot in its own chat. The bot looks into it, reading only (search, files, earlier chats), and writes you **one message** with what it found. When the next step would book, pay, send or change something, it says what it would do and asks.
- **Stays out of the way.** One message per check at most, covering up to three finds. Three messages a day unless you change it. Nothing during quiet hours, nothing while you are in the middle of talking to the bot, and the same open item is brought up twice at most, days apart.
- **Or files it instead, if you prefer.** "When it finds something" on the Settings tab has two other choices: a card in **Tasks › Ideas** in the Hermes HQ app (needs the `hermes-hq-push` add-on, 0.9.90 or newer), or only the Proactivity page. A place that is not there falls back to the next one.
- **Posts a short check-in each morning** in the bot's own chat: three things at most, each with the work already done (the facts looked up, the reply written out). On a morning with nothing to report it says so in one line, so you know it looked. You can switch that line off.
- **Speaks for your other bots.** On your main bot, the check-in also reads what your other bots reported after their own scheduled jobs and you have not answered, and their tasks that wait on you. You hear it once, from one bot.
- **Goes one step further in a chat.** When you are talking to the bot, it is asked to do the one obvious read-only check and tell you what it found, instead of only suggesting it.
- **Notices requests you repeat** and suggests making one a skill or a scheduled job.
- **Learns from how you take it.** When your next message shows a note was welcome, or was not, the bot records that (and you can say so on the page: It Helped, Not Helpful). A kind you keep turning down comes up less, and one you turn down three times in a row is paused for a week. One you never answered counts for nothing, and a raised bar eases back down over time.

## Which chats it reads

Only your own one-to-one chats with the bot: the app, the desktop, the terminal, and a direct message on a messenger. It never reads, and never adds anything to:

- group chats and channels (other people read the reply),
- scheduled jobs and their results,
- helper agents and other background runs.

From your other bots (main bot only, and you can switch it off) it takes two things and nothing else: what a bot said after one of its own scheduled jobs when you have not typed in that chat since, and its tasks marked as waiting on you. A bot's answer to something you typed, or to another bot, is left out.

A chat it cannot place counts as a group on a messenger and as your own on your machine, so a mistake never puts a private note in a group. A chat is read once it has been quiet for 20 minutes, each chat from where the last check stopped. Secrets are masked before any text reaches a model.

## What it costs

The hourly check uses no model when nothing is new. When there are new chat messages it makes one small call to read them (two at most per check). A message in the bot's chat is one ordinary turn of that bot, on its own model, with whatever looking-up it does: at most three a day by default ("Most messages a day"), and "Look into it before messaging me" off makes it a short note with no looking-up. No draft is written for a find that goes to the chat or to Ideas, and limits are checked before anything is drafted, so a check never pays for a draft it then throws away. Turn "Let the check use a model" off and it runs on fixed rules alone, at no cost. You can point the check at a small model with the `proactive_sweep` auxiliary task.

## The three modes

| Mode | What it does |
| :--- | :--- |
| `observe` | Only keeps track and writes the brief. |
| `prep` (default) | Also speaks up about what it finds, within your daily limits. |
| `full` | The same as `prep`, and something past its date is marked **Time-sensitive** and comes first. Never during quiet hours. |

No mode sends anything to anyone else or changes anything by itself. The only alert is the one your app already gives for a new message from the bot.

## Turning it on and off

- **On the page:** open **Proactivity (Beta)** and use the switch.
- **In a chat:** `/proactivity on`, `/proactivity off`, `/proactivity` (status), `/proactivity mode prep`, `/proactivity brief`, `/proactivity loops`, `/proactivity check`, `/proactivity reset`.
- **In a terminal:** `hermes proactivity on` and the same words as above. (`hermes proactive …` from 0.2.0 still works.)

It is set per bot. Install and turn it on for each bot you want it on.

Times (quiet hours, the brief hour, "by tonight") are read on the clock Hermes is set to (`timezone:` in `config.yaml`), or the machine's clock when Hermes has none.

## Safety

- The plugin's own checks read chats and write only to its own database (and to Tasks › Ideas, if you chose that). They have no tools.
- A bot has tools in two runs of the plugin's own: the turn in which a find is handed to its chat, and the morning brief. Both are held to reading in code: the terminal, writing files, starting other agents, and any tool whose name says it sends, posts, pays, books, creates, changes or deletes are refused there. The bot may close an item it has just settled. It may not make new finds or new things to watch out of its own look-up.
- The hand-off is a turn nobody typed, marked the way a scheduled job's result is, so Hermes, the app and other plugins do not take it for you.
- The limit of that fence: it sees the tool calls that go through Hermes. A bot whose model runs tools of its own (a coding agent's built-in shell, for one) is held in those two runs by the instruction it is given, not by code.
- A suggestion whose wording claims it will act by itself ("sends it for you", "paid automatically") is refused.
- On a turn you typed, the plugin never blocks or changes what the bot may do. One edge: if you type into the bot's chat while it is still in the middle of a look-up and Hermes folds your words into that same turn, the look-up's limit still holds, and the bot is told to ask you to send it again.

## What changed in 0.3.0

0.2.0 was reviewed end to end; this version is the result.

- Suggestions now reach you: Tasks › Ideas and a morning message, instead of a page nobody was told to open. Approve there did nothing; Add & Start is the real thing.
- Chats are read in full, chat by chat. 0.2.0 read 8 messages of a chat and then moved one bookmark past everything else, skipped every chat that continued an earlier one, read chats you were still typing in, and lost the text when the model call failed.
- Items close: from your chats, from Ideas, and by hand, with Reopen. The bot's own promises are tracked.
- Limits are checked before a draft is paid for (six due items used to cost six model calls for one suggestion), and a draft no longer makes a stale item look fresh.
- A suggestion you never saw no longer counts against its kind. In 0.2.0 that slowly shut every kind off.
- Dates are read on your clock. "Tonight" used to be 11 am Central and so already overdue, and any item with a date was treated as urgent.
- Scheduled jobs, helper agents and group chats are left alone.
- The read-only fence works. In 0.2.0 it was tied to a flag that was only set while no tool could run, and the tool arguments were read under the wrong name.
- The page is in plain words, a cleared number field is no longer saved as 0, "Copy Draft" only marks done when the copy worked, items can be edited, dropped items can be found, and "Check Now" no longer times out on a phone.
- `/proactivity` and `hermes proactivity` are one set of words, with `mode`.

### 0.3.0-beta.2

A pass over how the page looks, on an iPhone and a Mac, light and dark.

- The tabs and the filters stay on one row and slide sideways on a narrow phone.
- No stock "Quick checklist" under a suggestion. Without a model there is a draft only where there is something to draft.
- The brief says "you said you would" and "waiting on someone", and gives the day as "Fri, Nov 27".
- History lists a kind only once you have answered one of its suggestions, and a settings change reads "Proactivity on", not `enabled=True`.
- An item the bot said it would do carries one label, not two.

### 0.3.0-beta.3

- An item that is done or dropped takes its suggestion with it, off the page and out of Tasks › Ideas. Found on the first live check: the chats closed an item a few seconds after a suggestion for it went to Ideas, and the suggestion stayed.

## What changed in 0.4.0

Asked for by the owner after a day of 0.3.0: every find had arrived as a card in Tasks › Ideas asking whether to check something, and every one was dismissed. A card that asks is one more thing to answer.

- A find is now said in the bot's own chat. The bot looks into it first, reading only, and tells you what it found.
- New settings: "When it finds something" (the chat, Tasks › Ideas, or this page), "Look into it before messaging me", and "Most messages a day" (3). 0.3.0's "Send suggestions to Tasks › Ideas", if you had turned it off, still keeps finds on the page until you choose.
- The check's model is asked for less and better: things the bot can move forward by looking them up, not reminders of what only you can do.
- A new tool, `proactive_feedback`, lets the bot record how you took a note, since a message has no Dismiss button. The page has It Helped and Not Helpful. Not Helpful, either way, means the item is not brought up again.
- Needs a Hermes that can post a turn to a bot's own chat (`tools.bot_live_delivery`, the door `deliver: bot-chat` jobs use). Without it, finds go to Ideas or stay on the page, and the page says so.

## What changed in 0.5.0

Upgraded Proactivity to Chief-of-Staff depth and interactive in-chat action cards:

- **Cross-system read-only scouting**: Morning check-ins and on-demand `/proactivity scout` runs can read across the bot's own connected read-only tools (calendar, Notion, email, Slack, memory, and chats — strictly fenced to read-only in `pre_tool_call`) to connect upcoming meetings with real notes, numbers, and open promises.
- **Native swipeable task deck (`proactive_task_deck`)**: After a crisp 1–3 sentence human check-in, the bot presents 1–4 concrete, pre-researched tasks rendered as a swipeable **Start / Hide** card stack right inside Hermes HQ's chat (enabled once Hermes HQ announces card support via `PUT /cards`).
- **One-tap Start & silent Hide**: Tapping or swiping **Start** kicks off the full pre-researched execution plan immediately in chat (queuing seamlessly if you start multiple cards); **Hide** dismisses silently without chat clutter and feeds adaptive calibration across devices.

## What changed in 0.6.0

Overhauled reliability, safety, and Chief-of-Staff effectiveness end-to-end:

- **Single-turn Chief-of-Staff check-ins (`no_agent=True` cron)**: Morning (and optional weekday midday) check-ins now run via a tiny trigger script delivered straight to Bot Chat instead of an isolated cron agent turn. That removes the double-LLM-turn relay bug, makes `proactive_task_deck` render natively on scheduled runs, keeps Hermes's durable delivery / busy-chat FIFO queueing intact, and removes the 1,500-char bracketed prompt header that broke cron-card collapsing.
- **Pre-fetched local context packet**: Before the model makes any tool calls during a check-in, `pre_llm_call` assembles a bounded (`<= 7,000` chars, secrets masked) local snapshot of recent Bot Chat & private chats, open Tasks from `hermes-hq-push/tasks.db`, open promises, queued check-in finds, optional watched teammate bot digests, and learned topic taste.
- **Fail-closed read-only fence (`fence.py` + persistent `turns.py`)**: Enforces strict read-only tool filtering across built-ins, MCP connectors, and Composio `COMPOSIO_MULTI_EXECUTE_TOOL` batches (inspecting every inner `tool_slug`), blocks `memory` mutations, caps read calls per turn, persists fence state by `turn_id` across restarts/compaction, and adds an opt-in read-only CLI wrapper (`proactive_cli_read` for `gh`, `gws`, `spark`).
- **Reads real Bot Chat & fixes scan starvation (`session_scan.py`)**: Includes canonical `Bot Chat` (`hidden=1` in Bot Mode) and its continuation lineage, ignores relayed system/cron notices and `display_kind` automation rows when computing idle settle time, and tracks integer message watermarks.
- **Topic-level taste memory (`taste.py`) & `tasks.db` reconciliation (`tasks_link.py`)**: Replaces blind category auto-pausing with per-topic Start/Hide memory (7d -> 30d -> permanent hide, 3d soft cooldown on unanswered cards, one-tap "Allow Again" in History), reconciles against open/completed Tasks and `Tasks › Ideas` so Proactivity never duplicates your existing task list, and fixes `ambiguous` delivery retry receipts and Start-vs-Hide concurrency races.
- **Lean tool surface**: Reduced from 8 registered tools to 2 core tools (`proactive_task_deck`, `proactive_loop_resolve`) plus opt-in `proactive_cli_read`, keeping normal chat prompts clean.

> **How Proactivity differs from `Tasks › Ideas` (`hermes-hq-push`):** `Tasks › Ideas` is the lightweight swipe queue for quick reminders/ideas; Proactivity is your Chief-of-Staff check-in in Bot Chat that synthesizes calendar, docs, chats, and open work into concrete Start/Hide action cards. Proactivity reads `tasks.db` strictly read-only so it never re-pitches items already on your task list or in Ideas.

## What changed in 0.7.0

Upgraded Proactivity from a reactive reminder loop into a horizon-aware, world-enriching Chief-of-Staff engine and fixed six reliability issues uncovered in live logs:

### 0.7.0-beta.3 — Clarify Check In Now vs. Scan Chats
Removed the ambiguity between running a check-in and scanning recent chats:

- **One primary action on Today.** **Check In Now** now sits alone on the Today hero card (beside the preview button on a phone, and in the Schedule card on a wide page) with a one-line note saying it checks connected apps and posts in this bot's chat.
- **Chat scan moved where it belongs.** The background chat scan is no longer a second peer button beside **Check In Now** and is renamed from "Last looked" / **Look Now** to "Chats scanned" / **Scan Chats** (avoiding confusion with both check-ins and **Daytime looks**). It now lives in its own **Chat scan** card inside the Schedule sheet (phone) and Schedule rail (wide), plus a quiet **Scan chats now** link under the **Open Items** list.

### 0.7.0-beta.2 — Full-coverage Open Items & structured Spark JSON
- **Per-message Bot Chat settling (`session_scan.py`):** A fresh message in an active long-running Bot Chat no longer blocks older settled turns in the same session from being scanned. Raised default digest/turn budgets and scan passes so chat backlogs clear cleanly.
- **Teammate bot Open Items scanning (`sweep.py`):** Watched teammate bots now have both their 1:1 chats (via namespaced scan marks) and unacknowledged scheduled job reports scanned into Open Items.
- **Content-hash-gated mail & calendar Open Items scanning (`prefetch.py`, `sweep.py`):** Uses `spark --json` (with UTC→local conversion, `all_day` handling, structured `from` lists, and `is:unreplied newer_than:7d`) and `gws` to extract replies owed, invoices/renewals, deadlines, pre-event prep, and clean horizon watches at zero extra LLM cost when unchanged.
- **Higher extraction ceilings & broader in-turn capture (`sweep.py`, `radar.py`):** Raised per-pass extraction caps (15 open items, 8 watches, 1600 max tokens), documented `watches` in the scan prompt, and broadened deterministic in-turn commitment/waiting-on patterns.

### Reliability fixes
- **Never trips Hermes's 10,000-char `pre_llm_call` spill limit:** `render_checkin_context`, `render_radar_context`, and `render_evening_context` now budget instructions + packet together strictly under `8,800` chars (leaving headroom for other `pre_llm_call` plugins), so check-in context is never spilled to disk and replaced with a stub.
- **Strict JSON schemas & fallback for hourly chat scan:** Every object schema in `sweep.py` now explicitly sets `additionalProperties: false` (required by Anthropic native structured outputs and strict OpenAI schemas), logs scan failures at `WARNING` with a sanitized error in details, and falls back once to `json_mode` if a provider rejects a schema.
- **CLI presets & read-budget accounting:** Fixed `spark` calendar flags (`--today`, `--tomorrow`, `--week`, `--start`, `--end`), allowlisted read-only `gws` helpers (`calendar +agenda`, `gmail +triage`), exempted read-only discovery tools (`tool_describe`, `tool_search`, `skill_view`, `skills_list`) from spending the primary read budget, and separated read-limit hits (`fence_budget_reached`) from blocked write attempts (`fence_blocked_tool`) in History.
- **Crash-safe `since` watermark & morning recovery:** `get_last_finished_checkin` excludes `timed_out`/`failed` check-ins, stale `running` check-ins reap after 15 minutes using `started_at` (never advancing the watermark), and the hourly sweep retries a zero-tool timed-out morning check-in at most once that day.
- **Cleaner loop capture & lifecycle:** Ignores bot-to-bot relays (`Message from 🤖`, `Message from @`), compaction/system notices, and non-human `display_kind` turns; skips capability descriptions and vague pronoun-only bot promises; auto-closes elapsed `pre_event` items instead of nagging after the event passed; and cools passive waitlists and surfaced stale items.
- **Cached settings & SQLite fault isolation:** Caches settings by file mtime/TTL and guards tool `check_fn` and non-fenced `pre_tool_call` lookups against transient SQLite/OS errors so a disabled profile never blocks unrelated tools.

### Horizon & world-enrichment engine
- **Night-before look (`evening_lookahead`, default ON at `20:30`):** A silent evening look (`deliver="local"`) checks tomorrow morning's travel, flights, early offsite/outdoor events, and active watches, stays completely silent when tomorrow looks normal (skipping with zero tool calls when deterministic pre-fetch confirms nothing early), and delivers a crisp situational heads-up in Bot Chat when weather, delays, or schedule shifts warrant night-before awareness.
- **Deterministic pre-fetch & change diffing (`prefetch.py`):** When read-only CLI lookups are enabled, pre-fetches today's and tomorrow's calendar plus recent inbox headers before Turn 0, skips unchanged daytime radar ticks at zero tool cost, and saves read budget for deeper enrichment.
- **Autonomous self-expiring watches (`watches.py`):** Automatically tracks detected flights, early/offsite events, deliveries, and reply deadlines (`flight`, `event_logistics`, `shipment`, `reply_watch`), fires at milestone windows (`T-24h`, `night_before`, `T-3h`, `T-2h`, delivery day), and expires itself after the event passes.
- **World-enrichment playbooks & Situational Alerts:** Conditionally guides check-ins and night-before looks to verify external reality (weather/TAF, live flight status, invite details) before speaking; splits `proactive_radar_alert` into zero-card `situational` alerts vs one-tap `action_card` nudges; adds recent Bot Chat anti-duplication, implicit chat-reply taste learning, and a `proactive_radar` auxiliary task slot.

### 0.6.0-beta.6

Three changes to what the check-in says, from looking at a week of real use: every find had come from a chat the owner had just had, a quiet morning passed with no word, and a find described work instead of doing it.

- **The morning check-in reads first.** One calendar read for the next three days, one mail read since yesterday, then the rest of its ten read-only lookups go on doing the work for what it will raise. It looks for five kinds of thing only: something coming up to get ready for, someone waiting on you, something you are waiting on that has gone quiet, a promise about to slip, and something that changed.
- **The work arrives done.** Each item carries its result: the times and addresses, the comparison, the text of the reply. A card is offered only where the next step needs your go-ahead or is longer than a check-in, and the card carries what was already prepared so **Start** does not read it all again. Three items and three cards at most.
- **A quiet morning says so.** "Nothing needs you today. I checked your mail and calendar, your chats and tasks and 4 other bots." One line, no cards. History shows it as **Nothing needed you**. Settings › Check-ins › **Say so on a quiet morning** turns it off (`morning_all_clear`). Midday check-ins and daytime looks still stay quiet when there is nothing.
- **Your main bot reads your other bots.** With nothing to set up, the main bot's check-in reads every other bot on the machine (16 at most): what each said after its own scheduled jobs that you have not answered, and its tasks waiting on you. The check-in names the bot it came from. Settings › What it may read › **Your other bots** turns it off (`watch_all_bots`); the list under Advanced narrows it to the bots you name. Another bot only reads the teammates you name, as before.
- **It no longer repeats your chat back to you.** Reading your chats still keeps track of what is open and closes what got done, but it only makes a find from a chat when something cannot wait for the next check-in (a few hours at most). The rest waits for the check-in, which raises a chat topic only when a date is close, it has gone quiet for days, or a read turned up something new.
- What you told a teammate bot is shown to the check-in without attachment paths, and one-word answers are left out.

### 0.6.0-beta.3

The page was redesigned again, to look and work like the rest of Hermes HQ. What the plugin does is unchanged; the page is told three more things (`next_checkin`, `last_checkin`, `counts.pending_tasks`) and a few log lines read more plainly.

- **One line says what is going on.** The top shows a state tile, a Beta pill and one status line, in a fixed order of importance: off, a check-in that couldn't be scheduled (with **Details**), checking in now, looking through chats, quiet hours, on with the next check-in, on with none.
- **Three widths.** On a phone it is one column. From 600 px the column is centred. From 860 px the tabs and the switch move into the top bar and each tab gets a second column that stays in view (the schedule on Today, things to watch on Open Items, what it has learned on History). Nothing scrolls sideways from 320 to 1400 px.
- **Before it is on** there is one page: what it does, the read-only promise, two picks (morning time, where it tells you) and **Turn On Proactivity**, which saves the picks and the switch together.
- **Today** starts with when it last looked and the two things you can ask for (**Check In Now**, **Look Now**). Finds that wait on you are cards with one main action; finds that need nothing from you are folded away. Tasks it offered and recent check-ins follow.
- **Open Items** is a reminders list: tick the circle to mark an item done, with **Undo** for five seconds. Opening, adding and watching happen in sheets, never in the list. Dates are picked from Today, Tomorrow, Next week or a day.
- **History** shows what it learned about topics and about kinds of suggestion in one place, with **Allow Again** on anything hidden or paused. Activity is grouped by day, quiet looks in a row fold into one line, older log lines are put into today's words, and nothing counts what a look cost.
- **Settings saves as you go.** There is no Save bar: a switch or a pick saves that one setting at once and puts it back if Hermes says no; a number waits until you stop nudging it; your own words save when you pause or leave the box. A one-line picture of the day shows check-ins, daytime looks and quiet hours, and warns when a check-in falls inside quiet hours. The rarely changed settings are five folds under Advanced.
- **Only the thing you touched waits.** Each action marks its own row or button busy; the rest of the page stays usable.
- Sheets use the host's dialog when it has one and the page's own when it does not. Every size of type respects the host's smallest size, and boxes you type in are 16 px so iOS does not zoom.

### 0.6.0-beta.2

The page was rebuilt; nothing about what the plugin does changed.

- The top is one row: the name, one line saying when it speaks next, and the switch. The paragraph and the four number tiles that sat over every tab are gone; what they said is on Today as plain rows.
- The four tabs are one segmented control that fits a phone. Before, Settings ran off the edge.
- Today lists each find once (it was shown twice), and has two buttons that say what they do: **Check In Now** has the bot post a check-in in its chat, **Find New Items** only updates the page. What the next check-in will see opens in place.
- Open Items shows the list first. The add forms open from **Add**. Done and Dropped are one filter, Closed. An item past its date says Overdue.
- History groups activity by day, shows the newest twelve until you ask for all, and Start Over asks before it forgets.
- Settings is grouped like a settings screen: switches instead of tick circles, time pickers instead of typed times, and rows that only show when their switch is on. Save appears when something changed and stays in view until you save or discard.
- No boxes inside boxes: every list is rows on one card.

## Testing

```bash
~/.hermes/hermes-agent/venv/bin/python -m pytest -q -p no:cacheprovider hermes-hq-proactive/tests
node --check hermes-hq-proactive/dashboard/dist/index.js
node --test hermes-hq-proactive/tests/test_dashboard_ui.mjs
```

The Python tests run in a throwaway `HERMES_HOME`. With a Hermes checkout on the machine they run against Hermes's real scheduler and settings code inside that throwaway home.
