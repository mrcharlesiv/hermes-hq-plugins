# hermes-hq-proactive (Beta)

> **Beta, off by default.** While it is off, nothing is added to your chats, the bot has none of its tools, its scheduled jobs are removed, and no checks run.

Proactivity lets your bot keep an eye on what you’ve left open (replies you owe, deadlines, trips) and tell you in its chat. It only reads; it never sends, books or changes anything for you.

It reads this bot’s 1:1 chats, its connected apps (calendar, mail, Slack, Notion) and, on your main bot, your chats with your other bots and their unanswered reports — read-only. It can optionally run read-only command-line tools. What it reads goes only to the model your bot already uses.

A [Hermes](https://github.com/NousResearch/hermes-agent) plugin. In the Hermes HQ app (iPhone, Mac and Windows) it has its own page, **Settings › Proactivity (Beta)**, and a web page called **Proactivity** (Open Items & History) that also opens in Hermes Desktop.

What changed from release to release is in [CHANGELOG.md](CHANGELOG.md).

## What it does

It does three kinds of thing. The first two post in the bot's chat. The chat scan posts nothing itself, except an extra nudge when something urgent can't wait for the next check-in.

**Check-ins** post in the bot's own chat at a time you pick.

- **Morning check-in** (on, 8:00 AM). Three things at most, each with the work already done: the facts looked up, the reply written out. Where the next step needs your go-ahead it adds a card you can **Start** or **Hide**, three cards at most. It runs at most once a local day, even if you move the time later after it ran.
- On a quiet morning it says so in one line and names only what it really opened ("Nothing needs you today. I checked your calendar and Slack, your chats and tasks and 4 other bots."). **Say so on a quiet morning** (Advanced) turns that line off.
- **Midday check-in** (off). It stays quiet when nothing changed since the morning and nothing is due within 4 hours.
- **Check In Now** runs one at once, with the morning's live reads, and always answers: either what it found or "Nothing needs you right now. I checked …". If it cannot start, it says so plainly; it is never tried again by itself.
- If a scheduled morning check-in did not run (for example the computer was asleep more than 3 hours past its time), the next hourly scan notes it once, and the app can show it.

**Heads-ups** look quietly and speak up only when something needs you.

- **Night-Before Heads-Up** (on, 8:30 PM). Looks at tomorrow morning's travel, weather and early plans. It speaks up at most once an evening, from its own allowance, apart from extra nudges. With **Read Mail and Calendar Directly** off it only looks when something it already knows about (an open item, a task, or a trip or event it is watching) is early tomorrow; an early event that is only in a connected calendar gets no heads-up then. Otherwise no model starts at all (see [What it costs](#what-it-costs)).
- **Daytime Heads-Ups** (off). A quiet look across your connected apps every 2, 3 or 4 waking hours. While today's extra nudges are used up they are paused until tomorrow, and each held look writes "Held back: today's extra nudges are used." in History.

**The chat scan** runs every hour and keeps the open items current.

- It keeps track of what is left open: things you say you will do, things you are waiting on, and things the bot says it will come back to. These are kept apart from your task list, and it reads your Hermes HQ tasks (read-only) so it never repeats one.
- It writes down only what is really open and really yours. News, sales mail, threads you are only copied in on, and what the bot is doing right now are left out.
- It closes an item when the chat shows it got done. You can also close, snooze, edit, drop or reopen one on the page.
- It keeps the list short: 25 items at most, plus what you added by hand, reopened or keep in Tasks. It lets go of a date that has passed, something nobody mentioned again, and a second copy of the same thing. Those of yours stay until you close them.
- It reads a chat once the chat has been quiet for 20 minutes. **Update Open Items** on the page reads now, and nothing is sent.
- When something is due within a few hours, or just came in as urgent, and cannot wait for the next check-in, it may hand one extra nudge to the bot's chat (see Limits). The bot looks into it first, reading only, and then decides: one message if you need it now, nothing if it is already handled. A nudge that says nothing does not use up the day's allowance.
- A nudge is dropped when it comes too late to help or repeats something you were already told, and it waits when the bot spoke in the last hour or a check-in is due within 45 minutes, unless that would make it too late.

**And in ordinary chats:**

- **Go one step further.** When you are talking to the bot, it is asked to do the one obvious read-only check and tell you what it found, instead of only suggesting it.
- **Say "not this".** The turn after a check-in or heads-up, the bot is told what it raised. If you say you do not want one of those any more, it works out which, calls `proactive_not_this`, and confirms in its own words. A plain "done" or "no need" means the thing is settled, not unwanted.
- **Notices requests you repeat** (off) and suggests making one a skill or a scheduled job.

### How it learns

One way only: by topic, from what you start and what you hide.

- **Hide** on a card hides its topic for 7 days, then 30 days, then 30 days again. It is never hidden for good unless you say "never" in the chat. Topics that 0.7 hid for good after a third Hide rest for 30 days after the upgrade instead. **Undo** puts a hide back within 10 minutes.
- **Start** makes a topic come first next time.
- A card nobody answers rests its topic for 3 days. Cards expire on their own (the app then stops offering **Start** on them).
- **Watch For** and **Leave Alone** are your own words, read on every check-in.

Kinds of suggestion are not learned or paused. The page still counts how each kind was answered.

## Settings

The basic settings are the ones in the app and on Hermes's own settings screen. Everything marked Advanced is folded away.

| Setting | Default | What it does |
| :--- | :--- | :--- |
| Proactivity (`enabled`) | off | Off means nothing runs and nothing is added to chats. Turning it on starts one chat scan at once (nothing is sent). |
| **Speak Up** (`autonomy_mode`) | on (`prep`) | Off (`observe`): "Keeping track quietly. Nothing is posted until you turn Speak Up back on." No check-in or heads-up job runs, and the hourly scan uses no model. |
| **Pause Until Tomorrow** (`paused_until`) | not paused | Nothing is posted (no check-in, heads-up or nudge) until the next midnight on the Hermes clock; it keeps track meanwhile. **Resume** ends it. `/proactivity pause` and `/proactivity resume` do the same. |
| Morning check-in (`morning_checkin`, `checkin_time`) | on, 08:00 | See above. |
| **Active Days** (`checkin_days`) | every day | Every day or weekdays only. The one rule for the morning and midday check-ins, daytime heads-ups, and the night-before heads-up (which runs on evenings before an active day). |
| Midday check-in (`midday_checkin`, `midday_time`) | off, 13:00 | See above. |
| **Night-Before Heads-Up** (`evening_lookahead`, `evening_time`) | on, 20:30 | See above. |
| **Daytime Heads-Ups** (`live_radar_hours`) | off | Every 2, 3 or 4 waking hours, on active days. |
| **Extra Nudges a Day** (`daily_message_budget`) | 1 | Beyond scheduled check-ins. See Limits. |
| Quiet hours (`quiet_start`, `quiet_end`) | 22:00–08:00 | Extra nudges wait; one that is more than 3 hours old by then is dropped, and its open item stays for the next check-in. Heads-ups are skipped, and the hourly scan uses no model. A check-in set inside quiet hours still posts at its time. |
| **Where It Tells You** (`finds_go_to`) | the chat | The chat; **Tasks › Ideas** in the Hermes HQ app (needs the `hermes-hq-push` add-on); or **Only on the Proactivity page**, which posts nothing in chat at all, not even check-ins. A place that is not there falls back to the next one, and the app shows where finds really go. |
| Read connected apps (`scout_tools_enabled`) | on | Check-ins and heads-ups read this bot's connected calendar, mail, Slack, Notion and docs, strictly read-only. |
| GBrain Knowledge Base (`gbrain_enabled`) | off | Look up people, projects and companies in [GBrain](../hermes-hq-gbrain/README.md) during check-ins. Requires the GBrain CLI on the bot’s host. |
| Main bot reads your other bots (`watch_all_bots`) | on | See [What it reads](#what-it-reads). |
| Watch For / Leave Alone (`focus_note`, `skip_note`) | empty | In your own words. |
| **Put Overdue Items First** (Advanced; `autonomy_mode: full`) | off | What is past its date comes first in the check-in. An urgent one is also marked **Time-sensitive** in Tasks › Ideas and on the page. |
| **Read Mail and Calendar Directly** (Advanced; `cli_read_enabled`) | off | Lets runs use `proactive_cli_read` for a strict read-only list of `gh`, `gws` and `spark` commands, with no shell. It also lets a run read mail (subjects, and with `spark` the first lines) and calendar before the model starts. |
| Other Advanced settings | | Only these other bots (`watch_bots`), the hourly scan and its small model (`idle_sweep_enabled`, `allow_llm_in_sweep`), reading recent 1:1 chats and how far back the first scan looks (`scan_recent_chats`, `scan_lookback_hours`), going one step further in chats (`in_turn_enabled`, `max_context_loops`), days before something counts as gone quiet (`stale_waiting_days`), and noticing repeated requests (`pattern_detection_enabled`). |

Times are read on the clock Hermes is set to (`timezone:` in `config.yaml`), or the machine's clock when Hermes has none. That includes dates the model reads out of a chat: it is told the local time and zone, and a time with no offset is read as local time.

Most settings changed in the app are also written to Hermes's `config.yaml`, and an edit there wins. 0.5's `daily_brief_enabled` and `brief_hour` are still accepted and saved as `morning_checkin` and `checkin_time`.

## Limits

| Limit | Value |
| :--- | :--- |
| Extra nudges (urgent nudges and daytime heads-ups posted between check-ins) | 1 a day by default, counted from local midnight. Once used, daytime heads-ups are paused until midnight. |
| Night-before heads-up | 1 an evening, its own allowance |
| Morning check-in | once a local day |
| Items in a check-in | 3 at most, with 3 cards at most |
| Finds in one nudge | 3 at most |
| The same thing, in any words | once in three days between check-ins, unless it changed (moved, cancelled, delayed) |
| Suggestions on the page (`daily_offer_budget`, web page only) | 6 a day (resets at midnight on the Hermes clock) |
| **Time-sensitive** ones (`daily_interrupt_budget`, web page only) | 2 a day (resets at midnight on the Hermes clock) |
| Read-only look-ups in a check-in | about 10 (the fence stops it at 14) |
| Read-only look-ups in a heads-up | 8 |
| While you are talking to the bot | a nudge waits until you have typed nothing for 5 minutes |

## What it reads

- **This bot's 1:1 chats:** the app, the desktop, the terminal, and a direct message on a messenger. Never group chats and channels, scheduled jobs and their results, or helper agents. A chat it cannot place counts as a group on a messenger and as your own on your machine, so a private note never lands in a group.
- **Its connected apps,** read-only, during check-ins and heads-ups: calendar, mail, Slack, Notion, docs and memory, through whatever this bot has connected.
- **Your Hermes HQ tasks and Tasks › Ideas,** read-only, so it never repeats what is already on your list.
- **On your main bot, your other bots** (16 at most, unless you name some): what each said after its own scheduled jobs that you have not answered, and its tasks waiting on you. The hourly scan also reads new messages in your 1:1 chats with them, to keep their open items current. **Main bot reads your other bots** turns this off; a bot that is not the main one reads only the bots you name for it.
- **With Read Mail and Calendar Directly on:** read-only `gh`, `gws` and `spark` commands.
- **With GBrain Knowledge Base on** under **What It May Read**, check-ins use keyword searches for up to two topics from open items, upcoming events or tasks. The switch also controls access to GBrain tools during check-ins. This permission is independent of the GBrain plugin’s automatic recall for ordinary chats.

Secrets (passwords, keys, codes) are masked before any text reaches a model. What it reads goes only to the model your bot already uses, or to the small model you set for the hourly scan.

## Tools the bot gets

All are hidden while Proactivity is off.

| Tool | When |
| :--- | :--- |
| `proactive_task_deck` | Shows up to 3 Start / Hide cards in the chat, during check-ins (when the app supports cards). |
| `proactive_loop_resolve` | Closes or snoozes an open item it has just settled. |
| `proactive_cli_read` | Only with **Read Mail and Calendar Directly** on. A fixed read-only list of `gh`, `gws` and `spark` commands, no shell. |
| `proactive_radar_alert` | Only inside a daytime or night-before heads-up run, never in an ordinary chat. Posts the one heads-up. |
| `proactive_not_this` | When you say "not this" about something it raised. Hides that topic for 7 days, then 30 (for good only if you said never). |

## What it costs

- **Check-ins.** A small script starts each one, so no model runs to start it. The check-in itself is one ordinary turn of the bot, on its own model, with up to about 10 read-only look-ups. A quiet midday check-in is still a short model turn that replies with nothing. A check-in held back (paused, Speak Up off, already ran today) is usually stopped by the script before any model starts.
- **Night-Before Heads-Up.** A small script decides first. When nothing is early tomorrow (and **Read Mail and Calendar Directly** is off), or quiet hours or a pause cover its time, the script prints nothing and no model starts. The hourly scan keeps the "nothing early tomorrow" answer fresh; one more than two hours old lets the run go ahead. Otherwise it is one model turn of the bot with up to 8 read-only look-ups. If that turn then finds nothing worth saying, the skip is still a model turn that replies with nothing.
- **Daytime Heads-Ups** (off by default). Every run is a model turn of the bot, even one that is skipped (quiet hours, extra nudges used, nothing changed); a skipped run makes no tool calls and replies with nothing. Off costs nothing.
- **Extra nudges.** Each is one ordinary turn of the bot.
- **The hourly chat scan.** No model when nothing is new. When there is, one small call per batch of new messages (4 batches at most an hour, 6 for **Update Open Items**), plus one or two for your other bots' new messages and, with **Read Mail and Calendar Directly** on, one when your mail or calendar changed. No model during quiet hours, with Speak Up off, or with **Let the hourly scan use a small model** off (fixed rules only). Set the `proactive_sweep` auxiliary task to point it at a small model.
- **Ordinary chats.** A short note (1,500 characters at most) is added to each turn in your 1:1 chats: the go-one-step-further line, any open item that relates to what you said, and, on the turn after a check-in, what it raised. With **Go one step further** off and nothing open, nothing is added.

## Commands

- **In a chat:** `/proactivity` (status), `/proactivity on`, `off`, `pause`, `resume`, `mode observe|prep|full`, `scout` (a check-in now), `check` (scan chats now; unlike **Update Open Items** it may post a waiting nudge), `loops`, `taste` (what it has learned), `packet` (what the next check-in would see), `brief` (the same as `loops`), `reset` (forget what it learned).
- **In a terminal:** `hermes proactivity on` and the same words. (`hermes proactive …` from 0.2.0 still works.)

It is set per bot. Install and turn it on for each bot you want it on.

## Safety

- The plugin's own checks read chats and write only to its own database (and to Tasks › Ideas, if you chose that). They have no tools.
- Every run of its own (check-ins, heads-ups, nudges) is held to reading in code, from its first line, and the hold survives a crash or restart. The terminal, writing files, starting other agents, and any tool whose name says it sends, posts, pays, books, creates, changes or deletes are refused there, including inside batch calls. The bot may close an item it has just settled.
- These runs are turns nobody typed, marked the way a scheduled job's result is, so Hermes, the app and other plugins do not take them for you.
- The limit of that fence: it sees the tool calls that go through Hermes. A bot whose model runs tools of its own (a coding agent's built-in shell, for one) is held in those runs by the instruction it is given, not by code.
- A suggestion whose wording claims it will act by itself ("sends it for you", "paid automatically") is refused.
- On a turn you typed, the plugin never blocks or changes what the bot may do.

## Testing

```bash
~/.hermes/hermes-agent/venv/bin/python -m pytest -q -p no:cacheprovider hermes-hq-proactive/tests
node --check hermes-hq-proactive/dashboard/dist/index.js
node --test hermes-hq-proactive/tests/test_dashboard_ui.mjs
```

The Python tests run in a throwaway `HERMES_HOME`. With a Hermes checkout on the machine they run against Hermes's real scheduler and settings code inside that throwaway home.
