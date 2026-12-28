# Changelog

What changed in hermes-hq-proactive, newest first. What it does today is in [README.md](README.md).

## 0.9.0-beta.1

This release adds no settings. It makes the plugin say less, and makes what it says worth reading.

- **A nudge is now a question the bot answers first.** An urgent find used to be posted whatever the bot found when it looked. Now the bot looks, and says nothing if it is already handled, not yours, or can wait. A nudge that says nothing, fails or arrives late does not use up the day's allowance.
- **Never the same thing twice in other words.** Check-ins, heads-ups and nudges share one memory of what you were told in the last three days, and each reads it before it speaks, however long the chat has grown. When something changed (moved, cancelled, delayed), that is news and it is told. A full briefing no longer drops that memory, and a date that only comes closer is not news.
- **Your other bots all get a word in.** A full briefing used to keep the news of one bot and drop the rest. Now each bot's news is shortened instead, and on a Hermes from late December 2026 on, which takes a longer briefing, a full day fits without shortening. A nudge about something another bot told you also checks if you are already dealing with it there.
- **A window is not a deadline.** "Pickup 9 to 10" no longer becomes "do this by 9". The scan sees the time of every chat line and every report of your other bots, so an old "tomorrow" stays on its own day, and it reads the newest answer further.
- **Never too late, never on top of each other.** A find that is less than 20 minutes away, or already past, is not posted. A nudge waits when the bot spoke in the last hour or a check-in is due within 45 minutes, unless waiting would make it too late. When one of two things cannot wait, both go in one message.
- **The open list stays short and true.** It holds 25 items at most, plus what you put there yourself: urgent ones, then the nearest dates and the newest finds side by side, so far-off dates no longer push out what came in today. A passed date, something nobody mentioned again and a second copy of the same thing are let go, and the page says why. What you added by hand, reopened or keep in Tasks stays. Something let go comes back when it matters again.
- **It writes down far less.** The chat scan keeps only what is really open and really yours: someone is waiting on you, your own work is overdue, or money, access, security or a legal date is at stake.
- **Mail is judged by what it says.** With **Read Mail and Calendar Directly** on, the hourly scan, check-ins and heads-ups now see the first lines of each new mail (with `spark`), not only its subject. A reminder addressed to someone else, a thank-you or a thread you already answered no longer becomes an open item, and a real warning behind a dull subject gets noticed.
- **A full day fits, and so does a full week.** Only the first 8 meetings of a day and the first 30 of a week were looked at, so an afternoon clash or a free gap at the end of the week went unseen. A day of big meetings was cut off and read as nonsense, and a long briefing lost whole parts (your open items, other bots' news, even your mail). Each part is now shortened instead, and says so. A calendar that could not be read is no longer taken for an empty day.
- **A warning that comes back is not old news.** The daytime look used to stay silent when an old chat already mentioned the matter, even if nobody had done anything about it. Now only what you were told lately or have settled counts, and your own chat is checked before anything is said. When two things cannot wait, one message says both. And when something broke this morning, the time it broke is no longer taken for a deadline that has passed.
- **Passwords and codes in mail and invites are masked in more places**, and one in an invite no longer hides the rest of the calendar.
- **It knows what you have settled.** An item that is close now carries its latest facts, so a check-in does not suggest again what you already chose.
- **Check-ins leave out** news with nothing to do, other people's matters and the bot's own bookkeeping, and put related things together.
- **An urgent find is not held back by the page's daily limit on suggestions.** Only the nudge allowance counts.
- **It keeps up when plans move.** When a watched trip or event moves, its warnings move with it, and when you say it is cancelled they stop. A deadline that moves up to an earlier day is news, even if you heard about the item this morning. Times on the other side of a clock change are no longer an hour off.
- **Like things stay apart.** The water bill and the gas bill are two items, and so are the same request from two people.
- **Nothing is lost on the way.** A nudge whose turn failed goes back in line and keeps its own deadline, a heads-up found while you were typing is said within the hour, a look that crashed looks again, a known item that turns urgent speaks up, a find that meets a used-up allowance goes in the next check-in, and a busy week no longer hides what has gone quiet.
- **A date with no time means the end of that day** (5 PM), so something due today is not late all day. A watched date is never brought up after it has passed.
- **Put Overdue Items First** and **Days before something counts as gone quiet** now shape the check-in itself.
- A morning check-in that ran out of time is tried once more, even if it had already started reading.

### Removed

- The hourly scan no longer writes its own drafts and briefs with the small model. The bot does the work itself when it speaks. `force_brief` is still accepted from an older app and does nothing.
- `/proactivity brief` now shows the same list as `/proactivity loops`.

## 0.8.0-beta.4

- GBrain check-ins now use the page snippets returned by GBrain’s keyword search. They skip private fact results.
- Turning off the source also blocks GBrain tools in check-ins. You can revoke access even after removing the CLI.

## 0.8.0-beta.3

- Added **GBrain Knowledge Base** under **What It May Read**. This read-only source is off by default.

## 0.8.0-beta.2

- **A card past its expiry reads as expired** in `GET /tasks/states` even before the next sweep marks it, so the app draws it without Start.
- **A late Start checks first.** Starting a card that already expired still runs (you tapped it), but the bot is told the day it expired and to check the plan still applies before acting.

## 0.8.0-beta.1

A review of the whole feature found it had grown seven kinds of "look", three daily limits, two learning systems and two settings editors, and that some of the newest parts worked in ways nobody could see. This release makes it smaller and makes every part do what its words say.

### What you will notice

- **One sentence says what it is:** "Proactivity lets your bot keep an eye on what you’ve left open (replies you owe, deadlines, trips) and tell you in its chat. It only reads; it never sends, books or changes anything for you." The install text now also says everything it reads: this bot's 1:1 chats, its connected apps and, on your main bot, your chats with your other bots and their unanswered reports.
- **Speak Up and Pause Until Tomorrow.** The three-way mode is now one switch (Speak Up; off keeps track quietly) plus **Put Overdue Items First** under Advanced. **Pause Until Tomorrow** (`paused_until`, `/proactivity pause`, `/proactivity resume`) stops every post until the next local midnight while it keeps track.
- **Check In Now always answers.** It takes the morning's path, with live reads, and ends with what it found or "Nothing needs you right now. I checked …", naming only what it really opened. When it cannot start it says so without promising a retry.
- **Extra nudges reset at midnight.** "Extra Nudges a Day" (one name everywhere, "Beyond scheduled check-ins") now counts from local midnight instead of a rolling 24 hours. While it is used up, daytime heads-ups are paused until tomorrow and History says "Held back: today's extra nudges are used."
- **The night-before heads-up has its own allowance** of one an evening, so a noon nudge no longer cancels tonight's heads-up. A small script decides before any model starts: with nothing early tomorrow, quiet hours or a pause, no model runs. The trade-off: with **Read Mail and Calendar Directly** off it only knows what is early tomorrow from open items, tasks and trips or events it is watching, so an early event that is only in a connected calendar no longer gets a heads-up (0.7 ran a full model turn every night to look for one).
- **One "Active Days" rule** for the morning and midday check-ins, daytime heads-ups and the night-before heads-up (which runs on evenings before an active day). The midday check-in was weekdays only.
- **"Only on the Proactivity page" posts nothing in chat**, not even check-ins.
- **Times from your chats land on the right day.** The model is told the local time and zone and asked for offsets, and a time with no offset is read as local time. Items saved before 0.8 were already stored in UTC, so they keep the times they were saved with; one that landed a few hours off can be edited on the page.
- **The morning check-in runs once a day,** even if you move its time later after it ran. A morning check-in that never ran (the computer asleep past Hermes's 3-hour catch-up) is noted once.
- **Saying "not this".** The turn after a check-in or heads-up hears what it raised, and a new tool, `proactive_not_this`, hides the topic you meant. A plain "no need" no longer counts as a dislike.
- **Hide never quietly becomes "never".** A hidden topic comes back after 7 days, then 30, then 30 again; it is hidden for good only when you say "never" in the chat. Topics that 0.7 hid for good on its own after a third Hide rest 30 days from the upgrade instead. A hide can be undone for 10 minutes (`POST /tasks/{card_id}/unhide`), and cards the plugin retired are reported as `expired` so old decks stop offering Start.
- **Three cards at most** in a deck, held on the plugin's side too (the prompt always said three).
- **Turning it on shows something at once:** one chat scan starts immediately (nothing is sent), and the PATCH answer says `first_scan_started`.
- **Update Open Items sends nothing.** The page's chat scan (and the first scan) only update the open items.
- **The heads-up tool stays in heads-ups.** `proactive_radar_alert` is offered only inside a daytime or night-before heads-up run, never in an ordinary chat.
- **Plain words throughout:** Daytime Heads-Ups (was Daytime Looks / live radar), Night-Before Heads-Up, Chats Scanned, Active Days, Read Mail and Calendar Directly, Only on the Proactivity page. The web page is called **Proactivity**.

### For the app (all additive: an older app keeps working)

- `/status` adds `paused_until` (also in `settings`), `budgets.messages_used_today`, `messages_limit_today` and `messages_reset_at` (the old `*_24h` keys carry the same numbers), `nudges_paused_until`, `missed_checkin`, `schedule_trouble` (`refused` or `unsupported`, in plain words), `quiet_clash` and `inbox.where`.
- `PATCH /settings` accepts `paused_until` (`"tomorrow"`, an ISO time, or `""`).
- `GET /tasks/states` can report `expired`.

### Removed

- **The 0.3–0.5 brief.** `brief_job.py`, the brief fence that ran on every tool call, the 0.4/0.5 hand-off marker, and the `daily_brief_enabled` / `brief_hour` settings are gone. A one-time migration first turns an old brief job into the morning check-in (or removes it when the morning check-in is off, along with any second copy), and saved `daily_brief_enabled` / `brief_hour` values become `morning_checkin` / `checkin_time`. Both old names are still accepted when an older app or `config.yaml` sends them. A leftover brief run that the migration could not reach replies `[SILENT]` with no tools.
- **Learning by kind.** Kinds of suggestion no longer get a raised bar, a longer rest after a dismissal, or a pause after three dismissals (that pause had not been enforced since 0.6, though the page still showed it). Topic taste is the one learning system. The page still counts how each kind was answered, from the answers themselves.
- **Dead code:** `is_tool_allowed_in_sweep`, the `CHAT_TURN_*` and `SWEEP_ALWAYS_*` names, and the `proactive_radar` model slot, which nothing used.
- The two near-identical heads-up branches are one helper, and each job's create and update are one table-driven step. Every check-in and heads-up still has its own scheduled job.
- The changelog moved out of the README into this file.

## 0.7.0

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

## 0.6.0

Overhauled reliability, safety, and Chief-of-Staff effectiveness end-to-end:

- **Single-turn Chief-of-Staff check-ins (`no_agent=True` cron)**: Morning (and optional weekday midday) check-ins now run via a tiny trigger script delivered straight to Bot Chat instead of an isolated cron agent turn. That removes the double-LLM-turn relay bug, makes `proactive_task_deck` render natively on scheduled runs, keeps Hermes's durable delivery / busy-chat FIFO queueing intact, and removes the 1,500-char bracketed prompt header that broke cron-card collapsing.
- **Pre-fetched local context packet**: Before the model makes any tool calls during a check-in, `pre_llm_call` assembles a bounded (`<= 7,000` chars, secrets masked) local snapshot of recent Bot Chat & private chats, open Tasks from `hermes-hq-push/tasks.db`, open promises, queued check-in finds, optional watched teammate bot digests, and learned topic taste.
- **Fail-closed read-only fence (`fence.py` + persistent `turns.py`)**: Enforces strict read-only tool filtering across built-ins, MCP connectors, and Composio `COMPOSIO_MULTI_EXECUTE_TOOL` batches (inspecting every inner `tool_slug`), blocks `memory` mutations, caps read calls per turn, persists fence state by `turn_id` across restarts/compaction, and adds an opt-in read-only CLI wrapper (`proactive_cli_read` for `gh`, `gws`, `spark`).
- **Reads real Bot Chat & fixes scan starvation (`session_scan.py`)**: Includes canonical `Bot Chat` (`hidden=1` in Bot Mode) and its continuation lineage, ignores relayed system/cron notices and `display_kind` automation rows when computing idle settle time, and tracks integer message watermarks.
- **Topic-level taste memory (`taste.py`) & `tasks.db` reconciliation (`tasks_link.py`)**: Replaces blind category auto-pausing with per-topic Start/Hide memory (7d -> 30d -> permanent hide, 3d soft cooldown on unanswered cards, one-tap "Allow Again" in History), reconciles against open/completed Tasks and `Tasks › Ideas` so Proactivity never duplicates your existing task list, and fixes `ambiguous` delivery retry receipts and Start-vs-Hide concurrency races.
- **Lean tool surface**: Reduced from 8 registered tools to 2 core tools (`proactive_task_deck`, `proactive_loop_resolve`) plus opt-in `proactive_cli_read`, keeping normal chat prompts clean.

> **How Proactivity differs from `Tasks › Ideas` (`hermes-hq-push`):** `Tasks › Ideas` is the lightweight swipe queue for quick reminders/ideas; Proactivity is your Chief-of-Staff check-in in Bot Chat that synthesizes calendar, docs, chats, and open work into concrete Start/Hide action cards. Proactivity reads `tasks.db` strictly read-only so it never re-pitches items already on your task list or in Ideas.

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

## 0.5.0

Upgraded Proactivity to Chief-of-Staff depth and interactive in-chat action cards:

- **Cross-system read-only scouting**: Morning check-ins and on-demand `/proactivity scout` runs can read across the bot's own connected read-only tools (calendar, Notion, email, Slack, memory, and chats — strictly fenced to read-only in `pre_tool_call`) to connect upcoming meetings with real notes, numbers, and open promises.
- **Native swipeable task deck (`proactive_task_deck`)**: After a crisp 1–3 sentence human check-in, the bot presents 1–4 concrete, pre-researched tasks rendered as a swipeable **Start / Hide** card stack right inside Hermes HQ's chat (enabled once Hermes HQ announces card support via `PUT /cards`).
- **One-tap Start & silent Hide**: Tapping or swiping **Start** kicks off the full pre-researched execution plan immediately in chat (queuing seamlessly if you start multiple cards); **Hide** dismisses silently without chat clutter and feeds adaptive calibration across devices.

## 0.4.0

Asked for by the owner after a day of 0.3.0: every find had arrived as a card in Tasks › Ideas asking whether to check something, and every one was dismissed. A card that asks is one more thing to answer.

- A find is now said in the bot's own chat. The bot looks into it first, reading only, and tells you what it found.
- New settings: "When it finds something" (the chat, Tasks › Ideas, or this page), "Look into it before messaging me", and "Most messages a day" (3). 0.3.0's "Send suggestions to Tasks › Ideas", if you had turned it off, still keeps finds on the page until you choose.
- The check's model is asked for less and better: things the bot can move forward by looking them up, not reminders of what only you can do.
- A new tool, `proactive_feedback`, lets the bot record how you took a note, since a message has no Dismiss button. The page has It Helped and Not Helpful. Not Helpful, either way, means the item is not brought up again.
- Needs a Hermes that can post a turn to a bot's own chat (`tools.bot_live_delivery`, the door `deliver: bot-chat` jobs use). Without it, finds go to Ideas or stay on the page, and the page says so.

## 0.3.0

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
